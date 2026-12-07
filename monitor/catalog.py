"""Catálogos versionados de UFs e autorizadores (NF-e, NFC-e e CT-e 4.00)."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_SOAP_ACTION = "http://www.portalfiscal.inf.br/nfe/wsdl/NFeStatusServico4/nfeStatusServicoNF"
VALID_TLS_PROFILES = {"icp-brasil", "public", "icp-brasil+public"}
VALID_TYPES = {"proprio", "virtual", "contingencia"}
CATALOG_DIR = Path(__file__).resolve().parent / "catalog"
DEFAULT_CATALOG_PATH = CATALOG_DIR / "nfe.json"

DOCUMENT_FILES: dict[str, Path] = {
    "NFe": CATALOG_DIR / "nfe.json",
    "NFCe": CATALOG_DIR / "nfce.json",
    "CTe": CATALOG_DIR / "cte.json",
}


class CatalogError(ValueError):
    pass


@dataclass(frozen=True)
class Autorizador:
    id: str
    nome: str
    tipo: str
    urls: dict[int, str]
    tls_profile: str
    soap_action: str = DEFAULT_SOAP_ACTION
    timeout: float | None = None
    min_interval: int | None = None
    uf_representativa: str | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["urls"] = {str(k): v for k, v in self.urls.items()}
        return d


@dataclass(frozen=True)
class UF:
    sigla: str
    cuf: int
    nome: str
    regiao: str
    autorizador: str
    contingencia: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Catalog:
    documento: str
    modelo: str
    versao_layout: str
    servico: str
    ns_doc: str
    ns_wsdl: str
    dados_tag: str
    root_tag: str
    soap_action: str
    revisado_em: str
    fonte: str
    autorizadores: dict[str, Autorizador]
    ufs: dict[str, UF]

    def ufs_by_autorizador(self, autorizador_id: str) -> list[UF]:
        return [u for u in self.ufs.values() if u.autorizador == autorizador_id]

    def to_dict(self) -> dict:
        return {
            "documento": self.documento,
            "modelo": self.modelo,
            "versao_layout": self.versao_layout,
            "servico": self.servico,
            "revisado_em": self.revisado_em,
            "fonte": self.fonte,
            "autorizadores": {k: v.to_dict() for k, v in self.autorizadores.items()},
            "ufs": {k: v.to_dict() for k, v in self.ufs.items()},
        }


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_catalog(
    path: Path | str | None = None,
    override_path: Path | str | None = None,
) -> Catalog:
    src = Path(path) if path else DEFAULT_CATALOG_PATH
    raw = json.loads(src.read_text(encoding="utf-8"))
    if override_path:
        ov = Path(override_path)
        if ov.exists():
            raw = _deep_merge(raw, json.loads(ov.read_text(encoding="utf-8")))

    doc_soap_action = raw.get("soap_action", DEFAULT_SOAP_ACTION)
    autorizadores: dict[str, Autorizador] = {}
    for aid, item in raw.get("autorizadores", {}).items():
        tipo = item.get("tipo")
        if tipo not in VALID_TYPES:
            raise CatalogError(f"Autorizador {aid}: tipo inválido '{tipo}'.")
        profile = item.get("tls_profile", "icp-brasil+public")
        if profile not in VALID_TLS_PROFILES:
            raise CatalogError(f"Autorizador {aid}: tls_profile inválido '{profile}'.")
        urls: dict[int, str] = {}
        for amb_str, url in item.get("urls", {}).items():
            amb = int(amb_str)
            if amb not in (1, 2):
                raise CatalogError(f"Autorizador {aid}: ambiente inválido '{amb_str}'.")
            if not isinstance(url, str) or not url.startswith("https://"):
                raise CatalogError(f"Autorizador {aid}: URL deve usar https:// ({url}).")
            urls[amb] = url
        if 1 not in urls or 2 not in urls:
            raise CatalogError(f"Autorizador {aid}: faltam URLs de produção (1) e/ou homologação (2).")
        autorizadores[aid] = Autorizador(
            id=aid,
            nome=item["nome"],
            tipo=tipo,
            urls=urls,
            tls_profile=profile,
            soap_action=item.get("soap_action", doc_soap_action),
            timeout=item.get("timeout"),
            min_interval=item.get("min_interval"),
            uf_representativa=item.get("uf_representativa"),
        )

    ufs: dict[str, UF] = {}
    seen_cuf: set[int] = set()
    for sigla, item in sorted(raw.get("ufs", {}).items()):
        cuf = int(item["cuf"])
        if cuf in seen_cuf:
            raise CatalogError(f"cUF duplicado: {cuf} ({sigla}).")
        seen_cuf.add(cuf)
        aut = item["autorizador"]
        cont = item.get("contingencia")
        if aut not in autorizadores:
            raise CatalogError(f"UF {sigla}: autorizador desconhecido '{aut}'.")
        if cont is not None and cont not in autorizadores:
            raise CatalogError(f"UF {sigla}: contingência desconhecida '{cont}'.")
        ufs[sigla] = UF(
            sigla=sigla,
            cuf=cuf,
            nome=item["nome"],
            regiao=item["regiao"],
            autorizador=aut,
            contingencia=cont,
        )

    if len(ufs) != 27:
        raise CatalogError(f"Catálogo {src.name} deve conter 27 UFs (encontradas: {len(ufs)}).")

    return Catalog(
        documento=raw.get("documento", "NFe"),
        modelo=raw.get("modelo", "55"),
        versao_layout=raw.get("versao_layout", "4.00"),
        servico=raw.get("servico", "NFeStatusServico4"),
        ns_doc=raw.get("ns_doc", "http://www.portalfiscal.inf.br/nfe"),
        ns_wsdl=raw.get("ns_wsdl", "http://www.portalfiscal.inf.br/nfe/wsdl/NFeStatusServico4"),
        dados_tag=raw.get("dados_tag", "nfeDadosMsg"),
        root_tag=raw.get("root_tag", "consStatServ"),
        soap_action=doc_soap_action,
        revisado_em=raw.get("revisado_em", ""),
        fonte=raw.get("fonte", ""),
        autorizadores=autorizadores,
        ufs=ufs,
    )


def load_all_catalogs(override_path: Path | str | None = None) -> dict[str, Catalog]:
    out: dict[str, Catalog] = {}
    for doc, path in DOCUMENT_FILES.items():
        ov = override_path if doc == "NFe" else None
        out[doc] = load_catalog(path, override_path=ov)
    return out
