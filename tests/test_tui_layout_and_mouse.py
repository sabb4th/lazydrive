"""Testes headless de geometria do LayoutManager, mouse e redimensionamento."""

from __future__ import annotations

import collections
import curses
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lazydrive.config import AppConfig, AppState, BackupEntry, save_config, save_state  # noqa: E402
from lazydrive.os_runner import CmdResult, CommandLog  # noqa: E402
from lazydrive.tui import TuiApp  # noqa: E402
from lazydrive.tui.layout import LayoutManager, display_width  # noqa: E402
from tests.test_tui import FakeRunner, FakeScreen  # noqa: E402


class FakeMouseQueue:
    def __init__(self) -> None:
        self.queue: collections.deque[tuple[int, int, int, int, int]] = collections.deque()

    def push(self, x: int, y: int, bstate: int) -> None:
        self.queue.append((0, x, y, 0, bstate))

    def __call__(self) -> tuple[int, int, int, int, int]:
        if not self.queue:
            raise curses.error("ERR")
        return self.queue.popleft()


def _drain(app: TuiApp, cond=None, timeout: float = 1.5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.drain_events()
        if cond is None or cond():
            return
        time.sleep(0.01)
    app.drain_events()


class LayoutAndMouseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = dict(os.environ)
        base = Path(self._tmp.name)
        os.environ["HOME"] = str(base / "home")
        os.environ["XDG_CONFIG_HOME"] = str(base / "config")
        os.environ["XDG_STATE_HOME"] = str(base / "state")
        os.environ["XDG_CACHE_HOME"] = str(base / "cache")

        docs = base / "home" / "Documentos"
        pics = base / "home" / "Imagens"
        vid = base / "home" / "Videos"
        for p in (docs, pics, vid):
            p.mkdir(parents=True)
        cfg = AppConfig(
            backups=[
                BackupEntry(source=str(docs), name="Documentos"),
                BackupEntry(source=str(pics), name="Imagens"),
                BackupEntry(source=str(vid), name="Videos"),
            ]
        )
        save_config(cfg)
        save_state(
            AppState(
                history=[
                    {
                        "timestamp": f"2026-11-30T0{i}:00:00",
                        "name": f"Pasta{i}",
                        "source": str(docs),
                        "destination": f"gdrive:Backups/Pasta{i}",
                        "ok": True,
                        "duration_s": 0.5,
                        "summary": "OK",
                    }
                    for i in range(1, 5)
                ]
            )
        )

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_layout_sizes_and_no_overlap(self) -> None:
        lm = LayoutManager()
        chips = [("help", "?", "Ajuda"), ("quit", "q", "Sair"), ("mount", "m", "Montar")]
        for max_y, max_x in ((40, 120), (24, 80), (15, 45), (10, 30)):
            for active_panel in (1, 2, 3, 4, 5):
                snap = lm.compute_layout(
                    max_y,
                    max_x,
                    active_panel=active_panel,
                    footer_chips=chips,
                    panel3_active_tab="drive",
                )
                self.assertFalse(snap.too_small)
                self.assertEqual(
                    sum(snap.panels[i].h for i in (1, 2, 3, 4)),
                    max_y - 2,
                )
                for pid, r in snap.panels.items():
                    self.assertGreaterEqual(r.h, 2)
                    if max_y >= 14:
                        self.assertGreaterEqual(r.h, 3)
                    self.assertGreaterEqual(r.y, 1)
                    self.assertLessEqual(r.bottom, max_y - 1)
                    self.assertGreaterEqual(r.x, 0)
                    self.assertLessEqual(r.right, max_x)

                # Non-overlapping check across all 5 panels
                rects = list(snap.panels.values())
                for i in range(len(rects)):
                    for j in range(i + 1, len(rects)):
                        a, b = rects[i], rects[j]
                        horiz_overlap = a.x < b.right and b.x < a.right
                        vert_overlap = a.y < b.bottom and b.y < a.bottom
                        self.assertFalse(horiz_overlap and vert_overlap)

                # Footer chips must not touch bottom-right cell (max_y - 1, max_x - 1)
                for hb in snap.footer_hitboxes:
                    self.assertEqual(hb.rect.y, max_y - 1)
                    self.assertLess(hb.rect.right, max_x - 1)

                # Tab hitboxes live on by + 1 when panel height >= 3
                for hb in snap.tab_hitboxes:
                    pid = hb.meta["panel_id"]
                    self.assertGreaterEqual(snap.panels[pid].h, 3)
                    self.assertEqual(hb.rect.y, snap.panels[pid].y + 1)
                    self.assertGreater(hb.rect.w, 0)

                # Panel [3] Drive list body degrades gracefully when p3.h < 5
                p3 = snap.panels[3]
                lb3 = snap.panel_list_bodies[3]
                if p3.h >= 5:
                    self.assertEqual(lb3.y, p3.y + 3)
                    self.assertEqual(lb3.h, p3.h - 4)
                else:
                    self.assertEqual(lb3.y, p3.y + 2)
                    self.assertEqual(lb3.h, max(0, p3.h - 3))

    def test_too_small_fallback(self) -> None:
        lm = LayoutManager()
        for h, w in ((9, 30), (10, 29)):
            snap = lm.compute_layout(h, w, active_panel=1)
            self.assertTrue(snap.too_small)
            scr = FakeScreen(h, w)
            app = TuiApp(scr, auto_refresh=False)
            app.render()
            self.assertIn("Terminal muito pequeno", scr.screen_text())

    def test_accordion_focus_expansion(self) -> None:
        lm = LayoutManager()
        for pid in (1, 2, 3, 4):
            focused = lm.compute_layout(30, 100, active_panel=pid, expand_focused=True)
            other_pid = 1 if pid != 1 else 2
            unfocused = lm.compute_layout(30, 100, active_panel=other_pid, expand_focused=True)
            self.assertGreater(focused.panels[pid].h, unfocused.panels[pid].h)

        # expand_focused=False keeps heights fixed
        s1 = lm.compute_layout(30, 100, active_panel=1, expand_focused=False)
        s2 = lm.compute_layout(30, 100, active_panel=2, expand_focused=False)
        self.assertEqual(s1.panels[2].h, s2.panels[2].h)

    def test_screen_modes_cycle(self) -> None:
        scr = FakeScreen(30, 100)
        app = TuiApp(scr, auto_refresh=False)
        self.assertEqual(app.screen_mode, "normal")

        app.handle_key("+")
        self.assertEqual(app.screen_mode, "half")
        app.handle_key("+")
        self.assertEqual(app.screen_mode, "full")
        app.render()
        self.assertEqual(list(app._last_layout.panels.keys()), [app.active_panel])
        self.assertEqual(app._last_layout.panels[app.active_panel].w, 100)

        app.handle_key("+")
        self.assertEqual(app.screen_mode, "normal")
        app.handle_key("_")
        self.assertEqual(app.screen_mode, "full")
        app.handle_key("_")
        self.assertEqual(app.screen_mode, "half")

    def test_mouse_click_panel_focus_and_row_selection(self) -> None:
        scr = FakeScreen(36, 110)
        mq = FakeMouseQueue()
        app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
        app.render()

        # Click row 1 of [2] Backups
        lb2 = app._last_layout.panel_list_bodies[2]
        mq.push(lb2.x + 1, lb2.y + 1, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertEqual(app.active_panel, 2)
        self.assertEqual(app.backup_idx, 1)

        # Click Timer row (by + 1) in [4]: focuses [4] safely without altering history_idx
        p4 = app._last_layout.panels[4]
        mq.push(p4.x + 3, p4.y + 1, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertEqual(app.active_panel, 4)
        self.assertEqual(app.history_idx, 0)

        # Click history row 2 (lb4.y + 2) in [4]
        lb4 = app._last_layout.panel_list_bodies[4]
        mq.push(lb4.x + 2, lb4.y + 2, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertEqual(app.history_idx, 2)

        # Switch [3] to Drive, verify breadcrumb row click (by + 2) doesn't select list item
        app.select_panel_tab(3, "drive", focus_panel=True)
        app.snapshot.remote_items = [
            {"Name": "A", "IsDir": True},
            {"Name": "B", "IsDir": True},
            {"Name": "C", "IsDir": False},
        ]
        app.render()
        p3 = app._last_layout.panels[3]
        lb3 = app._last_layout.panel_list_bodies[3]
        self.assertEqual(lb3.y, p3.y + 3)
        mq.push(p3.x + 2, p3.y + 2, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertEqual(app.remote_idx, 0)
        mq.push(lb3.x + 2, lb3.y + 2, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertEqual(app.remote_idx, 2)

    def test_mouse_click_subtabs(self) -> None:
        scr = FakeScreen(36, 110)
        mq = FakeMouseQueue()
        app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
        app.render()

        by_id = {hb.target_id: hb for hb in app._last_layout.tab_hitboxes}
        for tid, pid, key in (
            ("3:rules", 3, "rules"),
            ("3:drive", 3, "drive"),
            ("5:logs", 5, "logs"),
            ("5:commands", 5, "commands"),
        ):
            hb = by_id[tid]
            self.assertEqual(hb.rect.y, app._last_layout.panels[pid].y + 1)
            mq.push(hb.rect.x + 1, hb.rect.y, curses.BUTTON1_CLICKED)
            app.handle_key(curses.KEY_MOUSE)
            self.assertEqual(app.active_panel, pid)
            if pid == 3:
                self.assertEqual(app.context_mgr.panel3.active_tab_key, key)
            else:
                self.assertEqual(app.context_mgr.panel5.active_tab_key, key)

    def test_mouse_click_footer_chip(self) -> None:
        scr = FakeScreen(36, 110)
        mq = FakeMouseQueue()
        app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
        app.render()

        help_hb = next(hb for hb in app._last_layout.footer_hitboxes if hb.target_id == "help")
        mq.push(help_hb.rect.x + 1, help_hb.rect.y, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertIsNotNone(app.modal)
        self.assertEqual(app.modal.kind, "help")

        app.render()
        close_hb = next(
            hb for hb in app._last_layout.modal_hitboxes if hb.target_id == "cancel"
        )
        mq.push(close_hb.rect.x + 1, close_hb.rect.y, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertIsNone(app.modal)

    def test_mouse_double_click_action(self) -> None:
        def handler(cmd, _label):
            if "lsjson" in cmd:
                return CmdResult(0, json.dumps([{"Name": "inner.txt", "IsDir": False}]), "", 0.01)
            return CmdResult(0, "gdrive:\n", "", 0.01)

        scr = FakeScreen(36, 110)
        mq = FakeMouseQueue()
        app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq, runner=FakeRunner(handler))
        app.select_panel_tab(3, "drive", focus_panel=True)
        app.snapshot.remote_items = [{"Name": "Docs", "IsDir": True}]
        app.render()

        lb3 = app._last_layout.panel_list_bodies[3]
        mq.push(lb3.x + 1, lb3.y, curses.BUTTON1_DOUBLE_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        _drain(app, lambda: app.remote_path == "Docs")
        self.assertEqual(app.remote_path, "Docs")

        # Double click in [2] opens context menu
        lb2 = app._last_layout.panel_list_bodies[2]
        mq.push(lb2.x + 1, lb2.y, curses.BUTTON1_DOUBLE_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertIsNotNone(app.modal)
        self.assertEqual(app.modal.kind, "context_menu")

    def test_mouse_right_click_context_menu(self) -> None:
        scr = FakeScreen(36, 110)
        mq = FakeMouseQueue()
        app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
        app.render()

        lb2 = app._last_layout.panel_list_bodies[2]
        mq.push(lb2.x + 1, lb2.y + 1, curses.BUTTON3_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertIsNotNone(app.modal)
        self.assertEqual(app.modal.kind, "context_menu")
        self.assertEqual(app.modal.title, "Ações — Backups")
        self.assertIsNone(re.search(r"\[[1-5]\]", app.modal.title))
        self.assertEqual(app.backup_idx, 1)

        app.render()
        # Click "Alternar modo copy/sync [M]" option
        opt_hbs = [hb for hb in app._last_layout.modal_hitboxes if hb.kind == "modal_option"]
        mode_hb = next(hb for hb in opt_hbs if "Alternar modo" in hb.meta["label"])
        old_mode = app.config.backups[1].mode or app.config.backup_mode
        mq.push(mode_hb.rect.x + 1, mode_hb.rect.y, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertIsNone(app.modal)
        new_mode = app.config.backups[1].mode or app.config.backup_mode
        self.assertNotEqual(old_mode, new_mode)

        # Open context menu again and click outside to dismiss
        mq.push(lb2.x + 1, lb2.y, curses.BUTTON3_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        app.render()
        self.assertIsNotNone(app.modal)
        mq.push(0, 1, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertIsNone(app.modal)

    def test_action_menu_is_visible_and_usable_in_a_narrow_terminal(self) -> None:
        scr = FakeScreen(10, 30)
        mq = FakeMouseQueue()
        app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
        app.handle_key("2")
        app.config.backups.clear()
        app.render()

        self.assertIn("[Espaço]Ações", scr.row_text(scr.height - 1))
        menu_chip = next(hb for hb in app._last_layout.footer_hitboxes if hb.target_id == "open_actions")
        mq.push(menu_chip.rect.x, menu_chip.rect.y, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        app.render()
        self.assertIn("Ações — Backups", scr.screen_text())
        self.assertIn("Adicione uma pasta", scr.screen_text())

        app.handle_key(curses.KEY_ENTER)
        self.assertEqual(app.modal.kind, "context_menu")
        index = next(i for i, action in enumerate(app.modal.actions) if action.action_id == "add_folder")
        for _ in range(index):
            app.handle_key(curses.KEY_DOWN)
        app.handle_key(curses.KEY_ENTER)
        self.assertEqual(app.modal.kind, "input_add")

        app.handle_key(27)
        app.handle_key(" ")
        self.assertEqual(app.modal.kind, "context_menu")
        app.handle_key(" ")
        self.assertIsNone(app.modal)

    def test_filter_action_menu_by_label_and_execute_result(self) -> None:
        scr = FakeScreen(24, 80)
        app = TuiApp(scr, auto_refresh=False)
        app.handle_key(" ")
        for char in "/visualizacao":
            app.handle_key(char)
        app.render()
        self.assertIn("Nenhuma ação encontrada.", scr.screen_text())

        app.handle_key(27)
        for char in "montagem automatica":
            app.handle_key(char)
        self.assertEqual([b.action_id for b in app.modal.visible_actions], ["toggle_automount"])

        app.handle_key(27)
        for char in "captura de mouse":
            app.handle_key(char)
        app.render()
        self.assertIn("Ativar/desativar captura de mouse", scr.screen_text())
        self.assertEqual(len(app.modal.visible_actions), 1)
        app.handle_key(curses.KEY_ENTER)
        self.assertFalse(app.mouse_enabled)
        self.assertIsNone(app.modal)

    def test_mouse_wheel_scroll_under_cursor(self) -> None:
        scr = FakeScreen(24, 90)
        mq = FakeMouseQueue()
        app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
        app.active_panel = 1
        app.select_panel_tab(5, "logs", focus_panel=False)
        for i in range(40):
            app.append_log(f"Linha de log {i}")
        app.render()
        self.assertTrue(app.log_follow)
        self.assertEqual(app.active_panel, 1)

        p5 = app._last_layout.panels[5]
        mq.push(p5.x + 3, p5.y + 4, curses.BUTTON4_PRESSED)  # Wheel up
        app.handle_key(curses.KEY_MOUSE)
        self.assertEqual(app.active_panel, 1)
        self.assertFalse(app.log_follow)
        self.assertLess(app.log_scroll, 40 - app._last_layout.panel_list_bodies[5].h)

    def test_mouse_modal_isolation(self) -> None:
        scr = FakeScreen(36, 110)
        mq = FakeMouseQueue()
        app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
        app.handle_key("2")
        app.handle_key("d")  # confirm_remove
        self.assertIsNotNone(app.modal)
        self.assertEqual(app.modal.kind, "confirm_remove")
        app.render()

        # Click panel [1] outside modal: must be ignored
        p1 = app._last_layout.panels[1]
        mq.push(p1.x + 1, p1.y + 1, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertIsNotNone(app.modal)
        self.assertEqual(app.active_panel, 2)
        self.assertEqual(len(app.config.backups), 3)

        # Click Cancelar button
        cancel_hb = next(
            hb for hb in app._last_layout.modal_hitboxes if hb.target_id == "cancel"
        )
        mq.push(cancel_hb.rect.x + 1, cancel_hb.rect.y, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertIsNone(app.modal)
        self.assertEqual(len(app.config.backups), 3)

    def test_mouse_toggle_tilde_and_getmouse_error(self) -> None:
        scr = FakeScreen(30, 100)
        mq = FakeMouseQueue()
        app = TuiApp(scr, auto_refresh=False, getmouse_fn=mq)
        app.render()

        self.assertTrue(app.mouse_enabled)
        app.handle_key("~")
        self.assertFalse(app.mouse_enabled)

        # Mouse click while disabled is ignored
        p2 = app._last_layout.panels[2]
        mq.push(p2.x + 2, p2.y + 1, curses.BUTTON1_CLICKED)
        app.handle_key(curses.KEY_MOUSE)
        self.assertEqual(app.active_panel, 1)

        # Re-enable and send empty queue -> getmouse_fn raises curses.error, swallowed safely
        app.handle_key("~")
        self.assertTrue(app.mouse_enabled)
        mq.queue.clear()
        app.handle_key(curses.KEY_MOUSE)
        self.assertEqual(app.active_panel, 1)

    def test_key_resize_clamping(self) -> None:
        base = Path(self._tmp.name)
        entries = []
        for i in range(20):
            p = base / "home" / f"Extra{i}"
            p.mkdir(parents=True, exist_ok=True)
            entries.append(BackupEntry(source=str(p), name=f"Extra{i}"))
        save_config(AppConfig(backups=entries))

        scr = FakeScreen(35, 110)
        app = TuiApp(scr, auto_refresh=False)
        app.handle_key("2")
        app.backup_idx = 18
        app.render()

        scr.resize(15, 45)
        app.handle_key(curses.KEY_RESIZE)
        app.render()
        self.assertEqual(app.backup_idx, 18)
        ctx2 = app.context_mgr.backups_ctx
        self.assertLessEqual(ctx2.scroll_offset, 18)
        self.assertGreaterEqual(ctx2.scroll_offset, 18 - max(1, ctx2.viewport_height) + 1)
        self.assertGreater(display_width("✓"), 0)


if __name__ == "__main__":
    unittest.main()
