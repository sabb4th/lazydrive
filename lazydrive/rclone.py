"""Wrapper leve para comandos rclone (auth, mount FUSE, quota, listagem e backup)."""

from __future__ import annotations

import collections
import json
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import strata
from .config import AppConfig, logs_dir, vfs_cache_dir

_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3})")
_VERSION_CACHE: dict[str, str | None] = {}


def _safe_resolve(path: Path) -> Path:
    expanded = Path(path).expanduser()
    try:
        return expanded.resolve()
    except OSError:
        return Path(os.path.abspath(str(expanded)))


def find_rclone() -> str | None:
    return shutil.which("rclone")


def find_fusermount() -> str | None:
    return shutil.which("fusermount3") or shutil.which("fusermount")


def rclone_version() -> str | None:
    rc_bin = find_rclone()
    if not rc_bin:
        return None
    if rc_bin in _VERSION_CACHE:
        return _VERSION_CACHE[rc_bin]
    try:
        proc = subprocess.run([rc_bin, "version"], capture_output=True, text=True, timeout=5)
        if proc.returncode == 0 and proc.stdout:
            ver = proc.stdout.splitlines()[0].strip()
            _VERSION_CACHE[rc_bin] = ver
            return ver
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def list_remotes() -> list[str]:
    rc_bin = find_rclone()
    if not rc_bin:
        return []
    try:
        proc = subprocess.run([rc_bin, "listremotes"], capture_output=True, text=True, timeout=5)
        if proc.returncode != 0:
            return []
        return [line.strip().rstrip(":") for line in proc.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.TimeoutExpired):
        return []


def is_authenticated(remote_name: str) -> bool:
    return remote_name in list_remotes()


def has_custom_client_id(remote_name: str) -> bool | None:
    rc_bin = find_rclone()
    if not rc_bin:
        return None
    try:
        proc = subprocess.run(
            [rc_bin, "config", "dump"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout)
        if not isinstance(data, dict) or remote_name not in data:
            return None
        section = data.get(remote_name)
        if not isinstance(section, dict):
            return None
        return bool(str(section.get("client_id", "")).strip())
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None


def auth_remote(
    remote_name: str,
    force: bool = False,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> tuple[bool, str]:
    rc_bin = find_rclone()
    if not rc_bin:
        return False, "rclone não encontrado. Instale com: sudo pacman -S rclone"

    exists = is_authenticated(remote_name)
    if exists and not force:
        cmd = [rc_bin, "config", "reconnect", f"{remote_name}:"]
    else:
        cmd = [rc_bin, "config", "create", remote_name, "drive", "scope=drive"]
        if client_id:
            cmd.append(f"client_id={client_id}")
        if client_secret:
            cmd.append(f"client_secret={client_secret}")

    try:
        proc = subprocess.run(cmd)
        if proc.returncode == 0:
            return True, f"Remote '{remote_name}' autenticado com sucesso."
        return False, f"Autenticação retornou código {proc.returncode}."
    except OSError as exc:
        return False, f"Erro ao executar rclone: {exc}"


def _decode_mount_path(raw: str) -> str:
    return _OCTAL_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 8)), raw)


def is_mounted(mount_point: Path) -> bool:
    resolved = str(_safe_resolve(mount_point))
    proc_mounts = Path("/proc/mounts")
    if proc_mounts.exists():
        try:
            for line in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and _decode_mount_path(parts[1]) == resolved:
                    return True
        except OSError:
            pass
    try:
        return os.path.ismount(resolved)
    except OSError:
        return False


def mount_drive(config: AppConfig, foreground: bool = False) -> tuple[bool, str]:
    rc_bin = find_rclone()
    if not rc_bin:
        return False, "rclone não encontrado. Instale com: sudo pacman -S rclone"
    if not find_fusermount():
        return False, "fusermount3/fusermount não encontrado. Instale fuse3."
    if not is_authenticated(config.remote_name):
        return (
            False,
            f"Remote '{config.remote_name}' não configurado. Execute: lazydrive auth",
        )

    mp = _safe_resolve(config.expanded_mount_point())
    if is_mounted(mp):
        if config.auto_bookmark_strata:
            strata.add_bookmark(mp, "Google Drive")
        return True, f"Google Drive já está montado em {mp}"

    try:
        mp.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return (
            False,
            f"Erro ao acessar ponto de montagem {mp} ({exc}). Tente: lazydrive umount --lazy",
        )

    vfs_dir = vfs_cache_dir()
    vfs_dir.mkdir(parents=True, exist_ok=True)
    log_dir = logs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "mount.log"

    cmd = [
        rc_bin,
        "mount",
        f"{config.remote_name}:",
        str(mp),
        "--vfs-cache-mode",
        config.vfs_cache_mode,
        "--vfs-cache-max-size",
        config.vfs_cache_max_size,
        "--vfs-cache-max-age",
        config.vfs_cache_max_age,
        "--dir-cache-time",
        config.dir_cache_time,
        "--buffer-size",
        config.buffer_size,
        "--cache-dir",
        str(vfs_dir),
        "--volname",
        "Google Drive",
        "--log-file",
        str(log_file),
        "--log-level",
        "INFO",
    ]

    if not foreground:
        cmd.extend(["--daemon", "--daemon-wait", "15s"])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        except subprocess.TimeoutExpired:
            return False, f"Timeout ao montar em {mp}. Veja {log_file}"
        except OSError as exc:
            return False, f"Erro ao executar rclone mount: {exc}"

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return False, f"Falha ao montar: {err or f'código {proc.returncode}'}"

        if config.auto_bookmark_strata:
            strata.add_bookmark(mp, "Google Drive")
        return True, f"Google Drive montado em {mp} (pronto no Strata)"

    if config.auto_bookmark_strata:
        strata.add_bookmark(mp, "Google Drive")
    try:
        proc = subprocess.run(cmd)
        if proc.returncode == 0:
            return True, f"Montagem em {mp} encerrada."
        return False, f"rclone mount encerrou com código {proc.returncode}."
    except OSError as exc:
        return False, f"Erro ao executar rclone mount: {exc}"


def umount_drive(mount_point: Path, lazy: bool = False) -> tuple[bool, str]:
    mp = _safe_resolve(mount_point)
    if not is_mounted(mp):
        return True, f"Já está desmontado ({mp})."

    fuse_bin = find_fusermount()
    if fuse_bin:
        cmd = [fuse_bin, "-u"]
        if lazy:
            cmd.append("-z")
        cmd.append(str(mp))
    elif shutil.which("umount"):
        cmd = ["umount"]
        if lazy:
            cmd.append("-l")
        cmd.append(str(mp))
    else:
        return False, "Nenhum utilitário de desmontagem (fusermount3/umount) encontrado."

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if proc.returncode == 0:
            return True, f"Desmontado com sucesso: {mp}"
        err = (proc.stderr or proc.stdout or "").strip()
        return False, f"Falha ao desmontar {mp}: {err or f'código {proc.returncode}'}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Erro ao desmontar {mp}: {exc}"


def get_quota(
    remote_name: str, timeout: float = 8.0, skip_auth_check: bool = False
) -> dict | None:
    rc_bin = find_rclone()
    if not rc_bin:
        return None
    if not skip_auth_check and not is_authenticated(remote_name):
        return None
    try:
        proc = subprocess.run(
            [rc_bin, "about", f"{remote_name}:", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            if isinstance(data, dict):
                return data
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        pass
    return None


def list_remote_dir(
    remote_name: str,
    subpath: str = "",
    timeout: float = 10.0,
    skip_auth_check: bool = False,
) -> tuple[list[dict], str | None]:
    rc_bin = find_rclone()
    if not rc_bin:
        return [], "rclone não encontrado."
    if not skip_auth_check and not is_authenticated(remote_name):
        return [], f"Remote '{remote_name}' não autenticado."

    clean = subpath.strip("/")
    target = f"{remote_name}:{clean}" if clean else f"{remote_name}:"
    try:
        proc = subprocess.run(
            [rc_bin, "lsjson", target],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return [], err or f"Erro lsjson ({proc.returncode})"
        items = json.loads(proc.stdout or "[]")
        if not isinstance(items, list):
            return [], "Resposta inesperada do rclone lsjson."
        items.sort(key=lambda x: (not bool(x.get("IsDir")), str(x.get("Name", "")).lower()))
        return items, None
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        return [], str(exc)


def build_backup_cmd(
    config: AppConfig,
    source: Path,
    target_name: str,
    mode: str | None = None,
    dry_run: bool = False,
) -> tuple[list[str], str, str]:
    rc_bin = find_rclone() or "rclone"
    effective_mode = mode if mode in ("copy", "sync") else config.backup_mode
    if effective_mode not in ("copy", "sync"):
        effective_mode = "copy"

    root = config.backup_root.strip("/")
    dest = f"{config.remote_name}:{root}/{target_name}" if root else f"{config.remote_name}:{target_name}"

    cmd = [rc_bin, effective_mode, str(source), dest]
    if effective_mode == "sync":
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        hist = (
            f"{config.remote_name}:{root}/_historico/{stamp}/{target_name}"
            if root
            else f"{config.remote_name}:_historico/{stamp}/{target_name}"
        )
        cmd.extend(["--backup-dir", hist])

    for pat in config.excludes:
        if pat:
            cmd.extend(["--exclude", pat])

    cmd.extend(
        [
            "--transfers",
            str(config.transfers),
            "--checkers",
            str(config.checkers),
            "--drive-chunk-size",
            config.drive_chunk_size,
            "--drive-upload-cutoff",
            "16M",
            "--drive-pacer-min-sleep",
            config.drive_pacer_min_sleep,
            "--drive-pacer-burst",
            str(config.drive_pacer_burst),
            "--use-mmap",
            "--fast-list",
            "--skip-links",
            "--stats",
            "2s",
            "--stats-one-line",
            "-v",
        ]
    )
    if dry_run:
        cmd.append("--dry-run")

    return cmd, dest, effective_mode


def run_streaming(
    cmd: list[str],
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[int, list[str]]:
    lines: collections.deque[str] = collections.deque(maxlen=2000)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None

    def _watcher() -> None:
        if cancel_event is None:
            return
        while proc.poll() is None:
            if cancel_event.wait(timeout=0.15):
                try:
                    proc.terminate()
                except OSError:
                    break
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                break

    watcher = threading.Thread(target=_watcher, daemon=True) if cancel_event else None
    if watcher:
        watcher.start()

    try:
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            lines.append(line)
            if on_line:
                on_line(line)
    finally:
        proc.stdout.close()
        rc = proc.wait()

    if cancel_event and cancel_event.is_set() and rc == 0:
        rc = 130
    return rc, list(lines)


def vfs_cache_size_bytes() -> int:
    vfs = vfs_cache_dir()
    if not vfs.exists():
        return 0
    total = 0
    for root, _, files in os.walk(vfs):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def human_bytes(num: int | float | None) -> str:
    if num is None or num < 0:
        return "-"
    val = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TiB"
