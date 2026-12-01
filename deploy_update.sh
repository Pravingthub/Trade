#!/usr/bin/env bash
# Pull the latest code from GitHub and restart. Run as root:  bash /home/vriddhi/vriddhi/deploy_update.sh
set -euo pipefail
sudo -u vriddhi bash -c "cd ~/vriddhi && git pull -q && .venv/bin/pip install -q -r requirements.txt"
systemctl restart vriddhi && sleep 3 && systemctl is-active vriddhi
