"""Read ChatGPT quota windows through the local Codex App Server."""

import json
import os
import selectors
import subprocess
import time

from .process import FactoryError


def _read_limits():
    env = {
        name: os.environ[name]
        for name in ("HOME", "PATH", "CODEX_HOME")
        if name in os.environ
    }
    messages = [
        {
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "software_factory", "version": "1"}},
        },
        {"method": "initialized"},
        {"id": 2, "method": "account/rateLimits/read"},
    ]
    with subprocess.Popen(
        ["codex", "app-server", "--listen", "stdio://", "-c", 'forced_login_method="chatgpt"'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    ) as process:
        try:
            request = "".join(json.dumps(message) + "\n" for message in messages)
            process.stdin.write(request.encode())
            process.stdin.flush()
            deadline = time.monotonic() + 5
            buffer = b""
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while (remaining := deadline - time.monotonic()) > 0:
                    if not selector.select(remaining):
                        break
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    buffer += chunk
                    if len(buffer) > 1024 * 1024:
                        break
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        message = json.loads(line)
                        if message.get("id") == 2:
                            return message["result"]
        finally:
            if process.poll() is None:
                process.kill()
    raise FactoryError("chatgpt_quota_unavailable")


def read_quota():
    """Return only the usage percentage and reset time for each reported window."""

    try:
        data = _read_limits()
        single = data.get("rateLimits")
        buckets = data.get("rateLimitsByLimitId") or {single.get("limitId"): single}
        windows = {}
        for bucket, limits in buckets.items():
            for name in ("primary", "secondary"):
                window = limits.get(name)
                if window is None:
                    continue
                used, reset = window["usedPercent"], window.get("resetsAt")
                if type(used) not in (int, float) or not 0 <= used <= 100:
                    raise ValueError()
                if reset is not None and type(reset) is not int:
                    raise ValueError()
                key = f"{bucket}:{name}:{window.get('windowDurationMins')}"
                windows[key] = (used, reset)
        if windows:
            return windows
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    raise FactoryError("chatgpt_quota_unavailable")


def update_usage(previous, windows, now):
    """Accumulate observed increases independently in each quota window."""

    if not windows or previous.keys() - windows.keys():
        raise FactoryError("chatgpt_quota_unavailable")
    updated = {}
    for key, (used, reset) in windows.items():
        old = previous.get(key)
        points = 0
        if old is not None:
            old_reset = old["resets_at"]
            restarted = (
                old_reset is not None
                and reset is not None
                and old_reset <= now
                and reset > old_reset
            )
            increase = used if restarted else max(0, used - old["last_percent"])
            points = old["used_points"] + increase
        updated[key] = {"last_percent": used, "resets_at": reset, "used_points": points}
    return updated


def max_usage(windows):
    """Use the highest window increase since the same usage can affect several windows."""

    return max((window["used_points"] for window in windows.values()), default=0)
