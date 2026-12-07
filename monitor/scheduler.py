"""Agendador multi-documento (NF-e, NFC-e, CT-e) e multi-UF com staggering, pool e limite por host."""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from urllib.parse import urlparse

from . import config
from .catalog import Catalog
from .sefaz_client import Sample, check_status
from .status import StatusEngine
from .storage import Storage
from .tls import TLSContextFactory

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Target:
    id: str
    documento: str      # NFe | NFCe | CTe
    autorizador: str
    uf: str
    cuf: int
    ambiente: int
    papel: str          # normal | contingencia
    url: str
    hostname: str
    tls_profile: str
    ns_doc: str
    ns_wsdl: str
    dados_tag: str
    root_tag: str
    versao_layout: str
    soap_action: str
    timeout: float | None
    min_interval: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class _TargetRuntime:
    next_run: float
    in_flight: bool = False
    consecutive_errors: int = 0
    paused_until: float = 0.0
    last_manual_run: float = 0.0


def _stable_offset(target_id: str, interval: int) -> float:
    digest = hashlib.sha256(target_id.encode("utf-8")).digest()
    val = int.from_bytes(digest[:4], "big")
    return float(val % max(1, interval))


def _session_key(target: Target) -> str:
    """Chave da sessão dedicada: cada estado (UF) tem sua própria `requests.Session`."""
    return f"SVC:{target.autorizador}" if target.papel == "contingencia" else target.uf


class MonitorScheduler:
    def __init__(
        self,
        catalogs: dict[str, Catalog] | Catalog,
        tls_factory: TLSContextFactory,
        storage: Storage,
        status_engine: StatusEngine,
    ) -> None:
        self.catalogs: dict[str, Catalog] = (
            catalogs if isinstance(catalogs, dict) else {catalogs.documento: catalogs}
        )
        self.tls_factory = tls_factory
        self.storage = storage
        self.status_engine = status_engine

        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pool = ThreadPoolExecutor(max_workers=config.WORKERS, thread_name_prefix="sefaz-worker")
        self._host_sems: dict[str, threading.Semaphore] = {}

        # Configurações vêm das variáveis de ambiente (não há edição pela interface/API)
        self.ambiente: int = config.DEFAULT_AMBIENTE
        self.mode: str = config.DEFAULT_MODE
        self.probe: str = config.DEFAULT_PROBE
        self.selected_ufs: list[str] = list(config.DEFAULT_UFS)
        self.active_docs: list[str] = [d for d in config.DEFAULT_DOCS if d in self.catalogs] or list(self.catalogs)
        self.include_contingencia: bool = config.DEFAULT_CONTINGENCIA
        self.interval: int = config.INTERVAL_SECONDS

        self._targets: dict[str, Target] = {}
        self._runtime: dict[str, _TargetRuntime] = {}
        self._uf_to_target: dict[tuple[str, str], str] = {}   # (doc, uf) -> target_id
        self._svc_to_target: dict[tuple[str, str], str] = {}  # (doc, svc_id) -> target_id
        self._last_tick: float = 0.0

        self._rebuild_targets()

    def _all_uf_siglas(self) -> set[str]:
        first = next(iter(self.catalogs.values()))
        return set(first.ufs.keys())

    def settings_dict(self) -> dict:
        with self._lock:
            return {
                "ambiente": self.ambiente,
                "mode": self.mode,
                "probe": self.probe,
                "ufs": list(self.selected_ufs),
                "docs": list(self.active_docs),
                "available_docs": list(self.catalogs.keys()),
                "contingencia": self.include_contingencia,
                "interval": self.interval,
                "target_count": len(self._targets),
            }

    def update_settings(
        self,
        *,
        ambiente: int | None = None,
        mode: str | None = None,
        probe: str | None = None,
        ufs: list[str] | None = None,
        docs: list[str] | None = None,
        contingencia: bool | None = None,
        interval: int | None = None,
    ) -> dict:
        with self._lock:
            if ambiente is not None:
                if ambiente not in (1, 2):
                    raise ValueError("Ambiente inválido (1=Produção, 2=Homologação).")
                self.ambiente = ambiente
            if mode is not None:
                if mode not in ("uf", "autorizador"):
                    raise ValueError("Modo inválido (uf ou autorizador).")
                self.mode = mode
            if probe is not None:
                if probe not in ("head", "soap"):
                    raise ValueError("Tipo de consulta inválido (head ou soap).")
                self.probe = probe
            if ufs is not None:
                valid_ufs = self._all_uf_siglas()
                self.selected_ufs = [u.upper() for u in ufs if u.upper() in valid_ufs]
            if docs is not None:
                clean_docs = [d for d in docs if d in self.catalogs]
                if not clean_docs:
                    raise ValueError("Selecione ao menos um documento (NFe, NFCe ou CTe).")
                self.active_docs = clean_docs
            if contingencia is not None:
                self.include_contingencia = bool(contingencia)
            if interval is not None:
                if interval < 15 or interval > 3600:
                    raise ValueError("Intervalo deve ficar entre 15 e 3600 segundos.")
                self.interval = int(interval)
            self._rebuild_targets_locked()

        self._wake.set()
        return self.settings_dict()

    def _rebuild_targets(self) -> None:
        with self._lock:
            self._rebuild_targets_locked()

    def _make_target(self, cat: Catalog, aid: str, uf_sigla: str, cuf: int, papel: str) -> Target:
        aut = cat.autorizadores[aid]
        url = aut.urls[self.ambiente]
        tid = f"{cat.documento}:{aid}:{cuf}:{self.ambiente}"
        return Target(
            id=tid,
            documento=cat.documento,
            autorizador=aid,
            uf=uf_sigla,
            cuf=cuf,
            ambiente=self.ambiente,
            papel=papel,
            url=url,
            hostname=urlparse(url).hostname or "",
            tls_profile=aut.tls_profile,
            ns_doc=cat.ns_doc,
            ns_wsdl=cat.ns_wsdl,
            dados_tag=cat.dados_tag,
            root_tag=cat.root_tag,
            versao_layout=cat.versao_layout,
            soap_action=aut.soap_action,
            timeout=aut.timeout,
            min_interval=aut.min_interval,
        )

    def _rebuild_targets_locked(self) -> None:
        targets: dict[str, Target] = {}
        uf_to_target: dict[tuple[str, str], str] = {}
        svc_to_target: dict[tuple[str, str], str] = {}

        for doc in self.active_docs:
            cat = self.catalogs.get(doc)
            if not cat:
                continue

            if self.selected_ufs:
                active_ufs = [cat.ufs[u] for u in self.selected_ufs if u in cat.ufs]
            else:
                active_ufs = list(cat.ufs.values())

            if self.mode == "autorizador":
                by_aut: dict[str, list] = {}
                for uf in active_ufs:
                    by_aut.setdefault(uf.autorizador, []).append(uf)
                for aid, ufs_list in by_aut.items():
                    rep_uf = cat.ufs[aid] if aid in cat.ufs else ufs_list[0]
                    t = self._make_target(cat, aid, rep_uf.sigla, rep_uf.cuf, "normal")
                    targets[t.id] = t
                    for uf in ufs_list:
                        uf_to_target[(doc, uf.sigla)] = t.id
            else:
                for uf in active_ufs:
                    t = self._make_target(cat, uf.autorizador, uf.sigla, uf.cuf, "normal")
                    targets[t.id] = t
                    uf_to_target[(doc, uf.sigla)] = t.id

            if self.include_contingencia:
                for aid, aut in cat.autorizadores.items():
                    if aut.tipo != "contingencia":
                        continue
                    rep_sigla = aut.uf_representativa or ("SP" if "AN" in aid or "RS" in aid else "PR")
                    rep_uf = cat.ufs[rep_sigla]
                    t = self._make_target(cat, aid, rep_uf.sigla, rep_uf.cuf, "contingencia")
                    targets[t.id] = t
                    svc_to_target[(doc, aid)] = t.id

        now = time.monotonic()
        new_rt: dict[str, _TargetRuntime] = {}
        for tid, t in targets.items():
            if tid in self._runtime:
                new_rt[tid] = self._runtime[tid]
            else:
                eff = max(self.interval, t.min_interval or 0)
                offset = _stable_offset(tid, eff)
                new_rt[tid] = _TargetRuntime(next_run=now + offset)
            self._host_sems.setdefault(_session_key(t), threading.Semaphore(config.MAX_PER_HOST))

        self._targets = targets
        self._runtime = new_rt
        self._uf_to_target = uf_to_target
        self._svc_to_target = svc_to_target
        self.status_engine.hydrate(list(targets.keys()))

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="sefaz-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self._pool.shutdown(wait=False)

    def targets(self, doc: str | None = None) -> list[Target]:
        with self._lock:
            if doc:
                return [t for t in self._targets.values() if t.documento == doc]
            return list(self._targets.values())

    def target_for_uf(self, uf: str, doc: str = "NFe") -> Target | None:
        with self._lock:
            tid = self._uf_to_target.get((doc, uf.upper()))
            return self._targets.get(tid) if tid else None

    def svc_target_for_uf(self, uf: str, doc: str = "NFe") -> Target | None:
        cat = self.catalogs.get(doc)
        if not cat:
            return None
        uf_obj = cat.ufs.get(uf.upper())
        if not uf_obj or not uf_obj.contingencia:
            return None
        with self._lock:
            tid = self._svc_to_target.get((doc, uf_obj.contingencia))
            return self._targets.get(tid) if tid else None

    def trigger_initial_sweep(self) -> None:
        """Agenda uma primeira varredura espalhada em até 25s logo após anexar o certificado."""
        now = time.monotonic()
        with self._lock:
            tids = sorted(self._targets.keys())
            span = min(25.0, float(self.interval))
            step = span / max(1, len(tids))
            for i, tid in enumerate(tids):
                rt = self._runtime[tid]
                rt.paused_until = 0.0
                rt.consecutive_errors = 0
                rt.next_run = now + i * step
        self._wake.set()

    def trigger_target(self, target_id: str) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            target = self._targets.get(target_id)
            rt = self._runtime.get(target_id)
            if not target or not rt:
                return False, "Alvo não encontrado."
            if now - rt.last_manual_run < 15.0:
                return False, "Aguarde 15s entre testes manuais no mesmo alvo."
            if rt.in_flight:
                return False, "Alvo já está em execução."
            rt.last_manual_run = now
            rt.paused_until = 0.0
            rt.next_run = now
        self._wake.set()
        return True, "Consulta agendada."

    def health_info(self) -> dict:
        now = time.monotonic()
        with self._lock:
            in_flight = sum(1 for rt in self._runtime.values() if rt.in_flight)
            in_backoff = sum(1 for rt in self._runtime.values() if rt.consecutive_errors >= 2 or rt.paused_until > now)
            total = len(self._targets)
        return {
            "scheduler_alive": bool(self._thread and self._thread.is_alive()),
            "last_tick_age_s": round(now - self._last_tick, 1) if self._last_tick else None,
            "targets_total": total,
            "targets_in_flight": in_flight,
            "targets_in_backoff": in_backoff,
            "writer_queue": self.storage.queue_size(),
            "db_size_bytes": self.storage.db_size_bytes(),
        }

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._last_tick = time.monotonic()
            has_cert = self.tls_factory.context("icp-brasil+public") is not None
            if has_cert:
                now = time.monotonic()
                due: list[Target] = []
                with self._lock:
                    for tid, target in self._targets.items():
                        rt = self._runtime[tid]
                        if rt.paused_until > now:
                            continue
                        if rt.next_run <= now:
                            if rt.in_flight:
                                log.debug("Pulando %s (ainda em execução)", tid)
                                rt.next_run = now + max(self.interval, target.min_interval or 0)
                                continue
                            rt.in_flight = True
                            due.append(target)
                for target in due:
                    self._pool.submit(self._execute, target)
            self._wake.wait(1.0)
            self._wake.clear()

    def _execute(self, target: Target) -> None:
        skey = _session_key(target)
        session = self.tls_factory.session(target.tls_profile, key=skey)
        if session is None:
            with self._lock:
                rt = self._runtime.get(target.id)
                if rt:
                    rt.in_flight = False
            return

        sem = self._host_sems.get(skey)
        sample: Sample | None = None
        try:
            if sem is not None:
                sem.acquire()
            try:
                sample = check_status(
                    session,
                    url=target.url,
                    cuf=target.cuf,
                    ambiente=target.ambiente,
                    probe=self.probe,
                    documento=target.documento,
                    target_id=target.id,
                    autorizador=target.autorizador,
                    uf=target.uf,
                    papel=target.papel,
                    ns_doc=target.ns_doc,
                    ns_wsdl=target.ns_wsdl,
                    dados_tag=target.dados_tag,
                    root_tag=target.root_tag,
                    versao=target.versao_layout,
                    soap_action=target.soap_action,
                    timeout=target.timeout,
                )
            finally:
                if sem is not None:
                    sem.release()

            self.storage.enqueue_sample(sample)
            self.status_engine.record(sample)
            log.info(
                "%s %s [%s amb=%s] %s %sms cStat=%s %s",
                target.documento, target.uf, target.autorizador, target.ambiente,
                sample.status, sample.latency_ms, sample.c_stat, sample.error or "",
            )
        except Exception as exc:
            log.exception("Erro inesperado coletando %s: %s", target.id, exc)
        finally:
            now = time.monotonic()
            with self._lock:
                rt = self._runtime.get(target.id)
                if rt:
                    rt.in_flight = False
                    base_interval = max(self.interval, target.min_interval or 0)
                    if sample and sample.c_stat == "656":
                        rt.paused_until = now + 3600.0
                        rt.next_run = rt.paused_until
                        self.storage.enqueue_event(
                            "target", target.id, None, "pausado_656",
                            "Rejeição 656 (Consumo Indevido): alvo pausado por 1h.",
                        )
                    elif sample and sample.status in ("online", "svc_inativo"):
                        rt.consecutive_errors = 0
                        rt.next_run = now + base_interval
                    else:
                        rt.consecutive_errors += 1
                        if rt.consecutive_errors >= 2:
                            backoff = min(base_interval * (2 ** (rt.consecutive_errors - 1)), 600)
                            rt.next_run = now + backoff
                        else:
                            rt.next_run = now + base_interval
