"""Classificação e descrições oficiais dos códigos cStat da NF-e."""
from __future__ import annotations

CSTAT_DESCRIPTIONS: dict[str, str] = {
    "107": "Serviço em Operação",
    "108": "Serviço Paralisado Momentaneamente (curto prazo)",
    "109": "Serviço Paralisado sem Previsão",
    "113": "SVC em processo de desativação",
    "114": "SVC desabilitada pela SEFAZ de origem",
    "252": "Ambiente informado diverge do Ambiente de recebimento",
    "280": "Certificado Transmissor inválido",
    "281": "Certificado Transmissor Data Validade",
    "282": "Certificado Transmissor sem CNPJ",
    "283": "Certificado Transmissor - erro Cadeia de Certificação",
    "284": "Certificado Transmissor revogado",
    "285": "Certificado Transmissor difere ICP-Brasil",
    "656": "Consumo Indevido",
}


def classify_cstat(c_stat: str) -> str:
    if c_stat == "107":
        return "online"
    if c_stat == "108":
        return "paralisado_temp"
    if c_stat == "109":
        return "paralisado"
    if c_stat in ("113", "114"):
        return "svc_inativo"
    return "rejeicao"
