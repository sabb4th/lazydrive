"""Estado de contexto, seleção, rolagem, abas e pilha de modais da TUI."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any

from .keybindings import Binding

SCREEN_MODES = ("normal", "half", "full")


def _search_text(text: str) -> str:
    return "".join(
        char for char in unicodedata.normalize("NFD", text.casefold())
        if not unicodedata.combining(char)
    )


@dataclass
class ModalState:
    kind: str  # "input_add" | "input_quick_backup" | "confirm_remove" | "schedule" | "help" | "context_menu"
    title: str
    prompt: str = ""
    text: str = ""
    cursor: int = 0
    selected: int = 0
    options: list[str] = field(default_factory=list)
    scroll_offset: int = 0
    meta: dict[str, Any] = field(default_factory=dict)
    actions: list[Binding] = field(default_factory=list)
    action_filter: str | None = None

    @property
    def visible_actions(self) -> list[Binding]:
        query = _search_text((self.action_filter or "").strip())
        if not query:
            return self.actions
        return [
            action for action in self.actions
            if query in _search_text(f"{action.label} {action.description} {action.display_key}")
        ]

    @property
    def visible_options(self) -> list[str]:
        if self.kind == "context_menu":
            return [
                action.label if action.action_id == "cancel_or_menu" else action.description
                for action in self.visible_actions
            ]
        return self.options


@dataclass
class Context:
    id: str
    panel_id: int
    title: str
    scroll_offset: int = 0
    viewport_height: int = 1

    def clamp_scroll(self, total_lines: int) -> None:
        vh = max(1, self.viewport_height)
        max_scroll = max(0, total_lines - vh)
        self.scroll_offset = max(0, min(self.scroll_offset, max_scroll))

    def scroll_by(self, delta: int, total_lines: int) -> int:
        self.scroll_offset += delta
        self.clamp_scroll(total_lines)
        return self.scroll_offset


@dataclass
class ListContext(Context):
    selected_idx: int = 0
    filter_text: str = ""

    def clamp(self, item_count: int) -> None:
        if item_count <= 0:
            self.selected_idx = 0
            self.scroll_offset = 0
            return
        self.selected_idx = max(0, min(self.selected_idx, item_count - 1))
        vh = max(1, self.viewport_height)
        if self.selected_idx < self.scroll_offset:
            self.scroll_offset = self.selected_idx
        elif self.selected_idx >= self.scroll_offset + vh:
            self.scroll_offset = self.selected_idx - vh + 1
        max_scroll = max(0, item_count - vh)
        self.scroll_offset = max(0, min(self.scroll_offset, max_scroll))

    def move_selection(self, delta: int, item_count: int) -> int:
        if item_count <= 0:
            self.selected_idx = 0
            self.scroll_offset = 0
            return 0
        self.selected_idx += delta
        self.clamp(item_count)
        return self.selected_idx

    def select_index(self, index: int, item_count: int) -> int:
        self.selected_idx = index
        self.clamp(item_count)
        return self.selected_idx

    def scroll_wheel(self, delta: int, item_count: int) -> int:
        """Rola o viewport por delta sem perder a posição na próxima renderização."""
        if item_count <= 0:
            self.selected_idx = 0
            self.scroll_offset = 0
            return 0
        vh = max(1, self.viewport_height)
        max_scroll = max(0, item_count - vh)
        self.scroll_offset = max(0, min(self.scroll_offset + delta, max_scroll))
        vis_hi = min(item_count - 1, self.scroll_offset + vh - 1)
        self.selected_idx = max(self.scroll_offset, min(self.selected_idx, vis_hi))
        return self.scroll_offset


@dataclass
class TabSpec:
    key: str
    label: str
    ctx: ListContext


@dataclass
class TabbedContext(Context):
    tabs: list[TabSpec] = field(default_factory=list)
    active_tab_idx: int = 0

    @property
    def active_tab(self) -> TabSpec:
        if not self.tabs:
            raise ValueError(f"TabbedContext '{self.id}' sem abas registradas.")
        idx = max(0, min(self.active_tab_idx, len(self.tabs) - 1))
        self.active_tab_idx = idx
        return self.tabs[idx]

    @property
    def active_tab_key(self) -> str:
        return self.active_tab.key

    def tab_by_key(self, key: str) -> TabSpec | None:
        for tab in self.tabs:
            if tab.key == key:
                return tab
        return None

    def select_tab(self, index_or_key: int | str) -> TabSpec:
        if isinstance(index_or_key, int):
            if self.tabs:
                self.active_tab_idx = max(0, min(index_or_key, len(self.tabs) - 1))
            return self.active_tab
        for idx, tab in enumerate(self.tabs):
            if tab.key == index_or_key:
                self.active_tab_idx = idx
                return tab
        return self.active_tab

    def cycle_tab(self, delta: int) -> TabSpec:
        if not self.tabs:
            return self.active_tab
        self.active_tab_idx = (self.active_tab_idx + delta) % len(self.tabs)
        return self.active_tab


class ContextManager:
    """Gerenciador central de foco, abas, scroll, modo de tela e pilha de modais."""

    def __init__(self) -> None:
        self.contexts: dict[int, Context] = {
            1: Context(id="status", panel_id=1, title="[1] Status & Mount"),
            2: ListContext(id="backups", panel_id=2, title="[2] Backups"),
            3: TabbedContext(
                id="vault",
                panel_id=3,
                title="[3] Cofre & Regras",
                tabs=[
                    TabSpec(
                        key="snapshots",
                        label="Snapshots",
                        ctx=ListContext(id="vault.snapshots", panel_id=3, title="Snapshots"),
                    ),
                    TabSpec(
                        key="rules",
                        label="Regras",
                        ctx=ListContext(id="vault.rules", panel_id=3, title="Regras"),
                    ),
                    TabSpec(
                        key="drive",
                        label="Drive",
                        ctx=ListContext(id="vault.drive", panel_id=3, title="Drive"),
                    ),
                ],
                active_tab_idx=0,
            ),
            4: ListContext(id="schedule", panel_id=4, title="[4] Agenda & Histórico"),
            5: TabbedContext(
                id="main",
                panel_id=5,
                title="[5] Main View",
                tabs=[
                    TabSpec(
                        key="details",
                        label="Detalhes",
                        ctx=ListContext(id="main.details", panel_id=5, title="Detalhes"),
                    ),
                    TabSpec(
                        key="logs",
                        label="Logs",
                        ctx=ListContext(id="main.logs", panel_id=5, title="Logs"),
                    ),
                    TabSpec(
                        key="commands",
                        label="Comandos",
                        ctx=ListContext(id="main.commands", panel_id=5, title="Comandos"),
                    ),
                ],
                active_tab_idx=0,
            ),
        }
        self.active_panel: int = 1
        self.last_left_panel: int = 1
        self.modal_stack: list[ModalState] = []
        self.screen_mode: str = "normal"

    def panel(self, panel_id: int) -> Context:
        return self.contexts[panel_id]

    @property
    def status_ctx(self) -> Context:
        return self.contexts[1]

    @property
    def backups_ctx(self) -> ListContext:
        ctx = self.contexts[2]
        assert isinstance(ctx, ListContext)
        return ctx

    @property
    def panel3(self) -> TabbedContext:
        ctx = self.contexts[3]
        assert isinstance(ctx, TabbedContext)
        return ctx

    @property
    def snapshots_ctx(self) -> ListContext:
        tab = self.panel3.tab_by_key("snapshots")
        assert tab is not None
        return tab.ctx

    @property
    def rules_ctx(self) -> ListContext:
        tab = self.panel3.tab_by_key("rules")
        assert tab is not None
        return tab.ctx

    @property
    def drive_ctx(self) -> ListContext:
        tab = self.panel3.tab_by_key("drive")
        assert tab is not None
        return tab.ctx

    @property
    def schedule_ctx(self) -> ListContext:
        ctx = self.contexts[4]
        assert isinstance(ctx, ListContext)
        return ctx

    @property
    def panel5(self) -> TabbedContext:
        ctx = self.contexts[5]
        assert isinstance(ctx, TabbedContext)
        return ctx

    @property
    def details_ctx(self) -> ListContext:
        tab = self.panel5.tab_by_key("details")
        assert tab is not None
        return tab.ctx

    @property
    def logs_ctx(self) -> ListContext:
        tab = self.panel5.tab_by_key("logs")
        assert tab is not None
        return tab.ctx

    @property
    def commands_ctx(self) -> ListContext:
        tab = self.panel5.tab_by_key("commands")
        assert tab is not None
        return tab.ctx

    def focus(self, panel_id: int) -> int:
        clamped = max(1, min(5, int(panel_id)))
        self.active_panel = clamped
        if 1 <= clamped <= 4:
            self.last_left_panel = clamped
        return self.active_panel

    def cycle_panel(self, delta: int) -> int:
        next_id = ((self.active_panel - 1 + delta) % 5) + 1
        return self.focus(next_id)

    def active_context(self) -> Context:
        ctx = self.contexts[self.active_panel]
        if isinstance(ctx, TabbedContext):
            return ctx.active_tab.ctx
        return ctx

    def active_context_id(self) -> str:
        return self.active_context().id

    def current_modal(self) -> ModalState | None:
        return self.modal_stack[-1] if self.modal_stack else None

    def push_modal(self, modal: ModalState) -> None:
        self.modal_stack.append(modal)

    def pop_modal(self) -> ModalState | None:
        return self.modal_stack.pop() if self.modal_stack else None

    def set_modal(self, modal: ModalState | None) -> None:
        self.modal_stack.clear()
        if modal is not None:
            self.modal_stack.append(modal)

    def cycle_screen_mode(self, delta: int) -> str:
        try:
            idx = SCREEN_MODES.index(self.screen_mode)
        except ValueError:
            idx = 0
        self.screen_mode = SCREEN_MODES[(idx + delta) % len(SCREEN_MODES)]
        return self.screen_mode
