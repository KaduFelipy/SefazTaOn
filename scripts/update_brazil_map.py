"""Baixa a malha oficial das 27 UFs do Brasil diretamente da API de Malhas do IBGE
(EPSG:4326 / WGS84, qualidade=minima) e normaliza as propriedades para o formato
canônico usado pelo mapa SVG do SefazTaOn.

Uso: python scripts/update_brazil_map.py
"""
from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitor.catalog import load_catalog

IBGE_URL = (
    "https://servicodados.ibge.gov.br/api/v3/malhas/paises/BR"
    "?formato=application/vnd.geo+json&qualidade=minima&intrarregiao=UF"
)
OUT = ROOT / "frontend" / "static" / "maps" / "brazil-states.geojson"


def main() -> int:
    cat = load_catalog()
    by_cuf = {str(u.cuf): u for u in cat.ufs.values()}

    req = urllib.request.Request(IBGE_URL, headers={"User-Agent": "SefazTaOn/2.0"})
    raw = json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))

    features = []
    seen = set()
    for feat in raw.get("features", []):
        props = feat.get("properties") or {}
        code = str(props.get("codarea") or feat.get("id") or "").strip()
        uf_obj = by_cuf.get(code)
        if not uf_obj:
            raise RuntimeError(f"Código IBGE inesperado na malha: {code!r}")
        seen.add(uf_obj.sigla)
        features.append({
            "type": "Feature",
            "id": code,
            "properties": {
                "uf": uf_obj.sigla,
                "name": uf_obj.nome,
                "ibgeCode": code,
                "regiao": uf_obj.regiao,
            },
            "geometry": feat["geometry"],
        })

    if len(seen) != 27:
        raise RuntimeError(f"Esperadas 27 UFs na malha IBGE, encontradas: {len(seen)}")

    features.sort(key=lambda f: f["properties"]["uf"])
    out_obj = {
        "type": "FeatureCollection",
        "source": "IBGE API de Malhas v3 (qualidade=minima, EPSG:4326)",
        "features": features,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out_obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Gravado: {OUT} ({OUT.stat().st_size:,} bytes, {len(features)} UFs)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
