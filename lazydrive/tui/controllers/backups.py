"""Controlador do painel [2] Backups."""

from __future__ import annotations

import curses
from threading import Event
from typing import TYPE_CHECKING, Any

from ... import backup, systemd
from ...cli import resolve_lazydrive_bin
from ...config import load_config
from ..layout import Rect, clip_to_width
from ..rendering import (
    CP_MUTED,
    _cp,
    draw_panel_box,
    draw_scrollbar,
    pad_to_width,
    row_style,
    safe_addstr,
)

if TYPE_CHECKING:
    from ..app import TuiApp


class BackupsController:
    def item_count(self, app: TuiApp) -> int:
        return len(app.config.backups)

    def toggle_enabled(self, app: TuiApp) -> None:
        if not app.config.backups:
            app.toast = "Nenhuma pasta selecionada."
            return
        app._clamp_indices()
        selected = app.config.backups[app.backup_idx]
        target = selected.name
        enabled = not selected.enabled
        state = "ativada" if enabled else "desativada"

        def update(_cancel: Event) -> None:
            config = load_config()
            entry, changed = backup.set_folder_enabled(config, target, enabled)
            message = f"Pasta '{entry.name}' {state}."
            app.events.put(("reload_cfg", None))
            if changed and entry.schedule not in ("", "off"):
                ok, detail = systemd.set_backup_schedule(
                    entry.schedule if enabled else "off",
                    resolve_lazydrive_bin(),
                    folder=entry.name,
                    runner=app.runner,
                )
                app.events.put(("log", detail))
                if not ok:
                    message = f"{message} {detail}"
                local, _ = app._collect_local_snapshot()
                app.events.put(("snapshot", local))
            app.events.put(("toast", message))

        app._start_worker(f"Atualizando pasta {target}", update)

    def render_panel(
        self,
        win: Any,
        rect: Rect,
        list_rect: Rect,
        app: TuiApp,
        active: bool,
    ) -> None:
        count = len(app.config.backups)
        draw_panel_box(win, rect, f"[2] Backups ({count})", active)
        inner_h = list_rect.h
        inner_w = max(1, list_rect.w)
        if inner_h <= 0:
            return
        if not app.config.backups:
            safe_addstr(
                win,
                list_rect.y,
                list_rect.x,
                clip_to_width("Pressione 'a' para adicionar", inner_w),
                _cp(CP_MUTED),
            )
            return

        ctx = app.context_mgr.backups_ctx
        ctx.viewport_height = inner_h
        ctx.clamp(count)

        start = ctx.scroll_offset
        for row in range(inner_h):
            idx = start + row
            if idx >= count:
                break
            entry = app.config.backups[idx]
            info = app.state.entries.get(str(entry.expanded_source()), {})
            badge = (
                "OK"
                if info.get("ok") is True
                else ("ERR" if info.get("ok") is False else "--")
            )
            mode = entry.mode or app.config.backup_mode
            enabled_mark = "✓" if entry.enabled else "✗"
            prefix, attr = row_style(active, idx == ctx.selected_idx)
            line = f"{prefix}{enabled_mark} {entry.name} [{mode}] ({badge})"
            safe_addstr(
                win,
                list_rect.y + row,
                list_rect.x,
                pad_to_width(line, inner_w),
                attr,
            )

        draw_scrollbar(win, rect, ctx.scroll_offset, inner_h, count, active)

    def detail_lines(self, app: TuiApp, _width: int) -> list[tuple[str, int]]:
        cfg = app.config
        if not cfg.backups:
            return [
                ("Nenhuma pasta cadastrada.", 0),
                ("Use [a] para adicionar ou [B] para backup avulso.", _cp(CP_MUTED)),
            ]

        ctx = app.context_mgr.backups_ctx
        ctx.clamp(len(cfg.backups))
        entry = cfg.backups[ctx.selected_idx]
        eff_mode = entry.mode or cfg.backup_mode
        dest = f"{cfg.remote_name}:{cfg.backup_root}/{entry.name}"
        info = app.state.entries.get(str(entry.expanded_source()), {})
        eff_sched = entry.schedule or f"herdado ({cfg.schedule})"

        lines: list[tuple[str, int]] = [
            (f"Pasta: {entry.name}", curses.A_BOLD),
            (f"Status     : {'ativa' if entry.enabled else 'desativada'}  [e] Alterar", 0),
            (f"Origem     : {entry.source}", 0),
            (f"Destino    : {dest}", 0),
            (f"Modo       : {eff_mode} ([M] alterna copy/sync)", 0),
            (f"Agenda     : {eff_sched}  [s] Alterar", 0),
            (f"Banda      : {cfg.bwlimit or 'ilimitada (off)'}", 0),
            (f"Último run : {info.get('last_run', 'nunca')}", 0),
            (f"Resumo     : {info.get('summary', '-')}", 0),
            ("", 0),
        ]
        if entry.excludes:
            lines.append((f"Exclusões da pasta ({len(entry.excludes)}):", curses.A_BOLD))
            for pat in entry.excludes[:8]:
                lines.append((f"  • {pat}", _cp(CP_MUTED)))
            lines.append(("", 0))

        lines.append((f"Exclusões globais ({len(cfg.excludes)}):", curses.A_BOLD))
        for pat in cfg.excludes[:8]:
            lines.append((f"  • {pat}", _cp(CP_MUTED)))
        return lines

    def primary_action(self, app: TuiApp) -> None:
        if app.config.backups:
            app.open_context_menu(2)
        else:
            app.dispatch_action("add_folder")
