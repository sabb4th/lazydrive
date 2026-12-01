"""Orquestração de backups, registro de pastas, retenção, regras e notificações."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from fcntl import LOCK_EX, flock
from pathlib import Path
from typing import Any, Callable

from . import rclone as rclone_mod
from . import systemd
from .config import (
    VALID_BACKUP_MODES,
    AppConfig,
    AppState,
    BackupEntry,
    load_state,
    logs_dir,
    save_config,
    save_state,
    state_file,
    validate_bwlimit_spec,
    validate_local_history_limit,
    validate_retention_days,
    validate_retention_max_snapshots,
    validate_schedule_spec,
)
from .os_runner import CANCELLED_EXIT_CODE, CommandRunner

_LOG_PREFIX_RE = re.compile(r"^\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\s+(\w+)\s*:\s*")
_STATS_PREFIXES = ("Transferred:", "Checks:", "Elapsed time:", "Errors:")
_CANCELLED_SUMMARY = "Cancelado pelo usuário"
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


def _find_backup_entry(config: AppConfig, target: str) -> BackupEntry | None:
    clean = (target or "").strip()
    if not clean:
        return None
    for entry in config.backups:
        if entry.name == clean:
            return entry
    target_path = _safe_resolve(Path(clean))
    for entry in config.backups:
        if entry.expanded_source() == target_path:
            return entry
    return None


def _default_lazydrive_bin() -> str:
    found = shutil.which("lazydrive")
    if found:
        return found
    return str(Path.home() / ".local" / "bin" / "lazydrive")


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


def remove_backup_folder(
    config: AppConfig, target: str, runner: CommandRunner | None = None
) -> tuple[bool, str]:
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
    if removed.schedule and removed.schedule != "off":
        try:
            systemd.set_backup_schedule(
                "off",
                _default_lazydrive_bin(),
                folder=removed.name,
                runner=runner,
            )
        except Exception:
            pass
    return True, f"Removido dos backups: {removed.name} ({removed.source})"


def set_folder_enabled(
    config: AppConfig, target: str, enabled: bool
) -> tuple[BackupEntry, bool]:
    entry = _find_backup_entry(config, target)
    if entry is None:
        raise ValueError(f"Pasta/nome não encontrado na lista de backups: {target}")
    changed = entry.enabled != bool(enabled)
    entry.enabled = bool(enabled)
    if changed:
        save_config(config)
    return entry, changed


def set_folder_schedule(
    config: AppConfig,
    target: str | None,
    spec: str,
    bin_path: str | None = None,
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
    eff_bin = bin_path or _default_lazydrive_bin()
    if target is None:
        norm = validate_schedule_spec(spec, allow_inherit=False)
        old_sched = config.schedule
        config.schedule = norm
        ok, msg = systemd.sync_all_schedules(config, eff_bin, runner=runner)
        if ok:
            save_config(config)
        else:
            config.schedule = old_sched
        return ok, msg

    entry = _find_backup_entry(config, target)
    if entry is None:
        raise ValueError(f"Pasta/nome não encontrado na lista de backups: {target}")
    norm = validate_schedule_spec(spec, allow_inherit=True)
    old_sched = entry.schedule
    entry.schedule = norm
    ok, msg = systemd.sync_all_schedules(config, eff_bin, runner=runner)
    if ok:
        save_config(config)
    else:
        entry.schedule = old_sched
    return ok, msg


def add_exclude(
    config: AppConfig, pattern: str, folder: str | None = None
) -> tuple[bool, str]:
    clean = (pattern or "").strip()
    if not clean:
        raise ValueError("Padrão de exclusão não pode ser vazio.")

    if folder is not None:
        entry = _find_backup_entry(config, folder)
        if entry is None:
            raise ValueError(f"Pasta/nome não encontrado na lista de backups: {folder}")
        if clean in entry.excludes:
            return False, f"Padrão '{clean}' já está nas exclusões de '{entry.name}'."
        entry.excludes.append(clean)
        save_config(config)
        return True, f"Exclusão adicionada em '{entry.name}': {clean}"

    if clean in config.excludes:
        return False, f"Padrão '{clean}' já está nas exclusões globais."
    config.excludes.append(clean)
    save_config(config)
    return True, f"Exclusão global adicionada: {clean}"


def remove_exclude(
    config: AppConfig, pattern: str, folder: str | None = None
) -> tuple[bool, str]:
    clean = (pattern or "").strip()
    if not clean:
        raise ValueError("Padrão de exclusão não pode ser vazio.")

    if folder is not None:
        entry = _find_backup_entry(config, folder)
        if entry is None:
            raise ValueError(f"Pasta/nome não encontrado na lista de backups: {folder}")
        if clean not in entry.excludes:
            return False, f"Padrão '{clean}' não encontrado em '{entry.name}'."
        entry.excludes = [p for p in entry.excludes if p != clean]
        save_config(config)
        return True, f"Exclusão removida de '{entry.name}': {clean}"

    if clean not in config.excludes:
        return False, f"Padrão '{clean}' não encontrado nas exclusões globais."
    config.excludes = [p for p in config.excludes if p != clean]
    save_config(config)
    return True, f"Exclusão global removida: {clean}"


def update_backup_config(
    config: AppConfig,
    *,
    bwlimit: str | None = None,
    bwlimit_file: str | None = None,
    mount_bwlimit: str | None = None,
    retention_days: int | None = None,
    retention_max_snapshots: int | None = None,
    auto_prune: bool | None = None,
    local_history_limit: int | None = None,
) -> AppConfig:
    if bwlimit is not None:
        config.bwlimit = validate_bwlimit_spec(bwlimit)
    if bwlimit_file is not None:
        config.bwlimit_file = bwlimit_file.strip()
    if mount_bwlimit is not None:
        config.mount_bwlimit = validate_bwlimit_spec(mount_bwlimit)
    if retention_days is not None:
        config.retention_days = validate_retention_days(retention_days)
    if retention_max_snapshots is not None:
        config.retention_max_snapshots = validate_retention_max_snapshots(retention_max_snapshots)
    if auto_prune is not None:
        config.auto_prune = bool(auto_prune)
    if local_history_limit is not None:
        config.local_history_limit = validate_local_history_limit(local_history_limit)
    save_config(config)
    return config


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


def _summarize_lines(lines: list[str], rc: int) -> str:
    if rc == CANCELLED_EXIT_CODE:
        return _CANCELLED_SUMMARY

    fallback = "Concluído sem erros" if rc == 0 else f"Falha (código {rc})"
    last_message = ""
    for line in reversed(lines):
        raw = line.strip()
        prefix = _LOG_PREFIX_RE.match(raw)
        message = raw[prefix.end() :] if prefix else raw
        if not message:
            continue
        if message.startswith(_STATS_PREFIXES):
            if rc == 0 and not message.startswith("Errors:"):
                return message
            continue
        if rc != 0:
            if (prefix and prefix.group(1) in ("ERROR", "FATAL")) or message.startswith(
                "Failed to "
            ):
                return message[:120]
            if not last_message:
                last_message = message[:120]
    return last_message or fallback


def _save_backup_result(result: BackupResult, name: str, history_limit: int, now: str) -> None:
    lock_path = state_file().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        flock(lock.fileno(), LOCK_EX)
        state = load_state(history_limit=history_limit)
        state.last_backup_at = now
        state.last_backup_ok = result.ok
        details = {
            "name": name,
            "destination": result.destination,
            "mode": result.mode,
            "ok": result.ok,
            "duration_s": result.duration_s,
            "summary": result.summary,
        }
        state.entries[result.source] = {**details, "last_run": now}
        state.history.insert(0, {**details, "timestamp": now, "source": result.source})
        save_state(state, history_limit=history_limit)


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
    bwlimit_override: str | None = None,
    entry: BackupEntry | None = None,
    runner: CommandRunner | None = None,
) -> BackupResult:
    norm_bw: str | None = None
    if bwlimit_override is not None:
        norm_bw = validate_bwlimit_spec(bwlimit_override)

    resolved = _safe_resolve(source_path)
    name = target_name or resolved.name or "backup"

    matched_entry = entry
    if matched_entry is None:
        for candidate in config.backups:
            if candidate.expanded_source() == resolved and (
                target_name is None or candidate.name == target_name
            ):
                matched_entry = candidate
                break
        if matched_entry is None:
            for candidate in config.backups:
                if candidate.expanded_source() == resolved:
                    matched_entry = candidate
                    break

    eff_entry = BackupEntry(
        source=str(resolved),
        name=name,
        mode=mode if mode is not None else (matched_entry.mode if matched_entry else ""),
        enabled=matched_entry.enabled if matched_entry else True,
        schedule=matched_entry.schedule if matched_entry else "",
        excludes=list(matched_entry.excludes) if matched_entry else [],
    )
    dest, eff_mode = rclone_mod.backup_destination(config, eff_entry)

    if cancel_event is not None and cancel_event.is_set():
        if on_line:
            on_line(_CANCELLED_SUMMARY)
        return BackupResult(
            str(resolved), dest, eff_mode, False, CANCELLED_EXIT_CODE, 0.0,
            _CANCELLED_SUMMARY, dry_run,
        )

    if not resolved.exists() or not resolved.is_dir():
        msg = f"Pasta de origem não existe: {resolved}"
        if on_line:
            on_line(msg)
        return BackupResult(str(resolved), "", eff_mode, False, 1, 0.0, msg, dry_run)

    if _is_mount_subtree(config, resolved):
        msg = f"Não é permitido fazer backup do próprio ponto de montagem: {resolved}"
        if on_line:
            on_line(msg)
        return BackupResult(str(resolved), "", eff_mode, False, 1, 0.0, msg, dry_run)

    if not prechecked_auth:
        if runner is None and not rclone_mod.find_rclone():
            msg = "rclone não encontrado. Instale com: sudo pacman -S rclone"
            if on_line:
                on_line(msg)
            return BackupResult(str(resolved), "", eff_mode, False, 127, 0.0, msg, dry_run)

        msg = rclone_mod.remote_auth_error(config.remote_name, runner=runner)
        if msg:
            if on_line:
                on_line(msg)
            return BackupResult(str(resolved), "", eff_mode, False, 1, 0.0, msg, dry_run)

    cmd = rclone_mod.build_backup_cmd(
        config,
        eff_entry,
        dry_run=dry_run,
        bwlimit_override=norm_bw,
    )
    if on_line:
        tag = " [DRY-RUN]" if dry_run else ""
        on_line(f"Iniciando backup ({eff_mode}){tag}: {resolved} -> {dest}")

    started = time.monotonic()
    try:
        rc, lines = rclone_mod.run_streaming(
            cmd,
            on_line=on_line,
            cancel_event=cancel_event,
            runner=runner,
        )
    except OSError as exc:
        rc = 127 if isinstance(exc, FileNotFoundError) else 1
        lines = [f"Erro ao executar rclone: {exc}"]
        if on_line:
            on_line(lines[0])
    duration = round(time.monotonic() - started, 2)
    result = BackupResult(
        source=str(resolved),
        destination=dest,
        mode=eff_mode,
        ok=rc == 0,
        returncode=rc,
        duration_s=duration,
        summary=_summarize_lines(lines, rc),
        dry_run=dry_run,
    )

    now_iso = datetime.now().isoformat(timespec="seconds")
    try:
        _append_backup_log(f"{now_iso} | {resolved} -> {dest} | rc={rc}", lines)
    except OSError as exc:
        if on_line:
            on_line(f"Aviso ao gravar log do backup: {exc}")

    if not dry_run:
        _save_backup_result(result, name, config.local_history_limit, now_iso)

    if notify and config.notify_on_backup and not dry_run:
        if result.ok:
            _send_notification("lazydrive: Backup concluído", f"{name} -> {dest}")
        elif rc == CANCELLED_EXIT_CODE:
            _send_notification("lazydrive: Backup cancelado", name)
        else:
            _send_notification("lazydrive: Falha no backup", f"{name}: {result.summary}", urgency="critical")

    return result


def prune_backups(
    cfg: AppConfig,
    days: int | None = None,
    keep: int | None = None,
    dry_run: bool = False,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    rclone_mod._historico_root_path(cfg)
    eff_days = (
        cfg.retention_days if days is None else validate_retention_days(days)
    )
    eff_keep = (
        cfg.retention_max_snapshots
        if keep is None
        else validate_retention_max_snapshots(keep)
    )

    msg = rclone_mod.remote_auth_error(cfg.remote_name, runner=runner)
    if msg:
        return {
            "ok": False,
            "dry_run": dry_run,
            "days": eff_days,
            "keep": eff_keep,
            "age_pruned": False,
            "purged_snapshots": [],
            "kept_snapshots": [],
            "errors": [msg],
            "summary": msg,
        }

    if eff_days == 0 and eff_keep == 0:
        return {
            "ok": True,
            "dry_run": dry_run,
            "days": 0,
            "keep": 0,
            "age_pruned": False,
            "purged_snapshots": [],
            "kept_snapshots": [],
            "errors": [],
            "summary": "Retenção desativada (days=0, keep=0).",
        }

    errors: list[str] = []
    age_pruned = False
    if eff_days > 0:
        ok_age, msg_age = rclone_mod.prune_historico_by_age(
            cfg, eff_days, dry_run=dry_run, runner=runner
        )
        if ok_age:
            age_pruned = True
        else:
            errors.append(msg_age)

    purged_snapshots: list[str] = []
    kept_snapshots: list[str] = []
    if eff_keep > 0:
        try:
            snaps = rclone_mod.list_historico_snapshots(cfg, runner=runner)
        except rclone_mod.RcloneError as exc:
            errors.append(str(exc))
            snaps = []
        remaining = snaps
        if dry_run and eff_days > 0:
            cutoff = datetime.now() - timedelta(days=eff_days)
            filtered = []
            for snap in snaps:
                try:
                    snap_dt = datetime.strptime(snap["stamp"], "%Y-%m-%d_%H%M%S")
                    if snap_dt >= cutoff:
                        filtered.append(snap)
                except (KeyError, ValueError):
                    filtered.append(snap)
            remaining = filtered

        kept_snapshots = [str(s["stamp"]) for s in remaining[:eff_keep]]
        to_purge = list(reversed(remaining[eff_keep:]))
        for snap in to_purge:
            stamp = str(snap["stamp"])
            ok_p, msg_p = rclone_mod.purge_historico_snapshot(
                cfg, stamp, dry_run=dry_run, runner=runner
            )
            if ok_p:
                purged_snapshots.append(stamp)
            else:
                errors.append(msg_p)

    tag = "[DRY-RUN] " if dry_run else ""
    ok = len(errors) == 0
    if ok:
        summary = (
            f"{tag}Limpeza concluída: "
            f"{len(purged_snapshots)} snapshot(s) removido(s) por contagem, "
            f"{len(kept_snapshots)} mantido(s)"
            + (f", idade >{eff_days}d verificada." if age_pruned else ".")
        )
    else:
        summary = f"{tag}Limpeza com {len(errors)} erro(s): {errors[0]}"

    return {
        "ok": ok,
        "dry_run": dry_run,
        "days": eff_days,
        "keep": eff_keep,
        "age_pruned": age_pruned,
        "purged_snapshots": purged_snapshots,
        "kept_snapshots": kept_snapshots,
        "errors": errors,
        "summary": summary,
    }


def run_all_backups(
    config: AppConfig,
    dry_run: bool = False,
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    notify: bool = False,
    folder: str | None = None,
    bwlimit_override: str | None = None,
    runner: CommandRunner | None = None,
    state: AppState | None = None,
) -> list[BackupResult]:
    norm_bw: str | None = None
    if bwlimit_override is not None:
        norm_bw = validate_bwlimit_spec(bwlimit_override)

    if folder is not None and folder.strip():
        entry = _find_backup_entry(config, folder)
        if entry is None:
            msg = f"Pasta não encontrada na lista de backups: {folder}"
            if on_line:
                on_line(msg)
            return [
                BackupResult(folder, "", config.backup_mode, False, 1, 0.0, msg, dry_run)
            ]
        if not entry.enabled:
            msg = f"Pasta '{entry.name}' está desativada."
            if on_line:
                on_line(msg)
            return [
                BackupResult(
                    str(entry.expanded_source()),
                    "",
                    entry.mode or config.backup_mode,
                    False,
                    1,
                    0.0,
                    msg,
                    dry_run,
                )
            ]
        target_entries = [entry]
    else:
        target_entries = [e for e in config.backups if e.enabled]
        if not target_entries:
            if on_line:
                if not config.backups:
                    on_line(
                        "Nenhuma pasta cadastrada para backup. Use: lazydrive backup add <pasta>"
                    )
                else:
                    on_line("Todas as pastas cadastradas estão desativadas.")
            return []

    if runner is None and not rclone_mod.find_rclone():
        msg = "rclone não encontrado. Instale com: sudo pacman -S rclone"
        if on_line:
            on_line(msg)
        return [BackupResult("", "", config.backup_mode, False, 127, 0.0, msg, dry_run)]

    msg = rclone_mod.remote_auth_error(config.remote_name, runner=runner)
    if msg:
        if on_line:
            on_line(msg)
        return [BackupResult("", "", config.backup_mode, False, 1, 0.0, msg, dry_run)]

    results: list[BackupResult] = []
    for entry in target_entries:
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
            bwlimit_override=norm_bw,
            entry=entry,
            runner=runner,
        )
        results.append(res)

    cancelled = any(res.returncode == CANCELLED_EXIT_CODE for res in results) or (
        len(results) < len(target_entries) and cancel_event is not None and cancel_event.is_set()
    )
    if cancelled and on_line:
        on_line(_CANCELLED_SUMMARY)

    if state is not None and not dry_run:
        fresh = load_state(history_limit=config.local_history_limit)
        state.last_backup_at = fresh.last_backup_at
        state.last_backup_ok = fresh.last_backup_ok
        state.entries = fresh.entries
        state.history = fresh.history

    if (
        not dry_run
        and config.auto_prune
        and not cancelled
        and not (cancel_event and cancel_event.is_set())
        and any(r.ok for r in results)
        and (config.retention_days > 0 or config.retention_max_snapshots > 0)
        and config.backup_root.strip("/")
    ):
        try:
            prune_res = prune_backups(config, dry_run=False, runner=runner)
            if on_line and prune_res.get("summary"):
                on_line(str(prune_res["summary"]))
        except Exception as exc:
            if on_line:
                on_line(f"Aviso na limpeza automática (auto_prune): {exc}")

    if notify and config.notify_on_backup and not dry_run and results:
        ok_count = sum(1 for r in results if r.ok)
        fail_count = len(results) - ok_count
        if cancelled:
            _send_notification(
                "lazydrive: Backups cancelados",
                f"{ok_count}/{len(target_entries)} pastas sincronizadas com sucesso.",
            )
        elif fail_count == 0:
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
