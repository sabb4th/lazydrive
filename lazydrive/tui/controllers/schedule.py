"""Controlador do painel [4] Agenda & Histórico."""

from __future__ import annotations

import curses
from typing import TYPE_CHECKING, Any

from ...config import validate_schedule_spec
from ..context import ModalState
from ..layout import Rect, clip_to_width
from ..rendering import (
    CP_ERR,
    CP_MUTED,
    CP_OK,
    _cp,
    draw_panel_box,
    draw_scrollbar,
    pad_to_width,
    row_style,
    safe_addstr,
)

if TYPE_CHECKING:
    from ..app import TuiApp


_PRESETS = (
    ("off", "Desativado (off)"),
    ("hourly", "A cada hora (hourly)"),
    ("daily", "Todo dia (daily)"),
    ("weekly", "Toda semana (weekly)"),
)
_CUSTOM = "Personalizar intervalo ou dias/horário"


class ScheduleController:
    def open_schedule(self, app: TuiApp, for_folder: bool = False) -> None:
        if for_folder:
            if not app.config.backups:
                app.toast = "Nenhuma pasta selecionada."
                return
            app._clamp_indices()
            entry = app.config.backups[app.backup_idx]
            target = entry.name
            current = entry.schedule or "inherit"
            title = f"Agenda da pasta {target}"
            presets = (("inherit", "Herdar agenda global (inherit)"), *_PRESETS)
        else:
            target = None
            current = app.config.schedule
            title = "Agenda global de backups"
            presets = _PRESETS

        labels = [label for _, label in presets]
        custom_idx = len(labels)
        selected = next(
            (idx for idx, (spec, _) in enumerate(presets) if spec == current),
            custom_idx,
        )

        def submit(value: str) -> None:
            norm = validate_schedule_spec(value, allow_inherit=for_folder)
            app.trigger_schedule(norm, target)

        def choose(label: str) -> None:
            if label != _CUSTOM:
                submit(presets[labels.index(label)][0])
                return
            value = current if selected == custom_idx else ""
            app.modal = ModalState(
                kind="input_action",
                title=title,
                prompt="Exemplos  every:4h  ·  Mon,Fri 08:30  ·  22:00",
                text=value,
                cursor=len(value),
                meta={"submit": submit},
            )

        app.modal = ModalState(
            kind="schedule",
            title=title,
            options=[*labels, _CUSTOM],
            selected=selected,
            meta={"submit": choose},
        )

    def item_count(self, app: TuiApp) -> int:
        return len(app.state.history)

    def render_panel(
        self,
        win: Any,
        rect: Rect,
        list_rect: Rect,
        app: TuiApp,
        active: bool,
    ) -> None:
        draw_panel_box(win, rect, "[4] Agenda & Histórico", active)
        inner_h = max(0, rect.h - 2)
        inner_w = max(1, rect.w - 4)
        if inner_h <= 0:
            return

        timer_ok = bool(app.snapshot.timer.get("active"))
        folder_overrides = sum(
            1 for b in app.config.backups if b.schedule and b.schedule != "off"
        )
        suffix = f" +{folder_overrides}p" if folder_overrides else ""
        if rect.h >= 4:
            timer_txt = f"Timer: {app.config.schedule} ({'ativo' if timer_ok else 'inativo'}){suffix}"
            safe_addstr(
                win,
                rect.y + 1,
                rect.x + 2,
                clip_to_width(timer_txt, inner_w),
                _cp(CP_OK if timer_ok else CP_MUTED),
            )

        hist_h = list_rect.h
        if hist_h <= 0 or not app.state.history:
            return

        ctx = app.context_mgr.schedule_ctx
        ctx.viewport_height = hist_h
        count = len(app.state.history)
        ctx.clamp(count)
        start = ctx.scroll_offset
        for row in range(hist_h):
            idx = start + row
            if idx >= count:
                break
            h_item = app.state.history[idx]
            mark = "OK" if h_item.get("ok") else "ERR"
            ts = str(h_item.get("timestamp", ""))[-8:]
            prefix, attr = row_style(active, idx == ctx.selected_idx)
            if attr == 0 and not h_item.get("ok"):
                attr = _cp(CP_ERR)
            line = f"{prefix}{ts} {h_item.get('name', '')} [{mark}]"
            safe_addstr(
                win,
                list_rect.y + row,
                list_rect.x,
                pad_to_width(line, max(1, list_rect.w)),
                attr,
            )

        draw_scrollbar(win, rect, ctx.scroll_offset, hist_h, count, active)

    def detail_lines(self, app: TuiApp, _width: int) -> list[tuple[str, int]]:
        s = app.snapshot
        cfg = app.config
        lines: list[tuple[str, int]] = [
            ("Agendamento & Histórico", curses.A_BOLD),
            (f"Agenda global  {cfg.schedule}  [s] Alterar", 0),
            (f"Próximo disparo : {s.timer.get('next_run', '-')}", 0),
        ]

        folder_timers = s.folder_timers or {}
        per_folder = [b for b in cfg.backups if b.schedule]
        if folder_timers or per_folder:
            lines.append(("", 0))
            lines.append(("Agendamentos por pasta:", curses.A_BOLD))
            shown: set[str] = set()
            for fname, info in folder_timers.items():
                shown.add(fname)
                state_lbl = "ativo" if info.get("active") else "inativo"
                lines.append(
                    (
                        f"  • {fname}: {info.get('schedule', '-')} ({state_lbl}, próx: {info.get('next_run', '-')})",
                        0,
                    )
                )
            for b in per_folder:
                if b.name not in shown:
                    lines.append((f"  • {b.name}: {b.schedule}", 0))

        if app.state.history:
            ctx = app.context_mgr.schedule_ctx
            ctx.clamp(len(app.state.history))
            sel = app.state.history[ctx.selected_idx]
            lines.extend(
                [
                    ("", 0),
                    ("Execução selecionada:", curses.A_BOLD),
                    (f"Pasta     : {sel.get('name', '-')}", 0),
                    (f"Origem    : {sel.get('source', '-')}", 0),
                    (f"Destino   : {sel.get('destination', '-')}", 0),
                    (
                        f"Status    : {'OK' if sel.get('ok') else 'ERRO'} ({sel.get('duration_s', 0)}s)",
                        _cp(CP_OK if sel.get("ok") else CP_ERR),
                    ),
                    (f"Resumo    : {sel.get('summary', '-')}", 0),
                    ("", 0),
                ]
            )
        for h_item in app.state.history[:10]:
            status = "OK" if h_item.get("ok") else "ERR"
            lines.append(
                (f"{h_item.get('timestamp', '')} | {h_item.get('name', '')} | {status}", 0)
            )
        return lines
