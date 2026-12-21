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
)] + ["belzakupki:goszakupki:scan:v1:0:feed"]

# No lease tokens, tender details or credentials. All sites refer to one instant.
READ = """
local result = {}
for i=1,#KEYS-1,3 do
    local status = redis.pcall('HMGET', KEYS[i+2], 'state', 'last_success_at')
    table.insert(result, {redis.call('EXISTS',KEYS[i]), redis.call('EXISTS',KEYS[i+1]),
                          status[1] or false, status[2] or false})
end
local function read_page()
    local cursor = redis.call('GET',KEYS[#KEYS])
    if cursor then
        local parsed = cjson.decode(cursor)
        for _,value in pairs(parsed.queries) do
            return tonumber(value.page or 1), tonumber(parsed.last_gap)
        end
    end
end
local ok, page, last_gap = pcall(read_page)
table.insert(result, ok and page or 0)
table.insert(result, ok and last_gap or 0)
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
        if not isinstance(rows, list) or len(rows) != len(SOURCES) + 2:
            return None
        gap = rows.pop()
        if type(gap) is not int or gap < 0:
            gap = 0
        page = rows.pop()
        if type(page) is not int or not 0 <= page <= 60:
            page = 0
        return dict(zip(SOURCES, rows), page=page, last_gap=gap)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


if __name__ == "__main__":
    data = snapshot()
    with tempfile.NamedTemporaryFile(dir=RESULT.parent, delete=False) as f:
        f.write(json.dumps(data).encode("ascii"))
        os.fchmod(f.fileno(), 0o644)
    os.replace(f.name, RESULT)
