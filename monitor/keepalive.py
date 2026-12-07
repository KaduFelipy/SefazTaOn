"""Keep-alive para hospedagens que hibernam sem tráfego (ex.: plano gratuito do Render).

O Render desliga o serviço após ~15 min sem tráfego de entrada. Este thread
faz um GET na URL pública do próprio serviço em intervalos ALEATÓRIOS entre
`min_s` e `max_s` (padrão 10–14 min), passando pelo proxy do Render, o que
conta como tráfego e mantém o serviço acordado.

A URL vem de `KEEPALIVE_URL` ou, no Render, de `RENDER_EXTERNAL_URL`
(definida automaticamente). Sem URL, o keep-alive fica desligado (uso local).
"""
from __future__ import annotations

import logging
import random
import threading

import requests

log = logging.getLogger(__name__)


class KeepAlive:
    def __init__(self, base_url: str | None, *, min_s: float = 600.0, max_s: float = 840.0,
                 path: str = "/api/v1/health") -> None:
        self.url = (base_url.rstrip("/") + path) if base_url else None
        self.min_s = min_s
        self.max_s = max(min_s, max_s)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def next_delay(self) -> float:
        return random.uniform(self.min_s, self.max_s)

    def start(self) -> bool:
        if not self.url:
            log.info("Keep-alive desligado (sem KEEPALIVE_URL/RENDER_EXTERNAL_URL).")
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="keepalive", daemon=True)
        self._thread.start()
        log.info("Keep-alive ativo: %s a cada %d–%d min (aleatório).",
                 self.url, int(self.min_s // 60), int(self.max_s // 60))
        return True

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while True:
            delay = self.next_delay()
            log.info("Próximo keep-alive em %.1f min.", delay / 60)
            if self._stop.wait(delay):
                return
            try:
                r = requests.get(self.url, timeout=30, headers={"User-Agent": "SefazTaOn-keepalive"})
                log.info("Keep-alive -> HTTP %s", r.status_code)
            except requests.RequestException as exc:
                log.warning("Keep-alive falhou: %s", exc)
