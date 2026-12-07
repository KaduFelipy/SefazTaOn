"""Cliente SOAP 1.2 para NF-e, NFC-e e CT-e (StatusServico) com requests.Session + mTLS."""
from __future__ import annotations

import ssl
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

import requests

from . import config
from .catalog import DEFAULT_SOAP_ACTION
from .cstat import classify_cstat
from .tls import build_session, read_conn_timing, reset_conn_timing

NS_NFE = "http://www.portalfiscal.inf.br/nfe"
NS_WSDL = "http://www.portalfiscal.inf.br/nfe/wsdl/NFeStatusServico4"
NS_SOAP12 = "http://www.w3.org/2003/05/soap-envelope"


@dataclass
class Sample:
    target_id: str
    autorizador: str
    uf: str
    cuf: int
    ambiente: int
    papel: str                  # normal | contingencia
    ts: int                     # epoch ms UTC
    timestamp: str              # ISO-8601 UTC
    status: str                 # online | paralisado_temp | paralisado | svc_inativo | rejeicao | erro_tls | erro_rede | timeout | erro_http | skipped
    latency_ms: float | None
    connect_ms: float | None
    tls_ms: float | None
    ttfb_ms: float | None
    http_status: int | None
    c_stat: str | None
    x_motivo: str | None
    t_med: int | None
    dh_recbto: str | None
    error: str | None
    documento: str = "NFe"
    conn_reused: bool | None = None   # True = keep-alive reaproveitado (sem handshake)

    @property
    def handshake_ms(self) -> float | None:
        if self.connect_ms is not None and self.tls_ms is not None:
            return round(self.connect_ms + self.tls_ms, 1)
        return self.tls_ms

    def to_dict(self) -> dict:
        d = asdict(self)
        d["handshake_ms"] = self.handshake_ms
        return d


def build_envelope(
    cuf: int,
    ambiente: int,
    *,
    ns_doc: str = NS_NFE,
    ns_wsdl: str = NS_WSDL,
    dados_tag: str = "nfeDadosMsg",
    root_tag: str = "consStatServ",
    versao: str = "4.00",
) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<soap12:Envelope xmlns:soap12="{NS_SOAP12}">'
        "<soap12:Body>"
        f'<{dados_tag} xmlns="{ns_wsdl}">'
        f'<{root_tag} xmlns="{ns_doc}" versao="{versao}">'
        f"<tpAmb>{ambiente}</tpAmb><cUF>{cuf}</cUF><xServ>STATUS</xServ>"
        f"</{root_tag}>"
        f"</{dados_tag}>"
        "</soap12:Body>"
        "</soap12:Envelope>"
    ).encode("utf-8")


def _find_text(root: ET.Element, local_name: str, ns_doc: str = NS_NFE) -> str | None:
    el = root.find(f".//{{{ns_doc}}}{local_name}")
    if el is not None and el.text:
        return el.text.strip()
    for node in root.iter():
        tag = node.tag.split("}", 1)[-1]
        if tag == local_name and node.text:
            return node.text.strip()
    return None


def _parse_int(val: str | None) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _extract_root_cause(exc: BaseException) -> str:
    cur: BaseException | None = exc
    while cur is not None:
        if isinstance(cur, ssl.SSLError):
            reason = getattr(cur, "reason", None) or str(cur)
            if "ALERT_CERTIFICATE_UNKNOWN" in reason or "ALERT_BAD_CERTIFICATE" in reason:
                reason += " (a SEFAZ recusou o certificado do cliente: use um A1 ICP-Brasil válido)"
            elif "CERTIFICATE_VERIFY_FAILED" in reason:
                reason += " (não foi possível validar o servidor: confira a cadeia CA)"
            return f"Erro TLS: {reason}"
        nxt = cur.__cause__ or cur.__context__
        if nxt is None and getattr(cur, "args", None):
            first = cur.args[0]
            if isinstance(first, BaseException):
                nxt = first
        if nxt is cur:
            break
        cur = nxt
    return str(exc)


def check_status(
    session_or_ctx: requests.Session | ssl.SSLContext,
    *,
    url: str,
    cuf: int,
    ambiente: int,
    probe: str = "soap",
    documento: str = "NFe",
    target_id: str = "",
    autorizador: str = "",
    uf: str = "",
    papel: str = "normal",
    ns_doc: str = NS_NFE,
    ns_wsdl: str = NS_WSDL,
    dados_tag: str = "nfeDadosMsg",
    root_tag: str = "consStatServ",
    versao: str = "4.00",
    soap_action: str = DEFAULT_SOAP_ACTION,
    timeout: float | None = None,
    connect_timeout: float | None = None,
) -> Sample:
    owns_session = isinstance(session_or_ctx, ssl.SSLContext)
    session = build_session(session_or_ctx) if owns_session else session_or_ctx

    body = None
    headers = {}
    def _soap_payload() -> tuple[bytes, dict[str, str]]:
        b = build_envelope(
            cuf, ambiente,
            ns_doc=ns_doc, ns_wsdl=ns_wsdl, dados_tag=dados_tag, root_tag=root_tag, versao=versao,
        )
        h = {"Content-Type": f'application/soap+xml; charset=utf-8; action="{soap_action}"'}
        return b, h

    if probe == "soap":
        body, headers = _soap_payload()

    now_dt = datetime.now(timezone.utc)
    ts_ms = int(now_dt.timestamp() * 1000)
    now_iso = now_dt.isoformat()

    req_timeout = timeout if timeout is not None else config.REQUEST_TIMEOUT
    conn_timeout = min(connect_timeout if connect_timeout is not None else config.CONNECT_TIMEOUT, req_timeout)

    def _timing(responded: bool) -> dict:
        """Tempos da conexão usada desde o último reset_conn_timing().

        - Conexão nova: connect_ms (DNS+TCP) e tls_ms (handshake) medidos.
          Se o TLS falhou, só connect_ms vem preenchido.
        - Sem conexão nova e com resposta: keep-alive reaproveitado.
        - Sem conexão nova e sem resposta: não há o que afirmar.
        """
        connect_ms, tls_ms, opened = read_conn_timing()
        if opened:
            return {"connect_ms": connect_ms, "tls_ms": tls_ms, "conn_reused": False}
        return {"connect_ms": None, "tls_ms": None, "conn_reused": True if responded else None}

    def _err(status: str, msg: str, http_status: int | None = None,
             latency_ms: float | None = None, ttfb_ms: float | None = None) -> Sample:
        return Sample(
            target_id=target_id, autorizador=autorizador, uf=uf, cuf=cuf,
            ambiente=ambiente, papel=papel, ts=ts_ms, timestamp=now_iso,
            status=status, latency_ms=latency_ms,
            ttfb_ms=ttfb_ms, http_status=http_status,
            c_stat=None, x_motivo=None, t_med=None, dh_recbto=None, error=msg,
            documento=documento, **_timing(responded=http_status is not None),
        )

    try:
        for attempt in range(2):
            try:
                reset_conn_timing()
                t0 = time.perf_counter()
                if probe == "head":
                    # Em servidores Java Axis2/JAX-WS (MT, GO, MG, PR), HEAD na URL pura
                    # gera 404/500 por falta de envelope SOAP; usando ?wsdl todos respondem 200.
                    head_url = url if "?" in url else f"{url}?wsdl"
                    resp = session.head(
                        head_url,
                        timeout=(conn_timeout, req_timeout),
                        allow_redirects=False,
                    )
                    t_end = time.perf_counter()
                    latency_ms = round((t_end - t0) * 1000, 1)
                    ttfb_ms = round(resp.elapsed.total_seconds() * 1000, 1)
                    # Endpoints SOAP podem responder 200, 3xx ou 405/415 (método não permitido)
                    # indicando que o servidor/serviço está de pé; 404 e 5xx são erro.
                    if 200 <= resp.status_code < 400 or resp.status_code in (405, 415):
                        return Sample(
                            target_id=target_id, autorizador=autorizador, uf=uf, cuf=cuf,
                            ambiente=ambiente, papel=papel, ts=ts_ms, timestamp=now_iso,
                            status="online", latency_ms=latency_ms,
                            ttfb_ms=ttfb_ms, http_status=resp.status_code,
                            c_stat=None, x_motivo=f"HEAD HTTP {resp.status_code}",
                            t_med=None, dh_recbto=None, error=None, documento=documento,
                            **_timing(responded=True),
                        )
                    # Servidores que não implementam HEAD (ex.: CELEPAR PR retorna 500/501):
                    # faz fallback automático para POST SOAP 1.2 na mesma sessão.
                    if resp.status_code not in (500, 501):
                        return _err(
                            "erro_http", f"HEAD HTTP {resp.status_code}",
                            http_status=resp.status_code, latency_ms=latency_ms, ttfb_ms=ttfb_ms,
                        )
                    body, headers = _soap_payload()
                    # A janela medida passa a ser só o POST (mesmo critério de latency_ms).
                    reset_conn_timing()
                    t0 = time.perf_counter()

                resp = session.post(
                    url,
                    data=body,
                    headers=headers,
                    timeout=(conn_timeout, req_timeout),
                )
                raw = resp.content
                t_end = time.perf_counter()
                latency_ms = round((t_end - t0) * 1000, 1)
                ttfb_ms = round(resp.elapsed.total_seconds() * 1000, 1)

                try:
                    root = ET.fromstring(raw)
                except ET.ParseError:
                    return _err(
                        "erro_http", f"Resposta não-XML (HTTP {resp.status_code})",
                        http_status=resp.status_code, latency_ms=latency_ms, ttfb_ms=ttfb_ms,
                    )

                c_stat = _find_text(root, "cStat", ns_doc)
                x_motivo = _find_text(root, "xMotivo", ns_doc)
                if c_stat is None:
                    fault = _find_text(root, "Text", ns_doc) or _find_text(root, "faultstring", ns_doc)
                    msg = fault if fault else f"HTTP {resp.status_code} sem cStat"
                    return _err(
                        "erro_http", msg,
                        http_status=resp.status_code, latency_ms=latency_ms, ttfb_ms=ttfb_ms,
                    )

                status = classify_cstat(c_stat)
                return Sample(
                    target_id=target_id, autorizador=autorizador, uf=uf, cuf=cuf,
                    ambiente=ambiente, papel=papel, ts=ts_ms, timestamp=now_iso,
                    status=status, latency_ms=latency_ms,
                    ttfb_ms=ttfb_ms, http_status=resp.status_code,
                    c_stat=c_stat, x_motivo=x_motivo,
                    t_med=_parse_int(_find_text(root, "tMed", ns_doc)),
                    dh_recbto=_find_text(root, "dhRecbto", ns_doc), error=None,
                    documento=documento, **_timing(responded=True),
                )
            except requests.exceptions.SSLError as exc:
                return _err("erro_tls", _extract_root_cause(exc))
            except requests.exceptions.Timeout:
                return _err("timeout", f"Timeout após {req_timeout:.0f}s")
            except requests.exceptions.ConnectionError as exc:
                # Conexão keep-alive reciclada pelo servidor remoto ou reset pontual: 1 retentativa
                msg = str(exc)
                if attempt == 0 and ("10054" in msg or "RemoteDisconnected" in msg or "Connection aborted" in msg):
                    time.sleep(1.5)
                    continue
                return _err("erro_rede", _extract_root_cause(exc))
            except requests.exceptions.RequestException as exc:
                return _err("erro_rede", f"{type(exc).__name__}: {exc}")
        return _err("erro_rede", "Falha após retentativa")
    finally:
        if owns_session:
            session.close()
