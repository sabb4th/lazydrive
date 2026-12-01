"""Controlador do painel [1] Status & Mount."""

from __future__ import annotations

import curses
from typing import TYPE_CHECKING, Any

from ... import rclone as rclone_mod
from ..layout import Rect, clip_to_width
from ..rendering import (
    CP_MUTED,
    CP_OK,
    CP_WARN,
    _cp,
    draw_panel_box,
    safe_addstr,
)

if TYPE_CHECKING:
    from ..app import TuiApp


class StatusController:
    def render_panel(
        self, win: Any, rect: Rect, app: TuiApp, active: bool
    ) -> None:
        draw_panel_box(win, rect, "[1] Status & Mount", active)
        s = app.snapshot
        inner_w = max(1, rect.w - 4)
        inner_h = max(0, rect.h - 2)
        if inner_h <= 0:
            return

        lines: list[tuple[str, int]] = [
            (
                f"rclone: {'OK' if s.rclone_ok else 'FALTANDO'} | auth: {'OK' if s.authed else 'NÃO'}",
                _cp(CP_OK if (s.rclone_ok and s.authed) else CP_WARN),
            ),
            (
                f"Drive : {'MONTADO' if s.mounted else 'DESMONTADO'}",
                _cp(CP_OK if s.mounted else CP_MUTED) | curses.A_BOLD,
            ),
            (f"Pasta : {app.config.mount_point}", 0),
            (
                f"Strata: {'favorito OK' if s.bookmarked else 'não fixado'} | VFS: {s.cache_human}",
                0,
            ),
            (f"Automount: {'ativo' if s.automount.get('enabled') else 'off'}", 0),
        ]
        if app.config.bwlimit or app.config.mount_bwlimit:
            bw = app.config.bwlimit or "off"
            mbw = app.config.mount_bwlimit or "off"
            lines.append((f"Banda : backup={bw} | mount={mbw}", _cp(CP_MUTED)))

        for idx, (txt, attr) in enumerate(lines[:inner_h]):
            safe_addstr(win, rect.y + 1 + idx, rect.x + 2, clip_to_width(txt, inner_w), attr)

    def detail_lines(self, app: TuiApp, width: int) -> list[tuple[str, int]]:
        s = app.snapshot
        cfg = app.config
        lines: list[tuple[str, int]] = [
            ("Conexão & Montagem Strata", curses.A_BOLD),
            (f"rclone      : {s.rclone_ver}", 0),
            (f"Remote      : {cfg.remote_name}", 0),
        ]
        if s.authed:
            cid_txt = (
                "próprio (rápido)"
                if s.custom_client_id
                else "compartilhado (lento — use 'lazydrive auth --force --client-id ...')"
            )
            lines.append(
                (f"Client ID   : {cid_txt}", _cp(CP_OK if s.custom_client_id else CP_WARN))
            )
        lines.extend(
            [
                (f"Ponto local : {cfg.expanded_mount_point()}", 0),
                (
                    f"VFS cache   : {cfg.vfs_cache_mode} (máx {cfg.vfs_cache_max_size}, {cfg.vfs_cache_max_age})",
                    0,
                ),
                (f"Buffer/Dir  : {cfg.buffer_size} / {cfg.dir_cache_time}", 0),
                (
                    f"Backup tune : transfers={cfg.transfers}, checkers={cfg.checkers}, chunk={cfg.drive_chunk_size}",
                    0,
                ),
                (
                    f"Banda       : backup={cfg.bwlimit or 'off'} | mount={cfg.mount_bwlimit or 'off'}",
                    0,
                ),
                (
                    f"Interface   : mouse={'ON' if app.mouse_enabled else 'OFF'} | accordion={'ON' if app.expand_focused else 'OFF'}",
                    0,
                ),
            ]
        )
        if s.quota and s.quota.get("total"):
            used = int(s.quota.get("used", 0) or 0)
            total = int(s.quota.get("total", 1) or 1)
            pct = min(100.0, (used / total) * 100.0)
            bar_w = max(10, min(28, width - 20))
            filled = int((pct / 100.0) * bar_w)
            bar = "█" * filled + "░" * (bar_w - filled)
            lines.append(("", 0))
            lines.append(
                (
                    f"Espaço Drive: [{bar}] {pct:.1f}% ({rclone_mod.human_bytes(used)} / {rclone_mod.human_bytes(total)})",
                    _cp(CP_OK),
                )
            )
        return lines
