"""Configuração (TOML) e estado persistente (JSON) do lazydrive."""

from __future__ import annotations

import json
import os
import re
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

WEEKDAY_MAP = {
    "mon": "Mon",
    "monday": "Mon",
    "tue": "Tue",
    "tuesday": "Tue",
    "wed": "Wed",
    "wednesday": "Wed",
    "thu": "Thu",
    "thursday": "Thu",
    "fri": "Fri",
    "friday": "Fri",
    "sat": "Sat",
    "saturday": "Sat",
    "sun": "Sun",
    "sunday": "Sun",
}

RETENTION_DAYS_MIN = 0
RETENTION_DAYS_MAX = 36500
RETENTION_MAX_SNAPSHOTS_MIN = 0
RETENTION_MAX_SNAPSHOTS_MAX = 10000
LOCAL_HISTORY_LIMIT_MIN = 1
LOCAL_HISTORY_LIMIT_MAX = 10000

_INTERVAL_RE = re.compile(r"every:\s*(\d+)\s*([mhd])")
_TIME_ONLY_RE = re.compile(r"(\d{1,2}):(\d{2})")
_DAYS_TIME_RE = re.compile(r"(.+?)\s+(\d{1,2}):(\d{2})")
_BW_RATE_RE = re.compile(r"(?i)(\d+(?:\.\d+)?)([bkmgt])?")
_BW_TIMETABLE_TOK_RE = re.compile(r"(?i)(?:([a-z]{3})-)?(\d{1,2}):(\d{2}),(.+)")


def validate_schedule_spec(spec: str, allow_inherit: bool = False) -> str:
    if not isinstance(spec, str):
        raise ValueError("Agendamento inválido: esperado texto.")
    raw = spec.strip()
    if not raw:
        if allow_inherit:
            return ""
        raise ValueError(
            "Agendamento vazio. Use off, hourly, daily, weekly, every:<N><m|h|d> ou <Dias> <HH:MM>."
        )
    low = raw.lower()
    if low == "inherit":
        if allow_inherit:
            return ""
        raise ValueError("'inherit' é permitido apenas na configuração por pasta.")
    if low in VALID_SCHEDULES:
        return low

    m_int = _INTERVAL_RE.fullmatch(low)
    if m_int:
        n = int(m_int.group(1))
        unit = m_int.group(2)
        if n < 1:
            raise ValueError("Intervalo 'every:' deve ser >= 1.")
        return f"every:{n}{unit}"

    m_time = _TIME_ONLY_RE.fullmatch(raw)
    if m_time:
        hh = int(m_time.group(1))
        mm = int(m_time.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"Horário inválido no agendamento: '{raw}'.")
        return f"{hh:02d}:{mm:02d}"

    m_days = _DAYS_TIME_RE.fullmatch(raw)
    if m_days:
        days_part = m_days.group(1).strip()
        hh = int(m_days.group(2))
        mm = int(m_days.group(3))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"Horário inválido no agendamento: '{raw}'.")
        time_str = f"{hh:02d}:{mm:02d}"
        if days_part.lower() == "daily":
            return f"daily {time_str}"

        norm_tokens: list[str] = []
        for tok in days_part.split(","):
            piece = tok.strip()
            if not piece:
                raise ValueError(f"Dia inválido no agendamento: '{spec}'.")
            if ".." in piece:
                parts = piece.split("..")
                if len(parts) != 2:
                    raise ValueError(f"Intervalo de dias inválido: '{piece}'.")
                d1 = WEEKDAY_MAP.get(parts[0].strip().lower())
                d2 = WEEKDAY_MAP.get(parts[1].strip().lower())
                if not d1 or not d2:
                    raise ValueError(f"Dia da semana desconhecido em '{piece}'.")
                norm_tokens.append(f"{d1}..{d2}")
            else:
                d = WEEKDAY_MAP.get(piece.lower())
                if not d:
                    raise ValueError(f"Dia da semana desconhecido: '{piece}'.")
                norm_tokens.append(d)
        if not norm_tokens:
            raise ValueError(f"Agendamento inválido: '{spec}'.")
        return f"{','.join(norm_tokens)} {time_str}"

    raise ValueError(
        f"Agendamento inválido: '{spec}'. Use off, hourly, daily, weekly, every:<N><m|h|d> ou <Dias> <HH:MM>."
    )


def _valid_bw_rate(tok: str) -> str | None:
    m = _BW_RATE_RE.fullmatch(tok)
    if not m:
        return None
    try:
        if float(m.group(1)) <= 0:
            return None
    except ValueError:
        return None
    return tok


def validate_bwlimit_spec(spec: str) -> str:
    if not isinstance(spec, str):
        raise ValueError("Limite de banda inválido: esperado texto.")
    raw = spec.strip()
    if not raw:
        return ""
    if raw.lower() == "off":
        return "off"
    if _valid_bw_rate(raw) is not None:
        return raw

    tokens = raw.split()
    norm_tokens: list[str] = []
    for tok in tokens:
        m = _BW_TIMETABLE_TOK_RE.fullmatch(tok)
        if not m:
            raise ValueError(
                f"Limite de banda inválido: '{spec}'. Use ex.: '5M', 'off' ou '08:00,2M 22:00,off'."
            )
        day_raw, hh_s, mm_s, rate_raw = m.group(1), m.group(2), m.group(3), m.group(4)
        day_prefix = ""
        if day_raw:
            mapped = WEEKDAY_MAP.get(day_raw.lower())
            if not mapped:
                raise ValueError(f"Dia da semana inválido no timetable de banda: '{day_raw}'.")
            day_prefix = f"{mapped}-"
        hh, mm = int(hh_s), int(mm_s)
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"Horário inválido no timetable de banda: '{hh_s}:{mm_s}'.")
        if rate_raw.lower() == "off":
            rate_norm = "off"
        elif _valid_bw_rate(rate_raw) is not None:
            rate_norm = rate_raw
        else:
            raise ValueError(f"Taxa de banda inválida no timetable: '{rate_raw}'.")
        norm_tokens.append(f"{day_prefix}{hh:02d}:{mm:02d},{rate_norm}")

    if not norm_tokens:
        raise ValueError(f"Limite de banda inválido: '{spec}'.")
    return " ".join(norm_tokens)


def _parse_strict_int(val: int | str, field_name: str) -> int:
    if isinstance(val, bool):
        raise ValueError(f"{field_name} inválido: esperado número inteiro.")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} inválido: '{val}'.") from exc


def validate_retention_days(val: int | str) -> int:
    n = _parse_strict_int(val, "retention_days")
    if not (RETENTION_DAYS_MIN <= n <= RETENTION_DAYS_MAX):
        raise ValueError(
            f"retention_days deve estar entre {RETENTION_DAYS_MIN} e {RETENTION_DAYS_MAX}."
        )
    return n


def validate_retention_max_snapshots(val: int | str) -> int:
    n = _parse_strict_int(val, "retention_max_snapshots")
    if not (RETENTION_MAX_SNAPSHOTS_MIN <= n <= RETENTION_MAX_SNAPSHOTS_MAX):
        raise ValueError(
            f"retention_max_snapshots deve estar entre {RETENTION_MAX_SNAPSHOTS_MIN} e {RETENTION_MAX_SNAPSHOTS_MAX}."
        )
    return n


def validate_local_history_limit(val: int | str) -> int:
    n = _parse_strict_int(val, "local_history_limit")
    if not (LOCAL_HISTORY_LIMIT_MIN <= n <= LOCAL_HISTORY_LIMIT_MAX):
        raise ValueError(
            f"local_history_limit deve estar entre {LOCAL_HISTORY_LIMIT_MIN} e {LOCAL_HISTORY_LIMIT_MAX}."
        )
    return n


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
    schedule: str = ""
    excludes: list[str] = field(default_factory=list)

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
    bwlimit: str = ""
    bwlimit_file: str = ""
    mount_bwlimit: str = ""
    retention_days: int = 30
    retention_max_snapshots: int = 10
    auto_prune: bool = False
    local_history_limit: int = 100
    mouse_events: bool = True
    expand_focused_panel: bool = True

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
            f"bwlimit = {_toml_escape(self.bwlimit)}",
            f"bwlimit_file = {_toml_escape(self.bwlimit_file)}",
            f"mount_bwlimit = {_toml_escape(self.mount_bwlimit)}",
            f"retention_days = {int(self.retention_days)}",
            f"retention_max_snapshots = {int(self.retention_max_snapshots)}",
            f"auto_prune = {_toml_bool(self.auto_prune)}",
            f"local_history_limit = {int(self.local_history_limit)}",
            f"mouse_events = {_toml_bool(self.mouse_events)}",
            f"expand_focused_panel = {_toml_bool(self.expand_focused_panel)}",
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
                    f"schedule = {_toml_escape(entry.schedule)}",
                ]
            )
            if entry.excludes:
                lines.append("excludes = [")
                for pat in entry.excludes:
                    lines.append(f"  {_toml_escape(pat)},")
                lines.append("]")
            else:
                lines.append("excludes = []")
        lines.append("")
        return "\n".join(lines)


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(val, bool):
        return default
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

    backups: list[BackupEntry] = []
    for item in raw.get("backups", []):
        if not isinstance(item, dict) or not item.get("source"):
            continue
        raw_entry_sched = str(item.get("schedule", ""))
        try:
            entry_sched = validate_schedule_spec(raw_entry_sched, allow_inherit=True)
        except ValueError:
            entry_sched = ""
        raw_entry_ex = item.get("excludes")
        entry_excludes = (
            [str(x) for x in raw_entry_ex if str(x)]
            if isinstance(raw_entry_ex, list)
            else []
        )
        entry_mode = str(item.get("mode", ""))
        if entry_mode and entry_mode not in VALID_BACKUP_MODES:
            entry_mode = ""
        backups.append(
            BackupEntry(
                source=str(item.get("source", "")),
                name=str(item.get("name", "")),
                mode=entry_mode,
                enabled=bool(item.get("enabled", True)),
                schedule=entry_sched,
                excludes=entry_excludes,
            )
        )

    excludes_raw = raw.get("excludes")
    excludes = (
        [str(x) for x in excludes_raw]
        if isinstance(excludes_raw, list)
        else list(DEFAULT_EXCLUDES)
    )
    backup_mode = str(raw.get("backup_mode", "copy"))
    if backup_mode not in VALID_BACKUP_MODES:
        backup_mode = "copy"
    try:
        schedule = validate_schedule_spec(str(raw.get("schedule", "off")), allow_inherit=False)
    except ValueError:
        schedule = "off"

    try:
        bwlimit = validate_bwlimit_spec(str(raw.get("bwlimit", "")))
    except ValueError:
        bwlimit = ""
    try:
        mount_bwlimit = validate_bwlimit_spec(str(raw.get("mount_bwlimit", "")))
    except ValueError:
        mount_bwlimit = ""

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
        bwlimit=bwlimit,
        bwlimit_file=str(raw.get("bwlimit_file", "")).strip(),
        mount_bwlimit=mount_bwlimit,
        retention_days=_clamp_int(
            raw.get("retention_days"), 30, RETENTION_DAYS_MIN, RETENTION_DAYS_MAX
        ),
        retention_max_snapshots=_clamp_int(
            raw.get("retention_max_snapshots"),
            10,
            RETENTION_MAX_SNAPSHOTS_MIN,
            RETENTION_MAX_SNAPSHOTS_MAX,
        ),
        auto_prune=bool(raw.get("auto_prune", False)),
        local_history_limit=_clamp_int(
            raw.get("local_history_limit"),
            100,
            LOCAL_HISTORY_LIMIT_MIN,
            LOCAL_HISTORY_LIMIT_MAX,
        ),
        mouse_events=bool(raw.get("mouse_events", True)),
        expand_focused_panel=bool(raw.get("expand_focused_panel", True)),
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


def load_state(history_limit: int | None = None) -> AppState:
    path = state_file()
    if not path.exists():
        return AppState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppState()
    if not isinstance(raw, dict):
        return AppState()

    if history_limit is None:
        try:
            limit = load_config().local_history_limit
        except Exception:
            limit = 100
    else:
        limit = _clamp_int(history_limit, 100, LOCAL_HISTORY_LIMIT_MIN, LOCAL_HISTORY_LIMIT_MAX)

    return AppState(
        last_backup_at=raw.get("last_backup_at"),
        last_backup_ok=raw.get("last_backup_ok"),
        entries=dict(raw.get("entries", {})) if isinstance(raw.get("entries"), dict) else {},
        history=list(raw.get("history", []))[:limit] if isinstance(raw.get("history"), list) else [],
    )


def save_state(state: AppState, history_limit: int = 100) -> Path:
    path = state_file()
    limit = _clamp_int(
        100 if history_limit is None else history_limit,
        100,
        LOCAL_HISTORY_LIMIT_MIN,
        LOCAL_HISTORY_LIMIT_MAX,
    )
    state.history = state.history[:limit]
    atomic_write_text(path, json.dumps(asdict(state), indent=2, ensure_ascii=False) + "\n")
    return path
