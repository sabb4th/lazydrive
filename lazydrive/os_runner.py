"""Abstração de execução de comandos externos e histórico em memória (CommandLog)."""

from __future__ import annotations

import collections
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Protocol, runtime_checkable

CANCELLED_EXIT_CODE = 130
_CANCEL_GRACE_SECONDS = 3.0


@dataclass
class CmdResult:
    returncode: int
    stdout: str
    stderr: str
    duration_s: float

    @property
    def error_detail(self) -> str:
        return self.stderr.strip() or self.stdout.strip() or f"código {self.returncode}"


@dataclass
class CommandLogEntry:
    timestamp: str
    cmd: list[str]
    returncode: int
    duration_s: float
    label: str = ""


class CommandLog:
    """Ring buffer thread-safe para registrar comandos externos executados."""

    def __init__(self, maxlen: int = 200) -> None:
        self._lock = threading.Lock()
        self._entries: collections.deque[CommandLogEntry] = collections.deque(
            maxlen=max(1, maxlen)
        )

    def record(
        self,
        cmd: list[str],
        returncode: int,
        duration_s: float,
        label: str = "",
    ) -> CommandLogEntry:
        entry = CommandLogEntry(
            timestamp=datetime.now().isoformat(timespec="seconds"),
            cmd=[
                "client_secret=***" if arg.startswith("client_secret=") else arg
                for arg in cmd
            ],
            returncode=returncode,
            duration_s=round(max(0.0, duration_s), 3),
            label=label,
        )
        with self._lock:
            self._entries.append(entry)
        return entry

    def entries(self) -> list[CommandLogEntry]:
        with self._lock:
            return list(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


@runtime_checkable
class CommandRunner(Protocol):
    log: CommandLog

    def run(
        self,
        cmd: list[str],
        timeout: float | None = None,
        check: bool = False,
        label: str = "",
    ) -> CmdResult: ...

    def run_streaming(
        self,
        cmd: list[str],
        on_line: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        label: str = "",
    ) -> tuple[int, list[str]]: ...

    def run_interactive(self, cmd: list[str], label: str = "") -> int: ...


class SubprocessRunner:
    """Implementação padrão de CommandRunner usando subprocess."""

    def __init__(self, log: CommandLog | None = None) -> None:
        self.log: CommandLog = log if log is not None else CommandLog()

    def run(
        self,
        cmd: list[str],
        timeout: float | None = None,
        check: bool = False,
        label: str = "",
    ) -> CmdResult:
        started = time.monotonic()
        rc = 1
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                check=check,
            )
            rc = proc.returncode
            duration = round(time.monotonic() - started, 3)
            return CmdResult(
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                duration_s=duration,
            )
        except subprocess.CalledProcessError as exc:
            rc = exc.returncode
            raise
        except subprocess.TimeoutExpired:
            rc = 124
            raise
        except FileNotFoundError:
            rc = 127
            raise
        except OSError:
            rc = 1
            raise
        finally:
            self.log.record(cmd, rc, time.monotonic() - started, label=label)

    def run_streaming(
        self,
        cmd: list[str],
        on_line: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        label: str = "",
    ) -> tuple[int, list[str]]:
        if cancel_event is not None and cancel_event.is_set():
            return CANCELLED_EXIT_CODE, []

        started = time.monotonic()
        rc = 1
        lines: collections.deque[str] = collections.deque(maxlen=2000)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
            assert proc.stdout is not None
            finished = threading.Event()
            cancelled = False

            def _watcher() -> None:
                nonlocal cancelled
                assert cancel_event is not None
                while not finished.wait(timeout=0.1):
                    if not cancel_event.is_set():
                        continue
                    cancelled = _signal_process_group(proc.pid, signal.SIGTERM)
                    if cancelled and not finished.wait(timeout=_CANCEL_GRACE_SECONDS):
                        _signal_process_group(proc.pid, signal.SIGKILL)
                    return

            watcher = None
            try:
                if cancel_event is not None:
                    thread = threading.Thread(target=_watcher, daemon=True)
                    thread.start()
                    watcher = thread
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    lines.append(line)
                    if on_line:
                        on_line(line)
                rc = proc.wait()
            except KeyboardInterrupt:
                rc = CANCELLED_EXIT_CODE
                _signal_process_group(proc.pid, signal.SIGINT)
                try:
                    proc.wait(timeout=_CANCEL_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    _signal_process_group(proc.pid, signal.SIGKILL)
                    proc.wait()
                raise
            except BaseException:
                _signal_process_group(proc.pid, signal.SIGKILL)
                proc.wait()
                raise
            finally:
                proc.stdout.close()
                finished.set()
                if watcher:
                    watcher.join()

            if cancelled:
                rc = CANCELLED_EXIT_CODE
            return rc, list(lines)
        except FileNotFoundError:
            rc = 127
            raise
        except OSError:
            rc = 1
            raise
        finally:
            self.log.record(cmd, rc, time.monotonic() - started, label=label)

    def run_interactive(self, cmd: list[str], label: str = "") -> int:
        started = time.monotonic()
        rc = 1
        try:
            proc = subprocess.run(cmd)
            rc = proc.returncode
            return rc
        except FileNotFoundError:
            rc = 127
            raise
        except OSError:
            rc = 1
            raise
        finally:
            self.log.record(cmd, rc, time.monotonic() - started, label=label)

    def popen(self, cmd: list[str], label: str = "", **kwargs: Any) -> subprocess.Popen[Any]:
        started = time.monotonic()
        rc = 1
        try:
            proc = subprocess.Popen(cmd, **kwargs)
            rc = 0
            return proc
        except FileNotFoundError:
            rc = 127
            raise
        except OSError:
            rc = 1
            raise
        finally:
            self.log.record(cmd, rc, time.monotonic() - started, label=label)


def _signal_process_group(pid: int, sig: signal.Signals) -> bool:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return False
    return True


DEFAULT_RUNNER = SubprocessRunner()
