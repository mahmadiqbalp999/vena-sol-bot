import os
import json
import time
import threading
import asyncio
import aiohttp
import websockets
from flask import Flask
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "PASTE_YOUR_TOKEN_HERE"
HELIUS_API_KEY = os.getenv("HELIUS_API_KEY", "").strip()
ACTIVE_CHAT_ID = os.getenv("CHAT_ID", "").strip()

RAYDIUM_V4 = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"
WSOL = "So11111111111111111111111111111111111111112"

seen_signatures = set()

app = Flask(__name__)

@app.route('/')
def home():
    return "Vena Bot Live!"

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ACTIVE_CHAT_ID
    chat_id = str(update.effective_chat.id)
    if not ACTIVE_CHAT_ID:
        ACTIVE_CHAT_ID = chat_id

    status = "Raydium Scanner ON ✅" if HELIUS_API_KEY else "HELIUS_API_KEY missing ⚠️"
    await update.message.reply_text(
        f"Vena Sol Bot Chal Gaya! ✅\n"
        f"Status: {status}\n"
        f"Tumhara CHAT_ID: {chat_id}"
    )

async def fetch_pool_info(session, signature):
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
                    if ix.get("programId") == RAYDIUM_V4:
                        accounts = ix.get("accounts", [])
                        if len(accounts) >= 10:
                            pool_id = accounts[4]
                            token_a = accounts[8]
                            token_b = accounts[9]

                            if token_a == WSOL:
                                token_mint = token_b
                            elif token_b == WSOL:
                                token_mint = token_a
                            else:
                                return None

                            block_time = tx.get("blockTime")
                            age_sec = (
                                max(0, int(time.time()) - int(block_time))
                                if block_time
                                else 0
                            )
                            return token_mint, pool_id, age_sec
                return None
        except Exception as e:
            print("RPC error:", e)
            await asyncio.sleep(2)

    return None

async def handle_new_pool(application, session, signature):
    if not ACTIVE_CHAT_ID:
        return

    info = await fetch_pool_info(session, signature)
    if not info:
        return

    token_mint, pool_id, age_sec = info
    photon_url = f"https://photon-sol.tinyastro.io/en/lp/{pool_id}"

    msg = (
        "<b>Naya Raydium Coin Detect Hua!</b>\n\n"
        f"<b>Token Address:</b>\n<code>{token_mint}</code>\n\n"
        f"<b>Pair Age:</b> {age_sec} seconds\n"
        f"<b>Photon:</b> <a href=\"{photon_url}\">Photon pe Dekho</a>"
    )
    try:
        await application.bot.send_message(
            chat_id=ACTIVE_CHAT_ID,
            text=msg,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as e:
        print("Telegram send error:", e)

async def listen_raydium(application):
    if not HELIUS_API_KEY:
        print("HELIUS_API_KEY set nahi hai. Render Environment me add karo.")
        return

    ws_url = f"wss://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}"
    subscribe_msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "logsSubscribe",
        "params": [
            {"mentions": [RAYDIUM_V4]},
            {"commitment": "confirmed"},
        ],
    }

    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with websockets.connect(
                    ws_url, ping_interval=20, ping_timeout=20
                ) as ws:
                    await ws.send(json.dumps(subscribe_msg))
                    print("Raydium WebSocket connected.")

                    async for raw_msg in ws:
                        data = json.loads(raw_msg)
                        value = (
                            data.get("params", {})
                            .get("result", {})
                            .get("value", {})
                        )
                        if not value or value.get("err") is not None:
                            continue

                        logs = value.get("logs", [])
                        if any("initialize2" in line for line in logs):
                            sig = value.get("signature")
                            if sig and sig not in seen_signatures:
                                seen_signatures.add(sig)
                                if len(seen_signatures) > 500:
                                    seen_signatures.clear()
                                asyncio.create_task(
                                    handle_new_pool(application, session, sig)
                                )
            except Exception as e:
                print("WebSocket disconnected, reconnecting in 5s:", e)
                await asyncio.sleep(5)

async def post_init(application):
    asyncio.create_task(listen_raydium(application))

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
    loop.run_until_complete(application.run_polling(stop_signals=None))

if __name__ == "__main__":
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
