"""Configuração via variáveis de ambiente (nada sensível fica no código)."""
from __future__ import annotations

import os
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _csv(name: str) -> list[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return []
    return [part.strip().upper() for part in raw.split(",") if part.strip()]


BASE_DIR = Path(__file__).resolve().parent.parent

# No Render, PORT é injetada pela plataforma e o bind precisa ser 0.0.0.0.
HOST = os.environ.get("MONITOR_HOST") or ("0.0.0.0" if os.environ.get("RENDER") else "127.0.0.1")
PORT = int(os.environ.get("MONITOR_PORT") or os.environ.get("PORT") or "8000")

# Origens autorizadas a chamar a API (front no GitHub Pages), separadas por vírgula.
# Ex.: CORS_ORIGINS=https://usuario.github.io
CORS_ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]

# Certificado anexado pela web: descartado se o navegador parar de mandar heartbeat.
CERT_SESSION_TTL = max(30.0, float(os.environ.get("CERT_SESSION_TTL", "150")))
CERT_UPLOAD_MAX_BYTES = 64 * 1024

# Keep-alive (PaaS que hibernam, ex.: Render free): ping aleatório entre MIN e MAX segundos.
KEEPALIVE_URL = os.environ.get("KEEPALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or None
KEEPALIVE_MIN_S = float(os.environ.get("KEEPALIVE_MIN_S", "600"))   # 10 min
KEEPALIVE_MAX_S = float(os.environ.get("KEEPALIVE_MAX_S", "840"))   # 14 min

INTERVAL_SECONDS = max(15, int(os.environ.get("MONITOR_INTERVAL", "60")))
REQUEST_TIMEOUT = float(os.environ.get("MONITOR_TIMEOUT", "30"))
CONNECT_TIMEOUT = float(os.environ.get("MONITOR_CONNECT_TIMEOUT", "10"))
WORKERS = max(1, int(os.environ.get("MONITOR_WORKERS", "4")))
MAX_PER_HOST = max(1, int(os.environ.get("MONITOR_MAX_PER_HOST", "1")))
SLOW_THRESHOLD_MS = float(os.environ.get("MONITOR_SLOW_MS", "3000"))

# Modo de coleta: "uf" (27 UFs + SVCs), ou "autorizador" (1 por autorizador)
DEFAULT_MODE = os.environ.get("MONITOR_MODE", "uf").strip().lower()
if DEFAULT_MODE not in ("uf", "autorizador"):
    DEFAULT_MODE = "uf"

# Tipo de consulta: "soap" (padrão, POST SOAP 1.2) ou "head" (ping rápido HTTP HEAD)
DEFAULT_PROBE = os.environ.get("MONITOR_PROBE", "soap").strip().lower()
if DEFAULT_PROBE not in ("head", "soap"):
    DEFAULT_PROBE = "soap"

DEFAULT_UFS = _csv("MONITOR_UFS")
DEFAULT_CONTINGENCIA = _bool("MONITOR_CONTINGENCIA", True)

# Documentos monitorados por padrão (NFe, NFCe, CTe)
_VALID_DOCS = {"NFE": "NFe", "NFCE": "NFCe", "CTE": "CTe"}
_raw_docs = _csv("MONITOR_DOCS")
DEFAULT_DOCS = [_VALID_DOCS[d] for d in _raw_docs if d in _VALID_DOCS] or ["NFe", "NFCe", "CTe"]

# 1 = Produção, 2 = Homologação
DEFAULT_AMBIENTE = int(os.environ.get("SEFAZ_AMBIENTE", "1"))
if DEFAULT_AMBIENTE not in (1, 2):
    DEFAULT_AMBIENTE = 1

# Persistência SQLite (apenas métricas públicas; nunca grava certificado ou senha)
DATA_DIR = Path(os.environ.get("MONITOR_DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = Path(os.environ.get("MONITOR_DB_PATH", str(DATA_DIR / "sefaztaon.db")))
# Cofre do certificado A1 (AES-256-GCM). Gerenciado só pelo terminal: python -m monitor.certctl
CERT_VAULT_PATH = Path(os.environ.get("SEFAZTAON_CERT_VAULT", str(DATA_DIR / "cert.enc")))
RETENTION_RAW_DAYS = max(1, int(os.environ.get("RETENTION_RAW_DAYS", "30")))

# Catálogo opcional de sobrescrita local
CATALOG_OVERRIDE = os.environ.get("SEFAZ_CATALOG_OVERRIDE") or None

# Bundle de CAs (PEM) para o perfil icp-brasil.
_DEFAULT_CA = os.path.join(os.path.dirname(__file__), "ca", "icp-brasil-roots.pem")
CA_BUNDLE = os.environ.get("SEFAZ_CA_BUNDLE") or (_DEFAULT_CA if os.path.exists(_DEFAULT_CA) else None)
VERIFY_TLS = _bool("SEFAZ_VERIFY_TLS", True)

# Exportação CSV pública: limite de dias por requisição
EXPORT_MAX_DAYS = 7

# Cache curto das respostas GET da API (limita custo de requisições repetidas)
API_CACHE_TTL = float(os.environ.get("MONITOR_API_CACHE_TTL", "5"))
