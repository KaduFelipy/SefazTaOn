"""SefazTaOn - Monitor nacional de disponibilidade e latência (NF-e, NFC-e e CT-e 4.00)."""
from __future__ import annotations

import csv
import io
import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, Response, g, jsonify, redirect, request, send_from_directory

from monitor import config
from monitor.catalog import Catalog, load_all_catalogs
from monitor.cert_store import CertificateError, CertStore
from monitor.cert_vault import VaultError, load_into_store, load_master_key
from monitor.keepalive import KeepAlive
from monitor.scheduler import MonitorScheduler
from monitor.status import StatusEngine
from monitor.storage import WINDOW_SECONDS, Storage
from monitor.tls import TLSContextFactory
from monitor.web_session import SessionBusyError, WebCertSession

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)

FRONTEND_DIR = config.BASE_DIR / "frontend"
DOC_ALIASES = {"nfe": "NFe", "nfce": "NFCe", "cte": "CTe"}


def create_app(
    *,
    catalog: Catalog | None = None,
    catalogs: dict[str, Catalog] | None = None,
    db_path: Path | str | None = None,
    ca_override: str | None = None,
    start_background: bool = False,
    api_cache_ttl: float | None = None,
) -> Flask:
    # API pública de leitura. A única escrita é anexar o certificado A1 pela web,
    # que fica só em memória e é descartado quando o navegador sai da página.
    # As configurações da coleta vêm só de variáveis de ambiente.
    app = Flask(__name__, static_folder=str(FRONTEND_DIR / "static"), static_url_path="/static")
    # Só o upload do certificado aceita corpo (PFX ~10 KB); o resto é limitado no before_request.
    app.config["MAX_CONTENT_LENGTH"] = config.CERT_UPLOAD_MAX_BYTES + 8 * 1024

    if catalogs is not None:
        cats = catalogs
    elif catalog is not None:
        cats = {catalog.documento: catalog}
    else:
        cats = load_all_catalogs(override_path=config.CATALOG_OVERRIDE)

    store = CertStore()
    tls_factory = TLSContextFactory(store, ca_override=ca_override)
    storage = Storage(db_path=db_path)
    status_engine = StatusEngine(cats, storage)
    scheduler = MonitorScheduler(cats, tls_factory, storage, status_engine)
    cache_ttl = config.API_CACHE_TTL if api_cache_ttl is None else api_cache_ttl
    response_cache: OrderedDict[str, tuple[float, bytes, int, list]] = OrderedDict()
    cache_lock = threading.Lock()

    def clear_cache() -> None:
        with cache_lock:
            response_cache.clear()

    def on_web_cert_loaded() -> None:
        tls_factory.invalidate()
        clear_cache()
        storage.enqueue_event("system", "certificate", None, "loaded", "Certificado anexado pela web")
        scheduler.trigger_initial_sweep()

    def on_web_cert_cleared(reason: str) -> None:
        tls_factory.invalidate()
        clear_cache()
        storage.enqueue_event("system", "certificate", None, "removed", f"Certificado descartado ({reason})")

    web_session = WebCertSession(
        store, ttl=config.CERT_SESSION_TTL,
        on_loaded=on_web_cert_loaded, on_cleared=on_web_cert_cleared,
    )
    upload_attempts: dict[str, list[float]] = {}
    upload_lock = threading.Lock()

    app.extensions["sefaztaon"] = {
        "catalogs": cats,
        "catalog": cats.get("NFe") or next(iter(cats.values())),
        "store": store,
        "tls_factory": tls_factory,
        "storage": storage,
        "status_engine": status_engine,
        "scheduler": scheduler,
        "web_session": web_session,
    }

    if start_background:
        storage.start()
        load_certificate_from_vault(app)
        scheduler.start()
        web_session.start()

    def resolve_doc(raw: str | None) -> tuple[str | None, Catalog | None]:
        if not raw:
            default_doc = "NFe" if "NFe" in cats else next(iter(cats))
            return default_doc, cats[default_doc]
        key = DOC_ALIASES.get(raw.strip().lower(), raw.strip())
        if key in cats:
            return key, cats[key]
        return None, None

    # --- Limite de corpo e CORS (front no GitHub Pages, API na Oracle Cloud) ---
    allowed_origins = set(config.CORS_ORIGINS)

    @app.before_request
    def limit_body():
        if request.path != "/api/v1/session/certificate" and (request.content_length or 0) > 1024:
            return jsonify(error="Esta rota não aceita corpo de requisição."), 413
        return None

    @app.after_request
    def cors_headers(resp):
        origin = (request.headers.get("Origin") or "").rstrip("/")
        if request.path.startswith("/api/") and origin and origin in allowed_origins:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Session-Token"
            resp.headers["Access-Control-Max-Age"] = "600"
            resp.headers.add("Vary", "Origin")
        return resp

    # --- Micro-cache das respostas GET ---
    # Muitos visitantes pedindo a mesma URL custam uma única consulta ao SQLite a cada TTL.
    @app.before_request
    def serve_from_cache():
        if cache_ttl <= 0 or request.method != "GET" or not request.path.startswith("/api/v1/"):
            return None
        if request.path == "/api/v1/health":
            return None
        key = request.full_path
        g.cache_key = key
        with cache_lock:
            hit = response_cache.get(key)
        if hit and time.monotonic() - hit[0] < cache_ttl:
            _, body, status, headers = hit
            return Response(body, status=status, headers=headers)
        return None

    @app.after_request
    def store_in_cache(resp):
        key = g.pop("cache_key", None)
        if key and resp.status_code == 200 and not resp.direct_passthrough:
            entry = (time.monotonic(), resp.get_data(), resp.status_code, list(resp.headers.items()))
            with cache_lock:
                response_cache[key] = entry
                response_cache.move_to_end(key)
                while len(response_cache) > 256:
                    response_cache.popitem(last=False)
        return resp

    @app.after_request
    def security_headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; "
            "style-src 'self'; img-src 'self' data:; connect-src 'self'"
        )
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    # --- Páginas ---

    # O index.html é estático; a UF e o documento
    # iniciais são lidos da URL pelo próprio app.js.
    @app.get("/")
    def index():
        return send_from_directory(FRONTEND_DIR, "index.html")

    # Compatibilidade com links antigos (/uf/SP?doc=CTe -> /?uf=SP&doc=CTe).
    # O front usa query string para funcionar também no GitHub Pages.
    @app.get("/uf/<uf>")
    def uf_page(uf: str):
        doc, cat = resolve_doc(request.args.get("doc"))
        sigla = uf.upper()
        if not cat or sigla not in cat.ufs:
            return "UF inválida", 404
        return redirect(f"/?uf={sigla}&doc={doc}", code=302)

    # --- Certificado anexado pela web (somente em memória) ---

    def _client_ip() -> str:
        fwd = request.headers.get("X-Forwarded-For", "")
        return (fwd.split(",")[0].strip() if fwd else request.remote_addr) or "?"

    def _rate_limited(ip: str, limit: int = 5, window: float = 60.0) -> bool:
        now = time.monotonic()
        with upload_lock:
            hits = [t for t in upload_attempts.get(ip, []) if now - t < window]
            if len(hits) >= limit:
                upload_attempts[ip] = hits
                return True
            hits.append(now)
            upload_attempts[ip] = hits
            if len(upload_attempts) > 1024:
                upload_attempts.clear()
            return False

    @app.post("/api/v1/session/certificate")
    def api_v1_session_open():
        if _rate_limited(_client_ip()):
            return jsonify(error="Muitas tentativas. Aguarde um minuto."), 429
        file = request.files.get("pfx")
        password = request.form.get("password", "")
        if file is None:
            return jsonify(error="Envie o arquivo .pfx/.p12 no campo 'pfx'."), 400
        data = file.read(config.CERT_UPLOAD_MAX_BYTES + 1)
        try:
            if len(data) > config.CERT_UPLOAD_MAX_BYTES:
                return jsonify(error="Arquivo grande demais para um certificado A1."), 413
            token, _info = web_session.open(data, password)
        except SessionBusyError as exc:
            return jsonify(error=str(exc)), 409
        except CertificateError as exc:
            return jsonify(error=str(exc)), 400
        finally:
            # Senha e bytes do PFX não sobrevivem a esta requisição.
            del data, password
        return jsonify(
            token=token,
            heartbeat_s=max(10, int(web_session.ttl / 5)),
            ttl_s=int(web_session.ttl),
            certificate=store.public_info(),
        )

    @app.post("/api/v1/session/heartbeat")
    def api_v1_session_heartbeat():
        if not web_session.heartbeat(request.headers.get("X-Session-Token")):
            return jsonify(ok=False, error="Sessão encerrada."), 401
        return jsonify(ok=True)

    @app.delete("/api/v1/session")
    def api_v1_session_delete():
        if not web_session.close(request.headers.get("X-Session-Token")):
            return jsonify(ok=False, error="Sessão inexistente."), 401
        return jsonify(ok=True)

    # Alvo do navigator.sendBeacon ao sair da página (não permite cabeçalhos:
    # o token vem no corpo como text/plain).
    @app.post("/api/v1/session/end")
    def api_v1_session_end():
        token = request.get_data(as_text=True, cache=False).strip()[:128]
        web_session.close(token, reason="página fechada")
        return "", 204

    # --- API v1 ---

    @app.get("/api/v1/overview")
    def api_v1_overview():
        doc, cat = resolve_doc(request.args.get("doc"))
        if not doc or not cat:
            return jsonify(error="Documento inválido. Use NFe, NFCe ou CTe."), 400

        all_targets = scheduler.targets()
        doc_targets = [t for t in all_targets if t.documento == doc]
        target_ids = [t.id for t in doc_targets]
        stats_map = storage.stats_24h(target_ids) if target_ids else {}
        cert_info = store.public_info()
        monitor_offline = status_engine.is_monitor_offline([t.id for t in all_targets])

        # Resumo rápido de cada documento para as abas do topo
        docs_summary = {}
        for d_key, d_cat in cats.items():
            d_sum = {"operacional": 0, "lento": 0, "instavel": 0, "fora": 0, "desconhecido": 0}
            for s in d_cat.ufs:
                dt = scheduler.target_for_uf(s, doc=d_key)
                st = status_engine.target_state(dt.id) if (dt and cert_info) else "desconhecido"
                d_sum[st if st in d_sum else "desconhecido"] += 1
            docs_summary[d_key] = {
                "modelo": d_cat.modelo,
                "servico": d_cat.servico,
                "active": d_key in scheduler.active_docs,
                **d_sum,
            }

        summary = {
            "operacional": 0, "lento": 0, "instavel": 0,
            "fora": 0, "desconhecido": 0, "em_contingencia": 0,
        }
        ufs_out = []
        for sigla, uf_obj in sorted(cat.ufs.items()):
            t = scheduler.target_for_uf(sigla, doc=doc)
            svc_t = scheduler.svc_target_for_uf(sigla, doc=doc)
            if t is None:
                state = "desconhecido"
                last = None
                st24 = {}
                target_id = None
            else:
                state = status_engine.target_state(t.id) if cert_info else "desconhecido"
                last = status_engine.last_sample(t.id)
                st24 = stats_map.get(t.id, {})
                target_id = t.id

            svc_state = status_engine.target_state(svc_t.id) if (svc_t and cert_info) else "desconhecido"
            svc_last = status_engine.last_sample(svc_t.id) if svc_t else None
            em_contingencia = (
                svc_t is not None
                and state == "fora"
                and svc_state in ("operacional", "lento")
                and (svc_last is None or svc_last.get("status") != "svc_inativo")
            )

            if state in summary:
                summary[state] += 1
            else:
                summary["desconhecido"] += 1
            if em_contingencia:
                summary["em_contingencia"] += 1

            ufs_out.append({
                "uf": sigla,
                "nome": uf_obj.nome,
                "cuf": uf_obj.cuf,
                "regiao": uf_obj.regiao,
                "autorizador": uf_obj.autorizador,
                "contingencia": uf_obj.contingencia,
                "target_id": target_id,
                "svc_target_id": svc_t.id if svc_t else None,
                "state": state,
                "svc_state": svc_state,
                "em_contingencia": em_contingencia,
                "last": last,
                "availability_24h": st24.get("availability_24h"),
                "avg_24h_ms": st24.get("avg_24h_ms"),
                "p95_24h_ms": st24.get("p95_24h_ms"),
            })

        autorizadores_out = []
        for aid, aut in sorted(cat.autorizadores.items()):
            aut_targets = [t for t in doc_targets if t.autorizador == aid]
            aut_states = [status_engine.target_state(t.id) if cert_info else "desconhecido" for t in aut_targets]
            if not aut_states:
                agg_state = "desconhecido"
            elif "fora" in aut_states:
                agg_state = "fora"
            elif "instavel" in aut_states:
                agg_state = "instavel"
            elif "lento" in aut_states:
                agg_state = "lento"
            elif "operacional" in aut_states:
                agg_state = "operacional"
            elif "svc_inativo" in aut_states:
                agg_state = "svc_inativo"
            else:
                agg_state = "desconhecido"

            p95s = [stats_map[t.id]["p95_24h_ms"] for t in aut_targets if t.id in stats_map and stats_map[t.id]["p95_24h_ms"] is not None]
            avails = [stats_map[t.id]["availability_24h"] for t in aut_targets if t.id in stats_map and stats_map[t.id]["availability_24h"] is not None]
            autorizadores_out.append({
                "id": aid,
                "nome": aut.nome,
                "tipo": aut.tipo,
                "url": aut.urls[scheduler.ambiente],
                "tls_profile": aut.tls_profile,
                "min_interval": aut.min_interval,
                "state": agg_state,
                "ufs": [u.sigla for u in cat.ufs_by_autorizador(aid)],
                "p95_24h_ms": round(sum(p95s) / len(p95s), 1) if p95s else None,
                "availability_24h": round(sum(avails) / len(avails), 2) if avails else None,
            })

        return jsonify(
            generated_at=datetime.now(timezone.utc).isoformat(),
            documento=doc,
            modelo=cat.modelo,
            servico=cat.servico,
            docs_summary=docs_summary,
            certificate=cert_info,
            cert_session_active=web_session.active(),
            settings=scheduler.settings_dict(),
            verify_tls=config.VERIFY_TLS,
            monitor_offline=monitor_offline,
            summary=summary,
            ufs=ufs_out,
            autorizadores=autorizadores_out,
            events=storage.recent_events(limit=25),
        )

    @app.get("/api/v1/ufs/<uf>")
    def api_v1_uf_detail(uf: str):
        doc, cat = resolve_doc(request.args.get("doc"))
        if not doc or not cat:
            return jsonify(error="Documento inválido. Use NFe, NFCe ou CTe."), 400
        sigla = uf.upper()
        uf_obj = cat.ufs.get(sigla)
        if not uf_obj:
            return jsonify(error=f"UF '{uf}' não encontrada."), 404

        t = scheduler.target_for_uf(sigla, doc=doc)
        svc_t = scheduler.svc_target_for_uf(sigla, doc=doc)
        cert_info = store.public_info()
        stats = storage.stats_24h([x.id for x in (t, svc_t) if x is not None])

        return jsonify(
            documento=doc,
            modelo=cat.modelo,
            servico=cat.servico,
            uf=uf_obj.to_dict(),
            target=t.to_dict() if t else None,
            svc_target=svc_t.to_dict() if svc_t else None,
            state=status_engine.target_state(t.id) if (t and cert_info) else "desconhecido",
            svc_state=status_engine.target_state(svc_t.id) if (svc_t and cert_info) else "desconhecido",
            stats_24h=stats.get(t.id, {}) if t else {},
            samples=storage.recent_samples(t.id, limit=50) if t else [],
            events=storage.recent_events(ref=f"{doc}:{sigla}", limit=30),
        )

    @app.get("/api/v1/series")
    def api_v1_series():
        doc, _ = resolve_doc(request.args.get("doc"))
        if not doc:
            return jsonify(error="Documento inválido. Use NFe, NFCe ou CTe."), 400
        window = request.args.get("window", "24h")
        if window not in WINDOW_SECONDS:
            return jsonify(error=f"Janela inválida. Use: {', '.join(WINDOW_SECONDS)}."), 400

        req_targets: list[tuple[str, str]] = []
        for uf in request.args.getlist("uf"):
            sigla = uf.upper()
            t = scheduler.target_for_uf(sigla, doc=doc)
            if t:
                req_targets.append((t.id, f"{doc} · {sigla} ({t.autorizador})"))
        for tid in request.args.getlist("target"):
            req_targets.append((tid, tid))

        if not req_targets:
            t_pr = scheduler.target_for_uf("PR", doc=doc)
            if t_pr:
                req_targets.append((t_pr.id, f"{doc} · PR ({t_pr.autorizador})"))

        req_targets = req_targets[:5]
        series_out = []
        resolution = "raw"
        for tid, label in req_targets:
            res = storage.series(tid, window=window)
            resolution = res["resolution"]
            series_out.append({
                "target_id": tid,
                "label": label,
                "points": res["points"],
            })

        return jsonify(documento=doc, window=window, resolution=resolution, series=series_out)

    @app.get("/api/v1/events")
    def api_v1_events():
        ref = request.args.get("uf") or request.args.get("ref")
        limit = min(200, max(1, request.args.get("limit", default=50, type=int)))
        return jsonify(events=storage.recent_events(ref=ref, limit=limit))

    @app.get("/api/v1/catalog")
    def api_v1_catalog():
        doc_param = request.args.get("doc")
        if doc_param:
            doc, cat = resolve_doc(doc_param)
            if not doc or not cat:
                return jsonify(error="Documento inválido."), 400
            return jsonify(cat.to_dict())
        return jsonify(documents={k: v.to_dict() for k, v in cats.items()})

    @app.get("/api/v1/export.csv")
    def api_v1_export_csv():
        doc_param = request.args.get("doc")
        doc = None
        if doc_param:
            doc, _ = resolve_doc(doc_param)
            if not doc:
                return jsonify(error="Documento inválido."), 400
        uf = (request.args.get("uf") or "").upper()
        if not uf:
            return jsonify(error="Informe a UF (parâmetro uf)."), 400
        days = request.args.get("days", default=config.EXPORT_MAX_DAYS, type=int)
        days = max(1, min(days or 1, config.EXPORT_MAX_DAYS))
        rows = storage.export_rows(uf=uf, documento=doc, days=days)

        buf = io.StringIO()
        cols = [
            "timestamp", "documento", "uf", "autorizador", "cuf", "ambiente", "papel",
            "status", "latency_ms", "connect_ms", "tls_ms", "ttfb_ms",
            "http_status", "c_stat", "x_motivo", "t_med", "error", "conn_reused",
        ]
        def _safe_csv(val):
            if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
                return "'" + val
            return val

        writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow({k: _safe_csv(r.get(k)) for k in cols})

        prefix = (doc or "todos").lower()
        filename = f"sefaztaon-{prefix}-{uf.lower()}-{days}d.csv"
        return Response(
            buf.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/v1/health")
    def api_v1_health():
        return jsonify(
            ok=True,
            certificate_loaded=store.info() is not None,
            **scheduler.health_info(),
        )

    # --- Aliases de compatibilidade (v1 -> NFe PR) ---

    @app.get("/api/status")
    def api_legacy_status():
        t = scheduler.target_for_uf("PR", doc="NFe")
        last = status_engine.last_sample(t.id) if t else None
        resp = jsonify(
            certificate=store.public_info(),
            ambiente=scheduler.ambiente,
            endpoint=t.url if t else None,
            interval=scheduler.interval,
            verify_tls=config.VERIFY_TLS,
            last=last,
        )
        resp.headers["Deprecation"] = "true"
        return resp

    @app.get("/api/samples")
    def api_legacy_samples():
        limit = request.args.get("limit", default=100, type=int)
        t = scheduler.target_for_uf("PR", doc="NFe")
        samples = storage.recent_samples(t.id, limit=limit) if t else []
        resp = jsonify(samples=samples)
        resp.headers["Deprecation"] = "true"
        return resp

    @app.errorhandler(413)
    def too_large(_):
        return jsonify(error="Requisição grande demais."), 413

    return app


def load_certificate_from_vault(app: Flask) -> bool:
    """Carrega o certificado do cofre cifrado para a memória. Nunca expõe o titular."""
    ext = app.extensions["sefaztaon"]
    try:
        info = load_into_store(ext["store"], config.CERT_VAULT_PATH, load_master_key())
    except (VaultError, CertificateError) as exc:
        log.error("Certificado não carregado: %s", exc)
        return False
    if info is None:
        log.warning(
            "Nenhum cofre em %s: o monitor fica sem certificado. "
            "Importe com: python -m monitor.certctl import ARQUIVO.pfx", config.CERT_VAULT_PATH,
        )
        return False
    ext["tls_factory"].invalidate()
    ext["storage"].enqueue_event("system", "certificate", None, "loaded", "Certificado carregado")
    log.info("Certificado carregado do cofre (válido por %s dias).", info.days_left)
    ext["scheduler"].trigger_initial_sweep()
    return True


app = create_app(start_background=False)


if __name__ == "__main__":
    ext = app.extensions["sefaztaon"]
    ext["storage"].start()
    load_certificate_from_vault(app)
    ext["scheduler"].start()
    ext["web_session"].start()
    KeepAlive(config.KEEPALIVE_URL, min_s=config.KEEPALIVE_MIN_S, max_s=config.KEEPALIVE_MAX_S).start()
    try:
        from waitress import serve
    except ImportError:  # dev sem waitress instalado
        app.run(host=config.HOST, port=config.PORT, debug=False, use_reloader=False)
    else:
        log.info("Servindo em http://%s:%s", config.HOST, config.PORT)
        serve(app, host=config.HOST, port=config.PORT, threads=8, ident="SefazTaOn")
