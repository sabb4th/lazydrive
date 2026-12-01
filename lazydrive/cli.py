"""Interface de linha de comando (CLI) do lazydrive."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import __version__
from . import backup as backup_mod
from . import rclone as rclone_mod
from . import strata, systemd
from .config import (
    VALID_BACKUP_MODES,
    config_file,
    load_config,
    load_state,
    save_config,
    validate_bwlimit_spec,
)


def resolve_lazydrive_bin() -> str:
    found = shutil.which("lazydrive")
    if found:
        return found
    argv0 = Path(sys.argv[0]).expanduser()
    if argv0.exists():
        return str(argv0.resolve())
    return str(Path.home() / ".local" / "bin" / "lazydrive")


def _cmd_auth(args: argparse.Namespace) -> int:
    cfg = load_config()
    remote = args.remote or cfg.remote_name
    if args.remote and args.remote != cfg.remote_name:
        cfg.remote_name = args.remote
        save_config(cfg)

    ok, msg = rclone_mod.auth_remote(
        remote_name=remote,
        force=args.force,
        client_id=args.client_id,
        client_secret=args.client_secret,
    )
    print(msg)
    return 0 if ok else 1


def _cmd_mount(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.enable_autostart and args.disable_autostart:
        print("Use apenas --enable-autostart ou --disable-autostart.", file=sys.stderr)
        return 2

    if args.enable_autostart:
        ok, msg = systemd.set_automount(True, cfg, resolve_lazydrive_bin())
        print(msg)
        return 0 if ok else 1

    if args.disable_autostart:
        ok, msg = systemd.set_automount(False, cfg, resolve_lazydrive_bin())
        print(msg)
        return 0 if ok else 1

    ok, msg = rclone_mod.mount_drive(cfg, foreground=args.foreground)
    print(msg)
    return 0 if ok else 1


def _cmd_umount(args: argparse.Namespace) -> int:
    cfg = load_config()
    ok, msg = rclone_mod.umount_drive(cfg.expanded_mount_point(), lazy=args.lazy)
    print(msg)
    return 0 if ok else 1


def _cmd_open(_args: argparse.Namespace) -> int:
    cfg = load_config()
    mp = cfg.expanded_mount_point()
    if not mp.exists():
        print(f"Pasta de montagem não existe: {mp}. Rode 'lazydrive mount' primeiro.", file=sys.stderr)
        return 1
    if not rclone_mod.is_mounted(mp):
        print(f"Aviso: {mp} está desmontado. Rode 'lazydrive mount' para ver os arquivos do Drive.", file=sys.stderr)
    ok, msg = strata.open_in_strata(mp)
    print(msg)
    return 0 if ok else 1


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    state = load_state()
    mp = rclone_mod._safe_resolve(cfg.expanded_mount_point())
    rc_bin = rclone_mod.find_rclone()
    rc_ver = rclone_mod.rclone_version() if rc_bin else None
    authed = rclone_mod.is_authenticated(cfg.remote_name) if rc_bin else False
    custom_cid = rclone_mod.has_custom_client_id(cfg.remote_name) if authed else None
    mounted = rclone_mod.is_mounted(mp)
    bookmarked = strata.has_bookmark(mp)
    cache_bytes = rclone_mod.vfs_cache_size_bytes()
    sys_status = systemd.get_systemd_status(cfg)
    timer = sys_status["timer"]
    automount = sys_status["automount"]
    folder_timers = sys_status.get("folder_timers", {})
    quota = rclone_mod.get_quota(cfg.remote_name, skip_auth_check=True) if (args.quota and authed) else None

    payload = {
        "version": __version__,
        "rclone_installed": bool(rc_bin),
        "rclone_version": rc_ver,
        "remote_name": cfg.remote_name,
        "authenticated": authed,
        "custom_client_id": custom_cid,
        "mount_point": str(mp),
        "mounted": mounted,
        "strata_bookmarked": bookmarked,
        "vfs_cache_bytes": cache_bytes,
        "vfs_cache_human": rclone_mod.human_bytes(cache_bytes),
        "backup_count": len(cfg.backups),
        "last_backup_at": state.last_backup_at,
        "last_backup_ok": state.last_backup_ok,
        "schedule": cfg.schedule,
        "timer": timer,
        "automount": automount,
        "folder_timers": folder_timers,
        "quota": quota,
        "config_file": str(config_file()),
    }

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"lazydrive v{__version__}")
    print(f"  rclone       : {rc_ver if rc_ver else 'NÃO INSTALADO (sudo pacman -S rclone)'}")
    cid_note = ""
    if custom_cid is True:
        cid_note = ", client_id próprio"
    elif custom_cid is False:
        cid_note = ", AVISO: client_id compartilhado/lento"
    print(f"  remote       : {cfg.remote_name} ({'autenticado' if authed else 'não autenticado'}{cid_note})")
    print(f"  montagem     : {'MONTADO' if mounted else 'DESMONTADO'} -> {mp}")
    print(f"  Strata       : {'fixado nos favoritos' if bookmarked else 'não fixado'}")
    print(f"  cache VFS    : {payload['vfs_cache_human']} (limite {cfg.vfs_cache_max_size})")
    print(f"  automount    : {'ativo' if automount.get('enabled') else 'desativado'}")
    last_status = (
        "OK" if state.last_backup_ok is True else ("ERRO" if state.last_backup_ok is False else "-")
    )
    print(f"  backups      : {len(cfg.backups)} pasta(s) | último: {state.last_backup_at or 'nunca'} ({last_status})")
    print(f"  agendamento  : {cfg.schedule} (timer {'ativo' if timer.get('active') else 'inativo'})")
    if quota and quota.get("total"):
        used = rclone_mod.human_bytes(quota.get("used"))
        total = rclone_mod.human_bytes(quota.get("total"))
        print(f"  espaço Drive : {used} / {total}")
    return 0


def _cmd_doctor(_args: argparse.Namespace) -> int:
    cfg = load_config()
    mp = rclone_mod._safe_resolve(cfg.expanded_mount_point())
    checks: list[tuple[str, bool, str]] = []

    rc_bin = rclone_mod.find_rclone()
    checks.append(("rclone", bool(rc_bin), rc_bin or "Instale com: sudo pacman -S rclone"))

    fuse_bin = rclone_mod.find_fusermount()
    checks.append(("fusermount3", bool(fuse_bin), fuse_bin or "Instale fuse3"))

    strata_bin = shutil.which("strata")
    checks.append(("strata", bool(strata_bin), strata_bin or "Opcional (gerenciador de arquivos)"))

    sys_bin = shutil.which("systemctl")
    sys_status = systemd.get_systemd_status()
    checks.append(
        (
            "systemd --user",
            bool(sys_bin and sys_status.get("available")),
            "disponível" if sys_status.get("available") else "sessão --user indisponível",
        )
    )

    ns_bin = shutil.which("notify-send")
    checks.append(("notify-send", bool(ns_bin), ns_bin or "Opcional (notificações desktop)"))

    authed = rclone_mod.is_authenticated(cfg.remote_name) if rc_bin else False
    checks.append(
        (
            f"remote '{cfg.remote_name}'",
            authed,
            "autenticado" if authed else "Execute: lazydrive auth",
        )
    )

    if authed:
        custom_cid = rclone_mod.has_custom_client_id(cfg.remote_name)
        checks.append(
            (
                "client_id OAuth",
                bool(custom_cid),
                "próprio (rápido)"
                if custom_cid
                else "compartilhado (lento — configure com lazydrive auth --force --client-id ID --client-secret SECRET)",
            )
        )

    mounted = rclone_mod.is_mounted(mp)
    checks.append(("mount FUSE", mounted, str(mp) if mounted else "Desmontado (lazydrive mount)"))

    all_required_ok = bool(rc_bin and fuse_bin and authed)
    for label, ok, detail in checks:
        tag = "[OK]" if ok else "[!!]"
        print(f"{tag} {label:<16} {detail}")
    return 0 if all_required_ok else 1


def _print_backup_config(cfg: object) -> None:
    print("Configuração de backup:")
    print(f"  backup_mode             : {cfg.backup_mode}")
    print(f"  backup_root             : {cfg.backup_root}")
    print(f"  schedule                : {cfg.schedule}")
    print(f"  bwlimit                 : {cfg.bwlimit or 'off'}")
    print(f"  bwlimit_file            : {cfg.bwlimit_file or '-'}")
    print(f"  mount_bwlimit           : {cfg.mount_bwlimit or 'off'}")
    print(f"  retention_days          : {cfg.retention_days}")
    print(f"  retention_max_snapshots : {cfg.retention_max_snapshots}")
    print(f"  auto_prune              : {'on' if cfg.auto_prune else 'off'}")
    print(f"  local_history_limit     : {cfg.local_history_limit}")


def _handle_backup(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "Uso:\n"
            "  lazydrive backup <pasta> [--name NOME] [--mode copy|sync] [--bwlimit SPEC] [--dry-run] [--notify]\n"
            "  lazydrive backup add <pasta> [--name NOME] [--mode copy|sync]\n"
            "  lazydrive backup remove <pasta|nome>\n"
            "  lazydrive backup list\n"
            "  lazydrive backup run [--folder NOME|PASTA] [--bwlimit SPEC] [--dry-run] [--notify]\n"
            "  lazydrive backup enable <pasta|nome>\n"
            "  lazydrive backup disable <pasta|nome>\n"
            "  lazydrive backup schedule <spec|show> [--folder NOME|PASTA]\n"
            "  lazydrive backup exclude <list|add|remove> [PADRÃO] [--folder NOME|PASTA]\n"
            "  lazydrive backup prune [--days N] [--keep N] [--dry-run]\n"
            "  lazydrive backup config [show] [--bwlimit SPEC] [--bwlimit-file CAMINHO] [--mount-bwlimit SPEC]\n"
            "                                 [--retention-days N] [--retention-max N] [--auto-prune on|off] [--history-limit N]"
        )
        return 0

    sub = argv[0]
    rest = argv[1:]
    cfg = load_config()

    if sub == "add":
        p = argparse.ArgumentParser(prog="lazydrive backup add")
        p.add_argument("path", help="Pasta local para cadastrar no backup")
        p.add_argument("--name", default=None, help="Nome da subpasta no Drive")
        p.add_argument("--mode", choices=VALID_BACKUP_MODES, default="", help="Modo copy ou sync")
        ns = p.parse_args(rest)
        try:
            entry, added = backup_mod.add_backup_folder(cfg, ns.path, name=ns.name, mode=ns.mode)
        except ValueError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1
        verb = "Adicionada" if added else "Atualizada"
        print(f"{verb}: {entry.name} ({entry.source})")
        return 0

    if sub in ("remove", "rm"):
        p = argparse.ArgumentParser(prog="lazydrive backup remove")
        p.add_argument("target", help="Caminho ou nome da pasta cadastrada")
        ns = p.parse_args(rest)
        ok, msg = backup_mod.remove_backup_folder(cfg, ns.target)
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    if sub in ("list", "ls"):
        if not cfg.backups:
            print("Nenhuma pasta cadastrada. Use: lazydrive backup add <pasta>")
            return 0
        state = load_state(history_limit=cfg.local_history_limit)
        for entry in cfg.backups:
            info = state.entries.get(str(entry.expanded_source()), {})
            last_run = info.get("last_run", "nunca")
            status = "OK" if info.get("ok") is True else ("ERRO" if info.get("ok") is False else "-")
            eff_mode = entry.mode or cfg.backup_mode
            extras = []
            if not entry.enabled:
                extras.append("desativada")
            if entry.schedule:
                extras.append(f"agenda: {entry.schedule}")
            if entry.excludes:
                extras.append(f"exclusões: {len(entry.excludes)}")
            suffix = f" [{' | '.join(extras)}]" if extras else ""
            print(f"- {entry.name} [{eff_mode}] -> {entry.source} (último: {last_run}, {status}){suffix}")
        return 0

    if sub in ("enable", "disable"):
        p = argparse.ArgumentParser(prog=f"lazydrive backup {sub}")
        p.add_argument("target", help="Caminho ou nome da pasta cadastrada")
        ns = p.parse_args(rest)
        enabled = sub == "enable"
        try:
            entry, _ = backup_mod.set_folder_enabled(cfg, ns.target, enabled=enabled)
        except ValueError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1
        if entry.schedule and entry.schedule != "off":
            systemd.sync_all_schedules(cfg, resolve_lazydrive_bin())
        state_word = "ativada" if enabled else "desativada"
        print(f"Pasta '{entry.name}' {state_word}.")
        return 0

    if sub == "run":
        p = argparse.ArgumentParser(prog="lazydrive backup run")
        p.add_argument("--folder", default=None, help="Executa apenas esta pasta (nome ou caminho)")
        p.add_argument("--bwlimit", default=None, help="Limite de banda pontual (ex.: 5M)")
        p.add_argument("--dry-run", action="store_true", help="Simula sem enviar arquivos")
        p.add_argument("--notify", action="store_true", help="Envia notificação desktop")
        ns = p.parse_args(rest)
        if ns.bwlimit is not None:
            try:
                validate_bwlimit_spec(ns.bwlimit)
            except ValueError as exc:
                print(f"Erro: {exc}", file=sys.stderr)
                return 1
        results = backup_mod.run_all_backups(
            cfg,
            dry_run=ns.dry_run,
            on_line=lambda line: print(line, flush=True),
            notify=ns.notify,
            folder=ns.folder,
            bwlimit_override=ns.bwlimit,
        )
        if not results:
            if ns.folder:
                return 1
            if not cfg.backups or all(not e.enabled for e in cfg.backups):
                return 0
            return 1
        ok_n = sum(1 for r in results if r.ok)
        print(f"Resumo geral: {ok_n}/{len(results)} pastas OK")
        return 0 if ok_n == len(results) else 1

    if sub == "schedule":
        p = argparse.ArgumentParser(prog="lazydrive backup schedule")
        p.add_argument(
            "spec",
            nargs="?",
            default="show",
            help="show | off | hourly | daily | weekly | every:<N><m|h|d> | '<Dias> <HH:MM>' | inherit",
        )
        p.add_argument("--folder", default=None, help="Aplica apenas a esta pasta (nome ou caminho)")
        ns = p.parse_args(rest)
        if ns.spec == "show":
            sys_status = systemd.get_systemd_status(cfg)
            if ns.folder:
                entry = backup_mod._find_backup_entry(cfg, ns.folder)
                if entry is None:
                    print(f"Erro: Pasta não encontrada: {ns.folder}", file=sys.stderr)
                    return 1
                ft = sys_status.get("folder_timers", {}).get(entry.name, {})
                eff = entry.schedule or f"inherit ({cfg.schedule})"
                print(f"{entry.name}: {eff} (timer {'ativo' if ft.get('active') else 'inativo'})")
                return 0
            timer = sys_status.get("timer", {})
            print(
                f"Agendamento global: {cfg.schedule} "
                f"(timer {'ativo' if timer.get('active') else 'inativo'}, próximo: {timer.get('next_run', '-')})"
            )
            if cfg.backups:
                print("Por pasta:")
                ft_map = sys_status.get("folder_timers", {})
                for entry in cfg.backups:
                    sched_lbl = entry.schedule or f"inherit ({cfg.schedule})"
                    ft = ft_map.get(entry.name, {})
                    t_lbl = "ativo" if ft.get("active") else "inativo"
                    disabled_lbl = " [desativada]" if not entry.enabled else ""
                    print(f"  - {entry.name}: {sched_lbl} ({t_lbl}){disabled_lbl}")
            return 0

        try:
            ok, msg = backup_mod.set_folder_schedule(
                cfg,
                ns.folder,
                ns.spec,
                bin_path=resolve_lazydrive_bin(),
            )
        except ValueError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

    if sub == "exclude":
        p = argparse.ArgumentParser(prog="lazydrive backup exclude")
        ex_sub = p.add_subparsers(dest="action")

        p_list = ex_sub.add_parser("list", aliases=["ls"], help="Lista exclusões")
        p_list.add_argument("--folder", default=None, help="Pasta específica")

        p_add = ex_sub.add_parser("add", help="Adiciona padrão de exclusão")
        p_add.add_argument("pattern", help="Padrão rclone (ex.: *.log, dist/**)")
        p_add.add_argument("--folder", default=None, help="Pasta específica")

        p_rm = ex_sub.add_parser("remove", aliases=["rm"], help="Remove padrão de exclusão")
        p_rm.add_argument("pattern", help="Padrão rclone a remover")
        p_rm.add_argument("--folder", default=None, help="Pasta específica")

        ns = p.parse_args(rest)
        if not ns.action:
            p.print_help()
            return 1
        if ns.action in ("list", "ls"):
            if ns.folder:
                entry = backup_mod._find_backup_entry(cfg, ns.folder)
                if entry is None:
                    print(f"Erro: Pasta não encontrada: {ns.folder}", file=sys.stderr)
                    return 1
                print(f"Exclusões de '{entry.name}':")
                for pat in entry.excludes:
                    print(f"  - {pat}")
                if not entry.excludes:
                    print("  (nenhuma exclusão específica; usando apenas globais)")
            else:
                print("Exclusões globais:")
                for pat in cfg.excludes:
                    print(f"  - {pat}")
                if not cfg.excludes:
                    print("  (nenhuma)")
            return 0
        if ns.action == "add":
            try:
                _, msg = backup_mod.add_exclude(cfg, ns.pattern, folder=ns.folder)
            except ValueError as exc:
                print(f"Erro: {exc}", file=sys.stderr)
                return 1
            print(msg)
            return 0
        if ns.action in ("remove", "rm"):
            try:
                removed, msg = backup_mod.remove_exclude(cfg, ns.pattern, folder=ns.folder)
            except ValueError as exc:
                print(f"Erro: {exc}", file=sys.stderr)
                return 1
            print(msg, file=sys.stdout if removed else sys.stderr)
            return 0 if removed else 1

    if sub == "prune":
        p = argparse.ArgumentParser(prog="lazydrive backup prune")
        p.add_argument("--days", type=int, default=None, help="Remove snapshots mais antigos que N dias")
        p.add_argument("--keep", type=int, default=None, help="Mantém no máximo N snapshots recentes")
        p.add_argument("--dry-run", action="store_true", help="Simula sem apagar snapshots")
        ns = p.parse_args(rest)
        try:
            res = backup_mod.prune_backups(
                cfg,
                days=ns.days,
                keep=ns.keep,
                dry_run=ns.dry_run,
            )
        except ValueError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1
        print(res["summary"], file=sys.stdout if res["ok"] else sys.stderr)
        for stamp in res.get("purged_snapshots", []):
            print(f"  - {stamp}")
        return 0 if res["ok"] else 1

    if sub == "config":
        p = argparse.ArgumentParser(prog="lazydrive backup config")
        p.add_argument("action", nargs="?", default="show", choices=("show",))
        p.add_argument("--bwlimit", default=None, help="Limite de banda de backup (ex.: 5M, off, timetable)")
        p.add_argument("--bwlimit-file", default=None, help="Caminho para arquivo de timetable --bwlimit-file")
        p.add_argument("--mount-bwlimit", default=None, help="Limite de banda do mount FUSE")
        p.add_argument("--retention-days", type=int, default=None, help="Dias de retenção em _historico (0=off)")
        p.add_argument("--retention-max", type=int, default=None, help="Máximo de snapshots em _historico (0=ilimitado)")
        p.add_argument("--auto-prune", choices=("on", "off"), default=None, help="Limpeza automática após backup")
        p.add_argument("--history-limit", type=int, default=None, help="Limite de entradas no histórico local")
        ns = p.parse_args(rest)

        has_changes = any(
            v is not None
            for v in (
                ns.bwlimit,
                ns.bwlimit_file,
                ns.mount_bwlimit,
                ns.retention_days,
                ns.retention_max,
                ns.auto_prune,
                ns.history_limit,
            )
        )
        if not has_changes:
            _print_backup_config(cfg)
            return 0

        auto_prune_bool = (
            None if ns.auto_prune is None else (ns.auto_prune == "on")
        )
        try:
            updated = backup_mod.update_backup_config(
                cfg,
                bwlimit=ns.bwlimit,
                bwlimit_file=ns.bwlimit_file,
                mount_bwlimit=ns.mount_bwlimit,
                retention_days=ns.retention_days,
                retention_max_snapshots=ns.retention_max,
                auto_prune=auto_prune_bool,
                local_history_limit=ns.history_limit,
            )
        except ValueError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1
        _print_backup_config(updated)
        return 0

    # Caso padrão: lazydrive backup <pasta> [opções]
    p = argparse.ArgumentParser(prog="lazydrive backup <pasta>")
    p.add_argument("path", help="Pasta local para backup imediato")
    p.add_argument("--name", default=None, help="Nome da pasta no Drive")
    p.add_argument("--mode", choices=VALID_BACKUP_MODES, default=None, help="Modo copy ou sync")
    p.add_argument("--bwlimit", default=None, help="Limite de banda pontual (ex.: 5M)")
    p.add_argument("--dry-run", action="store_true", help="Simula sem enviar arquivos")
    p.add_argument("--notify", action="store_true", help="Envia notificação desktop")
    ns = p.parse_args(argv)

    if ns.bwlimit is not None:
        try:
            validate_bwlimit_spec(ns.bwlimit)
        except ValueError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1

    res = backup_mod.run_single_backup(
        cfg,
        source_path=Path(ns.path),
        target_name=ns.name,
        mode=ns.mode,
        dry_run=ns.dry_run,
        on_line=lambda line: print(line, flush=True),
        notify=ns.notify,
        bwlimit_override=ns.bwlimit,
    )
    print(f"Resumo: {res.summary} ({res.duration_s}s)")
    return 0 if res.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lazydrive",
        description="CLI e TUI leve para Google Drive + Strata via rclone.",
    )
    parser.add_argument("--version", action="version", version=f"lazydrive {__version__}")

    sub = parser.add_subparsers(dest="command")

    sub.add_parser("tui", help="Abre a interface TUI (padrão sem argumentos)")

    p_auth = sub.add_parser("auth", help="Faz login OAuth2 no Google Drive")
    p_auth.add_argument("--remote", default=None, help="Nome do remote rclone (padrão: gdrive)")
    p_auth.add_argument("--force", action="store_true", help="Recria configuração do remote")
    p_auth.add_argument("--client-id", default=None, help="Client ID OAuth opcional")
    p_auth.add_argument("--client-secret", default=None, help="Client Secret OAuth opcional")

    p_mount = sub.add_parser("mount", help="Monta o Google Drive em ~/GoogleDrive (pronto no Strata)")
    p_mount.add_argument("--foreground", action="store_true", help="Executa em primeiro plano")
    p_mount.add_argument("--enable-autostart", action="store_true", help="Ativa automontagem via systemd --user")
    p_mount.add_argument("--disable-autostart", action="store_true", help="Desativa automontagem via systemd --user")

    p_umount = sub.add_parser("umount", help="Desmonta o Google Drive com segurança")
    p_umount.add_argument("--lazy", action="store_true", help="Desmontagem lazy (-z) se ocupado")

    p_status = sub.add_parser("status", help="Mostra montagem, cache VFS e último backup")
    p_status.add_argument("--json", action="store_true", help="Saída em JSON")
    p_status.add_argument("--quota", action="store_true", help="Consulta espaço usado/total no Drive")

    sub.add_parser("open", help="Abre a pasta do Google Drive no Strata")
    sub.add_parser("doctor", help="Verifica dependências e saúde da integração")

    sub.add_parser("backup", help="Faz backup imediato ou gerencia backups recorrentes")
    return parser


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)

    if not args_list:
        from .tui import run_tui

        return run_tui()

    if args_list[0] == "backup":
        return _handle_backup(args_list[1:])

    parser = build_parser()
    ns = parser.parse_args(args_list)

    if ns.command in (None, "tui"):
        from .tui import run_tui

        return run_tui()
    if ns.command == "auth":
        return _cmd_auth(ns)
    if ns.command == "mount":
        return _cmd_mount(ns)
    if ns.command == "umount":
        return _cmd_umount(ns)
    if ns.command == "status":
        return _cmd_status(ns)
    if ns.command == "open":
        return _cmd_open(ns)
    if ns.command == "doctor":
        return _cmd_doctor(ns)

    parser.print_help()
    return 1
