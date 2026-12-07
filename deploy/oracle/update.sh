#!/usr/bin/env bash
# Atualiza o back-end na VM: sudo bash /opt/sefaztaon/deploy/oracle/update.sh
set -euo pipefail
git -C /opt/sefaztaon fetch --depth 1 origin main
git -C /opt/sefaztaon reset --hard origin/main
/opt/sefaztaon/venv/bin/pip install -r /opt/sefaztaon/requirements.txt -q
systemctl restart sefaztaon
systemctl --no-pager status sefaztaon | head -5
