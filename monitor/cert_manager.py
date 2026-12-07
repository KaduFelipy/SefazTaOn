"""Certificado A1 anexado pela web e guardado no cofre cifrado do servidor.

Fluxo:
- O navegador envia PFX + senha uma vez. A senha abre o certificado e é
  descartada; o PKCS#12 é regravado sem senha e cifrado com AES-256-GCM
  (`cert_vault`) usando a chave mestra que o systemd entrega ao processo.
- O certificado fica carregado em memória e no cofre: a coleta continua com a
  página fechada e volta sozinha após reiniciar o serviço.
- Quem anexa recebe um token de administração (mostrado uma única vez). Só
  esse token troca ou remove o certificado pela web; o servidor guarda apenas
  o SHA-256 dele. Pelo terminal, `python -m monitor.certctl remove` também apaga.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
from pathlib import Path
from typing import Callable

from monitor.cert_store import CertInfo, CertStore
from monitor.cert_vault import VaultError, seal_pfx, write_blob

log = logging.getLogger(__name__)


class CertLockedError(Exception):
    """Já existe certificado configurado e o token de administração não confere."""


class VaultUnavailableError(Exception):
    """O servidor não tem chave mestra configurada para gravar o cofre."""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class CertManager:
    def __init__(
        self,
        store: CertStore,
        vault_path: Path,
        *,
        key_loader: Callable[[], bytes | None],
        on_change: Callable[[str], None] | None = None,
    ) -> None:
        self._store = store
        self._vault_path = Path(vault_path)
        self._admin_path = self._vault_path.with_name(self._vault_path.name + ".admin")
        self._key_loader = key_loader
        self._on_change = on_change
        self._lock = threading.Lock()

    @property
    def admin_path(self) -> Path:
        return self._admin_path

    def configured(self) -> bool:
        return self._store.material() is not None

    def _token_ok(self, token: str | None) -> bool:
        if not token or not self._admin_path.exists():
            return False
        stored = self._admin_path.read_text(encoding="ascii").strip()
        return hmac.compare_digest(_hash(token), stored)

    def install(self, pfx: bytes, password: str, admin_token: str | None = None) -> tuple[str, CertInfo]:
        """Valida, grava no cofre e carrega. Devolve (token_de_administração, info)."""
        with self._lock:
            if self.configured() and not self._token_ok(admin_token):
                raise CertLockedError(
                    "Já existe um certificado configurado. Para trocar, use o navegador que o anexou "
                    "ou remova pelo servidor (python -m monitor.certctl remove)."
                )
            key = self._key_loader()
            if key is None:
                raise VaultUnavailableError("Cofre não configurado no servidor (chave mestra ausente).")

            # 1. Valida em memória (senha, chave privada, validade) sem tocar no cofre atual
            probe = CertStore()
            info = probe.load_pfx(pfx, password)
            # 2. Cifra sem a senha e grava de forma atômica
            blob = seal_pfx(pfx, password, key)
            write_blob(self._vault_path, blob)
            new_token = secrets.token_urlsafe(32)
            write_blob(self._admin_path, _hash(new_token).encode("ascii"))
            # 3. Troca o certificado ativo
            self._store.load_pfx(pfx, password)
            del blob, probe
        log.info("Certificado anexado pela web e gravado no cofre (válido por %s dias).", info.days_left)
        if self._on_change:
            self._on_change("loaded")
        return new_token, info

    def remove(self, admin_token: str | None) -> bool:
        with self._lock:
            if not self._token_ok(admin_token):
                return False
            for path in (self._vault_path, self._admin_path):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            self._store.clear()
        log.info("Certificado removido pela web (cofre apagado).")
        if self._on_change:
            self._on_change("removed")
        return True


def remove_vault_files(vault_path: Path) -> None:
    """Usado pelo certctl: apaga cofre e hash do token de administração."""
    vault_path = Path(vault_path)
    for path in (vault_path, vault_path.with_name(vault_path.name + ".admin")):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


__all__ = ["CertManager", "CertLockedError", "VaultUnavailableError", "VaultError", "remove_vault_files"]
