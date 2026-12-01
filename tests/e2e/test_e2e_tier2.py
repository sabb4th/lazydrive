"""Tier 2 E2E Tests: Boundary, Corner, Error & Adversarial Cases (Features F1-F10, 51 tests)."""

from __future__ import annotations

import curses
import json
import os
import stat
import sys
import threading
import time
import unittest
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
    find_modal_box,
    find_panel_box,
    find_row_coords,
    find_tab_coords,
    panel_interior_text,
    pump_tui,
    scroll_to_row_any,
    submit_modal_text,
    submit_schedule_modal,
)


class Tier2BoundaryAndCornerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = E2EHarness()

    def tearDown(self) -> None:
        self.h.cleanup()

    # ------------------------------------------------------------------
    # Feature 1 Boundaries (5 tests)
    # ------------------------------------------------------------------

    def test_t2_f1_01_mount_conflict_flags(self) -> None:
        res = self.h.run_cli("mount", "--enable-autostart", "--disable-autostart")
        self.assertEqual(res.returncode, 2)

    def test_t2_f1_02_missing_rclone_graceful_errors(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        env_no_bin = {"PATH": "/nonexistent"}

        st = self.h.run_cli("status", env_overrides=env_no_bin)
        self.assertEqual(st.returncode, 0)
        self.assertIn("pacman -S rclone", st.stdout)

        doc = self.h.run_cli("doctor", env_overrides=env_no_bin)
        self.assertEqual(doc.returncode, 1)

        mnt = self.h.run_cli("mount", env_overrides=env_no_bin)
        self.assertNotEqual(mnt.returncode, 0)

        brun = self.h.run_cli("backup", "run", env_overrides=env_no_bin)
        self.assertNotEqual(brun.returncode, 0)

    def test_t2_f1_03_backup_rejects_mount_subtree_and_traversal_name(self) -> None:
        mp_sub = self.h.home / "GoogleDrive" / "sub"
        mp_sub.mkdir(parents=True)
        r1 = self.h.run_cli("backup", "add", str(mp_sub))
        self.assertNotEqual(r1.returncode, 0)

        docs = self.h.make_folder("Docs")
        r2 = self.h.run_cli("backup", "add", str(docs), "--name", "../escape")
        self.assertNotEqual(r2.returncode, 0)
        self.assertEqual(self.h.read_config_toml().get("backups", []), [])

    def test_t2_f1_04_open_missing_mount_dir(self) -> None:
        res = self.h.run_cli("open")
        self.assertEqual(res.returncode, 1)

    def test_t2_f1_05_corrupt_state_json_recovery(self) -> None:
        sp = self.h.state_path()
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text("{corrupt json!!!", encoding="utf-8")

        st = self.h.run_cli("status", "--json")
        self.assertEqual(st.returncode, 0, st.stderr)
        data = json.loads(st.stdout)
        self.assertIsNone(data["last_backup_at"])

        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        run_res = self.h.run_cli("backup", "run")
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        self.assertTrue(self.h.read_state_json()["last_backup_ok"])

    # ------------------------------------------------------------------
    # Feature 2 Boundaries (5 tests)
    # ------------------------------------------------------------------

    def test_t2_f2_01_invalid_schedule_specs_rejected(self) -> None:
        self.h.run_cli("backup", "schedule", "daily")
        for bad in ("every:0m", "every:-5h", "every:10x", "Funday 12:00", "Mon 25:99", "bogus", ""):
            res = self.h.run_cli("backup", "schedule", bad)
            self.assertNotEqual(res.returncode, 0, f"Invalid schedule '{bad}' should fail")
            self.assertEqual(self.h.read_config_toml().get("schedule"), "daily")

    def test_t2_f2_02_inherit_rejected_for_global_schedule(self) -> None:
        res = self.h.run_cli("backup", "schedule", "inherit")
        self.assertNotEqual(res.returncode, 0)

    def test_t2_f2_03_schedule_unknown_folder(self) -> None:
        res = self.h.run_cli("backup", "schedule", "daily", "--folder", "NonExistentFolder")
        self.assertNotEqual(res.returncode, 0)

    def test_t2_f2_04_systemd_unavailable_still_writes_units(self) -> None:
        self.h.set_systemd_available(False)
        self.h.set_systemd_fail_cmd("daemon-reload", 1)
        res = self.h.run_cli("backup", "schedule", "every:2h")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.h.systemd_unit("lazydrive-backup.timer").exists())
        self.assertTrue(self.h.systemd_unit("lazydrive-backup.service").exists())

    def test_t2_f2_05_removing_folder_cleans_per_folder_timer(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "daily", "--folder", "Docs").returncode, 0)
        unit_dir = self.h.systemd_unit("lazydrive-backup.timer").parent
        self.assertTrue(list(unit_dir.glob("lazydrive-backup-*docs*.timer")))

        rm = self.h.run_cli("backup", "remove", "Docs")
        self.assertEqual(rm.returncode, 0, rm.stderr)
        self.assertEqual(list(unit_dir.glob("lazydrive-backup-*docs*.timer")), [])
        self.assertEqual(list(unit_dir.glob("lazydrive-backup-*docs*.service")), [])

    # ------------------------------------------------------------------
    # Feature 3 Boundaries (5 tests)
    # ------------------------------------------------------------------

    def test_t2_f3_01_duplicate_exclude_add_idempotent(self) -> None:
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.iso").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.iso").returncode, 0)
        excludes = self.h.read_config_toml().get("excludes", [])
        self.assertEqual(excludes.count("*.iso"), 1)

    def test_t2_f3_02_remove_nonexistent_exclude(self) -> None:
        before = self.h.run_cli("backup", "exclude", "list").stdout
        res = self.h.run_cli("backup", "exclude", "remove", "*.never_existed_xyz")
        self.assertNotEqual(res.returncode, 0)
        after = self.h.run_cli("backup", "exclude", "list").stdout
        self.assertEqual(before, after)

    def test_t2_f3_03_exclude_special_chars_and_spaces(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        pat1 = "my cache/**"
        pat2 = 'weird "quoted"/*.bak'
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", pat1).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", pat2).returncode, 0)

        cfg = self.h.read_config_toml()
        self.assertIn(pat1, cfg["excludes"])
        self.assertIn(pat2, cfg["excludes"])

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertIn(pat1, copy_calls[-1])
        self.assertIn(pat2, copy_calls[-1])

    def test_t2_f3_04_exclude_unknown_folder(self) -> None:
        res = self.h.run_cli("backup", "exclude", "add", "*.log", "--folder", "GhostFolder")
        self.assertNotEqual(res.returncode, 0)

    def test_t2_f3_05_empty_global_excludes_preserved(self) -> None:
        self.h.write_config_toml('remote_name = "gdrive"\nexcludes = ["*.tmp"]\n')
        self.assertEqual(self.h.run_cli("backup", "exclude", "remove", "*.tmp").returncode, 0)
        self.assertEqual(self.h.read_config_toml().get("excludes"), [])
        # Reloading via CLI does not silently re-populate DEFAULT_EXCLUDES
        ls = self.h.run_cli("backup", "exclude", "list")
        self.assertEqual(ls.returncode, 0)
        self.assertNotIn(".git/**", ls.stdout)

    # ------------------------------------------------------------------
    # Feature 4 Boundaries (5 tests)
    # ------------------------------------------------------------------

    def test_t2_f4_01_retention_disabled_zero_values(self) -> None:
        self.h.seed_historico({"2020-01-01_000000": {"Docs": {"old.txt": "x"}}})
        res = self.h.run_cli("backup", "prune", "--days", "0", "--keep", "0")
        self.assertEqual(res.returncode, 0, res.stderr)
        del_calls = [
            c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] in ("purge", "delete", "rmdir")
        ]
        self.assertEqual(del_calls, [])

    def test_t2_f4_02_prune_never_touches_paths_outside_historico(self) -> None:
        self.h.seed_lsjson(
            {
                "gdrive:Backups": [
                    {"Path": "Docs", "Name": "Docs", "Size": -1, "ModTime": "2020-01-01T00:00:00Z", "IsDir": True},
                    {"Path": "_historico", "Name": "_historico", "Size": -1, "ModTime": "2026-11-30T00:00:00Z", "IsDir": True},
                ],
                "gdrive:Backups/_historico": [
                    {"Path": "2020-01-01_000000", "Name": "2020-01-01_000000", "Size": -1, "ModTime": "2020-01-01T00:00:00Z", "IsDir": True}
                ],
                "gdrive:Backups/_historico/2020-01-01_000000": [],
            }
        )
        res = self.h.run_cli("backup", "prune", "--days", "30")
        self.assertEqual(res.returncode, 0, res.stderr)
        del_calls = [
            " ".join(c["argv"])
            for c in self.h.calls("rclone")
            if c["argv"] and c["argv"][0] in ("purge", "delete", "deletefile", "rmdir", "rmdirs")
        ]
        self.assertTrue(del_calls)
        for dc in del_calls:
            self.assertIn("_historico", dc)
            self.assertNotIn("Backups/Docs", dc)
        backups_items = [it["Name"] for it in self.h.read_mock_state()["rclone"]["lsjson"].get("gdrive:Backups", [])]
        self.assertIn("Docs", backups_items)

    def test_t2_f4_03_prune_empty_or_missing_historico(self) -> None:
        res_missing = self.h.run_cli("backup", "prune", "--days", "30")
        self.assertEqual(res_missing.returncode, 0, res_missing.stderr)

        self.h.seed_lsjson({"gdrive:Backups/_historico": []})
        res_empty = self.h.run_cli("backup", "prune", "--days", "30", "--keep", "5")
        self.assertEqual(res_empty.returncode, 0, res_empty.stderr)

    def test_t2_f4_04_prune_ignores_malformed_snapshot_names(self) -> None:
        self.h.seed_lsjson(
            {
                "gdrive:Backups/_historico": [
                    {"Path": "readme.txt", "Name": "readme.txt", "Size": 10, "ModTime": "2020-01-01T00:00:00Z", "IsDir": False},
                    {"Path": "not-a-timestamp", "Name": "not-a-timestamp", "Size": -1, "ModTime": "2020-01-01T00:00:00Z", "IsDir": True},
                ]
            }
        )
        res = self.h.run_cli("backup", "prune", "--days", "0", "--keep", "1")
        self.assertEqual(res.returncode, 0, res.stderr)
        del_calls = [
            " ".join(c["argv"])
            for c in self.h.calls("rclone")
            if c["argv"] and c["argv"][0] in ("purge", "delete", "deletefile", "rmdir", "rmdirs")
        ]
        self.assertEqual(del_calls, [])

    def test_t2_f4_05_history_limit_clamping(self) -> None:
        r_ok = self.h.run_cli("backup", "config", "--history-limit", "5")
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        cfg_ok = self.h.read_config_toml()
        self.assertIn("local_history_limit", cfg_ok)
        self.assertEqual(cfg_ok["local_history_limit"], 5)

        r_low = self.h.run_cli("backup", "config", "--history-limit", "0")
        if r_low.returncode == 0:
            cfg_low = self.h.read_config_toml()
            self.assertIn("local_history_limit", cfg_low)
            self.assertEqual(cfg_low["local_history_limit"], 1)
        else:
            self.assertEqual(self.h.read_config_toml().get("local_history_limit"), 5)

        r_high = self.h.run_cli("backup", "config", "--history-limit", "999999")
        if r_high.returncode == 0:
            cfg_high = self.h.read_config_toml()
            self.assertIn("local_history_limit", cfg_high)
            self.assertEqual(cfg_high["local_history_limit"], 10000)
        else:
            self.assertEqual(self.h.read_config_toml().get("local_history_limit"), 5)

    # ------------------------------------------------------------------
    # Feature 5 Boundaries (5 tests)
    # ------------------------------------------------------------------

    def test_t2_f5_01_invalid_bwlimit_specs_rejected(self) -> None:
        self.h.run_cli("backup", "config", "--bwlimit", "5M")
        for bad in ("fast", "-5M", "08:00", "99:99,5M"):
            res = self.h.run_cli("backup", "config", "--bwlimit", bad)
            self.assertNotEqual(res.returncode, 0, f"Invalid bwlimit '{bad}' should fail")
            self.assertEqual(self.h.read_config_toml().get("bwlimit"), "5M")

    def test_t2_f5_02_bwlimit_off_and_empty_omit_flag(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        self.assertEqual(self.h.run_cli("backup", "config", "--bwlimit", "off").returncode, 0)

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertNotIn("--bwlimit", copy_calls[-1])

    def test_t2_f5_03_invalid_retention_negative_rejected(self) -> None:
        r1 = self.h.run_cli("backup", "config", "--retention-days", "-1")
        self.assertNotEqual(r1.returncode, 0)
        r2 = self.h.run_cli("backup", "config", "--retention-max", "-2")
        self.assertNotEqual(r2.returncode, 0)

    def test_t2_f5_04_bwlimit_override_invalid_rejected(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        self.h.clear_calls()
        res = self.h.run_cli("backup", "run", "--bwlimit", "invalid_rate")
        self.assertNotEqual(res.returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertEqual(copy_calls, [])

    def test_t2_f5_05_rclone_failure_propagates_nonzero_and_records_error_state(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        self.h.set_rclone_exit_code("copy", 1, "network timeout")

        res = self.h.run_cli("backup", "run", "--notify")
        self.assertNotEqual(res.returncode, 0)
        st = self.h.read_state_json()
        self.assertFalse(st["last_backup_ok"])
        ns_calls = self.h.calls("notify-send")
        self.assertTrue(ns_calls)
        self.assertIn("critical", ns_calls[-1]["argv"])

    # ------------------------------------------------------------------
    # Feature 6 Boundaries (6 tests)
    # ------------------------------------------------------------------

    def test_t2_f6_01_run_when_all_folders_disabled(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        self.assertEqual(self.h.run_cli("backup", "disable", "Docs").returncode, 0)

        self.h.clear_calls()
        res = self.h.run_cli("backup", "run")
        self.assertEqual(res.returncode, 0, res.stderr)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] in ("copy", "sync")]
        self.assertEqual(copy_calls, [])
        self.assertNotIn("Traceback", res.stderr)

    def test_t2_f6_02_run_folder_when_explicitly_disabled(self) -> None:
        docs = self.h.make_folder("Docs")
        fotos = self.h.make_folder("Fotos")
        self.h.run_cli("backup", "add", str(docs))
        self.h.run_cli("backup", "add", str(fotos))
        self.assertEqual(self.h.run_cli("backup", "disable", "Docs").returncode, 0)

        self.h.clear_calls()
        res = self.h.run_cli("backup", "run", "--folder", "Docs")
        self.assertNotIn("Traceback", res.stderr)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] in ("copy", "sync")]
        for c in copy_calls:
            self.assertFalse(any("Fotos" in a for a in c))

    def test_t2_f6_03_enable_disable_unknown_folder(self) -> None:
        self.assertNotEqual(self.h.run_cli("backup", "enable", "DoesNotExist").returncode, 0)
        self.assertNotEqual(self.h.run_cli("backup", "disable", "DoesNotExist").returncode, 0)

    def test_t2_f6_04_utf8_and_spaces_folder_full_lifecycle(self) -> None:
        folder = self.h.make_folder("Pré Projeto 2026", {"anotação.txt": "olá mundo"})
        self.assertEqual(self.h.run_cli("backup", "add", str(folder)).returncode, 0)
        name = "Pré Projeto 2026"
        self.assertEqual(self.h.run_cli("backup", "disable", name).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "enable", name).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "every:3h", "--folder", name).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.lck", "--folder", name).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "run", "--folder", name).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "remove", name).returncode, 0)

    def test_t2_f6_05_derived_unique_names_collision_and_distinct_systemd_slugs(self) -> None:
        d1 = self.h.make_folder("alpha/docs")
        d2 = self.h.make_folder("beta/docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(d1)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(d2)).returncode, 0)

        cfg = self.h.read_config_toml()
        names = [b["name"] for b in cfg["backups"]]
        self.assertEqual(len(set(names)), 2)

        self.assertEqual(self.h.run_cli("backup", "schedule", "daily", "--folder", names[0]).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "weekly", "--folder", names[1]).returncode, 0)
        unit_dir = self.h.systemd_unit("lazydrive-backup.timer").parent
        timers = [p.name for p in unit_dir.glob("lazydrive-backup-*.timer")]
        self.assertEqual(len(timers), 2)

    def test_t2_f6_06_missing_source_folder_during_run_partial_resilience(self) -> None:
        d1 = self.h.make_folder("Healthy")
        d2 = self.h.make_folder("Doomed")
        self.assertEqual(self.h.run_cli("backup", "add", str(d1)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(d2)).returncode, 0)
        for p in d2.rglob("*"):
            if p.is_file():
                p.unlink()
        d2.rmdir()

        res = self.h.run_cli("backup", "run")
        self.assertNotEqual(res.returncode, 0)
        st = self.h.read_state_json()
        self.assertTrue(st["entries"][str(d1.resolve())]["ok"])

    # ------------------------------------------------------------------
    # Feature 7 Boundaries (5 tests)
    # ------------------------------------------------------------------

    def test_t2_f7_01_out_of_bounds_and_edge_mouse_coords(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(30, 90)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()

            for y, x in ((-1, -1), (999, 999), (0, 0), (29, 89)):
                mq.click(app, y, x)
                app.render()
            assert_panel_focused(self, scr, 1)

    def test_t2_f7_02_getmouse_raising_curses_error(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(30, 90)
            mq = FakeMouseQueue()  # empty -> raises curses.error
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key(curses.KEY_MOUSE)
            app.render()
            assert_panel_focused(self, scr, 1)

    def test_t2_f7_03_clicks_outside_modal_do_not_steal_focus(self) -> None:
        d = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(d))
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("1")
            app.handle_key("a")
            app.render()
            self.assertIsNotNone(find_modal_box(scr))

            b2 = find_panel_box(scr, "[2]")
            # Click top-left corner of [2] outside centered modal
            if b2 is not None:
                mq.click(app, b2[0] + 1, b2[1] + 1)
                app.render()
            self.assertIsNotNone(find_modal_box(scr))
            app.handle_key(27)
            app.render()
            assert_panel_focused(self, scr, 1)

    def test_t2_f7_04_double_click_right_click_wheel_on_empty_lists(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()

            for pid in (2, 3, 4, 5):
                box = find_panel_box(scr, f"[{pid}]")
                self.assertIsNotNone(box)
                cy, cx = box[0] + 2, box[1] + 2
                mq.double_click(app, cy, cx)
                app.render()
                if find_modal_box(scr) is not None:
                    app.handle_key(27)
                    app.render()
                mq.right_click(app, cy, cx)
                app.render()
                if find_modal_box(scr) is not None:
                    app.handle_key(27)
                    app.render()
                mq.wheel(app, cy, cx, direction="down", steps=3)
                mq.wheel(app, cy, cx, direction="up", steps=3)
                app.render()

    def test_t2_f7_05_mouse_clicks_after_resize_to_tiny_and_back(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()

            scr.resize(15, 45)
            app.handle_key(curses.KEY_RESIZE)
            app.render()
            b2 = find_panel_box(scr, "[2]")
            if b2 is not None:
                mq.click(app, b2[0] + 1, b2[1] + 2)
                app.render()

            scr.resize(8, 25)
            app.handle_key(curses.KEY_RESIZE)
            app.render()
            mq.click(app, 2, 2)
            app.render()

            scr.resize(30, 100)
            app.handle_key(curses.KEY_RESIZE)
            app.render()
            b4 = find_panel_box(scr, "[4]")
            self.assertIsNotNone(b4)
            mq.click(app, b4[0] + 1, b4[1] + 2)
            app.render()
            assert_panel_focused(self, scr, 4)

    # ------------------------------------------------------------------
    # Feature 8 Boundaries (5 tests)
    # ------------------------------------------------------------------

    def test_t2_f8_01_tiny_and_degenerate_terminal_sizes(self) -> None:
        long_utf8 = self.h.make_folder("Pasta_longa_çãõ_🚀_" + ("x" * 100))
        self.h.run_cli("backup", "add", str(long_utf8))
        with self.h.activate_env():
            for h, w in ((15, 45), (9, 29), (8, 25), (5, 15), (1, 10)):
                scr = E2EFakeScreen(h, w)
                app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
                app.handle_key("2")
                app.handle_key("D")
                pump_tui(app)
                app.handle_key("?")
                app.render()
                app.handle_key(27)
                app.render()
                self.assertEqual(scr.oob_attempts, [], f"OOB attempts at ({h}, {w}): {scr.oob_attempts}")

    def test_t2_f8_02_key_resize_mid_modal_and_mid_full_screen(self) -> None:
        with self.h.activate_env():
            scr = E2EFakeScreen(35, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("+")
            app.handle_key("+")
            app.handle_key("a")
            app.render()
            self.assertIsNotNone(find_modal_box(scr))

            scr.resize(12, 35)
            app.handle_key(curses.KEY_RESIZE)
            app.render()
            self.assertEqual(scr.oob_attempts, [])

            scr.resize(35, 110)
            app.handle_key(curses.KEY_RESIZE)
            app.render()
            self.assertEqual(scr.oob_attempts, [])
            self.assertIsNotNone(find_modal_box(scr))

    def test_t2_f8_03_rapid_plus_minus_clamping_and_expand_focused_false(self) -> None:
        self.h.write_config_toml("expand_focused_panel = false\n")
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 100)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("1")
            app.render()
            b2_when_1 = find_panel_box(scr, "[2]")

            app.handle_key("2")
            app.render()
            b2_when_2 = find_panel_box(scr, "[2]")
            self.assertEqual(b2_when_1[2], b2_when_2[2])

            for _ in range(6):
                app.handle_key("+")
                app.render()
            for _ in range(6):
                app.handle_key("_")
                app.render()
            self.assertEqual(scr.oob_attempts, [])
            self.assertIsNotNone(find_panel_box(scr, "[1]"))
            self.assertIsNotNone(find_panel_box(scr, "[5]"))

    def test_t2_f8_04_utf8_multibyte_and_long_line_truncation(self) -> None:
        long_name = "Relatório_2026_çãõ_🚀_" + ("x" * 180)
        d = self.h.make_folder("Utf8Long")
        self.h.run_cli("backup", "add", str(d), "--name", long_name)
        with self.h.activate_env():
            for h, w in ((24, 80), (15, 45)):
                scr = E2EFakeScreen(h, w)
                app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
                app.handle_key("2")
                app.handle_key("D")
                pump_tui(app)
                self.assertEqual(scr.oob_attempts, [])

    def test_t2_f8_05_unhandled_keys_and_cancel_on_quit(self) -> None:
        d = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(d))
        started_marker = self.h.base / "copy_started.flag"
        finished_marker = self.h.base / "copy_finished.flag"

        with self.h.activate_env():
            scr = E2EFakeScreen(30, 90)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            for ch in (-1, "", curses.KEY_F12, "\x00"):
                app.handle_key(ch)
            app.handle_key("2")
            app.render()
            assert_panel_focused(self, scr, 2)

            # Replace fake rclone with a slow copy wrapper to verify quit cancels active worker & exits loop
            slow_rc = self.h.fake_bin / "rclone"
            slow_rc.write_text(
                f"#!{sys.executable}\n"
                "import sys, time\n"
                "from pathlib import Path\n"
                f"STARTED = Path({str(started_marker)!r})\n"
                f"FINISHED = Path({str(finished_marker)!r})\n"
                "if len(sys.argv) > 1:\n"
                "    sub = sys.argv[1]\n"
                "    if sub == 'listremotes':\n"
                "        sys.stdout.write('gdrive:\\n')\n"
                "    elif sub == 'version':\n"
                "        sys.stdout.write('rclone v1.68.2-mock\\n')\n"
                "    elif sub in ('copy', 'sync'):\n"
                "        STARTED.write_text('1')\n"
                "        time.sleep(3.0)\n"
                "        FINISHED.write_text('1')\n",
                encoding="utf-8",
            )
            slow_rc.chmod(slow_rc.stat().st_mode | stat.S_IEXEC)

            app.handle_key("b")
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and not started_marker.exists():
                time.sleep(0.02)
            self.assertTrue(started_marker.exists(), "Backup worker did not start slow rclone")

            scr.push_keys("q")
            t = threading.Thread(target=app.run_loop, daemon=True)
            t.start()
            t.join(timeout=1.5)
            self.assertFalse(t.is_alive(), "run_loop did not exit on 'q'")
            time.sleep(0.25)
            self.assertFalse(finished_marker.exists(), "Quit should cancel active worker process")

    # ------------------------------------------------------------------
    # Feature 9 Boundaries (5 tests)
    # ------------------------------------------------------------------

    def test_t2_f9_01_empty_historico_and_empty_drive_remote(self) -> None:
        self.h.seed_lsjson({"gdrive:": [], "gdrive:Backups/_historico": []})
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("3")
            app.handle_key("R")
            pump_tui(app)

            # Empty snapshots tab: pressing Enter / restore / prune does not crash
            app.handle_key(10)
            app.render()

            drive_tab = find_tab_coords(scr, "[3]", "Drive")
            self.assertIsNotNone(drive_tab)
            mq.click(app, drive_tab[0], drive_tab[1])
            pump_tui(app)
            app.handle_key(10)
            app.render()

    def test_t2_f9_02_rclone_error_on_snapshots_and_drive_cd(self) -> None:
        self.h.seed_lsjson(
            {
                "gdrive:": [
                    {"Path": "Backups", "Name": "Backups", "Size": -1, "ModTime": "2026-11-30T08:00:00Z", "IsDir": True}
                ],
                "gdrive:Backups": [
                    {"Path": "BrokenDir", "Name": "BrokenDir", "Size": -1, "ModTime": "2026-11-30T08:00:00Z", "IsDir": True}
                ],
            }
        )
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("3")
            app.render()
            drive_tab = find_tab_coords(scr, "[3]", "Drive")
            self.assertIsNotNone(drive_tab)
            mq.click(app, drive_tab[0], drive_tab[1])
            app.handle_key("R")
            pump_tui(app)

            self.assertIsNotNone(find_row_coords(scr, "[3]", "Backups"))
            app.handle_key(10)
            pump_tui(app)
            self.assertIsNotNone(find_row_coords(scr, "[3]", "BrokenDir"))

            # Inject lsjson failure before descending into BrokenDir
            self.h.set_rclone_exit_code("lsjson", 1, "token expired")
            app.handle_key(10)
            pump_tui(app)
            b3 = find_panel_box(scr, "[3]")
            self.assertIsNotNone(b3)
            self.assertNotIn("BrokenDir", scr.row_text(b3[0]))
            self.assertEqual(scr.oob_attempts, [])

            # Refresh while lsjson errors (Snapshots & Drive) does not crash
            app.handle_key("R")
            pump_tui(app)
            self.assertEqual(scr.oob_attempts, [])

    def test_t2_f9_03_snapshots_restore_cancel_makes_no_changes(self) -> None:
        self.h.seed_historico({"2026-11-28_100000": {"Docs": {"a.txt": "data"}}})
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("3")
            app.handle_key("R")
            pump_tui(app)

            act = find_footer_action(scr, "restaur", "restore")
            key = act[0] if act else discover_help_action(app, scr, "restaur", "restore")
            self.assertIsNotNone(key)
            self.h.clear_calls()
            app.handle_key(key)
            app.render()
            if find_modal_box(scr) is not None:
                app.handle_key(27)  # Cancel with Esc
            pump_tui(app)

            mutating = [
                c["argv"]
                for c in self.h.calls("rclone")
                if c["argv"] and c["argv"][0] == "copy" and "--dry-run" not in c["argv"]
            ]
            self.assertEqual(mutating, [])

    def test_t2_f9_04_snapshots_prune_when_retention_disabled(self) -> None:
        self.h.write_config_toml("retention_days = 0\nretention_max_snapshots = 0\n")
        self.h.seed_historico({"2020-01-01_000000": {"Docs": {"a.txt": "old"}}})
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("3")
            app.handle_key("R")
            pump_tui(app)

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

            del_calls = [
                c["argv"]
                for c in self.h.calls("rclone")
                if c["argv"] and c["argv"][0] in ("purge", "delete", "rmdir")
            ]
            self.assertEqual(del_calls, [])

    def test_t2_f9_05_drive_filter_zero_matches_and_utf8_drill(self) -> None:
        self.h.seed_lsjson(
            {
                "gdrive:": [
                    {"Path": "Meus Arquivos", "Name": "Meus Arquivos", "Size": -1, "ModTime": "2026-11-30T08:00:00Z", "IsDir": True}
                ],
                "gdrive:Meus Arquivos": [
                    {"Path": "Pré-Projeto 2026", "Name": "Pré-Projeto 2026", "Size": -1, "ModTime": "2026-11-30T08:00:00Z", "IsDir": True}
                ],
                "gdrive:Meus Arquivos/Pré-Projeto 2026": [
                    {"Path": "ata.pdf", "Name": "ata.pdf", "Size": 1024, "ModTime": "2026-11-30T08:00:00Z", "IsDir": False}
                ],
            }
        )
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("3")
            app.render()
            drive_tab = find_tab_coords(scr, "[3]", "Drive")
            self.assertIsNotNone(drive_tab)
            mq.click(app, drive_tab[0], drive_tab[1])
            app.handle_key("R")
            pump_tui(app)

            app.handle_key(10)
            pump_tui(app)
            b3_1 = find_panel_box(scr, "[3]")
            self.assertIsNotNone(b3_1)
            self.assertIn("Meus Arquivos", scr.row_text(b3_1[0]) + "\n" + panel_interior_text(scr, "[3]"))
            self.assertIsNotNone(find_row_coords(scr, "[3]", "Pré-Projeto 2026"))

            app.handle_key(10)
            pump_tui(app)
            b3_2 = find_panel_box(scr, "[3]")
            self.assertIsNotNone(b3_2)
            self.assertIn("Pré-Projeto 2026", scr.row_text(b3_2[0]) + "\n" + panel_interior_text(scr, "[3]"))
            self.assertIsNotNone(find_row_coords(scr, "[3]", "ata.pdf"))

            # Apply filter matching zero items (via / or footer filter action)
            flt_act = find_footer_action(scr, "filtr", "filter", "/")
            flt_key = flt_act[0] if flt_act else "/"
            app.handle_key(flt_key)
            app.render()
            if find_modal_box(scr) is not None:
                submit_modal_text(app, "zzz_no_match_zzz")
                app.render()
                self.assertIsNone(find_row_coords(scr, "[3]", "ata.pdf"))

    # ------------------------------------------------------------------
    # Feature 10 Boundaries (5 tests)
    # ------------------------------------------------------------------

    def test_t2_f10_01_invalid_schedule_spec_in_modal_rejected(self) -> None:
        self.h.run_cli("backup", "schedule", "daily")
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("1")
            app.handle_key("s")
            submit_schedule_modal(app, scr, "every:0m")
            pump_tui(app)
            self.assertEqual(self.h.read_config_toml().get("schedule"), "daily")

    def test_t2_f10_02_invalid_bwlimit_spec_in_regras_rejected(self) -> None:
        self.h.write_config_toml('bwlimit = "4M"\n')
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

            row = scroll_to_row_any(app, scr, "[3]", ["bwlimit", "Limite de banda", "Banda"])
            self.assertIsNotNone(row)
            mq.click(app, row[0], row[1])
            app.render()
            edit_act = find_footer_action(scr, "edit", "alter", "mudar")
            app.handle_key(edit_act[0] if edit_act else 10)
            app.render()
            if find_modal_box(scr) is not None:
                submit_modal_text(app, "99Z")
            pump_tui(app)
            self.assertEqual(self.h.read_config_toml().get("bwlimit"), "4M")

    def test_t2_f10_03_out_of_range_numeric_rules_rejected_or_clamped(self) -> None:
        self.h.write_config_toml("retention_days = 10\ntransfers = 8\n")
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

            row = scroll_to_row_any(app, scr, "[3]", ["transfers", "Transferências"])
            self.assertIsNotNone(row)
            mq.click(app, row[0], row[1])
            app.render()
            edit_act = find_footer_action(scr, "edit", "alter", "mudar")
            app.handle_key(edit_act[0] if edit_act else 10)
            app.render()
            if find_modal_box(scr) is not None:
                submit_modal_text(app, "999")
            pump_tui(app)
            val = self.h.read_config_toml().get("transfers", 8)
            self.assertLessEqual(val, 32)
            self.assertGreaterEqual(val, 1)

    def test_t2_f10_04_duplicate_and_empty_exclusion_pattern_in_tui(self) -> None:
        self.h.write_config_toml('excludes = [".git/**"]\n')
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

            add_act = find_footer_action(scr, "add", "adicion", "nova", "inclu")
            add_key = add_act[0] if add_act else discover_help_action(app, scr, "adicion", "exclus", "add")
            self.assertIsNotNone(add_key)

            # Duplicate exclusion
            app.handle_key(add_key)
            app.render()
            submit_modal_text(app, ".git/**")
            pump_tui(app)
            self.assertEqual(self.h.read_config_toml().get("excludes", []).count(".git/**"), 1)

            # Empty exclusion
            app.handle_key(add_key)
            app.render()
            submit_modal_text(app, "")
            pump_tui(app)
            self.assertNotIn("", self.h.read_config_toml().get("excludes", []))

    def test_t2_f10_05_add_folder_boundary_cases_in_tui(self) -> None:
        mp = self.h.home / "GoogleDrive"
        mp.mkdir(parents=True, exist_ok=True)
        valid_utf8 = self.h.make_folder("Pasta Única 2026")
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())

            # Nonexistent path rejected
            app.handle_key("a")
            submit_modal_text(app, str(self.h.home / "does_not_exist"))
            self.assertEqual(self.h.read_config_toml().get("backups", []), [])

            # Mount point rejected
            app.handle_key("a")
            submit_modal_text(app, str(mp))
            self.assertEqual(self.h.read_config_toml().get("backups", []), [])

            # Valid UTF-8 with spaces accepted
            app.handle_key("a")
            submit_modal_text(app, str(valid_utf8))
            backups = self.h.read_config_toml().get("backups", [])
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0]["name"], "Pasta Única 2026")


if __name__ == "__main__":
    unittest.main()
