"""Tier 1 E2E Tests: Core Feature Coverage (Features F1-F10, 55 tests)."""

from __future__ import annotations

import curses
import json
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from lazydrive.tui import TuiApp  # noqa: E402
from tests.e2e.helpers import (  # noqa: E402
    E2EFakeScreen,
    E2EHarness,
    FakeMouseQueue,
    assert_panel_focused,
    discover_help_action,
    find_footer_action,
    find_footer_chip,
    find_footer_chip_any,
    find_modal_box,
    find_modal_target,
    find_panel_box,
    find_row_coords,
    find_tab_coords,
    panel_interior_text,
    pump_tui,
    scroll_to_row_any,
    selected_row_text,
    submit_modal_text,
    submit_schedule_modal,
)


class Tier1CoreFeaturesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = E2EHarness()

    def tearDown(self) -> None:
        self.h.cleanup()

    # ------------------------------------------------------------------
    # Feature 1: Existing CLI Workflows (6 tests)
    # ------------------------------------------------------------------

    def test_t1_f1_01_version_and_help(self) -> None:
        ver = self.h.run_cli("--version")
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertEqual(ver.stdout.strip(), "lazydrive 0.2.0")

        hlp = self.h.run_cli("--help")
        self.assertEqual(hlp.returncode, 0, hlp.stderr)
        for cmd in ("auth", "mount", "umount", "status", "open", "doctor", "backup"):
            self.assertIn(cmd, hlp.stdout)

        bhlp = self.h.run_cli("backup", "--help")
        self.assertEqual(bhlp.returncode, 0, bhlp.stderr)
        self.assertIn("backup", bhlp.stdout)

    def test_t1_f1_02_auth_create_and_reconnect(self) -> None:
        res1 = self.h.run_cli(
            "auth",
            "--remote",
            "mydrive",
            "--client-id",
            "cid-123",
            "--client-secret",
            "sec-456",
        )
        self.assertEqual(res1.returncode, 0, res1.stderr)
        cfg = self.h.read_config_toml()
        self.assertEqual(cfg.get("remote_name"), "mydrive")

        rclone_calls = [c["argv"] for c in self.h.calls("rclone")]
        create_calls = [a for a in rclone_calls if a[:2] == ["config", "create"]]
        self.assertTrue(create_calls, rclone_calls)
        self.assertIn("mydrive", create_calls[-1])
        self.assertIn("client_id=cid-123", create_calls[-1])
        self.assertIn("client_secret=sec-456", create_calls[-1])

        self.h.clear_calls()
        res2 = self.h.run_cli("auth")
        self.assertEqual(res2.returncode, 0, res2.stderr)
        reconnect_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"][:2] == ["config", "reconnect"]]
        self.assertTrue(reconnect_calls)
        self.assertIn("mydrive:", reconnect_calls[-1])

    def test_t1_f1_03_mount_strata_bookmark_and_umount(self) -> None:
        res = self.h.run_cli("mount")
        self.assertEqual(res.returncode, 0, res.stderr)

        bm = self.h.bookmarks_path()
        self.assertTrue(bm.exists())
        self.assertIn("GoogleDrive", bm.read_text(encoding="utf-8"))

        mount_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "mount"]
        self.assertTrue(mount_calls)
        flags = mount_calls[-1]
        self.assertIn("--vfs-cache-mode", flags)
        self.assertIn("--vfs-cache-max-size", flags)
        self.assertIn("--daemon", flags)

        um = self.h.run_cli("umount")
        self.assertEqual(um.returncode, 0, um.stderr)

    def test_t1_f1_04_open_strata_and_xdg_open_fallback(self) -> None:
        mp = self.h.home / "GoogleDrive"
        mp.mkdir(parents=True, exist_ok=True)

        res1 = self.h.run_cli("open")
        self.assertEqual(res1.returncode, 0, res1.stderr)
        strata_calls = self.h.wait_for_call("strata")
        self.assertTrue(strata_calls)
        self.assertEqual(Path(strata_calls[-1]["argv"][0]).resolve(), mp.resolve())

        self.h.clear_calls()
        self.h.remove_fake_bin("strata")
        res2 = self.h.run_cli("open", env_overrides={"PATH": str(self.h.fake_bin)})
        self.assertEqual(res2.returncode, 0, res2.stderr)
        xdg_calls = self.h.wait_for_call("xdg-open")
        self.assertTrue(xdg_calls)
        self.assertEqual(Path(xdg_calls[-1]["argv"][0]).resolve(), mp.resolve())

    def test_t1_f1_05_status_json_quota_and_doctor(self) -> None:
        self.h.set_rclone_client_id("gdrive", "custom-cid.apps.googleusercontent.com")
        st = self.h.run_cli("status", "--json", "--quota")
        self.assertEqual(st.returncode, 0, st.stderr)
        payload = json.loads(st.stdout)
        for key in (
            "version",
            "rclone_installed",
            "remote_name",
            "authenticated",
            "custom_client_id",
            "mount_point",
            "mounted",
            "backup_count",
            "schedule",
            "quota",
        ):
            self.assertIn(key, payload)
        self.assertTrue(payload["rclone_installed"])
        self.assertTrue(payload["authenticated"])
        self.assertTrue(payload["custom_client_id"])
        self.assertIsInstance(payload["quota"], dict)
        self.assertEqual(payload["quota"]["total"], 15 * 1024**3)

        doc = self.h.run_cli("doctor")
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
        for tool in ("rclone", "fusermount3", "strata", "systemd --user", "notify-send", "client_id OAuth"):
            self.assertIn(f"[OK] {tool}", doc.stdout)

    def test_t1_f1_06_backup_add_list_single_sync_run_notify_remove(self) -> None:
        docs = self.h.make_folder("Documentos", {"a.txt": "hello"})

        add_res = self.h.run_cli("backup", "add", str(docs), "--name", "MeusDocs")
        self.assertEqual(add_res.returncode, 0, add_res.stderr)

        ls_res = self.h.run_cli("backup", "list")
        self.assertEqual(ls_res.returncode, 0, ls_res.stderr)
        self.assertIn("MeusDocs", ls_res.stdout)

        sync_res = self.h.run_cli("backup", str(docs), "--mode", "sync")
        self.assertEqual(sync_res.returncode, 0, sync_res.stderr)
        sync_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "sync"]
        self.assertTrue(sync_calls)
        self.assertIn("--backup-dir", sync_calls[-1])
        bd_idx = sync_calls[-1].index("--backup-dir")
        self.assertIn("/_historico/", sync_calls[-1][bd_idx + 1])

        self.h.clear_calls()
        run_res = self.h.run_cli("backup", "run", "--notify")
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        ns_calls = self.h.calls("notify-send")
        self.assertTrue(ns_calls)

        rm_res = self.h.run_cli("backup", "remove", "MeusDocs")
        self.assertEqual(rm_res.returncode, 0, rm_res.stderr)
        self.assertEqual(self.h.read_config_toml().get("backups", []), [])

    # ------------------------------------------------------------------
    # Feature 2: Flexible Automatic Schedules (6 tests)
    # ------------------------------------------------------------------

    def test_t1_f2_01_global_schedule_presets(self) -> None:
        for preset in ("hourly", "daily", "weekly"):
            res = self.h.run_cli("backup", "schedule", preset)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(self.h.read_config_toml().get("schedule"), preset)
            timer = self.h.systemd_unit("lazydrive-backup.timer")
            svc = self.h.systemd_unit("lazydrive-backup.service")
            self.assertTrue(timer.exists())
            self.assertTrue(svc.exists())
            self.assertIn(f"OnCalendar={preset}", timer.read_text(encoding="utf-8"))
            self.assertIn("backup run --notify", svc.read_text(encoding="utf-8"))

        off_res = self.h.run_cli("backup", "schedule", "off")
        self.assertEqual(off_res.returncode, 0, off_res.stderr)
        self.assertEqual(self.h.read_config_toml().get("schedule"), "off")
        self.assertFalse(self.h.systemd_unit("lazydrive-backup.timer").exists())
        self.assertFalse(self.h.systemd_unit("lazydrive-backup.service").exists())

    def test_t1_f2_02_custom_interval_every(self) -> None:
        for spec in ("every:30m", "every:4h", "every:2d"):
            res = self.h.run_cli("backup", "schedule", spec)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(self.h.read_config_toml().get("schedule"), spec)
            timer_txt = self.h.systemd_unit("lazydrive-backup.timer").read_text(encoding="utf-8")
            self.assertIn("[Timer]", timer_txt)
            self.assertTrue(
                "OnCalendar=" in timer_txt or "OnUnitActiveSec=" in timer_txt,
                timer_txt,
            )

    def test_t1_f2_03_specific_days_and_time(self) -> None:
        for spec, expected_time in (("Mon,Wed,Fri 14:00", "14:00"), ("22:30", "22:30")):
            self.h.clear_calls()
            res = self.h.run_cli("backup", "schedule", spec)
            self.assertEqual(res.returncode, 0, res.stderr)
            timer_txt = self.h.systemd_unit("lazydrive-backup.timer").read_text(encoding="utf-8")
            self.assertIn("OnCalendar=", timer_txt)
            self.assertIn(expected_time, timer_txt)
            enable_calls = [
                c["argv"] for c in self.h.calls("systemctl") if "enable" in c["argv"] and "lazydrive-backup.timer" in c["argv"]
            ]
            self.assertTrue(enable_calls)

    def test_t1_f2_04_per_folder_schedule_units(self) -> None:
        docs = self.h.make_folder("Docs")
        fotos = self.h.make_folder("Fotos")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(fotos)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "daily").returncode, 0)

        res = self.h.run_cli("backup", "schedule", "Mon..Fri 09:30", "--folder", "Docs")
        self.assertEqual(res.returncode, 0, res.stderr)

        cfg = self.h.read_config_toml()
        by_name = {b["name"]: b for b in cfg["backups"]}
        self.assertEqual(by_name["Docs"].get("schedule"), "Mon..Fri 09:30")
        self.assertEqual(by_name["Fotos"].get("schedule", ""), "")

        unit_dir = self.h.systemd_unit("lazydrive-backup.timer").parent
        per_folder_timers = [p for p in unit_dir.glob("lazydrive-backup-*.timer") if "docs" in p.name.lower()]
        per_folder_svcs = [p for p in unit_dir.glob("lazydrive-backup-*.service") if "docs" in p.name.lower()]
        self.assertTrue(per_folder_timers)
        self.assertTrue(per_folder_svcs)
        self.assertIn("09:30", per_folder_timers[0].read_text(encoding="utf-8"))
        svc_txt = per_folder_svcs[0].read_text(encoding="utf-8")
        self.assertIn("--folder", svc_txt)
        self.assertIn("Docs", svc_txt)

    def test_t1_f2_05_per_folder_inherit_removes_override_unit(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "every:2h", "--folder", "Docs").returncode, 0)

        unit_dir = self.h.systemd_unit("lazydrive-backup.timer").parent
        self.assertTrue(list(unit_dir.glob("lazydrive-backup-*docs*.timer")))

        res = self.h.run_cli("backup", "schedule", "inherit", "--folder", "Docs")
        self.assertEqual(res.returncode, 0, res.stderr)
        cfg = self.h.read_config_toml()
        self.assertEqual(cfg["backups"][0].get("schedule", ""), "")
        self.assertEqual(list(unit_dir.glob("lazydrive-backup-*docs*.timer")), [])
        self.assertEqual(list(unit_dir.glob("lazydrive-backup-*docs*.service")), [])

    def test_t1_f2_06_backup_schedule_show(self) -> None:
        docs = self.h.make_folder("Docs")
        fotos = self.h.make_folder("Fotos")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(fotos)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "daily").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "every:6h", "--folder", "Docs").returncode, 0)

        res = self.h.run_cli("backup", "schedule", "show")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("daily", res.stdout)
        self.assertIn("Docs", res.stdout)
        self.assertIn("every:6h", res.stdout)
        self.assertIn("Fotos", res.stdout)

    # ------------------------------------------------------------------
    # Feature 3: Exclusion Pattern Engine & CLI (5 tests)
    # ------------------------------------------------------------------

    def test_t1_f3_01_exclude_list_global_defaults(self) -> None:
        res = self.h.run_cli("backup", "exclude", "list")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(".git/**", res.stdout)
        self.assertIn("node_modules/**", res.stdout)

    def test_t1_f3_02_exclude_add_and_remove_global(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.iso").returncode, 0)
        self.assertIn("*.iso", self.h.read_config_toml().get("excludes", []))

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertTrue(copy_calls)
        self.assertIn("*.iso", copy_calls[-1])

        rm_res = self.h.run_cli("backup", "exclude", "remove", "*.iso")
        self.assertEqual(rm_res.returncode, 0, rm_res.stderr)
        self.assertNotIn("*.iso", self.h.read_config_toml().get("excludes", []))

    def test_t1_f3_03_exclude_add_and_remove_per_folder(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        add_res = self.h.run_cli("backup", "exclude", "add", "*.psd", "--folder", "Docs")
        self.assertEqual(add_res.returncode, 0, add_res.stderr)

        cfg = self.h.read_config_toml()
        self.assertNotIn("*.psd", cfg.get("excludes", []))
        self.assertIn("*.psd", cfg["backups"][0].get("excludes", []))

        rm_res = self.h.run_cli("backup", "exclude", "remove", "*.psd", "--folder", "Docs")
        self.assertEqual(rm_res.returncode, 0, rm_res.stderr)
        self.assertNotIn("*.psd", self.h.read_config_toml()["backups"][0].get("excludes", []))

    def test_t1_f3_04_merged_excludes_passed_to_rclone(self) -> None:
        docs = self.h.make_folder("Docs")
        fotos = self.h.make_folder("Fotos")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(fotos)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.global").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.psd", "--folder", "Docs").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.raw", "--folder", "Fotos").returncode, 0)

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertEqual(len(copy_calls), 2)

        docs_call = next(c for c in copy_calls if any("Docs" in a for a in c))
        fotos_call = next(c for c in copy_calls if any("Fotos" in a for a in c))
        self.assertIn("*.global", docs_call)
        self.assertIn("*.psd", docs_call)
        self.assertNotIn("*.raw", docs_call)
        self.assertIn("*.global", fotos_call)
        self.assertIn("*.raw", fotos_call)
        self.assertNotIn("*.psd", fotos_call)

    def test_t1_f3_05_exclude_list_per_folder(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.sketch", "--folder", "Docs").returncode, 0)

        res = self.h.run_cli("backup", "exclude", "list", "--folder", "Docs")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("*.sketch", res.stdout)

    # ------------------------------------------------------------------
    # Feature 4: History Retention & Cleanup (5 tests)
    # ------------------------------------------------------------------

    def test_t1_f4_01_prune_by_days(self) -> None:
        now = datetime.now()
        old_ts = (now - timedelta(days=45)).strftime("%Y-%m-%d_%H%M%S")
        new_ts = (now - timedelta(days=2)).strftime("%Y-%m-%d_%H%M%S")
        self.h.seed_historico(
            {
                old_ts: {"Docs": {"old.txt": "old"}},
                new_ts: {"Docs": {"new.txt": "new"}},
            }
        )

        res = self.h.run_cli("backup", "prune", "--days", "30")
        self.assertEqual(res.returncode, 0, res.stderr)
        del_calls = [
            c["argv"]
            for c in self.h.calls("rclone")
            if c["argv"] and c["argv"][0] in ("purge", "delete", "rmdir", "rmdirs")
        ]
        joined = " ".join(" ".join(a) for a in del_calls)
        self.assertIn("_historico", joined)
        self.assertIn("--min-age 30d", joined)
        remaining = [
            it["Name"]
            for it in self.h.read_mock_state()["rclone"]["lsjson"].get("gdrive:Backups/_historico", [])
        ]
        self.assertNotIn(old_ts, remaining)
        self.assertIn(new_ts, remaining)

    def test_t1_f4_02_prune_by_max_snapshots(self) -> None:
        now = datetime.now()
        snaps = {}
        tss = []
        for days_ago in (10, 8, 6, 4, 2):
            ts = (now - timedelta(days=days_ago)).strftime("%Y-%m-%d_%H%M%S")
            tss.append(ts)
            snaps[ts] = {"Docs": {"f.txt": ts}}
        self.h.seed_historico(snaps)

        res = self.h.run_cli("backup", "prune", "--keep", "2")
        self.assertEqual(res.returncode, 0, res.stderr)
        del_calls = [
            c["argv"]
            for c in self.h.calls("rclone")
            if c["argv"] and c["argv"][0] in ("purge", "delete", "rmdir")
        ]
        joined = " ".join(" ".join(a) for a in del_calls)
        for old_ts in tss[:3]:
            self.assertIn(old_ts, joined)
        for kept_ts in tss[3:]:
            self.assertNotIn(kept_ts, joined)

    def test_t1_f4_03_prune_dry_run_makes_no_deletions(self) -> None:
        now = datetime.now()
        old_ts = (now - timedelta(days=60)).strftime("%Y-%m-%d_%H%M%S")
        new_ts = (now - timedelta(days=1)).strftime("%Y-%m-%d_%H%M%S")
        self.h.seed_historico({old_ts: {"Docs": {"a.txt": "a"}}, new_ts: {"Docs": {"b.txt": "b"}}})

        res = self.h.run_cli("backup", "prune", "--days", "30", "--keep", "1", "--dry-run")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[DRY-RUN]", res.stdout)
        mutating_deletes = [
            c["argv"]
            for c in self.h.calls("rclone")
            if c["argv"]
            and c["argv"][0] in ("purge", "delete", "deletefile", "rmdir", "rmdirs")
            and "--dry-run" not in c["argv"]
        ]
        self.assertEqual(mutating_deletes, [])
        remaining = [
            it["Name"]
            for it in self.h.read_mock_state()["rclone"]["lsjson"].get("gdrive:Backups/_historico", [])
        ]
        self.assertIn(old_ts, remaining)
        self.assertIn(new_ts, remaining)

    def test_t1_f4_04_auto_prune_runs_after_backup(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(
            self.h.run_cli(
                "backup", "config", "--auto-prune", "on", "--retention-max", "2", "--retention-days", "0"
            ).returncode,
            0,
        )
        now = datetime.now()
        tss = [(now - timedelta(days=d)).strftime("%Y-%m-%d_%H%M%S") for d in (12, 9, 6, 3)]
        self.h.seed_historico({ts: {"Docs": {"f.txt": ts}} for ts in tss})

        res = self.h.run_cli("backup", "run")
        self.assertEqual(res.returncode, 0, res.stderr)
        del_calls = [
            c["argv"]
            for c in self.h.calls("rclone")
            if c["argv"] and c["argv"][0] in ("purge", "delete", "rmdir")
        ]
        joined = " ".join(" ".join(a) for a in del_calls)
        self.assertIn(tss[0], joined)
        self.assertIn(tss[1], joined)
        self.assertNotIn(tss[3], joined)

    def test_t1_f4_05_local_history_limit_caps_state_json(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "config", "--history-limit", "5").returncode, 0)
        self.assertEqual(self.h.read_config_toml().get("local_history_limit"), 5)

        for _ in range(7):
            self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)

        st = self.h.read_state_json()
        self.assertEqual(len(st.get("history", [])), 5)

    # ------------------------------------------------------------------
    # Feature 5: Transfer & Bandwidth Limits (5 tests)
    # ------------------------------------------------------------------

    def test_t1_f5_01_config_set_bwlimit_and_passed_to_rclone(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)

        res = self.h.run_cli("backup", "config", "--bwlimit", "5M")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.h.read_config_toml().get("bwlimit"), "5M")

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertTrue(copy_calls)
        idx = copy_calls[-1].index("--bwlimit")
        self.assertEqual(copy_calls[-1][idx + 1], "5M")

    def test_t1_f5_02_config_bwlimit_timetable(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        tt = "08:00,2M 22:00,off"
        res = self.h.run_cli("backup", "config", "--bwlimit", tt)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.h.read_config_toml().get("bwlimit"), tt)

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        idx = copy_calls[-1].index("--bwlimit")
        self.assertEqual(copy_calls[-1][idx + 1], tt)

    def test_t1_f5_03_config_bwlimit_file(self) -> None:
        docs = self.h.make_folder("Docs")
        bwfile = self.h.home / "bw.txt"
        bwfile.write_text("08:00,1M\n22:00,off\n", encoding="utf-8")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)

        res = self.h.run_cli("backup", "config", "--bwlimit-file", str(bwfile))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.h.read_config_toml().get("bwlimit_file"), str(bwfile))

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        idx = copy_calls[-1].index("--bwlimit-file")
        self.assertEqual(copy_calls[-1][idx + 1], str(bwfile))

    def test_t1_f5_04_mount_bwlimit_passed_to_rclone_mount(self) -> None:
        res = self.h.run_cli("backup", "config", "--mount-bwlimit", "10M")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.h.read_config_toml().get("mount_bwlimit"), "10M")

        self.h.clear_calls()
        mres = self.h.run_cli("mount")
        self.assertEqual(mres.returncode, 0, mres.stderr)
        mount_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "mount"]
        self.assertTrue(mount_calls)
        idx = mount_calls[-1].index("--bwlimit")
        self.assertEqual(mount_calls[-1][idx + 1], "10M")

    def test_t1_f5_05_cli_bwlimit_override_and_config_show(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "config", "--bwlimit", "5M").returncode, 0)

        self.h.clear_calls()
        res = self.h.run_cli("backup", "run", "--bwlimit", "1M")
        self.assertEqual(res.returncode, 0, res.stderr)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        idx = copy_calls[-1].index("--bwlimit")
        self.assertEqual(copy_calls[-1][idx + 1], "1M")
        # Override does not mutate persisted config.toml
        self.assertEqual(self.h.read_config_toml().get("bwlimit"), "5M")

        show_res = self.h.run_cli("backup", "config", "show")
        self.assertEqual(show_res.returncode, 0, show_res.stderr)
        self.assertIn("5M", show_res.stdout)

    # ------------------------------------------------------------------
    # Feature 6: Per-Folder Enable/Disable & Legacy Compatibility (6 tests)
    # ------------------------------------------------------------------

    def test_t1_f6_01_disable_and_enable_folder(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)

        dis = self.h.run_cli("backup", "disable", "Docs")
        self.assertEqual(dis.returncode, 0, dis.stderr)
        self.assertFalse(self.h.read_config_toml()["backups"][0]["enabled"])

        ena = self.h.run_cli("backup", "enable", "Docs")
        self.assertEqual(ena.returncode, 0, ena.stderr)
        self.assertTrue(self.h.read_config_toml()["backups"][0]["enabled"])

    def test_t1_f6_02_run_skips_disabled_folders(self) -> None:
        docs = self.h.make_folder("Docs")
        fotos = self.h.make_folder("Fotos")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(fotos)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "disable", "Docs").returncode, 0)

        self.h.clear_calls()
        res = self.h.run_cli("backup", "run")
        self.assertEqual(res.returncode, 0, res.stderr)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertEqual(len(copy_calls), 1)
        self.assertTrue(any("Fotos" in a for a in copy_calls[0]))

    def test_t1_f6_03_run_folder_by_name_and_by_path(self) -> None:
        docs = self.h.make_folder("Docs")
        fotos = self.h.make_folder("Fotos")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(fotos)).returncode, 0)

        self.h.clear_calls()
        r1 = self.h.run_cli("backup", "run", "--folder", "Docs")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        c1 = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertEqual(len(c1), 1)
        self.assertTrue(any("Docs" in a for a in c1[0]))

        self.h.clear_calls()
        r2 = self.h.run_cli("backup", "run", "--folder", str(fotos))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        c2 = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertEqual(len(c2), 1)
        self.assertTrue(any("Fotos" in a for a in c2[0]))

    def test_t1_f6_04_legacy_minimal_config_toml(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.write_config_toml(
            f'remote_name = "gdrive"\n'
            f'mount_point = "~/GoogleDrive"\n'
            f'[[backups]]\n'
            f'source = "{docs}"\n'
            f'name = "Docs"\n'
        )
        st = self.h.run_cli("status", "--json")
        self.assertEqual(st.returncode, 0, st.stderr)
        data = json.loads(st.stdout)
        self.assertEqual(data["backup_count"], 1)

        ls = self.h.run_cli("backup", "list")
        self.assertEqual(ls.returncode, 0, ls.stderr)
        self.assertIn("Docs", ls.stdout)

        run_res = self.h.run_cli("backup", "run")
        self.assertEqual(run_res.returncode, 0, run_res.stderr)

    def test_t1_f6_05_legacy_state_json_compat(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.write_config_toml(
            f'remote_name = "gdrive"\n'
            f'local_history_limit = 25\n'
            f'[[backups]]\n'
            f'source = "{docs}"\n'
            f'name = "Docs"\n'
        )
        self.h.write_state_json(
            {
                "last_backup_at": "2026-11-29T08:00:00",
                "last_backup_ok": True,
                "entries": {str(docs.resolve()): {"ok": True, "last_run": "2026-11-29T08:00:00"}},
                "history": [{"timestamp": f"2026-11-29T08:{i:02d}:00", "name": "Docs", "ok": True} for i in range(30)],
            }
        )
        self.assertEqual(self.h.run_cli("backup", "list").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        st = self.h.read_state_json()
        self.assertLessEqual(len(st["history"]), 25)
        self.assertGreater(len(st["history"]), 20)

    def test_t1_f6_06_automount_enable_disable_via_cli(self) -> None:
        en = self.h.run_cli("mount", "--enable-autostart")
        self.assertEqual(en.returncode, 0, en.stderr)
        unit = self.h.systemd_unit("lazydrive-mount.service")
        self.assertTrue(unit.exists())
        self.assertIn("mount --foreground", unit.read_text(encoding="utf-8"))

        dis = self.h.run_cli("mount", "--disable-autostart")
        self.assertEqual(dis.returncode, 0, dis.stderr)
        self.assertFalse(unit.exists())

    # ------------------------------------------------------------------
    # Feature 7: Full Curses Mouse Support (7 tests)
    # ------------------------------------------------------------------

    def test_t1_f7_01_left_click_panel_focus_switching(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()

            for pid in (2, 3, 4, 5, 1):
                box = find_panel_box(scr, f"[{pid}]")
                self.assertIsNotNone(box, f"Panel [{pid}] not rendered")
                by, bx, _bh, _bw = box
                mq.click(app, by + 1, bx + 2)
                app.render()
                assert_panel_focused(self, scr, pid)

    def test_t1_f7_02_left_click_list_item_selection(self) -> None:
        docs = [self.h.make_folder(f"Pasta{i}") for i in range(4)]
        with self.h.activate_env():
            for d in docs:
                self.h.run_cli("backup", "add", str(d))
            self.h.write_state_json(
                {
                    "history": [
                        {"timestamp": f"2026-11-30T10:0{i}:00", "name": f"Hist{i}", "ok": True}
                        for i in range(3)
                    ]
                }
            )
            scr = E2EFakeScreen(38, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()

            row_p2 = find_row_coords(scr, "[2]", "Pasta2")
            self.assertIsNotNone(row_p2)
            mq.click(app, row_p2[0], row_p2[1])
            app.render()
            assert_panel_focused(self, scr, 2)
            b2 = find_panel_box(scr, "[2]")
            row_p2_after = find_row_coords(scr, "[2]", "Pasta2")
            row_p0_after = find_row_coords(scr, "[2]", "Pasta0")
            self.assertIsNotNone(row_p2_after)
            self.assertTrue(scr.row_has_attr(row_p2_after[0], b2[1] + 1, b2[1] + b2[3] - 1, curses.A_REVERSE))
            if row_p0_after is not None:
                self.assertFalse(scr.row_has_attr(row_p0_after[0], b2[1] + 1, b2[1] + b2[3] - 1, curses.A_REVERSE))

            row_p4 = find_row_coords(scr, "[4]", "Hist1")
            self.assertIsNotNone(row_p4)
            mq.click(app, row_p4[0], row_p4[1])
            app.render()
            assert_panel_focused(self, scr, 4)
            b4 = find_panel_box(scr, "[4]")
            row_p4_after = find_row_coords(scr, "[4]", "Hist1")
            row_p4_zero = find_row_coords(scr, "[4]", "Hist0")
            self.assertIsNotNone(row_p4_after)
            self.assertTrue(scr.row_has_attr(row_p4_after[0], b4[1] + 1, b4[1] + b4[3] - 1, curses.A_REVERSE))
            if row_p4_zero is not None:
                self.assertFalse(scr.row_has_attr(row_p4_zero[0], b4[1] + 1, b4[1] + b4[3] - 1, curses.A_REVERSE))

    def test_t1_f7_03_double_click_action(self) -> None:
        self.h.seed_lsjson(
            {
                "gdrive:": [
                    {"Path": "Projetos", "Name": "Projetos", "Size": -1, "ModTime": "2026-11-30T08:00:00Z", "IsDir": True}
                ],
                "gdrive:Projetos": [
                    {"Path": "plano.md", "Name": "plano.md", "Size": 42, "ModTime": "2026-11-30T08:00:00Z", "IsDir": False}
                ],
            }
        )
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("R")
            pump_tui(app)

            drive_tab = find_tab_coords(scr, "[3]", "Drive")
            self.assertIsNotNone(drive_tab)
            mq.click(app, drive_tab[0], drive_tab[1])
            pump_tui(app)

            row = find_row_coords(scr, "[3]", "Projetos")
            self.assertIsNotNone(row)
            mq.double_click(app, row[0], row[1])
            pump_tui(app)
            b3 = find_panel_box(scr, "[3]")
            self.assertIsNotNone(b3)
            self.assertIn("Projetos", scr.row_text(b3[0]) + "\n" + panel_interior_text(scr, "[3]"))
            self.assertIsNotNone(find_row_coords(scr, "[3]", "plano.md"))

    def test_t1_f7_04_right_click_context_menu(self) -> None:
        d = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(d))
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()

            row = find_row_coords(scr, "[2]", "Docs")
            self.assertIsNotNone(row)
            mq.right_click(app, row[0], row[1])
            app.render()
            self.assertIsNotNone(find_modal_box(scr), "Right-click should open context menu")
            app.handle_key(27)
            app.render()
            self.assertIsNone(find_modal_box(scr))

    def test_t1_f7_05_mouse_wheel_scroll_under_cursor(self) -> None:
        for i in range(15):
            d = self.h.make_folder(f"Dir{i:02d}")
            self.h.run_cli("backup", "add", str(d))
        with self.h.activate_env():
            scr = E2EFakeScreen(24, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            # Generate real multi-line logs via public run-all backup key
            app.handle_key("r")
            pump_tui(app)

            app.handle_key("1")
            app.render()
            assert_panel_focused(self, scr, 1)

            b2 = find_panel_box(scr, "[2]")
            self.assertIsNotNone(b2)
            before_p2_text = panel_interior_text(scr, "[2]")
            mq.wheel(app, b2[0] + 1, b2[1] + 2, direction="down", steps=4)
            app.render()
            after_p2_text = panel_interior_text(scr, "[2]")
            # Wheel scrolled [2] without stealing focus from [1]
            self.assertNotEqual(before_p2_text, after_p2_text)
            assert_panel_focused(self, scr, 1)

            # Wheel up in [5] Logs scrolls viewport away from latest lines (pauses log_follow)
            logs_tab = find_tab_coords(scr, "[5]", "Logs")
            self.assertIsNotNone(logs_tab)
            mq.click(app, logs_tab[0], logs_tab[1])
            app.render()
            b5 = find_panel_box(scr, "[5]")
            self.assertIsNotNone(b5)
            logs_before = panel_interior_text(scr, "[5]")
            mq.wheel(app, b5[0] + 2, b5[1] + 2, direction="up", steps=10)
            app.render()
            logs_after = panel_interior_text(scr, "[5]")
            self.assertNotEqual(logs_before, logs_after)

    def test_t1_f7_06_click_tabs_footer_chips_and_modal_buttons(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()

            for tab_name in ("Regras", "Drive", "Snapshots"):
                tc = find_tab_coords(scr, "[3]", tab_name)
                self.assertIsNotNone(tc, f"Missing tab {tab_name} in [3]")
                mq.click(app, tc[0], tc[1])
                app.render()

            for tab_name in ("Logs", "Comandos", "Detalhes"):
                tc = find_tab_coords(scr, "[5]", tab_name)
                self.assertIsNotNone(tc, f"Missing tab {tab_name} in [5]")
                mq.click(app, tc[0], tc[1])
                app.render()

            help_chip = find_footer_chip_any(scr, ["Ajuda", "Help", "?"])
            self.assertIsNotNone(help_chip)
            mq.click(app, help_chip[0], help_chip[1])
            app.render()
            self.assertIsNotNone(find_modal_box(scr))

            close_tgt = find_modal_target(scr, "Fechar", "Sair", "Esc", "OK", "[x]")
            if close_tgt is not None:
                mq.click(app, close_tgt[0], close_tgt[1])
            else:
                app.handle_key(27)
            app.render()
            self.assertIsNone(find_modal_box(scr))

    def test_t1_f7_07_tilde_mouse_capture_toggle(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()
            assert_panel_focused(self, scr, 1)

            app.handle_key("~")
            app.render()

            b2 = find_panel_box(scr, "[2]")
            self.assertIsNotNone(b2)
            mq.click(app, b2[0] + 1, b2[1] + 2)
            app.render()
            assert_panel_focused(self, scr, 1)

            app.handle_key("~")
            app.render()
            mq.click(app, b2[0] + 1, b2[1] + 2)
            app.render()
            assert_panel_focused(self, scr, 2)

    # ------------------------------------------------------------------
    # Feature 8: TUI Keyboard, Visual Polish & Resize (5 tests)
    # ------------------------------------------------------------------

    def test_t1_f8_01_key_resize_responsive_layout(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(40, 120)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.render()
            self.assertEqual(scr.oob_attempts, [])

            scr.resize(24, 80)
            app.handle_key(curses.KEY_RESIZE)
            app.render()
            self.assertEqual(scr.oob_attempts, [])
            for pid in range(1, 6):
                box = find_panel_box(scr, f"[{pid}]")
                self.assertIsNotNone(box, f"Panel [{pid}] missing at 24x80")
                by, bx, bh, bw = box
                self.assertLessEqual(by + bh, 24)
                self.assertLessEqual(bx + bw, 80)

            scr.resize(45, 140)
            app.handle_key(curses.KEY_RESIZE)
            app.render()
            self.assertEqual(scr.oob_attempts, [])
            b5_big = find_panel_box(scr, "[5]")
            self.assertIsNotNone(b5_big)
            self.assertGreater(b5_big[2], 35)

    def test_t1_f8_02_accordion_focused_panel_height(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 100)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("1")
            app.render()
            b2_inactive = find_panel_box(scr, "[2]")
            self.assertIsNotNone(b2_inactive)

            app.handle_key("2")
            app.render()
            b2_active = find_panel_box(scr, "[2]")
            self.assertIsNotNone(b2_active)
            self.assertGreater(b2_active[2], b2_inactive[2])

    def test_t1_f8_03_plus_minus_screen_modes(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("2")
            app.render()
            normal_box = find_panel_box(scr, "[2]")
            self.assertIsNotNone(normal_box)

            app.handle_key("+")
            app.render()
            half_box = find_panel_box(scr, "[2]")
            self.assertIsNotNone(half_box)
            self.assertGreaterEqual(half_box[2] * half_box[3], normal_box[2] * normal_box[3])

            app.handle_key("+")
            app.render()
            full_box = find_panel_box(scr, "[2]")
            self.assertIsNotNone(full_box)
            self.assertGreater(full_box[2] * full_box[3], half_box[2] * half_box[3])

            app.handle_key("_")
            app.handle_key("_")
            app.render()
            restored_box = find_panel_box(scr, "[2]")
            self.assertIsNotNone(restored_box)
            self.assertEqual(restored_box[2], normal_box[2])
            self.assertEqual(restored_box[3], normal_box[3])

    def test_t1_f8_04_visual_hierarchy_active_reverse_dim_footer(self) -> None:
        d = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(d))
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("1")
            app.render()

            b1 = find_panel_box(scr, "[1]")
            b2 = find_panel_box(scr, "[2]")
            row_docs = find_row_coords(scr, "[2]", "Docs")
            self.assertIsNotNone(b1)
            self.assertIsNotNone(b2)
            self.assertIsNotNone(row_docs)

            self.assertTrue(scr.row_has_attr(b1[0], b1[1], b1[1] + 20, curses.A_BOLD))
            self.assertTrue(scr.row_has_attr(b2[0], b2[1], b2[1] + 5, curses.A_DIM))
            self.assertFalse(scr.row_has_attr(row_docs[0], b2[1] + 1, b2[1] + b2[3] - 1, curses.A_REVERSE))
            footer_p1 = scr.row_text(scr.height - 1)

            app.handle_key("2")
            app.render()
            b2_active = find_panel_box(scr, "[2]")
            row_docs_active = find_row_coords(scr, "[2]", "Docs")
            self.assertTrue(
                scr.row_has_attr(row_docs_active[0], b2_active[1] + 1, b2_active[1] + b2_active[3] - 1, curses.A_REVERSE)
            )
            footer_p2 = scr.row_text(scr.height - 1)
            self.assertNotEqual(footer_p1, footer_p2)

    def test_t1_f8_05_scrollable_help_modal_and_comandos_tab(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(18, 90)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("?")
            app.render()
            mbox = find_modal_box(scr)
            self.assertIsNotNone(mbox)
            before_help = "\n".join(scr.row_text(y) for y in range(mbox[0], mbox[0] + mbox[2]))
            for _ in range(5):
                app.handle_key("j")
            app.render()
            after_help = "\n".join(scr.row_text(y) for y in range(mbox[0], mbox[0] + mbox[2]))
            self.assertNotEqual(before_help, after_help)
            app.handle_key(27)
            app.render()

            # Execute mount so CommandLog records rclone mount, then inspect [5] Comandos
            app.handle_key("m")
            pump_tui(app)
            cmd_tab = find_tab_coords(scr, "[5]", "Comandos")
            self.assertIsNotNone(cmd_tab)
            mq.click(app, cmd_tab[0], cmd_tab[1])
            app.render()
            b5 = find_panel_box(scr, "[5]")
            p5_text = "\n".join(scr.row_text(y)[b5[1] : b5[1] + b5[3]] for y in range(b5[0], b5[0] + b5[2]))
            self.assertIn("rclone", p5_text)

    # ------------------------------------------------------------------
    # Feature 9: Section 3 [3] Cofre & Regras (5 tests)
    # ------------------------------------------------------------------

    def test_t1_f9_01_section3_cofre_e_regras_tab_switching(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("3")
            app.render()

            b3 = find_panel_box(scr, "[3]")
            self.assertIsNotNone(b3)
            self.assertIn("Cofre", scr.row_text(b3[0]))
            self.assertIsNotNone(find_tab_coords(scr, "[3]", "Snapshots"))
            self.assertIsNotNone(find_tab_coords(scr, "[3]", "Regras"))
            self.assertIsNotNone(find_tab_coords(scr, "[3]", "Drive"))

            app.handle_key("]")
            app.render()
            p3_regras = "\n".join(scr.row_text(y)[b3[1] : b3[1] + b3[3]] for y in range(b3[0], b3[0] + b3[2]))
            self.assertTrue("bwlimit" in p3_regras.lower() or "banda" in p3_regras.lower() or "reten" in p3_regras.lower())

            app.handle_key("]")
            app.render()
            app.handle_key("[")
            app.render()
            p3_back = "\n".join(scr.row_text(y)[b3[1] : b3[1] + b3[3]] for y in range(b3[0], b3[0] + b3[2]))
            self.assertTrue("bwlimit" in p3_back.lower() or "banda" in p3_back.lower() or "reten" in p3_back.lower())

    def test_t1_f9_02_snapshots_tab_browse_and_inspect(self) -> None:
        self.h.seed_historico(
            {
                "2026-11-28_100000": {"Documentos": {"relatorio.txt": "v1"}},
                "2026-11-29_110000": {"Documentos": {"relatorio.txt": "v2"}},
            }
        )
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("3")
            app.handle_key("R")
            pump_tui(app)

            self.assertIsNotNone(find_row_coords(scr, "[3]", "2026-11-28_100000"))
            self.assertIsNotNone(find_row_coords(scr, "[3]", "2026-11-29_110000"))

            app.handle_key("j")
            app.render()
            b5 = find_panel_box(scr, "[5]")
            p5_txt = "\n".join(scr.row_text(y)[b5[1] : b5[1] + b5[3]] for y in range(b5[0], b5[0] + b5[2]))
            self.assertTrue("2026-11" in p5_txt or "Documentos" in p5_txt or "relatorio.txt" in p5_txt)

    def test_t1_f9_03_snapshots_restore_dry_run_preview_and_confirm(self) -> None:
        self.h.seed_historico({"2026-11-28_100000": {"Documentos": {"resumo.txt": "dados salvos"}}})
        restore_dir = self.h.home / "Restaurado"
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("3")
            app.handle_key("R")
            pump_tui(app)

            act = find_footer_action(scr, "restaur", "restore")
            key = act[0] if act else discover_help_action(app, scr, "restaur", "restore")
            self.assertIsNotNone(key, f"Could not discover restore key in footer/help: {scr.row_text(scr.height - 1)}")

            self.h.clear_calls()
            app.handle_key(key)
            app.render()
            if find_modal_box(scr) is not None:
                submit_modal_text(app, str(restore_dir), clear_first=True)
            pump_tui(app)

            dry_calls = [
                c["argv"]
                for c in self.h.calls("rclone")
                if c["argv"] and c["argv"][0] == "copy" and "--dry-run" in c["argv"]
            ]
            self.assertTrue(dry_calls, "Restore workflow must preview with --dry-run first")

            if find_modal_box(scr) is not None:
                app.handle_key("y")
                app.render()
                if find_modal_box(scr) is not None:
                    app.handle_key(10)
                pump_tui(app)

            real_calls = [
                c["argv"]
                for c in self.h.calls("rclone")
                if c["argv"] and c["argv"][0] == "copy" and "--dry-run" not in c["argv"]
            ]
            self.assertTrue(real_calls, "Confirmed restore must run real rclone copy")
            self.assertTrue(any(restore_dir.rglob("*.txt")))

    def test_t1_f9_04_snapshots_delete_and_retention_prune(self) -> None:
        now = datetime.now()
        tss = [(now - timedelta(days=d)).strftime("%Y-%m-%d_%H%M%S") for d in (40, 20, 2)]
        self.h.seed_historico({ts: {"Docs": {"f.txt": ts}} for ts in tss})
        self.h.write_config_toml("retention_days = 30\nretention_max_snapshots = 1\n")

        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("3")
            app.handle_key("R")
            pump_tui(app)

            del_act = find_footer_action(scr, "apag", "delet", "remov", "exclu")
            del_key = del_act[0] if del_act else discover_help_action(app, scr, "apag", "delet", "remov", "exclu")
            self.assertIsNotNone(del_key)
            self.h.clear_calls()
            app.handle_key(del_key)
            app.render()
            if find_modal_box(scr) is not None:
                app.handle_key("y")
                app.render()
                if find_modal_box(scr) is not None:
                    app.handle_key(10)
            pump_tui(app)

            purge_calls = [
                c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] in ("purge", "delete", "rmdir")
            ]
            self.assertTrue(purge_calls)

            prune_act = find_footer_action(scr, "podar", "limp", "prune")
            prune_key = prune_act[0] if prune_act else discover_help_action(app, scr, "podar", "limp", "prune")
            self.assertIsNotNone(prune_key)
            self.h.clear_calls()
            app.handle_key(prune_key)
            app.render()
            if find_modal_box(scr) is not None:
                app.handle_key("y")
                app.render()
                if find_modal_box(scr) is not None:
                    app.handle_key(10)
            pump_tui(app)
            prune_calls = [
                c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] in ("purge", "delete", "rmdir")
            ]
            self.assertTrue(prune_calls)

    def test_t1_f9_05_regras_grouped_display_and_drive_tab_compat(self) -> None:
        (self.h.home / "GoogleDrive").mkdir()
        self.h.seed_lsjson(
            {
                "gdrive:": [{"Path": "Sub", "Name": "Sub", "Size": -1, "ModTime": "2026-11-30T08:00:00Z", "IsDir": True}],
                "gdrive:Sub": [{"Path": "arq.txt", "Name": "arq.txt", "Size": 10, "ModTime": "2026-11-30T08:00:00Z", "IsDir": False}],
            }
        )
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("3")
            app.handle_key("R")
            pump_tui(app)

            regras_tab = find_tab_coords(scr, "[3]", "Regras")
            self.assertIsNotNone(regras_tab)
            mq.click(app, regras_tab[0], regras_tab[1])
            app.render()
            b3 = find_panel_box(scr, "[3]")
            regras_txt = "\n".join(scr.row_text(y)[b3[1] : b3[1] + b3[3]] for y in range(b3[0], b3[0] + b3[2])).lower()
            self.assertTrue("banda" in regras_txt or "bwlimit" in regras_txt)
            self.assertTrue("reten" in regras_txt or "auto_prune" in regras_txt)
            self.assertTrue("exclus" in regras_txt or ".git/**" in regras_txt)

            drive_tab = find_tab_coords(scr, "[3]", "Drive")
            self.assertIsNotNone(drive_tab)
            mq.click(app, drive_tab[0], drive_tab[1])
            pump_tui(app)
            self.assertIsNotNone(find_row_coords(scr, "[3]", "Sub"))
            app.handle_key(10)
            pump_tui(app)
            b3_sub = find_panel_box(scr, "[3]")
            self.assertIsNotNone(b3_sub)
            self.assertIn("Sub", scr.row_text(b3_sub[0]) + "\n" + panel_interior_text(scr, "[3]"))
            self.assertIsNotNone(find_row_coords(scr, "[3]", "arq.txt"))
            app.handle_key(curses.KEY_BACKSPACE)
            pump_tui(app)
            self.assertIsNotNone(find_row_coords(scr, "[3]", "Sub"))
            self.assertIsNone(find_row_coords(scr, "[3]", "arq.txt"))
            app.handle_key("o")
            self.assertTrue(self.h.wait_for_call("strata"))

    # ------------------------------------------------------------------
    # Feature 10: TUI R3 Configuration Persistence (5 tests)
    # ------------------------------------------------------------------

    def test_t1_f10_01_schedule_builder_global_custom_interval(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("1")
            app.handle_key("s")
            submit_schedule_modal(app, scr, "every:4h")
            pump_tui(app)

            self.assertEqual(self.h.read_config_toml().get("schedule"), "every:4h")
            timer = self.h.systemd_unit("lazydrive-backup.timer")
            self.assertTrue(timer.exists())
            self.assertTrue(self.h.calls("systemctl"))

    def test_t1_f10_02_schedule_builder_per_folder_weekdays(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("2")
            app.render()
            app.handle_key("s")
            submit_schedule_modal(app, scr, "Mon,Wed,Fri 14:00")
            pump_tui(app)

            cfg = self.h.read_config_toml()
            self.assertEqual(cfg["backups"][0].get("schedule"), "Mon,Wed,Fri 14:00")
            unit_dir = self.h.systemd_unit("lazydrive-backup.timer").parent
            self.assertTrue(list(unit_dir.glob("lazydrive-backup-*docs*.timer")))

    def test_t1_f10_03_per_folder_enable_disable_toggle(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("2")
            app.render()

            act = find_footer_action(scr, "ativ", "desativ", "habilit", "toggle", "enable", "disable")
            key = act[0] if act else discover_help_action(app, scr, "ativ", "desativ", "habilit", "toggle")
            self.assertIsNotNone(key, f"Could not find enable/disable toggle key: {scr.row_text(scr.height - 1)}")

            app.handle_key(key)
            pump_tui(app)
            self.assertFalse(self.h.read_config_toml()["backups"][0]["enabled"])

            app.handle_key(key)
            pump_tui(app)
            self.assertTrue(self.h.read_config_toml()["backups"][0]["enabled"])

    def test_t1_f10_04_exclusions_crud_in_regras_tab(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("3")
            app.render()
            tc = find_tab_coords(scr, "[3]", "Regras")
            self.assertIsNotNone(tc)
            mq.click(app, tc[0], tc[1])
            app.render()

            # Add global exclusion "*.iso"
            add_act = find_footer_action(scr, "add", "adicion", "nova", "inclu")
            add_key = add_act[0] if add_act else discover_help_action(app, scr, "adicion", "exclus", "add")
            self.assertIsNotNone(add_key)
            app.handle_key(add_key)
            app.render()
            submit_modal_text(app, "*.iso")
            pump_tui(app)
            self.assertIn("*.iso", self.h.read_config_toml().get("excludes", []))

            # Navigate to "*.tmp" and remove it
            row_tmp = find_row_coords(scr, "[3]", "*.tmp")
            if row_tmp is None:
                for _ in range(25):
                    app.handle_key("j")
                    app.render()
                    row_tmp = find_row_coords(scr, "[3]", "*.tmp")
                    if row_tmp is not None:
                        break
            self.assertIsNotNone(row_tmp)
            mq.click(app, row_tmp[0], row_tmp[1])
            app.render()

            rm_act = find_footer_action(scr, "remov", "apag", "delet")
            rm_key = rm_act[0] if rm_act else discover_help_action(app, scr, "remov", "apag", "delet")
            self.assertIsNotNone(rm_key)
            app.handle_key(rm_key)
            app.render()
            if find_modal_box(scr) is not None:
                app.handle_key("y")
                app.render()
                if find_modal_box(scr) is not None:
                    app.handle_key(10)
            pump_tui(app)
            self.assertNotIn("*.tmp", self.h.read_config_toml().get("excludes", []))

    def test_t1_f10_05_retention_and_bandwidth_editing_persists(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("3")
            app.render()
            tc = find_tab_coords(scr, "[3]", "Regras")
            self.assertIsNotNone(tc)
            mq.click(app, tc[0], tc[1])
            app.render()

            edits = [
                (["bwlimit", "Limite de banda", "Banda"], "5M"),
                (["mount_bwlimit", "Limite mount", "Banda mount", "Montagem"], "2M"),
                (["retention_days", "Retenção", "Dias"], "14"),
                (["retention_max", "retention_max_snapshots", "Máx. snapshots", "Máximo"], "5"),
                (["transfers", "Transferências"], "4"),
            ]
            for candidates, val in edits:
                row = scroll_to_row_any(app, scr, "[3]", candidates)
                self.assertIsNotNone(row, f"Rule row {candidates!r} not found in [3] Regras")
                mq.click(app, row[0], row[1])
                app.render()
                edit_act = find_footer_action(scr, "edit", "alter", "mudar")
                edit_key = edit_act[0] if edit_act else 10
                app.handle_key(edit_key)
                app.render()
                if find_modal_box(scr) is not None:
                    submit_modal_text(app, val)
                pump_tui(app)

            cfg = self.h.read_config_toml()
            self.assertEqual(cfg.get("bwlimit"), "5M")
            self.assertEqual(cfg.get("mount_bwlimit"), "2M")
            self.assertEqual(cfg.get("retention_days"), 14)
            self.assertEqual(cfg.get("retention_max_snapshots"), 5)
            self.assertEqual(cfg.get("transfers"), 4)

            # Fresh TuiApp restart loads persisted rules
            scr2 = E2EFakeScreen(36, 110)
            mq2 = FakeMouseQueue()
            app2 = TuiApp(scr2, auto_refresh=False, getmouse_fn=mq2)
            app2.handle_key("3")
            app2.render()
            tc2 = find_tab_coords(scr2, "[3]", "Regras")
            if tc2 is None:
                app2.handle_key("]")
                app2.render()
            else:
                mq2.click(app2, tc2[0], tc2[1])
                app2.render()
            self.assertIn("5M", scr2.screen_text())
            self.assertIn("14", scr2.screen_text())


if __name__ == "__main__":
    unittest.main()
