# Running Vriddhi on a cloud server

One small always-on Linux server runs everything: the live desk (updates every second),
Telegram alerts, the Zerodha login from your phone, and every scheduled job at the exact minute.
No Mac, no GitHub scheduler, no cron-job.org. It never places orders.

## What you need
* A cloud server: **Ubuntu 24.04, 1 CPU, 1–2 GB RAM, in India** (Bangalore or Mumbai region).
  Avoid AWS for this: NSE blocks many AWS addresses, which would stop the FII and ban-list downloads.
  DigitalOcean (Bangalore) is a good fit; check the current price of its smallest plan on their site.
* A free **Tailscale** account (tailscale.com) and the Tailscale app on your phone and laptop.
  Only your own devices can reach the desk; nothing is exposed to the internet.

## Setup (about 30 minutes, once)
1. Create the server (Ubuntu 24.04, Bangalore). Note its IP address and root password or SSH key.
2. Open its web console (or `ssh root@<ip>`) and run:
   `curl -fsSL https://raw.githubusercontent.com/Pravingthub/Trade/main/deploy_setup.sh -o setup.sh && bash setup.sh`
   It prints a Tailscale login link: open it and approve the server.
3. Put your keys in the private settings file: `nano /home/vriddhi/vriddhi/.env`
   (KITE_API_KEY, KITE_API_SECRET, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, FRED_API_KEY,
   VRIDDHI_PASSWORD, VRIDDHI_URL). Save, then `systemctl restart vriddhi`.
4. On your phone, open the address the setup printed (like `https://vriddhi.<your-tailnet>.ts.net`).
5. In the Kite Connect app settings, set the **Redirect URL** to `<that address>/kite/callback`.
6. Turn off the GitHub `desk` workflow (Actions → desk → ⋯ → Disable): the server now does its jobs,
   and running both would send some Telegram messages twice.

## Every morning
At 08:15 Telegram sends a login link if you are not logged in. Tap it, log in to Zerodha, done.
From 09:10 the desk is live. Before Zerodha exists, `python pravin_server.py --replay` shows a demo day at speed.

## Updating after new files are uploaded to GitHub
`bash /home/vriddhi/vriddhi/deploy_update.sh`

## If something looks wrong
`systemctl status vriddhi` (is it running?) and `journalctl -u vriddhi -n 100` (recent log).
