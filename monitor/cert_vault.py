"""Cofre do certificado A1: arquivo cifrado com AES-256-GCM e chave mestra fora dele.

Formato de `cert.enc`:  MAGIC (4 bytes) | nonce (12 bytes) | ciphertext+tag
O texto claro é um PKCS#12 *sem senha*, que só existe em memória: a senha
original do PFX é usada uma única vez na importação e descartada.

Origem da chave mestra (32 bytes em base64), na ordem:
1. `$CREDENTIALS_DIRECTORY/sefaztaon-master-key`: entregue pelo systemd
   (`LoadCredentialEncrypted=`), descifrada só em RAM para o serviço;
2. variável `SEFAZTAON_MASTER_KEY` (desenvolvimento local);
3. arquivo indicado por `SEFAZTAON_MASTER_KEY_FILE` (`-` = stdin);
4. arquivo padrão `~/.sefaztaon/master.key` (desenvolvimento local), se existir.
"""
from __future__ import annotations

import base64
import binascii
import os
import secrets
import sys
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import pkcs12

MAGIC = b"STO1"
AAD = b"sefaztaon/cert-vault/v1"
NONCE_LEN = 12
CREDENTIAL_NAME = "sefaztaon-master-key"
DEFAULT_KEY_FILE = Path.home() / ".sefaztaon" / "master.key"


class VaultError(Exception):
    pass


def generate_master_key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def _decode_key(raw: str | bytes) -> bytes:
    text = raw.decode("ascii", "strict") if isinstance(raw, bytes) else raw
    try:
        key = base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise VaultError("Chave mestra inválida: esperado base64 de 32 bytes.") from None
    if len(key) != 32:
        raise VaultError("Chave mestra inválida: precisa ter 32 bytes (AES-256).")
    return key


def load_master_key(key_file: str | None = None) -> bytes | None:
    """Retorna a chave mestra ou None se nenhuma fonte estiver configurada."""
    if key_file:
        raw = sys.stdin.read() if key_file == "-" else Path(key_file).read_text(encoding="utf-8-sig")
        return _decode_key(raw)
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        path = Path(cred_dir) / CREDENTIAL_NAME
        if path.exists():
            return _decode_key(path.read_bytes())
    env = os.environ.get("SEFAZTAON_MASTER_KEY")
    if env:
        return _decode_key(env)
    env_file = os.environ.get("SEFAZTAON_MASTER_KEY_FILE")
    if env_file:
        return load_master_key(env_file)
    if DEFAULT_KEY_FILE.is_file():
        return load_master_key(str(DEFAULT_KEY_FILE))
    return None


def seal_pfx(pfx: bytes, password: str, master_key: bytes) -> bytes:
    """Abre o PFX com a senha e devolve o blob cifrado (sem a senha)."""
    try:
        key, cert, chain = pkcs12.load_key_and_certificates(
            pfx, password.encode("utf-8") if password else None
        )
    except Exception:
        raise VaultError("Senha incorreta ou arquivo PFX/P12 inválido.") from None
    if key is None or cert is None:
        raise VaultError("O arquivo não contém chave privada e certificado.")
    plain = pkcs12.serialize_key_and_certificates(
        b"sefaztaon", key, cert, chain or None, serialization.NoEncryption()
    )
    nonce = secrets.token_bytes(NONCE_LEN)
    return MAGIC + nonce + AESGCM(master_key).encrypt(nonce, plain, AAD)


def open_blob(blob: bytes, master_key: bytes) -> bytes:
    """Devolve o PKCS#12 sem senha (somente em memória)."""
    if len(blob) < len(MAGIC) + NONCE_LEN + 16 or not blob.startswith(MAGIC):
        raise VaultError("Arquivo do cofre inválido ou de versão desconhecida.")
    nonce = blob[len(MAGIC):len(MAGIC) + NONCE_LEN]
    try:
        return AESGCM(master_key).decrypt(nonce, blob[len(MAGIC) + NONCE_LEN:], AAD)
    except InvalidTag:
        raise VaultError("Não foi possível abrir o cofre: chave mestra errada ou arquivo adulterado.") from None


def write_blob(path: Path, blob: bytes) -> None:
    """Grava de forma atômica com permissão 600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_into_store(store, path: Path, master_key: bytes | None):
    """Carrega o cofre no CertStore (memória). Retorna CertInfo ou None se não houver cofre."""
    if not path.exists():
        return None
    if master_key is None:
        raise VaultError(
            f"Cofre encontrado em {path}, mas nenhuma chave mestra foi fornecida "
            "(systemd credential, SEFAZTAON_MASTER_KEY ou SEFAZTAON_MASTER_KEY_FILE)."
        )
    plain = open_blob(path.read_bytes(), master_key)
    try:
        return store.load_pfx(plain, "")
    finally:
        del plain
