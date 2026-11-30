"""Gerenciamento de units systemd --user para backups agendados e automount."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .config import VALID_SCHEDULES, AppConfig, atomic_write_text

BACKUP_SERVICE = "lazydrive-backup.service"
BACKUP_TIMER = "lazydrive-backup.timer"
MOUNT_SERVICE = "lazydrive-mount.service"


def systemd_user_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "systemd" / "user"


def _run_systemctl(args: list[str]) -> tuple[int, str, str]:
    if not shutil.which("systemctl"):
        return 127, "", "systemctl não encontrado"
    try:
        proc = subprocess.run(
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def _systemd_quote(value: str) -> str:
    if not value or any(c.isspace() or c in ('"', "\\", "'", "$") for c in value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def render_backup_service(lazydrive_bin: str) -> str:
    quoted_bin = _systemd_quote(lazydrive_bin)
    return (
        "[Unit]\n"
        "Description=lazydrive - Backup incremental para o Google Drive\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={quoted_bin} backup run --notify\n"
    )


def render_backup_timer(schedule: str) -> str:
    return (
        "[Unit]\n"
        "Description=lazydrive - Agendamento de backup para o Google Drive\n\n"
        "[Timer]\n"
        f"OnCalendar={schedule}\n"
        "Persistent=true\n"
        "RandomizedDelaySec=5m\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_mount_service(lazydrive_bin: str, mount_point: Path) -> str:
    quoted_bin = _systemd_quote(lazydrive_bin)
    fusermount = shutil.which("fusermount3") or shutil.which("fusermount") or "/usr/bin/fusermount3"
    quoted_fuse = _systemd_quote(fusermount)
    quoted_mp = _systemd_quote(str(mount_point))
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


def set_backup_schedule(schedule: str, lazydrive_bin: str) -> tuple[bool, str]:
    if schedule not in VALID_SCHEDULES:
        return False, f"Agendamento inválido: {schedule}. Use: {', '.join(VALID_SCHEDULES)}"

    unit_dir = systemd_user_dir()
    service_path = unit_dir / BACKUP_SERVICE
    timer_path = unit_dir / BACKUP_TIMER

    if schedule == "off":
        _run_systemctl(["disable", "--now", BACKUP_TIMER])
        for p in (timer_path, service_path):
            if p.exists():
                p.unlink()
        _run_systemctl(["daemon-reload"])
        return True, "Agendamento de backup desativado (off)."

    atomic_write_text(service_path, render_backup_service(lazydrive_bin))
    atomic_write_text(timer_path, render_backup_timer(schedule))

    rc, _, err = _run_systemctl(["daemon-reload"])
    if rc != 0:
        return (
            True,
            f"Arquivos systemd salvos em {unit_dir} (sessão systemd --user indisponível: {err}).",
        )

    rc2, _, err2 = _run_systemctl(["enable", "--now", BACKUP_TIMER])
    if rc2 != 0:
        return False, f"Units criados, mas falha ao ativar timer: {err2}"

    return True, f"Backup agendado ({schedule}) via {BACKUP_TIMER}."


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


def get_systemd_status() -> dict[str, Any]:
    rc_avail, _, _ = _run_systemctl(["--version"])
    if rc_avail != 0:
        return {
            "available": False,
            "timer": {"available": False, "active": False, "enabled": False, "next_run": "-"},
            "automount": {"available": False, "active": False, "enabled": False},
        }

    rc_show, out_show, _ = _run_systemctl(
        [
            "show",
            BACKUP_TIMER,
            MOUNT_SERVICE,
            "--property=Id,ActiveState,UnitFileState,NextElapseUSecRealtime",
        ]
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
    return {"available": True, "timer": timer_info, "automount": automount_info}


def get_timer_status() -> dict[str, object]:
    return dict(get_systemd_status()["timer"])


def set_automount(enabled: bool, config: AppConfig, lazydrive_bin: str) -> tuple[bool, str]:
    unit_dir = systemd_user_dir()
    service_path = unit_dir / MOUNT_SERVICE

    if not enabled:
        _run_systemctl(["disable", "--now", MOUNT_SERVICE])
        if service_path.exists():
            service_path.unlink()
        _run_systemctl(["daemon-reload"])
        return True, "Automontagem no login desativada."

    mp = config.expanded_mount_point().resolve()
    atomic_write_text(service_path, render_mount_service(lazydrive_bin, mp))
    rc, _, err = _run_systemctl(["daemon-reload"])
    if rc != 0:
        return (
            True,
            f"Unit salvo em {service_path} (sessão systemd --user indisponível: {err}).",
        )
    rc2, _, err2 = _run_systemctl(["enable", "--now", MOUNT_SERVICE])
    if rc2 != 0:
        return False, f"Unit criado, mas falha ao ativar {MOUNT_SERVICE}: {err2}"
    return True, f"Automontagem ativada via {MOUNT_SERVICE}."


def get_automount_status() -> dict[str, bool]:
    return dict(get_systemd_status()["automount"])
