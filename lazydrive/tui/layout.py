"""Engine de geometria e hitboxes em Python puro (sem dependência de curses)."""

from __future__ import annotations

from dataclasses import dataclass, field
import unicodedata
from typing import Any

from .context import ModalState


def char_width(ch: str) -> int:
    """Retorna a largura de exibição no terminal de um único codepoint."""
    if not ch:
        return 0
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf", "Cc"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    """Retorna a largura total de exibição de uma string no terminal."""
    return sum(char_width(ch) for ch in text)


def clip_to_width(text: str, max_width: int) -> str:
    """Corta a string sem ultrapassar max_width colunas de exibição."""
    if max_width <= 0 or not text:
        return ""
    out: list[str] = []
    used = 0
    for ch in text:
        cw = char_width(ch)
        if used + cw > max_width:
            break
        out.append(ch)
        used += cw
    return "".join(out)


@dataclass(frozen=True)
class Rect:
    y: int
    x: int
    h: int
    w: int

    def contains(self, py: int, px: int) -> bool:
        return self.y <= py < self.y + self.h and self.x <= px < self.x + self.w

    @property
    def inner_y(self) -> int:
        return self.y + 1

    @property
    def inner_x(self) -> int:
        return self.x + 2

    @property
    def inner_h(self) -> int:
        return max(0, self.h - 2)

    @property
    def inner_w(self) -> int:
        return max(0, self.w - 4)

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def right(self) -> int:
        return self.x + self.w


@dataclass(frozen=True)
class Hitbox:
    kind: str  # "tab" | "footer_chip" | "modal_option" | "modal_button" | "modal_input"
    rect: Rect
    target_id: str
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class LayoutSnapshot:
    max_y: int
    max_x: int
    too_small: bool
    screen_mode: str
    header: Rect
    footer: Rect
    panels: dict[int, Rect]
    panel_list_bodies: dict[int, Rect]
    tab_hitboxes: list[Hitbox] = field(default_factory=list)
    footer_hitboxes: list[Hitbox] = field(default_factory=list)
    modal_rect: Rect | None = None
    modal_hitboxes: list[Hitbox] = field(default_factory=list)

    def panel_at(self, py: int, px: int) -> int | None:
        for panel_id, rect in self.panels.items():
            if rect.contains(py, px):
                return panel_id
        return None

    def tab_at(self, py: int, px: int) -> Hitbox | None:
        for hb in self.tab_hitboxes:
            if hb.rect.contains(py, px):
                return hb
        return None

    def footer_chip_at(self, py: int, px: int) -> Hitbox | None:
        for hb in self.footer_hitboxes:
            if hb.rect.contains(py, px):
                return hb
        return None

    def modal_hitbox_at(self, py: int, px: int) -> Hitbox | None:
        for hb in self.modal_hitboxes:
            if hb.rect.contains(py, px):
                return hb
        return None


def compute_tab_spans(
    panel_id: int,
    rect: Rect,
    tabs: list[tuple[str, str]],
) -> list[tuple[str, str, int, int]]:
    """Calcula intervalos exatos [x_start, x_end) para as abas na linha by + 1."""
    _ = panel_id
    if rect.w < 6 or rect.h < 3:
        return []
    max_x_limit = rect.x + rect.w - 2
    cursor = rect.x + 2
    if cursor >= max_x_limit:
        return []

    spans: list[tuple[str, str, int, int]] = []
    for idx, (tab_key, tab_label) in enumerate(tabs):
        if idx > 0:
            sep = " │ "
            sep_w = display_width(sep)
            if cursor + sep_w >= max_x_limit:
                break
            cursor += sep_w
        avail = max_x_limit - cursor
        if avail <= 0:
            break
        vis = clip_to_width(tab_label, avail)
        if not vis:
            break
        vis_w = display_width(vis)
        if vis_w <= 0:
            break
        x_start = cursor
        x_end = cursor + vis_w
        spans.append((tab_key, vis, x_start, x_end))
        cursor = x_end
    return spans


def _allocate_left_heights(
    body_h: int, active_panel: int, expand_focused: bool
) -> dict[int, int]:
    if body_h < 12:
        base = {1: 2, 2: 2, 3: 2, 4: 2}
        rem = max(0, body_h - 8)
        order: list[int] = []
        if active_panel in (1, 2, 3, 4):
            order.append(active_panel)
        for pid in (2, 3, 1, 4):
            if pid not in order:
                order.append(pid)
        idx = 0
        while rem > 0:
            pid = order[idx % len(order)]
            base[pid] += 1
            rem -= 1
            idx += 1
        return base

    rem = body_h - 12
    if expand_focused and active_panel in (1, 2, 3, 4):
        weights = {1: 1, 2: 2, 3: 2, 4: 1}
        weights[active_panel] = weights[active_panel] * 2 + 1
    else:
        weights = {1: 2, 2: 3, 3: 3, 4: 2}

    total_w = sum(weights.values())
    extras = {pid: (rem * weights[pid]) // total_w for pid in (1, 2, 3, 4)}
    leftover = rem - sum(extras.values())
    ranked = sorted(
        (1, 2, 3, 4),
        key=lambda pid: (
            -((rem * weights[pid]) % total_w),
            0 if pid == active_panel else 1,
            pid,
        ),
    )
    for pid in ranked[:leftover]:
        extras[pid] += 1
    return {pid: 3 + extras[pid] for pid in (1, 2, 3, 4)}


def _compute_modal_geometry(
    max_y: int,
    max_x: int,
    modal: ModalState,
    help_line_count: int,
) -> tuple[Rect, list[Hitbox]]:
    hitboxes: list[Hitbox] = []
    if modal.kind == "help":
        mw = min(max_x - 4, 74)
        mh = min(max_y - 2, max(8, min(26, max(help_line_count, 8) + 5)))
    elif modal.kind == "context_menu":
        mw = min(max_x - 4, 68)
        mh = min(max_y - 2, max(8, len(modal.actions) + 5))
    elif modal.kind == "schedule":
        mw = min(max_x - 4, 58)
        mh = min(max_y - 2, max(8, len(modal.options) + 6))
    elif modal.kind.startswith("input_"):
        mw = min(max_x - 4, 68)
        mh = min(max_y - 2, 9)
    else:
        mw = min(max_x - 4, 66)
        mh = min(max_y - 2, 8)

    mw = max(20, mw)
    mh = max(6, mh)
    my = max(1, (max_y - mh) // 2)
    mx = max(2, (max_x - mw) // 2)
    modal_rect = Rect(my, mx, mh, mw)
    btn_y = my + mh - 2

    if modal.kind == "help":
        if btn_y > my + 1 and mw >= 12:
            hitboxes.append(
                Hitbox(
                    kind="modal_button",
                    rect=Rect(btn_y, mx + 2, 1, 8),
                    target_id="cancel",
                    meta={"label": "[Fechar]"},
                )
            )
    elif modal.kind in ("schedule", "context_menu"):
        opt_rows = max(1, mh - 5)
        options = modal.visible_options
        total_opts = len(options)
        opt_start = max(0, min(modal.selected - opt_rows + 1, max(0, total_opts - opt_rows)))
        opt_w = max(1, mw - 6)
        for row in range(opt_rows):
            idx = opt_start + row
            if idx >= total_opts:
                break
            hitboxes.append(
                Hitbox(
                    kind="modal_option",
                    rect=Rect(my + 2 + row, mx + 3, 1, opt_w),
                    target_id=f"option:{idx}",
                    meta={"index": idx, "label": options[idx]},
                )
            )
        if btn_y > my + 1:
            if modal.kind == "context_menu":
                if mw >= 14:
                    hitboxes.append(
                        Hitbox(
                            kind="modal_button",
                            rect=Rect(btn_y, mx + 2, 1, 11),
                            target_id="cancel",
                            meta={"label": "[Esc]Fechar"},
                        )
                    )
            else:
                if mw >= 27:
                    hitboxes.append(
                        Hitbox(
                            kind="modal_button",
                            rect=Rect(btn_y, mx + 2, 1, 11),
                            target_id="confirm",
                            meta={"label": "[Confirmar]"},
                        )
                    )
                    hitboxes.append(
                        Hitbox(
                            kind="modal_button",
                            rect=Rect(btn_y, mx + 15, 1, 10),
                            target_id="cancel",
                            meta={"label": "[Cancelar]"},
                        )
                    )
    elif modal.kind.startswith("input_"):
        input_y = my + 3
        field_w = max(4, mw - 4)
        if input_y < my + mh - 1:
            hitboxes.append(
                Hitbox(
                    kind="modal_input",
                    rect=Rect(input_y, mx + 2, 1, field_w),
                    target_id="input",
                    meta={},
                )
            )
        if btn_y > input_y and mw >= 27:
            hitboxes.append(
                Hitbox(
                    kind="modal_button",
                    rect=Rect(btn_y, mx + 2, 1, 11),
                    target_id="confirm",
                    meta={"label": "[Confirmar]"},
                )
            )
            hitboxes.append(
                Hitbox(
                    kind="modal_button",
                    rect=Rect(btn_y, mx + 15, 1, 10),
                    target_id="cancel",
                    meta={"label": "[Cancelar]"},
                )
            )
    else:
        if btn_y > my + 1 and mw >= 27:
            hitboxes.append(
                Hitbox(
                    kind="modal_button",
                    rect=Rect(btn_y, mx + 2, 1, 11),
                    target_id="confirm",
                    meta={"label": "[Confirmar]"},
                )
            )
            hitboxes.append(
                Hitbox(
                    kind="modal_button",
                    rect=Rect(btn_y, mx + 15, 1, 10),
                    target_id="cancel",
                    meta={"label": "[Cancelar]"},
                )
            )

    return modal_rect, hitboxes


class LayoutManager:
    """Calcula o layout completo da TUI sem chamadas diretas a curses."""

    def compute_layout(
        self,
        max_y: int,
        max_x: int,
        active_panel: int,
        screen_mode: str = "normal",
        expand_focused: bool = True,
        panel3_tabs: list[tuple[str, str]] | None = None,
        panel5_tabs: list[tuple[str, str]] | None = None,
        panel3_active_tab: str = "snapshots",
        footer_chips: list[tuple[str, str, str]] | None = None,
        modal: ModalState | None = None,
        help_line_count: int = 0,
    ) -> LayoutSnapshot:
        p3_tabs = panel3_tabs or [("snapshots", "Snapshots"), ("rules", "Regras"), ("drive", "Drive")]
        p5_tabs = panel5_tabs or [("details", "Detalhes"), ("logs", "Logs"), ("commands", "Comandos")]
        chips = footer_chips or []

        header = Rect(0, 0, 1, max(0, max_x))
        footer = Rect(max(0, max_y - 1), 0, 1, max(0, max_x))

        if max_y < 10 or max_x < 30:
            return LayoutSnapshot(
                max_y=max_y,
                max_x=max_x,
                too_small=True,
                screen_mode=screen_mode,
                header=header,
                footer=footer,
                panels={},
                panel_list_bodies={},
            )

        body_y = 1
        body_h = max_y - 2
        panels: dict[int, Rect] = {}

        if screen_mode == "full":
            panels[active_panel] = Rect(body_y, 0, body_h, max_x)
        else:
            if screen_mode == "half":
                left_w = max_x // 2 if max_x < 40 else max(20, max_x // 2)
            else:
                left_w = max(28, min(48, int(max_x * 0.38)))
                if max_x - left_w < 24:
                    left_w = max(16, max_x // 2)
            right_w = max_x - left_w
            heights = _allocate_left_heights(body_h, active_panel, expand_focused)
            cur_y = body_y
            for pid in (1, 2, 3, 4):
                panels[pid] = Rect(cur_y, 0, heights[pid], left_w)
                cur_y += heights[pid]
            panels[5] = Rect(body_y, left_w, body_h, right_w)

        panel_list_bodies: dict[int, Rect] = {}
        for pid, rect in panels.items():
            if pid == 3:
                if panel3_active_tab == "drive" and rect.h >= 5:
                    panel_list_bodies[pid] = Rect(
                        rect.y + 3, rect.x + 2, max(0, rect.h - 4), max(0, rect.w - 4)
                    )
                else:
                    panel_list_bodies[pid] = Rect(
                        rect.y + 2, rect.x + 2, max(0, rect.h - 3), max(0, rect.w - 4)
                    )
            elif pid == 5:
                panel_list_bodies[pid] = Rect(
                    rect.y + 2, rect.x + 2, max(0, rect.h - 3), max(0, rect.w - 4)
                )
            elif pid == 4 and rect.h >= 4:
                panel_list_bodies[pid] = Rect(
                    rect.y + 2, rect.x + 2, max(0, rect.h - 3), max(0, rect.w - 4)
                )
            else:
                panel_list_bodies[pid] = Rect(
                    rect.y + 1, rect.x + 2, max(0, rect.h - 2), max(0, rect.w - 4)
                )

        tab_hitboxes: list[Hitbox] = []
        if 3 in panels and panels[3].h >= 3:
            for tab_key, vis, xs, xe in compute_tab_spans(3, panels[3], p3_tabs):
                tab_hitboxes.append(
                    Hitbox(
                        kind="tab",
                        rect=Rect(panels[3].y + 1, xs, 1, xe - xs),
                        target_id=f"3:{tab_key}",
                        meta={"panel_id": 3, "tab_key": tab_key, "label": vis},
                    )
                )
        if 5 in panels and panels[5].h >= 3:
            for tab_key, vis, xs, xe in compute_tab_spans(5, panels[5], p5_tabs):
                tab_hitboxes.append(
                    Hitbox(
                        kind="tab",
                        rect=Rect(panels[5].y + 1, xs, 1, xe - xs),
                        target_id=f"5:{tab_key}",
                        meta={"panel_id": 5, "tab_key": tab_key, "label": vis},
                    )
                )

        footer_hitboxes: list[Hitbox] = []
        fx = 1
        fy = max_y - 1
        for action_id, display_key, label in chips:
            chip_txt = f"[{display_key}]{label}"
            chip_w = display_width(chip_txt)
            if fx + chip_w >= max_x - 1:
                continue
            footer_hitboxes.append(
                Hitbox(
                    kind="footer_chip",
                    rect=Rect(fy, fx, 1, chip_w),
                    target_id=action_id,
                    meta={"key": display_key, "label": label},
                )
            )
            fx += chip_w + 2

        modal_rect: Rect | None = None
        modal_hitboxes: list[Hitbox] = []
        if modal is not None:
            modal_rect, modal_hitboxes = _compute_modal_geometry(
                max_y, max_x, modal, help_line_count
            )

        return LayoutSnapshot(
            max_y=max_y,
            max_x=max_x,
            too_small=False,
            screen_mode=screen_mode,
            header=header,
            footer=footer,
            panels=panels,
            panel_list_bodies=panel_list_bodies,
            tab_hitboxes=tab_hitboxes,
            footer_hitboxes=footer_hitboxes,
            modal_rect=modal_rect,
            modal_hitboxes=modal_hitboxes,
        )
