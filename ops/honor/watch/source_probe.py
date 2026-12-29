"""One read-only snapshot of collector state, with no site or Telegram requests."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

RESULT = Path("/run/source-watch.result")
SOURCES = ("goszakupki_by", "icetrade_by", "butb_by", "gias_by")
KEYS = [key for site in SOURCES for key in (
    f"belzakupki:{site}:probe-required",
    f"belzakupki:{site}:cooldown",
    f"belzakupki:search:{site}:global",
)] + ["belzakupki:goszakupki:scan:v1:0:feed", "belzakupki:gias:scan:v1:feed"]

# No lease tokens, tender details or credentials. All sites refer to one instant.
READ = """
local result = {}
local codes = {captcha=true, verification=true, login=true, redirect=true,
               listing=true, ["403"]=true, ["429"]=true}
for i=1,#KEYS-2,3 do
    local status = redis.pcall('HMGET', KEYS[i+2], 'state', 'last_success_at')
    local code = redis.pcall('GET', KEYS[i])
    table.insert(result, {redis.call('EXISTS',KEYS[i]), redis.call('EXISTS',KEYS[i+1]),
                          status[1] or false, status[2] or false, codes[code] and code or false})
end
local function read_page(key)
    local cursor = redis.call('GET',key)
    if cursor then
        local parsed = cjson.decode(cursor)
        for _,value in pairs(parsed.queries) do
            return tonumber(value.page or 1), tonumber(parsed.last_gap)
        end
    end
end
for i=#KEYS-1,#KEYS do
    local ok, page, last_gap = pcall(read_page, KEYS[i])
    table.insert(result, ok and page or 0)
    table.insert(result, ok and last_gap or 0)
end
return result
"""


def snapshot():
    try:
        raw = subprocess.run(
            ["/usr/bin/docker", "exec", "belzakupki-redis-1", "redis-cli", "--json",
             "EVAL_RO", READ, str(len(KEYS)), *KEYS],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=8, check=True,
        ).stdout
        if len(raw) > 2048:
            return None
        rows = json.loads(raw)
        if not isinstance(rows, list) or len(rows) != len(SOURCES) + 4:
            return None
        data = dict(zip(SOURCES, rows))
        for site in SOURCES:
            row = data[site]
            if isinstance(row, list) and len(row) == 5:
                code = row.pop()
                if code in ("captcha", "verification", "login", "redirect", "listing", "403", "429"):
                    data[site + "_reason"] = code
        for prefix, (page, gap) in (("", rows[-4:-2]), ("gias_", rows[-2:])):
            data[prefix + "page"] = page if type(page) is int and 0 <= page <= 60 else 0
            data[prefix + "last_gap"] = gap if type(gap) is int and gap >= 0 else 0
        return data
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


if __name__ == "__main__":
    data = snapshot()
    with tempfile.NamedTemporaryFile(dir=RESULT.parent, delete=False) as f:
        f.write(json.dumps(data).encode("ascii"))
        os.fchmod(f.fileno(), 0o644)
    os.replace(f.name, RESULT)
