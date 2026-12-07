# SefazTaOn

Monitor nacional de disponibilidade e latência dos serviços fiscais da SEFAZ para **todas as 27 UFs do Brasil**, cobrindo:

- **NF-e (modelo 55, v4.00)** — `NFeStatusServico4` (+ contingências `SVC-AN` e `SVC-RS`)
- **NFC-e (modelo 65, v4.00)** — `NFeStatusServico4`
- **CT-e (modelo 57, v4.00)** — `CTeStatusServicoV4` (+ contingências `SVC-SP` e `SVC-RS`)

## Principais recursos

- **Mapa geográfico oficial do Brasil (SVG + GeoJSON do IBGE):** polígonos reais das 27 UFs preenchidos pelo status da conexão, com sigla, latência atual, tooltip detalhado, destaque por autorizador e navegação por teclado.
- **Painel operacional público e somente leitura:** seletor de documento (`NF-e`, `NFC-e`, `CT-e`), visão em mapa / tabela / autorizadores, resumo da UF selecionada (última latência, média 24h, P95 24h, disponibilidade 24h e último `cStat`/`xMotivo`), ranking de latência P95, gráfico temporal (Chart.js servido localmente) e tabela de últimas consultas e exportação CSV.
- **Seções secundárias recolhíveis:** `Incidentes recentes`, `Certificado digital (A1)` (só a validade) e `Configuração da coleta` (só leitura) ao final da página.
- **Coleta estável e respeitosa às SEFAZ:**
  - Sessão `requests.Session()` **dedicada por estado** com reutilização `keep-alive` e execução sequencial por sessão (`MONITOR_MAX_PER_HOST=1`).
  - Espalhamento determinístico (*staggering*) no intervalo, *backoff* exponencial em falhas consecutivas e pausa automática de 1h em caso de `cStat 656` (Consumo Indevido).
  - Padrão **`POST · SOAP 1.2`** (`consStatServ` / `consStatServCTe`) em **Produção**, com opção selecionável **`Ping rápido (HEAD)`** (que consulta `?wsdl` e faz fallback automático para `POST` SOAP 1.2 se o servidor responder `500`/`501`).
- **Latência decomposta de verdade:** cada consulta registra `connect_ms` (DNS + TCP) e `tls_ms` (handshake TLS mTLS) medidos dentro da conexão do urllib3, além de latência total e TTFB. Quando a sessão reaproveita a conexão *keep-alive* não há handshake, e a amostra é marcada como `conn_reused` (exibida como "keep-alive" na interface e exportada no CSV).
- **Persistência em SQLite (WAL):** histórico em `data/sefaztaon.db` com retenção configurável (`RETENTION_RAW_DAYS=30`) e zero dados sensíveis gravados.

## Deploy: front no GitHub Pages + API no Render

```
GitHub Pages (frontend/)  ──fetch/CORS──>  Render (main.py: API + coletor)  ──mTLS──>  SEFAZ
```

### 1. Back-end no Render

1. No Render: **New → Blueprint** e selecione este repositório (usa o `render.yaml`).
2. Preencha a variável `CORS_ORIGINS` com a origem do Pages, **sem caminho e sem barra final**: `https://<seu-usuario>.github.io`.
3. Anote a URL pública do serviço (ex.: `https://sefaztaon.onrender.com`).

**Ociosidade:** o plano gratuito desliga o serviço após ~15 min sem tráfego. O próprio back-end faz um `GET /api/v1/health` na sua URL pública (`RENDER_EXTERNAL_URL`, definida pelo Render) em intervalos **aleatórios entre 10 e 14 min** (`KEEPALIVE_MIN_S` / `KEEPALIVE_MAX_S`), o que mantém o serviço acordado.

> O disco do plano gratuito é efêmero: o histórico SQLite recomeça a cada deploy/reinício.

### 2. Front no GitHub Pages

1. **Settings → Pages → Source: GitHub Actions.**
2. **Settings → Secrets and variables → Actions → Variables:** crie `SEFAZTAON_API_URL` com a URL do Render.
3. Faça push na `main` (ou rode o workflow *Deploy do front no GitHub Pages* manualmente). O workflow gera `frontend/static/config.js` apontando para a API e publica a pasta `frontend/`.

> Se usar um domínio próprio para a API (fora de `*.onrender.com`), inclua-o no `connect-src` do `<meta http-equiv="Content-Security-Policy">` em `frontend/index.html`.

### 3. Certificado pela web

Abra o site, expanda **Certificado digital (A1)**, selecione o `.pfx`/`.p12`, digite a senha e clique em **Anexar certificado**:

- O PFX e a senha são usados **uma vez** para abrir o certificado na **memória** do servidor e descartados; nada vai para disco, cookie, `localStorage` ou `sessionStorage`. Os campos do formulário são limpos no envio.
- O navegador recebe um token de sessão (só numa variável JS) e manda *heartbeats* enquanto a página estiver aberta.
- **Ao sair/fechar a página** um `sendBeacon` encerra a sessão e o certificado é apagado da memória na hora. Se o beacon se perder, o certificado expira quando os heartbeats param por `CERT_SESSION_TTL` segundos (padrão 150).
- Só um certificado por vez: enquanto alguém estiver com um certificado ativo, os demais visitantes veem o painel em modo leitura.
- Upload limitado a 64 KB e a 5 tentativas por minuto por IP.

## Como rodar localmente

### Pré-requisitos

- Python 3.11+
- Um **certificado digital A1 (e-CNPJ, `.pfx`)** válido. Os web services de status da SEFAZ exigem autenticação mútua (mTLS), então sem certificado o painel abre, mas as consultas falham.

### Windows (PowerShell)

```powershell
git clone https://github.com/<seu-usuario>/SefazTaOn.git
cd SefazTaOn
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 1. Chave mestra do cofre (guarde-a fora do projeto)
$env:SEFAZTAON_MASTER_KEY = (python -m monitor.certctl genkey)

# 2. Importa o certificado A1 (a senha é pedida e descartada)
python -m monitor.certctl import "C:\fora\do\projeto\certificado.pfx"

# 3. Sobe coletor + API + front em http://127.0.0.1:8000
python main.py
```

### Linux / macOS

```bash
git clone https://github.com/<seu-usuario>/SefazTaOn.git
cd SefazTaOn
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

export SEFAZTAON_MASTER_KEY="$(python -m monitor.certctl genkey)"
python -m monitor.certctl import ~/fora/do/projeto/certificado.pfx
python main.py
```

Abra <http://127.0.0.1:8000>. O certificado pode ser anexado pela própria página (como no deploy) ou pelo cofre local abaixo.

> A chave gerada com `genkey` só vale para a sessão atual do terminal. Para reaproveitar o cofre (`data/cert.enc`) depois, salve a chave num arquivo **fora do projeto** e aponte `SEFAZTAON_MASTER_KEY_FILE` para ele.

O cofre local (`monitor.certctl`: `import`, `info`, `remove`) continua disponível para quem roda na própria máquina; com ele carregado, o anexo pela web fica desabilitado.

## Estrutura

| Pasta | Conteúdo |
|---|---|
| `main.py` | Flask: API somente leitura, front e carga do certificado do cofre |
| `monitor/` | Coletor (catálogos, cliente SOAP mTLS, agendador, estados, SQLite, cofre, `certctl`) |
| `frontend/` | Front estático (`index.html`, `static/`), publicado no GitHub Pages e também servido pelo Flask localmente |
| `scripts/` | Atualização das ACs Raiz ICP-Brasil e do mapa GeoJSON do IBGE |
| `tests/` | Testes com servidor SOAP mTLS fake |

## Cobertura nacional (catálogos)

Os mapeamentos ficam em `monitor/catalog/` (`nfe.json`, `nfce.json` e `cte.json`), validados na inicialização:

- **NF-e (55):** 10 SEFAZ próprias (`AM, BA, GO, MG, MS, MT, PE, PR, RS, SP`), `SVRS` (16 UFs), `SVAN` (`MA`) e contingências `SVC-AN` / `SVC-RS`.
- **NFC-e (65):** 8 SEFAZ próprias (`AM, GO, MG, MS, MT, PR, RS, SP`) e `SVRS` (19 UFs). Contingência offline (sem SVC).
- **CT-e (57):** 6 SEFAZ próprias (`MG, MS, MT, PR, RS, SP`), `SVRS` (18 UFs), `SVSP` (`AP, PE, RR`) e contingências `SVC-SP` / `SVC-RS`.

Você pode escolher quais documentos monitorar em runtime na interface ou via `MONITOR_DOCS=NFe,NFCe,CTe`.

## Segurança do certificado

- **Nenhum certificado vem no repositório.** O `.gitignore` bloqueia `*.pfx`, `*.p12`, `*.pem`, `*.key`, `*.enc`, `*.cred` e `data/` (exceto as ACs Raiz públicas da ICP-Brasil).
- **Cofre cifrado:** `python -m monitor.certctl import` abre o PFX com a senha uma única vez e grava `cert.enc` com **AES-256-GCM** (nonce aleatório, AAD de versão, permissão `600`). **A senha do PFX não é armazenada.**
- **Chave mestra fora do cofre:** fornecida via `SEFAZTAON_MASTER_KEY`, `SEFAZTAON_MASTER_KEY_FILE` ou credencial do systemd (`$CREDENTIALS_DIRECTORY/sefaztaon-master-key`).
- **Uso em memória:** o certificado é carregado na partida e vive só na memória do processo. No Linux, o `SSLContext` é montado via `memfd` (arquivo só em RAM); em outros sistemas, via arquivo temporário cifrado com senha descartável e removido no `finally`.
- **Certificado pela web só em memória:** ver [Certificado pela web](#3-certificado-pela-web). A única rota de escrita é a da sessão do certificado (`/api/v1/session/*`); não há rotas para alterar configurações ou disparar consultas.
- **CORS restrito:** só as origens em `CORS_ORIGINS` podem chamar a API pelo navegador.
- **Sem dados do titular em público:** a API expõe só a validade do certificado (`loaded`, `not_after`, `days_left`, `expiring_soon`, `expired`). Razão social, CNPJ e emissor aparecem apenas no `certctl info`, no terminal.
- **Proteção do serviço:** micro-cache de 5 s nas respostas GET, exportação CSV limitada a uma UF e 7 dias, CSP sem scripts de terceiros e cabeçalhos de segurança em todas as respostas.
- **SQLite** (`sefaztaon.db`) guarda **somente métricas públicas**.

## TLS e scripts de manutenção

Os contextos TLS fixam **TLS 1.2** (`minimum_version = maximum_version = TLSv1_2`), evitando resets de firewalls/balanceadores SEFAZ com *ClientHello* TLS 1.3 pós-quântico (OpenSSL 3.5+), e usam perfis de confiança por autorizador (`icp-brasil`, `public`, `icp-brasil+public`).

- Atualizar ACs Raiz oficiais da ICP-Brasil:
  ```powershell
  python scripts/update_icp_roots.py
  ```
- Atualizar malha GeoJSON oficial do Brasil (IBGE v3):
  ```powershell
  python scripts/update_brazil_map.py
  ```

## Variáveis de ambiente

| Variável | Padrão | Descrição |
|---|---|---|
| `MONITOR_HOST` / `MONITOR_PORT` | `127.0.0.1` / `8000` | Endereço do servidor web (no Render: `0.0.0.0` / `$PORT`) |
| `CORS_ORIGINS` | – | Origens do front autorizadas (ex.: `https://usuario.github.io`) |
| `CERT_SESSION_TTL` | `150` | Segundos sem heartbeat até descartar o certificado anexado pela web |
| `KEEPALIVE_URL` | `$RENDER_EXTERNAL_URL` | URL pública pingada pelo keep-alive (vazio = desligado) |
| `KEEPALIVE_MIN_S` / `KEEPALIVE_MAX_S` | `600` / `840` | Intervalo aleatório do keep-alive (10–14 min) |
| `SEFAZTAON_MASTER_KEY` | – | Chave mestra do cofre (base64, 32 bytes), para uso local |
| `SEFAZTAON_MASTER_KEY_FILE` | – | Arquivo com a chave mestra (alternativa à variável acima) |
| `SEFAZTAON_CERT_VAULT` | `data/cert.enc` | Caminho do cofre do certificado |
| `MONITOR_DATA_DIR` | `./data` | Diretório do SQLite e do cofre |
| `MONITOR_DB_PATH` | `$MONITOR_DATA_DIR/sefaztaon.db` | Caminho do SQLite |
| `SEFAZ_AMBIENTE` | `1` | `1` = Produção (padrão), `2` = Homologação |
| `MONITOR_PROBE` | `soap` | `soap` (`POST` SOAP 1.2, padrão) ou `head` (`HEAD ?wsdl` com fallback `POST` em 500/501) |
| `MONITOR_DOCS` | `NFe,NFCe,CTe` | Documentos fiscais ativos na coleta |
| `MONITOR_MODE` | `uf` | `uf` (por UF + SVCs) ou `autorizador` (1 por autorizador) |
| `MONITOR_UFS` | – | Filtro opcional separado por vírgula (ex.: `PR,SP,SC`) |
| `MONITOR_CONTINGENCIA` | `true` | Inclui autorizadores SVC |
| `MONITOR_INTERVAL` | `60` | Intervalo entre consultas por alvo (s, mínimo 15) |
| `MONITOR_WORKERS` | `4` | Threads simultâneas entre estados distintos |
| `MONITOR_MAX_PER_HOST` | `1` | Requisições simultâneas por sessão de estado (`1` = sequencial) |
| `MONITOR_TIMEOUT` / `MONITOR_CONNECT_TIMEOUT` | `30` / `10` | Timeouts da consulta e da conexão (s) |
| `MONITOR_SLOW_MS` | `3000` | Limiar para estado `lento` (ms) |
| `MONITOR_API_CACHE_TTL` | `5` | Cache das respostas GET da API (s; `0` desliga) |
| `SEFAZ_CA_BUNDLE` | `monitor/ca/icp-brasil-roots.pem` | Bundle PEM de CAs ICP-Brasil |
| `SEFAZ_VERIFY_TLS` | `true` | `false` desliga validação do servidor (**use só para depurar**) |
| `SEFAZ_CATALOG_OVERRIDE` | – | JSON opcional para sobrescrever entradas do catálogo NF-e |
| `RETENTION_RAW_DAYS` | `30` | Dias de retenção no SQLite |

## Testes

```powershell
python -m unittest discover -s tests -v
```

A suíte usa um servidor HTTPS SOAP 1.2 mTLS fake (`tests/fakes/sefaz_server.py`) e valida os 3 catálogos, sessões dedicadas por UF, `POST` SOAP 1.2, `HEAD` + fallback `500 -> POST`, medição de connect/TLS e keep-alive, cofre cifrado e `certctl`, ausência de rotas de escrita, persistência SQLite e ausência de vazamento da senha, da chave privada e dos dados do titular.
