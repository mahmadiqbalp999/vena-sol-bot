import os
import json
import time
import threading
import asyncio
import aiohttp
import websockets
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "PASTE_YOUR_TOKEN_HERE"
HELIUS_API_KEY = os.getenv("HELIUS_API_KEY", "").strip()
ACTIVE_CHAT_ID = os.getenv("CHAT_ID", "").strip()

RAYDIUM_CPMM = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"
RAYDIUM_CLMM = "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK"
RAYDIUM_V4 = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"
RAYDIUM_LOCKER = "LockrWmn6K5twhz3y9w1dQERbmgSaRkfnTeTKbpofwE"
WSOL = "So11111111111111111111111111111111111111112"

ALERT_TIMEOUT_SEC = 120

seen_signatures = set()
background_tasks = set()
pending_alerts = {}

scanner_stats = {
    "ws_status": "Starting...",
    "messages_received": 0,
    "pools_detected": 0,
    "skipped_unsafe": 0,
    "alerts_sent": 0,
    "confirmed_buys": 0,
    "rejected": 0,
    "expired": 0,
    "last_error": "None",
}

app = Flask(__name__)

@app.route('/')
def home():
    return "Vena Bot Live!"

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ACTIVE_CHAT_ID
    chat_id = str(update.effective_chat.id)
    if not ACTIVE_CHAT_ID:
        ACTIVE_CHAT_ID = chat_id

    status = "Raydium Scanner + Safety + YES/NO ON ✅" if HELIUS_API_KEY else "HELIUS_API_KEY missing ⚠️"
    await update.message.reply_text(
        f"Vena Sol Bot Chal Gaya! ✅\n"
        f"Status: {status}\n"
        f"Tumhara CHAT_ID: {chat_id}\n\n"
        f"Commands:\n"
        f"/status - Live scanner stats\n"
        f"/test - Dummy coin alert + 2 min timer test"
    )

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"<b>Vena Scanner Status</b>\n\n"
        f"<b>WebSocket:</b> {scanner_stats['ws_status']}\n"
        f"<b>Live Logs Received:</b> {scanner_stats['messages_received']}\n"
        f"<b>New Pools Detected:</b> {scanner_stats['pools_detected']}\n"
        f"<b>Unsafe Skipped (Mint/Freeze ON):</b> {scanner_stats['skipped_unsafe']}\n"
        f"<b>Safe Alerts Sent:</b> {scanner_stats['alerts_sent']}\n"
        f"<b>YES (Confirmed):</b> {scanner_stats['confirmed_buys']}\n"
        f"<b>NO (Skipped):</b> {scanner_stats['rejected']}\n"
        f"<b>Expired (Deleted):</b> {scanner_stats['expired']}\n"
        f"<b>Pending Alerts:</b> {len(pending_alerts)}\n"
        f"<b>Last Error:</b> {scanner_stats['last_error']}",
        parse_mode="HTML",
    )

async def test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ACTIVE_CHAT_ID
    if not ACTIVE_CHAT_ID:
        ACTIVE_CHAT_ID = str(update.effective_chat.id)

    await send_trade_alert(
        context.application,
        token_mint="TEST111111111111111111111111111111111111111",
        pool_id="TESTPOOL11111111111111111111111111111111111",
        age_sec=2,
        p_type="Raydium CPMM (TEST)",
        initial_sol=0.85,
        lp_locked=True,
        is_test=True,
    )

async def expire_alert(application, alert_id):
    try:
        await asyncio.sleep(ALERT_TIMEOUT_SEC)
        alert = pending_alerts.pop(alert_id, None)
        if not alert:
            return
        try:
            await application.bot.delete_message(
                chat_id=alert["chat_id"],
                message_id=alert["message_id"],
            )
        except Exception as e:
            print("Delete expired msg failed:", e, flush=True)
        scanner_stats["expired"] += 1
        print(f"Alert expired & deleted: {alert['token_mint']}", flush=True)
    except asyncio.CancelledError:
        pass

async def send_trade_alert(
    application, token_mint, pool_id, age_sec, p_type, initial_sol, lp_locked, is_test=False
):
    if not ACTIVE_CHAT_ID:
        scanner_stats["last_error"] = "CHAT_ID not set"
        return

    trade_size = 0.005 if initial_sol < 0.5 else 0.01
    lock_text = "Locked ✅" if lp_locked else "Unlocked ⚠️ (Chalega)"
    photon_url = f"https://photon-sol.tinyastro.io/en/lp/{pool_id}"
    alert_id = str(int(time.time() * 1000))

    msg = (
        f"<b>Naya Safe {p_type} Coin!</b>\n\n"
        f"<b>Token Address:</b>\n<code>{token_mint}</code>\n\n"
        f"<b>Pair Age:</b> {age_sec} seconds\n"
        f"<b>Initial Liquidity:</b> {initial_sol} SOL\n"
        f"<b>Mint:</b> BAND ✅\n"
        f"<b>Freeze:</b> BAND ✅\n"
        f"<b>LP Lock:</b> {lock_text}\n"
        f"<b>Trade Size:</b> {trade_size} SOL\n\n"
        f"<b>Photon:</b> <a href=\"{photon_url}\">Photon pe Dekho</a>\n\n"
        f"⏳ <i>2 minute me jawab do, warna message delete aur coin EXPIRED ho jayega.</i>"
    )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✅ YES - Buy ({trade_size} SOL)",
                    callback_data=f"buy:{alert_id}",
                ),
                InlineKeyboardButton(
                    "❌ NO - Skip",
                    callback_data=f"no:{alert_id}",
                ),
            ]
        ]
    )

    try:
        sent_msg = await application.bot.send_message(
            chat_id=ACTIVE_CHAT_ID,
            text=msg,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=keyboard,
        )
        expire_task = asyncio.create_task(expire_alert(application, alert_id))
        background_tasks.add(expire_task)
        expire_task.add_done_callback(background_tasks.discard)

        pending_alerts[alert_id] = {
            "chat_id": ACTIVE_CHAT_ID,
            "message_id": sent_msg.message_id,
            "token_mint": token_mint,
            "pool_id": pool_id,
            "p_type": p_type,
            "initial_sol": initial_sol,
            "trade_size": trade_size,
            "is_test": is_test,
            "task": expire_task,
        }

        if not is_test:
            scanner_stats["alerts_sent"] += 1
        print(f"Alert sent with YES/NO for {token_mint} ({initial_sol} SOL)", flush=True)
    except Exception as e:
        scanner_stats["last_error"] = f"TG send: {e}"
        print("Telegram send error:", e, flush=True)

async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data or ""
    if ":" not in data:
        return

    action, alert_id = data.split(":", 1)
    alert = pending_alerts.pop(alert_id, None)

    if not alert:
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    task = alert.get("task")
    if task and not task.done():
        task.cancel()

    if action == "no":
        scanner_stats["rejected"] += 1
        try:
            await query.message.delete()
        except Exception as e:
            print("Delete on NO failed:", e, flush=True)
        return

    if action == "buy":
        scanner_stats["confirmed_buys"] += 1
        photon_url = f"https://photon-sol.tinyastro.io/en/lp/{alert['pool_id']}"
        mode_note = (
            "<i>(Test Mode — real trade nahi lagi)</i>"
            if alert["is_test"]
            else "<i>(Step 4 pending — Wallet connect hone ke baad yahan Auto-Buy + Auto-Sell chalega)</i>"
        )
        confirmed_msg = (
            f"<b>✅ BUY CONFIRMED!</b>\n\n"
            f"<b>Token Address:</b>\n<code>{alert['token_mint']}</code>\n\n"
            f"<b>Trade Size:</b> {alert['trade_size']} SOL\n"
            f"<b>Initial Liquidity:</b> {alert['initial_sol']} SOL\n"
            f"<b>Targets:</b> +30% (50% sell) | +100% (Full) | -30% (SL)\n"
            f"<b>Photon:</b> <a href=\"{photon_url}\">Photon pe Dekho</a>\n\n"
            f"{mode_note}"
        )
        await query.edit_message_text(
            text=confirmed_msg,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

def detect_pool_type(logs):
    stack = []
    for line in logs:
        s = line.strip()
        if s.startswith("Program ") and " invoke [" in s:
            stack.append(s.split(" ")[1])
        elif s.startswith("Program ") and (" success" in s or " failed:" in s):
            if stack:
                stack.pop()
        elif stack:
            current = stack[-1]
            low = s.lower()
            if current == RAYDIUM_CPMM and low in (
                "program log: instruction: initialize",
                "program log: instruction: initializewithpermission",
            ):
                return "Raydium CPMM"
            elif current == RAYDIUM_CLMM and low == "program log: instruction: createpool":
                return "Raydium CLMM"
            elif current == RAYDIUM_V4 and "initialize2" in low:
                return "Raydium V4"
    return None

def extract_initial_sol(tx):
    meta = tx.get("meta") or {}
    pre_map = {}
    for b in meta.get("preTokenBalances") or []:
        if b.get("mint") == WSOL:
            amt = (b.get("uiTokenAmount") or {}).get("uiAmount")
            pre_map[b.get("accountIndex")] = float(amt) if amt is not None else 0.0

    max_sol_added = 0.0
    for b in meta.get("postTokenBalances") or []:
        if b.get("mint") == WSOL:
            idx = b.get("accountIndex")
            amt = (b.get("uiTokenAmount") or {}).get("uiAmount")
            post_amt = float(amt) if amt is not None else 0.0
            diff = post_amt - pre_map.get(idx, 0.0)
            if diff > max_sol_added:
                max_sol_added = diff

    return round(max_sol_added, 4)

async def check_mint_freeze(session, token_mint):
    rpc_url = f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}"
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getAccountInfo",
        "params": [token_mint, {"encoding": "jsonParsed"}],
    }

    for _ in range(3):
        try:
            async with session.post(rpc_url, json=payload, timeout=12) as resp:
                data = await resp.json()
                value = (data.get("result") or {}).get("value")
                if not value:
                    await asyncio.sleep(1)
                    continue
                info = (
                    (value.get("data") or {})
                    .get("parsed", {})
                    .get("info", {})
                )
                if not info:
                    return None
                mint_disabled = info.get("mintAuthority") is None
                freeze_disabled = info.get("freezeAuthority") is None
                return mint_disabled, freeze_disabled
        except Exception as e:
            scanner_stats["last_error"] = f"Mint check: {e}"
            await asyncio.sleep(1)

    return None

async def fetch_pool_info(session, signature, pool_type):
    rpc_url = f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}"
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getTransaction",
        "params": [
            signature,
            {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0},
        ],
    }

    for _ in range(4):
        try:
            async with session.post(rpc_url, json=payload, timeout=15) as resp:
                data = await resp.json()
                if "error" in data:
                    scanner_stats["last_error"] = f"RPC: {data['error']}"
                    await asyncio.sleep(2)
                    continue

                tx = data.get("result")
                if not tx:
                    await asyncio.sleep(2)
                    continue

                instructions = list(
                    tx.get("transaction", {})
                    .get("message", {})
                    .get("instructions", [])
                )
                for inner in tx.get("meta", {}).get("innerInstructions", []):
                    instructions.extend(inner.get("instructions", []))

                for ix in instructions:
                    prog_id = ix.get("programId")
                    accounts = ix.get("accounts", [])
                    pool_id = token_a = token_b = None

                    if prog_id == RAYDIUM_CPMM and len(accounts) >= 6:
                        pool_id = accounts[3]
                        token_a = accounts[4]
                        token_b = accounts[5]
                    elif prog_id == RAYDIUM_CLMM and len(accounts) >= 5:
                        pool_id = accounts[2]
                        token_a = accounts[3]
                        token_b = accounts[4]
                    elif prog_id == RAYDIUM_V4 and len(accounts) >= 10:
                        pool_id = accounts[4]
                        token_a = accounts[8]
                        token_b = accounts[9]
                    else:
                        continue

                    if token_a == WSOL:
                        token_mint = token_b
                    elif token_b == WSOL:
                        token_mint = token_a
                    else:
                        continue

                    block_time = tx.get("blockTime")
                    age_sec = (
                        max(0, int(time.time()) - int(block_time))
                        if block_time
                        else 0
                    )
                    initial_sol = extract_initial_sol(tx)
                    logs = (tx.get("meta") or {}).get("logMessages") or []
                    lp_locked = any(RAYDIUM_LOCKER in line for line in logs)

                    return token_mint, pool_id, age_sec, pool_type, initial_sol, lp_locked

                return None
        except Exception as e:
            scanner_stats["last_error"] = f"RPC exc: {e}"
            await asyncio.sleep(2)

    return None

async def handle_new_pool(application, session, signature, pool_type):
    if not ACTIVE_CHAT_ID:
        scanner_stats["last_error"] = "CHAT_ID not set"
        return

    info = await fetch_pool_info(session, signature, pool_type)
    if not info:
        return

    token_mint, pool_id, age_sec, p_type, initial_sol, lp_locked = info

    safety = await check_mint_freeze(session, token_mint)
    if not safety:
        return

    mint_disabled, freeze_disabled = safety
    if not mint_disabled or not freeze_disabled:
        scanner_stats["skipped_unsafe"] += 1
        return

    await send_trade_alert(
        application, token_mint, pool_id, age_sec, p_type, initial_sol, lp_locked
    )

async def listen_raydium(application):
    if not HELIUS_API_KEY:
        scanner_stats["ws_status"] = "Stopped (No HELIUS_API_KEY)"
        return

    ws_url = f"wss://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}"
    programs = [
        (1, RAYDIUM_CPMM),
        (2, RAYDIUM_CLMM),
        (3, RAYDIUM_V4),
    ]

    async with aiohttp.ClientSession() as session:
        while True:
            try:
                scanner_stats["ws_status"] = "Connecting..."
                async with websockets.connect(
                    ws_url, ping_interval=20, ping_timeout=20
                ) as ws:
                    for sub_id, prog in programs:
                        sub_msg = {
                            "jsonrpc": "2.0",
                            "id": sub_id,
                            "method": "logsSubscribe",
                            "params": [
                                {"mentions": [prog]},
                                {"commitment": "confirmed"},
                            ],
                        }
                        await ws.send(json.dumps(sub_msg))

                    scanner_stats["ws_status"] = "Connected ✅"
                    print("Raydium CPMM + CLMM + V4 WebSocket connected.", flush=True)

                    async for raw_msg in ws:
                        data = json.loads(raw_msg)
                        if "error" in data:
                            scanner_stats["last_error"] = f"WS error: {data['error']}"
                            continue

                        value = (
                            data.get("params", {})
                            .get("result", {})
                            .get("value", {})
                        )
                        if not value:
                            continue

                        scanner_stats["messages_received"] += 1
                        if value.get("err") is not None:
                            continue

                        logs = value.get("logs", [])
                        pool_type = detect_pool_type(logs)
                        if pool_type:
                            sig = value.get("signature")
                            if sig and sig not in seen_signatures:
                                seen_signatures.add(sig)
                                if len(seen_signatures) > 500:
                                    seen_signatures.clear()
                                scanner_stats["pools_detected"] += 1
                                task = asyncio.create_task(
                                    handle_new_pool(application, session, sig, pool_type)
                                )
                                background_tasks.add(task)
                                task.add_done_callback(background_tasks.discard)
            except Exception as e:
                scanner_stats["ws_status"] = "Disconnected (Reconnecting...)"
                scanner_stats["last_error"] = str(e)
                await asyncio.sleep(5)

async def post_init(application):
    task = asyncio.create_task(listen_raydium(application))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)

def run_bot():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    application = (
        ApplicationBuilder()
        .token(TOKEN)
        .post_init(post_init)
        .build()
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("status", status_cmd))
    application.add_handler(CommandHandler("test", test_cmd))
    application.add_handler(CallbackQueryHandler(handle_button))
    application.run_polling(stop_signals=None)

if __name__ == "__main__":
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
