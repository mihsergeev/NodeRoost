import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


WATCHDOG = Path(__file__).resolve().parents[2] / "ops" / "panel-watchdog.sh"


@unittest.skipUnless(sys.platform == "linux" and shutil.which("flock"), "requires Linux flock")
class TestPanelWatchdog(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.heartbeat = root / "heartbeat"
        self.state = root / "watchdog.state"
        self.deliveries = root / "deliveries"
        self.script = root / WATCHDOG.name
        self.script.write_text(
            WATCHDOG.read_text(encoding="utf-8").replace(
                "STATE=/lib65/noderoost/watchdog.state\n", f'STATE="{self.state}"\n'
            ).replace("SPARE=/run/", f"SPARE={root}/spare-").replace("LOCK=/run/", f"LOCK={root}/"),
            encoding="utf-8",
        )
        (root / "send-host-alert.py").write_text(
            "import os, sys\n"
            "with open(os.environ['TEST_DELIVERIES'], 'a', encoding='utf-8') as stream:\n"
            "    stream.write(sys.stdin.read() + '\\n')\n"
            "raise SystemExit(int(os.environ['TEST_SEND_RESULT']))\n",
            encoding="utf-8",
        )
        self.env = dict(
            os.environ,
            NODEROOST_APP=str(root),
            NODEROOST_HEARTBEAT=str(self.heartbeat),
            NODEROOST_WD_STRIKES="2",
            NODEROOST_HB_MAX_AGE="600",
            TEST_DELIVERIES=str(self.deliveries),
        )

    def tick(self, alerts_ok, *, send_result=1, age=0, delay=None):
        extra = "" if delay is None else f"down_delay={delay}\n"
        self.heartbeat.write_text(
            f"ts={int(time.time()) - age}\npanel=example.invalid\nalerts_ok={alerts_ok}\n{extra}",
            encoding="utf-8",
        )
        subprocess.run(
            ["bash", str(self.script)],
            env=dict(self.env, TEST_SEND_RESULT=str(send_result)),
            capture_output=True,
            check=True,
            timeout=5,
        )

    def test_pulse_from_the_future_is_a_problem(self):
        """Часы ушли назад: пульс мертвой панели выглядел свежим."""
        for _ in range(2):
            self.tick(1, age=-3600, send_result=0)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("проверьте часы", self.messages()[0])
        self.assertEqual((self.state.parent / "noderoost-watchdog.lock").stat().st_mode & 0o777, 0o600)

    def test_full_disk_does_not_silence_the_alert(self):
        """Счетчик проверок не записывался, и каждая снова была первой."""
        real = shutil.which("mktemp")
        fake = self.state.parent / "bin" / "mktemp"
        fake.parent.mkdir()
        fake.write_text(f'#!/bin/sh\ncase "$1" in *spare-*) exec {real} "$1";; esac\nexit 1\n', encoding="utf-8")
        fake.chmod(0o755)
        path = self.env["PATH"]
        self.env["PATH"] = f"{fake.parent}{os.pathsep}{path}"
        for _ in range(4):
            self.tick(1, age=3600, send_result=0)
        self.assertEqual(len(self.messages()), 1)
        self.env["PATH"] = path  # место появилось
        self.tick(1, send_result=0)
        self.assertEqual(len(self.messages()), 2)
        self.assertFalse(list(self.state.parent.glob("spare-*")))

    def test_read_only_root_does_not_silence_the_alert(self):
        """После сбоя диска корень только для чтения: замок не создавался, и сторож выходил."""
        text = self.script.read_text(encoding="utf-8")
        self.script.write_text(text.replace(f'STATE="{self.state}"', "STATE=/proc/none/watchdog.state"), encoding="utf-8")
        for _ in range(3):
            self.tick(1, age=3600, send_result=0)
        self.assertEqual(len(self.messages()), 1)

    def messages(self):
        return self.deliveries.read_text(encoding="utf-8").splitlines() if self.deliveries.exists() else []

    def test_channel_failure_and_recovery_are_sent_once_even_without_ack(self):
        self.tick(0)
        self.assertEqual(self.messages(), [])
        for _ in range(100):
            self.tick(0)
        self.assertEqual(len(self.messages()), 1)
        for _ in range(4):
            self.tick(1)
        self.assertEqual(len(self.messages()), 2)
        self.assertIn("канал алертов снова работает", self.messages()[1])
        self.tick(0)
        self.tick(0)
        self.assertEqual(len(self.messages()), 3)

    def test_channel_sends_one_notice_and_recovery_when_accepted(self):
        for _ in range(6):
            self.tick(0, send_result=0)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("проверка канала алертов не прошла", self.messages()[0])
        for _ in range(4):
            self.tick(1, send_result=0)
        self.assertEqual(len(self.messages()), 2)
        self.assertIn("канал алертов снова работает", self.messages()[1])

    def test_panel_down_still_retries_after_channel_problem(self):
        self.tick(0)
        self.tick(0)
        self.tick(0, age=700)
        self.tick(0, age=700, send_result=0)
        self.tick(0, age=700, send_result=0)
        self.assertEqual(len(self.messages()), 3)
        self.assertIn("панель молчит", self.messages()[1])
        self.tick(1, send_result=0)
        self.assertIn("панель снова в норме", self.messages()[-1])
        self.assertEqual(len(self.messages()), 4)

    def test_overlapping_run_leaves_pending_transition_to_lock_owner(self):
        import fcntl

        self.tick(0)
        with (self.state.parent / "noderoost-watchdog.lock").open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.tick(0)
        self.assertEqual(self.messages(), [])
        self.tick(0)
        self.assertEqual(len(self.messages()), 1)

    def backdate_problem(self, seconds):
        lines = self.state.read_text(encoding="utf-8").splitlines()
        lines[2] = str(int(time.time()) - seconds)
        self.state.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_delay_hides_short_channel_failure_and_its_recovery(self):
        for _ in range(6):
            self.tick(0, delay=30, send_result=0)
        self.assertEqual(self.messages(), [])
        self.tick(1, delay=30, send_result=0)
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.state.read_text(encoding="utf-8").splitlines()[2], "0")

    def test_delay_alerts_when_problem_lasts_longer(self):
        self.tick(0, delay=30, send_result=0)
        self.tick(0, delay=30, send_result=0)
        self.assertEqual(self.messages(), [])
        self.backdate_problem(31 * 60)
        self.tick(0, delay=30, send_result=0)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("проверка канала алертов не прошла", self.messages()[0])
        self.tick(1, delay=30, send_result=0)
        self.assertIn("канал алертов снова работает", self.messages()[-1])

    def test_delay_counts_panel_silence_from_last_heartbeat(self):
        self.tick(1, age=700, delay=30, send_result=0)
        self.tick(1, age=700, delay=30, send_result=0)
        self.assertEqual(self.messages(), [])
        self.tick(1, age=31 * 60, delay=30, send_result=0)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("панель молчит", self.messages()[0])

    def test_delay_from_heartbeat_is_digits_only(self):
        marker = Path(self.state).with_name("pwned")
        for delay in (f"$(touch {marker})", "x[$(touch " + str(marker) + ")]", "0030"):
            self.tick(0, delay=delay, send_result=0)
        self.assertFalse(marker.exists())

    def test_legacy_two_line_state_is_accepted(self):
        self.state.write_text("ok\n1\n", encoding="utf-8")
        self.tick(0, send_result=0)
        self.assertEqual(len(self.messages()), 1)
