"""Coordenador principal da TUI (TuiApp, TuiSnapshot e run_tui)."""

from __future__ import annotations

import curses
import locale
import os
import queue
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import backup as backup_mod
from .. import rclone as rclone_mod
from .. import strata, systemd
from ..cli import resolve_lazydrive_bin
from ..config import (
    AppConfig,
    AppState,
    config_file,
    load_config,
    load_state,
    save_config,
)
from ..os_runner import CANCELLED_EXIT_CODE, DEFAULT_RUNNER, CommandRunner
from .context import ContextManager, ListContext, ModalState
from .controllers import (
    BackupsController,
    MainPanelController,
    ModalController,
    ScheduleController,
    StatusController,
    VaultRulesController,
)
from .keybindings import BindingRegistry, build_default_registry
from .layout import LayoutManager, LayoutSnapshot
from .mouse import MouseDispatcher, MouseEvent, configure_mouse
from .rendering import (
    SPINNER_FRAMES,
    _init_colors,
    render_footer,
    render_header,
    render_modal,
    safe_addstr,
)


@dataclass
class LocalStatus:
    rclone_ok: bool = False
    rclone_ver: str = ""
    authed: bool = False
    custom_client_id: bool | None = None
    mounted: bool = False
    bookmarked: bool = False
    cache_human: str = "0 B"
    timer: dict[str, Any] = field(default_factory=dict)
    automount: dict[str, bool] = field(default_factory=dict)
    folder_timers: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class TuiSnapshot(LocalStatus):
    quota: dict[str, Any] | None = None
    remote_items: list[dict[str, Any]] = field(default_factory=list)
    remote_err: str | None = None
    remote_loading: bool = False
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    snapshots_err: str | None = None
    snapshots_loading: bool = False
    snapshots_loaded: bool = False
    snapshot_preview_stamp: str = ""
    snapshot_preview_items: list[dict[str, Any]] = field(default_factory=list)
    snapshot_preview_err: str | None = None


class TuiApp:
    def __init__(
        self,
        stdscr: Any,
        auto_refresh: bool = True,
        getmouse_fn: Callable[[], tuple[int, int, int, int, int]] | None = None,
        runner: CommandRunner | None = None,
    ) -> None:
        self.stdscr = stdscr
        self._auto_refresh = auto_refresh
        self.runner: CommandRunner = runner or DEFAULT_RUNNER
        self._getmouse_fn = getmouse_fn or curses.getmouse

        self.config: AppConfig = load_config()
        self.state: AppState = load_state(history_limit=self.config.local_history_limit)
        self.snapshot = TuiSnapshot()

        self.context_mgr = ContextManager()
        self.layout_mgr = LayoutManager()
        self.registry: BindingRegistry = build_default_registry()
        self.mouse_dispatcher = MouseDispatcher()

        self.status_ctrl = StatusController()
        self.backups_ctrl = BackupsController()
        self.vault_ctrl = VaultRulesController()
        self.schedule_ctrl = ScheduleController()
        self.main_ctrl = MainPanelController()
        self.modal_ctrl = ModalController()

        self.mouse_enabled: bool = bool(self.config.mouse_events)
        self.expand_focused: bool = bool(self.config.expand_focused_panel)

        self.remote_path: str = ""
        self.log_follow: bool = True
        self.logs: list[str] = []
        self.toast: str = "Pronto. Pressione Espaço para ver as ações."
        self.busy_label: str | None = None
        self._refreshing: bool = False
        self._pending_refresh: tuple[bool, bool] | None = None
        self.spinner_idx: int = 0
        self.running: bool = True

        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event: threading.Event | None = None
        self._worker_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pending_auth: bool = False
        self._browse_seq: int = 0
        self._browse_target: str | None = None
        self._snapshots_seq: int = 0
        self._snapshot_preview_seq: int = 0
        self._last_layout: LayoutSnapshot | None = None

        if auto_refresh:
            self.trigger_refresh(load_remote=True, load_snapshots=True)

    # Propriedades de compatibilidade sincronizadas com ContextManager
    @property
    def active_panel(self) -> int:
        return self.context_mgr.active_panel

    @active_panel.setter
    def active_panel(self, value: int) -> None:
        self.context_mgr.focus(value)

    @property
    def backup_idx(self) -> int:
        return self.context_mgr.backups_ctx.selected_idx

    @backup_idx.setter
    def backup_idx(self, value: int) -> None:
        self.context_mgr.backups_ctx.selected_idx = max(0, value)

    @property
    def remote_idx(self) -> int:
        return self.context_mgr.drive_ctx.selected_idx

    @remote_idx.setter
    def remote_idx(self, value: int) -> None:
        self.context_mgr.drive_ctx.selected_idx = max(0, value)

    @property
    def snapshot_idx(self) -> int:
        return self.context_mgr.snapshots_ctx.selected_idx

    @snapshot_idx.setter
    def snapshot_idx(self, value: int) -> None:
        self.context_mgr.snapshots_ctx.selected_idx = max(0, value)

    @property
    def rule_idx(self) -> int:
        return self.context_mgr.rules_ctx.selected_idx

    @rule_idx.setter
    def rule_idx(self, value: int) -> None:
        self.context_mgr.rules_ctx.selected_idx = max(0, value)

    @property
    def history_idx(self) -> int:
        return self.context_mgr.schedule_ctx.selected_idx

    @history_idx.setter
    def history_idx(self, value: int) -> None:
        self.context_mgr.schedule_ctx.selected_idx = max(0, value)

    @property
    def log_scroll(self) -> int:
        return self.context_mgr.logs_ctx.scroll_offset

    @log_scroll.setter
    def log_scroll(self, value: int) -> None:
        self.context_mgr.logs_ctx.scroll_offset = max(0, value)

    @property
    def show_logs(self) -> bool:
        return self.context_mgr.panel5.active_tab_key == "logs"

    @show_logs.setter
    def show_logs(self, value: bool) -> None:
        self.context_mgr.panel5.select_tab("logs" if value else "details")

    @property
    def modal(self) -> ModalState | None:
        return self.context_mgr.current_modal()

    @modal.setter
    def modal(self, value: ModalState | None) -> None:
        self.context_mgr.set_modal(value)

    @property
    def screen_mode(self) -> str:
        return self.context_mgr.screen_mode

    @screen_mode.setter
    def screen_mode(self, value: str) -> None:
        if value in ("normal", "half", "full"):
            self.context_mgr.screen_mode = value

    def append_log(self, line: str) -> None:
        self.logs.append(line)
        if len(self.logs) > 500:
            self.logs = self.logs[-500:]
        if self.log_follow:
            self.log_scroll = max(0, len(self.logs) - 1)

    def _start_worker(
        self,
        label: str,
        fn: Callable[[threading.Event], None],
        cancelable: bool = False,
    ) -> bool:
        with self._lock:
            if self.busy_label is not None:
                self.toast = f"Aguarde: {self.busy_label}..."
                return False
            self.busy_label = label
            ev = threading.Event()
            self.cancel_event = ev if cancelable else None

        def _worker() -> None:
            try:
                fn(ev)
            except Exception as exc:
                self.events.put(("toast", f"Erro: {exc}"))
                self.events.put(("log", f"[ERRO] {exc}"))
            finally:
                self.events.put(("done", None))

        self._worker_thread = threading.Thread(target=_worker, daemon=True)
        self._worker_thread.start()
        return True

    def _collect_local_snapshot(self) -> tuple[LocalStatus, AppConfig]:
        cfg = load_config()
        mp = rclone_mod._safe_resolve(cfg.expanded_mount_point())
        rc_bin = rclone_mod.find_rclone()
        rc_ver = rclone_mod.rclone_version(runner=self.runner) if rc_bin else None
        authed = (
            rclone_mod.is_authenticated(cfg.remote_name, runner=self.runner)
            if (rc_bin or self.runner is not DEFAULT_RUNNER)
            else False
        )
        custom_cid = (
            rclone_mod.has_custom_client_id(cfg.remote_name, runner=self.runner)
            if authed
            else None
        )
        mounted = rclone_mod.is_mounted(mp)
        bookmarked = strata.has_bookmark(mp)
        cache_human = rclone_mod.human_bytes(rclone_mod.vfs_cache_size_bytes())
        sys_status = systemd.get_systemd_status(cfg=cfg, runner=self.runner)

        snap = LocalStatus(
            rclone_ok=bool(rc_bin or self.runner is not DEFAULT_RUNNER),
            rclone_ver=rc_ver or "não instalado",
            authed=authed,
            custom_client_id=custom_cid,
            mounted=mounted,
            bookmarked=bookmarked,
            cache_human=cache_human,
            timer=dict(sys_status.get("timer", {})),
            automount=dict(sys_status.get("automount", {})),
            folder_timers=dict(sys_status.get("folder_timers", {})),
        )
        return snap, cfg

    def trigger_refresh(
        self, load_remote: bool = True, load_snapshots: bool = True
    ) -> None:
        with self._lock:
            if self._refreshing:
                pending_remote, pending_snapshots = self._pending_refresh or (False, False)
                self._pending_refresh = (
                    load_remote or pending_remote,
                    load_snapshots or pending_snapshots,
                )
                return
            self._refreshing = True
            if load_remote:
                self._browse_seq += 1
                self.snapshot.remote_loading = True
            if load_snapshots:
                self._snapshots_seq += 1
                self.snapshot.snapshots_loading = True
            browse_seq = self._browse_seq
            snap_seq = self._snapshots_seq
            target_subpath = self.remote_path if self._browse_target is None else self._browse_target

        def _job() -> None:
            try:
                snap, cfg = self._collect_local_snapshot()
                self.events.put(("reload_cfg", None))
                self.events.put(("snapshot", snap))

                if snap.authed:
                    def read_quota() -> None:
                        try:
                            quota = rclone_mod.get_quota(
                                cfg.remote_name,
                                skip_auth_check=True,
                                runner=self.runner,
                            )
                        except Exception as exc:
                            self.events.put(("log", f"[ERRO] Espaço no Drive: {exc}"))
                            quota = None
                        self.events.put(("quota", quota))

                    def read_directory() -> None:
                        try:
                            items, err = rclone_mod.list_remote_dir(
                                cfg.remote_name,
                                target_subpath,
                                skip_auth_check=True,
                                runner=self.runner,
                            )
                        except Exception as exc:
                            items, err = [], str(exc)
                        self.events.put(("remote_dir", (browse_seq, target_subpath, items, err)))

                    def read_snapshots() -> None:
                        try:
                            items = rclone_mod.list_historico_snapshots(cfg, runner=self.runner)
                            err = None
                        except Exception as exc:
                            items, err = [], str(exc)
                        self.events.put(("snapshots", (snap_seq, items, err)))

                    reads = [read_quota]
                    if load_remote:
                        reads.append(read_directory)
                    if load_snapshots:
                        reads.append(read_snapshots)
                    workers = [threading.Thread(target=read, daemon=True) for read in reads]
                    for worker in workers:
                        worker.start()
                    for worker in workers:
                        worker.join()
            except Exception as exc:
                self.events.put(("toast", f"Erro ao atualizar: {exc}"))
            finally:
                self.events.put(("refresh_done", (
                    browse_seq if load_remote else None,
                    snap_seq if load_snapshots else None,
                )))

        threading.Thread(target=_job, daemon=True).start()

    def trigger_mount(self) -> None:
        def _job(_ev: threading.Event) -> None:
            _, msg = rclone_mod.mount_drive(
                load_config(), foreground=False, runner=self.runner
            )
            self.events.put(("log", msg))
            self.events.put(("toast", msg))
            snap, _ = self._collect_local_snapshot()
            self.events.put(("snapshot", snap))

        self._start_worker("Montando Drive", _job)

    def trigger_umount(self) -> None:
        def _job(_ev: threading.Event) -> None:
            cfg = load_config()
            _, msg = rclone_mod.umount_drive(
                cfg.expanded_mount_point(), runner=self.runner
            )
            self.events.put(("log", msg))
            self.events.put(("toast", msg))
            snap, _ = self._collect_local_snapshot()
            self.events.put(("snapshot", snap))

        self._start_worker("Desmontando", _job)

    def trigger_toggle_automount(self) -> None:
        def _job(_ev: threading.Event) -> None:
            cfg = load_config()
            currently = bool(self.snapshot.automount.get("enabled"))
            _, msg = systemd.set_automount(
                not currently, cfg, resolve_lazydrive_bin(), runner=self.runner
            )
            self.events.put(("log", msg))
            self.events.put(("toast", msg))
            snap, _ = self._collect_local_snapshot()
            self.events.put(("snapshot", snap))

        self._start_worker("Atualizando automount", _job)

    def trigger_backup_selected(self, dry_run: bool = False) -> None:
        if not self.config.backups:
            self.toast = "Nenhuma pasta cadastrada. Pressione 'a' para adicionar."
            return
        self._clamp_indices()
        entry = self.config.backups[self.backup_idx]
        self.show_logs = True
        self.log_follow = True

        def _job(ev: threading.Event) -> None:
            res = backup_mod.run_single_backup(
                load_config(),
                source_path=entry.expanded_source(),
                target_name=entry.name,
                mode=entry.mode or None,
                dry_run=dry_run,
                on_line=lambda line: self.events.put(("log", line)),
                cancel_event=ev,
                notify=not dry_run,
                entry=entry,
                runner=self.runner,
            )
            self.events.put(("toast", f"Backup {entry.name}: {res.summary}"))
            self.events.put(("reload_cfg", None))

        self._start_worker(f"Backup {entry.name}", _job, cancelable=True)

    def trigger_backup_path(self, path_str: str) -> None:
        self.show_logs = True
        self.log_follow = True
        target = Path(path_str).expanduser()

        def _job(ev: threading.Event) -> None:
            res = backup_mod.run_single_backup(
                load_config(),
                source_path=target,
                on_line=lambda line: self.events.put(("log", line)),
                cancel_event=ev,
                notify=True,
                runner=self.runner,
            )
            self.events.put(("toast", f"Backup: {res.summary}"))
            self.events.put(("reload_cfg", None))

        self._start_worker(f"Backup {target.name or target}", _job, cancelable=True)

    def trigger_backup_all(self) -> None:
        if not self.config.backups:
            self.toast = "Nenhuma pasta cadastrada. Pressione 'a' para adicionar."
            return
        self.show_logs = True
        self.log_follow = True

        def _job(ev: threading.Event) -> None:
            cfg = load_config()
            results = backup_mod.run_all_backups(
                cfg,
                on_line=lambda line: self.events.put(("log", line)),
                cancel_event=ev,
                notify=True,
                runner=self.runner,
            )
            ok_n = sum(1 for r in results if r.ok)
            enabled_count = sum(entry.enabled for entry in cfg.backups)
            cancelled = any(r.returncode == CANCELLED_EXIT_CODE for r in results) or (
                ev.is_set() and len(results) < enabled_count
            )
            message = (
                f"Backups cancelados: {ok_n}/{enabled_count} OK"
                if cancelled
                else f"Backups concluídos: {ok_n}/{len(results)} OK"
            )
            self.events.put(("toast", message))
            self.events.put(("reload_cfg", None))

        self._start_worker("Executando todos os backups", _job, cancelable=True)

    def trigger_schedule(self, interval: str, target: str | None = None) -> None:
        def _job(_ev: threading.Event) -> None:
            cfg = load_config()
            _, msg = backup_mod.set_folder_schedule(
                cfg,
                target,
                interval,
                bin_path=resolve_lazydrive_bin(),
                runner=self.runner,
            )
            self.events.put(("log", msg))
            self.events.put(("toast", msg))
            self.events.put(("reload_cfg", None))
            snap, _ = self._collect_local_snapshot()
            self.events.put(("snapshot", snap))

        self._start_worker(f"Atualizando agenda de {target or 'backups'}", _job)

    def trigger_remote_cd(self, subpath: str) -> None:
        """Navegação assíncrona no Drive sem ser bloqueada por mutações (busy_label)."""
        with self._lock:
            self._browse_seq += 1
            req_seq = self._browse_seq
            self._browse_target = subpath
        self.snapshot.remote_loading = True

        def _job() -> None:
            try:
                cfg = load_config()
                items, err = rclone_mod.list_remote_dir(
                    cfg.remote_name, subpath, runner=self.runner
                )
                self.events.put(("remote_dir", (req_seq, subpath, items, err)))
            except Exception as exc:
                self.events.put(("remote_dir", (req_seq, subpath, [], str(exc))))

        threading.Thread(target=_job, daemon=True).start()

    def trigger_load_snapshots(self) -> None:
        """Carrega snapshots de _historico de forma assíncrona e não-bloqueante."""
        with self._lock:
            self._snapshots_seq += 1
            req_seq = self._snapshots_seq
        self.snapshot.snapshots_loading = True

        def _job() -> None:
            try:
                cfg = load_config()
                snaps = rclone_mod.list_historico_snapshots(cfg, runner=self.runner)
                self.events.put(("snapshots", (req_seq, snaps, None)))
            except Exception as exc:
                self.events.put(("snapshots", (req_seq, [], str(exc))))

        threading.Thread(target=_job, daemon=True).start()

    def trigger_snapshot_preview(self, stamp: str, remote_subpath: str) -> None:
        with self._lock:
            self._snapshot_preview_seq += 1
            req_seq = self._snapshot_preview_seq

        def _job() -> None:
            try:
                cfg = load_config()
                items, err = rclone_mod.list_remote_dir(
                    cfg.remote_name, remote_subpath, runner=self.runner
                )
                self.events.put(
                    ("snapshot_preview", (req_seq, stamp, items, err))
                )
            except Exception as exc:
                self.events.put(("snapshot_preview", (req_seq, stamp, [], str(exc))))

        threading.Thread(target=_job, daemon=True).start()

    def list_context_for_panel(self, panel_id: int) -> ListContext | None:
        if panel_id == 2:
            return self.context_mgr.backups_ctx
        if panel_id == 3:
            return self.vault_ctrl.active_list_ctx(self)
        if panel_id == 4:
            return self.context_mgr.schedule_ctx
        if panel_id == 5:
            return self.context_mgr.panel5.active_tab.ctx
        return None

    def item_count_for_panel(self, panel_id: int) -> int:
        if panel_id == 2:
            return self.backups_ctrl.item_count(self)
        if panel_id == 3:
            return self.vault_ctrl.item_count(self)
        if panel_id == 4:
            return self.schedule_ctrl.item_count(self)
        return 0

    def _clamp_indices(self) -> None:
        self.context_mgr.backups_ctx.clamp(len(self.config.backups))
        self.context_mgr.snapshots_ctx.clamp(len(self.snapshot.snapshots))
        self.context_mgr.rules_ctx.clamp(len(self.vault_ctrl._rule_entries(self)))
        self.context_mgr.drive_ctx.clamp(len(self.snapshot.remote_items))
        self.context_mgr.schedule_ctx.clamp(len(self.state.history))

    def drain_events(self) -> None:
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.append_log(str(payload))
            elif kind == "toast":
                self.toast = str(payload)
            elif kind == "snapshot":
                for name, value in vars(payload).items():
                    setattr(self.snapshot, name, value)
                if not self.snapshot.authed:
                    error = (
                        "Conecte o Drive no painel [1]."
                        if self.snapshot.rclone_ok else "rclone não instalado."
                    )
                    self.snapshot.quota = None
                    self.snapshot.remote_items = []
                    self.snapshot.remote_err = error
                    self.snapshot.snapshots = []
                    self.snapshot.snapshots_err = error
                    self.snapshot.snapshots_loaded = False
                self._clamp_indices()
            elif kind == "quota":
                self.snapshot.quota = payload
            elif kind == "reload_cfg":
                self.config = load_config()
                self.state = load_state(history_limit=self.config.local_history_limit)
                self._clamp_indices()
            elif kind == "reload_snapshots":
                self.trigger_load_snapshots()
            elif kind == "open_modal":
                self.modal = payload
            elif kind == "remote_dir":
                if isinstance(payload, tuple) and len(payload) == 4:
                    req_seq, target_path, items, err = payload
                    if req_seq != self._browse_seq:
                        continue
                else:
                    target_path, items, err = payload
                self._browse_target = None
                self.snapshot.remote_loading = False
                if err is None:
                    self.remote_path = target_path
                self.snapshot.remote_items = items
                self.snapshot.remote_err = err
                self.remote_idx = 0
                self.context_mgr.drive_ctx.scroll_offset = 0
            elif kind == "snapshots":
                req_seq, snaps, err = payload
                if req_seq != self._snapshots_seq:
                    continue
                self.snapshot.snapshots = snaps
                self.snapshot.snapshots_err = err
                self.snapshot.snapshots_loading = False
                self.snapshot.snapshots_loaded = True
                self.context_mgr.snapshots_ctx.clamp(len(snaps))
            elif kind == "snapshot_preview":
                req_seq, stamp, items, err = payload
                if req_seq != self._snapshot_preview_seq:
                    continue
                self.snapshot.snapshot_preview_stamp = stamp
                self.snapshot.snapshot_preview_items = items
                self.snapshot.snapshot_preview_err = err
                self.context_mgr.panel5.select_tab("details")
            elif kind == "refresh_done":
                browse_seq, snap_seq = payload
                if browse_seq == self._browse_seq:
                    self._browse_target = None
                    self.snapshot.remote_loading = False
                if snap_seq == self._snapshots_seq:
                    self.snapshot.snapshots_loading = False
                with self._lock:
                    self._refreshing = False
                    pending = self._pending_refresh
                    self._pending_refresh = None
                if pending is not None:
                    self.trigger_refresh(*pending)
            elif kind == "done":
                with self._lock:
                    self.busy_label = None
                    self.cancel_event = None
                    self._worker_thread = None

    def _run_interactive_auth(self) -> None:
        msg = "Autenticação cancelada."
        curses.def_prog_mode()
        curses.endwin()
        try:
            print("\n=== Autenticação Google Drive (lazydrive) ===")
            _, msg = rclone_mod.auth_remote(self.config.remote_name, runner=self.runner)
            print(msg)
            input("\nPressione Enter para voltar ao lazydrive...")
        except (KeyboardInterrupt, EOFError):
            msg = "Autenticação interrompida."
        finally:
            curses.reset_prog_mode()
            self.stdscr.refresh()
        self.toast = msg
        self.trigger_refresh(load_remote=True, load_snapshots=True)

    def select_panel_tab(
        self, panel_id: int, tab_key: str, focus_panel: bool = True
    ) -> None:
        if focus_panel:
            self.active_panel = panel_id
        if panel_id == 3:
            self.context_mgr.panel3.select_tab(tab_key)
            if (
                tab_key == "snapshots"
                and not self.snapshot.snapshots_loaded
                and not self.snapshot.snapshots_loading
                and self._auto_refresh
            ):
                self.trigger_load_snapshots()
        elif panel_id == 5:
            self.context_mgr.panel5.select_tab(tab_key)

    def cycle_active_tab(self, delta: int) -> None:
        if self.active_panel == 3:
            tab = self.context_mgr.panel3.cycle_tab(delta)
            if (
                tab.key == "snapshots"
                and not self.snapshot.snapshots_loaded
                and not self.snapshot.snapshots_loading
                and self._auto_refresh
            ):
                self.trigger_load_snapshots()
        elif self.active_panel == 5:
            self.context_mgr.panel5.cycle_tab(delta)
        else:
            self.context_mgr.panel3.cycle_tab(delta)

    def invoke_panel_primary_action(self, panel_id: int) -> None:
        if panel_id == 2:
            self.backups_ctrl.primary_action(self)
        elif panel_id == 3:
            self.vault_ctrl.enter_selected(self)
        elif panel_id == 4:
            self.dispatch_action("open_schedule")

    def open_context_menu(self, panel_id: int | None = None) -> None:
        if panel_id is not None:
            self.active_panel = panel_id
        context = self.context_mgr.active_context()
        actions = self.registry.menu_bindings(context.id)
        if self.cancel_event is not None:
            cancel = self.registry.match("x", context.id)
            if cancel is not None:
                actions.insert(0, cancel)
        self.modal = ModalState(
            kind="context_menu",
            title=f"Ações — {context.title.split('] ', 1)[-1]}",
            actions=actions,
        )

    def action_unavailable_reason(self, action_id: str) -> str:
        if action_id == "cancel_or_menu" and self.cancel_event is None:
            return "Nenhuma tarefa em andamento."
        if self.busy_label and action_id in (
            "mount", "umount", "toggle_automount", "auth", "backup_selected", "backup_dry_run",
            "run_all", "quick_backup", "open_schedule", "open_folder_schedule",
            "snapshot_restore", "snapshot_delete", "snapshot_prune",
        ):
            return f"Aguarde: {self.busy_label}."
        if action_id == "mount" and self.snapshot.mounted:
            return "O Drive já está montado."
        if action_id == "umount" and not self.snapshot.mounted:
            return "O Drive não está montado."
        if action_id in (
            "backup_selected", "backup_dry_run", "remove_folder", "toggle_mode",
            "run_all", "toggle_folder_enabled", "open_folder_schedule",
        ):
            if not self.config.backups:
                return "Adicione uma pasta de backup primeiro."
        if action_id == "inspect_selected" and not self.item_count_for_panel(self.active_panel):
            return "Nenhum item selecionado."
        if action_id in ("rule_edit", "exclude_remove"):
            rule = self.vault_ctrl.selected_rule(self)
            if action_id == "rule_edit" and not self.vault_ctrl.rule_is_editable(rule):
                return "Selecione uma regra de banda ou retenção que possa ser editada."
            if action_id == "exclude_remove" and not rule.key.startswith("exclude:"):
                return "Selecione um padrão de exclusão global."
        if action_id in ("snapshot_restore", "snapshot_delete") and not self.snapshot.snapshots:
            return "Selecione um snapshot."
        if action_id == "snapshot_prune":
            if not (self.config.retention_days or self.config.retention_max_snapshots):
                return "Configure a retenção na aba Regras."
            if not self.snapshot.authed:
                return "Conecte o Google Drive para limpar snapshots."
        if action_id == "remote_enter":
            items = self.snapshot.remote_items
            if not 0 <= self.remote_idx < len(items) or not items[self.remote_idx].get("IsDir"):
                return "Selecione uma pasta do Drive."
        if action_id == "remote_up" and not self.remote_path:
            return "Você está na raiz do Drive."
        return ""

    def _toggle_mouse(self) -> None:
        self.mouse_enabled = not self.mouse_enabled
        self.config.mouse_events = self.mouse_enabled
        configure_mouse(self.mouse_enabled)
        if config_file().exists() or os.environ.get("XDG_CONFIG_HOME"):
            try:
                save_config(self.config)
            except OSError:
                pass
        self.toast = (
            "Mouse ativado." if self.mouse_enabled else "Mouse desativado."
        )

    def _build_detail_lines(self, width: int) -> list[tuple[str, int]]:
        target = self.context_mgr.last_left_panel
        if target == 1:
            return self.status_ctrl.detail_lines(self, width)
        if target == 2:
            return self.backups_ctrl.detail_lines(self, width)
        if target == 3:
            return self.vault_ctrl.detail_lines(self, width)
        return self.schedule_ctrl.detail_lines(self, width)

    def scroll_panel5(self, delta: int, layout: LayoutSnapshot | None = None) -> None:
        snap = layout or self._last_layout
        rect = snap.panel_list_bodies.get(5) if snap else None
        vh = max(1, rect.h) if rect is not None else 10
        tab_key = self.context_mgr.panel5.active_tab_key
        if tab_key == "logs":
            ctx = self.context_mgr.logs_ctx
            ctx.viewport_height = vh
            if not self.logs:
                return
            max_start = max(0, len(self.logs) - vh)
            cur = max_start if self.log_follow else min(ctx.scroll_offset, max_start)
            new_pos = max(0, min(max_start, cur + delta))
            ctx.scroll_offset = new_pos
            self.log_follow = new_pos >= max_start
        elif tab_key == "commands":
            ctx = self.context_mgr.commands_ctx
            ctx.viewport_height = vh
            ctx.scroll_by(delta, len(self.runner.log.entries()))
        else:
            ctx = self.context_mgr.details_ctx
            ctx.viewport_height = vh
            lines = self._build_detail_lines(rect.w if rect else 60)
            ctx.scroll_by(delta, len(lines))

    def _move_selection(self, delta: int) -> None:
        if self.active_panel == 2:
            self.context_mgr.backups_ctx.move_selection(delta, len(self.config.backups))
        elif self.active_panel == 3:
            tab_key = self.context_mgr.panel3.active_tab_key
            if tab_key == "snapshots":
                self.context_mgr.snapshots_ctx.move_selection(
                    delta, len(self.snapshot.snapshots)
                )
            elif tab_key == "rules":
                self.context_mgr.rules_ctx.move_selection(
                    delta, len(self.vault_ctrl._rule_entries(self))
                )
            else:
                self.context_mgr.drive_ctx.move_selection(
                    delta, len(self.snapshot.remote_items)
                )
        elif self.active_panel == 4:
            self.context_mgr.schedule_ctx.move_selection(delta, len(self.state.history))
        elif self.active_panel == 5:
            tab_key = self.context_mgr.panel5.active_tab_key
            if tab_key == "logs":
                if self.logs:
                    new_pos = max(0, min(len(self.logs) - 1, self.log_scroll + delta))
                    self.log_scroll = new_pos
                    self.log_follow = new_pos >= len(self.logs) - 1
            elif tab_key == "commands":
                self.scroll_panel5(delta)
            else:
                self.scroll_panel5(delta)
                if self.logs:
                    new_pos = max(0, min(len(self.logs) - 1, self.log_scroll + delta))
                    self.log_scroll = new_pos
                    self.log_follow = new_pos >= len(self.logs) - 1
        elif self.show_logs and self.logs:
            new_pos = max(0, min(len(self.logs) - 1, self.log_scroll + delta))
            self.log_scroll = new_pos
            self.log_follow = new_pos >= len(self.logs) - 1

    def dispatch_action(self, action_id: str) -> None:
        if action_id.startswith("panel_"):
            self.active_panel = int(action_id.split("_", 1)[1])
        elif action_id == "next_panel":
            self.context_mgr.cycle_panel(1)
        elif action_id == "prev_panel":
            self.context_mgr.cycle_panel(-1)
        elif action_id == "move_down":
            self._move_selection(1)
        elif action_id == "move_up":
            self._move_selection(-1)
        elif action_id == "move_top":
            self._move_selection(-9999)
        elif action_id == "move_bottom":
            self._move_selection(9999)
        elif action_id == "page_up":
            self._move_selection(-6)
        elif action_id == "page_down":
            self._move_selection(6)
        elif action_id in ("prev_tab", "prev_tab_global"):
            self.cycle_active_tab(-1)
        elif action_id in ("next_tab", "next_tab_global"):
            self.cycle_active_tab(1)
        elif action_id == "tab_snapshots":
            self.select_panel_tab(3, "snapshots")
        elif action_id == "tab_rules":
            self.select_panel_tab(3, "rules")
        elif action_id == "tab_drive":
            self.select_panel_tab(3, "drive")
        elif action_id == "tab5_details":
            self.select_panel_tab(5, "details")
        elif action_id == "tab5_logs":
            self.select_panel_tab(5, "logs")
        elif action_id == "tab5_commands":
            self.select_panel_tab(5, "commands")
        elif action_id == "screen_mode_next":
            mode = self.context_mgr.cycle_screen_mode(1)
            self.toast = f"Modo de tela: {mode}"
        elif action_id == "screen_mode_prev":
            mode = self.context_mgr.cycle_screen_mode(-1)
            self.toast = f"Modo de tela: {mode}"
        elif action_id == "toggle_mouse":
            self._toggle_mouse()
        elif action_id in ("remote_enter", "inspect_snapshot", "inspect_selected"):
            if self.active_panel == 3:
                self.vault_ctrl.enter_selected(self)
            else:
                self.context_mgr.panel5.select_tab("details")
        elif action_id == "remote_up":
            self.vault_ctrl.up_directory(self)
        elif action_id == "quit":
            if self.cancel_event is not None:
                self.cancel_event.set()
            self.running = False
        elif action_id == "help":
            self.modal = ModalState(kind="help", title="Atalhos do lazydrive")
        elif action_id == "open_actions":
            self.open_context_menu()
        elif action_id == "toggle_logs":
            self.show_logs = not self.show_logs
        elif action_id == "follow_logs":
            self.show_logs = True
            self.log_follow = True
            if self.logs:
                self.log_scroll = max(0, len(self.logs) - 1)
        elif action_id == "clear_commands":
            self.runner.log.clear()
            self.context_mgr.commands_ctx.scroll_offset = 0
            self.toast = "Histórico de comandos limpo."
        elif action_id == "refresh":
            self.trigger_refresh(load_remote=True, load_snapshots=True)
        elif action_id == "mount":
            self.trigger_mount()
        elif action_id == "umount":
            self.trigger_umount()
        elif action_id == "toggle_automount":
            self.trigger_toggle_automount()
        elif action_id == "open_strata":
            self.vault_ctrl.open_in_strata(self)
        elif action_id == "auth":
            self._pending_auth = True
        elif action_id == "cancel_or_menu":
            if self.cancel_event is not None:
                self.cancel_event.set()
                self.toast = "Cancelando operação..."
            else:
                self.open_context_menu(self.active_panel)
        elif action_id == "backup_selected":
            self.trigger_backup_selected(dry_run=False)
        elif action_id == "backup_dry_run":
            self.trigger_backup_selected(dry_run=True)
        elif action_id == "run_all":
            self.trigger_backup_all()
        elif action_id == "add_folder":
            self.modal = ModalState(
                kind="input_add",
                title="Adicionar pasta ao backup",
                prompt="Caminho da pasta local (Tab completa):",
                text="~/",
                cursor=2,
            )
        elif action_id == "quick_backup":
            self.modal = ModalState(
                kind="input_quick_backup",
                title="Backup imediato de pasta",
                prompt="Caminho da pasta para enviar agora (Tab completa):",
                text="~/",
                cursor=2,
            )
        elif action_id == "remove_folder":
            if not self.config.backups:
                self.toast = "Nenhuma pasta selecionada."
                return
            self._clamp_indices()
            entry = self.config.backups[self.backup_idx]
            self.modal = ModalState(
                kind="confirm_remove",
                title="Remover pasta do backup",
                prompt=f"Remover '{entry.name}' ({entry.source}) da lista?",
            )
        elif action_id == "toggle_mode":
            if self.config.backups:
                self._clamp_indices()
                entry = self.config.backups[self.backup_idx]
                curr = entry.mode or self.config.backup_mode
                entry.mode = "sync" if curr == "copy" else "copy"
                save_config(self.config)
                self.toast = f"Modo de '{entry.name}' alterado para {entry.mode}"
        elif action_id == "rule_edit":
            self.vault_ctrl.edit_rule(self)
        elif action_id == "exclude_add":
            self.vault_ctrl.add_exclusion(self)
        elif action_id == "exclude_remove":
            self.vault_ctrl.remove_exclusion(self)
        elif action_id == "snapshot_restore":
            self.vault_ctrl.restore_snapshot(self)
        elif action_id in ("snapshot_delete", "snapshot_prune"):
            self.vault_ctrl.purge_snapshots(self, selected_only=action_id == "snapshot_delete")
        elif action_id == "toggle_folder_enabled":
            self.backups_ctrl.toggle_enabled(self)
        elif action_id == "open_folder_schedule":
            self.schedule_ctrl.open_schedule(self, for_folder=True)
        elif action_id == "open_schedule":
            self.schedule_ctrl.open_schedule(self)

    def _compute_layout(self, max_y: int, max_x: int) -> LayoutSnapshot:
        ctx_id = self.context_mgr.active_context_id()
        chips = [
            chip
            for chip in self.registry.footer_chips(ctx_id)
            if not self.action_unavailable_reason(chip[0])
        ]
        if self.cancel_event is not None:
            chips.insert(1, ("cancel_or_menu", "x", "Cancelar tarefa"))
        p3_tabs = [(t.key, t.label) for t in self.context_mgr.panel3.tabs]
        p5_tabs = [(t.key, t.label) for t in self.context_mgr.panel5.tabs]
        help_cnt = len(self.modal_ctrl.help_rows(self)) if (self.modal and self.modal.kind == "help") else 0
        return self.layout_mgr.compute_layout(
            max_y=max_y,
            max_x=max_x,
            active_panel=self.active_panel,
            screen_mode=self.screen_mode,
            expand_focused=self.expand_focused,
            panel3_tabs=p3_tabs,
            panel5_tabs=p5_tabs,
            panel3_active_tab=self.context_mgr.panel3.active_tab_key,
            footer_chips=chips,
            modal=self.modal,
            help_line_count=help_cnt,
        )

    def handle_key(self, ch: int | str) -> None:
        if ch == -1 or ch == "":
            return

        if ch == curses.KEY_RESIZE:
            try:
                curses.update_lines_cols()
            except Exception:
                pass
            self._last_layout = None
            max_y, max_x = self.stdscr.getmaxyx()
            layout = self._compute_layout(max_y, max_x)
            for pid, list_rect in layout.panel_list_bodies.items():
                ctx = self.list_context_for_panel(pid)
                if ctx is not None:
                    ctx.viewport_height = max(1, list_rect.h)
            self._clamp_indices()
            return

        if ch == curses.KEY_MOUSE:
            if not self.mouse_enabled:
                return
            try:
                raw = self._getmouse_fn()
            except curses.error:
                return
            if self._last_layout is None or self.modal is not None:
                max_y, max_x = self.stdscr.getmaxyx()
                self._last_layout = self._compute_layout(max_y, max_x)
            self.mouse_dispatcher.dispatch(
                MouseEvent.from_tuple(raw), self._last_layout, self
            )
            return

        if self.modal is not None:
            self.modal_ctrl.handle_key(self, ch)
            return

        binding = self.registry.match(ch, self.context_mgr.active_context_id())
        if binding is not None:
            self.dispatch_action(binding.action_id)

    def render(self) -> None:
        self.stdscr.erase()
        self._clamp_indices()
        max_y, max_x = self.stdscr.getmaxyx()
        layout = self._compute_layout(max_y, max_x)
        self._last_layout = layout

        if layout.too_small:
            safe_addstr(self.stdscr, 0, 0, "Terminal muito pequeno para lazydrive.")
            self.stdscr.refresh()
            return

        render_header(self.stdscr, layout, self)

        if 1 in layout.panels:
            self.status_ctrl.render_panel(
                self.stdscr, layout.panels[1], self, self.active_panel == 1
            )
        if 2 in layout.panels:
            self.backups_ctrl.render_panel(
                self.stdscr,
                layout.panels[2],
                layout.panel_list_bodies[2],
                self,
                self.active_panel == 2,
            )
        if 3 in layout.panels:
            self.vault_ctrl.render_panel(
                self.stdscr,
                layout.panels[3],
                layout.panel_list_bodies[3],
                self,
                self.active_panel == 3,
            )
        if 4 in layout.panels:
            self.schedule_ctrl.render_panel(
                self.stdscr,
                layout.panels[4],
                layout.panel_list_bodies[4],
                self,
                self.active_panel == 4,
            )
        if 5 in layout.panels:
            list_rect = layout.panel_list_bodies[5]
            detail_lines = self._build_detail_lines(max(1, list_rect.w))
            self.main_ctrl.render_panel(
                self.stdscr,
                layout.panels[5],
                list_rect,
                self,
                self.active_panel == 5,
                detail_lines,
            )

        render_footer(self.stdscr, layout)

        if self.modal is not None:
            help_rows = (
                self.modal_ctrl.help_rows(self) if self.modal.kind == "help" else []
            )
            render_modal(self.stdscr, layout, self, help_rows)

        self.stdscr.refresh()

    def _read_key(self) -> int | str:
        if hasattr(self.stdscr, "get_wch"):
            try:
                return self.stdscr.get_wch()
            except curses.error:
                return -1
        return self.stdscr.getch()

    def run_loop(self) -> None:
        self.stdscr.timeout(100)
        try:
            while self.running:
                self.drain_events()
                if self.busy_label or self._refreshing:
                    self.spinner_idx = (self.spinner_idx + 1) % len(SPINNER_FRAMES)
                self.render()
                ch = self._read_key()
                self.handle_key(ch)
                if self._pending_auth:
                    self._pending_auth = False
                    self._run_interactive_auth()
        finally:
            if self.cancel_event is not None:
                self.cancel_event.set()
                if self._worker_thread is not None:
                    self._worker_thread.join(timeout=3.5)


def run_tui() -> int:
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass

    def _wrapped(stdscr: Any) -> int:
        if "ESCDELAY" not in os.environ:
            curses.set_escdelay(150)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        try:
            stdscr.keypad(True)
        except Exception:
            pass
        _init_colors()
        app = TuiApp(stdscr, auto_refresh=True)
        configure_mouse(app.mouse_enabled)
        try:
            app.run_loop()
        finally:
            configure_mouse(False)
        return 0

    return curses.wrapper(_wrapped)
