"""Testes end-to-end do CLI, backup e wrapper rclone com binários mockados."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN_LAZYDRIVE = ROOT / "bin" / "lazydrive"

FAKE_RCLONE = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

log_path = os.environ.get("FAKE_RCLONE_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
if not args:
    sys.exit(0)
cmd = args[0]
if cmd == "version":
    print("rclone v1.75.2-mock")
elif cmd == "listremotes":
    print("gdrive:")
elif cmd == "config" and len(args) >= 2 and args[1] == "dump":
    cid = os.environ.get("FAKE_CLIENT_ID", "")
    print(json.dumps({"gdrive": {"type": "drive", "client_id": cid}}))
elif cmd == "about":
    print(json.dumps({"total": 15 * 1024**3, "used": 3 * 1024**3, "free": 12 * 1024**3}))
elif cmd == "lsjson":
    print(json.dumps([{"Name": "Backups", "IsDir": True, "Size": -1, "ModTime": "2026-11-30T06:00:00Z"}]))
elif cmd == "mount":
    # Simula montagem criando arquivo marcador no log
    sys.exit(0)
elif cmd in ("copy", "sync"):
    print("Transferred: 2 / 2, 100%, 1.2 MiB/s, ETA 0s")
    sys.exit(0)
elif cmd in ("delete", "rmdirs", "purge"):
    sys.exit(0)
"""

FAKE_FUSERMOUNT3 = """#!/usr/bin/env python3
import sys
sys.exit(0)
"""


class CliEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.fake_bin = self.base / "bin"
        self.fake_bin.mkdir()
        self.rclone_log = self.base / "rclone_calls.jsonl"

        rclone_path = self.fake_bin / "rclone"
        rclone_path.write_text(FAKE_RCLONE, encoding="utf-8")
        rclone_path.chmod(rclone_path.stat().st_mode | stat.S_IEXEC)

        fuse_path = self.fake_bin / "fusermount3"
        fuse_path.write_text(FAKE_FUSERMOUNT3, encoding="utf-8")
        fuse_path.chmod(fuse_path.stat().st_mode | stat.S_IEXEC)

        self.home = self.base / "home"
        self.home.mkdir()
        self.docs = self.home / "Documentos"
        self.docs.mkdir()
        (self.docs / "nota.txt").write_text("ola", encoding="utf-8")

        self.env = dict(os.environ)
        self.env["HOME"] = str(self.home)
        self.env["XDG_CONFIG_HOME"] = str(self.base / "config")
        self.env["XDG_STATE_HOME"] = str(self.base / "state")
        self.env["XDG_CACHE_HOME"] = str(self.base / "cache")
        self.env["FAKE_RCLONE_LOG"] = str(self.rclone_log)
        self.env["PATH"] = f"{self.fake_bin}:{self.env.get('PATH', '')}"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *args: str, custom_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(BIN_LAZYDRIVE), *args],
            env=custom_env or self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_status_and_doctor_with_mock_rclone(self) -> None:
        res = self._run_cli("status", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["rclone_installed"])
        self.assertTrue(data["authenticated"])
        self.assertFalse(data["custom_client_id"])
        self.assertEqual(data["remote_name"], "gdrive")

        doc = self._run_cli("doctor")
        self.assertEqual(doc.returncode, 0, doc.stdout)
        self.assertIn("[OK] rclone", doc.stdout)
        self.assertIn("[!!] client_id OAuth", doc.stdout)

        env_cid = dict(self.env)
        env_cid["FAKE_CLIENT_ID"] = "12345.apps.googleusercontent.com"
        doc2 = self._run_cli("doctor", custom_env=env_cid)
        self.assertEqual(doc2.returncode, 0)
        self.assertIn("[OK] client_id OAuth", doc2.stdout)

    def test_mount_creates_strata_bookmark_and_passes_vfs_flags(self) -> None:
        res = self._run_cli("mount")
        self.assertEqual(res.returncode, 0, res.stderr)
        bm = Path(self.env["XDG_CONFIG_HOME"]) / "gtk-3.0" / "bookmarks"
        self.assertTrue(bm.exists())
        self.assertIn("GoogleDrive", bm.read_text(encoding="utf-8"))

        calls = [json.loads(line) for line in self.rclone_log.read_text(encoding="utf-8").splitlines()]
        mount_calls = [c for c in calls if c and c[0] == "mount"]
        self.assertTrue(mount_calls)
        flags = mount_calls[-1]
        self.assertIn("--vfs-cache-mode", flags)
        self.assertIn("--vfs-cache-max-size", flags)
        self.assertIn("--daemon", flags)

        um = self._run_cli("umount")
        self.assertEqual(um.returncode, 0, um.stderr)

    def test_backup_add_list_run_dry_and_remove(self) -> None:
        r_add = self._run_cli("backup", "add", str(self.docs), "--name", "MeusDocs")
        self.assertEqual(r_add.returncode, 0, r_add.stderr)

        r_ls = self._run_cli("backup", "list")
        self.assertEqual(r_ls.returncode, 0)
        self.assertIn("MeusDocs", r_ls.stdout)

        r_single = self._run_cli("backup", str(self.docs))
        self.assertEqual(r_single.returncode, 0, r_single.stderr)
        self.assertIn("Transferred:", r_single.stdout)

        calls = [json.loads(line) for line in self.rclone_log.read_text(encoding="utf-8").splitlines()]
        copy_calls = [c for c in calls if c and c[0] == "copy"]
        self.assertTrue(copy_calls)
        flags = copy_calls[-1]
        self.assertIn("--drive-chunk-size", flags)
        self.assertIn("--drive-pacer-min-sleep", flags)
        self.assertIn("--use-mmap", flags)
        self.assertIn("--transfers", flags)
        self.assertIn("--checkers", flags)

        r_dry = self._run_cli("backup", "run", "--dry-run")
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)

        r_rm = self._run_cli("backup", "remove", "MeusDocs")
        self.assertEqual(r_rm.returncode, 0, r_rm.stderr)

    def test_backup_guards_and_log_rotation(self) -> None:
        sys.path.insert(0, str(ROOT))
        old_env = dict(os.environ)
        try:
            os.environ.update(self.env)
            from lazydrive import backup as backup_mod
            from lazydrive import rclone as rclone_mod
            from lazydrive.config import AppConfig, logs_dir

            cfg = AppConfig(mount_point=str(self.home / "GoogleDrive"))
            mp = self.home / "GoogleDrive"
            mp.mkdir(parents=True)
            with self.assertRaises(ValueError):
                backup_mod.add_backup_folder(cfg, str(mp))

            other_dir = self.home / "Outros"
            other_dir.mkdir()
            backup_mod.add_backup_folder(cfg, str(self.docs), name="SharedName")
            with self.assertRaises(ValueError):
                backup_mod.add_backup_folder(cfg, str(other_dir), name="SharedName")
            with self.assertRaises(ValueError):
                backup_mod.add_backup_folder(cfg, str(other_dir), name="../bad")

            # Log rotation
            ldir = logs_dir()
            ldir.mkdir(parents=True, exist_ok=True)
            log_file = ldir / "backup.log"
            log_file.write_bytes(b"x" * (5 * 1024 * 1024 + 10))
            backup_mod._append_backup_log("header", ["line1"])
            self.assertTrue((ldir / "backup.log.1").exists())
            self.assertLess(log_file.stat().st_size, 1024)

            # _safe_resolve não quebra com symlink quebrado
            broken = self.base / "broken_link"
            broken.symlink_to(self.base / "nonexistent_target")
            resolved = rclone_mod._safe_resolve(broken)
            self.assertIsInstance(resolved, Path)
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_missing_rclone_message(self) -> None:
        env_no_rclone = dict(self.env)
        env_no_rclone["PATH"] = "/nonexistent"
        res = self._run_cli("status", custom_env=env_no_rclone)
        self.assertEqual(res.returncode, 0)
        self.assertIn("sudo pacman -S rclone", res.stdout)

    def test_r3_cli_subcommands_end_to_end(self) -> None:
        other = self.home / "Fotos"
        other.mkdir()
        (other / "pic.jpg").write_text("img", encoding="utf-8")

        self.assertEqual(self._run_cli("backup", "add", str(self.docs), "--name", "Docs").returncode, 0)
        self.assertEqual(self._run_cli("backup", "add", str(other), "--name", "Fotos").returncode, 0)

        # Config CLI
        r_cfg = self._run_cli(
            "backup",
            "config",
            "--bwlimit",
            "5M",
            "--mount-bwlimit",
            "2M",
            "--retention-days",
            "14",
            "--retention-max",
            "5",
            "--auto-prune",
            "on",
            "--history-limit",
            "50",
        )
        self.assertEqual(r_cfg.returncode, 0, r_cfg.stderr)
        self.assertIn("bwlimit                 : 5M", r_cfg.stdout)

        r_cfg_show = self._run_cli("backup", "config", "show")
        self.assertEqual(r_cfg_show.returncode, 0)
        self.assertIn("auto_prune              : on", r_cfg_show.stdout)

        # Exclude CLI (global + per-folder)
        self.assertEqual(self._run_cli("backup", "exclude", "add", "*.iso").returncode, 0)
        self.assertEqual(
            self._run_cli("backup", "exclude", "add", "*.raw", "--folder", "Fotos").returncode, 0
        )
        r_ex_ls = self._run_cli("backup", "exclude", "list", "--folder", "Fotos")
        self.assertEqual(r_ex_ls.returncode, 0)
        self.assertIn("*.raw", r_ex_ls.stdout)

        # Disable / enable
        self.assertEqual(self._run_cli("backup", "disable", "Docs").returncode, 0)
        r_ls = self._run_cli("backup", "list")
        self.assertIn("desativada", r_ls.stdout)

        # Run filtered folder + bwlimit override
        r_run_fotos = self._run_cli(
            "backup", "run", "--folder", "Fotos", "--bwlimit", "1M", "--dry-run"
        )
        self.assertEqual(r_run_fotos.returncode, 0, r_run_fotos.stderr)

        calls = [json.loads(line) for line in self.rclone_log.read_text(encoding="utf-8").splitlines()]
        copy_calls = [c for c in calls if c and c[0] == "copy"]
        self.assertTrue(copy_calls)
        last_flags = copy_calls[-1]
        self.assertIn("--bwlimit", last_flags)
        idx_bw = last_flags.index("--bwlimit")
        self.assertEqual(last_flags[idx_bw + 1], "1M")
        self.assertIn("*.iso", last_flags)
        self.assertIn("*.raw", last_flags)

        # Running disabled folder fails cleanly
        r_run_dis = self._run_cli("backup", "run", "--folder", "Docs")
        self.assertEqual(r_run_dis.returncode, 1)

        # Re-enable and remove exclude
        self.assertEqual(self._run_cli("backup", "enable", "Docs").returncode, 0)
        self.assertEqual(
            self._run_cli("backup", "exclude", "remove", "*.raw", "--folder", "Fotos").returncode, 0
        )
        self.assertEqual(
            self._run_cli("backup", "exclude", "remove", "*.raw", "--folder", "Fotos").returncode, 1
        )

        # Prune CLI
        r_prune = self._run_cli("backup", "prune", "--days", "14", "--keep", "5", "--dry-run")
        self.assertEqual(r_prune.returncode, 0, r_prune.stderr)


if __name__ == "__main__":
    unittest.main()
