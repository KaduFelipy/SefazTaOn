"""Testes unitários e de integração (com servidor SOAP mTLS fake) do SefazTaOn."""
from __future__ import annotations

import base64
import glob
import io
import os
import tempfile
import time
import unittest
from pathlib import Path

from unittest import mock

import main as main_module
from main import create_app, load_certificate_from_vault
from monitor import certctl
from monitor.cert_vault import (
    VaultError, generate_master_key, load_into_store, open_blob, seal_pfx, write_blob,
)
from monitor.catalog import Autorizador, Catalog, load_all_catalogs, load_catalog
from monitor.cert_store import CertStore
from monitor.sefaz_client import Sample, check_status
from monitor.status import StatusEngine
from monitor.storage import Storage
from monitor.tls import TLSContextFactory
from tests.fakes.sefaz_server import FakeSefazServer, generate_test_pki


class CatalogTests(unittest.TestCase):
    def test_all_catalogs_have_27_ufs_and_valid_refs(self):
        catalogs = load_all_catalogs()
        self.assertEqual(set(catalogs.keys()), {"NFe", "NFCe", "CTe"})
        for doc, cat in catalogs.items():
            self.assertEqual(len(cat.ufs), 27, f"{doc} precisa ter 27 UFs")
            for uf in cat.ufs.values():
                self.assertIn(uf.autorizador, cat.autorizadores)
                if uf.contingencia is not None:
                    self.assertIn(uf.contingencia, cat.autorizadores)
            for aut in cat.autorizadores.values():
                self.assertTrue(aut.urls[1].startswith("https://"))
                self.assertTrue(aut.urls[2].startswith("https://"))
        self.assertEqual(catalogs["NFe"].ufs["PR"].cuf, 41)
        self.assertEqual(catalogs["NFe"].ufs["CE"].autorizador, "SVRS")
        self.assertEqual(catalogs["NFe"].ufs["MA"].autorizador, "SVAN")
        self.assertEqual(catalogs["NFCe"].ufs["PR"].autorizador, "PR")
        self.assertIsNone(catalogs["NFCe"].ufs["PR"].contingencia)
        self.assertEqual(catalogs["CTe"].ufs["PE"].autorizador, "SVSP")
        self.assertEqual(catalogs["CTe"].ufs["PR"].contingencia, "SVC-SP")


class StatusEngineTests(unittest.TestCase):
    def _sample(self, status: str, latency: float | None = 200.0, target_id: str = "PR:41:1",
                uf: str = "PR", papel: str = "normal") -> Sample:
        return Sample(
            target_id=target_id, autorizador="PR", uf=uf, cuf=41, ambiente=1, papel=papel,
            ts=int(time.time() * 1000), timestamp="2026-12-05T17:00:00+00:00",
            status=status, latency_ms=latency, connect_ms=20.0, tls_ms=40.0, ttfb_ms=100.0,
            http_status=200, c_stat="107" if status == "online" else None,
            x_motivo="Servico em Operacao" if status == "online" else None,
            t_med=1, dh_recbto=None, error=None if status == "online" else "falha",
        )

    def test_hysteresis_and_slow_state(self):
        with tempfile.TemporaryDirectory() as td:
            cat = load_catalog()
            storage = Storage(Path(td) / "test.db")
            engine = StatusEngine(cat, storage)

            self.assertEqual(engine.record(self._sample("online", 250.0)), "operacional")
            # Uma falha isolada -> instavel (não fora)
            self.assertEqual(engine.record(self._sample("timeout", None)), "instavel")
            # 3 falhas seguidas -> fora
            self.assertEqual(engine.record(self._sample("timeout", None)), "instavel")
            self.assertEqual(engine.record(self._sample("timeout", None)), "fora")

            # Lento quando mediana > 3000ms
            for _ in range(5):
                st = engine.record(self._sample("online", 4500.0, target_id="SP:35:1", uf="SP"))
            self.assertEqual(st, "lento")


class IntegrationMTLSTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.pki = generate_test_pki(self.tmp, client_password="SuperSecretPassword!99")
        self.server = FakeSefazServer(self.pki)
        self.server.start()

    def tearDown(self):
        self.server.stop()
        self.tmpdir.cleanup()

    def _fake_catalogs(self) -> dict[str, Catalog]:
        out: dict[str, Catalog] = {}
        for doc, base in load_all_catalogs().items():
            fake_auts = {
                aid: Autorizador(
                    id=a.id, nome=a.nome, tipo=a.tipo,
                    urls={1: self.server.url, 2: self.server.url},
                    tls_profile=a.tls_profile, soap_action=a.soap_action,
                    timeout=5.0, min_interval=a.min_interval,
                    uf_representativa=a.uf_representativa,
                )
                for aid, a in base.autorizadores.items()
            }
            out[doc] = Catalog(
                documento=base.documento, modelo=base.modelo, versao_layout=base.versao_layout,
                servico=base.servico, ns_doc=base.ns_doc, ns_wsdl=base.ns_wsdl,
                dados_tag=base.dados_tag, root_tag=base.root_tag, soap_action=base.soap_action,
                revisado_em=base.revisado_em, fonte=base.fonte,
                autorizadores=fake_auts, ufs=base.ufs,
            )
        return out

    def test_soap_mtls_and_no_temp_pem_leaked(self):
        store = CertStore()
        store.load_pfx(self.pki["client_pfx"], self.pki["client_password"])
        factory = TLSContextFactory(store, ca_override=self.pki["ca_pem"])

        before = set(glob.glob(os.path.join(tempfile.gettempdir(), "*.pem")))
        sess_pr = factory.session("icp-brasil", key="PR")
        sess_sp = factory.session("icp-brasil", key="SP")
        self.assertIsNot(sess_pr, sess_sp, "Cada UF deve ter sua própria requests.Session")
        self.assertIs(sess_pr, factory.session("icp-brasil", key="PR"))
        after = set(glob.glob(os.path.join(tempfile.gettempdir(), "*.pem")))
        self.assertEqual(before, after, "Arquivo temporário .pem não deveria permanecer em disco")

        self.server.responses_by_cuf[41] = ("107", "Servico em Operacao")
        self.server.responses_by_cuf[35] = ("108", "Servico Paralisado Momentaneamente")

        # Teste modo padrão HEAD
        s_head = check_status(sess_pr, url=self.server.url, cuf=41, ambiente=1, probe="head", target_id="PR:41:1", autorizador="PR", uf="PR")
        self.assertEqual(s_head.status, "online")
        self.assertEqual(s_head.http_status, 200)
        self.assertIsNotNone(s_head.latency_ms)

        # Teste fallback automático: HEAD 500 -> POST SOAP 1.2 na mesma sessão
        self.server.head_status = 500
        try:
            s_fb = check_status(sess_pr, url=self.server.url, cuf=41, ambiente=1, probe="head", target_id="PR:41:1", autorizador="PR", uf="PR")
            self.assertEqual(s_fb.status, "online")
            self.assertEqual(s_fb.c_stat, "107")
        finally:
            self.server.head_status = 200

        # Teste modo Latência Detalhada (POST SOAP 1.2)
        s_pr = check_status(sess_pr, url=self.server.url, cuf=41, ambiente=1, probe="soap", target_id="PR:41:1", autorizador="PR", uf="PR")
        self.assertEqual(s_pr.status, "online")
        self.assertEqual(s_pr.c_stat, "107")
        self.assertIsNotNone(s_pr.latency_ms)
        self.assertIsNotNone(s_pr.ttfb_ms)

        s_sp = check_status(sess_sp, url=self.server.url, cuf=35, ambiente=1, probe="soap", target_id="SP:35:1", autorizador="SP", uf="SP")
        self.assertEqual(s_sp.status, "paralisado_temp")
        self.assertEqual(s_sp.c_stat, "108")
        factory.invalidate()

    def test_connect_and_tls_timing_measured_and_keepalive_reuse(self):
        store = CertStore()
        store.load_pfx(self.pki["client_pfx"], self.pki["client_password"])
        factory = TLSContextFactory(store, ca_override=self.pki["ca_pem"])
        try:
            sess = factory.session("icp-brasil", key="PR")
            kw = dict(url=self.server.url, cuf=41, ambiente=1, probe="soap",
                      target_id="PR:41:1", autorizador="PR", uf="PR")

            # 1ª consulta: conexão nova -> TCP e handshake TLS medidos de verdade
            first = check_status(sess, **kw)
            self.assertEqual(first.status, "online")
            self.assertIs(first.conn_reused, False)
            self.assertIsNotNone(first.connect_ms)
            self.assertIsNotNone(first.tls_ms)
            self.assertGreater(first.tls_ms, 0)
            self.assertEqual(first.handshake_ms, round(first.connect_ms + first.tls_ms, 1))
            self.assertLessEqual(first.handshake_ms, first.latency_ms + 0.2)

            # 2ª consulta na mesma sessão: keep-alive, sem handshake
            second = check_status(sess, **kw)
            self.assertEqual(second.status, "online")
            self.assertIs(second.conn_reused, True)
            self.assertIsNone(second.connect_ms)
            self.assertIsNone(second.tls_ms)

            # Persistência: colunas gravadas e reconvertidas para bool
            storage = Storage(self.tmp / "timing.db")
            storage.start()
            try:
                storage.enqueue_sample(first)
                storage.enqueue_sample(second)
                storage.flush()
            finally:
                storage.stop()  # aguarda o writer gravar o lote
            rows = storage.recent_samples("PR:41:1", limit=10)
            self.assertEqual([r["conn_reused"] for r in rows], [False, True])
            self.assertEqual(rows[0]["tls_ms"], first.tls_ms)
            self.assertEqual(rows[0]["handshake_ms"], first.handshake_ms)
        finally:
            factory.invalidate()

    def test_tls_failure_keeps_connect_time(self):
        # Sem certificado de cliente aceito pelo servidor (CA errada no cliente) -> erro_tls,
        # mas o TCP chegou a conectar e deve ter sido medido.
        store = CertStore()
        store.load_pfx(self.pki["client_pfx"], self.pki["client_password"])
        factory = TLSContextFactory(store, ca_override=None)
        try:
            ctx = factory.context("public")
            s = check_status(ctx, url=self.server.url, cuf=41, ambiente=1, probe="soap")
            self.assertEqual(s.status, "erro_tls")
            self.assertIsNotNone(s.connect_ms)
            self.assertIsNone(s.tls_ms)
            self.assertIs(s.conn_reused, False)
        finally:
            factory.invalidate()

    def test_full_api_flow_and_security_no_secret_leak(self):
        db_path = self.tmp / "monitor.db"
        app = create_app(
            catalogs=self._fake_catalogs(),
            db_path=db_path,
            ca_override=self.pki["ca_pem"],
            start_background=False,
            api_cache_ttl=0,
        )
        ext = app.extensions["sefaztaon"]
        ext["storage"].start()
        try:
            client = app.test_client()

            # 1. Overview inicial tem 27 UFs e docs_summary para NFe, NFCe e CTe
            r = client.get("/api/v1/overview?doc=NFe")
            self.assertEqual(r.status_code, 200)
            ov = r.get_json()
            self.assertEqual(len(ov["ufs"]), 27)
            self.assertEqual(set(ov["docs_summary"].keys()), {"NFe", "NFCe", "CTe"})
            self.assertIsNone(ov["certificate"])

            # 2. Fora o certificado (protegido por token), não há rota de escrita na API pública
            self.assertEqual(client.post("/api/v1/certificate").status_code, 400)
            self.assertEqual(client.delete("/api/v1/certificate").status_code, 403)
            for method, path in (
                ("POST", "/api/certificate"), ("PUT", "/api/v1/settings"),
                ("POST", "/api/v1/targets/NFe:PR:41:1/run"),
            ):
                resp = client.open(path, method=method)
                self.assertIn(resp.status_code, (404, 405), f"{method} {path} deveria estar fechado")

            # 3. Certificado vem do cofre cifrado (como no servidor)
            key = generate_master_key()
            vault = self.tmp / "cert.enc"
            write_blob(vault, seal_pfx(self.pki["client_pfx"], self.pki["client_password"],
                                       base64.b64decode(key)))
            with mock.patch.object(main_module.config, "CERT_VAULT_PATH", vault), \
                 mock.patch.dict(os.environ, {"SEFAZTAON_MASTER_KEY": key}):
                self.assertTrue(load_certificate_from_vault(app))

            # 4. Executa alvos dos 3 documentos contra o servidor mTLS fake e grava no SQLite
            for doc, uf in (("NFe", "PR"), ("NFe", "SC"), ("NFCe", "PR"), ("CTe", "PR")):
                t = ext["scheduler"].target_for_uf(uf, doc=doc)
                self.assertIsNotNone(t, f"Alvo {doc}:{uf} não encontrado")
                ext["scheduler"]._execute(t)
            ext["storage"].flush()

            # 5. Verifica overview, detail, series, export CSV, compatibilidade e segurança
            for path in (
                "/api/v1/overview?doc=NFe",
                "/api/v1/overview?doc=NFCe",
                "/api/v1/overview?doc=CTe",
                "/api/v1/ufs/PR?doc=NFe",
                "/api/v1/ufs/PR?doc=NFCe",
                "/api/v1/ufs/PR?doc=CTe",
                "/api/v1/series?doc=NFe&uf=PR&uf=SC&window=1h",
                "/api/v1/series?doc=CTe&uf=PR&window=1h",
                "/api/v1/catalog",
                "/api/v1/health",
                "/api/v1/export.csv?doc=CTe&uf=PR&days=1",
                "/api/status",
                "/api/samples",
            ):
                resp = client.get(path)
                self.assertEqual(resp.status_code, 200, f"Falhou em {path}")
                body_text = resp.get_data(as_text=True)
                self.assertNotIn(self.pki["client_password"], body_text)
                self.assertNotIn("PRIVATE KEY", body_text)

            for doc in ("NFe", "NFCe", "CTe"):
                ov_doc = client.get(f"/api/v1/overview?doc={doc}").get_json()
                pr_entry = next(u for u in ov_doc["ufs"] if u["uf"] == "PR")
                self.assertEqual(pr_entry["state"], "operacional", f"{doc} PR deveria estar operacional")

            # 6. Banco SQLite não contém a senha nem chave privada
            db_bytes = db_path.read_bytes()
            self.assertNotIn(self.pki["client_password"].encode(), db_bytes)
            self.assertNotIn(b"PRIVATE KEY", db_bytes)

            # 7. API pública não expõe titular, razão social nem CNPJ do certificado
            ov = client.get("/api/v1/overview?doc=NFe").get_json()
            self.assertEqual(set(ov["certificate"]), {"loaded", "not_after", "days_left", "expiring_soon", "expired"})
            ext["storage"].flush()
            for path in ("/api/v1/overview?doc=NFe", "/api/v1/events", "/api/status", "/api/v1/health"):
                body = client.get(path).get_data(as_text=True)
                self.assertNotIn("EMPRESA TESTE", body, path)
                self.assertNotIn("12345678000199", body, path)

            # 8. Exportação CSV exige UF e limita a janela
            self.assertEqual(client.get("/api/v1/export.csv?doc=NFe").status_code, 400)
            r_csv = client.get("/api/v1/export.csv?doc=NFe&uf=PR&days=90")
            self.assertEqual(r_csv.status_code, 200)
            self.assertIn("-7d.csv", r_csv.headers["Content-Disposition"])

            # 9. Front estático servido sem template e sem CDN externo
            with client.get("/uf/SP?doc=CTe") as redir:
                self.assertEqual(redir.status_code, 302)
                self.assertIn("/?uf=SP&doc=CTe", redir.headers["Location"])
            with client.get("/?uf=SP&doc=CTe") as page:
                self.assertEqual(page.status_code, 200)
                html = page.get_data(as_text=True)
            self.assertIn('src="static/vendor/chart.umd.js"', html)
            self.assertIn('src="static/config.js"', html)
            self.assertNotIn("cdn.jsdelivr", html)
            self.assertNotIn("{{", html)
            with client.get("/static/vendor/chart.umd.js") as js:
                self.assertEqual(js.status_code, 200)
        finally:
            ext["storage"].stop()


    def test_web_certificate_is_kept_in_encrypted_vault(self):
        vault = self.tmp / "web-vault" / "cert.enc"
        key_b64 = generate_master_key()
        env = {"SEFAZTAON_MASTER_KEY": key_b64}
        with mock.patch.dict(os.environ, env),                 mock.patch.object(main_module.config, "CERT_VAULT_PATH", vault):
            app = create_app(
                catalogs=self._fake_catalogs(),
                db_path=self.tmp / "web.db",
                ca_override=self.pki["ca_pem"],
                start_background=False,
                api_cache_ttl=0,
            )
        ext = app.extensions["sefaztaon"]
        ext["storage"].start()
        origin = "https://exemplo.github.io"
        try:
            with mock.patch.object(main_module.config, "CORS_ORIGINS", [origin]):
                app_cors = create_app(catalogs=self._fake_catalogs(), db_path=self.tmp / "cors.db",
                                      start_background=False, api_cache_ttl=0)
            r = app_cors.test_client().get("/api/v1/health", headers={"Origin": origin})
            self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), origin)
            r = app_cors.test_client().get("/api/v1/health", headers={"Origin": "https://malicioso.example"})
            self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))

            client = app.test_client()
            pfx = self.pki["client_pfx"]
            pwd = self.pki["client_password"]

            def upload(password, ip, token=None):
                headers = {"X-Forwarded-For": ip}
                if token:
                    headers["X-Admin-Token"] = token
                return client.post(
                    "/api/v1/certificate",
                    data={"pfx": (io.BytesIO(pfx), "cert.pfx"), "password": password},
                    content_type="multipart/form-data",
                    headers=headers,
                )

            with mock.patch.dict(os.environ, env):
                # Senha errada: erro genérico, nada carregado nem gravado
                r = upload("errada", "10.0.0.1")
                self.assertEqual(r.status_code, 400)
                self.assertIsNone(ext["store"].material())
                self.assertFalse(vault.exists())

                # Upload válido: grava o cofre cifrado e devolve o token de administração
                r = upload(pwd, "10.0.0.2")
                self.assertEqual(r.status_code, 200)
                body = r.get_json()
                token = body["admin_token"]
                self.assertNotIn(pwd, r.get_data(as_text=True))
                self.assertTrue(body["certificate"]["loaded"])
                self.assertTrue(vault.exists())
                raw = vault.read_bytes()
                self.assertNotIn(pfx[:64], raw)                    # cifrado, não o PFX original
                self.assertNotIn(token.encode(), ext["cert_manager"].admin_path.read_bytes())

                # Sobrevive a reiniciar o serviço: um processo novo carrega do cofre
                with mock.patch.object(main_module.config, "CERT_VAULT_PATH", vault):
                    app2 = create_app(catalogs=self._fake_catalogs(), db_path=self.tmp / "web2.db",
                                      start_background=False, api_cache_ttl=0)
                    self.assertTrue(load_certificate_from_vault(app2))
                self.assertIsNotNone(app2.extensions["sefaztaon"]["store"].material())

                # Sem o token, ninguém troca nem remove
                self.assertEqual(upload(pwd, "10.0.0.3").status_code, 409)
                self.assertEqual(upload(pwd, "10.0.0.3", token="x").status_code, 409)
                self.assertEqual(client.delete("/api/v1/certificate",
                                               headers={"X-Admin-Token": "x"}).status_code, 403)
                self.assertIsNotNone(ext["store"].material())

                # Com o token, troca (e o token antigo deixa de valer)
                r = upload(pwd, "10.0.0.4", token=token)
                self.assertEqual(r.status_code, 200)
                new_token = r.get_json()["admin_token"]
                self.assertNotEqual(new_token, token)
                self.assertEqual(client.delete("/api/v1/certificate",
                                               headers={"X-Admin-Token": token}).status_code, 403)

                # Remoção apaga memória e cofre
                self.assertEqual(client.delete("/api/v1/certificate",
                                               headers={"X-Admin-Token": new_token}).status_code, 200)
                self.assertIsNone(ext["store"].material())
                self.assertFalse(vault.exists())
                self.assertFalse(ext["cert_manager"].admin_path.exists())
                ov = client.get("/api/v1/overview?doc=NFe").get_json()
                self.assertIsNone(ov["certificate"])

            # Sem chave mestra no servidor o upload é recusado (nada fica em disco sem cifra)
            with mock.patch.dict(os.environ, {"SEFAZTAON_MASTER_KEY": ""}),                     mock.patch.object(main_module, "load_master_key", return_value=None):
                app3 = create_app(catalogs=self._fake_catalogs(), db_path=self.tmp / "web3.db",
                                  start_background=False, api_cache_ttl=0)
            r = app3.test_client().post(
                "/api/v1/certificate",
                data={"pfx": (io.BytesIO(pfx), "cert.pfx"), "password": pwd},
                content_type="multipart/form-data",
            )
            self.assertEqual(r.status_code, 503)

            # Rate limit por IP
            codes = [upload("errada", "10.0.0.9").status_code for _ in range(6)]
            self.assertEqual(codes[-1], 429)

            # Outras rotas continuam sem aceitar corpo grande
            r = client.delete("/api/v1/certificate", data="x" * 4096, content_type="text/plain")
            self.assertEqual(r.status_code, 413)
        finally:
            ext["storage"].stop()


class SchedulerOrderTests(unittest.TestCase):
    def test_collection_order_is_nfe_then_nfce_then_cte(self):
        from monitor.scheduler import MonitorScheduler, target_rank
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cats = load_all_catalogs()
        storage = Storage(db_path=Path(tmp.name) / "o.db")
        sched = MonitorScheduler(cats, TLSContextFactory(CertStore()), storage, StatusEngine(cats, storage))
        targets = sched.targets()
        docs = [t.documento for t in targets]
        # Blocos contíguos na ordem NF-e -> NFC-e -> CT-e
        first = {d: docs.index(d) for d in ("NFe", "NFCe", "CTe")}
        last = {d: len(docs) - 1 - docs[::-1].index(d) for d in ("NFe", "NFCe", "CTe")}
        self.assertLess(last["NFe"], first["NFCe"])
        self.assertLess(last["NFCe"], first["CTe"])
        self.assertEqual(targets, sorted(targets, key=target_rank))
        # Agenda inicial e a varredura após anexar o certificado seguem a mesma ordem
        sched.trigger_initial_sweep()
        runs = [sched._runtime[t.id].next_run for t in targets]
        self.assertEqual(runs, sorted(runs))
        # A próxima execução fica ancorada no horário planejado (a ordem não embaralha)
        rt = sched._runtime[targets[0].id]
        rt.scheduled_at = 100.0
        self.assertEqual(MonitorScheduler._next_in_phase(rt, 60, now=100.9), 160.0)
        self.assertEqual(MonitorScheduler._next_in_phase(rt, 60, now=175.0), 220.0)


class KeepAliveTests(unittest.TestCase):
    def test_random_interval_between_10_and_14_minutes(self):
        from monitor.keepalive import KeepAlive
        ka = KeepAlive("https://exemplo.onrender.com/")
        self.assertEqual(ka.url, "https://exemplo.onrender.com/api/v1/health")
        delays = [ka.next_delay() for _ in range(500)]
        self.assertTrue(all(600 <= d <= 840 for d in delays))
        self.assertGreater(max(delays) - min(delays), 60)
        self.assertFalse(KeepAlive(None).start())


class CertVaultTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.pki = generate_test_pki(self.tmp, client_password="SenhaDoPfx#2026")
        self.key_b64 = generate_master_key()
        self.key = base64.b64decode(self.key_b64)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_roundtrip_without_storing_password(self):
        blob = seal_pfx(self.pki["client_pfx"], self.pki["client_password"], self.key)
        self.assertNotIn(self.pki["client_password"].encode(), blob)
        self.assertNotIn(b"EMPRESA TESTE", blob)  # titular não aparece em claro
        vault = self.tmp / "cert.enc"
        write_blob(vault, blob)
        store = CertStore()
        info = load_into_store(store, vault, self.key)
        self.assertIn("12345678000199", info.subject)
        self.assertIsNotNone(store.material())

    def test_wrong_key_tamper_and_bad_password_fail(self):
        blob = seal_pfx(self.pki["client_pfx"], self.pki["client_password"], self.key)
        with self.assertRaises(VaultError):
            open_blob(blob, os.urandom(32))
        tampered = bytearray(blob)
        tampered[-1] ^= 0x01
        with self.assertRaises(VaultError):
            open_blob(bytes(tampered), self.key)
        with self.assertRaises(VaultError):
            seal_pfx(self.pki["client_pfx"], "senha-errada", self.key)
        self.assertIsNone(load_into_store(CertStore(), self.tmp / "nao-existe.enc", self.key))

    def test_certctl_import_and_info(self):
        pfx = self.tmp / "cliente.pfx"
        pfx.write_bytes(self.pki["client_pfx"])
        vault = self.tmp / "cofre" / "cert.enc"
        env = {"SEFAZTAON_MASTER_KEY": self.key_b64}
        with mock.patch.dict(os.environ, env), \
             mock.patch("getpass.getpass", return_value=self.pki["client_password"]), \
             mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(certctl.main(["--vault", str(vault), "import", str(pfx)]), 0)
            self.assertEqual(certctl.main(["--vault", str(vault), "info"]), 0)
        self.assertTrue(vault.exists())
        self.assertIn("12345678000199", out.getvalue())
        self.assertNotIn(self.pki["client_password"], out.getvalue())

        # Sem chave mestra -> erro claro, código 2
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch("monitor.cert_vault.DEFAULT_KEY_FILE", self.tmp / "sem-chave.key"), \
             mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(certctl.main(["--vault", str(vault), "info"]), 2)
        self.assertIn("Chave mestra", err.getvalue())


if __name__ == "__main__":
    unittest.main()
