#!/usr/bin/env bash
# Instala o back-end do SefazTaOn numa VM Oracle Cloud (Ubuntu 24.04, Always Free).
#
# Uso (na VM, via SSH):
#   curl -fsSL https://raw.githubusercontent.com/KaduFelipy/SefazTaOn/main/deploy/oracle/setup.sh -o setup.sh
#   sudo CORS_ORIGINS=https://SEU-USUARIO.github.io bash setup.sh
#
# Resultado: API em https://<ip-com-hifens>.sslip.io (HTTPS automático via Caddy + Let's Encrypt).
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/KaduFelipy/SefazTaOn.git}"
BRANCH="${BRANCH:-main}"
CORS_ORIGINS="${CORS_ORIGINS:?Defina CORS_ORIGINS, ex.: https://usuario.github.io}"
APP_DIR=/opt/sefaztaon
DATA_DIR=/var/lib/sefaztaon
APP_USER=sefaztaon

[ "$(id -u)" -eq 0 ] || { echo "Rode com sudo."; exit 1; }

echo "==> Pacotes"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y python3 python3-venv python3-pip git curl debian-keyring debian-archive-keyring apt-transport-https netfilter-persistent iptables-persistent

PYV=$(python3 -c 'import sys; print(sys.version_info >= (3, 11))')
[ "$PYV" = "True" ] || { echo "Precisa de Python 3.11+ (use a imagem Ubuntu 24.04)."; exit 1; }

echo "==> Swap de 1 GB (a VM micro tem só 1 GB de RAM)"
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q /swapfile /etc/fstab || echo "/swapfile none swap sw 0 0" >> /etc/fstab
fi

echo "==> Caddy (proxy HTTPS)"
if ! command -v caddy >/dev/null; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y && apt-get install -y caddy
fi

echo "==> Usuário e código"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$DATA_DIR" --shell /usr/sbin/nologin "$APP_USER"
install -d -o "$APP_USER" -g "$APP_USER" -m 700 "$DATA_DIR"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" fetch --depth 1 origin "$BRANCH" && git -C "$APP_DIR" reset --hard "origin/$BRANCH"
else
  git clone --depth 1 -b "$BRANCH" "$REPO_URL" "$APP_DIR"
fi
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip -q
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q

echo "==> Configuração"
cat > /etc/sefaztaon.env <<ENV
MONITOR_HOST=127.0.0.1
MONITOR_PORT=8000
MONITOR_DATA_DIR=$DATA_DIR
CORS_ORIGINS=$CORS_ORIGINS
ENV
chmod 640 /etc/sefaztaon.env && chgrp "$APP_USER" /etc/sefaztaon.env

echo "==> Chave mestra do cofre do certificado (gerada uma vez, só root lê)"
install -d -m 700 /etc/sefaztaon
if [ ! -s /etc/sefaztaon/master.key ]; then
  (umask 077; "$APP_DIR/venv/bin/python" -c "import base64, os; print(base64.b64encode(os.urandom(32)).decode())" > /etc/sefaztaon/master.key)
fi
chmod 600 /etc/sefaztaon/master.key

install -m 644 "$APP_DIR/deploy/oracle/sefaztaon.service" /etc/systemd/system/sefaztaon.service
systemctl daemon-reload
systemctl enable --now sefaztaon
systemctl restart sefaztaon

echo "==> Domínio HTTPS gratuito (sslip.io)"
PUBLIC_IP=$(curl -fsS https://ifconfig.me || curl -fsS https://api.ipify.org)
HOST="$(echo "$PUBLIC_IP" | tr . -).sslip.io"
cat > /etc/caddy/Caddyfile <<CADDY
$HOST {
    encode gzip
    reverse_proxy 127.0.0.1:8000
}
CADDY

echo "==> Firewall da VM (as imagens Oracle bloqueiam 80/443 por padrão)"
for port in 80 443; do
  if ! iptables -C INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT 2>/dev/null; then
    reject_line=$(iptables -L INPUT --line-numbers -n | awk '/REJECT/ {print $1; exit}')
    if [ -n "$reject_line" ]; then
      iptables -I INPUT "$reject_line" -p tcp --dport "$port" -m state --state NEW -j ACCEPT
    else
      iptables -A INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT
    fi
  fi
done
netfilter-persistent save

systemctl enable caddy
systemctl restart caddy

echo
echo "Pronto. API: https://$HOST  (teste: curl https://$HOST/api/v1/health)"
echo "Lembre de liberar as portas 80 e 443 na Security List da VCN no console da Oracle."
