"""Máquina de estados (StatusEngine) com histerese, detecção de contingência e eventos."""
from __future__ import annotations

import statistics
import threading
from collections import deque

from . import config
from .catalog import Catalog
from .sefaz_client import Sample
from .storage import Storage

FAILURE_STATUSES = {"erro_tls", "erro_rede", "timeout", "erro_http", "rejeicao"}
DOWN_STATUSES = {"paralisado_temp", "paralisado"}
NETWORK_ERROR_STATUSES = {"erro_rede", "timeout"}


class StatusEngine:
    def __init__(self, catalogs: dict[str, Catalog] | Catalog, storage: Storage) -> None:
        self.catalogs = catalogs if isinstance(catalogs, dict) else {catalogs.documento: catalogs}
        self.storage = storage
        self._lock = threading.Lock()
        self._recent: dict[str, deque[dict]] = {}
        self._target_state: dict[str, str] = {}
        self._uf_state: dict[str, str] = {}

    def hydrate(self, target_ids: list[str]) -> None:
        """Reconstrói a janela recente a partir do SQLite na partida."""
        latest = self.storage.latest_per_target(target_ids, per_target=5)
        with self._lock:
            for tid, items in latest.items():
                dq = deque(items, maxlen=5)
                self._recent[tid] = dq
                self._target_state[tid] = self._compute_target_state(dq)

    def clear_live_states(self) -> None:
        """Marca estados em memória como desconhecidos (ex.: certificado removido)."""
        with self._lock:
            for tid in list(self._target_state):
                self._target_state[tid] = "desconhecido"
            for uf in list(self._uf_state):
                self._uf_state[uf] = "desconhecido"

    def record(self, sample: Sample) -> str:
        sdict = sample.to_dict()
        with self._lock:
            dq = self._recent.setdefault(sample.target_id, deque(maxlen=5))
            dq.append(sdict)
            old_state = self._target_state.get(sample.target_id, "desconhecido")
            new_state = self._compute_target_state(dq)
            self._target_state[sample.target_id] = new_state

        if new_state != old_state and old_state != "desconhecido":
            detail = sample.error or (f"cStat {sample.c_stat} - {sample.x_motivo}" if sample.c_stat else "")
            self.storage.enqueue_event("target", sample.target_id, old_state, new_state, detail)
            if sample.papel == "normal" and sample.uf:
                self.storage.enqueue_event("uf", f"{sample.documento}:{sample.uf}", old_state, new_state, detail)
        return new_state

    def _compute_target_state(self, dq: deque[dict]) -> str:
        if not dq:
            return "desconhecido"
        last = dq[-1]
        st = last["status"]
        if st in ("skipped", "monitor_offline"):
            return "desconhecido"
        if st == "svc_inativo":
            return "svc_inativo"
        if st in DOWN_STATUSES:
            return "fora"

        # Contagem de falhas consecutivas no fim da janela
        consec_fail = 0
        for item in reversed(dq):
            if item["status"] in FAILURE_STATUSES or item["status"] in DOWN_STATUSES:
                consec_fail += 1
            else:
                break
        if consec_fail >= 3:
            return "fora"

        total_fail = sum(1 for item in dq if item["status"] in FAILURE_STATUSES)
        if total_fail >= 1:
            return "instavel"

        if st == "online":
            lats = [item["latency_ms"] for item in dq if item["status"] == "online" and item.get("latency_ms") is not None]
            if lats and statistics.median(lats) > config.SLOW_THRESHOLD_MS:
                return "lento"
            return "operacional"
        return "desconhecido"

    def target_state(self, target_id: str) -> str:
        with self._lock:
            return self._target_state.get(target_id, "desconhecido")

    def last_sample(self, target_id: str) -> dict | None:
        with self._lock:
            dq = self._recent.get(target_id)
            return dq[-1] if dq else None

    def is_monitor_offline(self, active_target_ids: list[str]) -> bool:
        """Detecta se >80% dos alvos ativos estão falhando com erro de rede/timeout."""
        if len(active_target_ids) < 5:
            return False
        with self._lock:
            with_data = 0
            net_errs = 0
            for tid in active_target_ids:
                dq = self._recent.get(tid)
                if not dq:
                    continue
                with_data += 1
                if dq[-1]["status"] in NETWORK_ERROR_STATUSES:
                    net_errs += 1
        return with_data >= 5 and (net_errs / with_data) > 0.8
