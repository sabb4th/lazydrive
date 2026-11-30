"""Testes headless da TUI em curses com diferentes tamanhos de terminal."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lazydrive.config import AppConfig, AppState, BackupEntry, save_config, save_state  # noqa: E402
from lazydrive.tui import TuiApp  # noqa: E402


class FakeScreen:
    def __init__(self, height: int, width: int) -> None:
        self.height = height
        self.width = width
        self.calls: list[tuple[int, int, str]] = []

    def getmaxyx(self) -> tuple[int, int]:
        return self.height, self.width

    def erase(self) -> None:
        self.calls.clear()

    def refresh(self) -> None:
        pass

    def timeout(self, _ms: int) -> None:
        pass

    def addstr(self, y: int, x: int, text: str, _attr: int = 0) -> None:
        if y < 0 or y >= self.height or x < 0 or x >= self.width:
            raise AssertionError(f"Out of bounds write at ({y}, {x})")
        self.calls.append((y, x, text))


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
        scr = FakeScreen(30, 100)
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
        import threading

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

        scr = FakeScreen(30, 100)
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


if __name__ == "__main__":
    unittest.main()
