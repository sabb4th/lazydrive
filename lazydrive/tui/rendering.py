"""Camada de renderização curses, tema, abas, cores de log e modais."""

from __future__ import annotations

import curses
from typing import TYPE_CHECKING, Any

from .. import __version__
from .layout import (
    LayoutSnapshot,
    Rect,
    char_width,
    clip_to_width,
    compute_tab_spans,
    display_width,
)

if TYPE_CHECKING:
    from .app import TuiApp

SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

CP_BORDER = 1
CP_ACTIVE = 2
CP_HEADER = 3
CP_OK = 4
CP_WARN = 5
CP_ERR = 6
CP_SELECTED = 7
CP_MUTED = 8


def _cp(pair_id: int) -> int:
    try:
        return curses.color_pair(pair_id)
    except curses.error:
        return 0


def pad_to_width(text: str, width: int) -> str:
    """Corta e preenche com espaços até exatamente width colunas de exibição."""
    if width <= 0:
        return ""
    clipped = clip_to_width(text, width)
    rem = width - display_width(clipped)
    return clipped + (" " * max(0, rem))


def _drop_left_width(text: str, skip_cols: int) -> str:
    if skip_cols <= 0 or not text:
        return text
    used = 0
    for idx, ch in enumerate(text):
        cw = char_width(ch)
        if used + cw <= skip_cols:
            used += cw
            continue
        if used < skip_cols < used + cw:
            pad = (used + cw) - skip_cols
            return (" " * pad) + text[idx + 1 :]
        return text[idx:]
    return ""


def safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    try:
        max_y, max_x = win.getmaxyx()
    except Exception:
        return
    if y < 0 or y >= max_y or x >= max_x:
        return
    if x < 0:
        text = _drop_left_width(text, -x)
        x = 0
    if not text:
        return
    avail = max_x - x
    if y == max_y - 1:
        avail = min(avail, max(0, max_x - x - 1))
    if avail <= 0:
        return
    clipped = clip_to_width(text, avail)
    if not clipped:
        return
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def draw_box(
    win: Any,
    y: int,
    x: int,
    h: int,
    w: int,
    title: str,
    active: bool,
    border_attr: int,
    title_attr: int,
) -> None:
    if h < 2 or w < 4:
        return
    inner_w = w - 2
    top = "╭" + ("─" * inner_w) + "╮"
    bot = "╰" + ("─" * inner_w) + "╯"
    safe_addstr(win, y, x, top, border_attr)
    for row in range(y + 1, y + h - 1):
        safe_addstr(win, row, x, "│", border_attr)
        safe_addstr(win, row, x + w - 1, "│", border_attr)
    safe_addstr(win, y + h - 1, x, bot, border_attr)

    if w >= 6 and title:
        label = f" {title} "
        vis_label = label if display_width(label) <= w - 4 else clip_to_width(label, w - 4)
        if vis_label:
            safe_addstr(
                win,
                y,
                x + 2,
                vis_label,
                title_attr | (curses.A_BOLD if active else 0),
            )


def draw_panel_box(win: Any, rect: Rect, title: str, active: bool) -> None:
    if active:
        border_attr = _cp(CP_ACTIVE) | curses.A_BOLD
        title_attr = _cp(CP_ACTIVE) | curses.A_BOLD
    else:
        border_attr = _cp(CP_BORDER) | curses.A_DIM
        title_attr = _cp(CP_MUTED) | curses.A_DIM
    draw_box(win, rect.y, rect.x, rect.h, rect.w, title, active, border_attr, title_attr)


_DEFAULT_TABBED_TITLES = {
    3: "[3] Cofre & Regras",
    5: "[5] Main View",
}


def draw_tabbed_box(
    win: Any,
    rect: Rect,
    panel_id: int,
    tabs: list[tuple[str, str]],
    active_tab_key: str,
    active: bool,
    title: str | None = None,
) -> None:
    if rect.h < 2 or rect.w < 4:
        return
    box_title = title if title is not None else _DEFAULT_TABBED_TITLES.get(panel_id, f"[{panel_id}]")
    draw_panel_box(win, rect, box_title, active)

    if rect.h < 3:
        return

    spans = compute_tab_spans(panel_id, rect, tabs)
    if not spans:
        return

    tab_y = rect.y + 1
    for idx, (tab_key, vis_label, x_start, _x_end) in enumerate(spans):
        if idx > 0:
            safe_addstr(win, tab_y, x_start - 3, " │ ", _cp(CP_MUTED) | curses.A_DIM)
        is_curr = tab_key == active_tab_key
        if is_curr:
            if active:
                t_attr = _cp(CP_ACTIVE) | curses.A_BOLD | curses.A_UNDERLINE
            else:
                t_attr = _cp(CP_HEADER) | curses.A_BOLD
        else:
            t_attr = _cp(CP_MUTED) | curses.A_DIM
        safe_addstr(win, tab_y, x_start, vis_label, t_attr)


def row_style(panel_active: bool, is_selected: bool) -> tuple[str, int]:
    if is_selected and panel_active:
        return "› ", _cp(CP_SELECTED) | curses.A_REVERSE | curses.A_BOLD
    if is_selected and not panel_active:
        return "› ", _cp(CP_SELECTED)
    return "  ", 0


def draw_scrollbar(
    win: Any,
    rect: Rect,
    scroll_offset: int,
    viewport_h: int,
    total_items: int,
    active: bool,
) -> None:
    if total_items <= viewport_h or viewport_h <= 0 or rect.h < 4 or rect.w < 6:
        return
    track_y = rect.y + 1
    track_h = rect.h - 2
    if track_h <= 1:
        return
    thumb_h = max(1, (track_h * viewport_h) // total_items)
    max_scroll = max(1, total_items - viewport_h)
    thumb_pos = min(track_h - thumb_h, (scroll_offset * (track_h - thumb_h)) // max_scroll)
    col_x = rect.x + rect.w - 1
    thumb_attr = _cp(CP_ACTIVE if active else CP_MUTED) | (curses.A_BOLD if active else curses.A_DIM)
    for dy in range(thumb_h):
        safe_addstr(win, track_y + thumb_pos + dy, col_x, "┃", thumb_attr)


def log_line_attr(line: str) -> int:
    upper = line.upper()
    if "ERROR" in upper or "[ERRO]" in upper or "CRITICAL" in upper or "FALHA" in upper:
        return _cp(CP_ERR)
    if "WARN" in upper or "AVISO" in upper or "[DRY-RUN]" in upper:
        return _cp(CP_WARN)
    if (
        "TRANSFERRED:" in upper
        or "CONCLUÍDO" in upper
        or "SUCESSO" in upper
        or "RESTAURADO" in upper
        or " OK" in upper
        or line.strip().endswith("OK")
    ):
        return _cp(CP_OK)
    if line.startswith("===") or line.startswith("Iniciando"):
        return _cp(CP_HEADER) | curses.A_BOLD
    return 0


def render_header(win: Any, layout: LayoutSnapshot, app: TuiApp) -> None:
    max_x = layout.max_x
    active_label = app.busy_label or ("Atualizando" if app._refreshing else None)
    if app.cancel_event is not None and app.cancel_event.is_set():
        active_label = "Cancelando operação"
    spin = SPINNER_FRAMES[app.spinner_idx % len(SPINNER_FRAMES)] if active_label else "●"
    status_txt = f"{spin} {active_label}" if active_label else app.toast
    header_left = f" lazydrive v{__version__} │ {status_txt}"

    mode_label = {"normal": "Normal", "half": "Half", "full": "Full"}.get(
        layout.screen_mode, layout.screen_mode
    )
    mouse_label = "ON" if app.mouse_enabled else "OFF"
    right_pill = f" [{mode_label}] [Mouse:{mouse_label}] " if max_x >= 68 else ""

    bar_attr = _cp(CP_HEADER) | curses.A_BOLD
    safe_addstr(win, 0, 0, " " * max_x, bar_attr)
    right_w = display_width(right_pill)
    if right_pill and right_w < max_x - 10:
        left_avail = max_x - right_w
        safe_addstr(win, 0, 0, clip_to_width(header_left, left_avail), bar_attr)
        safe_addstr(win, 0, max_x - right_w, right_pill, bar_attr)
    else:
        safe_addstr(win, 0, 0, clip_to_width(header_left, max_x), bar_attr)


def render_footer(win: Any, layout: LayoutSnapshot) -> None:
    fy = layout.footer.y
    max_x = layout.max_x
    if max_x <= 1:
        return
    safe_addstr(win, fy, 0, " " * (max_x - 1), _cp(CP_MUTED))
    for hb in layout.footer_hitboxes:
        key_txt = f"[{hb.meta['key']}]"
        lbl_txt = str(hb.meta["label"])
        safe_addstr(win, hb.rect.y, hb.rect.x, key_txt, _cp(CP_ACTIVE) | curses.A_BOLD)
        safe_addstr(win, hb.rect.y, hb.rect.x + display_width(key_txt), lbl_txt, _cp(CP_MUTED))


def render_modal(
    win: Any,
    layout: LayoutSnapshot,
    app: TuiApp,
    help_rows: list[tuple[str, str]],
) -> None:
    m = app.modal
    mr = layout.modal_rect
    if m is None or mr is None:
        return

    for row in range(mr.y, mr.y + mr.h):
        safe_addstr(win, row, mr.x, " " * mr.w, 0)
    draw_box(
        win,
        mr.y,
        mr.x,
        mr.h,
        mr.w,
        m.title,
        True,
        _cp(CP_ACTIVE) | curses.A_BOLD,
        _cp(CP_ACTIVE) | curses.A_BOLD,
    )

    inner_w = max(4, mr.w - 4)
    if m.kind.startswith("input_"):
        safe_addstr(win, mr.y + 2, mr.x + 2, clip_to_width(m.prompt, inner_w))
        field_w = max(4, mr.w - 4)
        start = max(0, m.cursor - field_w + 1)
        visible = m.text[start : start + field_w]
        cur_rel = max(0, min(len(visible), m.cursor - start))
        cur_col = display_width(visible[:cur_rel])
        if cur_col >= field_w:
            # Ajusta deslocamento se caracteres largos empurrarem o cursor
            while start < m.cursor and display_width(m.text[start : m.cursor]) >= field_w:
                start += 1
            visible = m.text[start:]
            cur_rel = max(0, min(len(visible), m.cursor - start))
            cur_col = display_width(visible[:cur_rel])
        padded = pad_to_width(visible, field_w)
        safe_addstr(win, mr.y + 3, mr.x + 2, padded, curses.A_REVERSE)
        cur_char = visible[cur_rel] if cur_rel < len(visible) else " "
        if cur_col < field_w:
            safe_addstr(
                win,
                mr.y + 3,
                mr.x + 2 + cur_col,
                clip_to_width(cur_char, field_w - cur_col) or " ",
                curses.A_BOLD | curses.A_UNDERLINE,
            )
        if mr.h >= 8:
            hint = "Enter confirma · Ctrl+U limpa"
            if m.kind != "input_action" or m.meta.get("complete_path"):
                hint += " · Tab completa"
            safe_addstr(
                win,
                mr.y + 4,
                mr.x + 2,
                clip_to_width(hint, inner_w),
                _cp(CP_MUTED) | curses.A_DIM,
            )
    elif m.kind.startswith("confirm_"):
        safe_addstr(win, mr.y + 2, mr.x + 2, clip_to_width(m.prompt, inner_w))
        if mr.h >= 7:
            safe_addstr(
                win,
                mr.y + 4,
                mr.x + 2,
                clip_to_width("[y/Enter] Sim   [n/Esc] Não", inner_w),
                _cp(CP_WARN),
            )
    elif m.kind in ("schedule", "context_menu"):
        actions = m.visible_actions
        if m.kind == "context_menu" and m.action_filter is not None:
            safe_addstr(
                win, mr.y + 1, mr.x + 2,
                clip_to_width(f"Filtrar: {m.action_filter or 'digite o nome'}", inner_w),
                _cp(CP_HEADER),
            )
        opt_hbs = [hb for hb in layout.modal_hitboxes if hb.kind == "modal_option"]
        for hb in opt_hbs:
            idx = int(hb.meta["index"])
            opt = str(hb.meta["label"])
            is_sel = idx == m.selected
            attr = (_cp(CP_SELECTED) | curses.A_REVERSE | curses.A_BOLD) if is_sel else 0
            prefix = "› " if is_sel else "  "
            suffix = ""
            if m.kind == "context_menu":
                action = actions[idx]
                suffix = f"  {action.display_key}"
                if app.action_unavailable_reason(action.action_id):
                    attr |= curses.A_DIM
            safe_addstr(
                win,
                hb.rect.y,
                hb.rect.x,
                pad_to_width(f"{prefix}{opt}", hb.rect.w - display_width(suffix)) + suffix,
                attr,
            )
        if not opt_hbs:
            safe_addstr(
                win,
                mr.y + 2,
                mr.x + 2,
                clip_to_width("Nenhuma ação encontrada." if m.kind == "context_menu" else "(sem opções disponíveis)", inner_w),
                _cp(CP_MUTED),
            )
        if m.kind == "context_menu":
            if actions:
                action = actions[m.selected]
                reason = app.action_unavailable_reason(action.action_id)
                if reason or mr.w < 46:
                    attr = _cp(CP_WARN) if reason else _cp(CP_MUTED)
                    safe_addstr(win, mr.bottom - 3, mr.x + 2, clip_to_width(reason or action.label, inner_w), attr)
            hints = "↑↓ Navegar  Enter Executar  / Filtrar"
            hint_x = mr.x + 15
            hint_w = mr.right - 2 - hint_x
            if hint_w >= display_width(hints):
                safe_addstr(win, mr.bottom - 2, hint_x, hints, _cp(CP_MUTED))
            elif hint_w >= display_width("↑↓ Enter /"):
                safe_addstr(win, mr.bottom - 2, hint_x, "↑↓ Enter /", _cp(CP_MUTED))
    elif m.kind == "help":
        view_h = max(1, mr.h - 4)
        total = len(help_rows)
        max_scroll = max(0, total - view_h)
        m.scroll_offset = max(0, min(m.scroll_offset, max_scroll))
        for dy in range(view_h):
            idx = m.scroll_offset + dy
            if idx >= total:
                break
            txt, kind = help_rows[idx]
            attr = (_cp(CP_HEADER) | curses.A_BOLD) if kind == "header" else 0
            safe_addstr(win, mr.y + 2 + dy, mr.x + 2, clip_to_width(txt, inner_w), attr)

        if total > view_h and mr.w >= 26:
            hi = min(total, m.scroll_offset + view_h)
            pos_txt = f" ({m.scroll_offset + 1}-{hi}/{total}) j/k:rolar "
            pos_w = display_width(pos_txt)
            if mr.w >= pos_w + 14:
                safe_addstr(
                    win,
                    mr.y + mr.h - 2,
                    mr.x + mr.w - pos_w - 2,
                    pos_txt,
                    _cp(CP_MUTED) | curses.A_DIM,
                )
            else:
                short_txt = f" {m.scroll_offset + 1}-{hi}/{total} "
                short_w = display_width(short_txt)
                if mr.w >= short_w + 13:
                    safe_addstr(
                        win,
                        mr.y + mr.h - 2,
                        mr.x + mr.w - short_w - 2,
                        short_txt,
                        _cp(CP_MUTED) | curses.A_DIM,
                    )

    for hb in layout.modal_hitboxes:
        if hb.kind != "modal_button":
            continue
        lbl = str(hb.meta.get("label", ""))
        if hb.target_id == "confirm":
            attr = _cp(CP_OK) | curses.A_BOLD
        else:
            attr = _cp(CP_MUTED)
        safe_addstr(win, hb.rect.y, hb.rect.x, clip_to_width(lbl, hb.rect.w), attr)


def _init_colors() -> None:
    if not curses.has_colors():
        return
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(CP_BORDER, curses.COLOR_WHITE, -1)
    curses.init_pair(CP_ACTIVE, curses.COLOR_GREEN, -1)
    curses.init_pair(CP_HEADER, curses.COLOR_CYAN, -1)
    curses.init_pair(CP_OK, curses.COLOR_GREEN, -1)
    curses.init_pair(CP_WARN, curses.COLOR_YELLOW, -1)
    curses.init_pair(CP_ERR, curses.COLOR_RED, -1)
    curses.init_pair(CP_SELECTED, curses.COLOR_CYAN, -1)
    curses.init_pair(CP_MUTED, curses.COLOR_WHITE, -1)
