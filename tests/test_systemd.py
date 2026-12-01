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
from lazydrive.config import AppConfig, BackupEntry  # noqa: E402
from lazydrive.os_runner import CmdResult, CommandLog  # noqa: E402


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
        self.assertEqual(st["folder_timers"], {})

    def test_custom_intervals_weekday_oncalendar_and_percent_escape(self) -> None:
        ok1, _ = systemd.set_backup_schedule("every:30m", "/usr/local/bin/lazydrive")
        self.assertTrue(ok1)
        timer_text = (systemd.systemd_user_dir() / systemd.BACKUP_TIMER).read_text(encoding="utf-8")
        self.assertIn("OnBootSec=30m", timer_text)
        self.assertIn("OnUnitActiveSec=30m", timer_text)

        ok2, _ = systemd.set_backup_schedule("Mon,Wed,Fri 14:00", "/usr/local/bin/lazydrive")
        self.assertTrue(ok2)
        timer_text2 = (systemd.systemd_user_dir() / systemd.BACKUP_TIMER).read_text(encoding="utf-8")
        self.assertIn("OnCalendar=Mon,Wed,Fri *-*-* 14:00:00", timer_text2)

        svc_text = systemd.render_backup_service("/opt/100%/lazydrive", folder_name="Docs 100%")
        self.assertIn("100%%", svc_text)
        self.assertIn('backup run --folder "Docs 100%%" --notify', svc_text)

    def test_per_folder_collision_safe_sync_cleanup_and_status(self) -> None:
        t_a = systemd.folder_timer_name("Meu Projeto")
        t_b = systemd.folder_timer_name("Meu_Projeto")
        self.assertNotEqual(t_a, t_b)

        # Cria unit obsoleto prévio
        unit_dir = systemd.systemd_user_dir()
        stale_timer = unit_dir / "lazydrive-backup-stale-00000000.timer"
        stale_svc = unit_dir / "lazydrive-backup-stale-00000000.service"
        unit_dir.mkdir(parents=True, exist_ok=True)
        stale_timer.write_text("[Timer]\n", encoding="utf-8")
        stale_svc.write_text("[Service]\n", encoding="utf-8")

        cfg = AppConfig(
            schedule="daily",
            backups=[
                BackupEntry(source="/tmp/a", name="Meu Projeto", schedule="every:4h", enabled=True),
                BackupEntry(source="/tmp/b", name="Meu_Projeto", schedule="Mon..Fri 09:30", enabled=True),
                BackupEntry(source="/tmp/c", name="Desativada", schedule="hourly", enabled=False),
            ],
        )

        class FakeRunner:
            def __init__(self) -> None:
                self.log = CommandLog()

            def run(self, cmd, timeout=None, check=False, label=""):
                args = cmd[2:]
                out = ""
                if args == ["--version"]:
                    out = "systemd 262"
                elif args and args[0] == "show":
                    out = (
                        f"Id={systemd.BACKUP_TIMER}\nActiveState=active\nUnitFileState=enabled\nNextElapseUSecRealtime=Tomorrow\n\n"
                        f"Id={t_a}\nActiveState=active\nUnitFileState=enabled\nNextElapseUSecRealtime=In 4h\n"
                    )
                self.log.record(cmd, 0, 0.001, label=label)
                return CmdResult(0, out, "", 0.001)

            def run_streaming(self, cmd, on_line=None, cancel_event=None, label=""):
                return 0, []

            def run_interactive(self, cmd, label=""):
                return 0

        systemd._run_systemctl = self._orig_run  # testa integração real com CommandRunner
        runner = FakeRunner()
        ok, _ = systemd.sync_all_schedules(cfg, "/usr/local/bin/lazydrive", runner=runner)
        self.assertTrue(ok)
        self.assertTrue((unit_dir / t_a).exists())
        self.assertTrue((unit_dir / t_b).exists())
        self.assertFalse((unit_dir / systemd.folder_timer_name("Desativada")).exists())
        self.assertFalse(stale_timer.exists())
        self.assertFalse(stale_svc.exists())
        self.assertTrue(any("disable" in e.cmd for e in runner.log.entries()))

        st = systemd.get_systemd_status(cfg=cfg, runner=runner)
        self.assertIn("Meu Projeto", st["folder_timers"])
        self.assertTrue(st["folder_timers"]["Meu Projeto"]["active"])
        self.assertEqual(st["folder_timers"]["Meu Projeto"]["schedule"], "every:4h")


if __name__ == "__main__":
    unittest.main()
