"""Testes para os_runner, agendamento flexível, regras de exclusão, banda e retenção _historico."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lazydrive import backup as backup_mod  # noqa: E402
from lazydrive import cli as cli_mod  # noqa: E402
from lazydrive import rclone as rclone_mod  # noqa: E402
from lazydrive import strata as strata_mod  # noqa: E402
from lazydrive import systemd as systemd_mod  # noqa: E402
from lazydrive.config import (  # noqa: E402
    AppConfig,
    BackupEntry,
    load_config,
    load_state,
    save_config,
)
from lazydrive.os_runner import (  # noqa: E402
    CmdResult,
    CommandLog,
    CommandRunner,
    SubprocessRunner,
)


class RecordingRunner:
    """Fake CommandRunner que registra todas as chamadas em CommandLog."""

    def __init__(self, responder=None) -> None:
        self.log = CommandLog(maxlen=200)
        self._responder = responder

    def run(
        self,
        cmd: list[str],
        timeout: float | None = None,
        check: bool = False,
        label: str = "",
    ) -> CmdResult:
        if self._responder is not None:
            rc, out, err = self._responder("run", cmd)
        else:
            rc, out, err = 0, "", ""
        self.log.record(cmd, rc, 0.002, label=label)
        return CmdResult(returncode=rc, stdout=out, stderr=err, duration_s=0.002)

    def run_streaming(
        self,
        cmd: list[str],
        on_line=None,
        cancel_event=None,
        label: str = "",
    ) -> tuple[int, list[str]]:
        if self._responder is not None:
            rc, lines = self._responder("stream", cmd)
        else:
            rc, lines = 0, ["Transferred: 1 / 1, 100%, 1 MiB/s, ETA 0s"]
        if on_line:
            for ln in lines:
                on_line(ln)
        self.log.record(cmd, rc, 0.005, label=label)
        return rc, list(lines)

    def run_interactive(self, cmd: list[str], label: str = "") -> int:
        if self._responder is not None:
            rc, _, _ = self._responder("interactive", cmd)
        else:
            rc = 0
        self.log.record(cmd, rc, 0.001, label=label)
        return rc


class OsRunnerTests(unittest.TestCase):
    def test_command_log_ring_buffer_and_thread_safety(self) -> None:
        log = CommandLog(maxlen=25)
        self.assertIsInstance(SubprocessRunner(log), CommandRunner)

        def worker(tid: int) -> None:
            for i in range(20):
                log.record(["echo", f"{tid}-{i}"], 0, 0.001, label="t")

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        entries = log.entries()
        self.assertEqual(len(entries), 25)
        self.assertTrue(all(e.returncode == 0 for e in entries))
        log.clear()
        self.assertEqual(log.entries(), [])

    def test_subprocess_runner_records_run_streaming_and_popen(self) -> None:
        runner = SubprocessRunner()
        res = runner.run([sys.executable, "-c", "print('ok')"], label="py-ok")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "ok")

        lines_seen: list[str] = []
        rc, lines = runner.run_streaming(
            [sys.executable, "-c", "print('L1'); print('L2')"],
            on_line=lines_seen.append,
            label="py-stream",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(lines, ["L1", "L2"])
        self.assertEqual(lines_seen, ["L1", "L2"])

        proc = runner.popen([sys.executable, "-c", "pass"], label="py-popen")
        proc.wait(timeout=5)

        entries = runner.log.entries()
        self.assertEqual([e.label for e in entries], ["py-ok", "py-stream", "py-popen"])

    def test_streaming_cancels_child_process_that_keeps_stdout_open(self) -> None:
        runner = SubprocessRunner()
        cancelled = threading.Event()
        child = "import time; print('pronto', flush=True); time.sleep(5); print('concluído')"
        parent = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}]).wait()"

        def cancel_when_ready(line: str) -> None:
            if line == "pronto":
                cancelled.set()

        rc, lines = runner.run_streaming(
            [sys.executable, "-c", parent], on_line=cancel_when_ready, cancel_event=cancelled,
        )
        self.assertEqual((rc, lines), (130, ["pronto"]))
        self.assertEqual(runner.log.entries()[-1].returncode, 130)

        rc, lines = runner.run_streaming(["unused-command"], cancel_event=cancelled)
        self.assertEqual((rc, lines), (130, []))
        self.assertEqual(len(runner.log.entries()), 1)

    def test_background_output_replaces_invalid_bytes_and_log_hides_secret(self) -> None:
        runner = SubprocessRunner()
        cmd = [sys.executable, "-c", "import os; os.write(1, b'falha \\xff\\n')", "client_secret=private"]
        result = runner.run(cmd)
        self.assertEqual(result.stdout, "falha \ufffd\n")
        self.assertIn("client_secret=***", runner.log.entries()[-1].cmd)
        self.assertIn("client_secret=private", cmd)


class RcloneRulesAndHistoricoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = dict(os.environ)
        base = Path(self._tmp.name)
        os.environ["HOME"] = str(base / "home")
        os.environ["XDG_CONFIG_HOME"] = str(base / "config")
        os.environ["XDG_STATE_HOME"] = str(base / "state")
        os.environ["XDG_CACHE_HOME"] = str(base / "cache")

        self.src = base / "home" / "Projetos"
        self.src.mkdir(parents=True)
        (self.src / "app.py").write_text("print(1)\n", encoding="utf-8")

        self.fake_bin = base / "bin"
        self.fake_bin.mkdir()
        xdg_open = self.fake_bin / "xdg-open"
        xdg_open.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        xdg_open.chmod(xdg_open.stat().st_mode | stat.S_IEXEC)
        os.environ["PATH"] = f"{self.fake_bin}:{os.environ.get('PATH', '')}"

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_merged_excludes_and_bandwidth_flags(self) -> None:
        cfg = AppConfig(
            excludes=["*.tmp", ".git/**"],
            bwlimit="5M",
            bwlimit_file="~/.config/lazydrive/bw.txt",
            mount_bwlimit="2M",
        )
        entry = BackupEntry(
            source=str(self.src),
            name="Projetos",
            mode="sync",
            excludes=[".git/**", "*.log", "dist/**"],
        )
        cmd = rclone_mod.build_backup_cmd(cfg, entry, dry_run=True)
        self.assertEqual(cmd[1], "sync")
        self.assertIn("--backup-dir", cmd)
        self.assertIn("--dry-run", cmd)

        # Exclusões mescladas sem duplicar '.git/**'
        ex_vals = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--exclude"]
        self.assertEqual(ex_vals, ["*.tmp", ".git/**", "*.log", "dist/**"])

        # Bandwidth + bwlimit-file
        bw_idx = cmd.index("--bwlimit")
        self.assertEqual(cmd[bw_idx + 1], "5M")
        self.assertIn("--bwlimit-file", cmd)

        # Override por execução (--bwlimit 1M e --bwlimit off)
        cmd_ov = rclone_mod.build_backup_cmd(cfg, entry, bwlimit_override="1M")
        self.assertEqual(cmd_ov[cmd_ov.index("--bwlimit") + 1], "1M")

        cmd_off = rclone_mod.build_backup_cmd(cfg, entry, bwlimit_override="off")
        self.assertNotIn("--bwlimit", cmd_off)

        # mount_bwlimit enviado em mount_drive
        def responder(_kind, cmd_args):
            if "listremotes" in cmd_args:
                return 0, "gdrive:\n", ""
            return 0, "", ""

        runner = RecordingRunner(responder=responder)
        ok, _ = rclone_mod.mount_drive(cfg, foreground=False, runner=runner)
        self.assertTrue(ok)
        mount_cmds = [e.cmd for e in runner.log.entries() if "mount" in e.cmd]
        self.assertTrue(mount_cmds)
        self.assertIn("--bwlimit", mount_cmds[-1])
        self.assertEqual(mount_cmds[-1][mount_cmds[-1].index("--bwlimit") + 1], "2M")

    def test_strata_open_records_in_runner(self) -> None:
        runner = RecordingRunner()
        ok, msg = strata_mod.open_in_strata(self.src, runner=runner)
        self.assertTrue(ok, msg)
        entries = runner.log.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].label, "strata.open")

    def test_historico_snapshot_listing_restore_prune_and_safety_guards(self) -> None:
        now = datetime.now()
        s_new = (now - timedelta(days=1)).strftime("%Y-%m-%d_%H%M%S")
        s_mid = (now - timedelta(days=5)).strftime("%Y-%m-%d_%H%M%S")
        s_old_keep = (now - timedelta(days=10)).strftime("%Y-%m-%d_%H%M%S")
        s_ancient = (now - timedelta(days=45)).strftime("%Y-%m-%d_%H%M%S")

        def responder(_kind, cmd_args):
            if "listremotes" in cmd_args:
                return 0, "gdrive:\n", ""
            if "lsjson" in cmd_args:
                target = cmd_args[-1]
                if target == "gdrive:Backups/_historico":
                    return (
                        0,
                        json.dumps(
                            [
                                {"Name": s_old_keep, "IsDir": True, "ModTime": "2026-11-20T00:00:00Z"},
                                {"Name": s_new, "IsDir": True, "ModTime": "2026-11-29T00:00:00Z"},
                                {"Name": s_ancient, "IsDir": True, "ModTime": "2026-10-15T00:00:00Z"},
                                {"Name": "ignore_dir", "IsDir": True, "ModTime": "2026-11-01T00:00:00Z"},
                                {"Name": s_mid, "IsDir": True, "ModTime": "2026-11-25T00:00:00Z"},
                            ]
                        ),
                        "",
                    )
                if target == f"gdrive:Backups/_historico/{s_new}":
                    return 0, json.dumps([{"Name": "Projetos", "IsDir": True}]), ""
                return 0, "[]", ""
            return 0, "", ""

        runner = RecordingRunner(responder=responder)
        cfg = AppConfig(
            remote_name="gdrive",
            backup_root="Backups",
            mount_point=str(Path(self._tmp.name) / "home" / "GoogleDrive"),
            retention_days=30,
            retention_max_snapshots=2,
        )

        snaps = rclone_mod.list_historico_snapshots(cfg, runner=runner)
        self.assertEqual([s["stamp"] for s in snaps], [s_new, s_mid, s_old_keep, s_ancient])

        snaps_proj = rclone_mod.list_historico_snapshots(cfg, folder_name="Projetos", runner=runner)
        self.assertEqual(len(snaps_proj), 1)
        self.assertEqual(snaps_proj[0]["remote_path"], f"Backups/_historico/{s_new}/Projetos")

        # Restore válido + dry_run
        restore_dir = Path(self._tmp.name) / "restaurado"
        ok_res, _ = rclone_mod.restore_remote_path(
            cfg, f"Backups/_historico/{s_new}/Projetos", str(restore_dir), dry_run=True, runner=runner
        )
        self.assertTrue(ok_res)
        self.assertFalse(restore_dir.exists())  # dry-run não cria diretório

        # Prune dry-run: idade >30d remove s_ancient; contagem keep=2 purga s_old_keep (sem duplicar s_ancient)
        prune_res = backup_mod.prune_backups(cfg, days=30, keep=2, dry_run=True, runner=runner)
        self.assertTrue(prune_res["ok"])
        self.assertTrue(prune_res["age_pruned"])
        self.assertEqual(prune_res["kept_snapshots"], [s_new, s_mid])
        self.assertEqual(prune_res["purged_snapshots"], [s_old_keep])
        purge_cmds = [e.cmd for e in runner.log.entries() if "purge" in e.cmd]
        self.assertTrue(all("--dry-run" in c for c in purge_cmds))

        # Guardas de segurança contra backup_root vazio e path traversal
        empty_root_cfg = AppConfig(remote_name="gdrive", backup_root="")
        traversal_cfg = AppConfig(remote_name="gdrive", backup_root="../escape")
        runner.log.clear()
        for bad_cfg in (empty_root_cfg, traversal_cfg):
            with self.assertRaises(ValueError):
                rclone_mod.list_historico_snapshots(bad_cfg, runner=runner)
            with self.assertRaises(ValueError):
                backup_mod.prune_backups(bad_cfg, days=10, keep=2, runner=runner)
        for bad_stamp in ("../secret", "2026-11-01", "2026-11-01_120000/extra"):
            with self.assertRaises(ValueError):
                rclone_mod.purge_historico_snapshot(cfg, bad_stamp, runner=runner)
        for bad_sub in ("", "../escape", "Backups/../secret", "a\\b", "gdrive:Backups"):
            with self.assertRaises(ValueError):
                rclone_mod.restore_remote_path(cfg, bad_sub, str(restore_dir), runner=runner)
        # Não pode restaurar dentro do ponto de montagem FUSE
        with self.assertRaises(ValueError):
            rclone_mod.restore_remote_path(
                cfg, "Backups/Projetos", str(cfg.expanded_mount_point() / "sub"), runner=runner
            )
        # Nenhuma chamada externa emitida nas falhas de validação
        self.assertEqual(runner.log.entries(), [])

    def test_run_all_backups_auto_prune_and_local_history_limit(self) -> None:
        cfg = AppConfig(
            remote_name="gdrive",
            backup_root="Backups",
            retention_days=30,
            retention_max_snapshots=1,
            auto_prune=True,
            local_history_limit=30,
            backups=[BackupEntry(source=str(self.src), name="Projetos", enabled=True)],
        )
        save_config(cfg)

        s1 = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d_%H%M%S")
        s2 = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d_%H%M%S")

        def responder(_kind, cmd_args):
            if "listremotes" in cmd_args:
                return 0, "gdrive:\n", ""
            if "lsjson" in cmd_args:
                return (
                    0,
                    json.dumps(
                        [
                            {"Name": s1, "IsDir": True},
                            {"Name": s2, "IsDir": True},
                        ]
                    ),
                    "",
                )
            if "copy" in cmd_args or "sync" in cmd_args:
                return 0, ["Transferred: 1 / 1, 100%, 1 MiB/s, ETA 0s"]
            return 0, "", ""

        runner = RecordingRunner(responder=responder)
        for _ in range(25):
            results = backup_mod.run_all_backups(cfg, runner=runner)
            self.assertTrue(results and results[0].ok)

        state = load_state()
        self.assertEqual(len(state.history), 25)  # >20 respeitando local_history_limit=30
        self.assertTrue(any("purge" in e.cmd for e in runner.log.entries()))

    def test_failed_backup_keeps_error_in_summary_and_history(self) -> None:
        def responder(kind, _cmd):
            if kind == "stream":
                return 5, [
                    "2026/12/01 15:02:40 ERROR : relatório.pdf: Failed to copy: quota exceeded",
                    "Transferred: 0 / 1",
                    "Elapsed time: 4s",
                ]
            return 0, "gdrive:\n", ""

        cfg = AppConfig(remote_name="gdrive")
        result = backup_mod.run_single_backup(cfg, self.src, runner=RecordingRunner(responder))
        self.assertFalse(result.ok)
        self.assertEqual(result.returncode, 5)
        self.assertEqual(result.summary, "relatório.pdf: Failed to copy: quota exceeded")
        self.assertEqual(load_state().history[0]["summary"], result.summary)

    def test_parallel_backups_preserve_each_history_entry(self) -> None:
        folders = [self.src.parent / f"folder-{i}" for i in range(8)]
        for folder in folders:
            folder.mkdir()
        finished = threading.Barrier(len(folders))

        def responder(kind, _cmd):
            if kind == "stream":
                finished.wait(timeout=5)
                return 0, []
            return 0, "gdrive:\n", ""

        cfg = AppConfig(remote_name="gdrive")
        runner = RecordingRunner(responder)

        def backup_folder(folder: Path) -> backup_mod.BackupResult:
            return backup_mod.run_single_backup(cfg, folder, runner=runner)

        with ThreadPoolExecutor(max_workers=len(folders)) as pool:
            self.assertTrue(all(result.ok for result in pool.map(backup_folder, folders)))

        state = load_state()
        expected = {str(folder) for folder in folders}
        self.assertEqual(set(state.entries), expected)
        self.assertEqual({entry["source"] for entry in state.history}, expected)

    def test_remote_probe_failure_surfaces_command_output(self) -> None:
        runner = RecordingRunner(lambda _kind, _cmd: (7, "configuração inválida\n", "\n"))
        result = backup_mod.run_single_backup(AppConfig(), self.src, runner=runner)
        self.assertFalse(result.ok)
        self.assertIn("configuração inválida", result.summary)
        self.assertEqual([entry.label for entry in runner.log.entries()], ["rclone listremotes"])

    def test_prune_distinguishes_missing_history_from_listing_failure(self) -> None:
        cfg = AppConfig(remote_name="gdrive", backup_root="Backups")

        def simulate_listing(exit_code, stdout, stderr):
            def responder(_kind, cmd):
                if "listremotes" in cmd:
                    return 0, "gdrive:\n", ""
                return exit_code, stdout, stderr

            runner = RecordingRunner(responder)
            result = backup_mod.prune_backups(cfg, days=0, keep=1, runner=runner)
            self.assertFalse(any("purge" in entry.cmd for entry in runner.log.entries()))
            return result

        missing = simulate_listing(3, "", "directory not found")
        self.assertTrue(missing["ok"])
        failed = simulate_listing(5, "", "connection reset")
        self.assertFalse(failed["ok"])
        self.assertIn("connection reset", failed["summary"])
        invalid = simulate_listing(0, "[null]", "")
        self.assertFalse(invalid["ok"])
        self.assertIn("Resposta inválida", invalid["summary"])

    def test_cli_schedule_show_and_per_folder_cleanup_on_remove(self) -> None:
        orig_run = systemd_mod._run_systemctl
        systemd_mod._run_systemctl = lambda args: (0, "", "")  # type: ignore[assignment]
        try:
            cfg = AppConfig(
                backups=[
                    BackupEntry(source=str(self.src), name="Projetos", enabled=True),
                ]
            )
            save_config(cfg)

            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = cli_mod.main(
                    ["backup", "schedule", "Mon,Wed,Fri 14:00", "--folder", "Projetos"]
                )
            self.assertEqual(rc, 0, buf_err.getvalue())

            timer_p = systemd_mod.systemd_user_dir() / systemd_mod.folder_timer_name("Projetos")
            self.assertTrue(timer_p.exists())
            self.assertIn("Mon,Wed,Fri *-*-* 14:00:00", timer_p.read_text(encoding="utf-8"))

            buf_show = io.StringIO()
            with redirect_stdout(buf_show):
                rc_show = cli_mod.main(["backup", "schedule", "show"])
            self.assertEqual(rc_show, 0)
            self.assertIn("Mon,Wed,Fri 14:00", buf_show.getvalue())

            # Remover pasta limpa também os units systemd por pasta
            loaded = load_config()
            ok_rm, _ = backup_mod.remove_backup_folder(loaded, "Projetos")
            self.assertTrue(ok_rm)
            self.assertFalse(timer_p.exists())
        finally:
            systemd_mod._run_systemctl = orig_run  # type: ignore[assignment]


if __name__ == "__main__":
    unittest.main()
