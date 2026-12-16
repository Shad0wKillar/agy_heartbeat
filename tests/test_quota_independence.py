import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = REPO_ROOT / "templates"


def load_reset_module():
    spec = importlib.util.spec_from_file_location("agy_reset", TEMPLATES_DIR / "reset.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def iso_at(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_usage_payload(
    *,
    gemini_weekly_rem=0.95,
    gemini_weekly_reset="",
    gemini_5h_rem=1.0,
    gemini_5h_reset="",
    gemini_5h_disabled=False,
    claude_weekly_rem=0.95,
    claude_weekly_reset="",
    claude_5h_rem=1.0,
    claude_5h_reset="",
    claude_5h_disabled=False,
):
    g5 = {
        "id": "gemini-5h",
        "window": "5h",
        "remaining_fraction": gemini_5h_rem,
    }
    if gemini_5h_reset:
        g5["reset_time"] = gemini_5h_reset
    if gemini_5h_disabled:
        g5["disabled"] = True

    c5 = {
        "id": "3p-5h",
        "window": "5h",
        "remaining_fraction": claude_5h_rem,
    }
    if claude_5h_reset:
        c5["reset_time"] = claude_5h_reset
    if claude_5h_disabled:
        c5["disabled"] = True

    return {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": gemini_weekly_rem,
                                "reset_time": gemini_weekly_reset,
                            },
                            g5,
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": claude_weekly_rem,
                                "reset_time": claude_weekly_reset,
                            },
                            c5,
                        ],
                    },
                ]
            },
        },
    }


MOCK_AGY_SCRIPT = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state_file = Path(os.environ["MOCK_STATE_FILE"])
log_file = Path(os.environ["MOCK_CALL_LOG"])
state = json.loads(state_file.read_text(encoding="utf-8"))
args = sys.argv[1:]

with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")

if args[:2] == ["usage", "--json"]:
    queue = state.get("usage_queue")
    if queue:
        payload = queue.pop(0)
        state["usage"] = payload
        state_file.write_text(json.dumps(state), encoding="utf-8")
    else:
        payload = state["usage"]
    print(json.dumps(payload))
    raise SystemExit(0)

if args[:2] == ["conversations", "clean"]:
    raise SystemExit(0)

if "--model" in args:
    model = args[args.index("--model") + 1]
    fail_models = state.get("fail_models", {})
    if model in fail_models:
        if "post_fail_usage" in state:
            state["usage"] = state.pop("post_fail_usage")
            state_file.write_text(json.dumps(state), encoding="utf-8")
        print(json.dumps({"status": "ERROR", "error": fail_models[model]}))
        raise SystemExit(3)

    # Simulate a successful ping activating the target group's 5h bucket
    post_usage = state.get("post_ping_usage", {}).get(model)
    if post_usage is not None:
        state["usage"] = post_usage
        state_file.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps({"conversation_id": "conv-test-123", "status": "SUCCESS", "response": "hi"}))
    raise SystemExit(0)

raise SystemExit(2)
"""


class ResetInspectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reset = load_reset_module()

    def test_claude_weekly_exhausted_does_not_affect_gemini(self):
        now = int(time.time())
        c_wk = now + 36000
        payload = make_usage_payload(
            gemini_weekly_rem=0.99,
            gemini_weekly_reset=iso_at(now + 500000),
            gemini_5h_rem=1.0,
            claude_weekly_rem=0.0,
            claude_weekly_reset=iso_at(c_wk),
            claude_5h_rem=1.0,
            claude_5h_disabled=True,
        )
        self.assertEqual(self.reset.inspect_target(payload, "gemini"), ("ready", 0, "none", 1.0))
        self.assertEqual(
            self.reset.inspect_target(payload, "claude"),
            ("weekly_exhausted", c_wk, iso_at(c_wk), 0.0),
        )

    def test_gemini_weekly_exhausted_does_not_affect_claude(self):
        now = int(time.time())
        g_wk = now + 7200
        c_5h = now + 18000
        payload = make_usage_payload(
            gemini_weekly_rem=0.0,
            gemini_weekly_reset=iso_at(g_wk),
            gemini_5h_rem=1.0,
            gemini_5h_disabled=True,
            claude_weekly_rem=0.80,
            claude_weekly_reset=iso_at(now + 400000),
            claude_5h_rem=0.994,
            claude_5h_reset=iso_at(c_5h),
        )
        self.assertEqual(
            self.reset.inspect_target(payload, "gemini"),
            ("weekly_exhausted", g_wk, iso_at(g_wk), 0.0),
        )
        self.assertEqual(
            self.reset.inspect_target(payload, "claude"),
            ("active", c_5h, iso_at(c_5h), 0.994),
        )

    def test_weekly_zero_without_disabled_flag_still_weekly_exhausted(self):
        now = int(time.time())
        g_wk = now + 5000
        payload = make_usage_payload(
            gemini_weekly_rem=0.0,
            gemini_weekly_reset=iso_at(g_wk),
            gemini_5h_rem=1.0,
            gemini_5h_disabled=False,
        )
        self.assertEqual(
            self.reset.inspect_target(payload, "gemini"),
            ("weekly_exhausted", g_wk, iso_at(g_wk), 0.0),
        )


class PingEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agy-hb-test-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        shutil.copyfile(TEMPLATES_DIR / "ping.sh", self.tmp / "ping.sh")
        shutil.copyfile(TEMPLATES_DIR / "reset.py", self.tmp / "reset.py")
        os.chmod(self.tmp / "ping.sh", 0o700)
        os.chmod(self.tmp / "reset.py", 0o600)

        self.mock_agy = self.tmp / "mock_agy"
        self.mock_agy.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
        os.chmod(self.mock_agy, 0o700)

        self.state_file = self.tmp / "mock_state.json"
        self.call_log = self.tmp / "mock_calls.jsonl"
        self.call_log.write_text("", encoding="utf-8")

        (self.tmp / "account.env").write_text(
            f"AGY_HOME={self.tmp / 'home'}\n"
            f"AGY_BIN={self.mock_agy}\n"
            "AGY_GEMINI_MODEL=gemini-4-neon-low\n"
            "AGY_CLAUDE_MODEL=claude-sonnet-5-5-low\n"
            "AGY_PROMPT=hi\n",
            encoding="utf-8",
        )
        (self.tmp / "home").mkdir()

    def run_ping(self, state: dict, extra_args=None) -> subprocess.CompletedProcess:
        self.state_file.write_text(json.dumps(state), encoding="utf-8")
        env = os.environ.copy()
        env["MOCK_STATE_FILE"] = str(self.state_file)
        env["MOCK_CALL_LOG"] = str(self.call_log)
        env["PING_DETACHED"] = "1"
        cmd = [str(self.tmp / "ping.sh")] + (extra_args or [])
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)

    def read_calls(self):
        return [json.loads(line) for line in self.call_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_claude_weekly_exhausted_gemini_still_rolls(self):
        now = int(time.time())
        c_wk = now + 10 * 3600  # 10h away (> 4h recheck cap)
        g_5h = now + 5 * 3600

        initial = make_usage_payload(
            gemini_weekly_rem=0.99,
            gemini_weekly_reset=iso_at(now + 5 * 86400),
            gemini_5h_rem=1.0,
            claude_weekly_rem=0.0,
            claude_weekly_reset=iso_at(c_wk),
            claude_5h_rem=1.0,
            claude_5h_disabled=True,
        )
        after_gemini_ping = make_usage_payload(
            gemini_weekly_rem=0.989,
            gemini_weekly_reset=iso_at(now + 5 * 86400),
            gemini_5h_rem=0.99,
            gemini_5h_reset=iso_at(g_5h),
            claude_weekly_rem=0.0,
            claude_weekly_reset=iso_at(c_wk),
            claude_5h_rem=1.0,
            claude_5h_disabled=True,
        )
        # Seed a stale claude retry file to ensure it gets cleaned up
        (self.tmp / "ping-retry.claude").write_text(str(now - 3600) + "\n", encoding="utf-8")

        res = self.run_ping({
            "usage": initial,
            "post_ping_usage": {"gemini-4-neon-low": after_gemini_ping},
            "fail_models": {"claude-sonnet-5-5-low": "Third-party quota reached"},
        })
        self.assertEqual(res.returncode, 0, res.stderr)

        calls = self.read_calls()
        pinged_models = [c[c.index("--model") + 1] for c in calls if "--model" in c]
        self.assertEqual(pinged_models, ["gemini-4-neon-low"])

        log_text = (self.tmp / "keepalive.log").read_text(encoding="utf-8")
        self.assertIn("OK  [gemini] model=gemini-4-neon-low", log_text)
        self.assertIn("OK  [claude] weekly limit exhausted; waiting for weekly reset=", log_text)
        self.assertNotIn("FAIL", log_text)
        self.assertFalse((self.tmp / "ping-retry.claude").exists())

        next_gemini = int((self.tmp / "next-run.gemini").read_text().strip())
        next_claude = int((self.tmp / "next-run.claude").read_text().strip())
        self.assertEqual(next_gemini, g_5h + 60)
        # Capped at ~4h so Noroshi stays fresh
        self.assertGreaterEqual(next_claude, now + 14390)
        self.assertLessEqual(next_claude, now + 14460)

    def test_gemini_weekly_exhausted_claude_still_rolls(self):
        now = int(time.time())
        g_wk = now + 2 * 3600  # 2h away (< 4h cap -> should wake at g_wk + 60)
        c_5h = now + 5 * 3600

        initial = make_usage_payload(
            gemini_weekly_rem=0.0,
            gemini_weekly_reset=iso_at(g_wk),
            gemini_5h_rem=1.0,
            gemini_5h_disabled=True,
            claude_weekly_rem=0.85,
            claude_weekly_reset=iso_at(now + 4 * 86400),
            claude_5h_rem=1.0,
        )
        after_claude_ping = make_usage_payload(
            gemini_weekly_rem=0.0,
            gemini_weekly_reset=iso_at(g_wk),
            gemini_5h_rem=1.0,
            gemini_5h_disabled=True,
            claude_weekly_rem=0.849,
            claude_weekly_reset=iso_at(now + 4 * 86400),
            claude_5h_rem=0.994,
            claude_5h_reset=iso_at(c_5h),
        )

        res = self.run_ping({
            "usage": initial,
            "post_ping_usage": {"claude-sonnet-5-5-low": after_claude_ping},
            "fail_models": {"gemini-4-neon-low": "Gemini quota reached"},
        })
        self.assertEqual(res.returncode, 0, res.stderr)

        calls = self.read_calls()
        pinged_models = [c[c.index("--model") + 1] for c in calls if "--model" in c]
        self.assertEqual(pinged_models, ["claude-sonnet-5-5-low"])

        log_text = (self.tmp / "keepalive.log").read_text(encoding="utf-8")
        self.assertIn("OK  [gemini] weekly limit exhausted; waiting for weekly reset=", log_text)
        self.assertIn("OK  [claude] model=claude-sonnet-5-5-low", log_text)
        self.assertNotIn("FAIL", log_text)

        next_gemini = int((self.tmp / "next-run.gemini").read_text().strip())
        next_claude = int((self.tmp / "next-run.claude").read_text().strip())
        self.assertEqual(next_gemini, g_wk + 60)
        self.assertEqual(next_claude, c_5h + 60)

    def test_force_now_skips_weekly_exhausted_and_pings_available(self):
        now = int(time.time())
        c_wk = now + 3600
        g_5h = now + 5 * 3600

        initial = make_usage_payload(
            gemini_weekly_rem=0.90,
            gemini_weekly_reset=iso_at(now + 3 * 86400),
            gemini_5h_rem=0.99,
            gemini_5h_reset=iso_at(g_5h),
            claude_weekly_rem=0.0,
            claude_weekly_reset=iso_at(c_wk),
            claude_5h_rem=1.0,
            claude_5h_disabled=True,
        )
        res = self.run_ping(
            {
                "usage": initial,
                "post_ping_usage": {"gemini-4-neon-low": initial},
                "fail_models": {"claude-sonnet-5-5-low": "Third-party quota reached"},
            },
            extra_args=["--now"],
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = self.read_calls()
        pinged_models = [c[c.index("--model") + 1] for c in calls if "--model" in c]
        self.assertEqual(pinged_models, ["gemini-4-neon-low"])

    def test_race_condition_weekly_exhausted_on_ping_failure(self):
        now = int(time.time())
        c_wk = now + 3600
        g_5h = now + 5 * 3600

        initial = make_usage_payload(
            gemini_weekly_rem=0.90,
            gemini_weekly_reset=iso_at(now + 3 * 86400),
            gemini_5h_rem=0.99,
            gemini_5h_reset=iso_at(g_5h),
            claude_weekly_rem=0.0001,
            claude_weekly_reset=iso_at(c_wk),
            claude_5h_rem=1.0,
        )
        after_fail = make_usage_payload(
            gemini_weekly_rem=0.90,
            gemini_weekly_reset=iso_at(now + 3 * 86400),
            gemini_5h_rem=0.99,
            gemini_5h_reset=iso_at(g_5h),
            claude_weekly_rem=0.0,
            claude_weekly_reset=iso_at(c_wk),
            claude_5h_rem=1.0,
            claude_5h_disabled=True,
        )
        res = self.run_ping({
            "usage": initial,
            "fail_models": {"claude-sonnet-5-5-low": "Third-party quota reached"},
            "post_fail_usage": after_fail,
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        log_text = (self.tmp / "keepalive.log").read_text(encoding="utf-8")
        self.assertIn("OK  [claude] weekly limit exhausted; waiting for weekly reset=", log_text)
        self.assertNotIn("FAIL", log_text)


if __name__ == "__main__":
    unittest.main()
