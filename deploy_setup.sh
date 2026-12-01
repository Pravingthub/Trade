#!/usr/bin/env bash
# One-time setup on a fresh Ubuntu 24.04 cloud server. Run as root:  bash setup.sh
set -euo pipefail
REPO="https://github.com/Pravingthub/Trade.git"

echo "== 1/6 system packages"
apt-get update -q && apt-get install -y -q python3-venv python3-pip git curl
timedatectl set-timezone Asia/Kolkata

echo "== 2/6 a normal user to run Vriddhi (never root)"
id vriddhi >/dev/null 2>&1 || useradd -m -s /bin/bash vriddhi

echo "== 3/6 the code"
sudo -u vriddhi bash -c "cd ~ && (git clone -q $REPO vriddhi || (cd vriddhi && git pull -q))"
sudo -u vriddhi bash -c "cd ~/vriddhi && python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt"
sudo -u vriddhi bash -c "cd ~/vriddhi && [ -f .env ] || cp env.example .env && chmod 600 .env"

echo "== 4/6 the service (starts now, restarts after crashes and reboots)"
cp /home/vriddhi/vriddhi/vriddhi.service /etc/systemd/system/vriddhi.service
systemctl daemon-reload && systemctl enable --now vriddhi

echo "== 5/6 private access with Tailscale"
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
tailscale up --hostname vriddhi
tailscale serve --bg 8000

echo "== 6/6 firewall: nothing open to the internet except SSH"
ufw allow OpenSSH >/dev/null && ufw --force enable >/dev/null

echo
echo "Done. Next: put your keys in /home/vriddhi/vriddhi/.env, then: systemctl restart vriddhi"
echo "Your private desk address:"; tailscale serve status | head -3
