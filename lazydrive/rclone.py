"""Wrapper leve para comandos rclone (auth, mount FUSE, quota, listagem, backup e _historico)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from . import strata
from .config import AppConfig, BackupEntry, logs_dir, vfs_cache_dir
from .os_runner import DEFAULT_RUNNER, CommandRunner

_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3})")
_VERSION_CACHE: dict[str, str | None] = {}
_HIST_STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}$")
_DIRECTORY_NOT_FOUND = 3


class RcloneError(RuntimeError):
    """Falha de execução ou resposta inválida de rclone."""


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


def _resolve_rclone_bin(runner: CommandRunner | None) -> str | None:
    rc_bin = find_rclone()
    if rc_bin:
        return rc_bin
    if runner is not None:
        return "rclone"
    return None


def rclone_version(runner: CommandRunner | None = None) -> str | None:
    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        return None
    if runner is None and rc_bin in _VERSION_CACHE:
        return _VERSION_CACHE[rc_bin]
    active_runner = runner or DEFAULT_RUNNER
    try:
        res = active_runner.run([rc_bin, "version"], timeout=5, label="rclone version")
        if res.returncode == 0 and res.stdout:
            ver = res.stdout.splitlines()[0].strip()
            if runner is None:
                _VERSION_CACHE[rc_bin] = ver
            return ver
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def list_remotes(runner: CommandRunner | None = None) -> list[str]:
    try:
        return _read_remotes(runner)
    except RcloneError:
        return []


def _read_remotes(runner: CommandRunner | None) -> list[str]:
    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        raise RcloneError("rclone não encontrado. Instale com: sudo pacman -S rclone")
    active_runner = runner or DEFAULT_RUNNER
    try:
        res = active_runner.run([rc_bin, "listremotes"], timeout=5, label="rclone listremotes")
    except subprocess.TimeoutExpired as exc:
        raise RcloneError("Tempo esgotado ao consultar os remotes do rclone.") from exc
    except OSError as exc:
        raise RcloneError(f"Erro ao consultar os remotes do rclone: {exc}") from exc
    if res.returncode != 0:
        raise RcloneError(f"Falha ao consultar os remotes do rclone: {res.error_detail}")
    return [line.strip().rstrip(":") for line in res.stdout.splitlines() if line.strip()]


def is_authenticated(remote_name: str, runner: CommandRunner | None = None) -> bool:
    return remote_name in list_remotes(runner=runner)


def remote_auth_error(remote_name: str, runner: CommandRunner | None = None) -> str | None:
    try:
        if remote_name in _read_remotes(runner):
            return None
    except RcloneError as exc:
        return str(exc)
    return f"Remote '{remote_name}' não autenticado. Execute: lazydrive auth"


def has_custom_client_id(
    remote_name: str, runner: CommandRunner | None = None
) -> bool | None:
    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        return None
    active_runner = runner or DEFAULT_RUNNER
    try:
        res = active_runner.run(
            [rc_bin, "config", "dump"],
            timeout=5,
            label="rclone config dump",
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        data = json.loads(res.stdout)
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
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        return False, "rclone não encontrado. Instale com: sudo pacman -S rclone"

    try:
        reconnect = not force and remote_name in _read_remotes(runner)
    except RcloneError as exc:
        return False, str(exc)
    if reconnect:
        cmd = [rc_bin, "config", "reconnect", f"{remote_name}:"]
    else:
        cmd = [rc_bin, "config", "create", remote_name, "drive", "scope=drive"]
        if client_id:
            cmd.append(f"client_id={client_id}")
        if client_secret:
            cmd.append(f"client_secret={client_secret}")

    active_runner = runner or DEFAULT_RUNNER
    try:
        rc = active_runner.run_interactive(cmd, label="rclone config")
        if rc == 0:
            return True, f"Remote '{remote_name}' autenticado com sucesso."
        return False, f"Autenticação retornou código {rc}."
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


def mount_drive(
    config: AppConfig,
    foreground: bool = False,
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        return False, "rclone não encontrado. Instale com: sudo pacman -S rclone"
    if runner is None and not find_fusermount():
        return False, "fusermount3/fusermount não encontrado. Instale fuse3."
    auth_error = remote_auth_error(config.remote_name, runner=runner)
    if auth_error:
        return False, auth_error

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
    log_file = logs_dir() / "mount.log"
    try:
        vfs_dir.mkdir(parents=True, exist_ok=True)
        log_file.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"Erro ao preparar cache ou log da montagem: {exc}"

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
    mbw = (config.mount_bwlimit or "").strip()
    if mbw and mbw.lower() != "off":
        cmd.extend(["--bwlimit", mbw])

    active_runner = runner or DEFAULT_RUNNER
    if not foreground:
        cmd.extend(["--daemon", "--daemon-wait", "15s"])
        try:
            res = active_runner.run(cmd, timeout=25, label="rclone mount")
        except subprocess.TimeoutExpired:
            return False, f"Timeout ao montar em {mp}. Veja {log_file}"
        except OSError as exc:
            return False, f"Erro ao executar rclone mount: {exc}"

        if res.returncode != 0:
            return False, f"Falha ao montar: {res.error_detail}"

        if config.auto_bookmark_strata:
            strata.add_bookmark(mp, "Google Drive")
        return True, f"Google Drive montado em {mp} (pronto no Strata)"

    if config.auto_bookmark_strata:
        strata.add_bookmark(mp, "Google Drive")
    try:
        rc = active_runner.run_interactive(cmd, label="rclone mount")
        if rc == 0:
            return True, f"Montagem em {mp} encerrada."
        return False, f"rclone mount encerrou com código {rc}."
    except OSError as exc:
        return False, f"Erro ao executar rclone mount: {exc}"


def umount_drive(
    mount_point: Path,
    lazy: bool = False,
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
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
    elif runner is not None:
        cmd = ["fusermount3", "-u"]
        if lazy:
            cmd.append("-z")
        cmd.append(str(mp))
    else:
        return False, "Nenhum utilitário de desmontagem (fusermount3/umount) encontrado."

    active_runner = runner or DEFAULT_RUNNER
    try:
        res = active_runner.run(cmd, timeout=15, label="umount")
        if res.returncode == 0:
            return True, f"Desmontado com sucesso: {mp}"
        return False, f"Falha ao desmontar {mp}: {res.error_detail}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Erro ao desmontar {mp}: {exc}"


def get_quota(
    remote_name: str,
    timeout: float = 8.0,
    skip_auth_check: bool = False,
    runner: CommandRunner | None = None,
) -> dict | None:
    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        return None
    if not skip_auth_check and not is_authenticated(remote_name, runner=runner):
        return None
    active_runner = runner or DEFAULT_RUNNER
    try:
        res = active_runner.run(
            [rc_bin, "about", f"{remote_name}:", "--json"],
            timeout=timeout,
            label="rclone about",
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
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
    runner: CommandRunner | None = None,
) -> tuple[list[dict], str | None]:
    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        return [], "rclone não encontrado."
    if not skip_auth_check:
        auth_error = remote_auth_error(remote_name, runner=runner)
        if auth_error:
            return [], auth_error

    clean = subpath.strip("/")
    if clean and (".." in PurePosixPath(clean).parts or "\\" in clean):
        return [], "Caminho remoto inválido."

    try:
        items = _list_json_dir(runner or DEFAULT_RUNNER, rc_bin, f"{remote_name}:{clean}", timeout)
    except RcloneError as exc:
        return [], str(exc)
    items.sort(key=lambda x: (not bool(x.get("IsDir")), str(x.get("Name", "")).lower()))
    return items, None


def _list_json_dir(
    runner: CommandRunner,
    executable: str,
    target: str,
    timeout: float,
    label: str = "rclone lsjson",
    missing_ok: bool = False,
) -> list[dict]:
    try:
        result = runner.run([executable, "lsjson", target], timeout=timeout, label=label)
    except subprocess.TimeoutExpired as exc:
        raise RcloneError(f"Tempo esgotado ao listar {target}.") from exc
    except OSError as exc:
        raise RcloneError(f"Falha ao listar {target}: {exc}") from exc

    if missing_ok and result.returncode == _DIRECTORY_NOT_FOUND:
        return []
    if result.returncode != 0:
        raise RcloneError(f"Falha ao listar {target}: {result.error_detail}")

    try:
        items = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RcloneError(f"Resposta inválida do rclone ao listar {target}.") from exc
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise RcloneError(f"Resposta inválida do rclone ao listar {target}.")
    return items


def backup_destination(cfg: AppConfig, entry: BackupEntry) -> tuple[str, str]:
    effective_mode = entry.mode if entry.mode in ("copy", "sync") else cfg.backup_mode
    if effective_mode not in ("copy", "sync"):
        effective_mode = "copy"

    root = cfg.backup_root.strip("/")
    dest = (
        f"{cfg.remote_name}:{root}/{entry.name}"
        if root
        else f"{cfg.remote_name}:{entry.name}"
    )
    return dest, effective_mode


def build_backup_cmd(
    cfg: AppConfig,
    entry: BackupEntry,
    dry_run: bool = False,
    bwlimit_override: str | None = None,
) -> list[str]:
    rc_bin = find_rclone() or "rclone"
    dest, effective_mode = backup_destination(cfg, entry)
    root = cfg.backup_root.strip("/")
    source = _safe_resolve(Path(entry.source))

    cmd = [rc_bin, effective_mode, str(source), dest]
    if effective_mode == "sync":
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        hist = (
            f"{cfg.remote_name}:{root}/_historico/{stamp}/{entry.name}"
            if root
            else f"{cfg.remote_name}:_historico/{stamp}/{entry.name}"
        )
        cmd.extend(["--backup-dir", hist])

    seen_excludes: set[str] = set()
    for pat in [*cfg.excludes, *entry.excludes]:
        if pat and pat not in seen_excludes:
            seen_excludes.add(pat)
            cmd.extend(["--exclude", pat])

    eff_bw = (bwlimit_override if bwlimit_override is not None else cfg.bwlimit).strip()
    if eff_bw and eff_bw.lower() != "off":
        cmd.extend(["--bwlimit", eff_bw])

    bw_file = (cfg.bwlimit_file or "").strip()
    if bw_file and bw_file.lower() != "off":
        cmd.extend(["--bwlimit-file", str(Path(bw_file).expanduser())])

    cmd.extend(
        [
            "--transfers",
            str(cfg.transfers),
            "--checkers",
            str(cfg.checkers),
            "--drive-chunk-size",
            cfg.drive_chunk_size,
            "--drive-upload-cutoff",
            "16M",
            "--drive-pacer-min-sleep",
            cfg.drive_pacer_min_sleep,
            "--drive-pacer-burst",
            str(cfg.drive_pacer_burst),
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

    return cmd


def run_streaming(
    cmd: list[str],
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    runner: CommandRunner | None = None,
    label: str = "rclone backup",
) -> tuple[int, list[str]]:
    active_runner = runner or DEFAULT_RUNNER
    return active_runner.run_streaming(
        cmd,
        on_line=on_line,
        cancel_event=cancel_event,
        label=label,
    )


def _historico_root_path(cfg: AppConfig) -> tuple[str, str]:
    remote = (cfg.remote_name or "").strip()
    if not remote or "/" in remote or "\\" in remote or ":" in remote or ".." in remote:
        raise ValueError(f"remote_name inválido para operações em _historico: '{cfg.remote_name}'.")
    root = (cfg.backup_root or "").strip("/")
    if not root:
        raise ValueError("backup_root não pode ser vazio para operações em _historico.")
    if "\\" in root or ":" in root or ".." in PurePosixPath(root).parts:
        raise ValueError(f"backup_root inválido (path traversal): '{cfg.backup_root}'.")
    sub = f"{root}/_historico"
    return f"{remote}:{sub}", sub


def _validate_historico_subpath(cfg: AppConfig, remote_uri: str) -> str:
    hist_uri, _ = _historico_root_path(cfg)
    prefix = hist_uri + "/"
    if not remote_uri.startswith(prefix):
        raise ValueError(f"Caminho fora do diretório _historico: '{remote_uri}'.")
    remainder = remote_uri[len(prefix) :]
    if (
        not remainder
        or "\\" in remainder
        or ":" in remainder
        or ".." in PurePosixPath(remainder).parts
    ):
        raise ValueError(f"Subcaminho inválido dentro de _historico: '{remote_uri}'.")
    return remote_uri


def list_historico_snapshots(
    cfg: AppConfig,
    folder_name: str | None = None,
    runner: CommandRunner | None = None,
) -> list[dict[str, Any]]:
    hist_uri, hist_sub = _historico_root_path(cfg)
    if folder_name is not None:
        if (
            not folder_name.strip()
            or "/" in folder_name
            or "\\" in folder_name
            or ":" in folder_name
            or ".." in folder_name
        ):
            raise ValueError(f"Nome de pasta inválido: '{folder_name}'.")

    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        raise RcloneError("rclone não encontrado.")
    auth_error = remote_auth_error(cfg.remote_name, runner=runner)
    if auth_error:
        raise RcloneError(auth_error)

    active_runner = runner or DEFAULT_RUNNER
    items = _list_json_dir(
        active_runner, rc_bin, hist_uri, timeout=15.0,
        label="rclone lsjson historico", missing_ok=True,
    )

    raw_snaps: list[tuple[str, datetime, str]] = []
    for item in items:
        if not item.get("IsDir"):
            continue
        name = str(item.get("Name", ""))
        if not _HIST_STAMP_RE.fullmatch(name):
            continue
        try:
            dt = datetime.strptime(name, "%Y-%m-%d_%H%M%S")
        except ValueError:
            continue
        raw_snaps.append((name, dt, str(item.get("ModTime", ""))))

    raw_snaps.sort(key=lambda x: x[0], reverse=True)

    snapshots: list[dict[str, Any]] = []
    for stamp, dt, mod_time in raw_snaps:
        if folder_name is not None:
            f_items = _list_json_dir(
                active_runner, rc_bin, f"{hist_uri}/{stamp}", timeout=10.0,
                label="rclone lsjson historico folder", missing_ok=True,
            )
            if not any(
                item.get("IsDir") and item.get("Name") == folder_name for item in f_items
            ):
                continue
            remote_path = f"{hist_sub}/{stamp}/{folder_name}"
        else:
            remote_path = f"{hist_sub}/{stamp}"

        snapshots.append(
            {
                "stamp": stamp,
                "timestamp": dt.isoformat(timespec="seconds"),
                "remote_path": remote_path,
                "mod_time": mod_time,
                "folder": folder_name,
            }
        )
    return snapshots


def restore_remote_path(
    cfg: AppConfig,
    remote_subpath: str,
    local_dest: str,
    dry_run: bool = False,
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
    clean_subpath = (remote_subpath or "").strip("/")
    if (
        not clean_subpath
        or "\\" in clean_subpath
        or ":" in clean_subpath
        or ".." in PurePosixPath(clean_subpath).parts
    ):
        raise ValueError(f"Caminho remoto inválido para restauração: '{remote_subpath}'.")

    if not (local_dest or "").strip():
        raise ValueError("Destino local vazio para restauração.")

    dest = _safe_resolve(Path(local_dest))
    mp = _safe_resolve(cfg.expanded_mount_point())
    if dest == mp or mp in dest.parents:
        raise ValueError(
            f"Não é permitido restaurar dentro do ponto de montagem FUSE: {dest}"
        )

    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        return False, "rclone não encontrado. Instale com: sudo pacman -S rclone"
    auth_error = remote_auth_error(cfg.remote_name, runner=runner)
    if auth_error:
        return False, auth_error

    cmd = [
        rc_bin,
        "copy",
        f"{cfg.remote_name}:{clean_subpath}",
        str(dest),
        "--transfers",
        str(cfg.transfers),
        "--checkers",
        str(cfg.checkers),
        "--stats-one-line",
        "-v",
    ]
    bw = (cfg.bwlimit or "").strip()
    if bw and bw.lower() != "off":
        cmd.extend(["--bwlimit", bw])
    if dry_run:
        cmd.append("--dry-run")

    active_runner = runner or DEFAULT_RUNNER
    try:
        if not dry_run:
            dest.mkdir(parents=True, exist_ok=True)
        res = active_runner.run(cmd, timeout=None, label="rclone restore")
    except OSError as exc:
        return False, f"Erro ao restaurar {clean_subpath}: {exc}"

    if res.returncode == 0:
        prefix = "[DRY-RUN] Restauração simulada" if dry_run else "Restaurado"
        return True, f"{prefix}: {cfg.remote_name}:{clean_subpath} -> {dest}"
    return False, f"Falha ao restaurar {clean_subpath}: {res.error_detail}"


def prune_historico_by_age(
    cfg: AppConfig,
    days: int,
    dry_run: bool = False,
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
    if isinstance(days, bool) or int(days) < 1:
        raise ValueError("Número de dias deve ser >= 1 para limpeza por idade.")
    days_int = int(days)
    hist_uri, _ = _historico_root_path(cfg)

    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        return False, "rclone não encontrado. Instale com: sudo pacman -S rclone"
    auth_error = remote_auth_error(cfg.remote_name, runner=runner)
    if auth_error:
        return False, auth_error

    active_runner = runner or DEFAULT_RUNNER
    del_cmd = [rc_bin, "delete", hist_uri, "--min-age", f"{days_int}d"]
    if dry_run:
        del_cmd.append("--dry-run")

    try:
        res_del = active_runner.run(del_cmd, timeout=120, label="rclone delete historico")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Erro ao limpar snapshots antigos: {exc}"

    if res_del.returncode != 0:
        return False, f"Falha ao limpar por idade: {res_del.error_detail}"

    rmdirs_cmd = [rc_bin, "rmdirs", hist_uri, "--leave-root"]
    if dry_run:
        rmdirs_cmd.append("--dry-run")
    try:
        res_rm = active_runner.run(rmdirs_cmd, timeout=60, label="rclone rmdirs historico")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Erro ao remover diretórios vazios em _historico: {exc}"

    if res_rm.returncode != 0:
        return False, f"Falha em rmdirs _historico: {res_rm.error_detail}"

    tag = "[DRY-RUN] " if dry_run else ""
    return True, f"{tag}Limpeza por idade (>{days_int}d) concluída em {hist_uri}."


def purge_historico_snapshot(
    cfg: AppConfig,
    snapshot_stamp: str,
    dry_run: bool = False,
    runner: CommandRunner | None = None,
) -> tuple[bool, str]:
    if not isinstance(snapshot_stamp, str) or not _HIST_STAMP_RE.fullmatch(snapshot_stamp.strip()):
        raise ValueError(f"Identificador de snapshot inválido: '{snapshot_stamp}'.")
    stamp = snapshot_stamp.strip()
    hist_uri, _ = _historico_root_path(cfg)
    target = _validate_historico_subpath(cfg, f"{hist_uri}/{stamp}")

    rc_bin = _resolve_rclone_bin(runner)
    if not rc_bin:
        return False, "rclone não encontrado. Instale com: sudo pacman -S rclone"
    auth_error = remote_auth_error(cfg.remote_name, runner=runner)
    if auth_error:
        return False, auth_error

    active_runner = runner or DEFAULT_RUNNER
    cmd = [rc_bin, "purge", target]
    if dry_run:
        cmd.append("--dry-run")

    try:
        res = active_runner.run(cmd, timeout=120, label="rclone purge snapshot")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Erro ao remover snapshot {stamp}: {exc}"

    if res.returncode != 0:
        return False, f"Falha ao remover snapshot {stamp}: {res.error_detail}"

    tag = "[DRY-RUN] " if dry_run else ""
    return True, f"{tag}Snapshot removido: {stamp}"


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
