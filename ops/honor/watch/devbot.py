"""Small Telegram client for the independent BY availability monitor."""
import http.client
import json
import re


def valid(token: str) -> bool:
    return bool(re.fullmatch(r"[0-9]{5,16}:[a-zA-Z0-9_-]{30,100}", token))


def call(token: str, method: str, **fields) -> tuple[object, int]:
    if not valid(token) or method not in ("getMe", "getWebhookInfo", "getUpdates", "sendMessage"):
        return None, 0
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=8)
    try:
        # No proxy environment, redirects or logged requests.
        conn.request("POST", f"/bot{token}/{method}", json.dumps(fields).encode(),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        data = json.loads(response.read(2 << 20))
        if not isinstance(data, dict):
            return None, 0
        if response.status == 200 and data.get("ok") is True:
            return data.get("result"), 0
        params = data.get("parameters")
        if isinstance(params, dict) and isinstance(params.get("retry_after"), int):
            return None, max(0, params["retry_after"])
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return None, 0


def send(token: str, chat: int, text: str, *, reply_to: int | None = None) -> tuple[bool, int]:
    if type(chat) is not int or chat <= 0:
        return False, 0
    extra = {}
    if type(reply_to) is int and reply_to > 0:
        extra["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    result, delay = call(token, "sendMessage", chat_id=chat, text=text, **extra)
    ok = (isinstance(result, dict) and isinstance(result.get("message_id"), int)
          and result["message_id"] > 0 and isinstance(result.get("chat"), dict)
          and result["chat"].get("id") == chat and result["chat"].get("type") == "private")
    return ok, delay
