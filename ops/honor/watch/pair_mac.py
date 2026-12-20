"""Interactive provisioning. No token in shell history, arguments, or local files."""
import json
import os
import secrets
import shlex
import subprocess
import sys
import unicodedata

if __name__ == "__main__":
    import devbot
else:
    from . import devbot

BOT = "mvnby_dev_bot"
# Use a private, pre-provisioned parent and never overwrite an existing destination.
STORE = """
import os, stat, sys, tempfile
d = '/etc/honor-watch'
s = os.lstat(d)
if s.st_uid or not stat.S_ISDIR(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o700:
    sys.exit(1)
data = sys.stdin.buffer.read(1024)
if not 0 < len(data) < 1024:
    sys.exit(1)
os.umask(0o077)
with tempfile.NamedTemporaryFile(dir=d) as f:
    f.write(data)
    f.flush()
    os.fsync(f.fileno())
    os.link(f.name, d+'/devbot.json')
"""


def dialog(prompt, *, hidden=False):
    script = f'activate\ndisplay dialog "{prompt}" with title "HONOR · монитор BY" '
    if hidden:
        script += 'default answer "" with hidden answer '
    script += 'buttons {"Отмена","Продолжить"} default button 2 cancel button 1'
    if hidden:
        script += '\nreturn text returned of result'
    script = "with timeout of 900 seconds\n" + script + "\nend timeout"
    result = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True)
    if result.returncode:
        raise SystemExit("Ввод отменён.")
    return result.stdout.strip()


def recipient(updates, code):
    ids = set()
    for update in updates if isinstance(updates, list) else []:
        m = update.get("message", {})
        chat = m.get("chat", {})
        sender = m.get("from", {})
        if (m.get("text") == code and chat.get("type") == "private"
                and type(chat.get("id")) is int and chat["id"] > 0
                and chat["id"] == sender.get("id") and sender.get("is_bot") is False):
            ids.add(chat["id"])
    return ids.pop() if len(ids) == 1 else None


def main():
    raw = dialog("Вставьте токен @mvnby_dev_bot из BotFather. Он будет передан по SSH "
                 "на ваш сервер BY для оповещений о связи с HONOR.", hidden=True)
    token = "".join(c for c in raw if unicodedata.category(c) != "Cf").strip().strip('"\x27`')
    if not devbot.valid(token):
        raise SystemExit("Не удалось распознать токен.")
    me, _ = devbot.call(token, "getMe")
    if not isinstance(me, dict) or not me.get("is_bot") or me.get("username", "").lower() != BOT:
        raise SystemExit("Telegram не подтвердил нужного бота.")
    hook, _ = devbot.call(token, "getWebhookInfo")
    if not isinstance(hook, dict) or hook.get("url") != "":
        raise SystemExit("Привязка остановлена. Не удалось подтвердить отсутствие webhook.")
    code = f"{secrets.randbelow(10**10):010d}"
    dialog(f"Отправьте эти 10 цифр в личный чат @mvnby_dev_bot в Telegram.\\n\\n{code}"
           "\\n\\nЗатем нажмите «Продолжить». Код в чат Codex не присылайте.")
    updates, _ = devbot.call(token, "getUpdates", timeout=0, limit=100)
    chat = recipient(updates, code)
    if not chat:
        raise SystemExit("Не найден однозначный ответ в личном чате.")
    command = ["/usr/bin/ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
               "-oConnectTimeout=12", "-oForwardAgent=no"]
    if os.environ.get("HONOR_CONTROL_PATH"):
        command.extend(["-S", os.environ["HONOR_CONTROL_PATH"]])
    command.extend(["mvn-api-by", "/usr/bin/python3 -I -c " + shlex.quote(STORE)])
    result = subprocess.run(command, input=json.dumps({"token": token, "chat": chat}).encode(),
                            capture_output=True, timeout=30)
    if result.returncode:
        raise SystemExit("Проверьте доступ по SSH и состояние файла на BY.")
    print("Private DevBot destination provisioned.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("Не удалось завершить привязку. Проверьте соединение и состояние файла на BY.")
