from decimal import Decimal, ROUND_DOWN
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from urllib.parse import urlencode

from flask import Flask
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("vena-mexc-live")

# ================= CONFIG & ENV =================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
MEXC_API_KEY = os.environ.get("MEXC_API_KEY", "").strip()
MEXC_API_SECRET = os.environ.get("MEXC_API_SECRET", "").strip()

MEXC_BASE_URL = "https://api.mexc.com"
SYMBOL = "SOLUSDC"
BASE_ASSET = "SOL"
QUOTE_ASSET = "USDC"

DIP_TRIGGER_PCT = 1.5       # -1.5% from last order price
TP_TARGET_PCT = 1.5         # +1.5% above average entry price
BASELINE_ORDERS = 10        # Scaling divisor for next cycle order size
MIN_ORDER_USDC = 1.05       # Safe margin above 1 USDC minimum order size for new buys
MIN_NOTIONAL_USDC = 1.00    # MEXC minimum trade value; below this is unsellable dust
POLL_INTERVAL_SEC = 5

STATE_FILE = "bot_state.json"
STATE_LOCK = threading.Lock()

# States: IDLE | RUNNING | STOP_AFTER_CYCLE
DEFAULT_STATE = {
    "mode": "IDLE",  # Always starts IDLE on fresh boot/restart
    "cycle_active": False,
    "locked_order_usdc": 2.0,
    "orders": [],  # list of dicts: {order_id, price, qty, usdc_spent, status}
    "avg_entry_price": 0.0,
    "total_qty": 0.0,
    "total_usdc_cost": 0.0,
    "tp_order_id": None,
    "tp_price": 0.0,
    "completed_cycles": 0,
    "last_update_id": 0,
}

app = Flask(__name__)


@app.route("/")
def health_check():
    return "Vena MEXC SOL/USDC DCA Live Bot Running", 200


def has_mexc_credentials() -> bool:
    return bool(MEXC_API_KEY and MEXC_API_SECRET)


# ================= STATE PERSISTENCE =================
def load_state() -> dict:
    state = json.loads(json.dumps(DEFAULT_STATE))
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                state.update(saved)
        except Exception as e:
            logger.error("Failed to load %s: %s", STATE_FILE, e)
    # Rule: Bot always starts in IDLE / Paused mode on boot/restart
    state["mode"] = "IDLE"
    return state


def save_state(state: dict) -> None:
    tmp_file = f"{STATE_FILE}.tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_file, STATE_FILE)


# ================= TELEGRAM HELPERS =================
def send_telegram(text: str, chat_id: str | None = None, with_keyboard: bool = False) -> None:
    target_chat = chat_id or TELEGRAM_CHAT_ID
    if not TELEGRAM_BOT_TOKEN or not target_chat:
        logger.warning("Telegram token or chat_id missing; message: %s", text)
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": target_chat,
        "text": text,
        "parse_mode": "Markdown",
    }
    if with_keyboard:
        payload["reply_markup"] = {
            "keyboard": [
                [{"text": "/start"}, {"text": "/stop"}],
                [{"text": "/status"}, {"text": "Wallet"}],
            ],
            "resize_keyboard": True,
        }

    try:
        resp = requests.post(url, json=payload, timeout=10)
        if not resp.ok:
            logger.error("Telegram sendMessage failed: %s", resp.text)
    except Exception as e:
        logger.error("Telegram sendMessage error: %s", e)


# ================= MEXC SPOT API CLIENT =================
def mexc_signed_request(method: str, path: str, params: dict | None = None) -> dict:
    if not has_mexc_credentials():
        raise RuntimeError("MEXC_API_KEY or MEXC_API_SECRET not set in environment.")

    query_params = dict(params or {})
    query_params["timestamp"] = int(time.time() * 1000)
    query_params.setdefault("recvWindow", 5000)

    query_string = urlencode(query_params)
    signature = hmac.new(
        MEXC_API_SECRET.encode("utf-8"),
        query_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    full_url = f"{MEXC_BASE_URL}{path}?{query_string}&signature={signature}"
    headers = {"X-MEXC-APIKEY": MEXC_API_KEY}

    resp = requests.request(method, full_url, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("code") not in (None, 200, 0):
        raise RuntimeError(f"MEXC API error: {data}")
    return data


def get_ticker_price(symbol: str = SYMBOL) -> float:
    resp = requests.get(
        f"{MEXC_BASE_URL}/api/v3/ticker/price",
        params={"symbol": symbol},
        timeout=10,
    )
    resp.raise_for_status()
    return float(resp.json()["price"])


def get_symbol_lot_rules(symbol: str = SYMBOL) -> dict:
    resp = requests.get(
        f"{MEXC_BASE_URL}/api/v3/exchangeInfo",
        params={"symbol": symbol},
        timeout=10,
    )
    resp.raise_for_status()
    symbols = resp.json().get("symbols", [])
    if not symbols:
        return {"step_size": 0.01, "tick_size": 0.01}
    info = symbols[0]
    step_size = 0.01
    tick_size = 0.01
    for f in info.get("filters", []):
        if f.get("filterType") == "LOT_SIZE":
            step_size = float(f.get("stepSize", step_size))
        elif f.get("filterType") == "PRICE_FILTER":
            tick_size = float(f.get("tickSize", tick_size))
    return {"step_size": step_size, "tick_size": tick_size}


def round_step(value: float, step: float) -> float:
    if step <= 0 or value <= 0:
        return max(0.0, round(value, 6))
    d_val = Decimal(str(value))
    d_step = Decimal(str(step))
    floored = (d_val / d_step).to_integral_value(rounding=ROUND_DOWN) * d_step
    return float(floored)


def format_decimal(value: float, max_decimals: int = 6) -> str:
    d = Decimal(str(round(value, max_decimals))).normalize()
    text = format(d, "f")
    return text if text != "-0" else "0"


def is_sol_dust(sol_qty: float, price: float, step_size: float) -> bool:
    """Returns True if SOL amount is too small to place a valid sell order on MEXC (dust)."""
    sellable_qty = round_step(sol_qty, step_size)
    if sellable_qty <= 0:
        return True
    if price > 0 and (sellable_qty * price) < MIN_NOTIONAL_USDC:
        return True
    return False


def get_sol_usdc_balances() -> dict:
    """Returns balances strictly for SOL and USDC."""
    account = mexc_signed_request("GET", "/api/v3/account")
    result = {
        "SOL": {"free": 0.0, "locked": 0.0},
        "USDC": {"free": 0.0, "locked": 0.0},
    }
    for asset_info in account.get("balances", []):
        asset = asset_info.get("asset")
        if asset in result:
            result[asset]["free"] = float(asset_info.get("free", 0.0))
            result[asset]["locked"] = float(asset_info.get("locked", 0.0))
    return result


def get_open_orders(symbol: str = SYMBOL) -> list:
    data = mexc_signed_request("GET", "/api/v3/openOrders", {"symbol": symbol})
    return data if isinstance(data, list) else []


def cancel_order(order_id: str, symbol: str = SYMBOL) -> None:
    if not order_id:
        return
    try:
        mexc_signed_request("DELETE", "/api/v3/order", {"symbol": symbol, "orderId": order_id})
    except Exception as e:
        logger.warning("Cancel order %s warning: %s", order_id, e)


def place_limit_order(side: str, price: float, quantity: float, symbol: str = SYMBOL) -> dict:
    params = {
        "symbol": symbol,
        "side": side.upper(),  # BUY or SELL
        "type": "LIMIT",
        "timeInForce": "GTC",
        "price": format_decimal(price, 4),
        "quantity": format_decimal(quantity, 6),
    }
    return mexc_signed_request("POST", "/api/v3/order", params)


# ================= STRATEGY & RECOVERY LOGIC =================
def compute_next_cycle_order_size(free_usdc: float) -> float:
    scaled = free_usdc / BASELINE_ORDERS
    return max(MIN_ORDER_USDC, round(scaled, 2))


def reset_cycle_fields(state: dict) -> None:
    state["cycle_active"] = False
    state["orders"] = []
    state["avg_entry_price"] = 0.0
    state["total_qty"] = 0.0
    state["total_usdc_cost"] = 0.0
    state["tp_order_id"] = None
    state["tp_price"] = 0.0


def recalculate_position(state: dict) -> None:
    filled = [o for o in state["orders"] if o.get("status") == "FILLED"]
    total_qty = sum(float(o["qty"]) for o in filled)
    total_cost = sum(float(o["usdc_spent"]) for o in filled)
    state["total_qty"] = round(total_qty, 8)
    state["total_usdc_cost"] = round(total_cost, 6)
    if total_qty > 0:
        state["avg_entry_price"] = total_cost / total_qty
        state["tp_price"] = round(state["avg_entry_price"] * (1.0 + TP_TARGET_PCT / 100.0), 4)
    else:
        state["avg_entry_price"] = 0.0
        state["tp_price"] = 0.0


def sync_tp_order(state: dict, lot_rules: dict) -> None:
    """Places or updates the single All-Sell Take Profit limit order at +1.5% avg entry."""
    if state["total_qty"] <= 0 or state["tp_price"] <= 0:
        return

    # Wait if a BUY order is still open/unfilled on MEXC before replacing TP
    open_orders = get_open_orders(SYMBOL)
    if any(str(o.get("side", "")).upper() == "BUY" for o in open_orders):
        logger.info("Open BUY order still pending; deferring TP sync until filled.")
        return

    if state.get("tp_order_id"):
        cancel_order(state["tp_order_id"])
        state["tp_order_id"] = None

    balances = get_sol_usdc_balances()
    free_sol = balances["SOL"]["free"]
    target_sell_qty = round_step(state["total_qty"], lot_rules["step_size"])
    sell_qty = round_step(min(target_sell_qty, free_sol), lot_rules["step_size"])

    if sell_qty <= 0 or (sell_qty * state["tp_price"]) < MIN_NOTIONAL_USDC:
        logger.info(
            "Waiting for sellable SOL before placing TP | Free SOL=%.6f | Sellable=%.6f",
            free_sol,
            sell_qty,
        )
        return

    try:
        order_resp = place_limit_order("SELL", state["tp_price"], sell_qty)
        order_id = str(order_resp.get("orderId", ""))
        if order_id:
            state["tp_order_id"] = order_id
            logger.info("TP SELL order placed | ID=%s | Qty=%.6f @ %.4f", order_id, sell_qty, state["tp_price"])
    except Exception as e:
        logger.warning("TP order placement deferred: %s", e)


def start_new_cycle(state: dict, lot_rules: dict) -> bool:
    if not has_mexc_credentials():
        return False

    balances = get_sol_usdc_balances()
    free_usdc = balances["USDC"]["free"]
    order_usdc = compute_next_cycle_order_size(free_usdc)

    if free_usdc < MIN_ORDER_USDC or order_usdc < MIN_ORDER_USDC:
        logger.info("Insufficient free USDC (%.4f) for minimum order size %.4f", free_usdc, MIN_ORDER_USDC)
        return False

    spend_usdc = min(order_usdc, free_usdc)
    price = get_ticker_price(SYMBOL)
    qty = round_step(spend_usdc / price, lot_rules["step_size"])
    actual_usdc = round(price * qty, 6)
    if qty <= 0 or actual_usdc < MIN_ORDER_USDC:
        return False

    resp = place_limit_order("BUY", price, qty)
    order_id = str(resp.get("orderId", ""))

    state["cycle_active"] = True
    state["locked_order_usdc"] = order_usdc
    state["orders"] = [
        {
            "order_id": order_id,
            "price": price,
            "qty": qty,
            "usdc_spent": actual_usdc,
            "status": "FILLED",
        }
    ]
    recalculate_position(state)
    sync_tp_order(state, lot_rules)
    save_state(state)

    next_buy = price * (1.0 - DIP_TRIGGER_PCT / 100.0)
    send_telegram(
        f"🟢 *New DCA Cycle Started (`{SYMBOL}`)*\n"
        f"• Locked Order Size: `${order_usdc:.2f} USDC` (No Cap, USDC-bound)\n"
        f"• Base Buy: `{qty}` SOL @ `${price:.4f}` (`${actual_usdc:.4f} USDC`)\n"
        f"• Avg Entry: `${state['avg_entry_price']:.4f}` | TP (+1.5%): `${state['tp_price']:.4f}`\n"
        f"• Next Buy Trigger (-1.5%): `${next_buy:.4f}`"
    )
    return True


def process_active_cycle(state: dict, lot_rules: dict) -> None:
    if not has_mexc_credentials():
        return

    balances = get_sol_usdc_balances()
    free_usdc = balances["USDC"]["free"]
    free_sol = balances["SOL"]["free"]
    locked_sol = balances["SOL"]["locked"]
    current_price = get_ticker_price(SYMBOL)

    open_orders = {str(o.get("orderId")): o for o in get_open_orders(SYMBOL)}

    # Check if All-Sell TP order is no longer open
    tp_id = state.get("tp_order_id")
    if tp_id and tp_id not in open_orders:
        total_wallet_sol = free_sol + locked_sol
        # Treat unsellable SOL dust (e.g., 0.0001 SOL) as 0 -> Cycle completed
        if is_sol_dust(total_wallet_sol, current_price, lot_rules["step_size"]):
            completed_num = state["completed_cycles"] + 1
            tp_price = state["tp_price"]
            state["completed_cycles"] = completed_num
            reset_cycle_fields(state)

            was_stopping = state["mode"] == "STOP_AFTER_CYCLE"
            state["mode"] = "IDLE" if was_stopping else "RUNNING"
            save_state(state)

            dust_note = (
                f"\n• Remaining SOL Dust: `{total_wallet_sol:.6f}` (ignored)"
                if total_wallet_sol > 0
                else ""
            )
            msg = (
                f"✅ *Cycle #{completed_num} Completed (All-Sell TP @ `${tp_price:.4f}`)*"
                f"{dust_note}\n"
                + (
                    "• Status: `IDLE` (Stopped After Cycle)"
                    if was_stopping
                    else "• Next cycle will auto-scale from free USDC balance."
                )
            )
            send_telegram(msg)
            return
        else:
            # TP order was missing/cancelled while sellable SOL is still held -> re-sync TP
            state["tp_order_id"] = None
            sync_tp_order(state, lot_rules)
            save_state(state)

    # Auto-TP recovery: place TP SELL order once delayed BUY order settles in SOL balance
    if not state.get("tp_order_id") and not is_sol_dust(free_sol, current_price, lot_rules["step_size"]):
        sync_tp_order(state, lot_rules)
        save_state(state)

    # Solution 2: No fixed order-count cap; place -1.5% dip safety buy whenever free_usdc >= MIN_ORDER_USDC
    if state["avg_entry_price"] > 0 and free_usdc >= MIN_ORDER_USDC and state["orders"]:
        # Avoid placing another safety order if a previous BUY order is still open
        if any(str(o.get("side", "")).upper() == "BUY" for o in open_orders.values()):
            return

        last_order = state["orders"][-1]
        trigger_price = float(last_order["price"]) * (1.0 - DIP_TRIGGER_PCT / 100.0)
        locked_size = float(state["locked_order_usdc"])
        spend_usdc = min(locked_size, free_usdc)

        if current_price <= trigger_price and spend_usdc >= MIN_ORDER_USDC:
            qty = round_step(spend_usdc / current_price, lot_rules["step_size"])
            actual_usdc = round(current_price * qty, 6)
            if qty > 0 and actual_usdc >= MIN_ORDER_USDC:
                resp = place_limit_order("BUY", current_price, qty)
                order_id = str(resp.get("orderId", ""))
                state["orders"].append(
                    {
                        "order_id": order_id,
                        "price": current_price,
                        "qty": qty,
                        "usdc_spent": actual_usdc,
                        "status": "FILLED",
                    }
                )
                recalculate_position(state)
                sync_tp_order(state, lot_rules)
                save_state(state)

                next_buy = current_price * (1.0 - DIP_TRIGGER_PCT / 100.0)
                send_telegram(
                    f"📉 *Safety Order #{len(state['orders'])} Executed (`{SYMBOL}`)*\n"
                    f"• Buy: `{qty}` SOL @ `${current_price:.4f}` (`${actual_usdc:.4f} USDC`)\n"
                    f"• Remaining Free USDC: `${max(0.0, free_usdc - actual_usdc):.4f}`\n"
                    f"• New Avg Entry: `${state['avg_entry_price']:.4f}` | New TP: `${state['tp_price']:.4f}`\n"
                    f"• Next Buy Trigger (-1.5%): `${next_buy:.4f}`"
                )


def startup_exchange_sync(state: dict, lot_rules: dict) -> str | None:
    """Syncs & auto-recovers active cycle state from MEXC on boot/restart."""
    if not has_mexc_credentials():
        logger.warning("Startup sync skipped: MEXC API credentials are not configured.")
        return None

    try:
        balances = get_sol_usdc_balances()
        open_orders = get_open_orders(SYMBOL)
        current_price = get_ticker_price(SYMBOL)
        free_sol = balances["SOL"]["free"]
        locked_sol = balances["SOL"]["locked"]
        total_sol = free_sol + locked_sol
        free_usdc = balances["USDC"]["free"]

        logger.info(
            "Startup sync | Mode=%s | Free SOL=%.6f | Locked SOL=%.6f | Free USDC=%.4f | OpenOrders=%d",
            state["mode"],
            free_sol,
            locked_sol,
            free_usdc,
            len(open_orders),
        )

        # Case 1: Local state says cycle_active is True -> verify TP order still exists
        if state.get("cycle_active") and state.get("tp_order_id"):
            open_ids = {str(o.get("orderId")) for o in open_orders}
            if str(state["tp_order_id"]) not in open_ids:
                if is_sol_dust(total_sol, current_price, lot_rules["step_size"]):
                    logger.info("TP order %s filled while offline (only dust left); clearing cycle.", state["tp_order_id"])
                    reset_cycle_fields(state)
                    save_state(state)
                    return "ℹ️ Offline rehte hue pichla TP order complete ho chuka tha; state clean kar di gayi hai."
                else:
                    logger.info("TP order %s missing while SOL still held; will re-sync on /start.", state["tp_order_id"])
                    state["tp_order_id"] = None
                    save_state(state)
            return None

        # Case 2: Local state was wiped (e.g., Render sleep/restart) -> Auto-recover from MEXC open SELL order
        if not state.get("cycle_active"):
            sell_orders = [o for o in open_orders if str(o.get("side", "")).upper() == "SELL"]
            if sell_orders:
                tp_order = sell_orders[0]
                tp_id = str(tp_order.get("orderId", ""))
                tp_price = float(tp_order.get("price", 0.0))
                orig_qty = float(tp_order.get("origQty", 0.0))
                exec_qty = float(tp_order.get("executedQty", 0.0))
                rem_qty = max(0.0, orig_qty - exec_qty)

                if tp_id and tp_price > 0 and rem_qty > 0:
                    est_avg_entry = round(tp_price / (1.0 + TP_TARGET_PCT / 100.0), 4)
                    est_total_equity = free_usdc + (rem_qty * est_avg_entry)
                    est_locked_size = compute_next_cycle_order_size(est_total_equity)

                    state["cycle_active"] = True
                    state["locked_order_usdc"] = est_locked_size
                    state["orders"] = [
                        {
                            "order_id": f"recovered-{tp_id}",
                            "price": est_avg_entry,
                            "qty": rem_qty,
                            "usdc_spent": round(rem_qty * est_avg_entry, 6),
                            "status": "FILLED",
                        }
                    ]
                    recalculate_position(state)
                    state["tp_order_id"] = tp_id
                    state["tp_price"] = tp_price
                    save_state(state)

                    logger.info(
                        "Auto-recovered active cycle from MEXC | TP ID=%s | Qty=%.6f | TP=%.4f",
                        tp_id,
                        rem_qty,
                        tp_price,
                    )
                    return (
                        f"♻️ *Active Cycle Auto-Recovered from MEXC*\n"
                        f"• Open TP SELL Found: `{rem_qty}` SOL @ `${tp_price:.4f}`\n"
                        f"• Estimated Avg Entry: `${est_avg_entry:.4f}` | Est. Order Size: `${est_locked_size:.2f}`\n"
                        f"• Continue karne ke liye `/start` bhejein."
                    )

            elif not is_sol_dust(total_sol, current_price, lot_rules["step_size"]):
                return (
                    f"⚠️ *Unassigned SOL Detected (`{total_sol:.6f}` SOL)* — MEXC par koi open TP SELL order nahi mila. "
                    f"`/start` dabane se pehle MEXC par apna SOL check kar lein."
                )

    except Exception as e:
        logger.error("Startup MEXC sync failed: %s", e)
    return None


# ================= TELEGRAM COMMAND HANDLER =================
def format_wallet_message() -> str:
    balances = get_sol_usdc_balances()
    sol = balances["SOL"]
    usdc = balances["USDC"]
    return (
        f"💼 *MEXC Wallet (`SOL` & `USDC` Only)*\n"
        f"• *SOL:* `{sol['free']:.6f}` (Free) | `{sol['locked']:.6f}` (Locked)\n"
        f"• *USDC:* `{usdc['free']:.4f}` (Free) | `{usdc['locked']:.4f}` (Locked)"
    )


def format_status_message(state: dict) -> str:
    mode = state["mode"]
    if mode == "IDLE" and not state["cycle_active"]:
        mode_text = "⏸️ *IDLE* — Bot abhi trade nahi kar raha."
    elif mode == "IDLE" and state["cycle_active"]:
        mode_text = "⏸️ *IDLE (Paused)* — Active cycle maujood hai; continue karne ke liye `/start` bhejein."
    elif mode == "STOP_AFTER_CYCLE":
        mode_text = "⏳ `STOP_AFTER_CYCLE` — Current cycle complete hone ke baad stop karega."
    else:
        mode_text = "▶️ *RUNNING* — Active DCA trading mode."

    try:
        live_price = get_ticker_price(SYMBOL)
        price_text = f"`${live_price:.4f}`"
    except Exception:
        price_text = "`Unavailable`"

    api_status = "Connected" if has_mexc_credentials() else "Missing API Keys"

    if state["cycle_active"] and state["orders"]:
        last_buy_price = float(state["orders"][-1]["price"])
        next_buy_price = last_buy_price * (1.0 - DIP_TRIGGER_PCT / 100.0)
        cycle_info = (
            f"Active Cycle Orders: `{len(state['orders'])}` (No Cap, USDC-bound)\n"
            f"• Locked Size: `${state['locked_order_usdc']:.2f}` | Avg Entry: `${state['avg_entry_price']:.4f}`\n"
            f"• Next Buy Trigger (-1.5%): `${next_buy_price:.4f}`\n"
            f"• TP Target (+1.5%): `${state['tp_price']:.4f}`"
        )
    else:
        cycle_info = "Active Cycle: `None`"

    return (
        f"📊 *Bot Status (`{SYMBOL}`)*\n"
        f"• {mode_text}\n"
        f"• Live SOL Price: {price_text}\n"
        f"• MEXC API: `{api_status}`\n"
        f"• {cycle_info}\n"
        f"• Completed Cycles: `{state['completed_cycles']}`"
    )


def handle_telegram_message(text: str, chat_id: str, state: dict) -> None:
    cmd = text.strip()
    cmd_lower = cmd.lower()

    if cmd_lower == "/start":
        if not has_mexc_credentials():
            send_telegram(
                "⚠️ *MEXC API Keys Missing* — Pehle Render Environment Variables me `MEXC_API_KEY` aur `MEXC_API_SECRET` add karein, phir `/start` bhejein.",
                chat_id=chat_id,
                with_keyboard=True,
            )
            return

        if state["mode"] == "STOP_AFTER_CYCLE":
            state["mode"] = "RUNNING"
            save_state(state)
            send_telegram(
                "🔄 *Pending Stop Cancelled* — Bot `RUNNING` mode me hi rahega aur cycle ke baad bhi continue karega.",
                chat_id=chat_id,
                with_keyboard=True,
            )
        elif state["mode"] == "IDLE":
            state["mode"] = "RUNNING"
            save_state(state)
            send_telegram(
                "▶️ *Trading Started (`RUNNING`)* — Bot ab active trading mode me hai.",
                chat_id=chat_id,
                with_keyboard=True,
            )
        else:
            send_telegram(
                "ℹ️ Bot pehle se `RUNNING` mode me hai.",
                chat_id=chat_id,
                with_keyboard=True,
            )

    elif cmd_lower == "/stop":
        open_count = 0
        if has_mexc_credentials():
            try:
                open_count = len(get_open_orders(SYMBOL))
            except Exception as e:
                logger.warning("Could not check open orders on /stop: %s", e)

        has_active_trade = bool(state["cycle_active"]) or open_count > 0
        if not has_active_trade:
            state["mode"] = "IDLE"
            save_state(state)
            send_telegram(
                "🛑 *Bot Stopped Immediately (`IDLE`)* — Koi active trade/cycle nahi tha.",
                chat_id=chat_id,
                with_keyboard=True,
            )
        else:
            state["mode"] = "STOP_AFTER_CYCLE"
            save_state(state)
            send_telegram(
                "⏳ *Active Trade / Cycle Chal Rahi Hai* — Jab ye cycle complete hoga tab bot stop kar dunga.",
                chat_id=chat_id,
                with_keyboard=True,
            )

    elif cmd_lower == "/status":
        send_telegram(format_status_message(state), chat_id=chat_id, with_keyboard=True)

    elif cmd_lower in ("wallet", "/wallet"):
        try:
            send_telegram(format_wallet_message(), chat_id=chat_id, with_keyboard=True)
        except Exception as e:
            send_telegram(f"⚠️ Wallet fetch error: `{e}`", chat_id=chat_id, with_keyboard=True)


def telegram_poll_loop(state: dict) -> None:
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    while True:
        try:
            with STATE_LOCK:
                offset = int(state.get("last_update_id", 0)) + 1
            resp = requests.get(url, params={"offset": offset, "timeout": 20}, timeout=30)
            if not resp.ok:
                time.sleep(3)
                continue
            updates = resp.json().get("result", [])
            for upd in updates:
                upd_id = int(upd.get("update_id", 0))
                msg = upd.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id", ""))
                text = msg.get("text")
                with STATE_LOCK:
                    state["last_update_id"] = max(state.get("last_update_id", 0), upd_id)
                    if text and (not TELEGRAM_CHAT_ID or chat_id == TELEGRAM_CHAT_ID):
                        handle_telegram_message(text, chat_id, state)
                    save_state(state)
        except Exception as e:
            logger.error("Telegram poll error: %s", e)
            time.sleep(5)


# ================= MAIN TRADING LOOP =================
def trading_loop(state: dict) -> None:
    lot_rules = {"step_size": 0.01, "tick_size": 0.01}
    try:
        lot_rules = get_symbol_lot_rules(SYMBOL)
    except Exception as e:
        logger.warning("Could not load lot rules on startup: %s", e)

    with STATE_LOCK:
        recovery_note = startup_exchange_sync(state, lot_rules)
        boot_note = (
            "🟡 *Bot Booted in `IDLE` Mode* — Start karne ke liye `/start` bhejein."
            if has_mexc_credentials()
            else "🟡 *Bot Booted in `IDLE` Mode* — MEXC API keys abhi missing hain; jab keys add kar lein to `/start` bhejein."
        )
        if recovery_note:
            boot_note = f"{boot_note}\n\n{recovery_note}"
        send_telegram(boot_note, with_keyboard=True)

    while True:
        try:
            with STATE_LOCK:
                mode = state["mode"]
                if state["cycle_active"] and mode in ("RUNNING", "STOP_AFTER_CYCLE"):
                    process_active_cycle(state, lot_rules)
                elif mode == "RUNNING":
                    start_new_cycle(state, lot_rules)
        except Exception as e:
            logger.error("Trading loop error: %s", e)
        time.sleep(POLL_INTERVAL_SEC)


def start_background_threads(state: dict) -> None:
    threading.Thread(target=telegram_poll_loop, args=(state,), daemon=True).start()
    threading.Thread(target=trading_loop, args=(state,), daemon=True).start()


BOT_STATE = load_state()
start_background_threads(BOT_STATE)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
