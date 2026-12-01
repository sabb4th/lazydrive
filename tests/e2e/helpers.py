"""Opaque-box E2E test harness, stateful PATH mocks, and headless FakeScreen for lazydrive."""

from __future__ import annotations

import collections
import contextlib
import curses
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterator

ROOT = Path(__file__).resolve().parent.parent.parent
BIN_LAZYDRIVE = ROOT / "bin" / "lazydrive"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_BOX_TL = ("╭", "┌", "+")
_BOX_TR = ("╮", "┐", "+")
_BOX_BL = ("╰", "└", "+")


_FAKE_COMMON_HEADER = f"#!{sys.executable}\n" + r'''import fcntl
import json
import os
import sys
import time
from pathlib import Path

STATE_FILE = Path(os.environ["MOCK_STATE_FILE"])
LOG_FILE = Path(os.environ["MOCK_CALL_LOG"])
LOCK_FILE = STATE_FILE.with_suffix(".lock")


def append_call(bin_name: str, argv: list[str]) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    entry = json.dumps({"bin": bin_name, "argv": argv, "ts": time.time()}, ensure_ascii=False)
    with open(LOCK_FILE, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(entry + "\n")
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def with_state(mutator):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            if STATE_FILE.exists():
                state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            else:
                state = {}
            res = mutator(state)
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, STATE_FILE)
            return res
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
'''

_FAKE_RCLONE_BODY = _FAKE_COMMON_HEADER + r'''
args = sys.argv[1:]
append_call("rclone", args)

if not args:
    sys.exit(0)


def norm_target(target: str) -> str:
    if ":" not in target:
        return target
    rem, rest = target.split(":", 1)
    rest = rest.strip("/")
    return f"{rem}:{rest}" if rest else f"{rem}:"


def check_forced_error(state: dict, subcmd: str) -> tuple[int, str] | None:
    rc_state = state.get("rclone", {})
    exit_codes = rc_state.get("exit_codes", {})
    errors = rc_state.get("errors", {})
    if subcmd in exit_codes:
        return int(exit_codes[subcmd]), str(errors.get(subcmd, f"mock error on {subcmd}"))
    for rule in rc_state.get("fail_targets", []):
        substr = str(rule.get("substr", ""))
        if substr and any(substr in a for a in args):
            return int(rule.get("code", 1)), str(rule.get("err", f"mock failure for {substr}"))
    return None


def handle(state: dict):
    rc = state.setdefault("rclone", {})
    sub = args[0]
    err = check_forced_error(state, sub)
    if err is not None:
        code, msg = err
        return code, "", msg

    if sub == "version":
        return 0, rc.get("version_str", "rclone v1.68.2-mock") + "\n", ""

    if sub == "listremotes":
        remotes = rc.get("remotes", {})
        out = "".join(f"{name}:\n" for name in remotes)
        return 0, out, ""

    if sub == "config":
        if len(args) >= 2 and args[1] == "dump":
            return 0, json.dumps(rc.get("remotes", {})) + "\n", ""
        if len(args) >= 4 and args[1] == "create":
            name = args[2]
            rtype = args[3]
            entry = {"type": rtype}
            for kv in args[4:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    entry[k] = v
            rc.setdefault("remotes", {})[name] = entry
            return 0, "", ""
        if len(args) >= 2 and args[1] == "reconnect":
            err2 = check_forced_error(state, "reconnect")
            if err2 is not None:
                return err2[0], "", err2[1]
            return 0, "", ""
        return 0, "", ""

    if sub == "about":
        return 0, json.dumps(rc.get("quota", {})) + "\n", ""

    if sub == "lsjson":
        target = None
        dirs_only = False
        recursive = False
        for a in args[1:]:
            if a == "--dirs-only":
                dirs_only = True
            elif a in ("-R", "--recursive"):
                recursive = True
            elif not a.startswith("-") and target is None:
                target = norm_target(a)
        if target is None:
            return 1, "", "missing target"

        tree = rc.get("lsjson", {})
        if target not in tree:
            return 3, "", f"Failed to lsjson: directory not found ({target})"

        if not recursive:
            items = list(tree.get(target, []))
        else:
            items = []
            base_prefix = target if target.endswith(":") else target + "/"

            def collect(cur_target: str, rel_prefix: str) -> None:
                for it in tree.get(cur_target, []):
                    copy_it = dict(it)
                    name = str(copy_it.get("Name", ""))
                    rel = f"{rel_prefix}/{name}".strip("/")
                    copy_it["Path"] = rel
                    items.append(copy_it)
                    if copy_it.get("IsDir"):
                        child_target = (
                            f"{cur_target}{name}" if cur_target.endswith(":") else f"{cur_target}/{name}"
                        )
                        if child_target in tree:
                            collect(child_target, rel)

            collect(target, "")

        if dirs_only:
            items = [it for it in items if it.get("IsDir")]
        return 0, json.dumps(items) + "\n", ""

    if sub == "mount":
        return 0, "", ""

    if sub in ("copy", "sync", "copyto"):
        pos = [a for a in args[1:] if not a.startswith("-")]
        # Skip flag values for known value flags so positional src/dest are accurate
        value_flags = {
            "--backup-dir", "--exclude", "--bwlimit", "--bwlimit-file",
            "--transfers", "--checkers", "--drive-chunk-size", "--drive-upload-cutoff",
            "--drive-pacer-min-sleep", "--drive-pacer-burst", "--stats", "--log-file",
            "--log-level", "--vfs-cache-mode", "--vfs-cache-max-size", "--vfs-cache-max-age",
            "--dir-cache-time", "--buffer-size", "--cache-dir", "--volname", "--daemon-wait",
        }
        positional = []
        skip_next = False
        for a in args[1:]:
            if skip_next:
                skip_next = False
                continue
            if a in value_flags:
                skip_next = True
                continue
            if a.startswith("-"):
                continue
            positional.append(a)

        dry_run = "--dry-run" in args
        if len(positional) >= 2 and ":" in positional[0] and ":" not in positional[1] and not dry_run:
            src = norm_target(positional[0])
            dest_dir = Path(positional[1])
            dest_dir.mkdir(parents=True, exist_ok=True)
            restore_map = rc.get("restore_files", {})
            written = 0
            for key, files in restore_map.items():
                nkey = norm_target(key)
                if src == nkey or nkey.startswith(src + "/") or src.startswith(nkey + "/"):
                    for rel_p, content in files.items():
                        out_p = dest_dir / rel_p
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        out_p.write_text(str(content), encoding="utf-8")
                        written += 1
            if written == 0:
                tree = rc.get("lsjson", {})
                # Materialize files listed under src in lsjson
                for k, entries in tree.items():
                    if k == src or k.startswith(src + "/"):
                        sub_rel = "" if k == src else k[len(src) + 1 :]
                        for it in entries:
                            if not it.get("IsDir"):
                                out_p = dest_dir / sub_rel / str(it.get("Name", "restored.txt"))
                                out_p.parent.mkdir(parents=True, exist_ok=True)
                                out_p.write_text(f"restored:{src}\n", encoding="utf-8")
                                written += 1
                if written == 0 and ":" in src:
                    # Single file restore or empty snapshot dir marker
                    fname = src.split("/")[-1] or "restored.txt"
                    (dest_dir / fname).write_text(f"restored:{src}\n", encoding="utf-8")

        if dry_run:
            return 0, "Transferred:        0 / 0, 100%, 0 B/s, ETA -\nChecks:           2 / 2, 100%\n", ""
        return 0, "Transferred:        2 / 2, 100%, 1.2 MiB/s, ETA 0s\n", ""

    if sub in ("purge", "delete", "deletefile", "rmdir", "rmdirs"):
        from datetime import datetime, timedelta, timezone
        import re as _re

        dry_run = "--dry-run" in args
        leave_root = "--leave-root" in args
        min_age_td = None
        for idx_a, a in enumerate(args):
            if a == "--min-age" and idx_a + 1 < len(args):
                m_age = _re.match(r"^(\d+)([dhm])$", args[idx_a + 1].strip())
                if m_age:
                    val_n = int(m_age.group(1))
                    unit_c = m_age.group(2)
                    if unit_c == "d":
                        min_age_td = timedelta(days=val_n)
                    elif unit_c == "h":
                        min_age_td = timedelta(hours=val_n)
                    else:
                        min_age_td = timedelta(minutes=val_n)

        skip_next = False
        targets = []
        for a in args[1:]:
            if skip_next:
                skip_next = False
                continue
            if a == "--min-age":
                skip_next = True
                continue
            if a.startswith("-"):
                continue
            targets.append(norm_target(a))

        if not dry_run and targets:
            tree = rc.setdefault("lsjson", {})
            now_utc = datetime.now(timezone.utc)

            def _is_older_than(mod_str: str, stamp_hint: str) -> bool:
                if min_age_td is None:
                    return True
                dt = None
                if mod_str:
                    try:
                        dt = datetime.fromisoformat(mod_str.replace("Z", "+00:00"))
                    except ValueError:
                        dt = None
                if dt is None:
                    m_st = _re.search(r"(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})(\d{2})", stamp_hint)
                    if m_st:
                        dt = datetime.strptime(
                            f"{m_st.group(1)}_{m_st.group(2)}{m_st.group(3)}{m_st.group(4)}",
                            "%Y-%m-%d_%H%M%S",
                        ).replace(tzinfo=timezone.utc)
                if dt is None:
                    return False
                return (now_utc - dt) >= min_age_td

            if sub == "delete" and min_age_td is not None:
                for t in targets:
                    for k in list(tree.keys()):
                        if k == t or k.startswith(t + "/"):
                            kept_items = []
                            for it in tree[k]:
                                if it.get("IsDir"):
                                    kept_items.append(it)
                                elif not _is_older_than(str(it.get("ModTime", "")), f"{k}/{it.get('Name', '')}"):
                                    kept_items.append(it)
                            tree[k] = kept_items
                    # Remove empty snapshot subdirs only if rmdirs is run, or prune files inside
            elif sub == "rmdirs":
                for t in targets:
                    # Remove empty subdirectories under t (keep t if leave_root)
                    changed = True
                    while changed:
                        changed = False
                        for k in sorted(list(tree.keys()), key=len, reverse=True):
                            if not k.startswith(t + "/"):
                                continue
                            if tree[k]:
                                continue
                            # Empty dir k: remove it and unlink from parent
                            tree.pop(k, None)
                            rem, rest = k.split(":", 1)
                            parent_rest, child_name = rest.rsplit("/", 1)
                            parent_key = f"{rem}:{parent_rest}"
                            if parent_key in tree:
                                tree[parent_key] = [
                                    it for it in tree[parent_key] if it.get("Name") != child_name
                                ]
                            changed = True
                    if not leave_root and t in tree and not tree[t]:
                        tree.pop(t, None)
            else:
                for t in targets:
                    to_del = [k for k in list(tree.keys()) if k == t or k.startswith(t + "/")]
                    for k in to_del:
                        tree.pop(k, None)
                    if ":" in t:
                        rem, rest = t.split(":", 1)
                        if "/" in rest:
                            parent_rest, child_name = rest.rsplit("/", 1)
                            parent_key = f"{rem}:{parent_rest}"
                        else:
                            parent_key = f"{rem}:"
                            child_name = rest
                        if parent_key in tree:
                            tree[parent_key] = [
                                it for it in tree[parent_key] if it.get("Name") != child_name
                            ]
        return 0, "", ""

    return 0, "", ""


code, out, err = with_state(handle)
if out:
    sys.stdout.write(out)
if err:
    sys.stderr.write(err + ("" if err.endswith("\n") else "\n"))
sys.exit(code)
'''

_FAKE_SYSTEMCTL_BODY = _FAKE_COMMON_HEADER + r'''
args = sys.argv[1:]
append_call("systemctl", args)


def handle(state: dict):
    sd = state.setdefault("systemctl", {})
    available = bool(sd.get("available", True))
    fail_cmds = sd.get("fail_cmds", {})
    enabled = set(sd.get("enabled_units", []))
    active = set(sd.get("active_units", []))
    next_runs = sd.get("next_runs", {})

    clean = [a for a in args if a != "--user"]
    if not clean:
        return 0, "", ""

    if clean[0] == "--version":
        if not available:
            return 1, "", "System has not been booted with systemd as init system (PID 1)."
        return 0, "systemd 256 (256.8-1-arch)\n", ""

    sub = clean[0]
    if sub in fail_cmds:
        return int(fail_cmds[sub]), "", f"mock systemctl failure on {sub}"

    if not available and sub in ("daemon-reload", "enable", "disable", "start", "stop", "show"):
        return 1, "", "Failed to connect to user scope bus: No medium found"

    if sub == "daemon-reload":
        return 0, "", ""

    if sub == "enable":
        now = "--now" in clean[1:]
        units = [a for a in clean[1:] if not a.startswith("-")]
        for u in units:
            enabled.add(u)
            if now:
                active.add(u)
        sd["enabled_units"] = sorted(enabled)
        sd["active_units"] = sorted(active)
        return 0, "", ""

    if sub == "disable":
        now = "--now" in clean[1:]
        units = [a for a in clean[1:] if not a.startswith("-")]
        for u in units:
            enabled.discard(u)
            if now:
                active.discard(u)
        sd["enabled_units"] = sorted(enabled)
        sd["active_units"] = sorted(active)
        return 0, "", ""

    if sub == "is-enabled":
        u = next((a for a in clean[1:] if not a.startswith("-")), "")
        ok = u in enabled
        return (0 if ok else 1), ("enabled\n" if ok else "disabled\n"), ""

    if sub == "is-active":
        u = next((a for a in clean[1:] if not a.startswith("-")), "")
        ok = u in active
        return (0 if ok else 3), ("active\n" if ok else "inactive\n"), ""

    if sub == "show":
        units = [a for a in clean[1:] if not a.startswith("-")]
        blocks = []
        for u in units:
            is_act = u in active
            is_en = u in enabled
            nxt = next_runs.get(u, "Tue 2026-12-01 03:00:00") if is_act else ""
            blocks.append(
                f"Id={u}\n"
                f"ActiveState={'active' if is_act else 'inactive'}\n"
                f"UnitFileState={'enabled' if is_en else 'disabled'}\n"
                f"NextElapseUSecRealtime={nxt}"
            )
        return 0, "\n\n".join(blocks) + ("\n" if blocks else ""), ""

    return 0, "", ""


code, out, err = with_state(handle)
if out:
    sys.stdout.write(out)
if err:
    sys.stderr.write(err + ("" if err.endswith("\n") else "\n"))
sys.exit(code)
'''


def _make_simple_bin_script(bin_name: str) -> str:
    return (
        _FAKE_COMMON_HEADER
        + f'''
args = sys.argv[1:]
append_call({bin_name!r}, args)

def handle(state: dict):
    codes = state.get("simple_exit_codes", {{}})
    return int(codes.get({bin_name!r}, 0)), "", ""

code, _, _ = with_state(handle)
sys.exit(code)
'''
    )


class E2EHarness:
    """Isolated XDG/HOME/PATH test harness with stateful fake external binaries."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.config_home = self.base / "config"
        self.state_home = self.base / "state"
        self.cache_home = self.base / "cache"
        self.fake_bin = self.base / "fake_bin"
        self.mock_state_file = self.base / "mock_state.json"
        self.mock_call_log = self.base / "mock_calls.jsonl"

        for d in (self.home, self.config_home, self.state_home, self.cache_home, self.fake_bin):
            d.mkdir(parents=True, exist_ok=True)

        self._bin_scripts: dict[str, str] = {
            "rclone": _FAKE_RCLONE_BODY,
            "systemctl": _FAKE_SYSTEMCTL_BODY,
            "fusermount3": _make_simple_bin_script("fusermount3"),
            "strata": _make_simple_bin_script("strata"),
            "xdg-open": _make_simple_bin_script("xdg-open"),
            "notify-send": _make_simple_bin_script("notify-send"),
        }
        for name in self._bin_scripts:
            self.restore_fake_bin(name)

        self._init_default_mock_state()

        base_path = os.environ.get("PATH", "/usr/bin:/bin")
        self.env: dict[str, str] = dict(os.environ)
        self.env.update(
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.config_home),
                "XDG_STATE_HOME": str(self.state_home),
                "XDG_CACHE_HOME": str(self.cache_home),
                "PATH": f"{self.fake_bin}:{base_path}",
                "MOCK_STATE_FILE": str(self.mock_state_file),
                "MOCK_CALL_LOG": str(self.mock_call_log),
                "LC_ALL": "C.UTF-8",
                "LANG": "C.UTF-8",
            }
        )

    def _init_default_mock_state(self) -> None:
        default_state = {
            "rclone": {
                "version_str": "rclone v1.68.2-mock",
                "remotes": {
                    "gdrive": {"type": "drive", "client_id": "", "client_secret": ""},
                },
                "quota": {
                    "total": 15 * 1024**3,
                    "used": 3 * 1024**3,
                    "free": 12 * 1024**3,
                },
                "lsjson": {
                    "gdrive:": [
                        {
                            "Path": "Backups",
                            "Name": "Backups",
                            "Size": -1,
                            "ModTime": "2026-11-30T06:00:00Z",
                            "IsDir": True,
                        }
                    ],
                    "gdrive:Backups": [],
                },
                "restore_files": {},
                "exit_codes": {},
                "errors": {},
                "fail_targets": [],
            },
            "systemctl": {
                "available": True,
                "enabled_units": [],
                "active_units": [],
                "next_runs": {},
                "fail_cmds": {},
            },
            "simple_exit_codes": {},
        }
        self.mock_state_file.write_text(
            json.dumps(default_state, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def cleanup(self) -> None:
        self._tmp.cleanup()

    @contextlib.contextmanager
    def activate_env(self, extra: dict[str, str] | None = None) -> Iterator[None]:
        old_env = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        if extra:
            os.environ.update(extra)
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def restore_fake_bin(self, name: str) -> Path:
        script = self._bin_scripts[name]
        p = self.fake_bin / name
        p.write_text(script, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return p

    def remove_fake_bin(self, name: str) -> None:
        p = self.fake_bin / name
        if p.exists():
            p.unlink()

    def make_folder(self, rel_or_abs: str | Path, files: dict[str, str] | None = None) -> Path:
        p = Path(rel_or_abs)
        if not p.is_absolute():
            p = self.home / p
        p.mkdir(parents=True, exist_ok=True)
        for rel, content in (files or {"nota.txt": "conteudo inicial\n"}).items():
            fp = p / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
        return p

    def run_cli(
        self,
        *args: str,
        env_overrides: dict[str, str] | None = None,
        direct_shebang: bool = False,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if env_overrides:
            env.update(env_overrides)
        cmd = [str(BIN_LAZYDRIVE), *args] if direct_shebang else [sys.executable, str(BIN_LAZYDRIVE), *args]
        return subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(ROOT),
        )

    def calls(self, bin_name: str | None = None) -> list[dict[str, Any]]:
        if not self.mock_call_log.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self.mock_call_log.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            if bin_name is None or item.get("bin") == bin_name:
                out.append(item)
        return out

    def clear_calls(self) -> None:
        if self.mock_call_log.exists():
            self.mock_call_log.unlink()

    def wait_for_call(
        self, bin_name: str, min_count: int = 1, timeout: float = 2.5
    ) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = self.calls(bin_name)
            if len(found) >= min_count:
                return found
            time.sleep(0.02)
        return self.calls(bin_name)

    def read_mock_state(self) -> dict[str, Any]:
        return json.loads(self.mock_state_file.read_text(encoding="utf-8"))

    def update_mock_state(self, fn: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        state = self.read_mock_state()
        fn(state)
        self.mock_state_file.write_text(
            json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return state

    def set_rclone_remotes(self, remotes: dict[str, dict[str, Any]]) -> None:
        self.update_mock_state(lambda s: s["rclone"].__setitem__("remotes", remotes))

    def set_rclone_client_id(self, remote: str, client_id: str) -> None:
        def _mut(s: dict[str, Any]) -> None:
            s["rclone"]["remotes"].setdefault(remote, {"type": "drive"})["client_id"] = client_id

        self.update_mock_state(_mut)

    def set_rclone_exit_code(self, key: str, code: int | None, err: str = "") -> None:
        def _mut(s: dict[str, Any]) -> None:
            ec = s["rclone"].setdefault("exit_codes", {})
            er = s["rclone"].setdefault("errors", {})
            if code is None:
                ec.pop(key, None)
                er.pop(key, None)
            else:
                ec[key] = code
                er[key] = err or f"mock error on {key}"

        self.update_mock_state(_mut)

    def add_rclone_fail_target(self, substr: str, code: int = 1, err: str = "mock target failure") -> None:
        self.update_mock_state(
            lambda s: s["rclone"].setdefault("fail_targets", []).append(
                {"substr": substr, "code": code, "err": err}
            )
        )

    def set_systemd_available(self, available: bool) -> None:
        self.update_mock_state(lambda s: s["systemctl"].__setitem__("available", available))

    def set_systemd_fail_cmd(self, cmd: str, code: int | None) -> None:
        def _mut(s: dict[str, Any]) -> None:
            fc = s["systemctl"].setdefault("fail_cmds", {})
            if code is None:
                fc.pop(cmd, None)
            else:
                fc[cmd] = code

        self.update_mock_state(_mut)

    def seed_lsjson(self, tree: dict[str, list[dict[str, Any]]]) -> None:
        def _mut(s: dict[str, Any]) -> None:
            s["rclone"].setdefault("lsjson", {}).update(tree)

        self.update_mock_state(_mut)

    def seed_restore_files(self, mapping: dict[str, dict[str, str]]) -> None:
        def _mut(s: dict[str, Any]) -> None:
            s["rclone"].setdefault("restore_files", {}).update(mapping)

        self.update_mock_state(_mut)

    def seed_historico(
        self,
        snapshots: dict[str, dict[str, dict[str, str]]],
        root: str = "Backups",
        remote: str = "gdrive",
        modtime_by_ts: dict[str, str] | None = None,
    ) -> None:
        """Seed `_historico/<timestamp>/<folder>/<file>` into fake rclone lsjson + restore_files.

        `snapshots`: {timestamp_str: {folder_name: {rel_file: content}}}
        """
        root_clean = root.strip("/")
        hist_key = f"{remote}:{root_clean}/_historico" if root_clean else f"{remote}:_historico"

        def _mut(s: dict[str, Any]) -> None:
            tree = s["rclone"].setdefault("lsjson", {})
            restore = s["rclone"].setdefault("restore_files", {})

            # Ensure Backups parent lists _historico
            parent_key = f"{remote}:{root_clean}" if root_clean else f"{remote}:"
            parent_list = tree.setdefault(parent_key, [])
            if not any(it.get("Name") == "_historico" for it in parent_list):
                parent_list.append(
                    {
                        "Path": "_historico",
                        "Name": "_historico",
                        "Size": -1,
                        "ModTime": "2026-11-30T00:00:00Z",
                        "IsDir": True,
                    }
                )

            hist_entries = []
            for ts, folders in snapshots.items():
                iso_mt = (modtime_by_ts or {}).get(ts)
                if not iso_mt:
                    # Convert YYYY-MM-DD_HHMMSS to ISO if possible
                    m = re.match(r"^(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})(\d{2})$", ts)
                    iso_mt = f"{m.group(1)}T{m.group(2)}:{m.group(3)}:{m.group(4)}Z" if m else "2026-11-30T00:00:00Z"

                hist_entries.append(
                    {"Path": ts, "Name": ts, "Size": -1, "ModTime": iso_mt, "IsDir": True}
                )
                ts_key = f"{hist_key}/{ts}"
                ts_entries = []
                for folder_name, files in folders.items():
                    ts_entries.append(
                        {
                            "Path": folder_name,
                            "Name": folder_name,
                            "Size": -1,
                            "ModTime": iso_mt,
                            "IsDir": True,
                        }
                    )
                    folder_key = f"{ts_key}/{folder_name}"
                    tree[folder_key] = [
                        {
                            "Path": fname,
                            "Name": fname,
                            "Size": len(content.encode("utf-8")),
                            "ModTime": iso_mt,
                            "IsDir": False,
                        }
                        for fname, content in files.items()
                    ]
                    restore[folder_key] = dict(files)
                tree[ts_key] = ts_entries
            tree[hist_key] = hist_entries

        self.update_mock_state(_mut)

    def config_path(self) -> Path:
        return self.config_home / "lazydrive" / "config.toml"

    def state_path(self) -> Path:
        return self.state_home / "lazydrive" / "state.json"

    def read_config_toml(self) -> dict[str, Any]:
        p = self.config_path()
        if not p.exists():
            return {}
        return tomllib.loads(p.read_text(encoding="utf-8"))

    def write_config_toml(self, content: str) -> Path:
        p = self.config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def read_state_json(self) -> dict[str, Any]:
        p = self.state_path()
        if not p.exists():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    def write_state_json(self, data: dict[str, Any]) -> Path:
        p = self.state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return p

    def systemd_unit(self, name: str) -> Path:
        return self.config_home / "systemd" / "user" / name

    def bookmarks_path(self) -> Path:
        return self.config_home / "gtk-3.0" / "bookmarks"

    def backup_log_path(self) -> Path:
        return self.cache_home / "lazydrive" / "logs" / "backup.log"


# ---------------------------------------------------------------------------
# Headless TUI FakeScreen, Mouse Queue & Opaque-Box Screen-Scraping Helpers
# ---------------------------------------------------------------------------


class E2EFakeScreen:
    """2D (char, attr) curses window mock with strict bounds & bottom-right cell checks."""

    def __init__(self, height: int = 34, width: int = 110) -> None:
        self.height = height
        self.width = width
        self.cells: list[list[str]] = [[" " for _ in range(width)] for _ in range(height)]
        self.attrs: list[list[int]] = [[0 for _ in range(width)] for _ in range(height)]
        self.cursor_yx: tuple[int, int] = (0, 0)
        self.input_queue: collections.deque[int | str] = collections.deque()
        self.timeout_ms: int = -1
        self.keypad_enabled: bool = False
        self.refresh_count: int = 0
        self.oob_attempts: list[str] = []

    def getmaxyx(self) -> tuple[int, int]:
        return self.height, self.width

    def erase(self) -> None:
        for y in range(self.height):
            for x in range(self.width):
                self.cells[y][x] = " "
                self.attrs[y][x] = 0

    def clear(self) -> None:
        self.erase()

    def refresh(self) -> None:
        self.refresh_count += 1

    def noutrefresh(self) -> None:
        self.refresh_count += 1

    def timeout(self, ms: int) -> None:
        self.timeout_ms = ms

    def nodelay(self, flag: bool) -> None:
        self.timeout_ms = 0 if flag else -1

    def keypad(self, flag: bool) -> None:
        self.keypad_enabled = bool(flag)

    def scrollok(self, _flag: bool) -> None:
        pass

    def move(self, y: int, x: int) -> None:
        if y < 0 or y >= self.height or x < 0 or x >= self.width:
            msg = f"move OOB ({y}, {x}) in ({self.height}, {self.width})"
            self.oob_attempts.append(msg)
            raise curses.error(msg)
        self.cursor_yx = (y, x)

    @staticmethod
    def _display_width(text: str) -> int:
        return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text)

    def addstr(self, *args: Any) -> None:
        # Support addstr(text, [attr]) or addstr(y, x, text, [attr])
        if len(args) in (1, 2) and isinstance(args[0], str):
            y, x = self.cursor_yx
            text = args[0]
            attr = int(args[1]) if len(args) == 2 else 0
        elif len(args) in (3, 4):
            y, x, text = int(args[0]), int(args[1]), str(args[2])
            attr = int(args[3]) if len(args) == 4 else 0
        else:
            raise TypeError(f"Unsupported addstr signature: {args!r}")

        if y < 0 or y >= self.height or x < 0 or x >= self.width:
            msg = f"addstr OOB start ({y}, {x}) in ({self.height}, {self.width})"
            self.oob_attempts.append(msg)
            raise curses.error(msg)
        if not text:
            return
        disp_w = self._display_width(text)
        if x + disp_w > self.width:
            msg = (
                f"addstr horizontal overflow at y={y}, x={x}, "
                f"disp_w={disp_w} > width={self.width}"
            )
            self.oob_attempts.append(msg)
            raise curses.error(msg)
        if y == self.height - 1 and x + disp_w == self.width:
            msg = f"addwstr() returned ERR (bottom-right cell at {y}, {self.width - 1})"
            self.oob_attempts.append(msg)
            raise curses.error(msg)

        col = x
        for ch in text:
            cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
            self.cells[y][col] = ch
            self.attrs[y][col] = attr
            if cw == 2 and col + 1 < self.width:
                self.cells[y][col + 1] = " "
                self.attrs[y][col + 1] = attr
            col += cw
        self.cursor_yx = (y, min(self.width - 1, x + disp_w))

    def addch(self, y: int, x: int, ch: int | str, attr: int = 0) -> None:
        s = chr(ch) if isinstance(ch, int) else str(ch)
        self.addstr(y, x, s[:1], attr)

    def resize(self, new_h: int, new_w: int) -> None:
        self.height = new_h
        self.width = new_w
        self.cells = [[" " for _ in range(new_w)] for _ in range(new_h)]
        self.attrs = [[0 for _ in range(new_w)] for _ in range(new_h)]
        self.cursor_yx = (0, 0)

    def push_keys(self, *keys: int | str) -> None:
        self.input_queue.extend(keys)

    def getch(self) -> int:
        if not self.input_queue:
            return -1
        item = self.input_queue.popleft()
        return item if isinstance(item, int) else ord(item[0])

    def get_wch(self) -> int | str:
        if not self.input_queue:
            raise curses.error("no input")
        return self.input_queue.popleft()

    # --- Inspection helpers ---

    def row_text(self, y: int) -> str:
        if y < 0 or y >= self.height:
            return ""
        return "".join(self.cells[y])

    def screen_text(self) -> str:
        return "\n".join(self.row_text(y) for y in range(self.height))

    def attr_at(self, y: int, x: int) -> int:
        return self.attrs[y][x]

    def row_has_attr(self, y: int, x_start: int, x_end: int, attr_mask: int) -> bool:
        x0 = max(0, x_start)
        x1 = min(self.width, x_end)
        for x in range(x0, x1):
            if (self.attrs[y][x] & attr_mask) == attr_mask:
                return True
        return False

    def find_text(
        self,
        needle: str,
        y_range: range | None = None,
        x_range: range | None = None,
    ) -> tuple[int, int] | None:
        ys = y_range if y_range is not None else range(self.height)
        for y in ys:
            if y < 0 or y >= self.height:
                continue
            row = self.row_text(y)
            start_x = x_range.start if x_range is not None else 0
            end_x = x_range.stop if x_range is not None else self.width
            sub = row[max(0, start_x) : min(self.width, end_x)]
            idx = sub.find(needle)
            if idx != -1:
                return y, max(0, start_x) + idx
        return None

    def find_all_text(self, needle: str) -> list[tuple[int, int]]:
        hits: list[tuple[int, int]] = []
        for y in range(self.height):
            row = self.row_text(y)
            pos = 0
            while True:
                idx = row.find(needle, pos)
                if idx == -1:
                    break
                hits.append((y, idx))
                pos = idx + 1
        return hits


class FakeMouseQueue:
    """Injectable getmouse() callable for headless curses mouse tests."""

    def __init__(self) -> None:
        self._events: collections.deque[tuple[int, int, int, int, int]] = collections.deque()

    def push(self, x: int, y: int, bstate: int, dev_id: int = 0, z: int = 0) -> None:
        self._events.append((dev_id, x, y, z, bstate))

    def __call__(self) -> tuple[int, int, int, int, int]:
        if not self._events:
            raise curses.error("getmouse() returned ERR")
        return self._events.popleft()

    def click(self, app: Any, y: int, x: int, button: int = 1) -> None:
        bstate = curses.BUTTON1_CLICKED if button == 1 else curses.BUTTON3_CLICKED
        self.push(x, y, bstate)
        app.handle_key(curses.KEY_MOUSE)

    def double_click(self, app: Any, y: int, x: int) -> None:
        self.push(x, y, curses.BUTTON1_DOUBLE_CLICKED)
        app.handle_key(curses.KEY_MOUSE)

    def right_click(self, app: Any, y: int, x: int) -> None:
        self.push(x, y, curses.BUTTON3_CLICKED)
        app.handle_key(curses.KEY_MOUSE)

    def wheel(self, app: Any, y: int, x: int, direction: str = "down", steps: int = 1) -> None:
        bstate = curses.BUTTON5_PRESSED if direction == "down" else curses.BUTTON4_PRESSED
        for _ in range(steps):
            self.push(x, y, bstate)
            app.handle_key(curses.KEY_MOUSE)


def pump_tui(
    app: Any,
    timeout: float = 3.0,
    until: Callable[[], bool] | None = None,
) -> None:
    """Deterministically drain async TUI worker events and re-render."""
    deadline = time.monotonic() + timeout
    drain = getattr(app, "drain_events", None)
    ev_q = getattr(app, "events", None)
    while time.monotonic() < deadline:
        if callable(drain):
            drain()
        app.render()
        q_empty = ev_q.empty() if ev_q is not None and hasattr(ev_q, "empty") else True
        idle = (
            getattr(app, "busy_label", None) is None
            and not getattr(app, "_refreshing", False)
            and not app.snapshot.remote_loading
            and not app.snapshot.snapshots_loading
            and q_empty
        )
        if idle and (until is None or until()):
            return
        time.sleep(0.01)
    if callable(drain):
        drain()
    app.render()


# ---------------------------------------------------------------------------
# Opaque-Box Screen-Scraping Coordinate Discovery
# ---------------------------------------------------------------------------


_HORIZ_BORDER_CHARS = frozenset(("─", "-", "═", " "))


def _box_from_top(
    scr: E2EFakeScreen,
    top_y: int,
    title_x: int,
    verify_panel_prefix: bool = False,
) -> tuple[int, int, int, int] | None:
    row = scr.row_text(top_y)
    if title_x < 0 or title_x >= scr.width:
        return None
    bx = None
    for x in range(title_x, -1, -1):
        ch = row[x]
        if ch in _BOX_TL:
            bx = x
            break
        if x < title_x and ch in _BOX_TR:
            return None
    if bx is None:
        return None
    if verify_panel_prefix:
        prefix_seg = row[bx + 1 : title_x]
        if not all(c in _HORIZ_BORDER_CHARS for c in prefix_seg):
            return None
    right_x = None
    for x in range(title_x, scr.width):
        if row[x] in _BOX_TR:
            right_x = x
            break
    if right_x is None:
        return None
    bot_y = None
    for y in range(top_y + 1, scr.height):
        if scr.cells[y][bx] in _BOX_BL:
            bot_y = y
            break
    if bot_y is None:
        return None
    return top_y, bx, bot_y - top_y + 1, right_x - bx + 1


def find_panel_box(scr: E2EFakeScreen, panel_prefix: str) -> tuple[int, int, int, int] | None:
    """Locate (y, x, h, w) of a panel whose top border title starts with `panel_prefix`."""
    for top_y, title_x in scr.find_all_text(panel_prefix):
        box = _box_from_top(scr, top_y, title_x, verify_panel_prefix=True)
        if box is not None:
            return box
    return None


def panel_interior_text(scr: E2EFakeScreen, panel_prefix: str) -> str:
    """Return joined interior text lines inside a rendered panel."""
    box = find_panel_box(scr, panel_prefix)
    if box is None:
        return ""
    by, bx, bh, bw = box
    return "\n".join(
        scr.row_text(y)[bx + 1 : max(bx + 1, bx + bw - 1)]
        for y in range(by + 1, max(by + 1, by + bh - 1))
    )


def is_panel_focused(scr: E2EFakeScreen, panel_id: int) -> bool:
    """Verify opaque-box focus rendering: active panel title has A_BOLD and others do not."""
    box = find_panel_box(scr, f"[{panel_id}]")
    if box is None:
        return False
    by, bx, _bh, bw = box
    if not scr.row_has_attr(by, bx, min(scr.width, bx + min(bw, 25)), curses.A_BOLD):
        return False
    for other_id in range(1, 6):
        if other_id == panel_id:
            continue
        other = find_panel_box(scr, f"[{other_id}]")
        if other is not None:
            oy, ox, _oh, ow = other
            if scr.row_has_attr(oy, ox + 1, min(scr.width, ox + min(ow, 25)), curses.A_BOLD):
                return False
            if not scr.row_has_attr(oy, ox, min(scr.width, ox + 5), curses.A_DIM):
                return False
            break
    return True


def assert_panel_focused(testcase: Any, scr: E2EFakeScreen, panel_id: int) -> None:
    box = find_panel_box(scr, f"[{panel_id}]")
    testcase.assertIsNotNone(box, f"Panel [{panel_id}] not rendered on screen")
    assert box is not None
    by, bx, _bh, bw = box
    testcase.assertTrue(
        scr.row_has_attr(by, bx, min(scr.width, bx + min(bw, 25)), curses.A_BOLD),
        f"Panel [{panel_id}] title missing A_BOLD on focus",
    )
    for other_id in range(1, 6):
        if other_id == panel_id:
            continue
        other = find_panel_box(scr, f"[{other_id}]")
        if other is not None:
            oy, ox, _oh, ow = other
            testcase.assertFalse(
                scr.row_has_attr(oy, ox + 1, min(scr.width, ox + min(ow, 25)), curses.A_BOLD),
                f"Inactive panel [{other_id}] title unexpectedly has A_BOLD when [{panel_id}] focused",
            )
            testcase.assertTrue(
                scr.row_has_attr(oy, ox, min(scr.width, ox + 5), curses.A_DIM),
                f"Inactive panel [{other_id}] border missing A_DIM when [{panel_id}] focused",
            )
            break


def selected_row_y(scr: E2EFakeScreen, panel_prefix: str) -> int | None:
    """Return the screen y coordinate of the A_REVERSE-highlighted row in a panel."""
    box = find_panel_box(scr, panel_prefix)
    if box is None:
        return None
    by, bx, bh, bw = box
    for y in range(by + 1, max(by + 1, by + bh - 1)):
        if scr.row_has_attr(y, bx + 1, max(bx + 1, bx + bw - 1), curses.A_REVERSE):
            return y
    return None


def selected_row_text(scr: E2EFakeScreen, panel_prefix: str) -> str | None:
    """Return the trimmed interior text of the A_REVERSE-highlighted row in a panel."""
    box = find_panel_box(scr, panel_prefix)
    y = selected_row_y(scr, panel_prefix)
    if box is None or y is None:
        return None
    _by, bx, _bh, bw = box
    return scr.row_text(y)[bx + 1 : max(bx + 1, bx + bw - 1)].strip()


def find_tab_coords(scr: E2EFakeScreen, panel_prefix: str, tab_label: str) -> tuple[int, int] | None:
    box = find_panel_box(scr, panel_prefix)
    if box is None:
        return None
    by, bx, bh, bw = box
    hit = scr.find_text(
        tab_label,
        y_range=range(by + 1, min(by + 4, by + bh - 1)),
        x_range=range(bx + 1, max(bx + 1, bx + bw - 1)),
    )
    if hit is None:
        return None
    return hit[0], hit[1] + len(tab_label) // 2


def find_row_coords(scr: E2EFakeScreen, panel_prefix: str, text_fragment: str) -> tuple[int, int] | None:
    box = find_panel_box(scr, panel_prefix)
    if box is None:
        return None
    by, bx, bh, bw = box
    hit = scr.find_text(
        text_fragment,
        y_range=range(by + 1, max(by + 1, by + bh - 1)),
        x_range=range(bx + 1, max(bx + 1, bx + bw - 1)),
    )
    if hit is None:
        return None
    return hit[0], hit[1] + 1


def find_row_coords_any(
    scr: E2EFakeScreen,
    panel_prefix: str,
    candidates: list[str] | tuple[str, ...],
) -> tuple[int, int] | None:
    """Find interior row matching any candidate label (exact first, then case-insensitive)."""
    for cand in candidates:
        hit = find_row_coords(scr, panel_prefix, cand)
        if hit is not None:
            return hit
    box = find_panel_box(scr, panel_prefix)
    if box is None:
        return None
    by, bx, bh, bw = box
    for y in range(by + 1, max(by + 1, by + bh - 1)):
        seg = scr.row_text(y)[bx + 1 : max(bx + 1, bx + bw - 1)]
        low = seg.lower()
        for cand in candidates:
            idx = low.find(cand.lower())
            if idx != -1:
                return y, bx + 1 + idx + 1
    return None


def scroll_to_row_any(
    app: Any,
    scr: E2EFakeScreen,
    panel_prefix: str,
    candidates: list[str] | tuple[str, ...],
    max_steps: int = 25,
) -> tuple[int, int] | None:
    """Find a row matching any candidate, scrolling down then up inside the focused panel."""
    row = find_row_coords_any(scr, panel_prefix, candidates)
    if row is not None:
        return row
    for _ in range(max_steps):
        app.handle_key("j")
        app.render()
        row = find_row_coords_any(scr, panel_prefix, candidates)
        if row is not None:
            return row
    for _ in range(max_steps * 2):
        app.handle_key("k")
        app.render()
        row = find_row_coords_any(scr, panel_prefix, candidates)
        if row is not None:
            return row
    return None


def find_footer_chip(scr: E2EFakeScreen, chip_text: str) -> tuple[int, int] | None:
    start_y = max(0, scr.height - 2)
    hit = scr.find_text(chip_text, y_range=range(start_y, scr.height))
    if hit is None:
        return None
    return hit[0], hit[1] + max(1, len(chip_text) // 2)


def find_footer_chip_any(
    scr: E2EFakeScreen,
    candidates: list[str] | tuple[str, ...],
) -> tuple[int, int] | None:
    for cand in candidates:
        hit = find_footer_chip(scr, cand)
        if hit is not None:
            return hit
    start_y = max(0, scr.height - 2)
    for y in range(start_y, scr.height):
        low = scr.row_text(y).lower()
        for cand in candidates:
            idx = low.find(cand.lower())
            if idx != -1:
                return y, idx + max(1, len(cand) // 2)
    return None


_FOOTER_CHIP_RE = re.compile(r"\[([^\]]+)\]\s*([^\[\s|·]+(?: [^\[\s|·]+)?)")

_KEY_ALIASES: dict[str, int | str] = {
    "enter": 10,
    "return": 10,
    "ret": 10,
    "cr": 10,
    "⏎": 10,
    "↵": 10,
    "space": " ",
    "spc": " ",
    "espaço": " ",
    "espaco": " ",
    "del": curses.KEY_DC,
    "delete": curses.KEY_DC,
    "esc": 27,
    "escape": 27,
    "tab": 9,
    "backspace": curses.KEY_BACKSPACE,
    "bksp": curses.KEY_BACKSPACE,
    "bs": curses.KEY_BACKSPACE,
    "up": curses.KEY_UP,
    "down": curses.KEY_DOWN,
    "left": curses.KEY_LEFT,
    "right": curses.KEY_RIGHT,
    "pgup": curses.KEY_PPAGE,
    "pgdn": curses.KEY_NPAGE,
    "home": curses.KEY_HOME,
    "end": curses.KEY_END,
}


def _normalize_key_token(raw_tok: str) -> int | str | None:
    parts = [p.strip() for p in re.split(r"[/,]", raw_tok) if p.strip()]
    for part in parts:
        low = part.lower()
        if low in _KEY_ALIASES:
            return _KEY_ALIASES[low]
        m_ctrl = re.match(r"^(?:ctrl[+-]|c-|\^)([a-z])$", low)
        if m_ctrl:
            return ord(m_ctrl.group(1)) - ord("a") + 1
        m_fn = re.match(r"^f(\d{1,2})$", low)
        if m_fn and 1 <= int(m_fn.group(1)) <= 12:
            return curses.KEY_F0 + int(m_fn.group(1))
        if len(part) == 1:
            return part
    return None


def find_footer_action(scr: E2EFakeScreen, *keywords: str) -> tuple[int | str, int, int] | None:
    """Discover a contextual `[key]Label` chip from the rendered footer bar."""
    kw_low = [k.lower() for k in keywords]
    start_y = max(0, scr.height - 2)
    for y in range(scr.height - 1, start_y - 1, -1):
        row = scr.row_text(y)
        for m in _FOOTER_CHIP_RE.finditer(row):
            key_tok = m.group(1).strip()
            label = m.group(2).strip()
            combined = f"[{key_tok}]{label}".lower()
            if any(k in combined for k in kw_low):
                center_x = (m.start() + m.end()) // 2
                norm = _normalize_key_token(key_tok)
                if norm is not None:
                    return norm, y, center_x
                single_key = key_tok.split("/")[0].strip()
                return single_key, y, center_x
    return None


def _scan_help_box_for_key(
    scr: E2EFakeScreen, box: tuple[int, int, int, int], kw_low: list[str]
) -> int | str | None:
    my, mx, mh, mw = box
    for y in range(my + 1, my + mh - 1):
        line = scr.row_text(y)[mx + 1 : mx + mw - 1].strip()
        low = line.lower()
        if any(k in low for k in kw_low):
            clean = re.sub(r"^[•·*\-]\s+", "", line)
            m_br = re.match(r"^\[([^\]]+)\](?:\s|$|:)", clean)
            if m_br:
                cand = _normalize_key_token(m_br.group(1).strip())
                if cand is not None:
                    return cand
            m_plain = re.match(
                r"^([\w~/+_?^-]+(?:\s*[/,]\s*[\w~/+_?^-]+)*)(?:\s|$|:)",
                clean,
            )
            if m_plain:
                cand = _normalize_key_token(m_plain.group(1).strip())
                if cand is not None:
                    return cand
    return None


def discover_help_action(app: Any, scr: E2EFakeScreen, *keywords: str) -> int | str | None:
    """Open `?` help modal, locate a key matching keywords, and close the modal."""
    app.render()
    opened_here = find_modal_box(scr) is None
    if opened_here:
        app.handle_key("?")
        app.render()
    box = find_modal_box(scr)
    found_key: int | str | None = None
    kw_low = [k.lower() for k in keywords]
    if box is not None:
        found_key = _scan_help_box_for_key(scr, box, kw_low)
        if found_key is None:
            prev_snap = ""
            for _ in range(15):
                my, mx, mh, mw = box
                cur_snap = "\n".join(scr.row_text(y)[mx : mx + mw] for y in range(my, my + mh))
                if cur_snap == prev_snap:
                    break
                prev_snap = cur_snap
                app.handle_key("j")
                app.render()
                found_key = _scan_help_box_for_key(scr, box, kw_low)
                if found_key is not None:
                    break
    if opened_here and find_modal_box(scr) is not None:
        app.handle_key(27)
        app.render()
    return found_key


def find_modal_box(scr: E2EFakeScreen) -> tuple[int, int, int, int] | None:
    """Find a floating modal/popover box on screen (distinct from [1]-[5] panels)."""
    candidates: list[tuple[int, int, int, int]] = []
    for y in range(0, scr.height):
        row = scr.row_text(y)
        for x, ch in enumerate(row):
            if ch in _BOX_TL:
                if x + 1 >= scr.width:
                    continue
                box = _box_from_top(scr, y, x + 1)
                if box is not None and box[2] >= 3 and box[3] >= 6:
                    by, bx, _bh, bw = box
                    top_border = row[bx : min(scr.width, bx + bw)]
                    if re.search(r"\[[1-5]\]", top_border):
                        continue
                    candidates.append(box)
    if not candidates:
        return None
    p5_box = find_panel_box(scr, "[5]")
    if p5_box is not None:
        p5_y, p5_x, p5_h, p5_w = p5_box
        outside_p5 = [
            b
            for b in candidates
            if not (
                b[1] >= p5_x
                and b[0] >= p5_y
                and b[1] + b[3] <= p5_x + p5_w
                and b[0] + b[2] <= p5_y + p5_h
            )
        ]
        if outside_p5:
            return outside_p5[-1]
    return candidates[-1]


def find_modal_target(scr: E2EFakeScreen, *labels: str) -> tuple[int, int] | None:
    box = find_modal_box(scr)
    if box is None:
        return None
    my, mx, mh, mw = box
    for lbl in labels:
        lbl_low = lbl.lower()
        for y in range(my + 1, max(my + 1, my + mh - 1)):
            seg = scr.row_text(y)[mx + 1 : mx + mw - 1]
            idx = seg.lower().find(lbl_low)
            if idx != -1:
                return y, mx + 1 + idx + max(1, len(lbl) // 2)
    return None


def submit_modal_text(app: Any, text: str, clear_first: bool = True) -> None:
    if clear_first:
        app.handle_key(21)  # Ctrl+U
    for ch in text:
        app.handle_key(ch)
    app.handle_key(10)  # Enter


def _is_schedule_option_list(scr: E2EFakeScreen, modal_box: tuple[int, int, int, int]) -> bool:
    my, mx, mh, mw = modal_box
    preset_lines = 0
    mode_lines = 0
    for y in range(my + 1, max(my + 1, my + mh - 1)):
        seg = scr.row_text(y)[mx + 1 : mx + mw - 1].strip().lower()
        if not seg or "enter:" in seg or "[enter]" in seg or "esc:" in seg or "[esc]" in seg:
            continue
        if re.search(r"\b(off|hourly|daily|weekly|inherit)\b", seg) and ":" not in seg.split()[0]:
            # Avoid counting an example prompt like "Digite (daily, every:4h)" as a preset option
            if len(seg.split()) <= 5 and "ex:" not in seg and "digite" not in seg and "informe" not in seg:
                preset_lines += 1
        if any(k in seg for k in ("interval", "dias", "weekday", "horário", "horario", "personaliz", "custom")):
            if "digite" not in seg and "ex:" not in seg:
                mode_lines += 1
    return preset_lines >= 2 or mode_lines >= 2


def _select_modal_row(
    app: Any, scr: E2EFakeScreen, modal_box: tuple[int, int, int, int], target_y: int
) -> bool:
    my, mx, mh, mw = modal_box
    if scr.row_has_attr(target_y, mx + 1, mx + mw - 1, curses.A_REVERSE):
        return True
    cur_y: int | None = None
    for y in range(my + 1, max(my + 1, my + mh - 1)):
        if scr.row_has_attr(y, mx + 1, mx + mw - 1, curses.A_REVERSE):
            cur_y = y
            break
    first_dir = "k" if (cur_y is not None and cur_y > target_y) else "j"
    second_dir = "j" if first_dir == "k" else "k"
    for key in (first_dir, second_dir):
        for _ in range(mh + 4):
            app.handle_key(key)
            app.render()
            if scr.row_has_attr(target_y, mx + 1, mx + mw - 1, curses.A_REVERSE):
                return True
    return False


def submit_schedule_modal(app: Any, scr: E2EFakeScreen, spec: str) -> None:
    """Interact with Schedule Builder modal for presets, custom intervals, or weekday+time specs."""
    app.render()
    modal_box = find_modal_box(scr)
    if modal_box is None:
        raise AssertionError("Schedule modal not open on screen")
    my, mx, mh, mw = modal_box

    if _is_schedule_option_list(scr, modal_box):
        # Case 1: preset directly listed in options and highlighted via j/k
        if spec in ("off", "hourly", "daily", "weekly", "inherit"):
            target_y = None
            pat = re.compile(rf"\b{re.escape(spec)}\b", re.IGNORECASE)
            for y in range(my + 1, max(my + 1, my + mh - 1)):
                seg = scr.row_text(y)[mx + 1 : mx + mw - 1]
                low_seg = seg.lower()
                if "enter:" in low_seg or "[enter]" in low_seg or "esc:" in low_seg or "[esc]" in low_seg:
                    continue
                if pat.search(seg):
                    target_y = y
                    break
            if target_y is not None and _select_modal_row(app, scr, modal_box, target_y):
                app.handle_key(10)
                return

        # Case 2: custom interval vs weekday/time option selection
        if spec.lower().startswith("every:"):
            kw_order = ("interval", "every:", "personaliz", "custom", "manual", "espec")
        else:
            kw_order = (
                "dias",
                "weekday",
                "horário",
                "horario",
                "seman",
                "personaliz",
                "custom",
                "manual",
                "espec",
            )
        custom_y: int | None = None
        for kw in kw_order:
            for y in range(my + 1, max(my + 1, my + mh - 1)):
                seg = scr.row_text(y)[mx + 1 : mx + mw - 1].lower()
                if "enter:" in seg or "[enter]" in seg or "esc:" in seg or "[esc]" in seg:
                    continue
                if kw in seg:
                    custom_y = y
                    break
            if custom_y is not None:
                break

        if custom_y is not None and _select_modal_row(app, scr, modal_box, custom_y):
            app.handle_key(10)
            app.render()

    # Now type the schedule spec into the active text input / schedule modal
    submit_modal_text(app, spec, clear_first=True)
    app.render()
    # If a second confirmation/save step remains open (e.g. multi-field modal), press Enter on Save
    if find_modal_box(scr) is not None:
        save_tgt = find_modal_target(scr, "[Salvar]", "[OK]", "[Confirmar]", "Salvar")
        if save_tgt is not None:
            app.handle_key(10)
            app.render()
