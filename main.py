import os
import time
import threading
import asyncio
import ccxt.async_support as ccxt
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or ""
ACTIVE_CHAT_ID = os.getenv("CHAT_ID", "").strip()

EXCHANGE_IDS = ["binance", "bybit", "mexc", "kucoin", "gateio", "okx", "bitget"]

SYMBOLS = [
    "SOL/USDT",
    "XRP/USDT",
    "DOGE/USDT",
    "SUI/USDT",
    "NEAR/USDT",
    "FET/USDT",
    "PEPE/USDT",
    "WIF/USDT",
    "ARB/USDT",
    "OP/USDT",
    "AVAX/USDT",
    "LINK/USDT",
    "ADA/USDT",
    "TON/USDT",
    "TRX/USDT",
]

SIM_TRADE_USDT = 100.0
MIN_NET_PROFIT_PCT = 0.30
DEFAULT_TAKER_FEE = 0.001
SCAN_INTERVAL_SEC = 12
ALERT_COOLDOWN_SEC = 120

background_tasks = set()
last_alert_time = {}

bot_stats = {
    "status": "Starting...",
    "active_exchanges": [],
    "blocked_exchanges": [],
    "scans_completed": 0,
    "sim_trades": 0,
    "total_virtual_profit_usdt": 0.0,
    "best_net_pct": 0.0,
    "last_opportunity": "None",
    "last_error": "None",
}

app = Flask(__name__)


@app.route("/")
def home():
    return "Vena Arbitrage Paper-Bot Live!"


def quick_menu_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 Paper Stats", callback_data="stats:now"),
                InlineKeyboardButton("🗑️ Clear Chat", callback_data="del:now"),
            ]
        ]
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


async def init_exchanges():
    working = {}
    blocked = []

    for ex_id in EXCHANGE_IDS:
        ex_class = getattr(ccxt, ex_id, None)
        if not ex_class:
            continue
        ex = ex_class({"enableRateLimit": True, "timeout": 12000})
        try:
            await ex.load_markets()
            working[ex_id] = ex
        except Exception as e:
            blocked.append(f"{ex_id} ({str(e)[:40]})")
            try:
                await ex.close()
            except Exception:
                pass

    bot_stats["active_exchanges"] = list(working.keys())
    bot_stats["blocked_exchanges"] = blocked
    return working


async def fetch_exchange_tickers(ex_id, ex):
    valid_syms = [s for s in SYMBOLS if s in ex.markets]
    if not valid_syms:
        return ex_id, {}
    try:
        tickers = await ex.fetch_tickers(valid_syms)
        return ex_id, tickers
    except Exception:
        return ex_id, {}


def calc_effective_price(levels, target_usdt):
    """Order book levels [[price, amount], ...] par target_usdt ki average fill price."""
    if not levels:
        return None
    remaining_usdt = target_usdt
    total_qty = 0.0
    total_cost = 0.0

    for price, qty in levels:
        if price <= 0 or qty <= 0:
            continue
        level_usdt = price * qty
        if level_usdt >= remaining_usdt:
            take_qty = remaining_usdt / price
            total_qty += take_qty
            total_cost += remaining_usdt
            remaining_usdt = 0.0
            break
        else:
            total_qty += qty
            total_cost += level_usdt
            remaining_usdt -= level_usdt

    if remaining_usdt > 0.01 or total_qty <= 0:
        return None
    return total_cost / total_qty


def get_taker_fee(ex, symbol):
    try:
        market = ex.markets.get(symbol) or {}
        fee = market.get("taker")
        if fee is not None and 0 <= float(fee) <= 0.01:
            return float(fee)
    except Exception:
        pass
    return DEFAULT_TAKER_FEE


async def verify_and_simulate(application, exchanges, symbol, buy_ex_id, sell_ex_id):
    buy_ex = exchanges[buy_ex_id]
    sell_ex = exchanges[sell_ex_id]

    try:
        buy_ob, sell_ob = await asyncio.gather(
            buy_ex.fetch_order_book(symbol, limit=10),
            sell_ex.fetch_order_book(symbol, limit=10),
        )
    except Exception:
        return

    avg_buy = calc_effective_price(buy_ob.get("asks") or [], SIM_TRADE_USDT)
    avg_sell = calc_effective_price(sell_ob.get("bids") or [], SIM_TRADE_USDT)
    if not avg_buy or not avg_sell or avg_buy <= 0:
        return

    gross_pct = ((avg_sell - avg_buy) / avg_buy) * 100.0
    buy_fee = get_taker_fee(buy_ex, symbol)
    sell_fee = get_taker_fee(sell_ex, symbol)
    total_fee_pct = (buy_fee + sell_fee) * 100.0
    net_pct = gross_pct - total_fee_pct

    if net_pct < MIN_NET_PROFIT_PCT:
        return

    pair_key = f"{symbol}:{buy_ex_id}:{sell_ex_id}"
    now = time.time()
    if now - last_alert_time.get(pair_key, 0) < ALERT_COOLDOWN_SEC:
        return
    last_alert_time[pair_key] = now

    virtual_profit = SIM_TRADE_USDT * (net_pct / 100.0)
    bot_stats["sim_trades"] += 1
    bot_stats["total_virtual_profit_usdt"] += virtual_profit
    if net_pct > bot_stats["best_net_pct"]:
        bot_stats["best_net_pct"] = round(net_pct, 3)
    bot_stats["last_opportunity"] = (
        f"{symbol} ({buy_ex_id.upper()} -> {sell_ex_id.upper()} | +{net_pct:.2f}%)"
    )

    if not ACTIVE_CHAT_ID:
        return

    text = (
        f"⚡ <b>PAPER ARBITRAGE FOUND!</b>\n\n"
        f"<b>Coin:</b> <code>{symbol}</code>\n"
        f"<b>Buy on:</b> {buy_ex_id.upper()} @ <code>${avg_buy:.6f}</code>\n"
        f"<b>Sell on:</b> {sell_ex_id.upper()} @ <code>${avg_sell:.6f}</code>\n\n"
        f"<b>Gross Spread:</b> +{gross_pct:.2f}%\n"
        f"<b>Est. Fees:</b> -{total_fee_pct:.2f}%\n"
        f"<b>Net Profit:</b> <b>+{net_pct:.2f}%</b>\n\n"
        f"💵 <b>Simulated Trade (${int(SIM_TRADE_USDT)}):</b> +${virtual_profit:.2f}\n"
        f"📈 <b>Total Virtual PnL ({bot_stats['sim_trades']} trades):</b> "
        f"+${bot_stats['total_virtual_profit_usdt']:.2f}"
    )

    try:
        await application.bot.send_message(
            chat_id=ACTIVE_CHAT_ID,
            text=text,
            parse_mode="HTML",
            reply_markup=quick_menu_keyboard(),
        )
    except Exception as e:
        bot_stats["last_error"] = f"TG send: {e}"


async def scan_arbitrage(application):
    bot_stats["status"] = "Connecting to exchanges..."
    exchanges = await init_exchanges()

    if len(exchanges) < 2:
        bot_stats["status"] = "Error: Less than 2 exchanges connected"
        return

    bot_stats["status"] = f"Running ✅ ({len(exchanges)} Exchanges)"

    while True:
        try:
            tasks = [
                fetch_exchange_tickers(ex_id, ex) for ex_id, ex in exchanges.items()
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            prices_by_symbol = {s: [] for s in SYMBOLS}
            for item in results:
                if isinstance(item, Exception):
                    continue
                ex_id, tickers = item
                for sym, t in tickers.items():
                    if sym not in prices_by_symbol:
                        continue
                    ask = t.get("ask")
                    bid = t.get("bid")
                    if ask and bid and ask > 0 and bid > 0:
                        prices_by_symbol[sym].append((ex_id, float(ask), float(bid)))

            verify_tasks = []
            for sym, entries in prices_by_symbol.items():
                if len(entries) < 2:
                    continue
                best_buy = min(entries, key=lambda x: x[1])
                best_sell = max(entries, key=lambda x: x[2])

                if best_buy[0] == best_sell[0]:
                    continue

                raw_spread_pct = ((best_sell[2] - best_buy[1]) / best_buy[1]) * 100.0
                if raw_spread_pct >= (MIN_NET_PROFIT_PCT + 0.15):
                    verify_tasks.append(
                        verify_and_simulate(
                            application, exchanges, sym, best_buy[0], best_sell[0]
                        )
                    )

            if verify_tasks:
                await asyncio.gather(*verify_tasks, return_exceptions=True)

            bot_stats["scans_completed"] += 1
        except Exception as e:
            bot_stats["last_error"] = str(e)[:120]

        await asyncio.sleep(SCAN_INTERVAL_SEC)


def format_stats_text():
    return (
        f"<b>📊 Paper-Trading Arbitrage Stats</b>\n\n"
        f"<b>Mode:</b> Simulation Only (No Real Money)\n"
        f"<b>Virtual Trade Size:</b> ${int(SIM_TRADE_USDT)}\n"
        f"<b>Min Net Profit Filter:</b> +{MIN_NET_PROFIT_PCT}%\n\n"
        f"<b>Simulated Trades:</b> {bot_stats['sim_trades']}\n"
        f"<b>Total Virtual Profit:</b> +${bot_stats['total_virtual_profit_usdt']:.2f}\n"
        f"<b>Best Net Spread:</b> +{bot_stats['best_net_pct']}%\n"
        f"<b>Last Opportunity:</b> {bot_stats['last_opportunity']}"
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ACTIVE_CHAT_ID
    chat_id = str(update.effective_chat.id)
    if not ACTIVE_CHAT_ID:
        ACTIVE_CHAT_ID = chat_id

    active_str = (
        ", ".join(x.upper() for x in bot_stats["active_exchanges"]) or "Loading..."
    )
    await update.message.reply_text(
        f"Vena Arbitrage Bot (Paper Mode) Live! ✅\n\n"
        f"Mode: Simulation Only (Zero Real Money)\n"
        f"Active Exchanges: {active_str}\n"
        f"Coins Tracked: {len(SYMBOLS)}\n"
        f"Virtual Trade Size: ${int(SIM_TRADE_USDT)}\n"
        f"Min Net Profit (After Fees): +{MIN_NET_PROFIT_PCT}%\n"
        f"Tumhara CHAT_ID: {chat_id}\n\n"
        f"Commands:\n"
        f"/stats - Virtual profit aur simulated trades\n"
        f"/status - Live scanner aur exchange status\n"
        f"/del - Pichli chats delete karo",
        reply_markup=quick_menu_keyboard(),
    )


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        format_stats_text(),
        parse_mode="HTML",
        reply_markup=quick_menu_keyboard(),
    )


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    active_str = ", ".join(x.upper() for x in bot_stats["active_exchanges"]) or "None"
    blocked_str = (
        ", ".join(bot_stats["blocked_exchanges"])
        if bot_stats["blocked_exchanges"]
        else "None"
    )
    await update.message.reply_text(
        f"<b>Vena Arbitrage Scanner Status</b>\n\n"
        f"<b>Engine:</b> {bot_stats['status']}\n"
        f"<b>Active Exchanges:</b> {active_str}\n"
        f"<b>Skipped/Blocked:</b> {blocked_str}\n"
        f"<b>Coins Scanned:</b> {len(SYMBOLS)}\n"
        f"<b>Total Scans:</b> {bot_stats['scans_completed']}\n"
        f"<b>Simulated Trades:</b> {bot_stats['sim_trades']}\n"
        f"<b>Last Error:</b> {bot_stats['last_error']}",
        parse_mode="HTML",
        reply_markup=quick_menu_keyboard(),
    )


async def del_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    msg_id = update.effective_message.message_id
    await delete_recent_messages(context.bot, chat_id, msg_id, count=60)
    done_msg = await context.bot.send_message(
        chat_id=chat_id, text="🗑️ Last chats delete ho gayin!"
    )
    task = asyncio.create_task(
        auto_delete_temp_msg(context.bot, chat_id, done_msg.message_id, 3)
    )
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data or ""
    if ":" not in data:
        return
    action, _ = data.split(":", 1)

    if action == "stats":
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=format_stats_text(),
            parse_mode="HTML",
            reply_markup=quick_menu_keyboard(),
        )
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


async def post_init(application):
    task = asyncio.create_task(scan_arbitrage(application))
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
    application.add_handler(CommandHandler("stats", stats_cmd))
    application.add_handler(CommandHandler("status", status_cmd))
    application.add_handler(CommandHandler("del", del_cmd))
    application.add_handler(CallbackQueryHandler(handle_button))
    application.run_polling(stop_signals=None)


if __name__ == "__main__":
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
