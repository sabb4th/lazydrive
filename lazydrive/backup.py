"""Orquestração de backups, registro de pastas, histórico e notificações."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import rclone as rclone_mod
from .config import (
    VALID_BACKUP_MODES,
    AppConfig,
    BackupEntry,
    load_state,
    logs_dir,
    save_config,
    save_state,
)

_LOG_PREFIX_RE = re.compile(r"^\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\s+\w+\s*:\s*")
_MAX_BACKUP_LOG_BYTES = 5 * 1024 * 1024


def _safe_resolve(path: Path) -> Path:
    expanded = Path(path).expanduser()
    try:
        return expanded.resolve()
    except OSError:
        return Path(os.path.abspath(str(expanded)))


def _is_mount_subtree(config: AppConfig, target: Path) -> bool:
    mp = _safe_resolve(config.expanded_mount_point())
    return target == mp or mp in target.parents


def _validate_custom_name(name: str) -> str:
    clean = name.strip()
    if not clean or "/" in clean or "\\" in clean or clean in (".", "..") or ".." in clean:
        raise ValueError(f"Nome de destino inválido: '{name}'")
    return clean


@dataclass
class BackupResult:
    source: str
    destination: str
    mode: str
    ok: bool
    returncode: int
    duration_s: float
    summary: str
    dry_run: bool = False


def derive_unique_name(source: Path, existing: list[BackupEntry]) -> str:
    used = {e.name for e in existing}
    base = source.name or "root"
    if base not in used:
        return base
    parent = source.parent.name
    if parent:
        cand = f"{parent}-{base}"
        if cand not in used:
            return cand
    idx = 2
    while f"{base}-{idx}" in used:
        idx += 1
    return f"{base}-{idx}"


def add_backup_folder(
    config: AppConfig,
    path_str: str,
    name: str | None = None,
    mode: str = "",
) -> tuple[BackupEntry, bool]:
    resolved = _safe_resolve(Path(path_str))
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError(f"Pasta inválida ou inexistente: {resolved}")

    if _is_mount_subtree(config, resolved):
        raise ValueError(f"Não é permitido fazer backup do próprio ponto de montagem: {resolved}")

    if mode and mode not in VALID_BACKUP_MODES:
        raise ValueError(f"Modo inválido '{mode}'. Use 'copy' ou 'sync'.")

    validated_name = _validate_custom_name(name) if name is not None and name.strip() else None

    for entry in config.backups:
        if entry.expanded_source() == resolved:
            changed = False
            if validated_name and entry.name != validated_name:
                if any(
                    other.name == validated_name and other.expanded_source() != resolved
                    for other in config.backups
                ):
                    raise ValueError(f"Já existe outro backup usando o nome '{validated_name}'.")
                entry.name = validated_name
                changed = True
            if mode and entry.mode != mode:
                entry.mode = mode
                changed = True
            if changed:
                save_config(config)
            return entry, False

    if validated_name:
        if any(other.name == validated_name for other in config.backups):
            raise ValueError(f"Já existe outro backup usando o nome '{validated_name}'.")
        final_name = validated_name
    else:
        final_name = derive_unique_name(resolved, config.backups)

    new_entry = BackupEntry(source=str(resolved), name=final_name, mode=mode, enabled=True)
    config.backups.append(new_entry)
    save_config(config)
    return new_entry, True


def remove_backup_folder(config: AppConfig, target: str) -> tuple[bool, str]:
    target_path = _safe_resolve(Path(target))
    kept: list[BackupEntry] = []
    removed: BackupEntry | None = None

    for entry in config.backups:
        if removed is None and (entry.name == target or entry.expanded_source() == target_path):
            removed = entry
            continue
        kept.append(entry)

    if removed is None:
        return False, f"Pasta/nome não encontrado na lista de backups: {target}"

    config.backups = kept
    save_config(config)
    return True, f"Removido dos backups: {removed.name} ({removed.source})"


def _send_notification(title: str, body: str, urgency: str = "normal") -> None:
    ns = shutil.which("notify-send")
    if not ns:
        return
    try:
        subprocess.run(
            [ns, "-a", "lazydrive", "-u", urgency, title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _append_backup_log(header: str, lines: list[str]) -> None:
    log_dir = logs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "backup.log"
    try:
        if log_path.exists() and log_path.stat().st_size >= _MAX_BACKUP_LOG_BYTES:
            rotated = log_dir / "backup.log.1"
            os.replace(log_path, rotated)
    except OSError:
        pass
    with log_path.open("a", encoding="utf-8") as f:
        f.write(f"\n=== {header} ===\n")
        for line in lines:
            f.write(line + "\n")


def _summarize_lines(lines: list[str], ok: bool, cancelled: bool, rc: int) -> str:
    if cancelled:
        return "Cancelado pelo usuário"
    for line in reversed(lines):
        stripped = _LOG_PREFIX_RE.sub("", line.strip())
        if "Transferred:" in stripped or "Checks:" in stripped or "Elapsed time:" in stripped:
            return stripped
    if ok:
        return "Concluído sem erros"
    for line in reversed(lines):
        if line.strip():
            return _LOG_PREFIX_RE.sub("", line.strip())[:120]
    return f"Falha (código {rc})"


def run_single_backup(
    config: AppConfig,
    source_path: Path,
    target_name: str | None = None,
    mode: str | None = None,
    dry_run: bool = False,
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    notify: bool = False,
    prechecked_auth: bool = False,
) -> BackupResult:
    resolved = _safe_resolve(source_path)
    name = target_name or resolved.name or "backup"

    if not resolved.exists() or not resolved.is_dir():
        msg = f"Pasta de origem não existe: {resolved}"
        if on_line:
            on_line(msg)
        return BackupResult(str(resolved), "", mode or config.backup_mode, False, 1, 0.0, msg, dry_run)

    if _is_mount_subtree(config, resolved):
        msg = f"Não é permitido fazer backup do próprio ponto de montagem: {resolved}"
        if on_line:
            on_line(msg)
        return BackupResult(str(resolved), "", mode or config.backup_mode, False, 1, 0.0, msg, dry_run)

    if not prechecked_auth:
        if not rclone_mod.find_rclone():
            msg = "rclone não encontrado. Instale com: sudo pacman -S rclone"
            if on_line:
                on_line(msg)
            return BackupResult(str(resolved), "", mode or config.backup_mode, False, 127, 0.0, msg, dry_run)

        if not rclone_mod.is_authenticated(config.remote_name):
            msg = f"Remote '{config.remote_name}' não autenticado. Execute: lazydrive auth"
            if on_line:
                on_line(msg)
            return BackupResult(str(resolved), "", mode or config.backup_mode, False, 1, 0.0, msg, dry_run)

    cmd, dest, eff_mode = rclone_mod.build_backup_cmd(
        config, resolved, name, mode=mode, dry_run=dry_run
    )
    if on_line:
        tag = " [DRY-RUN]" if dry_run else ""
        on_line(f"Iniciando backup ({eff_mode}){tag}: {resolved} -> {dest}")

    started = time.monotonic()
    rc, lines = rclone_mod.run_streaming(cmd, on_line=on_line, cancel_event=cancel_event)
    duration = round(time.monotonic() - started, 2)
    cancelled = bool(cancel_event and cancel_event.is_set())
    ok = rc == 0 and not cancelled
    summary = _summarize_lines(lines, ok, cancelled, rc)

    now_iso = datetime.now().isoformat(timespec="seconds")
    _append_backup_log(f"{now_iso} | {resolved} -> {dest} | rc={rc}", lines)

    if not dry_run:
        state = load_state()
        state.last_backup_at = now_iso
        state.last_backup_ok = ok
        state.entries[str(resolved)] = {
            "name": name,
            "destination": dest,
            "mode": eff_mode,
            "last_run": now_iso,
            "ok": ok,
            "duration_s": duration,
            "summary": summary,
        }
        state.history.insert(
            0,
            {
                "timestamp": now_iso,
                "name": name,
                "source": str(resolved),
                "destination": dest,
                "mode": eff_mode,
                "ok": ok,
                "duration_s": duration,
                "summary": summary,
            },
        )
        save_state(state)

    if notify and config.notify_on_backup and not dry_run:
        if ok:
            _send_notification("lazydrive: Backup concluído", f"{name} -> {dest}")
        else:
            _send_notification("lazydrive: Falha no backup", f"{name}: {summary}", urgency="critical")

    return BackupResult(
        source=str(resolved),
        destination=dest,
        mode=eff_mode,
        ok=ok,
        returncode=rc,
        duration_s=duration,
        summary=summary,
        dry_run=dry_run,
    )


def run_all_backups(
    config: AppConfig,
    dry_run: bool = False,
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    notify: bool = False,
) -> list[BackupResult]:
    enabled_entries = [e for e in config.backups if e.enabled]
    if not enabled_entries:
        if on_line:
            on_line("Nenhuma pasta cadastrada para backup. Use: lazydrive backup add <pasta>")
        return []

    if not rclone_mod.find_rclone():
        msg = "rclone não encontrado. Instale com: sudo pacman -S rclone"
        if on_line:
            on_line(msg)
        return [BackupResult("", "", config.backup_mode, False, 127, 0.0, msg, dry_run)]

    if not rclone_mod.is_authenticated(config.remote_name):
        msg = f"Remote '{config.remote_name}' não autenticado. Execute: lazydrive auth"
        if on_line:
            on_line(msg)
        return [BackupResult("", "", config.backup_mode, False, 1, 0.0, msg, dry_run)]

    results: list[BackupResult] = []
    for entry in enabled_entries:
        if cancel_event and cancel_event.is_set():
            break
        res = run_single_backup(
            config=config,
            source_path=entry.expanded_source(),
            target_name=entry.name,
            mode=entry.mode or None,
            dry_run=dry_run,
            on_line=on_line,
            cancel_event=cancel_event,
            notify=False,
            prechecked_auth=True,
        )
        results.append(res)

    if notify and config.notify_on_backup and not dry_run and results:
        ok_count = sum(1 for r in results if r.ok)
        fail_count = len(results) - ok_count
        if fail_count == 0:
            _send_notification(
                "lazydrive: Backups concluídos",
                f"{ok_count}/{len(results)} pastas sincronizadas com sucesso.",
            )
        else:
            _send_notification(
                "lazydrive: Backups com falhas",
                f"{ok_count} OK, {fail_count} com erro.",
                urgency="critical",
            )
    return results
