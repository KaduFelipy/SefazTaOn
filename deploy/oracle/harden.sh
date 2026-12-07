#!/usr/bin/env bash
# Endurecimento da VM (idempotente): sudo bash /opt/sefaztaon/deploy/oracle/harden.sh
#
# - Atualiza o sistema e liga atualizações de segurança automáticas (com reboot às 04:00 se preciso)
# - SSH só com chave, só o usuário "ubuntu", sem root, sem túneis/X11, poucas tentativas
# - fail2ban bane IPs que erram o SSH repetidamente
# - Desliga serviços de rede desnecessários (rpcbind) e ajusta sysctl de rede/kernel
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Rode com sudo."; exit 1; }
SSH_USER="${SSH_USER:-ubuntu}"
export DEBIAN_FRONTEND=noninteractive

echo "==> Atualizações"
apt-get update -y
apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade
apt-get install -y fail2ban unattended-upgrades
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
EOF
cat > /etc/apt/apt.conf.d/52sefaztaon-reboot <<'EOF'
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:00";
Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";
EOF
systemctl enable --now unattended-upgrades

echo "==> SSH"
# Arquivos em sshd_config.d são lidos em ordem e o primeiro valor vence: 10- ganha do 50-cloud-init.
cat > /etc/ssh/sshd_config.d/10-sefaztaon.conf <<EOF
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AuthenticationMethods publickey
AllowUsers $SSH_USER
MaxAuthTries 3
LoginGraceTime 20
MaxStartups 10:30:60
X11Forwarding no
AllowTcpForwarding no
AllowAgentForwarding no
PermitTunnel no
ClientAliveInterval 300
ClientAliveCountMax 2
EOF
sshd -t
systemctl reload ssh

echo "==> fail2ban"
cat > /etc/fail2ban/jail.d/sefaztaon.local <<'EOF'
[DEFAULT]
backend = systemd
banaction = iptables-multiport
bantime = 1h
findtime = 10m
maxretry = 4

[sshd]
enabled = true

[recidive]
enabled = true
backend = auto
logpath = /var/log/fail2ban.log
bantime = 1w
findtime = 1d
maxretry = 3
EOF
systemctl enable fail2ban
systemctl restart fail2ban

echo "==> Serviços desnecessários"
for unit in rpcbind.socket rpcbind.service; do
  systemctl disable --now "$unit" 2>/dev/null || true
done

echo "==> sysctl"
cat > /etc/sysctl.d/90-sefaztaon.conf <<'EOF'
net.ipv4.tcp_syncookies = 1
net.ipv4.conf.all.rp_filter = 1
net.ipv4.conf.default.rp_filter = 1
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv6.conf.all.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv4.conf.all.log_martians = 1
kernel.kptr_restrict = 2
kernel.dmesg_restrict = 1
kernel.unprivileged_bpf_disabled = 1
fs.suid_dumpable = 0
EOF
sysctl --system >/dev/null

echo
echo "Pronto. Teste um NOVO login SSH antes de fechar a sessão atual."
[ -f /var/run/reboot-required ] && echo "Reinicie para aplicar o kernel novo: sudo reboot" || true
