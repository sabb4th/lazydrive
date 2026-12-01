"""Integração com o gerenciador de arquivos Strata (GTK3 bookmarks + lançamento)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from threading import Thread

from .config import atomic_write_text
from .os_runner import DEFAULT_RUNNER, CommandRunner


def bookmarks_file() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "gtk-3.0" / "bookmarks"


def path_to_uri(path: Path) -> str:
    return Path(path).expanduser().resolve().as_uri()


def _line_uri(line: str) -> str:
    stripped = line.strip()
    if not stripped:
        return ""
    return stripped.split(None, 1)[0]


def has_bookmark(path: Path) -> bool:
    bm = bookmarks_file()
    if not bm.exists():
        return False
    target_uri = path_to_uri(path)
    for line in bm.read_text(encoding="utf-8", errors="replace").splitlines():
        if _line_uri(line) == target_uri:
            return True
    return False


def add_bookmark(path: Path, label: str = "Google Drive") -> bool:
    """Adiciona bookmark GTK de forma idempotente. Retorna True se alterou o arquivo."""
    bm = bookmarks_file()
    target_uri = path_to_uri(path)
    entry = f"{target_uri} {label}" if label else target_uri

    existing_lines: list[str] = []
    if bm.exists():
        existing_lines = bm.read_text(encoding="utf-8", errors="replace").splitlines()

    for line in existing_lines:
        if _line_uri(line) == target_uri:
            return False

    new_lines = [line for line in existing_lines if line.strip() != ""]
    new_lines.append(entry)
    atomic_write_text(bm, "\n".join(new_lines) + "\n")
    return True


def remove_bookmark(path: Path) -> bool:
    """Remove bookmark GTK correspondente ao caminho. Retorna True se removeu."""
    bm = bookmarks_file()
    if not bm.exists():
        return False
    target_uri = path_to_uri(path)
    existing_lines = bm.read_text(encoding="utf-8", errors="replace").splitlines()
    kept = [line for line in existing_lines if _line_uri(line) != target_uri]
    if len(kept) == len(existing_lines):
        return False
    content = ("\n".join(kept) + "\n") if kept else ""
    atomic_write_text(bm, content)
    return True


def open_in_strata(path: Path, runner: CommandRunner | None = None) -> tuple[bool, str]:
    """Abre o ponto de montagem no Strata (ou xdg-open como fallback)."""
    resolved = Path(path).expanduser().resolve()
    if not resolved.exists():
        return False, f"Pasta não existe: {resolved}"

    binary = shutil.which("strata") or shutil.which("xdg-open")
    if not binary:
        return False, "Nem 'strata' nem 'xdg-open' foram encontrados no PATH."

    active_runner = runner or DEFAULT_RUNNER
    try:
        if hasattr(active_runner, "popen"):
            process = active_runner.popen(
                [binary, str(resolved)],
                label="strata.open",
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            Thread(target=process.wait, daemon=True).start()
            return True, f"Aberto em {Path(binary).name}: {resolved}"
        rc = active_runner.run_interactive([binary, str(resolved)], label="strata.open")
        if rc == 0:
            return True, f"Aberto em {Path(binary).name}: {resolved}"
        return False, f"Falha ao abrir {Path(binary).name}: código {rc}"
    except OSError as exc:
        return False, f"Falha ao abrir {Path(binary).name}: {exc}"
