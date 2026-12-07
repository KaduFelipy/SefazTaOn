"""Gerência do certificado A1 pelo terminal (alternativa ao anexo pela página).

Uso:
  python -m monitor.certctl genkey                  # gera uma chave mestra nova (base64)
  python -m monitor.certctl import ARQUIVO.pfx      # pede a senha e grava o cofre cifrado
  python -m monitor.certctl info                    # validade do certificado no cofre
  python -m monitor.certctl remove                  # apaga o cofre

A chave mestra vem de SEFAZTAON_MASTER_KEY, de SEFAZTAON_MASTER_KEY_FILE ou de
--key-file (use `-` para ler da entrada padrão).
Depois de importar ou remover, reinicie o serviço para ele recarregar o cofre.
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from . import config
from .cert_manager import remove_vault_files
from .cert_store import CertificateError, CertStore
from .cert_vault import (
    VaultError,
    generate_master_key,
    load_into_store,
    load_master_key,
    open_blob,
    seal_pfx,
    write_blob,
)


def _require_key(args) -> bytes:
    key = load_master_key(args.key_file)
    if key is None:
        raise VaultError(
            "Chave mestra não encontrada. Gere com `genkey` em ~/.sefaztaon/master.key, "
            "defina SEFAZTAON_MASTER_KEY(_FILE) ou use --key-file."
        )
    return key


def cmd_genkey(_args) -> int:
    print(generate_master_key())
    return 0


def cmd_import(args) -> int:
    key = _require_key(args)
    src = Path(args.pfx)
    pfx = src.read_bytes()
    if len(pfx) > 64 * 1024:
        raise VaultError("Arquivo muito grande para um certificado A1 (máx. 64 KB).")
    password = getpass.getpass("Senha do certificado (não será armazenada): ")
    try:
        blob = seal_pfx(pfx, password, key)
    finally:
        del password, pfx

    # Valida o que foi selado antes de substituir o cofre atual
    store = CertStore()
    try:
        info = store.load_pfx(open_blob(blob, key), "")
    except CertificateError as exc:
        raise VaultError(str(exc)) from None
    finally:
        store.clear()

    write_blob(args.vault, blob)
    print(f"Cofre gravado em {args.vault}")
    print(f"Válido até {info.not_after} ({info.days_left} dias).")
    print("Agora você pode apagar o .pfx original deste servidor e reiniciar o serviço:")
    print("  sudo systemctl restart sefaztaon")
    return 0


def cmd_info(args) -> int:
    if not args.vault.exists():
        print(f"Nenhum cofre em {args.vault}.")
        return 1
    store = CertStore()
    try:
        info = load_into_store(store, args.vault, _require_key(args))
    except CertificateError as exc:
        raise VaultError(str(exc)) from None
    finally:
        store.clear()
    print(f"Titular:  {info.subject}")
    print(f"Emissor:  {info.issuer}")
    print(f"Validade: {info.not_before}  ->  {info.not_after} ({info.days_left} dias)")
    return 0


def cmd_remove(args) -> int:
    if not args.vault.exists():
        print(f"Nenhum cofre em {args.vault}.")
        return 0
    if not args.yes:
        answer = input(f"Apagar {args.vault}? O monitor ficará sem certificado. [s/N] ")
        if answer.strip().lower() not in ("s", "sim", "y", "yes"):
            print("Cancelado.")
            return 1
    remove_vault_files(args.vault)
    print("Cofre removido. Reinicie o serviço: sudo systemctl restart sefaztaon")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m monitor.certctl", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--vault", type=Path, default=config.CERT_VAULT_PATH,
                        help=f"caminho do cofre (padrão: {config.CERT_VAULT_PATH})")
    parser.add_argument("--key-file", help="arquivo com a chave mestra em base64 (- = stdin)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("genkey", help="gera uma chave mestra nova").set_defaults(func=cmd_genkey)
    p_imp = sub.add_parser("import", help="importa um .pfx/.p12 para o cofre")
    p_imp.add_argument("pfx")
    p_imp.set_defaults(func=cmd_import)
    sub.add_parser("info", help="mostra a validade do certificado no cofre").set_defaults(func=cmd_info)
    p_rm = sub.add_parser("remove", help="apaga o cofre")
    p_rm.add_argument("-y", "--yes", action="store_true")
    p_rm.set_defaults(func=cmd_remove)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (VaultError, OSError) as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
