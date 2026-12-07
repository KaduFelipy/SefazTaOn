# SefazTaOn

Monitor nacional de disponibilidade e latência dos serviços fiscais da SEFAZ para **todas as 27 UFs do Brasil**, cobrindo:

- **NF-e (modelo 55, v4.00)** — `NFeStatusServico4` (+ contingências `SVC-AN` e `SVC-RS`)
- **NFC-e (modelo 65, v4.00)** — `NFeStatusServico4`
- **CT-e (modelo 57, v4.00)** — `CTeStatusServicoV4` (+ contingências `SVC-SP` e `SVC-RS`)

## Principais recursos

- **Mapa geográfico oficial do Brasil (SVG + GeoJSON do IBGE):** polígonos reais das 27 UFs preenchidos pelo status da conexão, com sigla, latência atual, tooltip detalhado, destaque por autorizador e navegação por teclado.
- **Painel operacional público:** seletor de documento (`NF-e`, `NFC-e`, `CT-e`), visão em mapa / tabela / autorizadores, resumo da UF selecionada (última latência, média 24h, P95 24h, disponibilidade 24h e último `cStat`/`xMotivo`), ranking de latência P95, gráfico temporal (Chart.js servido localmente) e tabela de últimas consultas e exportação CSV.
- **Seções secundárias recolhíveis:** `Incidentes recentes`, `Certificado digital (A1)` (anexo do A1 pela web e validade) e `Configuração da coleta` (só leitura) ao final da página.
- **Coleta estável e respeitosa às SEFAZ:**
  - Sessão `requests.Session()` **dedicada por estado** com reutilização `keep-alive` e execução sequencial por sessão (`MONITOR_MAX_PER_HOST=1`).
  - **Ordem fixa de coleta:** cada rodada vai sempre **NF-e → NFC-e → CT-e** (UFs em ordem alfabética, contingências SVC no fim de cada bloco), espaçada em até 30 s; a próxima execução fica ancorada no horário planejado para a ordem não embaralhar com a latência.
  - *Backoff* exponencial em falhas consecutivas e pausa automática de 1h em caso de `cStat 656` (Consumo Indevido).
  - Padrão **`POST · SOAP 1.2`** (`consStatServ` / `consStatServCTe`) em **Produção**, com opção selecionável **`Ping rápido (HEAD)`** (que consulta `?wsdl` e faz fallback automático para `POST` SOAP 1.2 se o servidor responder `500`/`501`).
- **Latência decomposta de verdade:** cada consulta registra `connect_ms` (DNS + TCP) e `tls_ms` (handshake TLS mTLS) medidos dentro da conexão do urllib3, além de latência total e TTFB. Quando a sessão reaproveita a conexão *keep-alive* não há handshake, e a amostra é marcada como `conn_reused` (exibida como "keep-alive" na interface e exportada no CSV).
- **Persistência em SQLite (WAL):** histórico em `data/sefaztaon.db` com retenção configurável (`RETENTION_RAW_DAYS=30`) e zero dados sensíveis gravados.

## Deploy: front no GitHub Pages + API na Oracle Cloud (Brasil)

- **Front:** https://kadufelipy.github.io/SefazTaOn/
- **API:** https://157-151-27-176.sslip.io (VM Oracle Cloud *Always Free* em Vinhedo/SP)

```
GitHub Pages (frontend/)  ──fetch/CORS──>  VM Oracle (Caddy HTTPS → main.py: API + coletor)  ──mTLS──>  SEFAZ
```

O coletor roda no Brasil de propósito: a latência medida tem que refletir o caminho que um emissor brasileiro usa. Rodando nos EUA, cada consulta somava ~100+ ms de ida e volta; da VM em Vinhedo o TCP até SVRS/PR/SVAN fica em ~15 ms.

### 1. Back-end numa VM Oracle Cloud

1. Crie uma instância **Ubuntu 24.04** (shape *Always Free* `VM.Standard.A1.Flex` ou `VM.Standard.E2.1.Micro`) numa região brasileira, com sua chave SSH pública.
2. Atribua um **IP público reservado** (VNIC → *IP administration* → *Edit* → *Reserved public IP*), para o endereço não mudar se a VM for parada.
3. Na *Security List* da VCN, libere entrada TCP **80** e **443** de `0.0.0.0/0`.
4. Na VM:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/KaduFelipy/SefazTaOn/main/deploy/oracle/setup.sh -o setup.sh
   sudo CORS_ORIGINS=https://<seu-usuario>.github.io bash setup.sh
   ```
   O script instala Python, o app e um serviço `systemd` endurecido (sem core dump, só `/var/lib/sefaztaon` gravável), cria swap, libera 80/443 no `iptables` da imagem e sobe o **Caddy** com HTTPS automático (Let's Encrypt) em `https://<ip-com-hífens>.sslip.io` — sem precisar de domínio.
5. Para atualizar depois de um push: `sudo bash /opt/sefaztaon/deploy/oracle/update.sh`.
6. Endureça a VM: `sudo bash /opt/sefaztaon/deploy/oracle/harden.sh`. Ele atualiza o sistema e liga as atualizações de segurança automáticas (reboot às 04:00 quando precisar), deixa o SSH só com chave, sem root e sem túneis, instala o fail2ban, desliga o `rpcbind` e ajusta o `sysctl`. O serviço do app roda sem privilégios, com filtro de syscalls e só `/var/lib/sefaztaon` gravável (`systemd-analyze security sefaztaon`: 1.3 OK).

Logs: `journalctl -u sefaztaon -f` · Configuração: `/etc/sefaztaon.env` · Banco: `/var/lib/sefaztaon/`.

**Ociosidade:** a VM fica ligada 24/7, então não há hibernação. Para hospedagens que dormem sem tráfego (planos gratuitos de PaaS), defina `KEEPALIVE_URL` com a URL pública da API: o back-end se auto-pinga em intervalos **aleatórios entre 10 e 14 min** (`KEEPALIVE_MIN_S` / `KEEPALIVE_MAX_S`).

### 2. Front no GitHub Pages

1. **Settings → Pages → Source: GitHub Actions.**
2. **Settings → Secrets and variables → Actions → Variables:** crie `SEFAZTAON_API_URL` com a URL da API (ex.: `https://157-151-27-176.sslip.io`).
3. Faça push na `main` (ou rode o workflow *Deploy do front no GitHub Pages* manualmente). O workflow gera `frontend/static/config.js` apontando para a API e publica a pasta `frontend/`.

> Se usar um domínio próprio para a API (fora de `*.sslip.io`), inclua-o no `connect-src` do `<meta http-equiv="Content-Security-Policy">` em `frontend/index.html`.

### 3. Certificado pela web

Abra o site, expanda **Certificado digital (A1)**, selecione o `.pfx`/`.p12`, digite a senha e clique em **Anexar certificado**. Isso é feito uma vez só:

- A senha abre o PFX e é **descartada**. O certificado é regravado sem senha e salvo no **cofre cifrado** do servidor (`/var/lib/sefaztaon/cert.enc`, AES-256-GCM). A chave mestra fica em `/etc/sefaztaon/master.key` (só root lê), e o systemd a entrega ao processo via `LoadCredential`.
- A coleta continua **24 h com a página fechada** e volta sozinha depois de reiniciar o serviço ou a VM.
- Quem anexa recebe um **token de administração**, guardado no `localStorage` daquele navegador. Só esse token troca (**Trocar certificado**) ou remove (**Remover certificado**) o A1; os demais visitantes veem o painel em modo leitura. O servidor guarda só o SHA-256 do token. O PFX e a senha nunca ficam no navegador.
- Perdeu o navegador que anexou? Na VM: `cd /opt/sefaztaon && sudo -u sefaztaon venv/bin/python -m monitor.certctl --vault /var/lib/sefaztaon/cert.enc remove --yes && sudo systemctl restart sefaztaon`. Depois, anexe de novo pela página.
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
| `deploy/oracle/` | Instalação na VM (`setup.sh`, `update.sh`, unidade `systemd`) |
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
- **Cofre cifrado:** o anexo pela página (ou `python -m monitor.certctl import`) abre o PFX com a senha uma única vez e grava `cert.enc` com **AES-256-GCM** (nonce aleatório, AAD de versão, permissão `600`). **A senha do PFX não é armazenada.**
- **Chave mestra fora do cofre:** fornecida via `SEFAZTAON_MASTER_KEY`, `SEFAZTAON_MASTER_KEY_FILE` ou credencial do systemd (`$CREDENTIALS_DIRECTORY/sefaztaon-master-key`).
- **Uso em memória:** o certificado é carregado na partida e vive só na memória do processo. No Linux, o `SSLContext` é montado via `memfd` (arquivo só em RAM); em outros sistemas, via arquivo temporário cifrado com senha descartável e removido no `finally`.
- **Certificado pela web:** ver [Certificado pela web](#3-certificado-pela-web). As únicas rotas de escrita são `POST`/`DELETE /api/v1/certificate`, protegidas pelo token de administração; não há rotas para alterar configurações ou disparar consultas.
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
| `MONITOR_HOST` / `MONITOR_PORT` | `127.0.0.1` / `8000` | Endereço do servidor web (atrás do Caddy fica em `127.0.0.1:8000`; também aceita `$PORT` de PaaS) |
| `CORS_ORIGINS` | – | Origens do front autorizadas (ex.: `https://usuario.github.io`) |
| `KEEPALIVE_URL` | – | URL pública pingada pelo keep-alive (vazio = desligado; no Render usa `RENDER_EXTERNAL_URL`) |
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
