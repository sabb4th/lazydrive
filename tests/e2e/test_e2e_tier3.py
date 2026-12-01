"""Tier 3 E2E Tests: Pairwise Cross-Feature Combination Tests (17 tests)."""

from __future__ import annotations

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
    discover_help_action,
    find_footer_action,
    find_modal_box,
    find_panel_box,
    find_row_coords,
    find_tab_coords,
    pump_tui,
    scroll_to_row_any,
    submit_modal_text,
    submit_schedule_modal,
)


class Tier3PairwiseCombinationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = E2EHarness()

    def tearDown(self) -> None:
        self.h.cleanup()

    # ------------------------------------------------------------------
    # CLI / Backend Pairwise Combinations (10 tests)
    # ------------------------------------------------------------------

    def test_t3_01_f1_f5_mount_with_bwlimit_strata_bookmark_and_status(self) -> None:
        self.assertEqual(self.h.run_cli("backup", "config", "--mount-bwlimit", "8M").returncode, 0)
        self.assertEqual(self.h.run_cli("mount").returncode, 0)

        mount_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "mount"]
        self.assertTrue(mount_calls)
        idx = mount_calls[-1].index("--bwlimit")
        self.assertEqual(mount_calls[-1][idx + 1], "8M")
        self.assertTrue(self.h.bookmarks_path().exists())

        st = json.loads(self.h.run_cli("status", "--json").stdout)
        self.assertTrue(st["strata_bookmarked"])

    def test_t3_02_f2_f6_per_folder_schedule_vs_disabled_folder(self) -> None:
        d_en = self.h.make_folder("EnabledDir")
        d_dis = self.h.make_folder("DisabledDir")
        self.assertEqual(self.h.run_cli("backup", "add", str(d_en)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(d_dis)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "every:2h", "--folder", "EnabledDir").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "daily", "--folder", "DisabledDir").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "disable", "DisabledDir").returncode, 0)

        show = self.h.run_cli("backup", "schedule", "show")
        self.assertEqual(show.returncode, 0, show.stderr)
        self.assertIn("EnabledDir", show.stdout)
        self.assertIn("every:2h", show.stdout)

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertEqual(len(copy_calls), 1)
        self.assertTrue(any("EnabledDir" in a for a in copy_calls[0]))

    def test_t3_03_f3_f5_merged_excludes_with_bwlimit_timetable_and_override(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.glob").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.loc", "--folder", "Docs").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "config", "--bwlimit", "08:00,2M 22:00,off").returncode, 0)

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run", "--bwlimit", "512K").returncode, 0)
        copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        argv = copy_calls[-1]
        self.assertIn("*.glob", argv)
        self.assertIn("*.loc", argv)
        self.assertEqual(argv[argv.index("--bwlimit") + 1], "512K")

    def test_t3_04_f4_f6_folder_run_auto_prune_and_history_limit(self) -> None:
        d1 = self.h.make_folder("Docs")
        d2 = self.h.make_folder("Media")
        self.assertEqual(self.h.run_cli("backup", "add", str(d1)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(d2)).returncode, 0)
        self.assertEqual(
            self.h.run_cli(
                "backup", "config", "--auto-prune", "on", "--retention-max", "2", "--retention-days", "0", "--history-limit", "3"
            ).returncode,
            0,
        )
        now = datetime.now()
        tss = [(now - timedelta(days=d)).strftime("%Y-%m-%d_%H%M%S") for d in (9, 6, 3, 1)]
        self.h.seed_historico({ts: {"Docs": {"a.txt": ts}} for ts in tss})

        for _ in range(4):
            self.assertEqual(self.h.run_cli("backup", "run", "--folder", "Docs").returncode, 0)

        st = self.h.read_state_json()
        self.assertEqual(len(st["history"]), 3)
        del_calls = [
            " ".join(c["argv"])
            for c in self.h.calls("rclone")
            if c["argv"] and c["argv"][0] in ("purge", "delete", "rmdir")
        ]
        self.assertTrue(any(tss[0] in dc for dc in del_calls))

    def test_t3_05_f1_f3_add_exclude_and_sync_with_backup_dir(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs), "--mode", "sync").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.cache", "--folder", "Docs").returncode, 0)

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", str(docs), "--mode", "sync").returncode, 0)
        sync_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "sync"]
        self.assertTrue(sync_calls)
        self.assertIn("--backup-dir", sync_calls[-1])
        self.assertIn("*.cache", sync_calls[-1])

    def test_t3_06_f2_f3_f6_multi_folder_distinct_modes_schedules_excludes(self) -> None:
        d1 = self.h.make_folder("Work")
        d2 = self.h.make_folder("Photos")
        d3 = self.h.make_folder("Archive")
        self.assertEqual(self.h.run_cli("backup", "add", str(d1), "--mode", "sync").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(d2), "--mode", "copy").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "add", str(d3)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "disable", "Archive").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "Mon,Fri 09:00", "--folder", "Work").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.tmp2", "--folder", "Work").returncode, 0)

        ls = self.h.run_cli("backup", "list")
        self.assertEqual(ls.returncode, 0)
        self.assertIn("Work", ls.stdout)
        self.assertIn("Photos", ls.stdout)

        self.h.clear_calls()
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
        rcalls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] in ("copy", "sync")]
        self.assertEqual(len(rcalls), 2)
        work_call = next(c for c in rcalls if any("Work" in a for a in c))
        photos_call = next(c for c in rcalls if any("Photos" in a for a in c))
        self.assertEqual(work_call[0], "sync")
        self.assertIn("*.tmp2", work_call)
        self.assertEqual(photos_call[0], "copy")
        self.assertNotIn("*.tmp2", photos_call)

    def test_t3_07_f4_f5_combined_backup_config_show_and_prune_dry_run(self) -> None:
        now = datetime.now()
        old_ts = (now - timedelta(days=20)).strftime("%Y-%m-%d_%H%M%S")
        self.h.seed_historico({old_ts: {"Docs": {"a.txt": "x"}}})

        res = self.h.run_cli(
            "backup",
            "config",
            "--bwlimit",
            "3M",
            "--mount-bwlimit",
            "6M",
            "--retention-days",
            "10",
            "--retention-max",
            "2",
            "--auto-prune",
            "on",
            "--history-limit",
            "40",
        )
        self.assertEqual(res.returncode, 0, res.stderr)

        show = self.h.run_cli("backup", "config", "show")
        self.assertEqual(show.returncode, 0)
        self.assertIn("3M", show.stdout)
        self.assertIn("6M", show.stdout)
        self.assertIn("40", show.stdout)

        dry = self.h.run_cli("backup", "prune", "--dry-run")
        self.assertEqual(dry.returncode, 0)
        self.assertIn("[DRY-RUN]", dry.stdout)
        mutating = [
            c["argv"]
            for c in self.h.calls("rclone")
            if c["argv"]
            and c["argv"][0] in ("purge", "delete", "rmdir", "rmdirs")
            and "--dry-run" not in c["argv"]
        ]
        self.assertEqual(mutating, [])

    def test_t3_08_f1_f4_log_rotation_and_state_history_cap(self) -> None:
        docs = self.h.make_folder("Docs")
        self.assertEqual(self.h.run_cli("backup", "add", str(docs)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "config", "--history-limit", "2").returncode, 0)

        log_path = self.h.backup_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_bytes(b"A" * (5 * 1024 * 1024 + 64))

        for _ in range(3):
            self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)

        self.assertTrue(log_path.with_name("backup.log.1").exists())
        self.assertLess(log_path.stat().st_size, 100_000)
        self.assertEqual(len(self.h.read_state_json()["history"]), 2)

    def test_t3_09_f2_f1_auth_schedule_automount_doctor_and_status(self) -> None:
        self.assertEqual(
            self.h.run_cli("auth", "--remote", "workdrive", "--client-id", "cid", "--client-secret", "sec").returncode,
            0,
        )
        self.assertEqual(self.h.run_cli("backup", "schedule", "Mon,Fri 08:00").returncode, 0)
        self.assertEqual(self.h.run_cli("mount", "--enable-autostart").returncode, 0)

        doc = self.h.run_cli("doctor")
        self.assertEqual(doc.returncode, 0, doc.stdout)
        st = json.loads(self.h.run_cli("status", "--json").stdout)
        self.assertEqual(st["remote_name"], "workdrive")
        self.assertTrue(st["timer"]["enabled"])
        self.assertTrue(st["automount"]["enabled"])

    def test_t3_10_f6_f3_f4_legacy_config_and_state_upgraded_via_r3_cli(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.write_config_toml(
            f'remote_name = "gdrive"\n'
            f'[[backups]]\n'
            f'source = "{docs}"\n'
            f'name = "Docs"\n'
        )
        self.h.write_state_json(
            {
                "last_backup_at": "2026-11-01T10:00:00",
                "last_backup_ok": True,
                "entries": {},
                "history": [{"timestamp": f"2026-11-01T10:{i:02d}:00", "name": "Docs", "ok": True} for i in range(25)],
            }
        )
        now = datetime.now()
        old_ts = (now - timedelta(days=50)).strftime("%Y-%m-%d_%H%M%S")
        self.h.seed_historico({old_ts: {"Docs": {"a.txt": "old"}}})

        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.bak", "--folder", "Docs").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "prune", "--days", "30").returncode, 0)
        cfg = self.h.read_config_toml()
        self.assertIn("*.bak", cfg["backups"][0]["excludes"])
        self.assertEqual(len(self.h.read_state_json()["history"]), 25)

    # ------------------------------------------------------------------
    # TUI + Config + CLI Pairwise Combinations (7 tests)
    # ------------------------------------------------------------------

    def test_t3_11_tui_schedule_builder_systemd_and_cli_schedule_show_sync(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("1")
            app.handle_key("s")
            submit_schedule_modal(app, scr, "every:2h")
            pump_tui(app)

            app.handle_key("2")
            app.render()
            app.handle_key("s")
            submit_schedule_modal(app, scr, "Mon,Fri 08:30")
            pump_tui(app)

            show = self.h.run_cli("backup", "schedule", "show")
            self.assertEqual(show.returncode, 0)
            self.assertIn("every:2h", show.stdout)
            self.assertIn("Mon,Fri 08:30", show.stdout)

            # Override global via CLI and refresh TUI
            self.assertEqual(self.h.run_cli("backup", "schedule", "daily").returncode, 0)
            app.handle_key("R")
            pump_tui(app)
            self.assertEqual(app.config.schedule, "daily")
            self.assertEqual(app.config.backups[0].schedule, "Mon,Fri 08:30")

    def test_t3_12_tui_regras_bwlimit_and_cli_mount_backup_override(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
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
                (["bwlimit", "Limite de banda", "Banda"], "4M"),
                (["mount_bwlimit", "Limite mount", "Banda mount", "Montagem"], "2M"),
            ]
            for candidates, val in edits:
                row = scroll_to_row_any(app, scr, "[3]", candidates)
                self.assertIsNotNone(row, f"Rule row {candidates!r} not found in [3] Regras")
                mq.click(app, row[0], row[1])
                app.render()
                act = find_footer_action(scr, "edit", "alter", "mudar")
                app.handle_key(act[0] if act else 10)
                app.render()
                if find_modal_box(scr) is not None:
                    submit_modal_text(app, val)
                pump_tui(app)

            self.h.clear_calls()
            self.assertEqual(self.h.run_cli("mount").returncode, 0)
            self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
            self.assertEqual(self.h.run_cli("backup", "run", "--bwlimit", "1M").returncode, 0)

            rcalls = [c["argv"] for c in self.h.calls("rclone")]
            mnt = next(a for a in rcalls if a and a[0] == "mount")
            copies = [a for a in rcalls if a and a[0] == "copy"]
            self.assertIn("--bwlimit", mnt)
            self.assertEqual(mnt[mnt.index("--bwlimit") + 1], "2M")
            self.assertIn("--bwlimit", copies[0])
            self.assertEqual(copies[0][copies[0].index("--bwlimit") + 1], "4M")
            self.assertIn("--bwlimit", copies[1])
            self.assertEqual(copies[1][copies[1].index("--bwlimit") + 1], "1M")

    def test_t3_13_tui_regras_excludes_and_cli_exclude_list_run(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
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
            app.handle_key(add_key)
            app.render()
            submit_modal_text(app, "*.log")
            pump_tui(app)

            ls = self.h.run_cli("backup", "exclude", "list")
            self.assertIn("*.log", ls.stdout)
            self.h.clear_calls()
            self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
            copy_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
            self.assertIn("*.log", copy_calls[-1])

    def test_t3_14_tui_retention_prune_and_cli_prune_dry_run(self) -> None:
        now = datetime.now()
        tss = [(now - timedelta(days=d)).strftime("%Y-%m-%d_%H%M%S") for d in (25, 15, 3, 1)]
        self.h.seed_historico({ts: {"Docs": {"a.txt": ts}} for ts in tss})
        self.h.write_config_toml("retention_days = 7\nretention_max_snapshots = 2\n")

        dry = self.h.run_cli("backup", "prune", "--dry-run")
        self.assertEqual(dry.returncode, 0)
        self.assertIn("[DRY-RUN]", dry.stdout)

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

            delete_calls = [c["argv"] for c in self.h.calls("rclone") if c["argv"][0] == "delete"]
            self.assertIn(["delete", "gdrive:Backups/_historico", "--min-age", "7d"], delete_calls)
            remote_tree = self.h.read_mock_state()["rclone"]["lsjson"]
            kept = {item["Name"] for item in remote_tree["gdrive:Backups/_historico"]}
            self.assertEqual(kept, set(tss[2:]))

    def test_t3_15_tui_folder_disable_mode_toggle_and_cli_run(self) -> None:
        docs = self.h.make_folder("Docs")
        fotos = self.h.make_folder("Fotos")
        self.h.run_cli("backup", "add", str(docs))
        self.h.run_cli("backup", "add", str(fotos))

        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app.handle_key("2")
            app.render()
            app.handle_key("M")  # Docs -> sync
            app.handle_key("j")  # Select Fotos
            app.render()

            act = find_footer_action(scr, "ativ", "desativ", "habilit", "toggle", "enable", "disable")
            key = act[0] if act else discover_help_action(app, scr, "ativ", "desativ", "habilit", "toggle")
            self.assertIsNotNone(key)
            app.handle_key(key)
            pump_tui(app)

            self.h.clear_calls()
            self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)
            rcalls = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] in ("copy", "sync")]
            self.assertEqual(len(rcalls), 1)
            self.assertEqual(rcalls[0][0], "sync")
            self.assertTrue(any("Docs" in a for a in rcalls[0]))

    def test_t3_16_legacy_config_to_tui_regras_edit_to_cli_status(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.write_config_toml(
            f'remote_name = "gdrive"\n'
            f'mount_point = "~/GoogleDrive"\n'
            f'[[backups]]\n'
            f'source = "{docs}"\n'
            f'name = "Docs"\n'
        )
        self.h.write_state_json({"last_backup_at": "2026-11-29T10:00:00", "last_backup_ok": True, "history": []})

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
            self.assertIsNotNone(row, "Rule row bwlimit not found in [3] Regras")
            mq.click(app, row[0], row[1])
            app.render()
            act = find_footer_action(scr, "edit", "alter", "mudar")
            app.handle_key(act[0] if act else 10)
            app.render()
            if find_modal_box(scr) is not None:
                submit_modal_text(app, "6M")
            pump_tui(app)

            st = json.loads(self.h.run_cli("status", "--json").stdout)
            self.assertEqual(st["backup_count"], 1)
            self.assertEqual(self.h.read_config_toml().get("bwlimit"), "6M")

    def test_t3_17_tui_comandos_tab_audit_parity_with_mock_logs(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))
        with self.h.activate_env():
            scr = E2EFakeScreen(36, 150)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("m")
            pump_tui(app)
            app.handle_key("2")
            app.handle_key("b")
            pump_tui(app)

            cmd_tab = find_tab_coords(scr, "[5]", "Comandos")
            self.assertIsNotNone(cmd_tab)
            mq.click(app, cmd_tab[0], cmd_tab[1])
            app.render()
            b5 = find_panel_box(scr, "[5]")
            p5_txt = "\n".join(scr.row_text(y)[b5[1] : b5[1] + b5[3]] for y in range(b5[0], b5[0] + b5[2]))
            self.assertIn("mount", p5_txt)
            self.assertIn("copy", p5_txt)


if __name__ == "__main__":
    unittest.main()
