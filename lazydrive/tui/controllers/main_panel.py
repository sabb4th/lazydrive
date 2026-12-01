"""Controlador do painel [5] Main View (Detalhes | Logs | Comandos)."""

from __future__ import annotations

import curses
from typing import TYPE_CHECKING, Any

from ..layout import Rect, clip_to_width, display_width
from ..rendering import (
    CP_ERR,
    CP_MUTED,
    CP_OK,
    _cp,
    draw_scrollbar,
    draw_tabbed_box,
    log_line_attr,
    safe_addstr,
)

if TYPE_CHECKING:
    from ..app import TuiApp


class MainPanelController:
    def render_panel(
        self,
        win: Any,
        rect: Rect,
        list_rect: Rect,
        app: TuiApp,
        active: bool,
        detail_lines: list[tuple[str, int]],
    ) -> None:
        panel5 = app.context_mgr.panel5
        tabs = [(t.key, t.label) for t in panel5.tabs]
        tab_key = panel5.active_tab_key
        draw_tabbed_box(win, rect, 5, tabs, tab_key, active, title=panel5.title)

        inner_h = list_rect.h
        inner_w = max(1, list_rect.w)
        if inner_h <= 0:
            return

        if tab_key == "logs":
            self._render_logs(win, rect, list_rect, app, active)
        elif tab_key == "commands":
            self._render_commands(win, rect, list_rect, app, active)
        else:
            self._render_details(win, rect, list_rect, app, active, detail_lines)

    def _render_details(
        self,
        win: Any,
        rect: Rect,
        list_rect: Rect,
        app: TuiApp,
        active: bool,
        lines: list[tuple[str, int]],
    ) -> None:
        inner_h = list_rect.h
        inner_w = max(1, list_rect.w)
        ctx = app.context_mgr.details_ctx
        ctx.viewport_height = inner_h
        ctx.clamp_scroll(len(lines))
        start = ctx.scroll_offset
        for row in range(inner_h):
            idx = start + row
            if idx >= len(lines):
                break
            txt, attr = lines[idx]
            safe_addstr(win, list_rect.y + row, list_rect.x, clip_to_width(txt, inner_w), attr)
        draw_scrollbar(win, rect, ctx.scroll_offset, inner_h, len(lines), active)

    def _render_logs(
        self, win: Any, rect: Rect, list_rect: Rect, app: TuiApp, active: bool
    ) -> None:
        inner_h = list_rect.h
        inner_w = max(1, list_rect.w)
        ctx = app.context_mgr.logs_ctx
        ctx.viewport_height = inner_h

        if not app.logs:
            safe_addstr(
                win,
                list_rect.y,
                list_rect.x,
                clip_to_width("Sem logs ainda. Execute um backup [b/r] ou mount [m].", inner_w),
                _cp(CP_MUTED),
            )
            return

        max_start = max(0, len(app.logs) - inner_h)
        if app.log_follow:
            ctx.scroll_offset = max_start
        else:
            ctx.scroll_offset = max(0, min(ctx.scroll_offset, max_start))

        start = ctx.scroll_offset
        for row in range(inner_h):
            idx = start + row
            if idx >= len(app.logs):
                break
            line = app.logs[idx]
            safe_addstr(
                win,
                list_rect.y + row,
                list_rect.x,
                clip_to_width(line, inner_w),
                log_line_attr(line),
            )
        draw_scrollbar(win, rect, ctx.scroll_offset, inner_h, len(app.logs), active)

    def _render_commands(
        self, win: Any, rect: Rect, list_rect: Rect, app: TuiApp, active: bool
    ) -> None:
        inner_h = list_rect.h
        inner_w = max(1, list_rect.w)
        entries = app.runner.log.entries()
        ctx = app.context_mgr.commands_ctx
        ctx.viewport_height = inner_h

        if not entries:
            safe_addstr(
                win,
                list_rect.y,
                list_rect.x,
                clip_to_width("Nenhum comando externo registrado ainda.", inner_w),
                _cp(CP_MUTED),
            )
            return

        # Mais recentes primeiro para inspeção imediata
        ordered = list(reversed(entries))
        ctx.clamp_scroll(len(ordered))
        start = ctx.scroll_offset
        max_col = list_rect.x + inner_w
        for row in range(inner_h):
            idx = start + row
            if idx >= len(ordered):
                break
            entry = ordered[idx]
            ts = entry.timestamp[-8:] if len(entry.timestamp) >= 8 else entry.timestamp
            rc_txt = f"rc={entry.returncode}"
            dur_txt = f"{entry.duration_s:.2f}s"
            lbl = f"[{entry.label}] " if entry.label else ""
            cmd_txt = " ".join(entry.cmd)
            prefix = f"{ts}  "
            meta_mid = f"  {dur_txt:<6} {lbl}"
            y = list_rect.y + row
            x = list_rect.x
            vis_prefix = clip_to_width(prefix, inner_w)
            safe_addstr(win, y, x, vis_prefix, _cp(CP_MUTED) | curses.A_DIM)
            x_rc = x + display_width(vis_prefix)
            if x_rc < max_col:
                rc_attr = _cp(CP_OK) if entry.returncode == 0 else (_cp(CP_ERR) | curses.A_BOLD)
                vis_rc = clip_to_width(rc_txt, max_col - x_rc)
                safe_addstr(win, y, x_rc, vis_rc, rc_attr)
                x_mid = x_rc + display_width(vis_rc)
            else:
                x_mid = max_col
            if x_mid < max_col:
                vis_mid = clip_to_width(meta_mid, max_col - x_mid)
                safe_addstr(win, y, x_mid, vis_mid, _cp(CP_MUTED) | curses.A_DIM)
                x_cmd = x_mid + display_width(vis_mid)
            else:
                x_cmd = max_col
            if x_cmd < max_col:
                safe_addstr(win, y, x_cmd, clip_to_width(cmd_txt, max_col - x_cmd), 0)

        draw_scrollbar(win, rect, ctx.scroll_offset, inner_h, len(ordered), active)
