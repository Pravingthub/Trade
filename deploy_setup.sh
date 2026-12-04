#!/usr/bin/env bash
# One-time setup on a fresh Ubuntu 24.04 cloud server (Oracle Cloud Arm, DigitalOcean, any). Run:
#   curl -fsSL https://raw.githubusercontent.com/Pravingthub/Trade/main/deploy_setup.sh | sudo bash
set -euo pipefail
REPO="https://github.com/Pravingthub/Trade.git"

echo "== 1/7 system packages and the Indian time zone"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q && apt-get install -y -q python3-venv python3-pip python3-dev build-essential git curl
timedatectl set-timezone Asia/Kolkata

echo "== 2/7 1 GB swap (a small server would otherwise run out of memory during the 6-year download)"
if [ ! -f /swapfile ]; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap -q /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== 3/7 a normal user to run Vriddhi (never root)"
id vriddhi >/dev/null 2>&1 || useradd -m -s /bin/bash vriddhi

echo "== 4/7 the code"
sudo -u vriddhi bash -c "cd ~ && (git clone -q $REPO vriddhi || (cd vriddhi && git fetch -q && git reset -q --hard origin/main))"
sudo -u vriddhi bash -c "cd ~/vriddhi && python3 -m venv .venv && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -r requirements.txt"
sudo -u vriddhi bash -c "cd ~/vriddhi && if [ ! -f .env ]; then cp env.example .env; sed -i 's/^PRAVIN_DATA_PROVIDER=.*/PRAVIN_DATA_PROVIDER=kite/' .env; fi; chmod 600 .env"

echo "== 5/7 the service (starts now, restarts after crashes and reboots)"
cp /home/vriddhi/vriddhi/vriddhi.service /etc/systemd/system/vriddhi.service
systemctl daemon-reload && systemctl enable --now vriddhi

echo "== 6/7 private access with Tailscale (open the link it prints and approve this server)"
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
tailscale up --hostname vriddhi
tailscale serve --bg 8000

echo "== 7/7 firewall: nothing open to the internet except SSH (your Tailscale devices are let in)"
if [ -f /etc/iptables/rules.v4 ] || curl -fs -m 2 -H "Authorization: Bearer Oracle" http://169.254.169.254/opc/v2/instance/ >/dev/null; then
  echo "   Oracle Cloud: its own firewall already allows only SSH (ufw is not used on Oracle images)"
else
  apt-get install -y -q ufw && ufw allow OpenSSH >/dev/null && ufw allow in on tailscale0 >/dev/null && ufw --force enable >/dev/null
fi

IP=$(curl -4 -fsS https://api.ipify.org || curl -4 -fsS https://ifconfig.me || echo "see DigitalOcean")
URL="https://$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
echo
echo "=================================================================="
echo " Done. WRITE THESE TWO DOWN for the Zerodha developer page:"
echo
echo "   Server IP (Zerodha 'IP whitelist'):   $IP"
echo "   Redirect URL:                         $URL/kite/callback"
echo
echo " Your private desk:                       $URL"
echo " Next: put your keys in .env:  sudo nano /home/vriddhi/vriddhi/.env"
echo " then:                          sudo systemctl restart vriddhi"
echo "=================================================================="
