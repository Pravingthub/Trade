# Connecting Zerodha (Kite) to Vriddhi: everything, step by step

Vriddhi runs on one small cloud server. It reads your Zerodha data and **never places an order**.
Do the steps in this order: the server first, because the Zerodha app needs the server's IP address
and the server's web address.

Time: about 1 hour, once. Cost: the server is free (Oracle Cloud Always Free) + Kite Connect (₹500 a month).

---

## Step 0. Before you start (5 minutes)
- Your Zerodha account is active and you know your **Client ID** (like `AB1234`) and Kite password/TOTP.
- Telegram bot already works (@vriddhiiiibot), and you have the bot token and chat ID in a safe note.
- Your FRED key (create a fresh one at fred.stlouisfed.org → My Account → API Keys, since the old one was pasted in chat).
- A credit/debit card for Oracle's identity check (a small hold is placed and released; nothing is charged).
- Never paste any key into chat, GitHub or a screenshot. They go in one place only: the server's `.env` file.

## Step 1. Create the free Oracle server (20 minutes)
**1a. Sign up** at **oracle.com/cloud/free** → Start for free.
- Country: India. Account name: anything (e.g. `pravinvriddhi`).
- **Home Region: India West (Mumbai)** (or India South (Hyderabad)). **This cannot be changed later**, and free
  servers can only be made in it.
- Verify the card. Wait for the "account is ready" email, then sign in at cloud.oracle.com.

**1b. Upgrade to Pay As You Go (recommended, still free).** Oracle reclaims *free-only* servers that look idle
(Vriddhi is very light, so it would look idle). On a Pay As You Go account the same server stays free
within the Always Free limits and is not reclaimed for being idle.
- Menu ☰ → **Billing & Cost Management → Upgrade and Manage Payment** → Upgrade to Pay As You Go.
- Then set a safety alarm: ☰ → **Billing & Cost Management → Budgets → Create Budget**: amount **₹100**,
  alert at 1% to your email. If anything ever starts costing money you hear the same day.
- Skip this only if you are happy to re-create the server if Oracle reclaims it.

**1c. Create the server.** ☰ → **Compute → Instances → Create instance**.
- Name: `vriddhi`.
- Image: **Change image → Ubuntu → Canonical Ubuntu 24.04** (pick the plain one, not "Minimal").
- Shape: **Change shape → Ampere → VM.Standard.A1.Flex**, **1 OCPU, 6 GB memory**. (Free; Vriddhi needs far less.)
- Networking: leave the defaults (a new network with a public IP). Make sure **Assign a public IPv4 address** is on.
- SSH keys: **Generate a key pair for me → Save private key**. Keep that file safe: it is the only way in.
- Boot volume: leave default (about 47–50 GB, free).
- Press **Create**. If it says **"Out of capacity"**, change the availability domain (AD-1/2/3) in the
  Placement section and try again, or try again a few hours later. This is common on free accounts; Pay As You Go
  accounts get capacity much more easily.
- When it shows **Running**, copy the **Public IP address** from the instance page.

**1d. Connect to it from your Mac.** Open **Terminal** and run (use your downloaded key's real file name and your IP):
```
mkdir -p ~/.ssh && mv ~/Downloads/ssh-key-*.key ~/.ssh/vriddhi.key && chmod 400 ~/.ssh/vriddhi.key
ssh -i ~/.ssh/vriddhi.key ubuntu@<PUBLIC IP>
```
Type `yes` the first time. You now see `ubuntu@vriddhi:~$`: you are on the server.

## Step 2. Tailscale: the private lock on your desk (10 minutes)
Tailscale makes the desk reachable only from your own phone and laptop. Nothing is open to the internet.
1. Sign up free at **tailscale.com** (sign in with Google is fine).
2. Install the **Tailscale app** on your phone (and Mac), sign in with the same account, switch it **on**.
3. In the Tailscale admin page (login.tailscale.com/admin) → **DNS**:
   turn on **MagicDNS**, then lower down turn on **HTTPS Certificates**.

## Step 3. Install Vriddhi on the server (10 minutes)
1. In the Mac Terminal (connected as in 1d), paste this one line and press Enter:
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
1. In the Mac Terminal, connected to the server (`ssh -i ~/.ssh/vriddhi.key ubuntu@<PUBLIC IP>`), type:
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
Connect from the Mac Terminal (`ssh -i ~/.ssh/vriddhi.key ubuntu@<PUBLIC IP>`), then: `sudo bash /home/vriddhi/vriddhi/deploy_update.sh`
(Your `.env`, Zerodha token, data and results are never in GitHub, so updating never touches them.)

## If something looks wrong
- Desk not opening: is Tailscale **on** on the phone? Then on the server: `sudo systemctl status vriddhi`
- What happened recently: `sudo journalctl -u vriddhi -n 100`
- Zerodha says "Invalid redirect URL": the app's Redirect URL must be exactly `<desk address>/kite/callback`.
- Zerodha says the IP is not allowed: the whitelist IP must be the Server IP from Step 3.
- Setup stuck after a restart: open Setup and press **Run setup again**.
- Oracle stopped the server: Compute → Instances → vriddhi → **Start**. Never **Terminate** it: that deletes it,
  and the IP Zerodha knows would change.
- Lost the SSH key: in Oracle, open the instance → **Console connection** (or Cloud Shell) to get in and add a new key.
