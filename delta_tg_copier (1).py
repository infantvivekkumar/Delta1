import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
# httpx logs full request URLs (which include the bot token) at INFO level
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("delta_copier")

# Load .env from the script directory (supports lines with or without `export`)
load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")


# Enough threads so every account is traded in parallel (default pool is only a few threads)
EXECUTOR = ThreadPoolExecutor(max_workers=64)


async def run_blocking(func, *args):
    """Run a blocking function in a thread (works on Python 3.7+, unlike asyncio.to_thread)."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(EXECUTOR, lambda: func(*args))


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip().strip("'\"")
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def optional_env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip().strip("'\"")


# Use https://api.india.delta.exchange for India accounts,
# https://api.delta.exchange for global accounts.
BASE_URL = optional_env("DELTA_BASE_URL", "https://api.india.delta.exchange").rstrip("/")
DRY_RUN = optional_env("DRY_RUN", "false").lower() in ("1", "true", "yes")
MAX_QTY = int(optional_env("MAX_QTY", "100"))  # safety cap on base contracts per signal
MAX_LEVERAGE = int(optional_env("MAX_LEVERAGE", "50"))  # safety cap on leverage per signal

BOT_TOKEN = require_env("TELEGRAM_BOT_TOKEN")
# One or more chat IDs, comma separated (e.g. -1001234567890,123456789)
ALLOWED_CHAT_IDS = {int(x) for x in require_env("ALLOWED_CHAT_ID").replace(";", ",").split(",") if x.strip()}

ACCOUNTS: List[dict] = [
    {
        "name": optional_env("MASTER_NAME", "MASTER"),
        "key": require_env("MASTER_KEY"),
        "secret": require_env("MASTER_SECRET"),
        "multiplier": float(optional_env("MASTER_MULTIPLIER", "1")),
    }
]
# Optional slave accounts: SLAVE1_KEY / SLAVE1_SECRET / SLAVE1_MULTIPLIER, SLAVE2_...
for i in range(1, 51):  # SLAVE1 ... SLAVE50 (gaps are fine)
    k, s = optional_env(f"SLAVE{i}_KEY"), optional_env(f"SLAVE{i}_SECRET")
    if k and s:
        ACCOUNTS.append(
            {
                "name": optional_env(f"SLAVE{i}_NAME", f"SLAVE{i}"),
                "key": k,
                "secret": s,
                "multiplier": float(optional_env(f"SLAVE{i}_MULTIPLIER", "1")),
            }
        )

PRODUCT_CACHE: Dict[str, int] = {}
HEADERS_BASE = {"User-Agent": "delta-tg-copier/2.0", "Content-Type": "application/json"}

HELP_TEXT = (
    "OPEN a trade:\n"
    "LONG BTCUSD MARKET qty=10 lev=10x sl=60000 tp=70000\n"
    "SHORT ETHUSD LIMIT entry=3000 qty=5 lev=5x sl=3100 tp=2800\n"
    "(old format still works: BUY BTCUSD 1)\n\n"
    "CLOSE a trade:\n"
    "CLOSE BTCUSD  (full)\n"
    "CLOSE BTCUSD qty=5  (partial)\n"
    "CLOSE BTCUSD 50%\n"
    "CLOSE ALL\n\n"
    "OTHER:\n"
    "CANCEL BTCUSD  (cancel open orders)\n"
    "POSITIONS\n"
    "/reload  (refresh contract list)"
)


# --------------------------------------------------------------------------- Delta API
def load_products() -> None:
    """Fetch live futures product IDs from Delta Exchange (handles pagination)."""
    after = None
    while True:
        params = {"page_size": 500}
        if after:
            params["after"] = after
        resp = requests.get(f"{BASE_URL}/v2/products", params=params, headers=HEADERS_BASE, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        for p in data.get("result", []):
            if p.get("contract_type") in ("perpetual_futures", "futures") and p.get("state") == "live":
                PRODUCT_CACHE[p["symbol"].upper()] = int(p["id"])
        after = (data.get("meta") or {}).get("after")
        if not after:
            break


def sign_request(api_secret: str, method: str, path: str, query_string: str = "", payload: str = "") -> Tuple[str, str]:
    timestamp = str(int(time.time()))
    prehash = f"{method.upper()}{timestamp}{path}{query_string}{payload}"
    signature = hmac.new(api_secret.encode(), prehash.encode(), hashlib.sha256).hexdigest()
    return timestamp, signature


def delta_request(acct: dict, method: str, path: str, params: Optional[dict] = None, body: Optional[dict] = None):
    """Signed request to Delta. Returns data['result'] or raises RuntimeError."""
    query = ""
    if params:
        query = "?" + "&".join(f"{k}={v}" for k, v in params.items())
    payload = json.dumps(body, separators=(",", ":")) if body else ""
    timestamp, signature = sign_request(acct["secret"], method, path, query, payload)
    headers = {**HEADERS_BASE, "api-key": acct["key"], "timestamp": timestamp, "signature": signature}
    resp = requests.request(method, f"{BASE_URL}{path}{query}", headers=headers,
                            data=payload or None, timeout=10)
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
    if not resp.ok or not data.get("success"):
        raise RuntimeError(f"HTTP {resp.status_code}: {data.get('error', data)}")
    return data.get("result")


def fmt_price(x: float) -> str:
    return f"{x:.8f}".rstrip("0").rstrip(".")


def open_position(acct: dict, t: dict, product_id: int) -> str:
    qty = int(t["qty"] * acct["multiplier"] + 1e-9)  # whole contracts, rounded down
    if qty <= 0:
        return f"⏭ {acct['name']}: skipped (qty rounds to 0 with x{acct['multiplier']:g})"
    side = "buy" if t["position"] == "LONG" else "sell"
    desc = (f"{t['position']} {qty} {t['symbol']} {t['order_type']}"
            f"{' @' + fmt_price(t['entry']) if t['entry'] else ''}"
            f"{' ' + str(t['lev']) + 'x' if t['lev'] else ''}"
            f" SL={fmt_price(t['sl']) if t['sl'] else '-'} TP={fmt_price(t['tp']) if t['tp'] else '-'}")
    if DRY_RUN:
        return f"🧪 {acct['name']}: DRY RUN {desc}"

    if t["lev"]:
        delta_request(acct, "POST", f"/v2/products/{product_id}/orders/leverage",
                      body={"product_id": product_id, "leverage": str(t["lev"])})

    body = {
        "product_id": product_id,
        "size": qty,
        "side": side,
        "order_type": "limit_order" if t["order_type"] == "LIMIT" else "market_order",
    }
    if t["order_type"] == "LIMIT":
        body["limit_price"] = fmt_price(t["entry"])
    if t["sl"]:
        body["bracket_stop_loss_price"] = fmt_price(t["sl"])
    if t["tp"]:
        body["bracket_take_profit_price"] = fmt_price(t["tp"])
    order = delta_request(acct, "POST", "/v2/orders", body=body)
    return f"✅ {acct['name']}: {desc} (Order ID: {order.get('id')})"


def _send_close(acct: dict, product_id: int, symbol: str, size: int, qty: Optional[int], pct: Optional[float]) -> str:
    """Place a reduce-only market order against a known signed position size."""
    if size == 0:
        return f"ℹ️ {acct['name']}: no open {symbol} position"
    full = abs(size)
    if qty:
        close_qty = max(1, min(full, int(qty * acct["multiplier"] + 1e-9)))
    elif pct:
        close_qty = max(1, int(full * pct / 100))
    else:
        close_qty = full
    side = "sell" if size > 0 else "buy"
    desc = f"CLOSE {close_qty}/{full} {symbol} ({'LONG' if size > 0 else 'SHORT'})"
    if DRY_RUN:
        return f"🧪 {acct['name']}: DRY RUN {desc}"
    order = delta_request(acct, "POST", "/v2/orders", body={
        "product_id": product_id, "size": close_qty, "side": side,
        "order_type": "market_order", "reduce_only": "true",
    })
    return f"✅ {acct['name']}: {desc} (Order ID: {order.get('id')})"


def close_one(acct: dict, product_id: int, symbol: str, qty: Optional[int], pct: Optional[float]) -> str:
    pos = delta_request(acct, "GET", "/v2/positions", params={"product_id": product_id}) or {}
    return _send_close(acct, product_id, symbol, int(pos.get("size") or 0), qty, pct)


def close_all(acct: dict) -> str:
    positions = [p for p in (delta_request(acct, "GET", "/v2/positions/margined") or []) if int(p.get("size") or 0)]
    if not positions:
        return f"ℹ️ {acct['name']}: no open positions"
    out = []
    for p in positions:
        try:
            out.append(_send_close(acct, int(p["product_id"]), p.get("product_symbol", str(p["product_id"])),
                                   int(p["size"]), None, None))
        except Exception as exc:  # keep closing the rest even if one fails
            out.append(f"❌ {acct['name']}: {p.get('product_symbol')} failed ({exc})")
    return "\n".join(out)


def cancel_orders(acct: dict, product_id: int, symbol: str) -> str:
    if DRY_RUN:
        return f"🧪 {acct['name']}: DRY RUN cancel orders {symbol}"
    delta_request(acct, "DELETE", "/v2/orders/all", body={
        "product_id": product_id,
        "cancel_limit_orders": "true",
        "cancel_stop_orders": "false",
        "cancel_reduce_only_orders": "false",
    })
    return f"✅ {acct['name']}: open {symbol} orders cancelled"


def list_positions(acct: dict) -> str:
    positions = [p for p in (delta_request(acct, "GET", "/v2/positions/margined") or []) if int(p.get("size") or 0)]
    if not positions:
        return f"{acct['name']}: no open positions"
    lines = [f"{acct['name']}:"]
    for p in positions:
        size = int(p["size"])
        lines.append(f"  {p.get('product_symbol')}: {'LONG' if size > 0 else 'SHORT'} {abs(size)} @ {p.get('entry_price')}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- Parsing
class ParseError(ValueError):
    pass


KEY_ALIASES = {
    "qty": "qty", "q": "qty", "size": "qty", "quantity": "qty", "contracts": "qty",
    "lev": "lev", "leverage": "lev",
    "entry": "entry", "price": "entry", "ep": "entry", "limit": "entry",
    "sl": "sl", "stoploss": "sl", "stop_loss": "sl", "stop": "sl",
    "tp": "tp", "target": "tp", "takeprofit": "tp", "take_profit": "tp",
}


def _to_float(value: str, name: str) -> float:
    try:
        v = float(value)
    except ValueError:
        raise ParseError(f"Invalid {name}: '{value}'")
    if v <= 0:
        raise ParseError(f"{name} must be greater than 0")
    return v


def _to_int(value: str, name: str) -> int:
    v = _to_float(value, name)
    if v != int(v):
        raise ParseError(f"{name} must be a whole number")
    return int(v)


def parse_open(cmd: str, tokens: List[str]) -> dict:
    if not tokens:
        raise ParseError("Missing symbol. Example: LONG BTCUSD MARKET qty=10 lev=10x sl=60000 tp=70000")
    position = {"LONG": "LONG", "BUY": "LONG", "SHORT": "SHORT", "SELL": "SHORT"}[cmd]
    symbol = tokens[0].upper()
    order_type = None
    f: Dict[str, object] = {}

    for tok in tokens[1:]:
        up = tok.upper()
        if up in ("MARKET", "LIMIT"):
            order_type = up
        elif "=" in tok or ":" in tok:
            k, v = tok.replace(":", "=", 1).split("=", 1)
            key = KEY_ALIASES.get(k.strip().lower())
            if not key:
                raise ParseError(f"Unknown field '{k}'. Use qty, lev, entry, sl, tp")
            f[key] = v.strip()
        elif tok.startswith("@"):
            f["entry"] = tok[1:]
        elif up.endswith("X") and up[:-1].replace(".", "", 1).isdigit():
            f["lev"] = up[:-1]
        elif tok.isdigit() and "qty" not in f:
            f["qty"] = tok  # legacy: BUY BTCUSD 1
        else:
            raise ParseError(f"Could not understand '{tok}'")

    if "qty" not in f:
        raise ParseError("qty is required (e.g. qty=10)")
    qty = _to_int(str(f["qty"]), "qty")
    if qty > MAX_QTY:
        raise ParseError(f"qty must be between 1 and {MAX_QTY}")

    lev = None
    if "lev" in f:
        lev = _to_int(str(f["lev"]).lower().rstrip("x"), "leverage")
        if lev > MAX_LEVERAGE:
            raise ParseError(f"leverage cannot exceed {MAX_LEVERAGE}x")
    entry = _to_float(str(f["entry"]), "entry") if "entry" in f else None
    sl = _to_float(str(f["sl"]), "SL") if "sl" in f else None
    tp = _to_float(str(f["tp"]), "TP") if "tp" in f else None

    if order_type is None:
        order_type = "LIMIT" if entry else "MARKET"
    if order_type == "LIMIT" and entry is None:
        raise ParseError("entry price is required for LIMIT orders")
    if order_type == "MARKET" and entry is not None:
        raise ParseError("entry price is only for LIMIT orders (remove it or use LIMIT)")

    is_long = position == "LONG"
    if entry:
        if sl and (sl >= entry if is_long else sl <= entry):
            raise ParseError(f"{position}: SL must be {'below' if is_long else 'above'} entry")
        if tp and (tp <= entry if is_long else tp >= entry):
            raise ParseError(f"{position}: TP must be {'above' if is_long else 'below'} entry")
    if sl and tp and (sl >= tp if is_long else sl <= tp):
        raise ParseError(f"{position}: SL and TP are on the wrong sides")

    return {"action": "open", "position": position, "symbol": symbol, "order_type": order_type,
            "qty": qty, "lev": lev, "entry": entry, "sl": sl, "tp": tp}


def parse_close(tokens: List[str]) -> dict:
    if not tokens:
        raise ParseError("Usage: CLOSE BTCUSD | CLOSE BTCUSD qty=5 | CLOSE BTCUSD 50% | CLOSE ALL")
    target = tokens[0].upper()
    if target == "ALL":
        return {"action": "close_all"}
    qty, pct = None, None
    for tok in tokens[1:]:
        t = tok.lower()
        if t.startswith(("qty=", "size=")):
            qty = _to_int(t.split("=", 1)[1], "qty")
        elif t.endswith("%"):
            pct = _to_float(t[:-1], "percent")
            if pct > 100:
                raise ParseError("percent cannot exceed 100")
        elif t.isdigit():
            qty = _to_int(t, "qty")
        else:
            raise ParseError(f"Could not understand '{tok}'")
    return {"action": "close", "symbol": target, "qty": qty, "pct": pct}


def parse_signal(text: str) -> dict:
    tokens = text.replace(",", " ").split()
    if not tokens:
        raise ParseError("Empty message")
    cmd, rest = tokens[0].upper(), tokens[1:]
    if cmd in ("LONG", "SHORT", "BUY", "SELL"):
        return parse_open(cmd, rest)
    if cmd == "CLOSE":
        return parse_close(rest)
    if cmd == "CANCEL":
        if not rest:
            raise ParseError("Usage: CANCEL BTCUSD")
        return {"action": "cancel", "symbol": rest[0].upper()}
    if cmd == "POSITIONS":
        return {"action": "positions"}
    if cmd == "HELP":
        return {"action": "help"}
    raise ParseError("Unknown command.")


# --------------------------------------------------------------------------- Telegram
def authorized(update: Update) -> bool:
    return bool(update.effective_chat and update.effective_chat.id in ALLOWED_CHAT_IDS)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    mode = "DRY RUN" if DRY_RUN else "LIVE"
    names = ", ".join(f"{a['name']}(x{a['multiplier']:g})" for a in ACCOUNTS)
    await update.effective_message.reply_text(f"Bot online [{mode}]\nAccounts: {names}\n\n{HELP_TEXT}")


async def id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Works in any chat (even before ALLOWED_CHAT_ID is set): replies with the chat ID."""
    chat = update.effective_chat
    if chat:
        await update.effective_message.reply_text(f"Chat ID: {chat.id}")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if authorized(update):
        await update.effective_message.reply_text(HELP_TEXT)


async def reload_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    await run_blocking(load_products)
    await update.effective_message.reply_text(f"Reloaded {len(PRODUCT_CACHE)} contracts.")


async def handle_trade_signal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    msg = update.effective_message
    try:
        sig = parse_signal((msg.text or "").strip())
    except ParseError as exc:
        await msg.reply_text(f"❌ {exc}\n\nSend HELP for formats.")
        return

    action = sig["action"]
    if action == "help":
        await msg.reply_text(HELP_TEXT)
        return

    product_id = None
    if action in ("open", "close", "cancel"):
        product_id = PRODUCT_CACHE.get(sig["symbol"])
        if not product_id:
            await msg.reply_text(f"Unknown or inactive futures symbol: {sig['symbol']}\n(Try /reload)")
            return

    def work(acct: dict) -> str:
        if action == "open":
            return open_position(acct, sig, product_id)
        if action == "close":
            return close_one(acct, product_id, sig["symbol"], sig["qty"], sig["pct"])
        if action == "close_all":
            return close_all(acct)
        if action == "cancel":
            return cancel_orders(acct, product_id, sig["symbol"])
        return list_positions(acct)

    async def run(acct: dict) -> str:
        try:
            # requests is blocking, so run it in a thread to keep the bot responsive
            return await run_blocking(work, acct)
        except Exception as exc:
            log.warning("%s failed for %s: %s", action, acct["name"], exc)
            return f"❌ {acct['name']}: Failed ({exc})"

    results = await asyncio.gather(*(run(a) for a in ACCOUNTS))
    text = "\n".join(results)
    for i in range(0, len(text), 4000):  # Telegram limit is 4096 characters per message
        await msg.reply_text(text[i:i + 4000])


if __name__ == "__main__":
    load_products()
    log.info("Loaded %d live futures contracts. Accounts: %d. DRY_RUN=%s",
             len(PRODUCT_CACHE), len(ACCOUNTS), DRY_RUN)
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("id", id_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("reload", reload_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_trade_signal))
    app.run_polling()
