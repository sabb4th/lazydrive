"""Tier 4 E2E Tests: Full Real-World Production Workload Scenarios (9 tests)."""

from __future__ import annotations

import curses
import json
import shlex
import subprocess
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
    find_footer_chip_any,
    find_modal_box,
    find_panel_box,
    find_row_coords,
    find_tab_coords,
    pump_tui,
    scroll_to_row_any,
    submit_modal_text,
    submit_schedule_modal,
)


class Tier4ProductionScenariosTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = E2EHarness()

    def tearDown(self) -> None:
        self.h.cleanup()

    # ------------------------------------------------------------------
    # CLI / Systemd Replay Production Scenarios (5 tests)
    # ------------------------------------------------------------------

    def test_t4_01_full_onboarding_to_systemd_execstart_replay(self) -> None:
        # Unauthenticated initially -> doctor fails
        self.h.set_rclone_remotes({})
        doc_fail = self.h.run_cli("doctor")
        self.assertEqual(doc_fail.returncode, 1)

        # Authenticate, mount, autostart, open
        self.assertEqual(
            self.h.run_cli("auth", "--remote", "prod", "--client-id", "prod-cid", "--client-secret", "prod-sec").returncode,
            0,
        )
        self.assertEqual(self.h.run_cli("mount").returncode, 0)
        self.assertEqual(self.h.run_cli("mount", "--enable-autostart").returncode, 0)
        self.assertEqual(self.h.run_cli("open").returncode, 0)
        self.assertTrue(self.h.wait_for_call("strata"))

        # Add 3 folders & configure schedules, excludes, bwlimit, retention
        d1 = self.h.make_folder("Docs")
        d2 = self.h.make_folder("Projetos")
        d3 = self.h.make_folder("Fotos")
        for d in (d1, d2, d3):
            self.assertEqual(self.h.run_cli("backup", "add", str(d)).returncode, 0)

        self.assertEqual(self.h.run_cli("backup", "schedule", "daily").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "Mon,Fri 09:00", "--folder", "Docs").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.iso").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "config", "--bwlimit", "5M", "--retention-days", "30").returncode, 0)

        # Replay ExecStart= from generated systemd services
        unit_dir = self.h.systemd_unit("lazydrive-backup.service").parent
        global_svc = self.h.systemd_unit("lazydrive-backup.service").read_text(encoding="utf-8")
        docs_svcs = [p for p in unit_dir.glob("lazydrive-backup-*docs*.service")]
        self.assertTrue(docs_svcs)
        docs_svc = docs_svcs[0].read_text(encoding="utf-8")

        def _extract_exec(unit_txt: str) -> list[str]:
            for line in unit_txt.splitlines():
                if line.startswith("ExecStart="):
                    return shlex.split(line.split("=", 1)[1].strip())
            raise AssertionError(f"ExecStart= missing in unit:\n{unit_txt}")

        self.h.clear_calls()
        g_cmd = _extract_exec(global_svc)
        g_proc = subprocess.run(g_cmd, env=self.h.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(g_proc.returncode, 0, g_proc.stderr)
        self.assertEqual(
            len([c for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] in ("copy", "sync")]),
            3,
        )
        self.assertTrue(self.h.calls("notify-send"))

        self.h.clear_calls()
        d_cmd = _extract_exec(docs_svc)
        d_proc = subprocess.run(d_cmd, env=self.h.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(d_proc.returncode, 0, d_proc.stderr)
        d_copies = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] in ("copy", "sync")]
        self.assertEqual(len(d_copies), 1)
        self.assertTrue(any("Docs" in a for a in d_copies[0]))
        self.assertIn("5M", d_copies[0])

        st = json.loads(self.h.run_cli("status", "--json").stdout)
        self.assertTrue(st["last_backup_ok"])
        self.assertEqual(st["backup_count"], 3)

    def test_t4_02_multi_run_sync_lifecycle_historico_auto_prune_history_cap(self) -> None:
        docs = self.h.make_folder("Docs", {"doc.txt": "v1"})
        self.assertEqual(self.h.run_cli("backup", "add", str(docs), "--mode", "sync").returncode, 0)
        self.assertEqual(
            self.h.run_cli(
                "backup", "config", "--retention-max", "3", "--retention-days", "0", "--auto-prune", "on", "--history-limit", "4"
            ).returncode,
            0,
        )

        now = datetime.now()
        for run_idx in range(6):
            # Seed accumulating _historico snapshots before each run
            snaps = {
                (now - timedelta(days=20 - i)).strftime("%Y-%m-%d_%H%M%S"): {"Docs": {"doc.txt": f"v{i}"}}
                for i in range(run_idx + 1)
            }
            self.h.seed_historico(snaps)
            res = self.h.run_cli("backup", "run")
            self.assertEqual(res.returncode, 0, res.stderr)

        state = self.h.read_state_json()
        self.assertEqual(len(state["history"]), 4)
        hist_entries = self.h.read_mock_state()["rclone"]["lsjson"].get("gdrive:Backups/_historico", [])
        self.assertLessEqual(len(hist_entries), 3)
        self.assertTrue(self.h.backup_log_path().exists())

    def test_t4_03_partial_failure_resilience_critical_notify_and_bwlimit_recovery(self) -> None:
        d1 = self.h.make_folder("GoodDir")
        d2 = self.h.make_folder("FlakyDir")
        d3 = self.h.make_folder("DisabledDir")
        for d in (d1, d2, d3):
            self.assertEqual(self.h.run_cli("backup", "add", str(d)).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "disable", "DisabledDir").returncode, 0)
        self.h.add_rclone_fail_target("FlakyDir", code=1, err="rate limit exceeded")

        fail_res = self.h.run_cli("backup", "run", "--notify")
        self.assertEqual(fail_res.returncode, 1)
        ns_calls = self.h.calls("notify-send")
        self.assertTrue(ns_calls)
        self.assertIn("critical", ns_calls[-1]["argv"])

        st1 = self.h.read_state_json()
        self.assertFalse(st1["last_backup_ok"])
        self.assertTrue(st1["entries"][str(d1.resolve())]["ok"])
        self.assertFalse(st1["entries"][str(d2.resolve())]["ok"])
        self.assertNotIn(str(d3.resolve()), st1["entries"])

        # Clear transient error and recover with --bwlimit 2M
        self.h.update_mock_state(lambda s: s["rclone"].__setitem__("fail_targets", []))
        self.h.clear_calls()
        rec_res = self.h.run_cli("backup", "run", "--bwlimit", "2M", "--notify")
        self.assertEqual(rec_res.returncode, 0, rec_res.stderr)
        self.assertTrue(self.h.read_state_json()["last_backup_ok"])
        copies = [c["argv"] for c in self.h.calls("rclone") if c["argv"] and c["argv"][0] == "copy"]
        self.assertEqual(len(copies), 2)
        self.assertTrue(all("--bwlimit" in a and "2M" in a for a in copies))

    def test_t4_04_legacy_v010_upgrade_migration_e2e(self) -> None:
        docs = self.h.make_folder("Docs")
        fotos = self.h.make_folder("Fotos")
        self.h.write_config_toml(
            f'remote_name = "gdrive"\n'
            f'mount_point = "~/GoogleDrive"\n'
            f'backup_mode = "copy"\n'
            f'schedule = "daily"\n'
            f'[[backups]]\n'
            f'source = "{docs}"\n'
            f'name = "Docs"\n'
            f'[[backups]]\n'
            f'source = "{fotos}"\n'
            f'name = "Fotos"\n'
        )
        self.h.write_state_json(
            {
                "last_backup_at": "2026-11-28T07:00:00",
                "last_backup_ok": True,
                "entries": {str(docs.resolve()): {"ok": True, "last_run": "2026-11-28T07:00:00"}},
                "history": [{"timestamp": f"2026-11-28T07:{i:02d}:00", "name": "Docs", "ok": True} for i in range(25)],
            }
        )
        self.h.systemd_unit("lazydrive-backup.timer").parent.mkdir(parents=True, exist_ok=True)
        self.h.systemd_unit("lazydrive-backup.timer").write_text("[Timer]\nOnCalendar=daily\n", encoding="utf-8")

        self.assertEqual(self.h.run_cli("backup", "disable", "Fotos").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "schedule", "Mon,Wed 10:00", "--folder", "Docs").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "*.raw", "--folder", "Docs").returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "config", "--bwlimit", "4M", "--history-limit", "50").returncode, 0)

        now = datetime.now()
        old_ts = (now - timedelta(days=45)).strftime("%Y-%m-%d_%H%M%S")
        self.h.seed_historico({old_ts: {"Docs": {"a.txt": "old"}}})
        self.assertEqual(self.h.run_cli("backup", "prune", "--days", "30").returncode, 0)

        st = json.loads(self.h.run_cli("status", "--json").stdout)
        self.assertEqual(st["backup_count"], 2)
        self.assertEqual(st["schedule"], "daily")
        self.assertEqual(len(self.h.read_state_json()["history"]), 25)

    def test_t4_05_shebang_direct_exec_utf8_paths_and_spaces_lifecycle(self) -> None:
        utf8_dir = self.h.make_folder("Documentos & Notas/Pré-Projeto 2026", {"resumo final.txt": "olá çãõ"})
        self.assertEqual(self.h.run_cli("backup", "add", str(utf8_dir), direct_shebang=True).returncode, 0)
        name = "Pré-Projeto 2026"
        self.assertEqual(self.h.run_cli("backup", "schedule", "every:6h", "--folder", name, direct_shebang=True).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "exclude", "add", "cache local/**", "--folder", name, direct_shebang=True).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "config", "--bwlimit", "3M", direct_shebang=True).returncode, 0)
        self.assertEqual(self.h.run_cli("backup", "run", "--dry-run", direct_shebang=True).returncode, 0)

        cfg = self.h.read_config_toml()
        self.assertEqual(cfg["backups"][0]["name"], name)
        self.assertEqual(cfg["backups"][0]["schedule"], "every:6h")
        self.assertIn("cache local/**", cfg["backups"][0]["excludes"])

    # ------------------------------------------------------------------
    # TUI + CLI Real-World Production Workflows (4 tests)
    # ------------------------------------------------------------------

    def test_t4_06_tui_onboarding_mount_add_utf8_sync_logs_to_cli_status(self) -> None:
        utf8_proj = self.h.make_folder("Projetos/Anotações", {"notas.md": "# Notas"})
        doc = self.h.run_cli("doctor")
        self.assertEqual(doc.returncode, 0)

        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()

            b1 = find_panel_box(scr, "[1]")
            self.assertIsNotNone(b1)
            mq.click(app, b1[0] + 1, b1[1] + 2)
            app.handle_key("m")
            pump_tui(app)
            self.assertTrue(self.h.bookmarks_path().exists())

            add_chip = find_footer_chip_any(scr, ["Add", "Adic", "Nova"])
            if add_chip is not None:
                mq.click(app, add_chip[0], add_chip[1])
            else:
                app.handle_key("a")
            app.render()
            submit_modal_text(app, str(utf8_proj))
            pump_tui(app)

            app.handle_key("2")
            app.render()
            app.handle_key("M")  # copy -> sync
            app.handle_key("D")  # dry-run
            pump_tui(app)
            app.handle_key("b")  # real sync
            pump_tui(app)

            cmd_tab = find_tab_coords(scr, "[5]", "Comandos")
            self.assertIsNotNone(cmd_tab)
            mq.click(app, cmd_tab[0], cmd_tab[1])
            app.render()
            self.assertIn("mount", scr.screen_text())
            self.assertIn("sync", scr.screen_text())

        st = json.loads(self.h.run_cli("status", "--json").stdout)
        self.assertTrue(st["last_backup_ok"])
        self.assertEqual(st["backup_count"], 1)

    def test_t4_07_tui_full_r3_config_multi_resize_restart_persistence_and_cli_run(self) -> None:
        docs = self.h.make_folder("Docs")
        self.h.run_cli("backup", "add", str(docs))

        with self.h.activate_env():
            scr = E2EFakeScreen(40, 120)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.render()

            # Global schedule
            app.handle_key("1")
            app.handle_key("s")
            submit_schedule_modal(app, scr, "daily 03:00")
            pump_tui(app)

            # Per-folder schedule
            app.handle_key("2")
            app.handle_key("s")
            submit_schedule_modal(app, scr, "Mon..Fri 18:00")
            pump_tui(app)

            # Rules in [3] Regras
            app.handle_key("3")
            tc = find_tab_coords(scr, "[3]", "Regras")
            self.assertIsNotNone(tc)
            mq.click(app, tc[0], tc[1])
            app.render()

            edits = [
                (["bwlimit", "Limite de banda", "Banda"], "8M"),
                (["retention_days", "Retenção", "Dias"], "30"),
                (["retention_max", "retention_max_snapshots", "Máx. snapshots", "Máximo"], "5"),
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

            # Multi-resize stress + screen modes
            for h, w in ((24, 80), (15, 45), (40, 120)):
                scr.resize(h, w)
                app.handle_key(curses.KEY_RESIZE)
                app.render()
                self.assertEqual(scr.oob_attempts, [])
            app.handle_key("+")
            app.handle_key("_")
            app.render()

            # Restart TuiApp
            scr2 = E2EFakeScreen(40, 120)
            app2 = TuiApp(scr2, auto_refresh=False, getmouse_fn=FakeMouseQueue())
            app2.render()
            self.assertEqual(app2.config.schedule, "daily 03:00")
            self.assertEqual(app2.config.backups[0].schedule, "Mon..Fri 18:00")
            self.assertEqual(app2.config.bwlimit, "8M")

        show = self.h.run_cli("backup", "schedule", "show")
        self.assertIn("daily 03:00", show.stdout)
        self.assertIn("Mon..Fri 18:00", show.stdout)
        self.assertEqual(self.h.run_cli("backup", "run").returncode, 0)

    def test_t4_08_tui_snapshots_disaster_recovery_restore_prune_and_comandos_audit(self) -> None:
        now = datetime.now()
        tss = [(now - timedelta(days=d)).strftime("%Y-%m-%d_%H%M%S") for d in (20, 15, 10, 5, 1)]
        self.h.seed_historico({ts: {"Documentos": {"arquivo.txt": f"snapshot-{ts}"}} for ts in tss})
        self.h.write_config_toml("retention_days = 0\nretention_max_snapshots = 2\n")
        restore_dest = self.h.home / "Restaurado"

        with self.h.activate_env():
            scr = E2EFakeScreen(36, 110)
            mq = FakeMouseQueue()
            app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
            app.handle_key("3")
            app.handle_key("R")
            pump_tui(app)

            # Select older snapshot & inspect in [5]
            row_old = find_row_coords(scr, "[3]", tss[1])
            self.assertIsNotNone(row_old)
            mq.click(app, row_old[0], row_old[1])
            app.render()

            # Restore with dry-run preview then confirmation
            rest_act = find_footer_action(scr, "restaur", "restore")
            rest_key = rest_act[0] if rest_act else discover_help_action(app, scr, "restaur", "restore")
            self.assertIsNotNone(rest_key)
            app.handle_key(rest_key)
            app.render()
            if find_modal_box(scr) is not None:
                submit_modal_text(app, str(restore_dest))
            pump_tui(app)
            if find_modal_box(scr) is not None:
                app.handle_key("y")
                app.render()
                if find_modal_box(scr) is not None:
                    app.handle_key(10)
                pump_tui(app)
            self.assertTrue(any(restore_dest.rglob("*.txt")))

            # Prune down to keep=2
            prune_act = find_footer_action(scr, "podar", "limp", "prune")
            prune_key = prune_act[0] if prune_act else discover_help_action(app, scr, "podar", "limp", "prune")
            self.assertIsNotNone(prune_key)
            app.handle_key(prune_key)
            app.render()
            if find_modal_box(scr) is not None:
                app.handle_key("y")
                app.render()
                if find_modal_box(scr) is not None:
                    app.handle_key(10)
                pump_tui(app)

            remaining = self.h.read_mock_state()["rclone"]["lsjson"].get("gdrive:Backups/_historico", [])
            self.assertEqual(len(remaining), 2)

            cmd_tab = find_tab_coords(scr, "[5]", "Comandos")
            self.assertIsNotNone(cmd_tab)
            mq.click(app, cmd_tab[0], cmd_tab[1])
            app.render()
            self.assertIn("rclone", scr.screen_text())

    def test_t4_09_mouse_first_drive_utf8_wheel_right_click_strata_and_tilde_toggle(self) -> None:
        (self.h.home / "GoogleDrive").mkdir()
        self.h.seed_lsjson(
            {
                "gdrive:": [
                    {"Path": "Trabalho", "Name": "Trabalho", "Size": -1, "ModTime": "2026-11-30T08:00:00Z", "IsDir": True}
                ],
                "gdrive:Trabalho": [
                    {"Path": "2026", "Name": "2026", "Size": -1, "ModTime": "2026-11-30T08:00:00Z", "IsDir": True}
                ],
                "gdrive:Trabalho/2026": [
                    {"Path": f"item_{i:02d}.txt", "Name": f"item_{i:02d}.txt", "Size": 100, "ModTime": "2026-11-30T08:00:00Z", "IsDir": False}
                    for i in range(12)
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

            r_trab = find_row_coords(scr, "[3]", "Trabalho")
            self.assertIsNotNone(r_trab)
            mq.double_click(app, r_trab[0], r_trab[1])
            pump_tui(app)

            r_2026 = find_row_coords(scr, "[3]", "2026")
            self.assertIsNotNone(r_2026)
            mq.double_click(app, r_2026[0], r_2026[1])
            pump_tui(app)
            self.assertEqual(app.remote_path, "Trabalho/2026")

            b3 = find_panel_box(scr, "[3]")
            mq.wheel(app, b3[0] + 2, b3[1] + 2, direction="down", steps=4)
            app.render()
            self.assertGreater(app.remote_idx, 0)

            mq.right_click(app, b3[0] + 2, b3[1] + 2)
            app.render()
            self.assertIsNotNone(find_modal_box(scr))
            app.handle_key(27)
            app.render()

            app.handle_key("o")
            self.assertTrue(self.h.wait_for_call("strata"))

            # Toggle mouse off (~), verify Tab works, toggle mouse back on
            app.handle_key("~")
            self.assertFalse(app.config.mouse_events)
            app.handle_key(9)  # Tab -> [4]
            self.assertEqual(app.active_panel, 4)
            app.handle_key("~")
            self.assertTrue(app.config.mouse_events)

            q_chip = find_footer_chip_any(scr, ["Sair", "Quit"])
            if q_chip is not None:
                mq.click(app, q_chip[0], q_chip[1])
            else:
                app.handle_key("q")
            self.assertFalse(app.running)


if __name__ == "__main__":
    unittest.main()
