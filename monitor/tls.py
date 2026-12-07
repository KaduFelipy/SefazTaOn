"""Fábrica de contextos TLS (mTLS) e sessões `requests.Session` reutilizáveis.

Cada perfil define quais CAs validam o servidor da SEFAZ:
- `icp-brasil`: apenas as ACs Raiz da ICP-Brasil (bundle do projeto).
- `public`: CAs padrão do sistema operacional.
- `icp-brasil+public`: CAs padrão do sistema + ACs Raiz da ICP-Brasil.

As sessões `requests.Session` mantêm pool keep-alive usando o `SSLContext`
em memória (via `HTTPAdapter` customizado), sem deixar arquivos em disco.
"""
from __future__ import annotations

import os
import secrets
import ssl
import tempfile
import threading

import time

import requests
from cryptography.hazmat.primitives import serialization
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.poolmanager import PoolManager

from . import config
from .cert_store import CertMaterial, CertStore

# --- Medição real de connect (DNS + TCP) e handshake TLS ---------------------
# Cada requisição roda inteira em uma única thread do pool, então os tempos da
# conexão aberta durante ela são registrados em um thread-local e lidos logo
# depois por `check_status`. Conexões keep-alive reaproveitadas não passam por
# `connect()`, e isso é reportado como reuso (não há handshake a medir).
_timing = threading.local()


def reset_conn_timing() -> None:
    _timing.connect_ms = None
    _timing.tls_ms = None
    _timing.opened = False


def read_conn_timing() -> tuple[float | None, float | None, bool]:
    """Retorna (connect_ms, tls_ms, abriu_conexao_nova) desde o último reset."""
    return (
        getattr(_timing, "connect_ms", None),
        getattr(_timing, "tls_ms", None),
        getattr(_timing, "opened", False),
    )


class _TimedHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        _timing.opened = True
        t0 = time.perf_counter()
        sock = super()._new_conn()
        self._sefaz_tcp_end = time.perf_counter()
        _timing.connect_ms = round((self._sefaz_tcp_end - t0) * 1000, 1)
        return sock

    def connect(self) -> None:
        self._sefaz_tcp_end = None
        super().connect()
        if self._sefaz_tcp_end is not None:
            _timing.tls_ms = round((time.perf_counter() - self._sefaz_tcp_end) * 1000, 1)


class _TimedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _TimedHTTPSConnection


class _SSLContextAdapter(HTTPAdapter):
    """HTTPAdapter que injeta nosso `ssl.SSLContext` em memória no urllib3."""

    def __init__(self, ssl_context: ssl.SSLContext, **kwargs) -> None:
        self._ssl_context = ssl_context
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["ssl_context"] = self._ssl_context
        if not config.VERIFY_TLS:
            pool_kwargs["assert_hostname"] = False
        self.poolmanager = PoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            **pool_kwargs,
        )
        # Dict novo: o padrão do urllib3 é compartilhado pelo módulo inteiro.
        self.poolmanager.pool_classes_by_scheme = {
            "http": HTTPConnectionPool,
            "https": _TimedHTTPSConnectionPool,
        }


def _base_context(profile: str, ca_override: str | None = None) -> ssl.SSLContext:
    if ca_override:
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca_override)
    elif profile == "icp-brasil":
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=config.CA_BUNDLE)
    elif profile == "public":
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    elif profile == "icp-brasil+public":
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        if config.CA_BUNDLE and os.path.exists(config.CA_BUNDLE):
            ctx.load_verify_locations(cafile=config.CA_BUNDLE)
    else:
        raise ValueError(f"Perfil TLS desconhecido: {profile}")

    # Fixa TLS 1.2: evita ClientHello TLS 1.3 > 1 MTU (ML-KEM no OpenSSL 3.5+)
    # que firewalls/balanceadores da SEFAZ (ex.: NFC-e SP) derrubam com TCP RST.
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    if not config.VERIFY_TLS:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _build_context(material: CertMaterial, profile: str, ca_override: str | None = None) -> ssl.SSLContext:
    ephemeral = secrets.token_bytes(32)
    pem = material.key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(ephemeral),
    )
    pem += material.cert.public_bytes(serialization.Encoding.PEM)
    for extra in material.chain:
        pem += extra.public_bytes(serialization.Encoding.PEM)

    ctx = _base_context(profile, ca_override=ca_override)
    _load_chain_from_memory(ctx, pem, ephemeral)
    return ctx


def _load_chain_from_memory(ctx: ssl.SSLContext, pem: bytes, password: bytes) -> None:
    """`load_cert_chain` só aceita caminho de arquivo.

    - Linux: usa `memfd_create`, um arquivo anônimo que existe só na RAM
      (acessível via /proc/self/fd/N) e some ao fechar o descritor.
    - Outros sistemas (dev local): arquivo temporário removido no `finally`.
    Em ambos os casos a chave está cifrada com a senha descartável `password`.
    """
    if hasattr(os, "memfd_create") and os.path.isdir("/proc/self/fd"):
        fd = os.memfd_create("sefaztaon-cert", getattr(os, "MFD_CLOEXEC", 0))
        try:
            os.write(fd, pem)
            ctx.load_cert_chain(certfile=f"/proc/self/fd/{fd}", password=password)
        finally:
            os.close(fd)
        return

    fd, path = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(pem)
        ctx.load_cert_chain(certfile=path, password=password)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def build_session(ctx: ssl.SSLContext) -> requests.Session:
    session = requests.Session()
    adapter = _SSLContextAdapter(ctx, pool_connections=4, pool_maxsize=2, max_retries=0)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": "SefazTaOn/2.0 (NFeStatusServico4)",
        "Accept": "application/soap+xml, text/xml, */*",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
    })
    return session


class TLSContextFactory:
    def __init__(self, store: CertStore, ca_override: str | None = None) -> None:
        self._store = store
        self._ca_override = ca_override
        self._lock = threading.Lock()
        self._cache_version = -1
        self._contexts: dict[str, ssl.SSLContext] = {}
        self._sessions: dict[tuple[str, str], requests.Session] = {}

    def _clear_locked(self) -> None:
        for sess in self._sessions.values():
            try:
                sess.close()
            except Exception:
                pass
        self._sessions.clear()
        self._contexts.clear()
        self._cache_version = -1

    def invalidate(self) -> None:
        with self._lock:
            self._clear_locked()

    def context(self, profile: str = "icp-brasil+public") -> ssl.SSLContext | None:
        mat = self._store.material()
        if mat is None:
            self.invalidate()
            return None

        with self._lock:
            if self._cache_version != mat.version:
                self._clear_locked()
                self._cache_version = mat.version
            ctx = self._contexts.get(profile)
            if ctx is None:
                ctx = _build_context(mat, profile, ca_override=self._ca_override)
                self._contexts[profile] = ctx
            return ctx

    def session(self, profile: str = "icp-brasil+public", key: str = "default") -> requests.Session | None:
        ctx = self.context(profile)
        if ctx is None:
            return None
        cache_key = (profile, key)
        with self._lock:
            sess = self._sessions.get(cache_key)
            if sess is None:
                sess = build_session(ctx)
                self._sessions[cache_key] = sess
            return sess
