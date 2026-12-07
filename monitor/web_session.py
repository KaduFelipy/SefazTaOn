"""Sessão do certificado A1 anexado pelo navegador.

Regras:
- O PFX e a senha chegam no POST, são usados uma única vez para abrir o
  certificado em memória (CertStore) e descartados. Nada vai para o disco.
- O navegador recebe um token aleatório (guardado só numa variável JS, nunca
  em cookie/localStorage) e manda heartbeats enquanto a página estiver aberta.
- Ao sair da página o navegador envia um beacon de encerramento. Se o beacon
  se perder (aba morta, queda de rede), o certificado é descartado quando os
  heartbeats param por mais de `ttl` segundos.
- Só existe uma sessão por vez: o monitor tem um único certificado ativo.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from typing import Callable

from monitor.cert_store import CertInfo, CertStore

log = logging.getLogger(__name__)


class SessionBusyError(Exception):
    pass


class WebCertSession:
    def __init__(
        self,
        store: CertStore,
        *,
        ttl: float = 150.0,
        on_loaded: Callable[[], None] | None = None,
        on_cleared: Callable[[str], None] | None = None,
    ) -> None:
        self._store = store
        self._ttl = ttl
        self._on_loaded = on_loaded
        self._on_cleared = on_cleared
        self._lock = threading.Lock()
        self._token_hash: bytes | None = None
        self._last_seen = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _hash(token: str) -> bytes:
        return hashlib.sha256(token.encode("utf-8")).digest()

    @property
    def ttl(self) -> float:
        return self._ttl

    def active(self) -> bool:
        with self._lock:
            return self._token_hash is not None

    def _matches_locked(self, token: str | None) -> bool:
        if not token or self._token_hash is None:
            return False
        return hmac.compare_digest(self._hash(token), self._token_hash)

    def open(self, pfx: bytes, password: str) -> tuple[str, CertInfo]:
        """Abre o PFX em memória e devolve (token, info). Levanta CertificateError/SessionBusyError."""
        with self._lock:
            if self._token_hash is not None:
                raise SessionBusyError("Já existe um certificado ativo em outra sessão.")
            if self._store.material() is not None:
                raise SessionBusyError("O servidor já está usando um certificado próprio.")
            info = self._store.load_pfx(pfx, password)
            token = secrets.token_urlsafe(32)
            self._token_hash = self._hash(token)
            self._last_seen = time.monotonic()
        log.info("Certificado anexado pela web (sessão ativa, ttl=%ss).", int(self._ttl))
        if self._on_loaded:
            self._on_loaded()
        return token, info

    def heartbeat(self, token: str | None) -> bool:
        with self._lock:
            if not self._matches_locked(token):
                return False
            self._last_seen = time.monotonic()
            return True

    def close(self, token: str | None, reason: str = "encerrada pelo usuário") -> bool:
        with self._lock:
            if not self._matches_locked(token):
                return False
            self._clear_locked()
        self._notify_cleared(reason)
        return True

    def _clear_locked(self) -> None:
        self._token_hash = None
        self._last_seen = 0.0
        self._store.clear()

    def _notify_cleared(self, reason: str) -> None:
        log.info("Certificado da web descartado da memória (%s).", reason)
        if self._on_cleared:
            self._on_cleared(reason)

    def expire_if_idle(self) -> bool:
        with self._lock:
            if self._token_hash is None or time.monotonic() - self._last_seen <= self._ttl:
                return False
            self._clear_locked()
        self._notify_cleared("página fechada / sem heartbeat")
        return True

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._reaper, name="cert-session-reaper", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _reaper(self) -> None:
        while not self._stop.wait(5.0):
            try:
                self.expire_if_idle()
            except Exception:  # nunca derruba o processo
                log.exception("Falha ao expirar sessão do certificado")
