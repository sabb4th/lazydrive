"""Testes para lazydrive.config."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lazydrive.config import (  # noqa: E402
    AppConfig,
    AppState,
    BackupEntry,
    config_file,
    load_config,
    load_state,
    save_config,
    save_state,
    validate_bwlimit_spec,
    validate_local_history_limit,
    validate_retention_days,
    validate_retention_max_snapshots,
    validate_schedule_spec,
)


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = dict(os.environ)
        base = Path(self._tmp.name)
        os.environ["HOME"] = str(base / "home")
        os.environ["XDG_CONFIG_HOME"] = str(base / "config")
        os.environ["XDG_STATE_HOME"] = str(base / "state")
        os.environ["XDG_CACHE_HOME"] = str(base / "cache")

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_defaults_when_missing(self) -> None:
        cfg = load_config()
        self.assertEqual(cfg.remote_name, "gdrive")
        self.assertEqual(cfg.mount_point, "~/GoogleDrive")
        self.assertEqual(cfg.backup_mode, "copy")
        self.assertEqual(cfg.schedule, "off")
        self.assertEqual(cfg.backups, [])

    def test_toml_roundtrip_with_special_chars(self) -> None:
        cfg = AppConfig(
            remote_name="meu-drive",
            mount_point="~/Nuvem Google",
            backup_root='Backups "2026"\\Local',
            backup_mode="sync",
            schedule="daily",
            excludes=[".git/**", "*.tmp", 'pasta "com aspas"'],
            backups=[
                BackupEntry(source="/tmp/Meus Docs", name="Meus Docs", mode="copy", enabled=True),
                BackupEntry(source="/tmp/Proj\\A", name="ProjA", mode="sync", enabled=False),
            ],
        )
        save_config(cfg)
        loaded = load_config()
        self.assertEqual(loaded.remote_name, "meu-drive")
        self.assertEqual(loaded.mount_point, "~/Nuvem Google")
        self.assertEqual(loaded.backup_root, 'Backups "2026"\\Local')
        self.assertEqual(loaded.backup_mode, "sync")
        self.assertEqual(loaded.schedule, "daily")
        self.assertEqual(loaded.excludes, [".git/**", "*.tmp", 'pasta "com aspas"'])
        self.assertEqual(len(loaded.backups), 2)
        self.assertEqual(loaded.backups[0].name, "Meus Docs")
        self.assertEqual(loaded.backups[1].source, "/tmp/Proj\\A")
        self.assertFalse(loaded.backups[1].enabled)

    def test_state_persistence_and_history_limit(self) -> None:
        st = AppState(
            last_backup_at="2026-11-30T06:00:00",
            last_backup_ok=True,
            entries={"/tmp/a": {"ok": True}},
            history=[{"i": i} for i in range(30)],
        )
        save_state(st)
        loaded = load_state()
        self.assertEqual(loaded.last_backup_at, "2026-11-30T06:00:00")
        self.assertTrue(loaded.last_backup_ok)
        self.assertEqual(loaded.history[0]["i"], 0)
        self.assertEqual(loaded.entries["/tmp/a"]["ok"], True)

    def test_tuning_fields_clamping_and_backwards_compat(self) -> None:
        cfg_path = config_file()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        # TOML antigo sem campos de tuning
        cfg_path.write_text('remote_name = "gdrive"\nmount_point = "~/GoogleDrive"\n', encoding="utf-8")
        compat = load_config()
        self.assertEqual(compat.transfers, 8)
        self.assertEqual(compat.checkers, 16)
        self.assertEqual(compat.drive_chunk_size, "64M")
        self.assertEqual(compat.drive_pacer_min_sleep, "10ms")
        self.assertEqual(compat.drive_pacer_burst, 200)

        # Clamping de limites
        cfg_path.write_text(
            "transfers = 999\ncheckers = -5\ndrive_pacer_burst = 1\n",
            encoding="utf-8",
        )
        clamped = load_config()
        self.assertEqual(clamped.transfers, 32)
        self.assertEqual(clamped.checkers, 1)
        self.assertEqual(clamped.drive_pacer_burst, 10)

    def test_r3_config_fields_roundtrip_and_history_limit_over_20(self) -> None:
        cfg = AppConfig(
            schedule="Mon,Wed,Fri 14:00",
            bwlimit="08:00,2M 22:00,off",
            bwlimit_file="~/.config/lazydrive/bw.txt",
            mount_bwlimit="5M",
            retention_days=45,
            retention_max_snapshots=15,
            auto_prune=True,
            local_history_limit=50,
            mouse_events=False,
            expand_focused_panel=False,
            backups=[
                BackupEntry(
                    source="/tmp/Docs",
                    name="Docs",
                    mode="sync",
                    enabled=True,
                    schedule="every:30m",
                    excludes=["*.log", 'cache "tmp"/**'],
                )
            ],
        )
        save_config(cfg)
        loaded = load_config()
        self.assertEqual(loaded.schedule, "Mon,Wed,Fri 14:00")
        self.assertEqual(loaded.bwlimit, "08:00,2M 22:00,off")
        self.assertEqual(loaded.bwlimit_file, "~/.config/lazydrive/bw.txt")
        self.assertEqual(loaded.mount_bwlimit, "5M")
        self.assertEqual(loaded.retention_days, 45)
        self.assertEqual(loaded.retention_max_snapshots, 15)
        self.assertTrue(loaded.auto_prune)
        self.assertEqual(loaded.local_history_limit, 50)
        self.assertFalse(loaded.mouse_events)
        self.assertFalse(loaded.expand_focused_panel)
        self.assertEqual(loaded.backups[0].schedule, "every:30m")
        self.assertEqual(loaded.backups[0].excludes, ["*.log", 'cache "tmp"/**'])

        # Histórico com >20 itens respeita local_history_limit=50
        st = AppState(history=[{"i": i} for i in range(75)])
        save_state(st, history_limit=loaded.local_history_limit)
        loaded_st = load_state()
        self.assertEqual(len(loaded_st.history), 50)
        self.assertEqual(loaded_st.history[49]["i"], 49)

    def test_schedule_bwlimit_and_retention_validators(self) -> None:
        self.assertEqual(validate_schedule_spec("off"), "off")
        self.assertEqual(validate_schedule_spec("DAILY"), "daily")
        self.assertEqual(validate_schedule_spec("every: 30 m"), "every:30m")
        self.assertEqual(validate_schedule_spec("every:4h"), "every:4h")
        self.assertEqual(validate_schedule_spec("every:2d"), "every:2d")
        self.assertEqual(validate_schedule_spec("mon,wed,fri 14:00"), "Mon,Wed,Fri 14:00")
        self.assertEqual(validate_schedule_spec("Mon..Fri 9:30"), "Mon..Fri 09:30")
        self.assertEqual(validate_schedule_spec("daily 22:00"), "daily 22:00")
        self.assertEqual(validate_schedule_spec("7:05"), "07:05")
        self.assertEqual(validate_schedule_spec("inherit", allow_inherit=True), "")
        self.assertEqual(validate_schedule_spec("", allow_inherit=True), "")

        for bad in ("", "inherit", "every:0m", "every:2w", "25:00", "Mon 23:60", "Xyz 10:00", "Mon.. 10:00"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                validate_schedule_spec(bad, allow_inherit=False)

        self.assertEqual(validate_bwlimit_spec(""), "")
        self.assertEqual(validate_bwlimit_spec("OFF"), "off")
        self.assertEqual(validate_bwlimit_spec("5M"), "5M")
        self.assertEqual(validate_bwlimit_spec("500k"), "500k")
        self.assertEqual(validate_bwlimit_spec("mon-08:00,2M 22:00,off"), "Mon-08:00,2M 22:00,off")
        for bad_bw in ("0M", "-5M", "5Z", "25:00,2M", "08:00,0M", "Xyz-08:00,2M"):
            with self.assertRaises(ValueError, msg=f"Should reject bwlimit {bad_bw!r}"):
                validate_bwlimit_spec(bad_bw)

        self.assertEqual(validate_retention_days(0), 0)
        self.assertEqual(validate_retention_max_snapshots("10"), 10)
        self.assertEqual(validate_local_history_limit(100), 100)
        with self.assertRaises(ValueError):
            validate_retention_days(-1)
        with self.assertRaises(ValueError):
            validate_retention_max_snapshots(-1)
        with self.assertRaises(ValueError):
            validate_local_history_limit(0)
        with self.assertRaises(ValueError):
            validate_retention_days(True)


if __name__ == "__main__":
    unittest.main()
