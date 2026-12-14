"""Print the active 5-hour quota reset time for a target ('gemini' or 'claude')
as '<epoch> <iso> <remaining>' via agy usage --json.

Note: agy usage --json can return a rolled-forward placeholder reset_time even when
the 5-hour quota is at 100% (remaining_fraction >= 1.0) and no window is actually active.
Only treat a 5-hour window as active when remaining_fraction < 1.0 and reset_time is set.
"""
from datetime import datetime, timezone
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

TARGETS = {
    "gemini": ("gemini-5h", "Gemini Models"),
    "claude": ("3p-5h", "Claude and GPT models"),
}


def parse_iso_epoch(ts: str) -> int:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def resolve_agy_bin() -> Path:
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        return Path(env_bin).expanduser()
    return Path.home() / ".local/bin/agy"


def kill_proc_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else "gemini"
    if target not in TARGETS:
        sys.stderr.write(f"unknown target: {target}\n")
        return 2
    bucket_id, group_name = TARGETS[target]

    exe = resolve_agy_bin()
    env = os.environ.copy()
    agy_home = env.get("AGY_HOME", "").strip()
    if agy_home:
        env["HOME"] = agy_home
    env["DBUS_SESSION_BUS_ADDRESS"] = ""
    env["SSH_CONNECTION"] = env.get("SSH_CONNECTION") or "1"

    proc = subprocess.Popen(
        [str(exe), "usage", "--json"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )

    def _forward_term(_signum, _frame):
        kill_proc_group(proc)
        raise SystemExit(124)

    signal.signal(signal.SIGTERM, _forward_term)
    signal.signal(signal.SIGINT, _forward_term)

    try:
        stdout, stderr = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        kill_proc_group(proc)
        proc.communicate()
        sys.stderr.write("agy usage timed out\n")
        return 124

    if proc.returncode != 0:
        sys.stderr.write(stderr or stdout)
        return 1
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        sys.stderr.write(f"invalid JSON from agy usage: {exc}\n")
        return 1
    if payload.get("status") != "SUCCESS":
        sys.stderr.write(f"agy usage status={payload.get('status')}\n")
        return 1

    groups = ((payload.get("command") or {}).get("data") or {}).get("groups") or []
    for group in groups:
        for bucket in group.get("buckets") or []:
            if bucket.get("id") == bucket_id or (
                group.get("name") == group_name and bucket.get("window") == "5h"
            ):
                remaining = bucket.get("remaining_fraction")
                if remaining is None:
                    remaining = 1.0
                reset_time = bucket.get("reset_time") or ""
                if float(remaining) >= 1.0 or not reset_time:
                    print(f"0 none {float(remaining):.6f}")
                    return 0
                epoch = parse_iso_epoch(reset_time)
                print(f"{epoch} {reset_time} {float(remaining):.6f}")
                return 0

    sys.stderr.write(f"{bucket_id} bucket not found in agy usage output\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
