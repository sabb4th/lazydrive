"""Controlador de modais (ajuda rolável, inputs UTF-8, confirmações, agenda, menu de contexto)."""

from __future__ import annotations

import curses
import os
from typing import TYPE_CHECKING

from ... import backup as backup_mod
from ..context import ModalState
from ..layout import Rect

if TYPE_CHECKING:
    from ..app import TuiApp


def _autocomplete_path(text: str) -> str:
    """Completa prefixo de diretório no sistema de arquivos local."""
    raw = text or "~/"
    expanded = os.path.expanduser(raw)
    if raw.endswith(os.sep) and os.path.isdir(expanded):
        parent = expanded
        prefix = ""
        display_parent = raw
    else:
        parent = os.path.dirname(expanded) or "."
        prefix = os.path.basename(expanded)
        display_parent = os.path.dirname(raw)
        if display_parent and not display_parent.endswith(os.sep):
            display_parent += os.sep

    try:
        entries = sorted(
            name
            for name in os.listdir(parent)
            if name.startswith(prefix) and os.path.isdir(os.path.join(parent, name))
        )
    except OSError:
        return text

    if not entries:
        return text
    if len(entries) == 1:
        return f"{display_parent}{entries[0]}/"
    common = os.path.commonprefix(entries)
    if len(common) > len(prefix):
        return f"{display_parent}{common}"
    return text


class ModalController:
    def help_rows(self, app: TuiApp) -> list[tuple[str, str]]:
        return app.registry.help_lines(app.context_mgr.active_context_id())

    def scroll_help(
        self, app: TuiApp, delta: int, modal_rect: Rect | None = None
    ) -> None:
        m = app.modal
        if m is None or m.kind != "help":
            return
        total = len(self.help_rows(app))
        view_h = max(1, (modal_rect.h - 4) if modal_rect is not None else 12)
        max_scroll = max(0, total - view_h)
        m.scroll_offset = max(0, min(max_scroll, m.scroll_offset + delta))

    def confirm_modal(self, app: TuiApp) -> None:
        m = app.modal
        if m is None:
            return
        if m.kind in ("input_action", "confirm_action"):
            submit = m.meta["submit"]
            app.modal = None
            try:
                if m.kind == "input_action":
                    submit(m.text.strip())
                else:
                    submit()
            except (OSError, ValueError) as exc:
                app.modal = m
                app.toast = str(exc)
            return
        if m.kind == "help":
            app.modal = None
            return
        if m.kind == "confirm_remove":
            app._clamp_indices()
            if app.config.backups:
                entry = app.config.backups[app.backup_idx]
                _, msg = backup_mod.remove_backup_folder(
                    app.config, entry.name, runner=app.runner
                )
                app.toast = msg
                app._clamp_indices()
            app.modal = None
            return
        if m.kind == "schedule":
            app.modal = None
            if m.options:
                chosen = m.options[max(0, min(m.selected, len(m.options) - 1))]
                m.meta["submit"](chosen)
            return
        if m.kind == "context_menu":
            actions = m.visible_actions
            if actions:
                binding = actions[m.selected]
                if not app.action_unavailable_reason(binding.action_id):
                    app.modal = None
                    app.dispatch_action(binding.action_id)
            return
        if m.kind in ("input_add", "input_quick_backup"):
            value = m.text.strip()
            kind = m.kind
            app.modal = None
            if not value:
                return
            if kind == "input_add":
                try:
                    entry, added = backup_mod.add_backup_folder(app.config, value)
                    app.toast = (
                        f"Adicionada: {entry.name}"
                        if added
                        else f"Já cadastrada: {entry.name}"
                    )
                except ValueError as exc:
                    app.toast = str(exc)
            else:
                app.trigger_backup_path(value)

    def handle_action_menu_key(self, app: TuiApp, modal: ModalState, ch: int | str) -> None:
        count = len(modal.visible_actions)
        typing = modal.action_filter is not None
        if ch in (27, "\x1b"):
            if typing:
                modal.action_filter = None
                modal.selected = 0
            else:
                app.modal = None
        elif ch in ("\n", "\r", 10, 13, curses.KEY_ENTER):
            self.confirm_modal(app)
        elif count and (ch == curses.KEY_DOWN or (not typing and ch in ("j", ord("j")))):
            modal.selected = (modal.selected + 1) % count
        elif count and (ch == curses.KEY_UP or (not typing and ch in ("k", ord("k")))):
            modal.selected = (modal.selected - 1) % count
        elif count and ch in (curses.KEY_HOME, curses.KEY_PPAGE):
            modal.selected = 0 if ch == curses.KEY_HOME else max(0, modal.selected - 6)
        elif count and ch in (curses.KEY_END, curses.KEY_NPAGE):
            end = count - 1
            modal.selected = end if ch == curses.KEY_END else min(end, modal.selected + 6)
        elif not typing and ch in (" ", 32):
            app.modal = None
        elif not typing and ch in ("?", ord("?")):
            app.dispatch_action("help")
        elif not typing and ch in ("/", ord("/")):
            modal.action_filter = ""
        elif typing and ch in (curses.KEY_BACKSPACE, 127, 8, "\b", "\x7f"):
            modal.action_filter = (modal.action_filter or "")[:-1]
            modal.selected = 0
        else:
            char = chr(ch) if isinstance(ch, int) and 32 <= ch < 127 else ch
            if isinstance(char, str) and len(char) == 1 and char.isprintable():
                modal.action_filter = (modal.action_filter or "") + char
                modal.selected = 0

    def handle_key(self, app: TuiApp, ch: int | str) -> None:
        m = app.modal
        if m is None:
            return

        if m.kind == "context_menu":
            self.handle_action_menu_key(app, m, ch)
            return

        if ch in (27, "\x1b"):  # Esc
            app.modal = None
            return

        if m.kind == "help":
            if ch in ("q", "?", "\n", "\r", ord("q"), ord("?"), 10, 13, curses.KEY_ENTER):
                app.modal = None
                return
            rect = app._last_layout.modal_rect if app._last_layout else None
            if ch in ("j", ord("j"), curses.KEY_DOWN):
                self.scroll_help(app, 1, rect)
            elif ch in ("k", ord("k"), curses.KEY_UP):
                self.scroll_help(app, -1, rect)
            elif ch == curses.KEY_NPAGE:
                self.scroll_help(app, 6, rect)
            elif ch == curses.KEY_PPAGE:
                self.scroll_help(app, -6, rect)
            elif ch in ("g", ord("g")):
                self.scroll_help(app, -9999, rect)
            elif ch in ("G", ord("G")):
                self.scroll_help(app, 9999, rect)
            return

        if m.kind in ("confirm_remove", "confirm_action"):
            if ch in (
                "y",
                "Y",
                "s",
                "S",
                "\n",
                "\r",
                ord("y"),
                ord("Y"),
                ord("s"),
                ord("S"),
                10,
                13,
                curses.KEY_ENTER,
            ):
                self.confirm_modal(app)
            elif ch in ("n", "N", ord("n"), ord("N")):
                app.modal = None
            return

        if m.kind == "schedule":
            if ch in ("j", ord("j"), curses.KEY_DOWN) and m.options:
                m.selected = (m.selected + 1) % len(m.options)
            elif ch in ("k", ord("k"), curses.KEY_UP) and m.options:
                m.selected = (m.selected - 1) % len(m.options)
            elif ch in ("\n", "\r", 10, 13, curses.KEY_ENTER):
                self.confirm_modal(app)
            return

        if m.kind.startswith("input_"):
            if ch in ("\n", "\r", 10, 13, curses.KEY_ENTER):
                self.confirm_modal(app)
                return
            if ch in (9, "\t") and (m.kind != "input_action" or m.meta.get("complete_path")):
                completed = _autocomplete_path(m.text)
                m.text = completed
                m.cursor = len(completed)
                return
            if ch in (21, "\x15"):  # Ctrl+U
                m.text = ""
                m.cursor = 0
                return
            if ch in (curses.KEY_BACKSPACE, 127, 8, "\b", "\x7f"):
                if m.cursor > 0:
                    m.text = m.text[: m.cursor - 1] + m.text[m.cursor :]
                    m.cursor -= 1
                return
            if ch == curses.KEY_DC:
                if m.cursor < len(m.text):
                    m.text = m.text[: m.cursor] + m.text[m.cursor + 1 :]
                return
            if ch == curses.KEY_HOME:
                m.cursor = 0
                return
            if ch == curses.KEY_END:
                m.cursor = len(m.text)
                return
            if ch == curses.KEY_LEFT:
                m.cursor = max(0, m.cursor - 1)
                return
            if ch == curses.KEY_RIGHT:
                m.cursor = min(len(m.text), m.cursor + 1)
                return
            if isinstance(ch, str) and ch.isprintable():
                m.text = m.text[: m.cursor] + ch + m.text[m.cursor :]
                m.cursor += len(ch)
                return
            if isinstance(ch, int) and 32 <= ch <= 126:
                m.text = m.text[: m.cursor] + chr(ch) + m.text[m.cursor :]
                m.cursor += 1
