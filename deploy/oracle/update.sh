#!/usr/bin/env bash
# Atualiza o back-end na VM: sudo bash /opt/sefaztaon/deploy/oracle/update.sh
set -euo pipefail
git -C /opt/sefaztaon fetch --depth 1 origin main
git -C /opt/sefaztaon reset --hard origin/main
/opt/sefaztaon/venv/bin/pip install -r /opt/sefaztaon/requirements.txt -q

# Chave mestra do cofre (instalações antigas não tinham)
install -d -m 700 /etc/sefaztaon
if [ ! -s /etc/sefaztaon/master.key ]; then
  (umask 077; /opt/sefaztaon/venv/bin/python -c "import base64, os; print(base64.b64encode(os.urandom(32)).decode())" > /etc/sefaztaon/master.key)
fi
sed -i '/^CERT_SESSION_TTL=/d' /etc/sefaztaon.env

install -m 644 /opt/sefaztaon/deploy/oracle/sefaztaon.service /etc/systemd/system/sefaztaon.service
systemctl daemon-reload
systemctl restart sefaztaon
systemctl --no-pager status sefaztaon | head -5
