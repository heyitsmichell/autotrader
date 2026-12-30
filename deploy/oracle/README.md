# Running the trader on Oracle Cloud (Always Free, Ampere A1)

The bot runs 24/7 on your Oracle server, so your PC can be off. You see the dashboard through an
encrypted SSH tunnel. Nothing on the server is open to the internet except SSH (key login only):
Oracle's network rules and the server's own firewall both allow port 22 only. Keep it that way,
because the dashboard has no login.

> **Never run the bot on the PC and the server at the same time.** Both would trade the same
> Webull account.

**Server:** Ubuntu 24.04 (ARM), user `ubuntu`, 1 OCPU / 6 GB. The public IP is shown under
Compute → Instances in the Oracle console. Below it is written `PUBLIC_IP`.

**SSH key:** `%USERPROFILE%\.ssh\oracle_trader.key` (a copy of the `.key` file Oracle gave you).
Keep the original somewhere safe: without it you cannot log in.

---

## Moving the bot to the server

Already done once: the code was copied, `deploy/oracle/server_setup.sh` installed Python and the
bot's packages, and the background service is registered (not started).

1. **Stop the bot on the PC:** run `Stop_Trader.bat`, and leave it stopped from now on.
2. **Copy the database and settings** from the trader folder on the PC:

   ```powershell
   cd C:\Users\User\Downloads\Trader
   powershell -ExecutionPolicy Bypass -File deploy\oracle\push_to_server.ps1 -Server ubuntu@PUBLIC_IP
   ```

   It refuses to run while the bot is still running on the PC, or if the server already has a
   database.
3. **Log in to the server and to Webull, then start the bot:**

   ```powershell
   ssh -i $env:USERPROFILE\.ssh\oracle_trader.key ubuntu@PUBLIC_IP
   ```

   ```bash
   cd ~/trader
   ./auth.sh                            # approve the request in the Webull app
   systemctl --user start ai-trader
   systemctl --user status ai-trader    # should say "active (running)"
   tail -f logs/app.log                 # Ctrl+C to stop watching
   ```

   You can now close the window and turn the PC off.

## Opening the dashboard

**From the PC:** open a tunnel and leave the window open while you use the dashboard:

```powershell
ssh -i $env:USERPROFILE\.ssh\oracle_trader.key -N -L 8000:127.0.0.1:8000 ubuntu@PUBLIC_IP
```

Then browse to <http://127.0.0.1:8000>.

**From the iPhone:** install **Termius** (the free tier is enough).
1. Keychain → **Import** the `oracle_trader.key` file (AirDrop or iCloud it to the phone).
2. Hosts → add `PUBLIC_IP`, username `ubuntu`, key `oracle_trader.key`.
3. **Port Forwarding → Local:** local port `8000`, destination `127.0.0.1`, destination port `8000`.
4. Start the forward and open <http://127.0.0.1:8000> in Safari.

iOS pauses the tunnel when Termius has been in the background for a while. Reopen Termius to
reconnect.

---

## Everyday tasks

On the server (`ssh -i $env:USERPROFILE\.ssh\oracle_trader.key ubuntu@PUBLIC_IP`, then `cd ~/trader`):

| Task | Command |
|---|---|
| Is it running? | `systemctl --user status ai-trader` |
| Live log | `tail -f logs/app.log` |
| Stop / start / restart | `systemctl --user stop ai-trader` (or `start`, `restart`) |
| Renew the Webull login (about every 15 days; the bot alerts you first) | `./auth.sh`, then `systemctl --user restart ai-trader` |
| Back up the database | `sqlite3 data/trader.db ".backup data/backup.db"`, then on the PC: `scp -i $env:USERPROFILE\.ssh\oracle_trader.key ubuntu@PUBLIC_IP:trader/data/backup.db .` |
| Memory and disk | `free -h` and `df -h /` |
| Limit old signals | `SIGNALS_KEEP_DAYS=14` in `.env`, then restart (0 = keep all; the nightly job does the clean-up) |

`-CodeOnly` first writes and checks a full copy of the server database (about 7 GB for the paper bot) and keeps the
10 newest. If `df -h /` shows less than that free, delete old `data/trader.backup-*.db` files first, or the update stops.

**Sending code changes from the PC.** Build the dashboard first if you changed it
(`cd web; npm run build`), then:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\oracle\push_to_server.ps1 -Server ubuntu@PUBLIC_IP -CodeOnly
```

`-CodeOnly` never touches the server's database, `.env` or Webull login. It restarts the bot if
the bot was running.

**Changing settings.** Edit `~/trader/.env` on the server (`nano .env`), then restart the bot.
The `.env` on the PC is no longer the live copy.

**Keep on the PC:** dashboard builds (`npm run build`). Backtests also run fine on the PC.

---

## Live instance

A second, light copy of the bot for the real-money Webull account, next to the paper bot on the same
server: folder `~/trader-live`, service `ai-trader-live`, port 8001, no PyTorch. It runs only the
Momentum strategy (SWING_ENABLED=false). It never receives this PC's `.env`, data or Webull login.

> **Auto trading.** On a live account strategies place no orders unless `ALLOW_LIVE_AUTO_TRADING=true`
> (otherwise the bot raises one error alert a day and stays idle). `live.env.example` ships with it (and
> `SLEEVE_FRACTIONAL`) set to `false`; you set both to `true` after the fractional check passes, and then
> the first rebalance trades **by itself**, without asking you first. Set `SLEEVE_FRACTIONAL=true`
> **before** `ALLOW_LIVE_AUTO_TRADING=true` (or press "Rebalance now" after switching): with fractional off
> most names above $100 get 0 shares and the month closes quietly with the cash idle.
>
> **Multi-currency account (Webull SG).** The bot trades with the USD balance only: keep USD cash in
> the account for trading. Your own positions and orders (for example an option you bought in the
> Webull app) are left alone and excluded from the strategy: with SWING_ENABLED=false the bot never
> adopts, exits, stops, cancels or flattens anything it did not create (also not on "Flatten all").
> USD cash moves from your personal trades or currency conversions are detected as external flows
> (an alert fires; they are not counted as strategy P&L). Keep separate personal trading small, or tell
> the bot (rebase) if alerts fire.
>
> **23/5 trading.** From Sun 2026-12-06 9 p.m. ET the US exchanges move to 23/5 trading. Fractional
> (dollar-amount) orders stay regular-session only (9:30-16:00 ET), which is when this strategy trades.

1. **Webull:** open a cash account, deposit $1,000, accept the fractional-trading terms if asked, apply
   for OpenAPI on PROD and create a PROD App Key/Secret (IP allowlist 168.107.87.233 if asked). Never
   paste keys into chat or git.
   - Sign the **fractional-share agreement in the Webull mobile app**; the API rejects fractional orders
     otherwise.
   - No OpenAPI market-data subscription is needed: without it the broker answers 403
     MARKET_DATA_NOT_SUBSCRIBED and the bot prices from Yahoo (`SLEEVE_PRICE_FALLBACK_YAHOO=true`).
   - Fees: $0 commission via the API, SEC fee about 0.00206% on sells, CAT 0.0003% on buys and sells,
     FINRA TAF currently $0.
2. **PC:** `cd web; npm run build` (the dashboard is built on the PC), then **commit** your changes first:
   `-CodeOnly` only packs `git ls-files`, so untracked files are not uploaded.
3. **Push the code only:**
   ```powershell
   powershell -ExecutionPolicy Bypass -File deploy\oracle\push_to_server.ps1 -Server ubuntu@PUBLIC_IP -CodeOnly -RemoteDir trader-live -Service ai-trader-live
   ```
   "Not set up yet" is expected the first time. A non-default `-RemoteDir` only accepts `-CodeOnly`.
4. **On the server:** `ssh ...`, then
   `cd ~/trader-live && SERVICE_NAME=ai-trader-live WITH_ML=0 bash deploy/oracle/server_setup.sh`
5. **Settings:** `cd ~/trader-live && cp deploy/oracle/live.env.example .env && chmod 600 .env && nano .env`.
   Fill in the keys and a NEW `ALERT_NTFY_TOPIC` (not the paper bot's); leave `WEBULL_ACCOUNT_ID` empty for now.
6. **Webull login:** `cd ~/trader-live && ./auth.sh` and approve the request in the Webull app.
7. **Fractional check** (service stopped, a trading day around 10:30 ET, regular session open):
   `.venv/bin/python scripts/live_fractional_check.py --symbol AAPL --amount 10` is a dry run. Then add
   `--send`, type the two confirmations it asks for (a real $10 buy and the sell back), and copy the
   "Recommended .env" lines (including `WEBULL_ACCOUNT_ID`) into `.env`. If an order is rejected, stop and
   send the output for review. The script refuses more than $20. Only when the check passes, set
   `ALLOW_LIVE_AUTO_TRADING=true` and `SLEEVE_FRACTIONAL=true` in `.env`.
8. **Start:** `systemctl --user start ai-trader-live && systemctl --user status ai-trader-live && tail -f logs/app.log`.
   Memory check: `free -h; ps -o pid,rss,cmd -u ubuntu | grep -E "trader|webull"`.
9. **Dashboard:** `sudo tailscale serve status`, then
   `sudo tailscale serve --bg --https=8443 http://127.0.0.1:8001` and open
   https://trader.tailfb89fa.ts.net:8443 (or `ssh -L 8001:127.0.0.1:8001 ...`). The red LIVE banner must show.
10. **First rebalance:** the first rebalance happens on the first check after 10:00 ET on a trading day once the service
    starts with trading allowed (`last_rebalance` is empty, so it is due); after that, on the first trading
    day of each month after 10:00 ET. The bot sends "LIVE Momentum: rebalancing now
    (...)" and trades automatically. Watch the order table on the Strategies tab and the Webull app.
11. **Later:** push code updates with the step 3 command; run `./auth.sh` about every 15 days and restart the
    service; in an emergency turn on the kill switch, then sell in the Webull app (the kill switch does not sell
    Momentum shares); after a deposit or withdrawal do a rebase dry run, then apply it. A withdrawal shows as a drawdown and can
    pause the strategy: after withdrawing, run the rebase (`POST /api/sleeves/rebase` dry run, then apply).

---

## Staying inside the free limits

- Keep all Ampere A1 instances together at **2 OCPUs and 12 GB or less** (this one is 1 / 6).
- Storage: **200 GB total** (boot and block volumes) and **5 volume backups** at most. Leave the
  boot volume without a backup policy.
- Create nothing in other regions, and no other instance shapes (only A1 within the limit and
  up to two VM.Standard.E2.1.Micro are free).
- Budget alert: Billing & Cost Management → Budgets, $1 a month, alert at 1% actual spend.
- Check Billing & Cost Management → Cost Analysis now and then: it should say $0.00.

## Moving back to the PC

1. Server: `systemctl --user stop ai-trader && systemctl --user disable ai-trader`
2. PC: `scp -i $env:USERPROFILE\.ssh\oracle_trader.key -r ubuntu@PUBLIC_IP:trader/data .\data_from_server`,
   then replace `data\` with it (keep a copy of the old one).
3. Start the bot on the PC as before.
