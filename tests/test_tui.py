"""Testes headless da TUI em curses com diferentes tamanhos de terminal."""

from __future__ import annotations

import curses
import json
import os
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lazydrive.config import AppConfig, AppState, BackupEntry, save_config, save_state  # noqa: E402
from lazydrive.os_runner import CmdResult, CommandLog  # noqa: E402
import lazydrive.tui as tui_pkg  # noqa: E402
from lazydrive.tui import TuiApp, safe_addstr  # noqa: E402
from lazydrive.tui.app import LocalStatus  # noqa: E402


def _disp_w(text: str) -> int:
    total = 0
    for ch in text:
        if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf", "Cc"):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


class FakeScreen:
    def __init__(self, height: int, width: int) -> None:
        self.height = height
        self.width = width
        self.calls: list[tuple[int, int, str]] = []
        self.cells: list[list[str]] = [[" " for _ in range(width)] for _ in range(height)]
        self.attrs: list[list[int]] = [[0 for _ in range(width)] for _ in range(height)]

    def getmaxyx(self) -> tuple[int, int]:
        return self.height, self.width

    def erase(self) -> None:
        self.calls.clear()
        self.cells = [[" " for _ in range(self.width)] for _ in range(self.height)]
        self.attrs = [[0 for _ in range(self.width)] for _ in range(self.height)]

    def refresh(self) -> None:
        pass

    def timeout(self, _ms: int) -> None:
        pass

    def resize(self, new_h: int, new_w: int) -> None:
        self.height = new_h
        self.width = new_w
        self.erase()

    def addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
        if y < 0 or y >= self.height or x < 0 or x >= self.width:
            raise AssertionError(f"Out of bounds write at ({y}, {x})")
        dw = _disp_w(text)
        if x + dw > self.width:
            raise AssertionError(
                f"Horizontal overflow at ({y}, {x}): disp_w={dw} > width={self.width} ({text!r})"
            )
        if y == self.height - 1 and x + dw == self.width and dw > 0:
            raise AssertionError(f"Bottom-right corner write at ({y}, {self.width - 1})")
        self.calls.append((y, x, text))
        col = x
        for ch in text:
            if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf", "Cc"):
                continue
            cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
            if col < self.width:
                self.cells[y][col] = ch
                self.attrs[y][col] = attr
            if cw == 2 and col + 1 < self.width:
                self.cells[y][col + 1] = " "
                self.attrs[y][col + 1] = attr
            col += cw

    def row_text(self, y: int) -> str:
        if y < 0 or y >= self.height:
            return ""
        return "".join(self.cells[y])

    def screen_text(self) -> str:
        return "\n".join(self.row_text(y) for y in range(self.height))


class FakeRunner:
    def __init__(self, handler) -> None:
        self.log = CommandLog()
        self._handler = handler

    def run(self, cmd, timeout=None, check=False, label=""):
        res = self._handler(cmd, label)
        self.log.record(cmd, res.returncode, res.duration_s, label=label)
        return res

    def run_streaming(self, cmd, on_line=None, cancel_event=None, label=""):
        self.log.record(cmd, 0, 0.01, label=label)
        return 0, []

    def run_interactive(self, cmd, label=""):
        self.log.record(cmd, 0, 0.01, label=label)
        return 0


def _drain_until(app: TuiApp, cond, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.drain_events()
        if cond():
            return
        time.sleep(0.01)
    app.drain_events()


class TuiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = dict(os.environ)
        base = Path(self._tmp.name)
        os.environ["HOME"] = str(base / "home")
        os.environ["XDG_CONFIG_HOME"] = str(base / "config")
        os.environ["XDG_STATE_HOME"] = str(base / "state")
        os.environ["XDG_CACHE_HOME"] = str(base / "cache")

        docs = base / "home" / "Documentos"
        docs.mkdir(parents=True)
        cfg = AppConfig(backups=[BackupEntry(source=str(docs), name="Documentos")])
        save_config(cfg)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_render_various_sizes(self) -> None:
        for h, w in ((40, 120), (24, 80), (15, 45), (8, 25)):
            scr = FakeScreen(h, w)
            app = TuiApp(scr, auto_refresh=False)
            app.append_log("Linha de log 1")
            app.render()
            self.assertTrue(len(scr.calls) > 0)

    def test_panel_switching_and_modals(self) -> None:
        scr = FakeScreen(30, 120)
        app = TuiApp(scr, auto_refresh=False)

        app.handle_key(ord("2"))
        self.assertEqual(app.active_panel, 2)
        app.handle_key(9)  # Tab
        self.assertEqual(app.active_panel, 3)

        # Help modal
        app.handle_key(ord("?"))
        self.assertIsNotNone(app.modal)
        self.assertEqual(app.modal.kind, "help")
        app.render()
        app.handle_key(27)  # Esc
        self.assertIsNone(app.modal)

        # Schedule modal
        app.handle_key(ord("s"))
        self.assertIsNotNone(app.modal)
        self.assertEqual(app.modal.kind, "schedule")
        app.render()
        app.handle_key(27)
        self.assertIsNone(app.modal)

        # Add modal
        app.handle_key(ord("a"))
        self.assertIsNotNone(app.modal)
        self.assertEqual(app.modal.kind, "input_add")
        app.render()
        app.handle_key(27)
        self.assertIsNone(app.modal)

        # Toggle logs
        app.handle_key(ord("L"))
        self.assertTrue(app.show_logs)
        app.render()

        # Quit
        app.handle_key(ord("q"))
        self.assertFalse(app.running)

    def test_utf8_modal_autocomplete_history_and_log_follow(self) -> None:
        base = Path(self._tmp.name)
        accented = base / "home" / "pré-projeto"
        accented.mkdir(parents=True)
        save_state(
            AppState(
                history=[
                    {
                        "timestamp": "2026-11-30T07:00:00",
                        "name": "Documentos",
                        "source": str(base / "home" / "Documentos"),
                        "destination": "gdrive:Backups/Documentos",
                        "ok": True,
                        "duration_s": 1.2,
                        "summary": "Transferred: 1 / 1",
                    }
                ]
            )
        )

        scr = FakeScreen(30, 120)
        app = TuiApp(scr, auto_refresh=False)

        # Input UTF-8 + Tab autocomplete
        app.handle_key("a")
        self.assertIsNotNone(app.modal)
        for ch in "pré":
            app.handle_key(ch)
        self.assertEqual(app.modal.text, "~/pré")
        app.handle_key(9)  # Tab
        self.assertTrue(app.modal.text.endswith("pré-projeto/"))
        app.handle_key(27)  # Esc

        # Navegação painel 4 histórico
        app.handle_key("4")
        app.render()

        # Log follow pause & resume
        app.handle_key("5")
        app.append_log("linha 1")
        app.append_log("linha 2")
        self.assertTrue(app.log_follow)
        app.handle_key("k")
        self.assertFalse(app.log_follow)
        app.handle_key("G")
        self.assertTrue(app.log_follow)

        # remote_cd com erro não altera remote_path
        app.remote_path = "Backups"
        app.events.put(("remote_dir", ("FailDir", [], "erro de rede")))
        app.drain_events()
        self.assertEqual(app.remote_path, "Backups")

        # Quit com cancel_event ativo sinaliza cancelamento
        ev = threading.Event()
        app.cancel_event = ev
        app.handle_key("q")
        self.assertTrue(ev.is_set())
        self.assertFalse(app.running)

    def test_tui_package_exports_compat(self) -> None:
        expected_exports = (
            "run_tui",
            "TuiApp",
            "ModalState",
            "TuiSnapshot",
            "SPINNER_FRAMES",
            "CP_BORDER",
            "CP_ACTIVE",
            "CP_HEADER",
            "CP_OK",
            "CP_WARN",
            "CP_ERR",
            "CP_SELECTED",
            "CP_MUTED",
            "safe_addstr",
            "draw_box",
        )
        for name in expected_exports:
            self.assertTrue(hasattr(tui_pkg, name), f"Missing export: {name}")

        scr = FakeScreen(24, 80)
        app = TuiApp(scr, auto_refresh=False)
        for attr in (
            "active_panel",
            "modal",
            "show_logs",
            "backup_idx",
            "remote_idx",
            "history_idx",
            "log_scroll",
            "log_follow",
            "running",
            "remote_path",
            "events",
            "cancel_event",
            "busy_label",
            "toast",
            "config",
            "state",
            "snapshot",
            "trigger_refresh",
            "trigger_remote_cd",
            "append_log",
            "drain_events",
        ):
            self.assertTrue(hasattr(app, attr), f"Missing TuiApp compat attr: {attr}")

    def test_section3_tabs_and_snapshots_load(self) -> None:
        def handler(cmd, _label):
            if "listremotes" in cmd:
                return CmdResult(0, "gdrive:\n", "", 0.01)
            if "lsjson" in cmd:
                target = cmd[-1]
                if "_historico" in target:
                    payload = [
                        {"Name": "2026-11-30_090000", "IsDir": True, "ModTime": "2026-11-30T09:00:00Z"},
                        {"Name": "2026-11-29_090000", "IsDir": True, "ModTime": "2026-11-29T09:00:00Z"},
                    ]
                    return CmdResult(0, json.dumps(payload), "", 0.02)
                if target.endswith("gdrive:Sub"):
                    payload = [{"Name": "arquivo.txt", "IsDir": False, "Size": 1024}]
                    return CmdResult(0, json.dumps(payload), "", 0.02)
                payload = [{"Name": "Sub", "IsDir": True, "ModTime": "2026-11-30T08:00:00Z"}]
                return CmdResult(0, json.dumps(payload), "", 0.02)
            return CmdResult(0, "", "", 0.01)

        runner = FakeRunner(handler)
        scr = FakeScreen(36, 110)
        app = TuiApp(scr, auto_refresh=False, runner=runner)
        app.snapshot.authed = True
        app.trigger_load_snapshots()
        _drain_until(app, lambda: app.snapshot.snapshots_loaded)

        app.handle_key("3")
        app.render()
        screen = scr.screen_text()
        self.assertIn("[3] Cofre & Regras", screen)
        self.assertIn("[5] Main View", screen)
        self.assertIn("Snapshots │ Regras │ Drive", screen)
        self.assertIn("Detalhes │ Logs │ Comandos", screen)
        self.assertIn("2026-11-30_090000", screen)

        # Verify panel [3] title is on by, sub-tab bar on by + 1
        p3_rect = app._last_layout.panels[3]
        self.assertIn("[3] Cofre & Regras", scr.row_text(p3_rect.y))
        self.assertIn("Snapshots │ Regras │ Drive", scr.row_text(p3_rect.y + 1))

        # Cycle to Regras
        app.handle_key("]")
        self.assertEqual(app.context_mgr.panel3.active_tab_key, "rules")
        app.render()
        rules_text = scr.screen_text()
        for key in (
            "bwlimit",
            "bwlimit_file",
            "mount_bwlimit",
            "retention_days",
            "retention_max_snapshots",
            "auto_prune",
            "local_history_limit",
            "transfers",
            "checkers",
            "drive_chunk_size",
            "excludes",
        ):
            self.assertIn(key, rules_text)

        # Cycle to Drive, enter Sub, then go back up
        app.handle_key("]")
        self.assertEqual(app.context_mgr.panel3.active_tab_key, "drive")
        app.snapshot.remote_items = [{"Name": "Sub", "IsDir": True, "Size": 0}]
        app.render()
        app.handle_key(10)  # Enter -> cd Sub
        _drain_until(app, lambda: app.remote_path == "Sub")
        self.assertEqual(app.remote_path, "Sub")
        self.assertEqual(app.snapshot.remote_items[0]["Name"], "arquivo.txt")
        app.handle_key(curses.KEY_BACKSPACE)
        _drain_until(app, lambda: app.remote_path == "")
        self.assertEqual(app.remote_path, "")

    def test_panel5_comandos_displays_command_log(self) -> None:
        def handler(cmd, _label):
            if "about" in cmd:
                return CmdResult(1, "", "quota error", 0.05)
            return CmdResult(0, "ok\n", "", 0.02)

        runner = FakeRunner(handler)
        runner.run(["rclone", "listremotes"], label="rclone listremotes")
        runner.run(["rclone", "about", "gdrive:", "--json"], label="rclone about")

        scr = FakeScreen(30, 120)
        app = TuiApp(scr, auto_refresh=False, runner=runner)
        app.handle_key("5")
        app.select_panel_tab(5, "commands", focus_panel=True)
        app.render()

        text = scr.screen_text()
        self.assertIn("rc=0", text)
        self.assertIn("rc=1", text)
        self.assertIn("rclone listremotes", text)
        self.assertIn("rclone about gdrive: --json", text)

    def test_nonblocking_browse_while_mutation_busy(self) -> None:
        def handler(cmd, _label):
            if "lsjson" in cmd:
                return CmdResult(
                    0,
                    json.dumps([{"Name": "foto.png", "IsDir": False, "Size": 512}]),
                    "",
                    0.01,
                )
            return CmdResult(0, "gdrive:\n", "", 0.01)

        runner = FakeRunner(handler)
        scr = FakeScreen(30, 120)
        app = TuiApp(scr, auto_refresh=False, runner=runner)
        app.busy_label = "Backup Documentos"

        app.trigger_remote_cd("Sub")
        _drain_until(app, lambda: app.remote_path == "Sub")
        self.assertEqual(app.remote_path, "Sub")
        self.assertEqual(app.busy_label, "Backup Documentos")
        self.assertEqual(app.snapshot.remote_items[0]["Name"], "foto.png")

    def test_refresh_publishes_drive_before_quota_and_runs_pending_request(self) -> None:
        app = TuiApp(FakeScreen(30, 120), auto_refresh=False)
        release_quota = threading.Event()
        items = [{"Name": "relatório.txt", "IsDir": False}]

        def quota(*_args, **_kwargs):
            release_quota.wait(2)
            return {"total": 20}

        with (
            patch.object(app, "_collect_local_snapshot", return_value=(LocalStatus(authed=True), app.config)) as local,
            patch("lazydrive.rclone.get_quota", side_effect=quota),
            patch("lazydrive.rclone.list_remote_dir", return_value=(items, None)) as listing,
        ):
            app.trigger_refresh(load_snapshots=False)
            try:
                _drain_until(app, lambda: app.snapshot.remote_items == items, timeout=1)
                self.assertEqual(app.snapshot.remote_items, items)
                self.assertIsNone(app.snapshot.quota)
                app.trigger_refresh(load_remote=False, load_snapshots=False)
            finally:
                release_quota.set()
                _drain_until(app, lambda: not app._refreshing)
        self.assertEqual(local.call_count, 2)
        listing.assert_called_once()
        self.assertEqual(app.snapshot.remote_items, items)
        self.assertEqual(app.snapshot.quota, {"total": 20})

    def test_older_snapshot_preview_does_not_replace_newer_selection(self) -> None:
        app = TuiApp(FakeScreen(30, 120), auto_refresh=False)
        app._snapshot_preview_seq = 2
        app.events.put(("snapshot_preview", (2, "novo", [{"Name": "B"}], None)))
        app.events.put(("snapshot_preview", (1, "antigo", [{"Name": "A"}], None)))
        app.drain_events()

        self.assertEqual(app.snapshot.snapshot_preview_stamp, "novo")
        self.assertEqual(app.snapshot.snapshot_preview_items, [{"Name": "B"}])

    def test_help_modal_scroll_and_small_screen(self) -> None:
        scr = FakeScreen(15, 45)
        app = TuiApp(scr, auto_refresh=False)
        app.handle_key("?")
        self.assertIsNotNone(app.modal)
        self.assertEqual(app.modal.kind, "help")
        app.render()
        self.assertEqual(app.modal.scroll_offset, 0)

        app.handle_key("j")
        app.render()
        self.assertEqual(app.modal.scroll_offset, 1)

        app.handle_key(curses.KEY_DOWN)
        app.render()
        self.assertEqual(app.modal.scroll_offset, 2)

        app.handle_key("k")
        app.render()
        self.assertEqual(app.modal.scroll_offset, 1)

        app.handle_key(curses.KEY_UP)
        app.render()
        self.assertEqual(app.modal.scroll_offset, 0)

        app.handle_key("G")
        app.render()
        self.assertGreater(app.modal.scroll_offset, 0)

        app.handle_key("g")
        app.render()
        self.assertEqual(app.modal.scroll_offset, 0)

    def test_safe_addstr_display_width_clipping(self) -> None:
        scr = FakeScreen(15, 45)
        # Wide emojis at y=0, x=0 must clip at width=45 without overflow
        wide_str = "🚀" * 30
        safe_addstr(scr, 0, 0, wide_str)
        self.assertLessEqual(_disp_w(scr.calls[-1][2]), 45)

        # Combining marks count as 0 width
        scr.erase()
        comb = "e\u0301" * 20
        safe_addstr(scr, 1, 0, comb)
        self.assertEqual(_disp_w(scr.calls[-1][2]), 20)

        # Bottom-right cell (14, 44) must never be touched
        scr.erase()
        safe_addstr(scr, 14, 0, "A" * 50)
        self.assertEqual(len(scr.calls[-1][2]), 44)

        # Negative x skips display columns cleanly
        scr.erase()
        safe_addstr(scr, 2, -3, "🚀ABCD")
        self.assertEqual(scr.calls[-1][1], 0)
        self.assertEqual(scr.calls[-1][2], "BCD")

        # Toast with emoji on 15x45 header renders cleanly
        app = TuiApp(scr, auto_refresh=False)
        app.busy_label = "Backup Pasta_🚀_" + ("x" * 60)
        app.render()


if __name__ == "__main__":
    unittest.main()
