"""Decodificação e despacho de eventos de mouse em curses."""

from __future__ import annotations

import curses
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .layout import LayoutSnapshot

if TYPE_CHECKING:
    from .app import TuiApp


@dataclass(frozen=True)
class MouseEvent:
    id: int
    x: int
    y: int
    z: int
    bstate: int

    @classmethod
    def from_tuple(cls, raw: tuple[int, int, int, int, int]) -> MouseEvent:
        return cls(id=raw[0], x=raw[1], y=raw[2], z=raw[3], bstate=raw[4])

    @property
    def is_double_click(self) -> bool:
        return bool(self.bstate & curses.BUTTON1_DOUBLE_CLICKED)

    @property
    def is_left_click(self) -> bool:
        return (not self.is_double_click) and bool(
            self.bstate & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED)
        )

    @property
    def is_right_click(self) -> bool:
        return bool(self.bstate & (curses.BUTTON3_CLICKED | curses.BUTTON3_PRESSED))

    @property
    def wheel_delta(self) -> int:
        if self.bstate & (curses.BUTTON4_PRESSED | curses.BUTTON4_CLICKED):
            return -1
        if self.bstate & (curses.BUTTON5_PRESSED | curses.BUTTON5_CLICKED):
            return 1
        return 0


def configure_mouse(enabled: bool) -> bool:
    """Ativa ou desativa eventos de mouse no curses de forma segura."""
    try:
        if enabled:
            curses.mousemask(curses.ALL_MOUSE_EVENTS)
            curses.mouseinterval(150)
        else:
            curses.mousemask(0)
        return True
    except curses.error:
        return False


class MouseDispatcher:
    """Despacha cliques, duplo-clique, botão direito e scroll do mouse."""

    def dispatch(
        self,
        event: MouseEvent,
        layout: LayoutSnapshot,
        app: TuiApp,
    ) -> str | None:
        if app.modal is not None:
            return self._handle_modal_mouse(event, layout, app)

        if event.wheel_delta != 0:
            return self._handle_wheel(event, layout, app)

        if event.is_left_click:
            chip = layout.footer_chip_at(event.y, event.x)
            if chip is not None:
                app.dispatch_action(chip.target_id)
                return f"footer:{chip.target_id}"

        if event.is_left_click or event.is_double_click:
            tab_hb = layout.tab_at(event.y, event.x)
            if tab_hb is not None:
                panel_id = int(tab_hb.meta["panel_id"])
                tab_key = str(tab_hb.meta["tab_key"])
                app.select_panel_tab(panel_id, tab_key, focus_panel=True)
                return f"tab:{tab_hb.target_id}"

        panel_id = layout.panel_at(event.y, event.x)
        if panel_id is None:
            return None

        if not (event.is_left_click or event.is_double_click or event.is_right_click):
            return None

        app.active_panel = panel_id
        list_rect = layout.panel_list_bodies.get(panel_id)
        if list_rect is not None and list_rect.contains(event.y, event.x) and panel_id in (2, 3, 4):
            ctx = app.list_context_for_panel(panel_id)
            count = app.item_count_for_panel(panel_id)
            if ctx is not None and count > 0:
                ctx.viewport_height = max(1, list_rect.h)
                row_idx = ctx.scroll_offset + (event.y - list_rect.y)
                if 0 <= row_idx < count:
                    ctx.select_index(row_idx, count)
                    if event.is_double_click:
                        app.invoke_panel_primary_action(panel_id)
                    elif event.is_right_click:
                        app.open_context_menu(panel_id)
                    return f"row:{panel_id}:{row_idx}"

        if event.is_right_click:
            app.open_context_menu(panel_id)
            return f"context_menu:{panel_id}"

        return f"focus:{panel_id}"

    def _handle_modal_mouse(
        self,
        event: MouseEvent,
        layout: LayoutSnapshot,
        app: TuiApp,
    ) -> str:
        modal = app.modal
        assert modal is not None
        options = modal.visible_options

        if event.wheel_delta != 0:
            if modal.kind == "help":
                app.modal_ctrl.scroll_help(app, event.wheel_delta * 3, layout.modal_rect)
            elif modal.kind in ("schedule", "context_menu") and options:
                modal.selected = max(
                    0, min(len(options) - 1, modal.selected + event.wheel_delta)
                )
            return "modal_wheel"

        if event.is_left_click or event.is_double_click:
            hb = layout.modal_hitbox_at(event.y, event.x)
            if hb is not None:
                if hb.kind == "modal_button":
                    if hb.target_id == "cancel":
                        app.modal = None
                    elif hb.target_id == "confirm":
                        app.modal_ctrl.confirm_modal(app)
                    return f"modal:{hb.target_id}"
                if hb.kind == "modal_option":
                    idx = int(hb.meta["index"])
                    if 0 <= idx < len(options):
                        modal.selected = idx
                        if event.is_double_click or modal.kind == "context_menu":
                            app.modal_ctrl.confirm_modal(app)
                    return f"modal:option:{idx}"
                if hb.kind == "modal_input":
                    field_w = max(4, hb.rect.w)
                    start = max(0, modal.cursor - field_w + 1)
                    rel_x = max(0, event.x - hb.rect.x)
                    modal.cursor = max(0, min(len(modal.text), start + rel_x))
                    return "modal:input"

            if layout.modal_rect is not None and not layout.modal_rect.contains(event.y, event.x):
                if modal.kind in ("help", "context_menu"):
                    app.modal = None
                    return "modal_dismiss"
                return "modal_ignored"

        return "modal_noop"

    def _handle_wheel(
        self,
        event: MouseEvent,
        layout: LayoutSnapshot,
        app: TuiApp,
    ) -> str | None:
        panel_id = layout.panel_at(event.y, event.x)
        if panel_id is None:
            return None

        if panel_id == 5:
            app.scroll_panel5(event.wheel_delta * 3, layout=layout)
            return "wheel:5"

        if panel_id in (2, 3, 4):
            ctx = app.list_context_for_panel(panel_id)
            count = app.item_count_for_panel(panel_id)
            list_rect = layout.panel_list_bodies.get(panel_id)
            if ctx is not None:
                if list_rect is not None:
                    ctx.viewport_height = max(1, list_rect.h)
                ctx.scroll_wheel(event.wheel_delta, count)
            return f"wheel:{panel_id}"

        return f"wheel:{panel_id}"
