"""Gerenciamento de units systemd --user para backups agendados e automount."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

from .config import (
    AppConfig,
    atomic_write_text,
    validate_schedule_spec,
)
from .os_runner import DEFAULT_RUNNER, CommandRunner

BACKUP_SERVICE = "lazydrive-backup.service"
BACKUP_TIMER = "lazydrive-backup.timer"
MOUNT_SERVICE = "lazydrive-mount.service"


def systemd_user_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "systemd" / "user"


def _run_systemctl(
    args: list[str], runner: CommandRunner | None = None
) -> tuple[int, str, str]:
    if runner is None and not shutil.which("systemctl"):
        return 127, "", "systemctl não encontrado"
    active_runner = runner or DEFAULT_RUNNER
    try:
        res = active_runner.run(
            ["systemctl", "--user", *args],
            timeout=10,
            label="systemctl",
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def _call_systemctl(
    args: list[str], runner: CommandRunner | None = None
) -> tuple[int, str, str]:
    # Mantém chamada de 1 argumento quando runner is None para compatibilidade com monkey-patch
    if runner is None:
        return _run_systemctl(args)
    return _run_systemctl(args, runner=runner)


def _systemd_quote(value: str) -> str:
    if not value or any(c.isspace() or c in ('"', "\\", "'", "$") for c in value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _systemd_escape_percent(value: str) -> str:
    return value.replace("%", "%%")


def folder_unit_slug(folder_name: str) -> str:
    normalized = (
        unicodedata.normalize("NFKD", folder_name)
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
    )
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", normalized)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    base = cleaned[:32].strip("-") or "folder"
    digest = hashlib.sha256(folder_name.encode("utf-8")).hexdigest()[:8]
    return f"{base}-{digest}"


def folder_service_name(folder_name: str) -> str:
    return f"lazydrive-backup-{folder_unit_slug(folder_name)}.service"


def folder_timer_name(folder_name: str) -> str:
    return f"lazydrive-backup-{folder_unit_slug(folder_name)}.timer"


def schedule_to_timer_directives(schedule: str) -> list[str]:
    norm = validate_schedule_spec(schedule, allow_inherit=False)
    if norm == "off":
        raise ValueError("Não é possível gerar timer para 'off'.")
    if norm in ("hourly", "daily", "weekly"):
        return [f"OnCalendar={norm}", "Persistent=true", "RandomizedDelaySec=5m"]
    if norm.startswith("every:"):
        interval = norm.split(":", 1)[1]
        delay = "1m" if interval.endswith("m") else "5m"
        return [
            f"OnBootSec={interval}",
            f"OnUnitActiveSec={interval}",
            "Persistent=true",
            f"RandomizedDelaySec={delay}",
        ]
    if norm.startswith("daily "):
        hhmm = norm.split(" ", 1)[1]
        return [
            f"OnCalendar=*-*-* {hhmm}:00",
            "Persistent=true",
            "RandomizedDelaySec=5m",
        ]
    if re.fullmatch(r"\d{2}:\d{2}", norm):
        return [
            f"OnCalendar=*-*-* {norm}:00",
            "Persistent=true",
            "RandomizedDelaySec=5m",
        ]
    days, hhmm = norm.split(" ", 1)
    return [
        f"OnCalendar={days} *-*-* {hhmm}:00",
        "Persistent=true",
        "RandomizedDelaySec=5m",
    ]


def render_backup_service(lazydrive_bin: str, folder_name: str | None = None) -> str:
    quoted_bin = _systemd_quote(_systemd_escape_percent(lazydrive_bin))
    if folder_name is None:
        desc = "lazydrive - Backup incremental para o Google Drive"
        exec_line = f"ExecStart={quoted_bin} backup run --notify"
    else:
        safe_desc_folder = _systemd_escape_percent(folder_name)
        quoted_folder = _systemd_quote(_systemd_escape_percent(folder_name))
        desc = f"lazydrive - Backup incremental ({safe_desc_folder}) para o Google Drive"
        exec_line = f"ExecStart={quoted_bin} backup run --folder {quoted_folder} --notify"
    return (
        "[Unit]\n"
        f"Description={desc}\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{exec_line}\n"
    )


def render_backup_timer(schedule: str, folder_name: str | None = None) -> str:
    directives = schedule_to_timer_directives(schedule)
    if folder_name is None:
        desc = "lazydrive - Agendamento de backup para o Google Drive"
    else:
        desc = f"lazydrive - Agendamento de backup ({_systemd_escape_percent(folder_name)})"
    timer_body = "\n".join(directives)
    return (
        "[Unit]\n"
        f"Description={desc}\n\n"
        "[Timer]\n"
        f"{timer_body}\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_mount_service(lazydrive_bin: str, mount_point: Path) -> str:
    quoted_bin = _systemd_quote(_systemd_escape_percent(lazydrive_bin))
    fusermount = shutil.which("fusermount3") or shutil.which("fusermount") or "/usr/bin/fusermount3"
    quoted_fuse = _systemd_quote(_systemd_escape_percent(fusermount))
    quoted_mp = _systemd_quote(_systemd_escape_percent(str(mount_point)))
    return (
        "[Unit]\n"
        "Description=lazydrive - Montagem FUSE do Google Drive para o Strata\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={quoted_bin} mount --foreground\n"
        f"ExecStop=-{quoted_fuse} -u {quoted_mp}\n"
        "Restart=on-failure\n"
        "RestartSec=10\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def set_backup_schedule(
    schedule: str,
    lazydrive_bin: str = "lazydrive",
    folder: str | None = None,
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
    if folder is not None and not folder.strip():
        return False, "Nome de pasta inválido para agendamento."
    try:
        norm = validate_schedule_spec(schedule, allow_inherit=(folder is not None))
    except ValueError as exc:
        return False, str(exc)

    unit_dir = systemd_user_dir()
    service_name = folder_service_name(folder) if folder is not None else BACKUP_SERVICE
    timer_name = folder_timer_name(folder) if folder is not None else BACKUP_TIMER
    service_path = unit_dir / service_name
    timer_path = unit_dir / timer_name

    if norm in ("off", ""):
        _call_systemctl(["disable", "--now", timer_name], runner)
        for p in (timer_path, service_path):
            if p.exists():
                p.unlink()
        _call_systemctl(["daemon-reload"], runner)
        if folder is not None:
            label = "herdado (inherit)" if norm == "" else "off"
            return True, f"Agendamento da pasta '{folder}' definido para {label}."
        return True, "Agendamento de backup desativado (off)."

    atomic_write_text(service_path, render_backup_service(lazydrive_bin, folder_name=folder))
    atomic_write_text(timer_path, render_backup_timer(norm, folder_name=folder))

    rc, _, err = _call_systemctl(["daemon-reload"], runner)
    if rc != 0:
        return (
            True,
            f"Arquivos systemd salvos em {unit_dir} (sessão systemd --user indisponível: {err}).",
        )

    rc2, _, err2 = _call_systemctl(["enable", "--now", timer_name], runner)
    if rc2 != 0:
        return False, f"Units criados, mas falha ao ativar timer: {err2}"

    if folder is not None:
        return True, f"Backup da pasta '{folder}' agendado ({norm}) via {timer_name}."
    return True, f"Backup agendado ({norm}) via {timer_name}."


def sync_all_schedules(
    cfg: AppConfig,
    lazydrive_bin: str = "lazydrive",
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
    ok_global, msg_global = set_backup_schedule(cfg.schedule, lazydrive_bin, runner=runner)
    errors: list[str] = []
    if not ok_global:
        errors.append(msg_global)

    expected_timers: set[str] = set()
    active_folders = 0
    for entry in cfg.backups:
        if entry.enabled and entry.schedule and entry.schedule != "off":
            t_name = folder_timer_name(entry.name)
            expected_timers.add(t_name)
            ok_f, msg_f = set_backup_schedule(
                entry.schedule, lazydrive_bin, folder=entry.name, runner=runner
            )
            if ok_f:
                active_folders += 1
            else:
                errors.append(msg_f)

    unit_dir = systemd_user_dir()
    removed_stale = False
    if unit_dir.exists():
        for timer_path in sorted(unit_dir.glob("lazydrive-backup-*.timer")):
            if timer_path.name == BACKUP_TIMER:
                continue
            if timer_path.name not in expected_timers:
                _call_systemctl(["disable", "--now", timer_path.name], runner)
                try:
                    timer_path.unlink()
                except OSError:
                    pass
                svc_path = timer_path.with_suffix(".service")
                if svc_path.exists():
                    try:
                        svc_path.unlink()
                    except OSError:
                        pass
                removed_stale = True

        for svc_path in sorted(unit_dir.glob("lazydrive-backup-*.service")):
            if svc_path.name == BACKUP_SERVICE:
                continue
            corresponding_timer = svc_path.with_suffix(".timer").name
            if corresponding_timer not in expected_timers:
                try:
                    svc_path.unlink()
                except OSError:
                    pass
                removed_stale = True

        if removed_stale:
            _call_systemctl(["daemon-reload"], runner)

    if errors:
        return False, "; ".join(errors)
    if active_folders:
        return True, f"{msg_global} ({active_folders} agendamento(s) por pasta sincronizado(s))."
    return True, msg_global


def _parse_show_blocks(output: str) -> dict[str, dict[str, str]]:
    units: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            if "Id" in current:
                units[current["Id"]] = current
                current = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            if k == "Id" and current and "Id" in current:
                units[current["Id"]] = current
                current = {}
            current[k] = v
    if "Id" in current:
        units[current["Id"]] = current
    return units


def get_systemd_status(
    cfg: AppConfig | None = None, runner: CommandRunner | None = None
) -> dict[str, Any]:
    rc_avail, _, _ = _call_systemctl(["--version"], runner)
    if rc_avail != 0:
        return {
            "available": False,
            "timer": {"available": False, "active": False, "enabled": False, "next_run": "-"},
            "automount": {"available": False, "active": False, "enabled": False},
            "folder_timers": {},
        }

    unit_names = [BACKUP_TIMER, MOUNT_SERVICE]
    folder_entries: list[tuple[str, str, str]] = []
    if cfg is not None:
        for entry in cfg.backups:
            if entry.schedule and entry.schedule != "off":
                t_name = folder_timer_name(entry.name)
                unit_names.append(t_name)
                folder_entries.append((entry.name, entry.schedule, t_name))

    rc_show, out_show, _ = _call_systemctl(
        [
            "show",
            *unit_names,
            "--property=Id,ActiveState,UnitFileState,NextElapseUSecRealtime",
        ],
        runner,
    )
    blocks = _parse_show_blocks(out_show) if rc_show == 0 and out_show else {}
    t_blk = blocks.get(BACKUP_TIMER, {})
    m_blk = blocks.get(MOUNT_SERVICE, {})

    timer_info = {
        "available": True,
        "active": t_blk.get("ActiveState") == "active",
        "enabled": t_blk.get("UnitFileState") == "enabled",
        "next_run": t_blk.get("NextElapseUSecRealtime") or "-",
    }
    automount_info = {
        "available": True,
        "active": m_blk.get("ActiveState") == "active",
        "enabled": m_blk.get("UnitFileState") == "enabled",
    }
    folder_timers: dict[str, dict[str, Any]] = {}
    for fname, fsched, unit_name in folder_entries:
        f_blk = blocks.get(unit_name, {})
        folder_timers[fname] = {
            "unit": unit_name,
            "schedule": fsched,
            "available": True,
            "active": f_blk.get("ActiveState") == "active",
            "enabled": f_blk.get("UnitFileState") == "enabled",
            "next_run": f_blk.get("NextElapseUSecRealtime") or "-",
        }

    return {
        "available": True,
        "timer": timer_info,
        "automount": automount_info,
        "folder_timers": folder_timers,
    }


def get_timer_status(runner: CommandRunner | None = None) -> dict[str, object]:
    return dict(get_systemd_status(runner=runner)["timer"])


def set_automount(
    enabled: bool,
    config: AppConfig,
    lazydrive_bin: str,
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
    unit_dir = systemd_user_dir()
    service_path = unit_dir / MOUNT_SERVICE

    if not enabled:
        _call_systemctl(["disable", "--now", MOUNT_SERVICE], runner)
        if service_path.exists():
            service_path.unlink()
        _call_systemctl(["daemon-reload"], runner)
        return True, "Automontagem no login desativada."

    mp = config.expanded_mount_point().resolve()
    atomic_write_text(service_path, render_mount_service(lazydrive_bin, mp))
    rc, _, err = _call_systemctl(["daemon-reload"], runner)
    if rc != 0:
        return (
            True,
            f"Unit salvo em {service_path} (sessão systemd --user indisponível: {err}).",
        )
    rc2, _, err2 = _call_systemctl(["enable", "--now", MOUNT_SERVICE], runner)
    if rc2 != 0:
        return False, f"Unit criado, mas falha ao ativar {MOUNT_SERVICE}: {err2}"
    return True, f"Automontagem ativada via {MOUNT_SERVICE}."


def get_automount_status(runner: CommandRunner | None = None) -> dict[str, bool]:
    return dict(get_systemd_status(runner=runner)["automount"])
