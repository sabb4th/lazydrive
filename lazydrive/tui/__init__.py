"""Pacote TUI modular (inspirado no lazygit) para o lazydrive."""

from __future__ import annotations

from .app import TuiApp, TuiSnapshot, run_tui
from .context import (
    Context,
    ContextManager,
    ListContext,
    ModalState,
    TabbedContext,
    TabSpec,
)
from .controllers import _autocomplete_path
from .keybindings import Binding, BindingRegistry, build_default_registry
from .layout import Hitbox, LayoutManager, LayoutSnapshot, Rect, compute_tab_spans
from .mouse import MouseDispatcher, MouseEvent, configure_mouse
from .rendering import (
    CP_ACTIVE,
    CP_BORDER,
    CP_ERR,
    CP_HEADER,
    CP_MUTED,
    CP_OK,
    CP_SELECTED,
    CP_WARN,
    SPINNER_FRAMES,
    _cp,
    _init_colors,
    draw_box,
    safe_addstr,
)

__all__ = [
    "Binding",
    "BindingRegistry",
    "CP_ACTIVE",
    "CP_BORDER",
    "CP_ERR",
    "CP_HEADER",
    "CP_MUTED",
    "CP_OK",
    "CP_SELECTED",
    "CP_WARN",
    "Context",
    "ContextManager",
    "Hitbox",
    "LayoutManager",
    "LayoutSnapshot",
    "ListContext",
    "ModalState",
    "MouseDispatcher",
    "MouseEvent",
    "Rect",
    "SPINNER_FRAMES",
    "TabSpec",
    "TabbedContext",
    "TuiApp",
    "TuiSnapshot",
    "_autocomplete_path",
    "_cp",
    "_init_colors",
    "build_default_registry",
    "compute_tab_spans",
    "configure_mouse",
    "draw_box",
    "run_tui",
    "safe_addstr",
]
