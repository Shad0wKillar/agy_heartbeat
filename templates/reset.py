"""Inspect the active 5-hour and weekly quota buckets for a target ('gemini' or 'claude')
as '<state> <epoch> <iso> <remaining>' via agy usage --json.

States:
- active            : 5-hour window is active (remaining_fraction < 1.0 with reset_time)
- ready             : 5-hour window is not active and weekly quota remains -> ping now
- weekly_exhausted  : this group's weekly quota is exhausted (or 5h bucket is disabled);
                      epoch/iso/remaining report the group's weekly reset so ping.sh can
                      wait without failing or blocking the other model group.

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
    "gemini": ("gemini-5h", "gemini-weekly", "Gemini Models"),
    "claude": ("3p-5h", "3p-weekly", "Claude and GPT models"),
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


def inspect_target(payload: dict, target: str) -> tuple[str, int, str, float]:
    bucket_5h_id, bucket_weekly_id, group_name = TARGETS[target]
    groups = ((payload.get("command") or {}).get("data") or {}).get("groups") or []

    bucket_5h = None
    bucket_weekly = None
    for group in groups:
        buckets = group.get("buckets") or []
        g_name = group.get("name")
        g_5h = None
        g_weekly = None
        for bucket in buckets:
            bid = bucket.get("id")
            win = bucket.get("window")
            if bid == bucket_5h_id or (g_name == group_name and win == "5h"):
                g_5h = bucket
            elif bid == bucket_weekly_id or (g_name == group_name and win == "weekly"):
                g_weekly = bucket
        if g_5h is not None or g_weekly is not None:
            bucket_5h = g_5h
            bucket_weekly = g_weekly
            break

    weekly_remaining = None
    weekly_reset_time = ""
    if bucket_weekly is not None:
        raw_wr = bucket_weekly.get("remaining_fraction")
        if raw_wr is not None:
            weekly_remaining = float(raw_wr)
        weekly_reset_time = bucket_weekly.get("reset_time") or ""

    is_5h_disabled = bool(bucket_5h and bucket_5h.get("disabled"))
    is_weekly_exhausted = weekly_remaining is not None and weekly_remaining <= 0.0

    if is_5h_disabled or is_weekly_exhausted:
        weekly_epoch = parse_iso_epoch(weekly_reset_time) if weekly_reset_time else 0
        iso = weekly_reset_time or "none"
        rem = weekly_remaining if weekly_remaining is not None else 0.0
        return ("weekly_exhausted", weekly_epoch, iso, rem)

    if bucket_5h is None:
        raise LookupError(f"{bucket_5h_id} bucket not found in agy usage output")

    remaining = bucket_5h.get("remaining_fraction")
    if remaining is None:
        remaining = 1.0
    remaining_f = float(remaining)
    reset_time = bucket_5h.get("reset_time") or ""
    if remaining_f >= 1.0 or not reset_time:
        return ("ready", 0, "none", remaining_f)
    epoch = parse_iso_epoch(reset_time)
    return ("active", epoch, reset_time, remaining_f)


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else "gemini"
    if target not in TARGETS:
        sys.stderr.write(f"unknown target: {target}\n")
        return 2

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

    try:
        state, epoch, iso, remaining = inspect_target(payload, target)
    except LookupError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1

    print(f"{state} {epoch} {iso} {remaining:.6f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
