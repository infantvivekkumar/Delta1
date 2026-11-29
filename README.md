# Delta Telegram Copier
Send full futures signals in your Telegram chat; the bot places the orders on Delta Exchange for the master and any slave accounts (scaled by multiplier).

    pip install -r requirements.txt
    cp .env.example .env   # fill in values, keep DRY_RUN=true first
    python delta_tg_copier.py

## Open a trade
    LONG  BTCUSD MARKET qty=10 lev=10x sl=60000 tp=70000
    SHORT ETHUSD LIMIT entry=3000 qty=5 lev=5x sl=3100 tp=2800

| Field | Notes |
|---|---|
| `LONG` / `SHORT` | direction (`BUY` / `SELL` also accepted) |
| symbol | e.g. `BTCUSD`, `ETHUSD` |
| `MARKET` / `LIMIT` | if omitted: LIMIT when `entry=` is given, otherwise MARKET |
| `entry=` | required for LIMIT, not allowed for MARKET (alias: `@3000`) |
| `qty=` | whole number of contracts (multiplied per account) |
| `lev=` | e.g. `10x` (bare `10x` also works) |
| `sl=` / `tp=` | attached as bracket stop-loss / take-profit |

The old format `BUY BTCUSD 1` still works (market order, no SL/TP).
SL/TP direction is validated (LONG: SL below / TP above entry; SHORT: the reverse).

## Close / manage
    CLOSE BTCUSD          full close (reduce-only market order)
    CLOSE BTCUSD qty=5    partial close (scaled by account multiplier)
    CLOSE BTCUSD 50%      percentage of the current position
    CLOSE ALL             close every open position
    CANCEL BTCUSD         cancel open orders for the pair
    POSITIONS             list open positions per account

Bot commands: `/start`, `/help`, `/reload` (refresh contract list).

## Safety
- Only `ALLOWED_CHAT_ID` can control the bot.
- `MAX_QTY` and `MAX_LEVERAGE` cap what a single signal may request.
- Start with `DRY_RUN=true`, then test with tiny size (or Delta testnet via `DELTA_BASE_URL`) before going live.
- Restrict API keys to trade permission only (no withdrawal) and whitelist your server IP.
- Never commit `.env`.
