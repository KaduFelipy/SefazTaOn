"""Armazena o certificado A1 (PFX/P12) APENAS em memória.

- O arquivo e a senha nunca são gravados em disco de forma permanente nem logados.
- `TLSContextFactory` consome os objetos em memória para montar contextos TLS
  por perfil (icp-brasil, public, icp-brasil+public).
"""
from __future__ import annotations

import re
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from cryptography import x509
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID


class CertificateError(Exception):
    pass


@dataclass(frozen=True)
class CertInfo:
    subject: str
    cnpj: str | None
    issuer: str
    not_before: str
    not_after: str
    expired: bool
    days_left: int
    expiring_soon: bool


@dataclass
class CertMaterial:
    key: object
    cert: x509.Certificate
    chain: list[x509.Certificate]
    info: CertInfo
    version: int


def _cn(name: x509.Name) -> str:
    attrs = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    return attrs[0].value if attrs else name.rfc4514_string()


def _build_info(cert: x509.Certificate) -> CertInfo:
    now = datetime.now(timezone.utc)
    subject = _cn(cert.subject)
    match = re.search(r"(\d{14})", subject)
    nb, na = cert.not_valid_before_utc, cert.not_valid_after_utc
    days_left = (na - now).days
    return CertInfo(
        subject=subject,
        cnpj=match.group(1) if match else None,
        issuer=_cn(cert.issuer),
        not_before=nb.isoformat(),
        not_after=na.isoformat(),
        expired=not (nb <= now <= na),
        days_left=days_left,
        expiring_soon=days_left <= 30,
    )


class CertStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._material: CertMaterial | None = None
        self._version = 0

    def load_pfx(self, data: bytes, password: str) -> CertInfo:
        if not data:
            raise CertificateError("Arquivo vazio.")
        try:
            key, cert, chain = pkcs12.load_key_and_certificates(
                data, password.encode("utf-8") if password else None
            )
        except Exception:
            # Mensagem genérica: não revela detalhes do arquivo/senha.
            raise CertificateError("Senha incorreta ou arquivo PFX/P12 inválido.") from None
        if key is None or cert is None:
            raise CertificateError("O arquivo não contém chave privada e certificado.")

        info = _build_info(cert)
        if info.expired:
            raise CertificateError(f"Certificado fora da validade (expirou em {info.not_after}).")

        with self._lock:
            self._version += 1
            self._material = CertMaterial(
                key=key,
                cert=cert,
                chain=list(chain or []),
                info=info,
                version=self._version,
            )
        return info

    def clear(self) -> None:
        with self._lock:
            self._version += 1
            self._material = None

    def material(self) -> CertMaterial | None:
        with self._lock:
            return self._material

    def version(self) -> int:
        with self._lock:
            return self._version

    def info(self) -> dict | None:
        with self._lock:
            return asdict(self._material.info) if self._material else None

    def public_info(self) -> dict | None:
        """Visão segura para a API pública: sem titular, CNPJ ou emissor."""
        with self._lock:
            if not self._material:
                return None
            i = self._material.info
            return {
                "loaded": True,
                "not_after": i.not_after,
                "days_left": i.days_left,
                "expiring_soon": i.expiring_soon,
                "expired": i.expired,
            }
