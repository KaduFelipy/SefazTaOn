"""Baixa as ACs Raiz da ICP-Brasil (públicas) do ITI e gera o bundle PEM usado
para validar o certificado TLS dos servidores da SEFAZ.

Uso:  python scripts/update_icp_roots.py
Confira os fingerprints impressos com os publicados em https://www.gov.br/iti
"""
import sys
import urllib.request
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

VERSIONS = ["v5", "v10", "v11", "v12"]
URL = "http://acraiz.icpbrasil.gov.br/credenciadas/RAIZ/ICP-Brasil{v}.crt"
OUT = Path(__file__).resolve().parent.parent / "monitor" / "ca" / "icp-brasil-roots.pem"


def load(data: bytes) -> x509.Certificate:
    try:
        return x509.load_der_x509_certificate(data)
    except ValueError:
        return x509.load_pem_x509_certificate(data)


def main() -> int:
    blocks = []
    for v in VERSIONS:
        try:
            cert = load(urllib.request.urlopen(URL.format(v=v), timeout=30).read())
        except Exception as exc:  # noqa: BLE001
            print(f"[{v}] falhou: {exc}")
            continue
        fp = cert.fingerprint(hashes.SHA256()).hex(":").upper()
        print(f"[{v}] {cert.subject.rfc4514_string()}\n      expira {cert.not_valid_after_utc.date()}  SHA-256 {fp}")
        blocks.append(
            f"# {cert.subject.rfc4514_string()}\n# SHA-256: {fp}\n"
            + cert.public_bytes(serialization.Encoding.PEM).decode()
        )
    if not blocks:
        print("Nenhum certificado baixado.")
        return 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(blocks), encoding="ascii")
    print(f"Gravado: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
