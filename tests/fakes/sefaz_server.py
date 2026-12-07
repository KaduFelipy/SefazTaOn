"""Servidor HTTPS SOAP 1.2 fake com mTLS real para testes de integração locais."""
from __future__ import annotations

import datetime
import http.server
import ipaddress
import ssl
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def generate_test_pki(tmpdir: Path, client_password: str = "segredo123") -> dict[str, object]:
    now = datetime.datetime.now(datetime.timezone.utc)

    # CA
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "CA Teste SefazTaOn")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name).issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_pem = tmpdir / "ca.pem"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))

    # Server cert (127.0.0.1 / localhost)
    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name).issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=True,
                data_encipherment=False, key_agreement=False, key_cert_sign=False,
                crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("localhost"),
                x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
            ]),
            critical=False,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    srv_cert_pem = tmpdir / "srv_cert.pem"
    srv_key_pem = tmpdir / "srv_key.pem"
    srv_cert_pem.write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    srv_key_pem.write_bytes(
        srv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    # Client cert (A1 PFX)
    cli_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cli_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "EMPRESA TESTE LTDA:12345678000199")])
    cli_cert = (
        x509.CertificateBuilder()
        .subject_name(cli_name).issuer_name(ca_name)
        .public_key(cli_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    pfx_bytes = pkcs12.serialize_key_and_certificates(
        b"cliente", cli_key, cli_cert, [ca_cert],
        serialization.BestAvailableEncryption(client_password.encode("utf-8")),
    )
    return {
        "ca_pem": str(ca_pem),
        "srv_cert_pem": str(srv_cert_pem),
        "srv_key_pem": str(srv_key_pem),
        "client_pfx": pfx_bytes,
        "client_password": client_password,
    }


class FakeSefazServer:
    """Servidor HTTPS mTLS que responde retConsStatServ configurável por cUF."""

    def __init__(self, pki: dict[str, object]) -> None:
        self.responses_by_cuf: dict[int, tuple[str, str]] = {}
        self.default_response: tuple[str, str] = ("107", "Servico em Operacao")
        self.head_status: int = 200
        self.received_cufs: list[int] = []
        self._pki = pki

        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            # HTTP/1.1 = keep-alive, como os webservices reais da SEFAZ.
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_HEAD(self):
                self.send_response(parent.head_status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                cuf = 41
                tp_amb = "2"
                is_cte = b"consStatServCTe" in raw
                try:
                    root = ET.fromstring(raw)
                    for el in root.iter():
                        tag = el.tag.split("}", 1)[-1]
                        if tag == "cUF" and el.text:
                            cuf = int(el.text.strip())
                        elif tag == "tpAmb" and el.text:
                            tp_amb = el.text.strip()
                except ET.ParseError:
                    pass
                parent.received_cufs.append(cuf)
                c_stat, x_motivo = parent.responses_by_cuf.get(cuf, parent.default_response)
                if is_cte:
                    xml = (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope">'
                        "<soap:Body>"
                        '<cteResultMsg xmlns="http://www.portalfiscal.inf.br/cte/wsdl/CTeStatusServicoV4">'
                        '<retConsStatServCTe xmlns="http://www.portalfiscal.inf.br/cte" versao="4.00">'
                        f"<tpAmb>{tp_amb}</tpAmb><cStat>{c_stat}</cStat>"
                        f"<xMotivo>{x_motivo}</xMotivo><cUF>{cuf}</cUF><tMed>1</tMed>"
                        "</retConsStatServCTe></cteResultMsg></soap:Body></soap:Envelope>"
                    ).encode("utf-8")
                else:
                    xml = (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope">'
                        "<soap:Body>"
                        '<nfeResultMsg xmlns="http://www.portalfiscal.inf.br/nfe/wsdl/NFeStatusServico4">'
                        '<retConsStatServ xmlns="http://www.portalfiscal.inf.br/nfe" versao="4.00">'
                        f"<tpAmb>{tp_amb}</tpAmb><cStat>{c_stat}</cStat>"
                        f"<xMotivo>{x_motivo}</xMotivo><cUF>{cuf}</cUF><tMed>1</tMed>"
                        "</retConsStatServ></nfeResultMsg></soap:Body></soap:Envelope>"
                    ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/soap+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(xml)))
                self.end_headers()
                self.wfile.write(xml)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(pki["srv_cert_pem"]), keyfile=str(pki["srv_key_pem"]))
        ctx.load_verify_locations(cafile=str(pki["ca_pem"]))
        ctx.verify_mode = ssl.CERT_REQUIRED
        self._server.socket = ctx.wrap_socket(self._server.socket, server_side=True)
        self.port = self._server.server_address[1]
        self.url = f"https://127.0.0.1:{self.port}/nfe/NFeStatusServico4"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
