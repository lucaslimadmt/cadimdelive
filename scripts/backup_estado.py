"""Cria, verifica e recupera snapshots do Cadim de Live."""

import argparse
import sqlite3
from pathlib import Path

from filelock import Timeout
from loguru import logger

from src.utils.cost_policy import CostBlocked
from src.utils.paths import PROFILES_DIR, ROOT
from src.utils.state_backup import BackupError, create_snapshot, prune_snapshots, restore_snapshot, verify_snapshot


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pasta", type=Path, default=ROOT / "data" / "backups", help="Pasta local de snapshots")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("criar", help="Cria um snapshot do estado atual")
    commands.add_parser("verificar", help="Valida um snapshot").add_argument("snapshot", type=Path)
    restore = commands.add_parser("restaurar", help="Restaura em uma pasta nova e isolada")
    restore.add_argument("snapshot", type=Path)
    restore.add_argument("destino", type=Path)
    commands.add_parser("limpar", help="Aplica retenção somente aos snapshots locais válidos").add_argument(
        "--manter", type=int, default=7,
    )
    for name, help_text in (
        ("drive-conectar", "Autoriza a integração opcional do Google Drive"),
        ("drive-enviar", "Copia um snapshot ao Drive"),
        ("drive-listar", "Lista os snapshots privados do Cadim no Drive"),
        ("drive-baixar", "Recupera um snapshot do Drive para a pasta local"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument(
            "--standard-sem-faturamento", action="store_true",
            help="Confirma que o projeto OAuth está no nível Standard sem conta de faturamento",
        )
        if name == "drive-enviar":
            command.add_argument("snapshot", type=Path)
        elif name == "drive-baixar":
            command.add_argument("arquivo_id")
    return parser


def _remote(args: argparse.Namespace) -> None:
    from src.utils.drive_backup import DRIVE_ERRORS, DriveBackups, drive_error

    drive = DriveBackups(PROFILES_DIR, standard_without_billing=args.standard_sem_faturamento)
    try:
        if args.command == "drive-conectar":
            drive.connect()
            logger.success("Drive autorizado para snapshots privados.")
        elif args.command == "drive-enviar":
            logger.success("Snapshot conferido no Drive | ID {}", drive.upload(args.snapshot))
        elif args.command == "drive-listar":
            items = drive.list_backups()
            for item in items:
                print(item["id"], item["name"])
            logger.info("{} snapshot(s) privado(s) no Drive.", len(items))
        else:
            logger.success("Snapshot do Drive conferido | {}", drive.download(args.arquivo_id, args.pasta))
    except DRIVE_ERRORS as error:
        raise BackupError(drive_error(error)) from error


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command.startswith("drive-"):
            _remote(args)
        elif args.command == "criar":
            logger.success("Snapshot criado | {}", create_snapshot(ROOT, args.pasta))
        elif args.command == "limpar":
            for path in prune_snapshots(args.pasta, args.manter):
                logger.info("Snapshot antigo removido | {}", path)
        else:
            if args.command == "restaurar":
                manifest = restore_snapshot(args.snapshot, args.destino)
                logger.success("Snapshot restaurado em pasta isolada | {}", args.destino.resolve())
            else:
                manifest = verify_snapshot(args.snapshot)
            print(manifest.model_dump_json(indent=2))
    except (BackupError, CostBlocked, Timeout, sqlite3.Error, OSError, ValueError) as error:
        logger.error("Backup | {}", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
