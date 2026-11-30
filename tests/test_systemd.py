"""Testes para lazydrive.systemd."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lazydrive import systemd  # noqa: E402
from lazydrive.config import AppConfig  # noqa: E402


class SystemdUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = dict(os.environ)
        base = Path(self._tmp.name)
        os.environ["HOME"] = str(base / "home")
        os.environ["XDG_CONFIG_HOME"] = str(base / "config")
        # Garante que systemctl não toque no systemd real durante testes
        self._orig_run = systemd._run_systemctl
        systemd._run_systemctl = lambda args: (0, "", "")  # type: ignore[assignment]

    def tearDown(self) -> None:
        systemd._run_systemctl = self._orig_run  # type: ignore[assignment]
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_schedule_daily_and_off(self) -> None:
        for interval in ("hourly", "daily", "weekly"):
            ok, _ = systemd.set_backup_schedule(interval, "/usr/local/bin/lazydrive")
            self.assertTrue(ok)
            timer_file = systemd.systemd_user_dir() / systemd.BACKUP_TIMER
            svc_file = systemd.systemd_user_dir() / systemd.BACKUP_SERVICE
            self.assertTrue(timer_file.exists())
            self.assertTrue(svc_file.exists())
            self.assertIn(f"OnCalendar={interval}", timer_file.read_text(encoding="utf-8"))
            self.assertIn("backup run --notify", svc_file.read_text(encoding="utf-8"))

        ok_off, _ = systemd.set_backup_schedule("off", "/usr/local/bin/lazydrive")
        self.assertTrue(ok_off)
        self.assertFalse((systemd.systemd_user_dir() / systemd.BACKUP_TIMER).exists())
        self.assertFalse((systemd.systemd_user_dir() / systemd.BACKUP_SERVICE).exists())

    def test_automount_unit_creation_and_removal(self) -> None:
        cfg = AppConfig(mount_point=str(Path(self._tmp.name) / "GoogleDrive"))
        ok, _ = systemd.set_automount(True, cfg, "/usr/local/bin/lazydrive")
        self.assertTrue(ok)
        svc = systemd.systemd_user_dir() / systemd.MOUNT_SERVICE
        self.assertTrue(svc.exists())
        text = svc.read_text(encoding="utf-8")
        self.assertIn("mount --foreground", text)

        ok2, _ = systemd.set_automount(False, cfg, "/usr/local/bin/lazydrive")
        self.assertTrue(ok2)
        self.assertFalse(svc.exists())

    def test_batched_systemd_status_and_quoting(self) -> None:
        rendered = systemd.render_mount_service("/opt/my bin/lazydrive", Path("/tmp/Google Drive"))
        self.assertIn('"/opt/my bin/lazydrive" mount --foreground', rendered)
        self.assertIn('"/tmp/Google Drive"', rendered)

        def _fake_systemctl(args: list[str]) -> tuple[int, str, str]:
            if args == ["--version"]:
                return 0, "systemd 262", ""
            if args[0] == "show":
                return (
                    0,
                    "Id=lazydrive-backup.timer\n"
                    "ActiveState=active\n"
                    "UnitFileState=enabled\n"
                    "NextElapseUSecRealtime=Mon 2026-12-01 00:00:00\n\n"
                    "Id=lazydrive-mount.service\n"
                    "ActiveState=inactive\n"
                    "UnitFileState=disabled\n"
                    "NextElapseUSecRealtime=\n",
                    "",
                )
            return 1, "", ""

        systemd._run_systemctl = _fake_systemctl  # type: ignore[assignment]
        st = systemd.get_systemd_status()
        self.assertTrue(st["available"])
        self.assertTrue(st["timer"]["active"])
        self.assertTrue(st["timer"]["enabled"])
        self.assertEqual(st["timer"]["next_run"], "Mon 2026-12-01 00:00:00")
        self.assertFalse(st["automount"]["active"])
        self.assertFalse(st["automount"]["enabled"])


if __name__ == "__main__":
    unittest.main()
