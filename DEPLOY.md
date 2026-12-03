# Connecting Zerodha (Kite) to Vriddhi: everything, step by step

Vriddhi runs on one small cloud server. It reads your Zerodha data and **never places an order**.
Do the steps in this order: the server first, because the Zerodha app needs the server's IP address
and the server's web address.

Time: about 1 hour, once. Cost: the server is free for 12 months (Azure free account) + Kite Connect (₹500 a month).
If Azure does not accept you, use DigitalOcean ($6 a month): see "Plan B" at the end of Step 1.

---

## Step 0. Before you start (5 minutes)
- Your Zerodha account is active and you know your **Client ID** (like `AB1234`) and Kite password/TOTP.
- Telegram bot already works (@vriddhiiiibot), and you have the bot token and chat ID in a safe note.
- Your FRED key (create a fresh one at fred.stlouisfed.org → My Account → API Keys, since the old one was pasted in chat).
- A credit or debit card (not prepaid) for Azure's identity check. It is not charged for the free server.
- Never paste any key into chat, GitHub or a screenshot. They go in one place only: the server's `.env` file.

## Step 1. Create the free Azure server (20 minutes)
**1a. Sign up** at **azure.microsoft.com/free** → Start free. Sign in with your GitHub account (or a Microsoft
account), then phone check and card check. Country: India.

**1b. Safety alarm first.** In portal.azure.com search **Cost Management → Budgets → Add**: amount **₹100**,
alert at 1% to your email. If anything ever costs money you hear the same day.

**1c. Create the server.** Search **Virtual machines → Create → Azure virtual machine**.
- Resource group: Create new → `vriddhi`. Virtual machine name: `vriddhi`.
- Region: **(Asia Pacific) Central India**. Availability options: No infrastructure redundancy required.
- Security type: Standard. Image: **Ubuntu Server 24.04 LTS - x64 Gen2**.
- Size: **See all sizes** → pick **B2ats_v2** (or **B1s**). Both are marked *Free services eligible*.
  Pick one that says that; nothing else.
- Authentication: **SSH public key**. Username: `azureuser`. Key pair name: `vriddhi`.
- Inbound ports: **SSH (22)** only.
- **Disks** tab: OS disk size **64 GiB (P6)**, type **Premium SSD**. (The free account covers two 64 GB P6 disks;
  the default 30 GB size is not in the free list.)
- **Networking** tab: keep the new virtual network and the new public IP. Tick "Delete public IP and NIC when VM is deleted".
- **Management** tab: Auto-shutdown **off**.
- **Review + create → Create**. It asks you to **Download private key**: do it (`vriddhi.pem`). It is the only way in.
- When it shows **Running**, copy the **Public IP address**. Then click the IP → Configuration →
  make sure the assignment is **Static** (Zerodha's whitelist needs an address that never changes).

**1d. Connect from your Mac.** Open **Terminal** and run (with your IP):
```
mkdir -p ~/.ssh && mv ~/Downloads/vriddhi.pem ~/.ssh/vriddhi.pem && chmod 400 ~/.ssh/vriddhi.pem
ssh -i ~/.ssh/vriddhi.pem azureuser@<PUBLIC IP>
```
Type `yes` the first time. You now see `azureuser@vriddhi:~$`: you are on the server.

**After 30 days** Azure asks you to move to *pay as you go* to keep the free services for the rest of the 12 months.
Do it: the free server stays free; the ₹100 alarm tells you if anything is not.

**Plan B: DigitalOcean ($6 a month)** if Azure rejects the sign-up: digitalocean.com → Create → Droplets →
Bangalore → Ubuntu 24.04 → Basic, $6 (1 GB) → Password → Create. Use its **Console** button instead of 1d
(you are root there, so `sudo` is not needed but does no harm).

## Step 2. Tailscale: the private lock on your desk (10 minutes)
Tailscale makes the desk reachable only from your own phone and laptop. Nothing is open to the internet.
1. Sign up free at **tailscale.com** (sign in with Google is fine).
2. Install the **Tailscale app** on your phone (and Mac), sign in with the same account, switch it **on**.
3. In the Tailscale admin page (login.tailscale.com/admin) → **DNS**:
   turn on **MagicDNS**, then lower down turn on **HTTPS Certificates**.

## Step 3. Install Vriddhi on the server (10 minutes)
1. In the Mac Terminal (connected as in 1d, or the DigitalOcean Console), paste this one line and press Enter:
   ```
   curl -fsSL https://raw.githubusercontent.com/Pravingthub/Trade/main/deploy_setup.sh | sudo bash
   ```
2. It stops once and prints a **Tailscale link**. Open that link on your Mac and approve the server.
   The script then continues by itself.
3. At the end it prints a box. **Write down both lines**:
   - `Server IP (Zerodha 'IP whitelist')`: this should be the same Public IP as in 1c
   - `Redirect URL`, like `https://vriddhi.tail1234.ts.net/kite/callback`
4. Check: on your phone (Tailscale on), open `https://vriddhi.<your-tailnet>.ts.net`. You should see the desk
   playing a **demo day** (REPLAY). That proves the server, Tailscale and the desk work.

## Step 4. Create the Kite Connect app (15 minutes)
1. Go to **developers.kite.trade** → Sign up (this is a separate developer account; use your own email/phone).
2. Profile: fill in **IP whitelist** → primary IP = the **Server IP** from Step 3. (Zerodha asks for it;
   Vriddhi never places orders, but the field is required. It can only be changed once a week, so check it twice.)
3. Add credits / subscribe to the **Connect** plan (₹500 a month). The free "Personal" plan has **no live
   prices and no history**, so it does not work for Vriddhi.
4. **Create new app** → type **Connect**:
   - App name: `Vriddhi`
   - Zerodha Client ID: your Client ID (`AB1234`)
   - Redirect URL: the **Redirect URL** from Step 3 (`https://vriddhi.<your-tailnet>.ts.net/kite/callback`)
   - Postback URL: leave **empty**
   - Description: `Personal read-only market analysis. No order placement.`
5. Save. Open the app: you now see the **API key** and **API secret** (press "Show"). Do not copy them anywhere
   except the next step.

## Step 5. Put the keys on the server (5 minutes)
1. In the Mac Terminal, connected to the server (`ssh -i ~/.ssh/vriddhi.pem azureuser@<PUBLIC IP>`), type:
   ```
   sudo nano /home/vriddhi/vriddhi/.env
   ```
2. Fill in, after the `=` signs (no spaces, no quotes):
   ```
   PRAVIN_DATA_PROVIDER=kite
   KITE_API_KEY=...          (from Step 4)
   KITE_API_SECRET=...       (from Step 4)
   KITE_CLIENT_ID=AB1234     (your Client ID)
   TELEGRAM_BOT_TOKEN=...
   TELEGRAM_CHAT_ID=...
   FRED_API_KEY=...
   VRIDDHI_PASSWORD=...      (choose a long password: the second lock on the desk)
   VRIDDHI_URL=https://vriddhi.<your-tailnet>.ts.net
   ```
3. Save: **Ctrl+O**, Enter, **Ctrl+X**. Then restart:
   ```
   sudo systemctl restart vriddhi
   ```

## Step 6. First Zerodha login → automatic first-day setup (30 minutes, hands-off)
1. On your phone (Tailscale on), open `https://vriddhi.<your-tailnet>.ts.net/kite/login`.
2. Enter your desk password, then Zerodha's login page opens: log in with your Kite ID, password and TOTP,
   and **Authorize** the Vriddhi app (first time only).
3. You land on "✅ Logged in to Zerodha for today". It starts the **first-day setup** by itself.
   Tap **Watch the Setup page**. It refreshes every 5 seconds and runs 9 checks:
   | Step | What it does | Good result |
   |---|---|---|
   | Zerodha login | token works and is your Client ID | ✅ |
   | Instruments | NIFTY 50, NIFTY BANK, India VIX, futures, 15 heavyweights, today's lot sizes | ✅ |
   | History | 6 years of daily and 5-minute candles (the slow part, 15–25 min) | ✅ |
   | Data checks | 5-minute candles rebuild the daily candles | ✅ |
   | Levels to compare | today's TC / Pivot / BC / R1 / S1 | 👀 you check them once (Step 7) |
   | Option chain | biggest call and put OI strikes, PCR | 👀 (outside market hours it may say ⚠️) |
   | Backtests | the CPR setups on real history, after costs | ✅ or ⚠️ (⚠️ "no setup passed" is a real result) |
   | NSE files | FII positioning, F&O ban list | ✅ or ⚠️ (NSE sometimes blocks servers; not needed) |
   | Summary desk | rebuilds the summary page with real data | ✅ |
4. Telegram sends the whole result when it finishes.
   Any ❌ row says why. Fix it and press **Run setup again** on the Setup page.

## Step 7. Check Vriddhi against Kite once (10 minutes)
1. On Kite, open the **NIFTY 50** chart, timeframe **Day**, add the indicator **Pivot Points** (Standard/Floor).
   The P, R1, S1 values must match the Setup page's Pivot, R1, S1 (to within a point). TC and BC are
   Vriddhi's CPR lines; Kite does not show them.
2. Do the same for **NIFTY BANK**.
3. During market hours, open Kite's **Option chain** for NIFTY: the strikes with the highest call and put OI
   should match the desk's Derivatives panel.
4. If anything does not match, tell me the two numbers. Do not trade on it until it matches.

## Step 8. Turn off the GitHub schedule (1 minute)
The server now runs every job at the exact minute. On GitHub: **Trade → Actions → desk → ⋯ → Disable workflow**.
Otherwise some Telegram messages would arrive twice. (Keep `ci`; it only runs the tests.)

## Step 9. Every trading morning from now on
- **08:15** Telegram: "🔑 Log in to Zerodha for today" (only if not logged in). Tap it → desk password
  (remembered for 30 days) → Zerodha login → done. Zerodha's login expires every morning around 6 AM;
  that is Zerodha's rule, so this one tap is daily.
- **08:50** the morning plan on Telegram and the Summary page.
- **09:10** the live desk switches from demo to **LIVE**: prices every second, stance, alerts with
  I took it / Skipped buttons, drivers (HDFC Bank for BANKNIFTY etc.), order flow, OI.
- **15:35** close, **15:45** review, **18:30** stock shortlist, **19:00** evening data.

## Updating after new files are uploaded to GitHub
Connect from the Mac Terminal (`ssh -i ~/.ssh/vriddhi.pem azureuser@<PUBLIC IP>`), then: `sudo bash /home/vriddhi/vriddhi/deploy_update.sh`
(Your `.env`, Zerodha token, data and results are never in GitHub, so updating never touches them.)

## If something looks wrong
- Desk not opening: is Tailscale **on** on the phone? Then on the server: `sudo systemctl status vriddhi`
- What happened recently: `sudo journalctl -u vriddhi -n 100`
- Zerodha says "Invalid redirect URL": the app's Redirect URL must be exactly `<desk address>/kite/callback`.
- Zerodha says the IP is not allowed: the whitelist IP must be the Server IP from Step 3.
- Setup stuck after a restart: open Setup and press **Run setup again**.
- The server stopped: Azure portal → Virtual machines → vriddhi → **Start**. Never **Delete** it: the IP Zerodha
  knows would change.
- Lost the key: Azure portal → vriddhi → **Reset password** (choose "Reset SSH public key") to add a new one.
