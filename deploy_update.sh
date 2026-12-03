#!/usr/bin/env bash
# Get the latest code from GitHub and restart. Run as root:  bash /home/vriddhi/vriddhi/deploy_update.sh
# Your .env, token, data/ and results/ are not in GitHub, so they are never touched.
set -euo pipefail
sudo -u vriddhi bash -c "cd ~/vriddhi && git fetch -q && git reset -q --hard origin/main && .venv/bin/pip install -q -r requirements.txt"
cp /home/vriddhi/vriddhi/vriddhi.service /etc/systemd/system/vriddhi.service && systemctl daemon-reload
systemctl restart vriddhi && sleep 3 && systemctl is-active vriddhi
