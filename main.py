import os
import json
import time
import base64
import threading
import asyncio
import aiohttp
import websockets
from flask import Flask
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.hash import Hash
from solders.instruction import Instruction, AccountMeta
from solders.message import MessageV0
from solders.transaction import VersionedTransaction
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or ""
HELIUS_API_KEY = os.getenv("HELIUS_API_KEY", "").strip()
ACTIVE_CHAT_ID = os.getenv("CHAT_ID", "").strip()
WALLET_PRIVATE_KEY = os.getenv("WALLET_PRIVATE_KEY", "").strip()
JUPITER_API_KEY = os.getenv("JUPITER_API_KEY", "").strip()
JUPITER_API_BASE = os.getenv(
    "JUPITER_API_BASE",
    "https://api.jup.ag/swap/v1" if JUPITER_API_KEY else "https://lite-api.jup.ag/swap/v1",
).strip()
RAYDIUM_SWAP_API = "https://transaction-v1.raydium.io"

RAYDIUM_CPMM = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"
RAYDIUM_V4 = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"
RAYDIUM_LOCKER = "LockrWmn6K5twhz3y9w1dQERbmgSaRkfnTeTKbpofwE"
WSOL = "So11111111111111111111111111111111111111112"

SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

MIN_LIQ_SOL = 0.1
MAX_LIQ_SOL = 8.0
TRADE_SOL = 0.0025
MAX_ACTIVE_TRADES = 4
RECLAIM_EVERY_N_TRADES = 4
TP_PCT = 100.0
SL_PCT = -97.0

SLIPPAGE_BPS = 1500
PRIORITY_FEE_LAMPORTS = 50000

WALLET_KEYPAIR = None
if WALLET_PRIVATE_KEY:
    try:
        WALLET_KEYPAIR = Keypair.from_base58_string(WALLET_PRIVATE_KEY)
    except Exception as e:
        print("Invalid WALLET_PRIVATE_KEY:", e, flush=True)

seen_signatures = set()
background_tasks = set()
active_trades = {}
buying_in_progress = 0
completed_trades_since_reclaim = 0
trade_slot_lock = asyncio.Lock()

scanner_stats = {
    "ws_status": "Starting...",
    "messages_received": 0,
    "pools_detected": 0,
    "skipped_liq": 0,
    "skipped_unsafe": 0,
    "skipped_max_trades": 0,
    "auto_buys": 0,
    "completed_trades": 0,
    "last_error": "None",
}

app = Flask(__name__)


@app.route("/")
def home():
    return "Vena Bot Live!"


def rpc_url():
    return f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}"


def jup_headers():
    return {"x-api-key": JUPITER_API_KEY} if JUPITER_API_KEY else {}


def quick_menu_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("💰 Reclaim Rent", callback_data="reclaim:now"),
                InlineKeyboardButton("🗑️ Clear Chat", callback_data="del:now"),
            ]
        ]
    )


async def get_sol_balance(session):
    if not WALLET_KEYPAIR or not HELIUS_API_KEY:
        return None
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getBalance",
        "params": [str(WALLET_KEYPAIR.pubkey())],
    }
    try:
        async with session.post(rpc_url(), json=payload, timeout=12) as resp:
            data = await resp.json()
            lamports = (data.get("result") or {}).get("value", 0)
            return round(lamports / 1e9, 5)
    except Exception:
        return None


async def get_token_raw_balance(session, token_mint):
    if not WALLET_KEYPAIR:
        return 0
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getTokenAccountsByOwner",
        "params": [
            str(WALLET_KEYPAIR.pubkey()),
            {"mint": token_mint},
            {"encoding": "jsonParsed"},
        ],
    }
    try:
        async with session.post(rpc_url(), json=payload, timeout=12) as resp:
            data = await resp.json()
            accounts = (data.get("result") or {}).get("value") or []
            total = 0
            for acc in accounts:
                info = (
                    (acc.get("account") or {})
                    .get("data", {})
                    .get("parsed", {})
                    .get("info", {})
                )
                amt = (info.get("tokenAmount") or {}).get("amount", "0")
                total += int(amt)
            return total
    except Exception:
        return 0


async def get_token_account_pubkey(session, token_mint):
    if not WALLET_KEYPAIR:
        return None
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getTokenAccountsByOwner",
        "params": [
            str(WALLET_KEYPAIR.pubkey()),
            {"mint": token_mint},
            {"encoding": "jsonParsed"},
        ],
    }
    try:
        async with session.post(rpc_url(), json=payload, timeout=12) as resp:
            data = await resp.json()
            accounts = (data.get("result") or {}).get("value") or []
            for acc in accounts:
                info = (
                    (acc.get("account") or {})
                    .get("data", {})
                    .get("parsed", {})
                    .get("info", {})
                )
                amt = int((info.get("tokenAmount") or {}).get("amount", "0"))
                if amt > 0:
                    return acc.get("pubkey")
            if accounts:
                return accounts[0].get("pubkey")
    except Exception:
        pass
    return None


async def find_empty_token_accounts(session):
    if not WALLET_KEYPAIR:
        return []

    owner_str = str(WALLET_KEYPAIR.pubkey())
    active_mints = {t["token_mint"] for t in active_trades.values()}
    empty_accounts = []

    for prog_id in (SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTokenAccountsByOwner",
            "params": [
                owner_str,
                {"programId": prog_id},
                {"encoding": "jsonParsed"},
            ],
        }
        try:
            async with session.post(rpc_url(), json=payload, timeout=15) as resp:
                data = await resp.json()
                accounts = (data.get("result") or {}).get("value") or []
                for acc in accounts:
                    acc_pubkey = acc.get("pubkey")
                    acc_obj = acc.get("account") or {}
                    lamports = int(acc_obj.get("lamports", 0))
                    info = (
                        (acc_obj.get("data") or {})
                        .get("parsed", {})
                        .get("info", {})
                    )
                    if not acc_pubkey or not info:
                        continue

                    amt = (info.get("tokenAmount") or {}).get("amount", "0")
                    state = info.get("state", "")
                    mint = info.get("mint", "")
                    close_auth = info.get("closeAuthority")

                    if amt != "0" or state == "frozen" or mint in active_mints:
                        continue
                    if close_auth and close_auth != owner_str:
                        continue

                    empty_accounts.append((acc_pubkey, prog_id, lamports))
        except Exception as e:
            print("Empty accounts fetch error:", e, flush=True)

    return empty_accounts


async def reclaim_empty_accounts(session):
    if not WALLET_KEYPAIR:
        return 0, 0.0, [], "Wallet connected nahi hai."

    empty_accounts = await find_empty_token_accounts(session)
    if not empty_accounts:
        return 0, 0.0, [], None

    owner_pubkey = WALLET_KEYPAIR.pubkey()
    closed_count = 0
    total_lamports = 0
    tx_sigs = []

    for i in range(0, len(empty_accounts), 15):
        batch = empty_accounts[i : i + 15]
        bh_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getLatestBlockhash",
            "params": [{"commitment": "confirmed"}],
        }
        try:
            async with session.post(rpc_url(), json=bh_payload, timeout=12) as resp:
                bh_data = await resp.json()
                blockhash = (
                    (bh_data.get("result") or {})
                    .get("value", {})
                    .get("blockhash")
                )
                if not blockhash:
                    return closed_count, total_lamports / 1e9, tx_sigs, "Blockhash nahi mila"

            ixs = []
            batch_lamports = 0
            for acc_str, prog_str, lamports in batch:
                ix = Instruction(
                    Pubkey.from_string(prog_str),
                    bytes([9]),
                    [
                        AccountMeta(Pubkey.from_string(acc_str), False, True),
                        AccountMeta(owner_pubkey, False, True),
                        AccountMeta(owner_pubkey, True, False),
                    ],
                )
                ixs.append(ix)
                batch_lamports += lamports

            msg = MessageV0.try_compile(
                payer=owner_pubkey,
                instructions=ixs,
                address_lookup_table_accounts=[],
                recent_blockhash=Hash.from_string(blockhash),
            )
            tx = VersionedTransaction(msg, [WALLET_KEYPAIR])
            tx_b64 = base64.b64encode(bytes(tx)).decode("utf-8")

            send_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "sendTransaction",
                "params": [
                    tx_b64,
                    {"encoding": "base64", "skipPreflight": False, "maxRetries": 3},
                ],
            }
            async with session.post(rpc_url(), json=send_payload, timeout=15) as resp:
                res = await resp.json()
                if "error" in res:
                    return closed_count, total_lamports / 1e9, tx_sigs, str(res["error"])
                sig = res.get("result")
                if sig:
                    tx_sigs.append(sig)
                    closed_count += len(batch)
                    total_lamports += batch_lamports
        except Exception as e:
            return closed_count, total_lamports / 1e9, tx_sigs, str(e)

    return closed_count, round(total_lamports / 1e9, 5), tx_sigs, None


async def on_trade_completed(application, chat_id):
    global completed_trades_since_reclaim
    scanner_stats["completed_trades"] += 1
    completed_trades_since_reclaim += 1

    if completed_trades_since_reclaim < RECLAIM_EVERY_N_TRADES:
        return

    completed_trades_since_reclaim = 0
    await asyncio.sleep(3)

    async with aiohttp.ClientSession() as session:
        count, sol_amt, sigs, err = await reclaim_empty_accounts(session)

    if err and count == 0:
        await application.bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ <b>Auto-Reclaim (4 Trades Complete) Failed:</b> {err}",
            parse_mode="HTML",
        )
    elif count == 0:
        await application.bot.send_message(
            chat_id=chat_id,
            text="🔄 <b>4 Trades Complete!</b> Locker check kiya — koi khaali locker nahi hai ✅",
            parse_mode="HTML",
        )
    else:
        tx_links = "\n".join(
            f"• <a href=\"https://solscan.io/tx/{s}\">Solscan Tx {idx + 1}</a>"
            for idx, s in enumerate(sigs)
        )
        await application.bot.send_message(
            chat_id=chat_id,
            text=(
                f"🔄 <b>4 Trades Complete — Auto-Reclaim Done! ✅</b>\n\n"
                f"<b>Lockers Closed:</b> {count}\n"
                f"<b>Reclaimed SOL:</b> ~{sol_amt} SOL\n\n"
                f"{tx_links}"
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


async def delete_recent_messages(bot, chat_id, from_message_id, count=60):
    start_id = max(1, from_message_id - count + 1)
    msg_ids = list(range(start_id, from_message_id + 1))

    try:
        await bot.delete_messages(chat_id=chat_id, message_ids=msg_ids)
        return
    except Exception:
        pass

    for mid in reversed(msg_ids):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception:
            pass


async def auto_delete_temp_msg(bot, chat_id, message_id, delay=3):
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def sign_and_send_b64_tx(session, tx_b64):
    raw_tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
    signed_tx = VersionedTransaction(raw_tx.message, [WALLET_KEYPAIR])
    signed_b64 = base64.b64encode(bytes(signed_tx)).decode("utf-8")

    rpc_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "sendTransaction",
        "params": [
            signed_b64,
            {"encoding": "base64", "skipPreflight": True, "maxRetries": 3},
        ],
    }
    async with session.post(rpc_url(), json=rpc_payload, timeout=15) as resp:
        res = await resp.json()
        if "error" in res:
            return None, f"RPC send error: {res['error']}"
        return res.get("result"), None


async def get_raydium_quote(session, input_mint, output_mint, raw_amount):
    url = (
        f"{RAYDIUM_SWAP_API}/compute/swap-base-in"
        f"?inputMint={input_mint}"
        f"&outputMint={output_mint}"
        f"&amount={int(raw_amount)}"
        f"&slippageBps={SLIPPAGE_BPS}"
        f"&txVersion=V0"
    )
    try:
        async with session.get(url, timeout=12) as resp:
            if resp.status != 200:
                return None, f"Ray HTTP {resp.status}"
            data = await resp.json()
            if data.get("success") and (data.get("data") or {}).get("outputAmount"):
                return data, None
            return None, f"Ray: {data.get('msg', 'no route')}"
    except Exception as e:
        return None, f"Ray exc: {e}"


async def execute_raydium_swap(session, input_mint, output_mint, raw_amount):
    quote, q_err = await get_raydium_quote(session, input_mint, output_mint, raw_amount)
    if not quote:
        return None, q_err

    is_buy = input_mint == WSOL
    is_sell = output_mint == WSOL
    payload = {
        "computeUnitPriceMicroLamports": str(PRIORITY_FEE_LAMPORTS),
        "swapResponse": quote,
        "txVersion": "V0",
        "wallet": str(WALLET_KEYPAIR.pubkey()),
        "wrapSol": is_buy,
        "unwrapSol": is_sell,
    }
    if not is_buy:
        in_acc = await get_token_account_pubkey(session, input_mint)
        if not in_acc:
            return None, "Ray: token account nahi mila"
        payload["inputAccount"] = in_acc

    try:
        async with session.post(
            f"{RAYDIUM_SWAP_API}/transaction/swap-base-in",
            json=payload,
            timeout=15,
        ) as resp:
            if resp.status != 200:
                return None, f"Ray tx HTTP {resp.status}"
            res = await resp.json()
            if not res.get("success"):
                return None, f"Ray tx: {res.get('msg', 'failed')}"

            tx_data = res.get("data")
            tx_items = (
                tx_data
                if isinstance(tx_data, list)
                else ([tx_data] if isinstance(tx_data, dict) else [])
            )
            if not tx_items:
                return None, "Ray tx blank"

            last_sig = None
            for item in tx_items:
                tx_b64 = item.get("transaction") if isinstance(item, dict) else None
                if not tx_b64:
                    continue
                sig, err = await sign_and_send_b64_tx(session, tx_b64)
                if err:
                    return None, err
                last_sig = sig
            if last_sig:
                return last_sig, None
            return None, "Ray tx missing signature"
    except Exception as e:
        return None, f"Ray swap exc: {e}"


async def get_jupiter_quote(session, input_mint, output_mint, raw_amount):
    url = (
        f"{JUPITER_API_BASE}/quote"
        f"?inputMint={input_mint}"
        f"&outputMint={output_mint}"
        f"&amount={int(raw_amount)}"
        f"&slippageBps={SLIPPAGE_BPS}"
    )
    try:
        async with session.get(url, headers=jup_headers(), timeout=12) as resp:
            if resp.status != 200:
                try:
                    err_json = await resp.json()
                    msg = err_json.get("errorCode") or err_json.get("error") or str(resp.status)
                except Exception:
                    msg = str(resp.status)
                return None, f"Jup: {msg}"
            data = await resp.json()
            if "outAmount" in data:
                return data, None
            return None, f"Jup: {data.get('error', 'no route')}"
    except Exception as e:
        return None, f"Jup exc: {e}"


async def execute_jupiter_swap(session, input_mint, output_mint, raw_amount):
    quote, q_err = await get_jupiter_quote(session, input_mint, output_mint, raw_amount)
    if not quote:
        return None, q_err

    swap_payload = {
        "quoteResponse": quote,
        "userPublicKey": str(WALLET_KEYPAIR.pubkey()),
        "wrapAndUnwrapSol": True,
        "dynamicComputeUnitLimit": True,
        "prioritizationFeeLamports": PRIORITY_FEE_LAMPORTS,
    }
    try:
        async with session.post(
            f"{JUPITER_API_BASE}/swap",
            json=swap_payload,
            headers=jup_headers(),
            timeout=15,
        ) as resp:
            if resp.status != 200:
                return None, f"Jup swap HTTP {resp.status}"
            swap_data = await resp.json()
            swap_tx_b64 = swap_data.get("swapTransaction")
            if not swap_tx_b64:
                return None, "Jup tx blank"

        return await sign_and_send_b64_tx(session, swap_tx_b64)
    except Exception as e:
        return None, f"Jup swap exc: {e}"


async def get_best_out_sol(session, token_mint, raw_bal):
    r_quote, _ = await get_raydium_quote(session, token_mint, WSOL, raw_bal)
    if r_quote:
        return int(r_quote["data"]["outputAmount"]) / 1e9

    j_quote, _ = await get_jupiter_quote(session, token_mint, WSOL, raw_bal)
    if j_quote:
        return int(j_quote["outAmount"]) / 1e9

    return None


async def execute_swap(session, input_mint, output_mint, raw_amount, retries=8, delay=4.5):
    if not WALLET_KEYPAIR:
        return None, "WALLET_PRIVATE_KEY set nahi hai"

    last_ray_err = ""
    last_jup_err = ""

    for attempt in range(retries):
        sig, r_err = await execute_raydium_swap(session, input_mint, output_mint, raw_amount)
        if sig:
            return sig, None
        last_ray_err = r_err or "failed"

        sig, j_err = await execute_jupiter_swap(session, input_mint, output_mint, raw_amount)
        if sig:
            return sig, None
        last_jup_err = j_err or "failed"

        if attempt < retries - 1:
            await asyncio.sleep(delay)

    return None, f"{last_ray_err} | {last_jup_err}"


async def monitor_trade(application, trade_id):
    async with aiohttp.ClientSession() as session:
        while trade_id in active_trades:
            trade = active_trades.get(trade_id)
            if not trade or trade.get("closing"):
                break

            try:
                raw_bal = trade["raw_tokens"]
                if raw_bal <= 0:
                    active_trades.pop(trade_id, None)
                    break

                out_sol = await get_best_out_sol(session, trade["token_mint"], raw_bal)
                if out_sol is None:
                    await asyncio.sleep(4)
                    continue

                cost_basis = trade["entry_sol"]
                pnl_pct = ((out_sol - cost_basis) / cost_basis) * 100.0
                trade["last_pnl"] = round(pnl_pct, 2)
                trade["last_val_sol"] = round(out_sol, 5)

                if pnl_pct >= TP_PCT:
                    sig, err = await execute_swap(
                        session, trade["token_mint"], WSOL, raw_bal, retries=4, delay=2.0
                    )
                    if sig:
                        chat_id = trade["chat_id"]
                        active_trades.pop(trade_id, None)
                        await application.bot.send_message(
                            chat_id=chat_id,
                            text=(
                                f"<b>🚀 TP HIT (+{pnl_pct:.1f}%) — 100% SOLD!</b>\n\n"
                                f"<b>Token:</b> <code>{trade['token_mint']}</code>\n"
                                f"<b>Est. Return:</b> {out_sol:.5f} SOL\n"
                                f"<b>Tx:</b> <a href=\"https://solscan.io/tx/{sig}\">Solscan</a>"
                            ),
                            parse_mode="HTML",
                            disable_web_page_preview=True,
                        )
                        await on_trade_completed(application, chat_id)
                        break
                    else:
                        print("TP sell failed:", err, flush=True)

                elif pnl_pct <= SL_PCT:
                    sig, err = await execute_swap(
                        session, trade["token_mint"], WSOL, raw_bal, retries=4, delay=2.0
                    )
                    if sig:
                        chat_id = trade["chat_id"]
                        active_trades.pop(trade_id, None)
                        await application.bot.send_message(
                            chat_id=chat_id,
                            text=(
                                f"<b>🛑 STOP LOSS HIT ({pnl_pct:.1f}%) — 100% SOLD!</b>\n\n"
                                f"<b>Token:</b> <code>{trade['token_mint']}</code>\n"
                                f"<b>Est. Return:</b> {out_sol:.5f} SOL\n"
                                f"<b>Tx:</b> <a href=\"https://solscan.io/tx/{sig}\">Solscan</a>"
                            ),
                            parse_mode="HTML",
                            disable_web_page_preview=True,
                        )
                        await on_trade_completed(application, chat_id)
                        break
                    else:
                        print("SL sell failed:", err, flush=True)

            except Exception as e:
                print("Monitor error:", e, flush=True)

            await asyncio.sleep(4)


async def auto_buy_pool(
    application, token_mint, pool_id, age_sec, p_type, initial_sol, lp_locked
):
    global buying_in_progress
    if not ACTIVE_CHAT_ID or not WALLET_KEYPAIR:
        return

    async with trade_slot_lock:
        if len(active_trades) + buying_in_progress >= MAX_ACTIVE_TRADES:
            scanner_stats["skipped_max_trades"] += 1
            return
        buying_in_progress += 1

    photon_url = f"https://photon-sol.tinyastro.io/en/lp/{pool_id}"
    lock_text = "Locked ✅" if lp_locked else "Unlocked ⚠️"

    try:
        status_msg = await application.bot.send_message(
            chat_id=ACTIVE_CHAT_ID,
            text=(
                f"⏳ <b>Auto-Buying {TRADE_SOL} SOL ({p_type})...</b>\n\n"
                f"<b>Token:</b>\n<code>{token_mint}</code>\n"
                f"<b>Liquidity:</b> {initial_sol} SOL | <b>Age:</b> {age_sec}s | <b>LP:</b> {lock_text}"
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

        lamports = int(TRADE_SOL * 1e9)
        async with aiohttp.ClientSession() as session:
            sig, err = await execute_swap(
                session, WSOL, token_mint, lamports, retries=8, delay=4.5
            )
            if not sig:
                await status_msg.edit_text(
                    f"❌ <b>Auto-Buy Failed!</b>\nReason: {err}\n\n"
                    f"<b>Token:</b> <code>{token_mint}</code>",
                    parse_mode="HTML",
                )
                return

            raw_tokens = 0
            for _ in range(5):
                await asyncio.sleep(2.5)
                raw_tokens = await get_token_raw_balance(session, token_mint)
                if raw_tokens > 0:
                    break

        if raw_tokens <= 0:
            await status_msg.edit_text(
                f"⚠️ <b>Tx bhej di gayi lekin token balance abhi 0 hai</b>\n"
                f"Tx: <a href=\"https://solscan.io/tx/{sig}\">Solscan pe check karo</a>",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            return

        trade_id = str(int(time.time() * 1000))
        active_trades[trade_id] = {
            "chat_id": ACTIVE_CHAT_ID,
            "token_mint": token_mint,
            "pool_id": pool_id,
            "entry_sol": TRADE_SOL,
            "raw_tokens": raw_tokens,
            "closing": False,
            "last_pnl": 0.0,
        }
        scanner_stats["auto_buys"] += 1

        mon_task = asyncio.create_task(monitor_trade(application, trade_id))
        background_tasks.add(mon_task)
        mon_task.add_done_callback(background_tasks.discard)

        sell_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔴 Manual Sell 100%", callback_data=f"sell:{trade_id}")]]
        )

        await status_msg.edit_text(
            f"<b>✅ AUTO-BUY SUCCESSFUL! ({len(active_trades)}/{MAX_ACTIVE_TRADES})</b>\n\n"
            f"<b>DEX:</b> {p_type}\n"
            f"<b>Token:</b>\n<code>{token_mint}</code>\n\n"
            f"<b>Spent:</b> {TRADE_SOL} SOL | <b>Liq:</b> {initial_sol} SOL\n"
            f"<b>Targets:</b> +{int(TP_PCT)}% (100% TP) | {int(SL_PCT)}% (100% SL)\n\n"
            f"<b>Tx:</b> <a href=\"https://solscan.io/tx/{sig}\">Solscan</a> | "
            f"<a href=\"{photon_url}\">Photon</a>",
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=sell_kb,
        )
    except Exception as e:
        scanner_stats["last_error"] = f"Auto-buy exc: {e}"
    finally:
        async with trade_slot_lock:
            buying_in_progress = max(0, buying_in_progress - 1)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ACTIVE_CHAT_ID
    chat_id = str(update.effective_chat.id)
    if not ACTIVE_CHAT_ID:
        ACTIVE_CHAT_ID = chat_id

    wallet_status = "Connected ✅" if WALLET_KEYPAIR else "Not Connected ⚠️"
    await update.message.reply_text(
        f"Vena Sol Bot Chal Gaya! ✅\n"
        f"Scanner: Raydium (CPMM + V4) [Credit-Saver] ✅\n"
        f"Swap Engine: Raydium Direct + Jupiter Lite\n"
        f"Mode: AUTO-BUY ON ({TRADE_SOL} SOL)\n"
        f"Liquidity Filter: {MIN_LIQ_SOL} - {MAX_LIQ_SOL} SOL\n"
        f"Targets: TP +{int(TP_PCT)}% (100% Sell) | SL {int(SL_PCT)}%\n"
        f"Max Active Trades: {MAX_ACTIVE_TRADES}\n"
        f"Auto-Reclaim: Har {RECLAIM_EVERY_N_TRADES} completed trades par\n"
        f"Wallet: {wallet_status}\n"
        f"Tumhara CHAT_ID: {chat_id}\n\n"
        f"Commands:\n"
        f"/wallet - Wallet address aur SOL balance\n"
        f"/trades - Active trades aur live PnL\n"
        f"/reclaim - Khaali lockers close karke SOL wapas lo\n"
        f"/del - Pichli chats delete karo\n"
        f"/status - Live scanner stats",
        reply_markup=quick_menu_keyboard(),
    )


async def wallet_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not WALLET_KEYPAIR:
        await update.message.reply_text(
            "Wallet connected nahi hai ⚠️\nRender Environment me WALLET_PRIVATE_KEY add karo."
        )
        return

    async with aiohttp.ClientSession() as session:
        bal = await get_sol_balance(session)

    await update.message.reply_text(
        f"<b>Vena Bot Wallet</b>\n\n"
        f"<b>Address:</b>\n<code>{WALLET_KEYPAIR.pubkey()}</code>\n\n"
        f"<b>Balance:</b> {bal if bal is not None else 'Error'} SOL",
        parse_mode="HTML",
        reply_markup=quick_menu_keyboard(),
    )


async def run_reclaim_flow(send_fn, edit_fn):
    if not WALLET_KEYPAIR:
        await send_fn("Wallet connected nahi hai ⚠️")
        return

    status_msg = await send_fn("⏳ Khaali lockers check ho rahe hain...")
    async with aiohttp.ClientSession() as session:
        count, sol_amt, sigs, err = await reclaim_empty_accounts(session)

    if err and count == 0:
        await edit_fn(status_msg, f"❌ Reclaim failed: {err}")
        return

    if count == 0:
        await edit_fn(status_msg, "Koi khaali locker nahi hai ✅")
        return

    tx_links = "\n".join(
        f"• <a href=\"https://solscan.io/tx/{s}\">Solscan Tx {idx + 1}</a>"
        for idx, s in enumerate(sigs)
    )
    await edit_fn(
        status_msg,
        f"<b>✅ Claimed Successfully!</b>\n\n"
        f"<b>Lockers Closed:</b> {count}\n"
        f"<b>Reclaimed SOL:</b> ~{sol_amt} SOL\n\n"
        f"{tx_links}",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def reclaim_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    async def send_fn(text):
        return await update.message.reply_text(text)

    async def edit_fn(msg, text, **kwargs):
        await msg.edit_text(text, **kwargs)

    await run_reclaim_flow(send_fn, edit_fn)


async def del_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    msg_id = update.effective_message.message_id
    await delete_recent_messages(context.bot, chat_id, msg_id, count=60)
    done_msg = await context.bot.send_message(chat_id=chat_id, text="🗑️ Last chats delete ho gayin!")
    task = asyncio.create_task(auto_delete_temp_msg(context.bot, chat_id, done_msg.message_id, 3))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def trades_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not active_trades:
        await update.message.reply_text(
            f"Abhi koi active trade nahi chal rahi. (Next auto-reclaim: {completed_trades_since_reclaim}/{RECLAIM_EVERY_N_TRADES})"
        )
        return

    lines = [f"<b>Active Trades ({len(active_trades)}/{MAX_ACTIVE_TRADES})</b>\n"]
    for tid, t in active_trades.items():
        lines.append(
            f"• <code>{t['token_mint']}</code>\n"
            f"  Entry: {t['entry_sol']} SOL | PnL: <b>{t.get('last_pnl', 0)}%</b>"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"<b>Vena Scanner Status</b>\n\n"
        f"<b>WebSocket:</b> {scanner_stats['ws_status']}\n"
        f"<b>DEXs:</b> Raydium (CPMM + V4) [Credit-Saver]\n"
        f"<b>Swap Engine:</b> Raydium Direct + Jupiter Lite\n"
        f"<b>Liquidity Filter:</b> {MIN_LIQ_SOL} - {MAX_LIQ_SOL} SOL\n"
        f"<b>Auto-Buy Size:</b> {TRADE_SOL} SOL\n"
        f"<b>Targets:</b> TP +{int(TP_PCT)}% | SL {int(SL_PCT)}%\n"
        f"<b>Wallet:</b> {'Connected ✅' if WALLET_KEYPAIR else 'Not Set ⚠️'}\n"
        f"<b>Live Logs Received:</b> {scanner_stats['messages_received']}\n"
        f"<b>New Pools Detected:</b> {scanner_stats['pools_detected']}\n"
        f"<b>Skipped (Liquidity Out of Range):</b> {scanner_stats['skipped_liq']}\n"
        f"<b>Skipped (Mint/Freeze ON):</b> {scanner_stats['skipped_unsafe']}\n"
        f"<b>Skipped (Max 4 Active):</b> {scanner_stats['skipped_max_trades']}\n"
        f"<b>Active Trades:</b> {len(active_trades)}/{MAX_ACTIVE_TRADES}\n"
        f"<b>Completed (Reclaim Counter):</b> {completed_trades_since_reclaim}/{RECLAIM_EVERY_N_TRADES}\n"
        f"<b>Last Error:</b> {scanner_stats['last_error']}",
        parse_mode="HTML",
    )


async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data or ""
    if ":" not in data:
        return

    action, target_id = data.split(":", 1)

    if action == "reclaim":
        async def send_fn(text):
            return await context.bot.send_message(
                chat_id=query.message.chat_id, text=text
            )

        async def edit_fn(msg, text, **kwargs):
            await msg.edit_text(text, **kwargs)

        await run_reclaim_flow(send_fn, edit_fn)
        return

    if action == "del":
        chat_id = query.message.chat_id
        msg_id = query.message.message_id
        await delete_recent_messages(context.bot, chat_id, msg_id, count=60)
        done_msg = await context.bot.send_message(
            chat_id=chat_id, text="🗑️ Last chats delete ho gayin!"
        )
        task = asyncio.create_task(
            auto_delete_temp_msg(context.bot, chat_id, done_msg.message_id, 3)
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    if action == "sell":
        trade = active_trades.get(target_id)
        if not trade:
            await query.edit_message_text("Ye trade pehle hi close ho chuki hai.")
            return

        trade["closing"] = True
        await query.edit_message_text("⏳ Manual Sell execute ho raha hai...")
        async with aiohttp.ClientSession() as session:
            bal = await get_token_raw_balance(session, trade["token_mint"])
            sell_amt = bal if bal > 0 else trade["raw_tokens"]
            sig, err = await execute_swap(
                session, trade["token_mint"], WSOL, sell_amt, retries=4, delay=2.0
            )

        if sig:
            chat_id = trade["chat_id"]
            active_trades.pop(target_id, None)
            await query.edit_message_text(
                f"<b>✅ MANUAL SELL DONE!</b>\n\n"
                f"<b>Token:</b> <code>{trade['token_mint']}</code>\n"
                f"<b>Tx:</b> <a href=\"https://solscan.io/tx/{sig}\">Solscan</a>",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            await on_trade_completed(context.application, chat_id)
        else:
            trade["closing"] = False
            await query.edit_message_text(f"❌ Manual Sell failed: {err}")
        return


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
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getAccountInfo",
        "params": [token_mint, {"encoding": "jsonParsed"}],
    }
    for _ in range(2):
        try:
            async with session.post(rpc_url(), json=payload, timeout=12) as resp:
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
                return (
                    info.get("mintAuthority") is None,
                    info.get("freezeAuthority") is None,
                )
        except Exception as e:
            scanner_stats["last_error"] = f"Mint check: {e}"
            await asyncio.sleep(1)
    return None


async def fetch_pool_info(session, signature, pool_type):
    await asyncio.sleep(1.5)
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getTransaction",
        "params": [
            signature,
            {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1},
        ],
    }
    for _ in range(3):
        try:
            async with session.post(rpc_url(), json=payload, timeout=15) as resp:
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
                        pool_id, token_a, token_b = accounts[3], accounts[4], accounts[5]
                    elif prog_id == RAYDIUM_V4 and len(accounts) >= 10:
                        pool_id, token_a, token_b = accounts[4], accounts[8], accounts[9]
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
        return

    if len(active_trades) + buying_in_progress >= MAX_ACTIVE_TRADES:
        scanner_stats["skipped_max_trades"] += 1
        return

    info = await fetch_pool_info(session, signature, pool_type)
    if not info:
        return

    token_mint, pool_id, age_sec, p_type, initial_sol, lp_locked = info

    if not (MIN_LIQ_SOL <= initial_sol <= MAX_LIQ_SOL):
        scanner_stats["skipped_liq"] += 1
        return

    safety = await check_mint_freeze(session, token_mint)
    if not safety:
        return

    mint_disabled, freeze_disabled = safety
    if not mint_disabled or not freeze_disabled:
        scanner_stats["skipped_unsafe"] += 1
        return

    await auto_buy_pool(
        application, token_mint, pool_id, age_sec, p_type, initial_sol, lp_locked
    )


async def listen_raydium(application):
    if not HELIUS_API_KEY:
        scanner_stats["ws_status"] = "Stopped (No HELIUS_API_KEY)"
        return

    ws_url = f"wss://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}"
    programs = [
        (1, RAYDIUM_CPMM),
        (2, RAYDIUM_V4),
    ]

    async with aiohttp.ClientSession() as session:
        while True:
            try:
                scanner_stats["ws_status"] = "Connecting..."
                async with websockets.connect(
                    ws_url, ping_interval=20, ping_timeout=20
                ) as ws:
                    for sub_id, prog in programs:
                        await ws.send(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": sub_id,
                                    "method": "logsSubscribe",
                                    "params": [
                                        {"mentions": [prog]},
                                        {"commitment": "confirmed"},
                                    ],
                                }
                            )
                        )
                    scanner_stats["ws_status"] = "Connected ✅"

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

                        pool_type = detect_pool_type(value.get("logs", []))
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
    application.add_handler(CommandHandler("wallet", wallet_cmd))
    application.add_handler(CommandHandler("reclaim", reclaim_cmd))
    application.add_handler(CommandHandler("del", del_cmd))
    application.add_handler(CommandHandler("trades", trades_cmd))
    application.add_handler(CommandHandler("status", status_cmd))
    application.add_handler(CallbackQueryHandler(handle_button))
    application.run_polling(stop_signals=None)


if __name__ == "__main__":
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
