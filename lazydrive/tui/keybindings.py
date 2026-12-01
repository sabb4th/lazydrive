"""Registro declarativo de atalhos, barra contextual inferior e ajuda rolável."""

from __future__ import annotations

import curses
from dataclasses import dataclass


@dataclass(frozen=True)
class Binding:
    action_id: str
    keys: tuple[int | str, ...]
    display_key: str
    label: str
    description: str
    contexts: tuple[str, ...]  # ("global",) ou contextos específicos
    footer_priority: int = 100  # 0 = oculto do rodapé; menor = mais à esquerda
    category: str = "actions"  # "nav" | "actions" | "context"
    global_menu: bool = False


def _matches_key(ch: int | str, target: int | str) -> bool:
    if isinstance(target, str):
        if len(target) == 1:
            return ch == target or ch == ord(target)
        return ch == target
    return ch == target


class BindingRegistry:
    """Fonte única de verdade para atalhos, chips do rodapé e modal '?'."""

    def __init__(self, bindings: list[Binding]) -> None:
        self._bindings = list(bindings)

    @property
    def bindings(self) -> list[Binding]:
        return list(self._bindings)

    def _scope_rank(self, binding: Binding, context_id: str) -> int | None:
        if context_id in binding.contexts:
            return 0
        prefix = context_id.split(".", 1)[0] if "." in context_id else context_id
        if prefix != context_id and prefix in binding.contexts:
            return 1
        if "global" in binding.contexts:
            return 2
        return None

    def match(self, ch: int | str, context_id: str) -> Binding | None:
        candidates: list[tuple[int, Binding]] = []
        for b in self._bindings:
            rank = self._scope_rank(b, context_id)
            if rank is None:
                continue
            if any(_matches_key(ch, k) for k in b.keys):
                candidates.append((rank, b))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0])
        return candidates[0][1]

    def footer_bindings(self, context_id: str) -> list[Binding]:
        visible = [
            b
            for b in self._bindings
            if b.footer_priority > 0
            and (
                self._scope_rank(b, context_id) in (0, 1)
                or b.contexts == ("global",)
            )
            and self.match(b.keys[0], context_id) == b
        ]
        return sorted(visible, key=lambda b: b.footer_priority)

    def menu_bindings(self, context_id: str) -> list[Binding]:
        contextual = [b for b in self._bindings if self._scope_rank(b, context_id) in (0, 1)]
        contextual.sort(key=lambda b: self._scope_rank(b, context_id))
        return contextual + [b for b in self._bindings if b.global_menu]

    def footer_chips(self, context_id: str) -> list[tuple[str, str, str]]:
        return [
            (b.action_id, b.display_key, b.label)
            for b in self.footer_bindings(context_id)
        ]

    def help_lines(self, context_id: str) -> list[tuple[str, str]]:
        """Retorna linhas [(texto, tipo)] onde tipo é 'header' ou 'item'."""
        lines: list[tuple[str, str]] = []

        ctx_specific = [
            b for b in self._bindings if self._scope_rank(b, context_id) in (0, 1)
        ]
        if ctx_specific:
            lines.append(("Contexto Atual", "header"))
            for b in ctx_specific:
                lines.append((f"  {b.display_key:<12} {b.description}", "item"))
            lines.append(("", "item"))

        nav_bindings = [
            b
            for b in self._bindings
            if "global" in b.contexts
            and b.category == "nav"
            and self._scope_rank(b, context_id) == 2
            and self.match(b.keys[0], context_id) == b
        ]
        if nav_bindings:
            lines.append(("Navegação & Visualização", "header"))
            for b in nav_bindings:
                lines.append((f"  {b.display_key:<12} {b.description}", "item"))
            lines.append(("", "item"))

        global_actions = [
            b
            for b in self._bindings
            if "global" in b.contexts
            and b.category != "nav"
            and self._scope_rank(b, context_id) == 2
            and self.match(b.keys[0], context_id) == b
        ]
        if global_actions:
            lines.append(("Ações Globais", "header"))
            for b in global_actions:
                lines.append((f"  {b.display_key:<12} {b.description}", "item"))

        return lines


def build_default_registry() -> BindingRegistry:
    bindings: list[Binding] = [
        # Navegação global e layout
        Binding(
            action_id="panel_1",
            keys=("1",),
            display_key="1",
            label="Status",
            description="Ir para o painel [1] Status",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="panel_2",
            keys=("2",),
            display_key="2",
            label="Backups",
            description="Ir para o painel [2] Backups",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="panel_3",
            keys=("3",),
            display_key="3",
            label="Cofre",
            description="Ir para o painel [3] Cofre & Regras",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="panel_4",
            keys=("4",),
            display_key="4",
            label="Agenda",
            description="Ir para o painel [4] Agenda & Histórico",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="panel_5",
            keys=("5",),
            display_key="5",
            label="Detalhes",
            description="Ir para o painel [5] Main View",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="next_panel",
            keys=(9, "\t"),
            display_key="Tab",
            label="Painéis",
            description="Avançar foco para o próximo painel",
            contexts=("global",),
            footer_priority=18,
            category="nav",
        ),
        Binding(
            action_id="prev_panel",
            keys=(curses.KEY_BTAB,),
            display_key="Shift+Tab",
            label="Ant.",
            description="Voltar foco para o painel anterior",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="move_down",
            keys=("j", curses.KEY_DOWN),
            display_key="j/↓",
            label="Descer",
            description="Mover seleção ou rolar para baixo",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="move_up",
            keys=("k", curses.KEY_UP),
            display_key="k/↑",
            label="Subir",
            description="Mover seleção ou rolar para cima",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="move_top",
            keys=("g",),
            display_key="g",
            label="Topo",
            description="Ir para o início da lista ou dos logs",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="move_bottom",
            keys=("G",),
            display_key="G",
            label="Fim",
            description="Ir para o fim da lista / seguir logs",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="page_up",
            keys=(curses.KEY_PPAGE,),
            display_key="PgUp",
            label="Pág-",
            description="Rolar página para cima",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="page_down",
            keys=(curses.KEY_NPAGE,),
            display_key="PgDn",
            label="Pág+",
            description="Rolar página para baixo",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="prev_tab",
            keys=("[",),
            display_key="[",
            label="Aba anterior",
            description="Ir para a aba anterior deste painel",
            contexts=("vault", "main"),
            footer_priority=0,
            category="context",
        ),
        Binding(
            action_id="next_tab",
            keys=("]",),
            display_key="]",
            label="Próxima aba",
            description="Ir para a próxima aba deste painel",
            contexts=("vault", "main"),
            footer_priority=0,
            category="context",
        ),
        Binding(
            action_id="prev_tab_global",
            keys=("[",),
            display_key="[",
            label="Abas",
            description="Alternar sub-abas nos painéis [3] e [5]",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="next_tab_global",
            keys=("]",),
            display_key="]",
            label="Aba+",
            description="Próxima sub-aba",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="screen_mode_next",
            keys=("+", "="),
            display_key="+",
            label="Tela",
            description="Alternar o modo de tela",
            contexts=("global",),
            footer_priority=0,
            category="nav",
            global_menu=True,
        ),
        Binding(
            action_id="screen_mode_prev",
            keys=("_", "-"),
            display_key="_",
            label="Tela-",
            description="Alternar modo de tela para trás",
            contexts=("global",),
            footer_priority=0,
            category="nav",
        ),
        Binding(
            action_id="toggle_mouse",
            keys=("~",),
            display_key="~",
            label="Mouse",
            description="Ativar/desativar captura de mouse",
            contexts=("global",),
            footer_priority=0,
            category="nav",
            global_menu=True,
        ),
        # Contexto [1] Status & Mount
        Binding(
            action_id="mount",
            keys=("m",),
            display_key="m",
            label="Montar",
            description="Montar Google Drive via FUSE",
            contexts=("status", "global"),
            footer_priority=20,
            category="actions",
        ),
        Binding(
            action_id="umount",
            keys=("u",),
            display_key="u",
            label="Desmontar",
            description="Desmontar Google Drive",
            contexts=("status", "global"),
            footer_priority=22,
            category="actions",
        ),
        Binding(
            action_id="open_strata",
            keys=("o",),
            display_key="o",
            label="Strata",
            description="Abrir no Strata",
            contexts=("status", "vault.drive", "global"),
            footer_priority=24,
            category="actions",
        ),
        Binding(
            action_id="toggle_automount",
            keys=("t",),
            display_key="t",
            label="Montagem automática",
            description="Ativar ou desativar montagem no login",
            contexts=("status", "global"),
            footer_priority=26,
            category="actions",
        ),
        Binding(
            action_id="auth",
            keys=("c",),
            display_key="c",
            label="Conectar Drive",
            description="Conectar ou autenticar novamente o Google Drive",
            contexts=("status", "global"),
            footer_priority=28,
            category="actions",
        ),
        # Contexto [2] Backups
        Binding(
            action_id="backup_selected",
            keys=("b",),
            display_key="b",
            label="Fazer backup",
            description="Executar backup da pasta selecionada",
            contexts=("backups", "global"),
            footer_priority=20,
            category="actions",
        ),
        Binding(
            action_id="backup_dry_run",
            keys=("D",),
            display_key="D",
            label="Simular",
            description="Simular backup da pasta selecionada",
            contexts=("backups", "global"),
            footer_priority=22,
            category="actions",
        ),
        Binding(
            action_id="add_folder",
            keys=("a",),
            display_key="a",
            label="Adicionar pasta",
            description="Adicionar pasta local à lista de backup",
            contexts=("backups", "global"),
            footer_priority=19,
            category="actions",
        ),
        Binding(
            action_id="remove_folder",
            keys=("d",),
            display_key="d",
            label="Remover",
            description="Remover pasta selecionada da lista de backup",
            contexts=("backups", "global"),
            footer_priority=26,
            category="actions",
        ),
        Binding(
            action_id="toggle_mode",
            keys=("M",),
            display_key="M",
            label="Modo",
            description="Alternar modo de backup (cópia ou espelho)",
            contexts=("backups", "global"),
            footer_priority=28,
            category="actions",
        ),
        Binding(
            action_id="toggle_folder_enabled",
            keys=("e",),
            display_key="e",
            label="Ativar/desativar",
            description="Ativar ou desativar a pasta nos backups programados e em lote",
            contexts=("backups",),
            footer_priority=24,
            category="actions",
        ),
        Binding(
            action_id="open_folder_schedule",
            keys=("s",),
            display_key="s",
            label="Agenda da pasta",
            description="Definir a agenda da pasta selecionada ou herdar a agenda global",
            contexts=("backups",),
            footer_priority=30,
            category="actions",
        ),
        Binding(
            action_id="quick_backup",
            keys=("B",),
            display_key="B",
            label="Backup avulso",
            description="Executar backup imediato de qualquer pasta",
            contexts=("backups", "global"),
            footer_priority=0,
            category="actions",
        ),
        Binding(
            action_id="inspect_selected",
            keys=("\n", "\r", 10, 13, curses.KEY_ENTER),
            display_key="Enter",
            label="Detalhes",
            description="Ver detalhes do item selecionado",
            contexts=("backups", "schedule"),
            footer_priority=0,
            category="context",
        ),
        # Contexto [3] Cofre & Regras
        Binding(
            action_id="rule_edit", keys=("e", "\n", "\r", 10, 13, curses.KEY_ENTER),
            display_key="Enter", label="Editar", description="Editar a regra selecionada",
            contexts=("vault.rules",), footer_priority=20,
        ),
        Binding(
            action_id="exclude_add", keys=("a",), display_key="a", label="Nova exclusão",
            description="Adicionar padrão de exclusão global aos backups",
            contexts=("vault.rules",), footer_priority=21,
        ),
        Binding(
            action_id="exclude_remove", keys=("d",), display_key="d", label="Remover exclusão",
            description="Remover padrão de exclusão global selecionado",
            contexts=("vault.rules",), footer_priority=22,
        ),
        Binding(
            action_id="snapshot_restore", keys=("v",), display_key="v", label="Restaurar",
            description="Simular a restauração antes de copiar o snapshot para uma pasta local",
            contexts=("vault.snapshots",), footer_priority=21,
        ),
        Binding(
            action_id="snapshot_delete", keys=(curses.KEY_DC,), display_key="Del", label="Apagar snapshot",
            description="Apagar o snapshot selecionado do Google Drive após confirmação",
            contexts=("vault.snapshots",), footer_priority=22,
        ),
        Binding(
            action_id="snapshot_prune", keys=("p",), display_key="p", label="Limpar antigos",
            description="Limpar snapshots antigos de acordo com a política de retenção",
            contexts=("vault.snapshots",), footer_priority=23,
        ),
        Binding(
            action_id="inspect_snapshot",
            keys=("\n", "\r", 10, 13, curses.KEY_ENTER),
            display_key="Enter",
            label="Inspecionar",
            description="Listar conteúdo do snapshot em [5] Detalhes",
            contexts=("vault.snapshots",),
            footer_priority=20,
            category="context",
        ),
        Binding(
            action_id="remote_enter",
            keys=("\n", "\r", 10, 13, curses.KEY_ENTER, curses.KEY_RIGHT),
            display_key="Enter/→",
            label="Abrir",
            description="Entrar na pasta selecionada do Drive",
            contexts=("vault.drive",),
            footer_priority=20,
            category="context",
        ),
        Binding(
            action_id="remote_up",
            keys=(curses.KEY_BACKSPACE, 127, 8, "\b", "\x7f", curses.KEY_LEFT),
            display_key="Bksp/←",
            label="Voltar",
            description="Subir um nível no Google Drive",
            contexts=("vault.drive",),
            footer_priority=22,
            category="context",
        ),
        # Contexto [4] Agenda & Histórico
        Binding(
            action_id="open_schedule",
            keys=("s",),
            display_key="s",
            label="Agendar",
            description="Alterar agendamento global de backups (systemd)",
            contexts=("schedule", "global"),
            footer_priority=30,
            category="actions",
        ),
        Binding(
            action_id="run_all",
            keys=("r",),
            display_key="r",
            label="Executar todos",
            description="Executar todos os backups cadastrados",
            contexts=("schedule", "backups", "global"),
            footer_priority=32,
            category="actions",
        ),
        # Contexto [5] Main View
        Binding(
            action_id="follow_logs",
            keys=("G",),
            display_key="G",
            label="Seguir",
            description="Ir para o final dos logs e seguir saída",
            contexts=("main.logs",),
            footer_priority=20,
            category="context",
        ),
        Binding(
            action_id="clear_commands",
            keys=("C",),
            display_key="C",
            label="Limpar",
            description="Limpar histórico de comandos executados",
            contexts=("main.commands",),
            footer_priority=20,
            category="context",
        ),
        # Ações globais de controle
        Binding(
            action_id="toggle_logs",
            keys=("L",),
            display_key="L",
            label="Logs",
            description="Mostrar ou ocultar os logs ao vivo",
            contexts=("global",),
            footer_priority=0,
            category="actions",
            global_menu=True,
        ),
        Binding(
            action_id="refresh",
            keys=("R",),
            display_key="R",
            label="Atualizar",
            description="Recarregar status local, quota, Drive e snapshots",
            contexts=("global",),
            footer_priority=0,
            category="actions",
            global_menu=True,
        ),
        Binding(
            action_id="cancel_or_menu",
            keys=("x",),
            display_key="x",
            label="Cancelar tarefa",
            description="Cancelar tarefa ativa ou abrir menu de contexto",
            contexts=("global",),
            footer_priority=0,
            category="actions",
        ),
        Binding(
            action_id="open_actions",
            keys=(" ",),
            display_key="Espaço",
            label="Ações",
            description="Abrir o menu de ações do painel ativo",
            contexts=("global",),
            footer_priority=1,
        ),
        Binding(
            action_id="help",
            keys=("?",),
            display_key="?",
            label="Ajuda",
            description="Abrir janela de ajuda com todos os atalhos",
            contexts=("global",),
            footer_priority=10,
            category="actions",
        ),
        Binding(
            action_id="quit",
            keys=("q",),
            display_key="q",
            label="Sair",
            description="Encerrar o lazydrive",
            contexts=("global",),
            footer_priority=15,
            category="actions",
        ),
    ]
    return BindingRegistry(bindings)
