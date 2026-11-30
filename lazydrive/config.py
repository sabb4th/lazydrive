"""Configuração (TOML) e estado persistente (JSON) do lazydrive."""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_EXCLUDES = [
    ".git/**",
    "node_modules/**",
    "__pycache__/**",
    "*.pyc",
    "target/**",
    ".venv/**",
    "venv/**",
    ".pytest_cache/**",
    ".mypy_cache/**",
    ".ruff_cache/**",
    "dist/**",
    "build/**",
    "*.tmp",
    ".DS_Store",
]

VALID_BACKUP_MODES = ("copy", "sync")
VALID_SCHEDULES = ("off", "hourly", "daily", "weekly")


def _xdg_path(env_var: str, fallback: Path) -> Path:
    val = os.environ.get(env_var, "").strip()
    if val:
        return Path(val).expanduser()
    return fallback


def config_dir() -> Path:
    return _xdg_path("XDG_CONFIG_HOME", Path.home() / ".config") / "lazydrive"


def state_dir() -> Path:
    return _xdg_path("XDG_STATE_HOME", Path.home() / ".local" / "state") / "lazydrive"


def cache_dir() -> Path:
    return _xdg_path("XDG_CACHE_HOME", Path.home() / ".cache") / "lazydrive"


def config_file() -> Path:
    return config_dir() / "config.toml"


def state_file() -> Path:
    return state_dir() / "state.json"


def vfs_cache_dir() -> Path:
    return cache_dir() / "vfs"


def logs_dir() -> Path:
    return cache_dir() / "logs"


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _toml_escape(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _toml_bool(value: bool) -> str:
    return "true" if value else "false"


@dataclass
class BackupEntry:
    source: str
    name: str
    mode: str = ""
    enabled: bool = True

    def expanded_source(self) -> Path:
        return Path(self.source).expanduser().resolve()


@dataclass
class AppConfig:
    remote_name: str = "gdrive"
    mount_point: str = "~/GoogleDrive"
    backup_root: str = "Backups"
    backup_mode: str = "copy"
    vfs_cache_mode: str = "writes"
    vfs_cache_max_size: str = "1G"
    vfs_cache_max_age: str = "1h"
    dir_cache_time: str = "5m"
    buffer_size: str = "16M"
    auto_bookmark_strata: bool = True
    notify_on_backup: bool = True
    schedule: str = "off"
    transfers: int = 8
    checkers: int = 16
    drive_chunk_size: str = "64M"
    drive_pacer_min_sleep: str = "10ms"
    drive_pacer_burst: int = 200
    excludes: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    backups: list[BackupEntry] = field(default_factory=list)

    def expanded_mount_point(self) -> Path:
        return Path(self.mount_point).expanduser()

    def to_toml(self) -> str:
        lines = [
            "# Configuração do lazydrive",
            f"remote_name = {_toml_escape(self.remote_name)}",
            f"mount_point = {_toml_escape(self.mount_point)}",
            f"backup_root = {_toml_escape(self.backup_root)}",
            f"backup_mode = {_toml_escape(self.backup_mode)}",
            f"vfs_cache_mode = {_toml_escape(self.vfs_cache_mode)}",
            f"vfs_cache_max_size = {_toml_escape(self.vfs_cache_max_size)}",
            f"vfs_cache_max_age = {_toml_escape(self.vfs_cache_max_age)}",
            f"dir_cache_time = {_toml_escape(self.dir_cache_time)}",
            f"buffer_size = {_toml_escape(self.buffer_size)}",
            f"auto_bookmark_strata = {_toml_bool(self.auto_bookmark_strata)}",
            f"notify_on_backup = {_toml_bool(self.notify_on_backup)}",
            f"schedule = {_toml_escape(self.schedule)}",
            f"transfers = {int(self.transfers)}",
            f"checkers = {int(self.checkers)}",
            f"drive_chunk_size = {_toml_escape(self.drive_chunk_size)}",
            f"drive_pacer_min_sleep = {_toml_escape(self.drive_pacer_min_sleep)}",
            f"drive_pacer_burst = {int(self.drive_pacer_burst)}",
            "excludes = [",
        ]
        for pat in self.excludes:
            lines.append(f"  {_toml_escape(pat)},")
        lines.append("]")
        for entry in self.backups:
            lines.extend(
                [
                    "",
                    "[[backups]]",
                    f"source = {_toml_escape(entry.source)}",
                    f"name = {_toml_escape(entry.name)}",
                    f"mode = {_toml_escape(entry.mode)}",
                    f"enabled = {_toml_bool(entry.enabled)}",
                ]
            )
        lines.append("")
        return "\n".join(lines)


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        num = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


def load_config() -> AppConfig:
    path = config_file()
    if not path.exists():
        return AppConfig()
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    backups = [
        BackupEntry(
            source=str(item.get("source", "")),
            name=str(item.get("name", "")),
            mode=str(item.get("mode", "")),
            enabled=bool(item.get("enabled", True)),
        )
        for item in raw.get("backups", [])
        if isinstance(item, dict) and item.get("source")
    ]
    excludes_raw = raw.get("excludes")
    excludes = (
        [str(x) for x in excludes_raw]
        if isinstance(excludes_raw, list)
        else list(DEFAULT_EXCLUDES)
    )
    backup_mode = str(raw.get("backup_mode", "copy"))
    if backup_mode not in VALID_BACKUP_MODES:
        backup_mode = "copy"
    schedule = str(raw.get("schedule", "off"))
    if schedule not in VALID_SCHEDULES:
        schedule = "off"

    return AppConfig(
        remote_name=str(raw.get("remote_name", "gdrive")),
        mount_point=str(raw.get("mount_point", "~/GoogleDrive")),
        backup_root=str(raw.get("backup_root", "Backups")),
        backup_mode=backup_mode,
        vfs_cache_mode=str(raw.get("vfs_cache_mode", "writes")),
        vfs_cache_max_size=str(raw.get("vfs_cache_max_size", "1G")),
        vfs_cache_max_age=str(raw.get("vfs_cache_max_age", "1h")),
        dir_cache_time=str(raw.get("dir_cache_time", "5m")),
        buffer_size=str(raw.get("buffer_size", "16M")),
        auto_bookmark_strata=bool(raw.get("auto_bookmark_strata", True)),
        notify_on_backup=bool(raw.get("notify_on_backup", True)),
        schedule=schedule,
        transfers=_clamp_int(raw.get("transfers"), 8, 1, 32),
        checkers=_clamp_int(raw.get("checkers"), 16, 1, 64),
        drive_chunk_size=str(raw.get("drive_chunk_size", "64M")),
        drive_pacer_min_sleep=str(raw.get("drive_pacer_min_sleep", "10ms")),
        drive_pacer_burst=_clamp_int(raw.get("drive_pacer_burst"), 200, 10, 1000),
        excludes=excludes,
        backups=backups,
    )


def save_config(config: AppConfig) -> Path:
    path = config_file()
    atomic_write_text(path, config.to_toml())
    return path


@dataclass
class AppState:
    last_backup_at: str | None = None
    last_backup_ok: bool | None = None
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)


def load_state() -> AppState:
    path = state_file()
    if not path.exists():
        return AppState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppState()
    if not isinstance(raw, dict):
        return AppState()
    return AppState(
        last_backup_at=raw.get("last_backup_at"),
        last_backup_ok=raw.get("last_backup_ok"),
        entries=dict(raw.get("entries", {})) if isinstance(raw.get("entries"), dict) else {},
        history=list(raw.get("history", []))[:20] if isinstance(raw.get("history"), list) else [],
    )


def save_state(state: AppState) -> Path:
    path = state_file()
    state.history = state.history[:20]
    atomic_write_text(path, json.dumps(asdict(state), indent=2, ensure_ascii=False) + "\n")
    return path
