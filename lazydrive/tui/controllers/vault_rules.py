"""Controlador do painel [3] Cofre & Regras (Snapshots | Regras | Drive)."""

from __future__ import annotations

import curses
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ... import backup as backup_mod
from ... import rclone as rclone_mod
from ... import strata
from ...config import load_config, save_config
from ..context import ModalState
from ..layout import Rect, clip_to_width, display_width
from ..rendering import (
    CP_MUTED,
    CP_OK,
    CP_WARN,
    _cp,
    draw_scrollbar,
    draw_tabbed_box,
    pad_to_width,
    row_style,
    safe_addstr,
)

if TYPE_CHECKING:
    from ..app import TuiApp


@dataclass(frozen=True)
class RuleEntry:
    key: str
    category: str
    label: str
    value: str
    description: str
    hint: str


class VaultRulesController:
    def _rule_entries(self, app: TuiApp) -> list[RuleEntry]:
        cfg = app.config
        entries: list[RuleEntry] = [
            RuleEntry(
                key="bwlimit",
                category="Banda",
                label=f"bwlimit: {cfg.bwlimit or 'off'} (Banda backup)",
                value=cfg.bwlimit or "off",
                description="Limite de taxa do rclone durante backups (--bwlimit).",
                hint="Ex.: '5M', 'off', ou timetable '08:00,2M 22:00,off'.",
            ),
            RuleEntry(
                key="bwlimit_file",
                category="Banda",
                label=f"bwlimit_file: {cfg.bwlimit_file or '-'} (Timetable)",
                value=cfg.bwlimit_file or "-",
                description="Caminho opcional passado ao rclone via --bwlimit-file.",
                hint="Informe o caminho do arquivo ou deixe em branco para desativar.",
            ),
            RuleEntry(
                key="mount_bwlimit",
                category="Banda",
                label=f"mount_bwlimit: {cfg.mount_bwlimit or 'off'} (Mount)",
                value=cfg.mount_bwlimit or "off",
                description="Limite de banda aplicado ao mount FUSE.",
                hint="Ex.: '10M' ou 'off'.",
            ),
            RuleEntry(
                key="retention_days",
                category="Retenção",
                label=f"retention_days: {cfg.retention_days}d (Dias)",
                value=str(cfg.retention_days),
                description="Idade máxima em dias de snapshots em _historico/ (0 = desativado).",
                hint="Informe o número de dias. Use 0 para desativar.",
            ),
            RuleEntry(
                key="retention_max_snapshots",
                category="Retenção",
                label=f"retention_max_snapshots: {cfg.retention_max_snapshots} (Máx)",
                value=str(cfg.retention_max_snapshots),
                description="Quantidade máxima de snapshots mantidos em _historico/ (0 = ilimitado).",
                hint="Informe o número máximo de snapshots. Use 0 para desativar.",
            ),
            RuleEntry(
                key="auto_prune",
                category="Retenção",
                label=f"auto_prune: {'on' if cfg.auto_prune else 'off'} (Auto-prune)",
                value="on" if cfg.auto_prune else "off",
                description="Executa limpeza automática de _historico/ após backups bem-sucedidos.",
                hint="Use on para ativar ou off para desativar.",
            ),
            RuleEntry(
                key="local_history_limit",
                category="Retenção",
                label=f"local_history_limit: {cfg.local_history_limit} (Hist.)",
                value=str(cfg.local_history_limit),
                description="Número máximo de execuções mantidas em state.json.",
                hint="Faixa válida: 1 a 10000.",
            ),
            RuleEntry(
                key="transfers",
                category="Banda",
                label=f"transfers: {cfg.transfers} (Transferências)",
                value=str(cfg.transfers),
                description="Número de transferências simultâneas do rclone (--transfers).",
                hint="Faixa válida: 1 a 32.",
            ),
            RuleEntry(
                key="checkers",
                category="Banda",
                label=f"checkers: {cfg.checkers} (Verificadores)",
                value=str(cfg.checkers),
                description="Número de checkers simultâneos do rclone (--checkers).",
                hint="Faixa válida: 1 a 64.",
            ),
            RuleEntry(
                key="drive_chunk_size",
                category="Banda",
                label=f"drive_chunk_size: {cfg.drive_chunk_size} (Chunk)",
                value=cfg.drive_chunk_size,
                description="Tamanho de chunk para upload no Google Drive (--drive-chunk-size).",
                hint=f"Pacer: min_sleep={cfg.drive_pacer_min_sleep}, burst={cfg.drive_pacer_burst}.",
            ),
            RuleEntry(
                key="excludes_summary",
                category="Exclusões",
                label=f"excludes: {len(cfg.excludes)} globais (Exclusões)",
                value=f"{len(cfg.excludes)} padrão(ões)",
                description="Padrões globais aplicados a todos os backups.",
                hint="Abra Ações para adicionar um padrão ou remover um padrão selecionado.",
            ),
        ]
        for pat in cfg.excludes:
            entries.append(
                RuleEntry(
                    key=f"exclude:{pat}",
                    category="Exclusão Global",
                    label=f"  • {pat}",
                    value=pat,
                    description="Padrão de exclusão global enviado ao rclone via --exclude.",
                    hint="Abra Ações para remover este padrão.",
                )
            )
        for b_entry in cfg.backups:
            if b_entry.excludes:
                entries.append(
                    RuleEntry(
                        key=f"folder_excludes:{b_entry.name}",
                        category="Exclusão Pasta",
                        label=f"Pasta '{b_entry.name}' ({len(b_entry.excludes)} excl.)",
                        value=", ".join(b_entry.excludes),
                        description=f"Exclusões específicas da pasta '{b_entry.name}'.",
                        hint="Mescladas com exclusões globais durante o backup.",
                    )
                )
        return entries

    def selected_rule(self, app: TuiApp) -> RuleEntry:
        entries = self._rule_entries(app)
        ctx = app.context_mgr.rules_ctx
        ctx.clamp(len(entries))
        return entries[ctx.selected_idx]

    def rule_is_editable(self, rule: RuleEntry) -> bool:
        return rule.category in ("Banda", "Retenção") and rule.key != "drive_chunk_size"

    def edit_rule(self, app: TuiApp) -> None:
        rule = self.selected_rule(app)
        if not self.rule_is_editable(rule):
            app.context_mgr.panel5.select_tab("details")
            return

        def save(value: str) -> None:
            cfg = load_config()
            if rule.key in ("transfers", "checkers"):
                limit = 32 if rule.key == "transfers" else 64
                if not value.isdecimal() or not 1 <= int(value) <= limit:
                    raise ValueError(f"Informe um inteiro de 1 a {limit}.")
                setattr(cfg, rule.key, int(value))
                save_config(cfg)
            elif rule.key == "auto_prune":
                if value.lower() not in ("on", "off"):
                    raise ValueError("Use on para ativar ou off para desativar.")
                backup_mod.update_backup_config(cfg, auto_prune=value.lower() == "on")
            else:
                backup_mod.update_backup_config(cfg, **{rule.key: value})
            app.events.put(("reload_cfg", None))
            app.toast = f"Regra atualizada: {rule.key}"

        current = "" if rule.key == "bwlimit_file" and rule.value == "-" else rule.value
        app.modal = ModalState(
            kind="input_action", title=f"Editar {rule.key}", prompt=rule.hint,
            text=current, cursor=len(current), meta={"submit": save},
        )

    def add_exclusion(self, app: TuiApp) -> None:
        def save(pattern: str) -> None:
            _, app.toast = backup_mod.add_exclude(load_config(), pattern)
            app.events.put(("reload_cfg", None))

        app.modal = ModalState(
            kind="input_action", title="Nova exclusão global",
            prompt="Padrão usado pelo rclone (ex.: *.iso ou pasta/**)", meta={"submit": save},
        )

    def remove_exclusion(self, app: TuiApp) -> None:
        rule = self.selected_rule(app)
        if not rule.key.startswith("exclude:"):
            app.toast = "Selecione um padrão de exclusão global."
            return

        def remove() -> None:
            _, app.toast = backup_mod.remove_exclude(load_config(), rule.value)
            app.events.put(("reload_cfg", None))

        app.modal = ModalState(
            kind="confirm_action", title="Remover exclusão",
            prompt=f"Remover o padrão global {rule.value}?", meta={"submit": remove},
        )

    def selected_snapshot(self, app: TuiApp) -> dict[str, Any] | None:
        snapshots = app.snapshot.snapshots
        if not snapshots:
            return None
        ctx = app.context_mgr.snapshots_ctx
        ctx.clamp(len(snapshots))
        return snapshots[ctx.selected_idx]

    def restore_snapshot(self, app: TuiApp) -> None:
        snapshot = self.selected_snapshot(app)
        if not snapshot:
            app.toast = "Selecione um snapshot para restaurar."
            return
        cfg = app.config
        remote_path = snapshot["remote_path"]
        stamp = snapshot["stamp"]

        def simulate(destination: str) -> None:
            if not destination:
                raise ValueError("Informe uma pasta de destino.")

            def restore() -> None:
                def run(_cancel: Any) -> None:
                    _, message = rclone_mod.restore_remote_path(
                        cfg, remote_path, destination, runner=app.runner,
                    )
                    app.events.put(("log", message))
                    app.events.put(("toast", message))

                app._start_worker("Restaurando snapshot", run)

            def preview(_cancel: Any) -> None:
                ok, message = rclone_mod.restore_remote_path(
                    cfg, remote_path, destination, dry_run=True, runner=app.runner,
                )
                app.events.put(("log", message))
                app.events.put(("toast", message))
                if ok:
                    app.events.put(("open_modal", ModalState(
                        kind="confirm_action", title=f"Restaurar snapshot {stamp}",
                        prompt=f"Simulação concluída. Copiar para {destination}?",
                        meta={"submit": restore},
                    )))

            app._start_worker("Simulando restauração", preview)

        app.modal = ModalState(
            kind="input_action", title=f"Restaurar snapshot {stamp}",
            prompt="Informe a pasta de destino para simular a restauração.",
            text="~/", cursor=2, meta={"submit": simulate, "complete_path": True},
        )

    def purge_snapshots(self, app: TuiApp, selected_only: bool) -> None:
        cfg = app.config
        if selected_only:
            snapshot = self.selected_snapshot(app)
            if not snapshot:
                app.toast = "Selecione um snapshot para apagar."
                return
            stamp = snapshot["stamp"]
            title = "Apagar snapshot"
            prompt = f"Apagar o snapshot {stamp} do Drive?"
        else:
            stamp = None
            title = "Limpar snapshots antigos"
            if not (cfg.retention_days or cfg.retention_max_snapshots):
                app.toast = "Configure a retenção na aba Regras antes de limpar."
                return
            days = f"{cfg.retention_days} dias" if cfg.retention_days else "sem limite de idade"
            count = (f"até {cfg.retention_max_snapshots} snapshots"
                     if cfg.retention_max_snapshots else "sem limite de quantidade")
            prompt = f"Aplicar retenção de {days}, {count}?"

        def confirm() -> None:
            def run(_cancel: Any) -> None:
                if stamp is None:
                    message = backup_mod.prune_backups(cfg, runner=app.runner)["summary"]
                else:
                    _, message = rclone_mod.purge_historico_snapshot(cfg, stamp, runner=app.runner)
                app.events.put(("log", message))
                app.events.put(("toast", message))
                app.events.put(("reload_snapshots", None))

            app._start_worker(title, run)

        app.modal = ModalState(
            kind="confirm_action", title=title, prompt=prompt, meta={"submit": confirm},
        )

    def item_count(self, app: TuiApp) -> int:
        tab_key = app.context_mgr.panel3.active_tab_key
        if tab_key == "snapshots":
            return len(app.snapshot.snapshots)
        if tab_key == "rules":
            return len(self._rule_entries(app))
        return len(app.snapshot.remote_items)

    def active_list_ctx(self, app: TuiApp):
        return app.context_mgr.panel3.active_tab.ctx

    def render_panel(
        self,
        win: Any,
        rect: Rect,
        list_rect: Rect,
        app: TuiApp,
        active: bool,
    ) -> None:
        panel3 = app.context_mgr.panel3
        tabs = [(t.key, t.label) for t in panel3.tabs]
        tab_key = panel3.active_tab_key
        draw_tabbed_box(win, rect, 3, tabs, tab_key, active, title=panel3.title)

        if rect.h < 4 or rect.w < 6:
            return

        if tab_key == "snapshots":
            self._render_snapshots(win, rect, list_rect, app, active)
        elif tab_key == "rules":
            self._render_rules(win, rect, list_rect, app, active)
        else:
            self._render_drive(win, rect, list_rect, app, active)

    def _render_snapshots(
        self, win: Any, rect: Rect, list_rect: Rect, app: TuiApp, active: bool
    ) -> None:
        inner_h = list_rect.h
        inner_w = max(1, list_rect.w)
        if inner_h <= 0:
            return
        s = app.snapshot
        if s.snapshots_loading and not s.snapshots:
            safe_addstr(
                win,
                list_rect.y,
                list_rect.x,
                clip_to_width("Carregando snapshots...", inner_w),
                _cp(CP_MUTED),
            )
            return
        if s.snapshots_err:
            safe_addstr(
                win,
                list_rect.y,
                list_rect.x,
                clip_to_width(s.snapshots_err, inner_w),
                _cp(CP_WARN),
            )
            return
        if not s.authed and not s.snapshots:
            msg = s.remote_err or "Remote não autenticado (pressione 'c')"
            safe_addstr(
                win,
                list_rect.y,
                list_rect.x,
                clip_to_width(msg, inner_w),
                _cp(CP_WARN),
            )
            return
        if not s.snapshots:
            safe_addstr(
                win,
                list_rect.y,
                list_rect.x,
                clip_to_width("(nenhum snapshot em _historico)", inner_w),
                _cp(CP_MUTED),
            )
            return

        ctx = app.context_mgr.snapshots_ctx
        ctx.viewport_height = inner_h
        ctx.clamp(len(s.snapshots))
        start = ctx.scroll_offset
        for row in range(inner_h):
            idx = start + row
            if idx >= len(s.snapshots):
                break
            snap = s.snapshots[idx]
            stamp = str(snap.get("stamp", ""))
            folder = snap.get("folder") or "todos"
            prefix, attr = row_style(active, idx == ctx.selected_idx)
            line = f"{prefix}{stamp} ({folder})"
            safe_addstr(win, list_rect.y + row, list_rect.x, pad_to_width(line, inner_w), attr)

        draw_scrollbar(win, rect, ctx.scroll_offset, inner_h, len(s.snapshots), active)

    def _render_rules(
        self, win: Any, rect: Rect, list_rect: Rect, app: TuiApp, active: bool
    ) -> None:
        inner_h = list_rect.h
        inner_w = max(1, list_rect.w)
        if inner_h <= 0:
            return
        items = self._rule_entries(app)
        ctx = app.context_mgr.rules_ctx
        ctx.viewport_height = inner_h
        ctx.clamp(len(items))
        start = ctx.scroll_offset
        for row in range(inner_h):
            idx = start + row
            if idx >= len(items):
                break
            item = items[idx]
            prefix, attr = row_style(active, idx == ctx.selected_idx)
            line = f"{prefix}{item.label}"
            safe_addstr(win, list_rect.y + row, list_rect.x, pad_to_width(line, inner_w), attr)

        draw_scrollbar(win, rect, ctx.scroll_offset, inner_h, len(items), active)

    def _render_drive(
        self, win: Any, rect: Rect, list_rect: Rect, app: TuiApp, active: bool
    ) -> None:
        inner_w = max(1, list_rect.w)
        if rect.h >= 5:
            path_label = f"/{app.remote_path}"
            if display_width(f"Pasta: {path_label}") > inner_w:
                path_label = f"…/{app.remote_path.rsplit('/', 1)[-1]}"
            safe_addstr(
                win,
                rect.y + 2,
                rect.x + 2,
                clip_to_width(f"Pasta: {path_label}", inner_w),
                _cp(CP_MUTED) | curses.A_DIM,
            )

        inner_h = list_rect.h
        if inner_h <= 0:
            return

        s = app.snapshot
        if s.remote_loading and not s.remote_items:
            safe_addstr(win, list_rect.y, list_rect.x,
                        clip_to_width("Carregando pasta…", inner_w), _cp(CP_MUTED))
            return
        if s.remote_err:
            safe_addstr(
                win,
                list_rect.y,
                list_rect.x,
                clip_to_width(s.remote_err, inner_w),
                _cp(CP_WARN),
            )
            return
        if not s.remote_items:
            safe_addstr(
                win,
                list_rect.y,
                list_rect.x,
                clip_to_width("(pasta vazia)", inner_w),
                _cp(CP_MUTED),
            )
            return

        ctx = app.context_mgr.drive_ctx
        ctx.viewport_height = inner_h
        ctx.clamp(len(s.remote_items))
        start = ctx.scroll_offset
        for row in range(inner_h):
            idx = start + row
            if idx >= len(s.remote_items):
                break
            item = s.remote_items[idx]
            kind_tag = "[D] " if item.get("IsDir") else "    "
            name = str(item.get("Name", ""))
            prefix, attr = row_style(active, idx == ctx.selected_idx)
            line = f"{prefix}{kind_tag}{name}"
            safe_addstr(win, list_rect.y + row, list_rect.x, pad_to_width(line, inner_w), attr)

        draw_scrollbar(win, rect, ctx.scroll_offset, inner_h, len(s.remote_items), active)

    def detail_lines(self, app: TuiApp, _width: int) -> list[tuple[str, int]]:
        tab_key = app.context_mgr.panel3.active_tab_key
        s = app.snapshot

        if tab_key == "snapshots":
            if not s.snapshots:
                lines: list[tuple[str, int]] = [
                    ("Cofre de Snapshots (_historico)", curses.A_BOLD),
                    (f"Raiz remota : {app.config.remote_name}:{app.config.backup_root}/_historico", 0),
                    (
                        s.snapshots_err
                        or s.remote_err
                        or "Nenhum snapshot listado ainda. Pressione [R] para atualizar.",
                        _cp(CP_MUTED),
                    ),
                ]
                return lines

            ctx = app.context_mgr.snapshots_ctx
            ctx.clamp(len(s.snapshots))
            snap = s.snapshots[ctx.selected_idx]
            stamp = str(snap.get("stamp", "-"))
            lines = [
                (f"Snapshot: {stamp}", curses.A_BOLD),
                (f"Timestamp   : {snap.get('timestamp', '-')}", 0),
                (f"Caminho     : {app.config.remote_name}:{snap.get('remote_path', '-')}", 0),
                (f"Modificado  : {snap.get('mod_time', '-')}", 0),
                ("", 0),
                ("Enter: inspecionar conteúdo | [ / ]: alternar aba | [R]: recarregar", _cp(CP_MUTED)),
            ]
            if s.snapshot_preview_stamp == stamp:
                lines.append(("", 0))
                lines.append((f"Conteúdo de {stamp}:", curses.A_BOLD))
                if s.snapshot_preview_err:
                    lines.append((f"  {s.snapshot_preview_err}", _cp(CP_WARN)))
                elif not s.snapshot_preview_items:
                    lines.append(("  (vazio)", _cp(CP_MUTED)))
                else:
                    for item in s.snapshot_preview_items[:25]:
                        tag = "[D] " if item.get("IsDir") else "    "
                        lines.append((f"  {tag}{item.get('Name', '')}", 0))
            return lines

        if tab_key == "rules":
            rule = self.selected_rule(app)
            lines = [
                (f"Regra ({rule.category})", curses.A_BOLD),
                (f"Valor     : {rule.value}", _cp(CP_OK)),
                (f"Descrição : {rule.description}", 0),
                (f"Formato   : {rule.hint}", _cp(CP_MUTED)),
                ("", 0),
                ("Resumo de Políticas Ativas:", curses.A_BOLD),
                (f"  Banda backup : {app.config.bwlimit or 'off'} | mount: {app.config.mount_bwlimit or 'off'}", 0),
                (f"  Retenção     : {app.config.retention_days}d | máx={app.config.retention_max_snapshots} | auto_prune={'on' if app.config.auto_prune else 'off'}", 0),
                (f"  Exclusões    : {len(app.config.excludes)} globais", 0),
            ]
            return lines

        # Drive tab
        if not s.remote_items:
            return [("Nenhum item carregado.", _cp(CP_MUTED))]
        ctx = app.context_mgr.drive_ctx
        ctx.clamp(len(s.remote_items))
        item = s.remote_items[ctx.selected_idx]
        return [
            (f"Item: {item.get('Name', '')}", curses.A_BOLD),
            (f"Pasta atual : /{app.remote_path}", 0),
            (f"Tipo      : {'Pasta' if item.get('IsDir') else 'Arquivo'}", 0),
            (f"Tamanho   : {rclone_mod.human_bytes(item.get('Size'))}", 0),
            (f"Modificado: {item.get('ModTime', '-')}", 0),
            ("", 0),
            ("Enter/→ abre pasta | Backspace/← sobe nível | [o] Strata", _cp(CP_MUTED)),
        ]

    def enter_selected(self, app: TuiApp) -> None:
        tab_key = app.context_mgr.panel3.active_tab_key
        if tab_key == "drive":
            items = app.snapshot.remote_items
            if not items:
                return
            ctx = app.context_mgr.drive_ctx
            ctx.clamp(len(items))
            item = items[ctx.selected_idx]
            if item.get("IsDir"):
                name = str(item.get("Name", ""))
                next_path = f"{app.remote_path}/{name}".strip("/")
                app.trigger_remote_cd(next_path)
            return

        if tab_key == "snapshots":
            snaps = app.snapshot.snapshots
            if not snaps:
                app.trigger_load_snapshots()
                return
            ctx = app.context_mgr.snapshots_ctx
            ctx.clamp(len(snaps))
            snap = snaps[ctx.selected_idx]
            stamp = str(snap.get("stamp", ""))
            remote_subpath = str(snap.get("remote_path", ""))
            if stamp and remote_subpath:
                app.trigger_snapshot_preview(stamp, remote_subpath)
            return

        if tab_key == "rules":
            self.edit_rule(app)

    def up_directory(self, app: TuiApp) -> None:
        if app.context_mgr.panel3.active_tab_key != "drive":
            return
        if app.remote_path:
            parent = "/".join(app.remote_path.split("/")[:-1])
            app.trigger_remote_cd(parent)

    def open_in_strata(self, app: TuiApp) -> None:
        mp = app.config.expanded_mount_point()
        target = (
            mp / app.remote_path
            if (
                app.active_panel == 3
                and app.context_mgr.panel3.active_tab_key == "drive"
                and app.remote_path
                and app.snapshot.mounted
            )
            else mp
        )
        if not target.exists():
            target = mp
        _, msg = strata.open_in_strata(target, runner=app.runner)
        app.toast = msg
