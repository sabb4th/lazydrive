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


if __name__ == "__main__":
    unittest.main()
