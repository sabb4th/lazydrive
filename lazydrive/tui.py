"""TUI estilo lazygit/lazydocker em curses puro para o lazydrive."""

from __future__ import annotations

import concurrent.futures
import curses
import locale
import os
import queue
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import __version__
from . import backup as backup_mod
from . import rclone as rclone_mod
from . import strata, systemd
from .cli import resolve_lazydrive_bin
from .config import VALID_SCHEDULES, AppConfig, AppState, load_config, load_state, save_config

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


def safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    try:
        max_y, max_x = win.getmaxyx()
    except Exception:
        return
    if y < 0 or y >= max_y or x >= max_x:
        return
    if x < 0:
        text = text[-x:]
        x = 0
    avail = max_x - x
    if avail <= 0 or not text:
        return
    # Evita escrever na última célula do canto inferior direito (limitação do curses)
    if y == max_y - 1 and x + len(text) >= max_x:
        avail = max(0, max_x - x - 1)
    if avail <= 0:
        return
    clipped = text[:avail]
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

    label = f" {title} "
    if len(label) <= w - 4:
        safe_addstr(win, y, x + 2, label, title_attr | (curses.A_BOLD if active else 0))


def _autocomplete_path(text: str) -> str:
    """Completa prefixo de diretório no sistema de arquivos local."""
    raw = text or "~/"
    expanded = os.path.expanduser(raw)
    if raw.endswith(os.sep) and os.path.isdir(expanded):
        parent = expanded
        prefix = ""
        display_parent = raw
    else:
        parent = os.path.dirname(expanded) or "."
        prefix = os.path.basename(expanded)
        display_parent = os.path.dirname(raw)
        if display_parent and not display_parent.endswith(os.sep):
            display_parent += os.sep

    try:
        entries = sorted(
            name
            for name in os.listdir(parent)
            if name.startswith(prefix) and os.path.isdir(os.path.join(parent, name))
        )
    except OSError:
        return text

    if not entries:
        return text
    if len(entries) == 1:
        return f"{display_parent}{entries[0]}/"
    common = os.path.commonprefix(entries)
    if len(common) > len(prefix):
        return f"{display_parent}{common}"
    return text


@dataclass
class ModalState:
    kind: str  # "input_add" | "input_quick_backup" | "confirm_remove" | "schedule" | "help"
    title: str
    prompt: str = ""
    text: str = ""
    cursor: int = 0
    selected: int = 0
    options: list[str] = field(default_factory=list)


@dataclass
class TuiSnapshot:
    rclone_ok: bool = False
    rclone_ver: str = ""
    authed: bool = False
    custom_client_id: bool | None = None
    mounted: bool = False
    bookmarked: bool = False
    cache_human: str = "0 B"
    quota: dict[str, Any] | None = None
    timer: dict[str, Any] = field(default_factory=dict)
    automount: dict[str, bool] = field(default_factory=dict)
    remote_items: list[dict[str, Any]] = field(default_factory=list)
    remote_err: str | None = None


class TuiApp:
    def __init__(self, stdscr: Any, auto_refresh: bool = True) -> None:
        self.stdscr = stdscr
        self.config: AppConfig = load_config()
        self.state: AppState = load_state()
        self.snapshot = TuiSnapshot()

        self.active_panel: int = 1  # 1..5
        self.backup_idx: int = 0
        self.remote_idx: int = 0
        self.remote_path: str = ""
        self.history_idx: int = 0
        self.log_scroll: int = 0
        self.log_follow: bool = True
        self.show_logs: bool = False

        self.logs: list[str] = []
        self.toast: str = "Pronto. Pressione '?' para ajuda."
        self.busy_label: str | None = None
        self._refreshing: bool = False
        self.spinner_idx: int = 0
        self.running: bool = True

        self.modal: ModalState | None = None
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event: threading.Event | None = None
        self._lock = threading.Lock()
        self._pending_auth: bool = False

        if auto_refresh:
            self.trigger_refresh(load_remote=True)

    def append_log(self, line: str) -> None:
        self.logs.append(line)
        if len(self.logs) > 500:
            self.logs = self.logs[-500:]
        if self.log_follow:
            self.log_scroll = max(0, len(self.logs) - 1)

    def _start_worker(
        self, label: str, fn: Callable[[threading.Event], None], cancelable: bool = False
    ) -> bool:
        with self._lock:
            if self.busy_label is not None:
                self.toast = f"Aguarde: {self.busy_label}..."
                return False
            self.busy_label = label
            ev = threading.Event()
            self.cancel_event = ev if cancelable else None

        def _runner() -> None:
            try:
                fn(ev)
            except Exception as exc:
                self.events.put(("toast", f"Erro: {exc}"))
                self.events.put(("log", f"[ERRO] {exc}"))
            finally:
                self.events.put(("done", None))

        threading.Thread(target=_runner, daemon=True).start()
        return True

    def _collect_local_snapshot(self) -> tuple[TuiSnapshot, AppConfig]:
        cfg = load_config()
        mp = rclone_mod._safe_resolve(cfg.expanded_mount_point())
        rc_bin = rclone_mod.find_rclone()
        rc_ver = rclone_mod.rclone_version() if rc_bin else None
        authed = rclone_mod.is_authenticated(cfg.remote_name) if rc_bin else False
        custom_cid = rclone_mod.has_custom_client_id(cfg.remote_name) if authed else None
        mounted = rclone_mod.is_mounted(mp)
        bookmarked = strata.has_bookmark(mp)
        cache_human = rclone_mod.human_bytes(rclone_mod.vfs_cache_size_bytes())
        sys_status = systemd.get_systemd_status()

        remote_err = self.snapshot.remote_err
        remote_items = self.snapshot.remote_items
        if not authed:
            remote_items = []
            remote_err = (
                "rclone não instalado"
                if not rc_bin
                else f"Remote '{cfg.remote_name}' não autenticado (pressione 'c')"
            )

        snap = TuiSnapshot(
            rclone_ok=bool(rc_bin),
            rclone_ver=rc_ver or "não instalado",
            authed=authed,
            custom_client_id=custom_cid,
            mounted=mounted,
            bookmarked=bookmarked,
            cache_human=cache_human,
            quota=self.snapshot.quota if authed else None,
            timer=dict(sys_status["timer"]),
            automount=dict(sys_status["automount"]),
            remote_items=remote_items,
            remote_err=remote_err,
        )
        return snap, cfg

    def trigger_refresh(self, load_remote: bool = True) -> None:
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True

        target_subpath = self.remote_path

        def _job() -> None:
            try:
                snap, cfg = self._collect_local_snapshot()
                self.events.put(("snapshot", snap))
                self.events.put(("reload_cfg", None))

                if snap.authed:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                        fut_quota = pool.submit(
                            rclone_mod.get_quota, cfg.remote_name, 8.0, True
                        )
                        fut_dir = (
                            pool.submit(
                                rclone_mod.list_remote_dir,
                                cfg.remote_name,
                                target_subpath,
                                10.0,
                                True,
                            )
                            if load_remote
                            else None
                        )
                        quota = fut_quota.result()
                        self.events.put(("quota", quota))
                        if fut_dir is not None:
                            items, err = fut_dir.result()
                            self.events.put(("remote_dir", (target_subpath, items, err)))
            except Exception as exc:
                self.events.put(("toast", f"Erro ao atualizar: {exc}"))
            finally:
                self.events.put(("refresh_done", None))

        threading.Thread(target=_job, daemon=True).start()

    def trigger_mount(self) -> None:
        def _job(_ev: threading.Event) -> None:
            ok, msg = rclone_mod.mount_drive(load_config(), foreground=False)
            self.events.put(("log", msg))
            self.events.put(("toast", msg))
            snap, _ = self._collect_local_snapshot()
            self.events.put(("snapshot", snap))

        self._start_worker("Montando Drive", _job)

    def trigger_umount(self) -> None:
        def _job(_ev: threading.Event) -> None:
            cfg = load_config()
            ok, msg = rclone_mod.umount_drive(cfg.expanded_mount_point())
            self.events.put(("log", msg))
            self.events.put(("toast", msg))
            snap, _ = self._collect_local_snapshot()
            self.events.put(("snapshot", snap))

        self._start_worker("Desmontando", _job)

    def trigger_toggle_automount(self) -> None:
        def _job(_ev: threading.Event) -> None:
            cfg = load_config()
            currently = bool(self.snapshot.automount.get("enabled"))
            ok, msg = systemd.set_automount(not currently, cfg, resolve_lazydrive_bin())
            self.events.put(("log", msg))
            self.events.put(("toast", msg))
            snap, _ = self._collect_local_snapshot()
            self.events.put(("snapshot", snap))

        self._start_worker("Atualizando automount", _job)

    def trigger_backup_selected(self, dry_run: bool = False) -> None:
        if not self.config.backups:
            self.toast = "Nenhuma pasta cadastrada. Pressione 'a' para adicionar."
            return
        idx = max(0, min(self.backup_idx, len(self.config.backups) - 1))
        entry = self.config.backups[idx]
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
            results = backup_mod.run_all_backups(
                load_config(),
                on_line=lambda line: self.events.put(("log", line)),
                cancel_event=ev,
                notify=True,
            )
            ok_n = sum(1 for r in results if r.ok)
            self.events.put(("toast", f"Backups concluídos: {ok_n}/{len(results)} OK"))
            self.events.put(("reload_cfg", None))

        self._start_worker("Executando todos os backups", _job, cancelable=True)

    def trigger_schedule(self, interval: str) -> None:
        def _job(_ev: threading.Event) -> None:
            ok, msg = systemd.set_backup_schedule(interval, resolve_lazydrive_bin())
            if ok:
                cfg = load_config()
                cfg.schedule = interval
                save_config(cfg)
            self.events.put(("log", msg))
            self.events.put(("toast", msg))
            self.events.put(("reload_cfg", None))
            snap, _ = self._collect_local_snapshot()
            self.events.put(("snapshot", snap))

        self._start_worker(f"Agendamento {interval}", _job)

    def trigger_remote_cd(self, subpath: str) -> None:
        def _job(_ev: threading.Event) -> None:
            cfg = load_config()
            items, err = rclone_mod.list_remote_dir(cfg.remote_name, subpath)
            self.events.put(("remote_dir", (subpath, items, err)))

        self._start_worker("Carregando pasta", _job)

    def _clamp_indices(self) -> None:
        self.backup_idx = (
            max(0, min(self.backup_idx, len(self.config.backups) - 1))
            if self.config.backups
            else 0
        )
        self.remote_idx = (
            max(0, min(self.remote_idx, len(self.snapshot.remote_items) - 1))
            if self.snapshot.remote_items
            else 0
        )
        self.history_idx = (
            max(0, min(self.history_idx, len(self.state.history) - 1))
            if self.state.history
            else 0
        )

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
                self.snapshot = payload
                self._clamp_indices()
            elif kind == "quota":
                self.snapshot.quota = payload
            elif kind == "reload_cfg":
                self.config = load_config()
                self.state = load_state()
                self._clamp_indices()
            elif kind == "remote_dir":
                target_path, items, err = payload
                if err is None:
                    self.remote_path = target_path
                self.snapshot.remote_items = items
                self.snapshot.remote_err = err
                self.remote_idx = 0
            elif kind == "refresh_done":
                with self._lock:
                    self._refreshing = False
            elif kind == "done":
                with self._lock:
                    self.busy_label = None
                    self.cancel_event = None

    def _run_interactive_auth(self) -> None:
        msg = "Autenticação cancelada."
        curses.def_prog_mode()
        curses.endwin()
        try:
            print("\n=== Autenticação Google Drive (lazydrive) ===")
            _, msg = rclone_mod.auth_remote(self.config.remote_name)
            print(msg)
            input("\nPressione Enter para voltar ao lazydrive...")
        except (KeyboardInterrupt, EOFError):
            msg = "Autenticação interrompida."
        finally:
            curses.reset_prog_mode()
            self.stdscr.refresh()
        self.toast = msg
        self.trigger_refresh(load_remote=True)

    @staticmethod
    def _is_key(ch: int | str, char: str) -> bool:
        return ch == char or ch == ord(char)

    def handle_key(self, ch: int | str) -> None:
        if ch == -1 or ch == "":
            return

        if self.modal is not None:
            self._handle_modal_key(ch)
            return

        # Navegação entre painéis
        if ch in ("1", "2", "3", "4", "5", ord("1"), ord("2"), ord("3"), ord("4"), ord("5")):
            self.active_panel = int(ch) if isinstance(ch, str) else int(chr(ch))
            return
        if ch in (9, "\t"):  # Tab
            self.active_panel = (self.active_panel % 5) + 1
            return
        if ch == curses.KEY_BTAB:
            self.active_panel = 5 if self.active_panel == 1 else self.active_panel - 1
            return

        # Navegação nas listas
        if ch in ("j", ord("j"), curses.KEY_DOWN):
            self._move_selection(1)
            return
        if ch in ("k", ord("k"), curses.KEY_UP):
            self._move_selection(-1)
            return
        if self._is_key(ch, "g"):
            self._move_selection(-9999)
            return
        if self._is_key(ch, "G"):
            self._move_selection(9999)
            return

        # Navegação no painel Google Drive [3]
        if self.active_panel == 3 and ch in ("\n", "\r", 10, 13, curses.KEY_ENTER, curses.KEY_RIGHT):
            self._clamp_indices()
            if self.snapshot.remote_items:
                item = self.snapshot.remote_items[self.remote_idx]
                if item.get("IsDir"):
                    name = str(item.get("Name", ""))
                    next_path = f"{self.remote_path}/{name}".strip("/")
                    self.trigger_remote_cd(next_path)
            return
        if self.active_panel == 3 and ch in (curses.KEY_BACKSPACE, 127, 8, "\b", "\x7f", curses.KEY_LEFT):
            if self.remote_path:
                parent = "/".join(self.remote_path.split("/")[:-1])
                self.trigger_remote_cd(parent)
            return

        # Ações globais
        if self._is_key(ch, "q"):
            if self.cancel_event is not None:
                self.cancel_event.set()
            self.running = False
        elif self._is_key(ch, "?"):
            self.modal = ModalState(kind="help", title="Atalhos do lazydrive")
        elif self._is_key(ch, "L"):
            self.show_logs = not self.show_logs
        elif self._is_key(ch, "R"):
            self.trigger_refresh(load_remote=True)
        elif self._is_key(ch, "m"):
            self.trigger_mount()
        elif self._is_key(ch, "u"):
            self.trigger_umount()
        elif self._is_key(ch, "t"):
            self.trigger_toggle_automount()
        elif self._is_key(ch, "o"):
            mp = self.config.expanded_mount_point()
            target = mp / self.remote_path if (self.active_panel == 3 and self.remote_path and self.snapshot.mounted) else mp
            if not target.exists():
                target = mp
            _, msg = strata.open_in_strata(target)
            self.toast = msg
        elif self._is_key(ch, "c"):
            self._pending_auth = True
        elif self._is_key(ch, "x"):
            if self.cancel_event is not None:
                self.cancel_event.set()
                self.toast = "Cancelando operação..."
        elif self._is_key(ch, "b"):
            self.trigger_backup_selected(dry_run=False)
        elif self._is_key(ch, "D"):
            self.trigger_backup_selected(dry_run=True)
        elif self._is_key(ch, "r"):
            self.trigger_backup_all()
        elif self._is_key(ch, "a"):
            self.modal = ModalState(
                kind="input_add",
                title="Adicionar pasta ao backup",
                prompt="Caminho da pasta local (Tab completa):",
                text="~/",
                cursor=2,
            )
        elif self._is_key(ch, "B"):
            self.modal = ModalState(
                kind="input_quick_backup",
                title="Backup imediato de pasta",
                prompt="Caminho da pasta para enviar agora (Tab completa):",
                text="~/",
                cursor=2,
            )
        elif self._is_key(ch, "d"):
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
        elif self._is_key(ch, "M"):
            if self.config.backups:
                self._clamp_indices()
                entry = self.config.backups[self.backup_idx]
                curr = entry.mode or self.config.backup_mode
                entry.mode = "sync" if curr == "copy" else "copy"
                save_config(self.config)
                self.toast = f"Modo de '{entry.name}' alterado para {entry.mode}"
        elif self._is_key(ch, "s"):
            cur_idx = (
                VALID_SCHEDULES.index(self.config.schedule)
                if self.config.schedule in VALID_SCHEDULES
                else 0
            )
            self.modal = ModalState(
                kind="schedule",
                title="Agendamento automático (systemd)",
                options=list(VALID_SCHEDULES),
                selected=cur_idx,
            )

    def _move_selection(self, delta: int) -> None:
        if self.active_panel == 2 and self.config.backups:
            self.backup_idx = max(0, min(len(self.config.backups) - 1, self.backup_idx + delta))
        elif self.active_panel == 3 and self.snapshot.remote_items:
            self.remote_idx = max(
                0, min(len(self.snapshot.remote_items) - 1, self.remote_idx + delta)
            )
        elif self.active_panel == 4 and self.state.history:
            self.history_idx = max(0, min(len(self.state.history) - 1, self.history_idx + delta))
        elif (self.active_panel == 5 or self.show_logs) and self.logs:
            new_pos = max(0, min(len(self.logs) - 1, self.log_scroll + delta))
            self.log_scroll = new_pos
            self.log_follow = new_pos >= len(self.logs) - 1

    def _handle_modal_key(self, ch: int | str) -> None:
        assert self.modal is not None
        m = self.modal

        if ch in (27, "\x1b"):  # Esc
            self.modal = None
            return

        if m.kind == "help":
            if ch in ("q", "?", "\n", "\r", ord("q"), ord("?"), 10, 13, curses.KEY_ENTER):
                self.modal = None
            return

        if m.kind == "confirm_remove":
            if ch in ("y", "Y", "s", "S", "\n", "\r", ord("y"), ord("Y"), ord("s"), ord("S"), 10, 13, curses.KEY_ENTER):
                self._clamp_indices()
                if self.config.backups:
                    entry = self.config.backups[self.backup_idx]
                    _, msg = backup_mod.remove_backup_folder(self.config, entry.name)
                    self.toast = msg
                    self._clamp_indices()
                self.modal = None
            elif ch in ("n", "N", ord("n"), ord("N")):
                self.modal = None
            return

        if m.kind == "schedule":
            if ch in ("j", ord("j"), curses.KEY_DOWN):
                m.selected = (m.selected + 1) % len(m.options)
            elif ch in ("k", ord("k"), curses.KEY_UP):
                m.selected = (m.selected - 1) % len(m.options)
            elif ch in ("\n", "\r", 10, 13, curses.KEY_ENTER):
                chosen = m.options[m.selected]
                self.modal = None
                self.trigger_schedule(chosen)
            return

        if m.kind in ("input_add", "input_quick_backup"):
            if ch in ("\n", "\r", 10, 13, curses.KEY_ENTER):
                value = m.text.strip()
                kind = m.kind
                self.modal = None
                if not value:
                    return
                if kind == "input_add":
                    try:
                        entry, added = backup_mod.add_backup_folder(self.config, value)
                        self.toast = (
                            f"Adicionada: {entry.name}" if added else f"Já cadastrada: {entry.name}"
                        )
                    except ValueError as exc:
                        self.toast = str(exc)
                else:
                    self.trigger_backup_path(value)
                return
            if ch in (9, "\t"):
                completed = _autocomplete_path(m.text)
                m.text = completed
                m.cursor = len(completed)
                return
            if ch in (21, "\x15"):  # Ctrl+U
                m.text = ""
                m.cursor = 0
                return
            if ch in (curses.KEY_BACKSPACE, 127, 8, "\b", "\x7f"):
                if m.cursor > 0:
                    m.text = m.text[: m.cursor - 1] + m.text[m.cursor :]
                    m.cursor -= 1
                return
            if ch == curses.KEY_DC:
                if m.cursor < len(m.text):
                    m.text = m.text[: m.cursor] + m.text[m.cursor + 1 :]
                return
            if ch == curses.KEY_HOME:
                m.cursor = 0
                return
            if ch == curses.KEY_END:
                m.cursor = len(m.text)
                return
            if ch == curses.KEY_LEFT:
                m.cursor = max(0, m.cursor - 1)
                return
            if ch == curses.KEY_RIGHT:
                m.cursor = min(len(m.text), m.cursor + 1)
                return
            if isinstance(ch, str) and ch.isprintable():
                m.text = m.text[: m.cursor] + ch + m.text[m.cursor :]
                m.cursor += len(ch)
                return
            if isinstance(ch, int) and 32 <= ch <= 126:
                m.text = m.text[: m.cursor] + chr(ch) + m.text[m.cursor :]
                m.cursor += 1

    def render(self) -> None:
        self.stdscr.erase()
        self._clamp_indices()
        max_y, max_x = self.stdscr.getmaxyx()
        if max_y < 10 or max_x < 30:
            safe_addstr(self.stdscr, 0, 0, "Terminal muito pequeno para lazydrive.")
            self.stdscr.refresh()
            return

        # Header
        active_label = self.busy_label or ("Atualizando" if self._refreshing else None)
        spin = SPINNER_FRAMES[self.spinner_idx % len(SPINNER_FRAMES)] if active_label else "●"
        status_txt = f"{spin} {active_label}" if active_label else self.toast
        header_left = f" lazydrive v{__version__} "
        safe_addstr(
            self.stdscr,
            0,
            0,
            (header_left + "│ " + status_txt).ljust(max_x),
            _cp(CP_HEADER) | curses.A_BOLD,
        )

        # Layout: esquerda ~38% (min 30, max 48), direita restante
        body_y = 1
        body_h = max_y - 2
        left_w = max(30, min(48, int(max_x * 0.38)))
        if max_x - left_w < 24:
            left_w = max(20, max_x // 2)
        right_x = left_w
        right_w = max_x - right_x

        # Alturas dos 4 painéis à esquerda
        h1 = min(8, max(5, body_h // 4))
        h4 = min(7, max(4, body_h // 5))
        rem = max(6, body_h - h1 - h4)
        h2 = rem // 2
        h3 = rem - h2

        self._render_status_panel(body_y, 0, h1, left_w)
        self._render_backups_panel(body_y + h1, 0, h2, left_w)
        self._render_remote_panel(body_y + h1 + h2, 0, h3, left_w)
        self._render_schedule_panel(body_y + h1 + h2 + h3, 0, h4, left_w)
        self._render_main_panel(body_y, right_x, body_h, right_w)

        # Footer
        footer = (
            " [1-5]Painel  [m]Montar  [u]Desmontar  [o]Strata  "
            "[a]Add  [b]Backup  [r]RunAll  [s]Agendar  [c]Auth  [L]Logs  [?]Ajuda  [q]Sair "
        )
        safe_addstr(
            self.stdscr,
            max_y - 1,
            0,
            footer.ljust(max_x - 1),
            _cp(CP_MUTED) | curses.A_REVERSE,
        )

        if self.modal is not None:
            self._render_modal(max_y, max_x)

        self.stdscr.refresh()

    def _box(self, panel_id: int, y: int, x: int, h: int, w: int, title: str) -> None:
        active = self.active_panel == panel_id
        attr = _cp(CP_ACTIVE if active else CP_BORDER)
        draw_box(self.stdscr, y, x, h, w, title, active, attr, attr)

    def _render_status_panel(self, y: int, x: int, h: int, w: int) -> None:
        self._box(1, y, x, h, w, "[1] Status & Mount")
        s = self.snapshot
        inner_w = max(1, w - 4)
        lines: list[tuple[str, int]] = [
            (
                f"rclone: {'OK' if s.rclone_ok else 'FALTANDO'} | auth: {'OK' if s.authed else 'NÃO'}",
                _cp(CP_OK if (s.rclone_ok and s.authed) else CP_WARN),
            ),
            (
                f"Drive : {'MONTADO' if s.mounted else 'DESMONTADO'}",
                _cp(CP_OK if s.mounted else CP_MUTED) | curses.A_BOLD,
            ),
            (f"Pasta : {self.config.mount_point}", 0),
            (
                f"Strata: {'favorito OK' if s.bookmarked else 'não fixado'} | VFS: {s.cache_human}",
                0,
            ),
            (f"Automount: {'ativo' if s.automount.get('enabled') else 'off'}", 0),
        ]
        for idx, (txt, attr) in enumerate(lines[: max(0, h - 2)]):
            safe_addstr(self.stdscr, y + 1 + idx, x + 2, txt[:inner_w], attr)

    def _render_backups_panel(self, y: int, x: int, h: int, w: int) -> None:
        count = len(self.config.backups)
        self._box(2, y, x, h, w, f"[2] Backups ({count})")
        inner_h = max(0, h - 2)
        inner_w = max(1, w - 4)
        if not self.config.backups:
            safe_addstr(self.stdscr, y + 1, x + 2, "Pressione 'a' para adicionar", _cp(CP_MUTED))
            return

        start = max(0, self.backup_idx - inner_h + 1)
        for row in range(inner_h):
            idx = start + row
            if idx >= count:
                break
            entry = self.config.backups[idx]
            info = self.state.entries.get(str(entry.expanded_source()), {})
            badge = "OK" if info.get("ok") is True else ("ERR" if info.get("ok") is False else "--")
            mode = entry.mode or self.config.backup_mode
            line = f"{entry.name} [{mode}] ({badge})"
            attr = _cp(CP_SELECTED) | curses.A_REVERSE if idx == self.backup_idx else 0
            safe_addstr(self.stdscr, y + 1 + row, x + 2, line.ljust(inner_w)[:inner_w], attr)

    def _render_remote_panel(self, y: int, x: int, h: int, w: int) -> None:
        path_label = f"/{self.remote_path}" if self.remote_path else "/"
        self._box(3, y, x, h, w, f"[3] Drive {path_label}")
        inner_h = max(0, h - 2)
        inner_w = max(1, w - 4)
        s = self.snapshot
        if s.remote_err:
            safe_addstr(self.stdscr, y + 1, x + 2, s.remote_err[:inner_w], _cp(CP_WARN))
            return
        if not s.remote_items:
            safe_addstr(self.stdscr, y + 1, x + 2, "(pasta vazia)", _cp(CP_MUTED))
            return

        start = max(0, self.remote_idx - inner_h + 1)
        for row in range(inner_h):
            idx = start + row
            if idx >= len(s.remote_items):
                break
            item = s.remote_items[idx]
            prefix = "[D] " if item.get("IsDir") else "    "
            name = str(item.get("Name", ""))
            line = f"{prefix}{name}"
            attr = _cp(CP_SELECTED) | curses.A_REVERSE if idx == self.remote_idx else 0
            safe_addstr(self.stdscr, y + 1 + row, x + 2, line.ljust(inner_w)[:inner_w], attr)

    def _render_schedule_panel(self, y: int, x: int, h: int, w: int) -> None:
        self._box(4, y, x, h, w, "[4] Agenda & Histórico")
        inner_h = max(0, h - 2)
        inner_w = max(1, w - 4)
        if inner_h <= 0:
            return

        timer_ok = bool(self.snapshot.timer.get("active"))
        safe_addstr(
            self.stdscr,
            y + 1,
            x + 2,
            f"Timer: {self.config.schedule} ({'ativo' if timer_ok else 'inativo'})"[:inner_w],
            _cp(CP_OK if timer_ok else CP_MUTED),
        )

        hist_h = max(0, inner_h - 1)
        if not hist_h or not self.state.history:
            return
        start = max(0, self.history_idx - hist_h + 1)
        for row in range(hist_h):
            idx = start + row
            if idx >= len(self.state.history):
                break
            h_item = self.state.history[idx]
            mark = "OK" if h_item.get("ok") else "ERR"
            ts = str(h_item.get("timestamp", ""))[-8:]
            line = f"{ts} {h_item.get('name', '')} [{mark}]"
            attr = (
                _cp(CP_SELECTED) | curses.A_REVERSE
                if (self.active_panel == 4 and idx == self.history_idx)
                else 0
            )
            safe_addstr(self.stdscr, y + 2 + row, x + 2, line.ljust(inner_w)[:inner_w], attr)

    def _render_main_panel(self, y: int, x: int, h: int, w: int) -> None:
        mode_name = "Logs ao vivo" if (self.show_logs or self.active_panel == 5) else "Detalhes"
        self._box(5, y, x, h, w, f"[5] {mode_name}")
        inner_h = max(0, h - 2)
        inner_w = max(1, w - 4)

        if self.show_logs or self.active_panel == 5:
            if not self.logs:
                safe_addstr(
                    self.stdscr,
                    y + 1,
                    x + 2,
                    "Sem logs ainda. Execute um backup [b/r] ou mount [m].",
                    _cp(CP_MUTED),
                )
                return
            start = max(0, min(self.log_scroll, max(0, len(self.logs) - inner_h)))
            for row in range(inner_h):
                idx = start + row
                if idx >= len(self.logs):
                    break
                safe_addstr(self.stdscr, y + 1 + row, x + 2, self.logs[idx][:inner_w])
            return

        lines = self._build_detail_lines(inner_w)
        for row, (txt, attr) in enumerate(lines[:inner_h]):
            safe_addstr(self.stdscr, y + 1 + row, x + 2, txt[:inner_w], attr)

    def _build_detail_lines(self, width: int) -> list[tuple[str, int]]:
        lines: list[tuple[str, int]] = []
        s = self.snapshot
        if self.active_panel == 1:
            lines.append(("Conexão & Montagem Strata", curses.A_BOLD))
            lines.append((f"rclone      : {s.rclone_ver}", 0))
            lines.append((f"Remote      : {self.config.remote_name}", 0))
            if s.authed:
                cid_txt = (
                    "próprio (rápido)"
                    if s.custom_client_id
                    else "compartilhado (lento — use 'lazydrive auth --force --client-id ...')"
                )
                lines.append(
                    (
                        f"Client ID   : {cid_txt}",
                        _cp(CP_OK if s.custom_client_id else CP_WARN),
                    )
                )
            lines.append((f"Ponto local : {self.config.expanded_mount_point()}", 0))
            lines.append(
                (
                    f"VFS cache   : {self.config.vfs_cache_mode} (máx {self.config.vfs_cache_max_size}, {self.config.vfs_cache_max_age})",
                    0,
                )
            )
            lines.append((f"Buffer/Dir  : {self.config.buffer_size} / {self.config.dir_cache_time}", 0))
            lines.append(
                (
                    f"Backup tune : transfers={self.config.transfers}, checkers={self.config.checkers}, chunk={self.config.drive_chunk_size}",
                    0,
                )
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
        elif self.active_panel == 2:
            if not self.config.backups:
                lines.append(("Nenhuma pasta cadastrada.", 0))
                lines.append(("Use [a] para adicionar ou [B] para backup avulso.", _cp(CP_MUTED)))
            else:
                entry = self.config.backups[self.backup_idx]
                eff_mode = entry.mode or self.config.backup_mode
                dest = f"{self.config.remote_name}:{self.config.backup_root}/{entry.name}"
                info = self.state.entries.get(str(entry.expanded_source()), {})
                lines.append((f"Pasta: {entry.name}", curses.A_BOLD))
                lines.append((f"Origem     : {entry.source}", 0))
                lines.append((f"Destino    : {dest}", 0))
                lines.append((f"Modo       : {eff_mode} ([M] alterna copy/sync)", 0))
                lines.append((f"Último run : {info.get('last_run', 'nunca')}", 0))
                lines.append((f"Resumo     : {info.get('summary', '-')}", 0))
                lines.append(("", 0))
                lines.append(("Exclusões ativas:", curses.A_BOLD))
                for pat in self.config.excludes[:8]:
                    lines.append((f"  • {pat}", _cp(CP_MUTED)))
        elif self.active_panel == 3:
            if not s.remote_items:
                lines.append(("Nenhum item carregado.", _cp(CP_MUTED)))
            else:
                item = s.remote_items[self.remote_idx]
                lines.append((f"Item: {item.get('Name', '')}", curses.A_BOLD))
                lines.append((f"Tipo      : {'Pasta' if item.get('IsDir') else 'Arquivo'}", 0))
                lines.append((f"Tamanho   : {rclone_mod.human_bytes(item.get('Size'))}", 0))
                lines.append((f"Modificado: {item.get('ModTime', '-')}", 0))
                lines.append(("", 0))
                lines.append(("Enter/→ abre pasta | Backspace/← sobe nível | [o] Strata", _cp(CP_MUTED)))
        elif self.active_panel == 4:
            lines.append(("Agendamento & Histórico", curses.A_BOLD))
            lines.append((f"Schedule  : {self.config.schedule} ([s] alterar)", 0))
            lines.append((f"Próximo   : {s.timer.get('next_run', '-')}", 0))
            if self.state.history:
                sel = self.state.history[self.history_idx]
                lines.append(("", 0))
                lines.append(("Execução selecionada:", curses.A_BOLD))
                lines.append((f"Pasta     : {sel.get('name', '-')}", 0))
                lines.append((f"Origem    : {sel.get('source', '-')}", 0))
                lines.append((f"Destino   : {sel.get('destination', '-')}", 0))
                lines.append((f"Status    : {'OK' if sel.get('ok') else 'ERRO'} ({sel.get('duration_s', 0)}s)", 0))
                lines.append((f"Resumo    : {sel.get('summary', '-')}", 0))
                lines.append(("", 0))
            for h_item in self.state.history[:8]:
                status = "OK" if h_item.get("ok") else "ERR"
                lines.append((f"{h_item.get('timestamp', '')} | {h_item.get('name', '')} | {status}", 0))
        return lines

    def _render_modal(self, max_y: int, max_x: int) -> None:
        assert self.modal is not None
        m = self.modal
        mw = min(max_x - 4, 66)
        mh = 18 if m.kind == "help" else (10 if m.kind == "schedule" else 7)
        mh = min(mh, max_y - 2)
        my = max(1, (max_y - mh) // 2)
        mx = max(2, (max_x - mw) // 2)

        for row in range(my, my + mh):
            safe_addstr(self.stdscr, row, mx, " " * mw, 0)
        draw_box(
            self.stdscr,
            my,
            mx,
            mh,
            mw,
            m.title,
            True,
            _cp(CP_ACTIVE),
            _cp(CP_ACTIVE),
        )

        if m.kind in ("input_add", "input_quick_backup"):
            safe_addstr(self.stdscr, my + 2, mx + 2, m.prompt[: mw - 4])
            field_w = max(10, mw - 4)
            start = max(0, m.cursor - field_w + 1)
            visible = m.text[start : start + field_w]
            cur_rel = max(0, min(len(visible), m.cursor - start))
            padded = visible.ljust(field_w)
            safe_addstr(self.stdscr, my + 3, mx + 2, padded, curses.A_REVERSE)
            cur_char = padded[cur_rel] if cur_rel < len(padded) else " "
            safe_addstr(self.stdscr, my + 3, mx + 2 + cur_rel, cur_char, curses.A_BOLD | curses.A_UNDERLINE)
            safe_addstr(
                self.stdscr,
                my + 5,
                mx + 2,
                "Enter: confirmar | Tab: completar | Ctrl+U: limpar | Esc: sair"[: mw - 4],
                _cp(CP_MUTED),
            )
        elif m.kind == "confirm_remove":
            safe_addstr(self.stdscr, my + 2, mx + 2, m.prompt[: mw - 4])
            safe_addstr(self.stdscr, my + 4, mx + 2, "[y/Enter] Sim   [n/Esc] Não", _cp(CP_WARN))
        elif m.kind == "schedule":
            for idx, opt in enumerate(m.options):
                attr = _cp(CP_SELECTED) | curses.A_REVERSE if idx == m.selected else 0
                safe_addstr(self.stdscr, my + 2 + idx, mx + 3, f" {opt} ".ljust(mw - 6), attr)
            safe_addstr(self.stdscr, my + mh - 2, mx + 2, "j/k: escolher | Enter: salvar | Esc: cancelar", _cp(CP_MUTED))
        elif m.kind == "help":
            help_lines = [
                "1-5 / Tab    Alternar painel",
                "j/k / ↑↓     Navegar na lista ou rolar logs",
                "Enter / ←→   Navegar pastas no painel [3] Drive",
                "m / u / o    Montar / Desmontar / Abrir no Strata",
                "t            Ativar/desativar automount no login",
                "a / d / M    Add pasta / Remover / Modo copy|sync",
                "b / D / r    Backup seleção / Dry-run / Rodar todos",
                "B            Backup imediato de qualquer pasta",
                "s / c        Agendamento systemd / Conectar OAuth",
                "L / R / x    Logs / Atualizar / Cancelar tarefa",
            ]
            for idx, line in enumerate(help_lines[: max(0, mh - 3)]):
                safe_addstr(self.stdscr, my + 2 + idx, mx + 2, line[: mw - 4])

    def _read_key(self) -> int | str:
        if hasattr(self.stdscr, "get_wch"):
            try:
                return self.stdscr.get_wch()
            except curses.error:
                return -1
        return self.stdscr.getch()

    def run_loop(self) -> None:
        self.stdscr.timeout(100)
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


def run_tui() -> int:
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass

    def _wrapped(stdscr: Any) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        _init_colors()
        app = TuiApp(stdscr, auto_refresh=True)
        app.run_loop()
        return 0

    return curses.wrapper(_wrapped)
