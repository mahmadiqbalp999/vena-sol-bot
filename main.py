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

EXCHANGE_ID = "mexc"
SYMBOL = "SOL/USDT"

INITIAL_USDT = 20.0
ORDER_USDT = 2.0
DIP_STEP_PCT = 1.5       # Har -1.5% dip par agla $2 safety order
TP_PCT = 1.5             # Average price se +1.5% upar ALL orders ek saath sell
MAKER_FEE_RATE = 0.0     # MEXC Spot Maker Fee = 0%
MAX_ORDERS = 10          # 10 x $2 = $20 max per cycle
POLL_INTERVAL_SEC = 10

background_tasks = set()
state_lock = asyncio.Lock()

dca_state = {
    "status": "Starting...",
    "last_price": 0.0,
    "usdt_balance": INITIAL_USDT,
    "cycle_num": 1,
    "orders": [],        # list of dicts: num, buy_price, sol_qty, cost_usdt, time
    "total_buys": 0,
    "completed_cycles": 0,
    "realized_profit_usdt": 0.0,
    "scans": 0,
    "last_error": "None",
}

app = Flask(__name__)


@app.route("/")
def home():
    return "Vena MEXC DCA Paper-Bot Live!"


def quick_menu_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 Status", callback_data="status:now"),
                InlineKeyboardButton("📋 Cycle Orders", callback_data="orders:now"),
            ],
            [
                InlineKeyboardButton("🔄 Reset $20", callback_data="reset:now"),
                InlineKeyboardButton("🗑️ Clear Chat", callback_data="del:now"),
            ],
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


def get_cycle_metrics():
    orders = dca_state["orders"]
    price = dca_state["last_price"]
    if not orders:
        return {
            "count": 0,
            "invested": 0.0,
            "sol_qty": 0.0,
            "avg_price": 0.0,
            "tp_price": 0.0,
            "next_buy": 0.0,
            "unreal_pnl": 0.0,
            "unreal_pct": 0.0,
            "total_equity": dca_state["usdt_balance"],
        }

    invested = sum(o["cost_usdt"] for o in orders)
    sol_qty = sum(o["sol_qty"] for o in orders)
    avg_price = invested / sol_qty if sol_qty > 0 else 0.0
    tp_price = avg_price * (1.0 + TP_PCT / 100.0)
    last_buy_price = orders[-1]["buy_price"]
    next_buy = last_buy_price * (1.0 - DIP_STEP_PCT / 100.0)

    sol_value = sol_qty * price if price > 0 else invested
    unreal_pnl = sol_value - invested
    unreal_pct = ((price - avg_price) / avg_price) * 100.0 if (avg_price > 0 and price > 0) else 0.0
    total_equity = dca_state["usdt_balance"] + sol_value

    return {
        "count": len(orders),
        "invested": invested,
        "sol_qty": sol_qty,
        "avg_price": avg_price,
        "tp_price": tp_price,
        "next_buy": next_buy,
        "unreal_pnl": unreal_pnl,
        "unreal_pct": unreal_pct,
        "total_equity": total_equity,
    }


def format_status_text():
    m = get_cycle_metrics()
    price = dca_state["last_price"]

    if m["count"] == 0:
        avg_str = "Waiting..."
        tp_str = "Waiting..."
        nb_str = "Next scan buy"
    else:
        avg_str = f"${m['avg_price']:.4f}"
        tp_str = f"${m['tp_price']:.4f}"
        can_more = m["count"] < MAX_ORDERS and dca_state["usdt_balance"] >= ORDER_USDT - 0.001
        nb_str = f"${m['next_buy']:.4f}" if can_more else "Max Orders Full"

    u_sign = "+" if m["unreal_pnl"] >= 0 else ""
    p_sign = "+" if m["unreal_pct"] >= 0 else ""
    net_total = m["total_equity"] - INITIAL_USDT
    n_sign = "+" if net_total >= 0 else ""

    return (
        f"<b>📈 MEXC SOL/USDT DCA Status (Paper Mode)</b>\n\n"
        f"<b>Engine:</b> {dca_state['status']}\n"
        f"<b>Cycle:</b> #{dca_state['cycle_num']} | <b>Fee:</b> 0% (Maker)\n"
        f"<b>Live SOL Price:</b> <code>${price:.4f}</code>\n\n"
        f"<b>Orders in Cycle:</b> {m['count']}/{MAX_ORDERS} (${m['invested']:.2f} invested)\n"
        f"<b>Average Entry:</b> <code>{avg_str}</code>\n"
        f"<b>All-Sell TP (+{TP_PCT}%):</b> <code>{tp_str}</code>\n"
        f"<b>Next Dip Buy (-{DIP_STEP_PCT}%):</b> <code>{nb_str}</code>\n\n"
        f"<b>Free USDT:</b> ${dca_state['usdt_balance']:.2f}\n"
        f"<b>SOL Held:</b> {m['sol_qty']:.5f} SOL\n"
        f"<b>Current Cycle PnL:</b> {u_sign}${m['unreal_pnl']:.4f} ({p_sign}{m['unreal_pct']:.2f}%)\n"
        f"<b>Realized Profit:</b> <b>+${dca_state['realized_profit_usdt']:.4f}</b> "
        f"({dca_state['completed_cycles']} cycles)\n"
        f"<b>Total Equity:</b> <b>${m['total_equity']:.2f}</b> ({n_sign}${net_total:.4f})\n\n"
        f"<b>Scans:</b> {dca_state['scans']} | <b>Error:</b> {dca_state['last_error']}"
    )


def format_orders_text():
    orders = dca_state["orders"]
    m = get_cycle_metrics()
    if not orders:
        return "Abhi koi active DCA order nahi hai."

    lines = [
        f"<b>📋 Cycle #{dca_state['cycle_num']} Orders ({len(orders)}/{MAX_ORDERS})</b>",
        f"<b>Live:</b> <code>${dca_state['last_price']:.4f}</code> | "
        f"<b>Avg:</b> <code>${m['avg_price']:.4f}</code> | "
        f"<b>TP:</b> <code>${m['tp_price']:.4f}</code>\n",
    ]
    for o in orders:
        tag = "Base" if o["num"] == 1 else f"SO#{o['num'] - 1}"
        lines.append(
            f"• <b>{tag}</b> | Buy: <code>${o['buy_price']:.4f}</code> | "
            f"${o['cost_usdt']:.2f} ({o['sol_qty']:.5f} SOL)"
        )
    return "\n".join(lines)


async def notify(application, text):
    if not ACTIVE_CHAT_ID:
        return
    try:
        await application.bot.send_message(
            chat_id=ACTIVE_CHAT_ID,
            text=text,
            parse_mode="HTML",
            reply_markup=quick_menu_keyboard(),
        )
    except Exception as e:
        dca_state["last_error"] = f"TG: {str(e)[:60]}"


def execute_paper_buy(price):
    cost = ORDER_USDT
    net_usdt = cost * (1.0 - MAKER_FEE_RATE)
    sol_qty = net_usdt / price
    order_num = len(dca_state["orders"]) + 1

    dca_state["usdt_balance"] = round(dca_state["usdt_balance"] - cost, 6)
    dca_state["total_buys"] += 1

    order = {
        "num": order_num,
        "buy_price": price,
        "sol_qty": sol_qty,
        "cost_usdt": cost,
        "time": time.time(),
    }
    dca_state["orders"].append(order)
    return order


async def run_dca_engine(application):
    ex = ccxt.mexc({"enableRateLimit": True, "timeout": 12000})
    dca_state["status"] = "Connecting to MEXC..."

    try:
        while True:
            try:
                ticker = await ex.fetch_ticker(SYMBOL)
                price = float(ticker.get("last") or ticker.get("bid") or 0.0)
                if price <= 0:
                    await asyncio.sleep(POLL_INTERVAL_SEC)
                    continue

                dca_state["status"] = "Running ✅ (MEXC Live)"
                dca_state["last_price"] = price
                dca_state["scans"] += 1
                dca_state["last_error"] = "None"

                alert_msg = None

                async with state_lock:
                    m = get_cycle_metrics()

                    # 1. Check ALL-SELL Take Profit (+1.5% above Average Entry)
                    if m["count"] > 0 and price >= m["tp_price"]:
                        gross_usdt = m["sol_qty"] * price
                        net_usdt = gross_usdt * (1.0 - MAKER_FEE_RATE)
                        profit = net_usdt - m["invested"]
                        pct_gain = (profit / m["invested"]) * 100.0 if m["invested"] > 0 else 0.0

                        dca_state["usdt_balance"] = round(
                            dca_state["usdt_balance"] + net_usdt, 6
                        )
                        dca_state["completed_cycles"] += 1
                        dca_state["realized_profit_usdt"] = round(
                            dca_state["realized_profit_usdt"] + profit, 6
                        )
                        finished_cycle = dca_state["cycle_num"]
                        dca_state["cycle_num"] += 1
                        dca_state["orders"] = []

                        alert_msg = (
                            f"🟢 <b>DCA TP HIT — Cycle #{finished_cycle} CLOSED! (+{pct_gain:.2f}%)</b>\n\n"
                            f"<b>Pair:</b> <code>{SYMBOL}</code> (MEXC Paper)\n"
                            f"<b>Orders Closed:</b> {m['count']} (${m['invested']:.2f} total)\n"
                            f"<b>Avg Buy:</b> <code>${m['avg_price']:.4f}</code> → "
                            f"<b>Sell:</b> <code>${price:.4f}</code>\n"
                            f"<b>Cycle Profit:</b> <b>+${profit:.4f}</b> (0% Fee)\n\n"
                            f"💰 <b>Total Realized:</b> +${dca_state['realized_profit_usdt']:.4f} "
                            f"({dca_state['completed_cycles']} cycles)\n"
                            f"💵 <b>Free USDT:</b> ${dca_state['usdt_balance']:.2f}\n"
                            f"<i>Agle scan me naya Cycle #{dca_state['cycle_num']} shuru hoga.</i>"
                        )

                    # 2. Start Fresh Cycle (Base Order)
                    elif m["count"] == 0 and dca_state["usdt_balance"] >= ORDER_USDT - 0.001:
                        order = execute_paper_buy(price)
                        nm = get_cycle_metrics()
                        alert_msg = (
                            f"🔵 <b>DCA BASE BUY — Cycle #{dca_state['cycle_num']}</b>\n\n"
                            f"<b>Pair:</b> <code>{SYMBOL}</code> (MEXC Paper)\n"
                            f"<b>Buy Price:</b> <code>${order['buy_price']:.4f}</code>\n"
                            f"<b>Amount:</b> ${ORDER_USDT:.2f} ({order['sol_qty']:.5f} SOL)\n"
                            f"<b>TP Target (+{TP_PCT}%):</b> <code>${nm['tp_price']:.4f}</code>\n"
                            f"<b>Next Dip Buy (-{DIP_STEP_PCT}%):</b> <code>${nm['next_buy']:.4f}</code>\n"
                            f"<b>Orders:</b> 1/{MAX_ORDERS}"
                        )

                    # 3. Safety Order on -1.5% Dip
                    elif (
                        0 < m["count"] < MAX_ORDERS
                        and dca_state["usdt_balance"] >= ORDER_USDT - 0.001
                        and price <= m["next_buy"]
                    ):
                        order = execute_paper_buy(price)
                        nm = get_cycle_metrics()
                        nb_str = (
                            f"${nm['next_buy']:.4f}"
                            if nm["count"] < MAX_ORDERS
                            else "Max Reached"
                        )
                        alert_msg = (
                            f"🟡 <b>DCA SAFETY BUY #{order['num'] - 1} — Cycle #{dca_state['cycle_num']}</b>\n\n"
                            f"<b>Pair:</b> <code>{SYMBOL}</code> (MEXC Paper)\n"
                            f"<b>Dip Buy Price:</b> <code>${order['buy_price']:.4f}</code> (${ORDER_USDT:.2f})\n"
                            f"<b>Total Invested:</b> ${nm['invested']:.2f} ({nm['count']}/{MAX_ORDERS})\n"
                            f"<b>New Avg Entry:</b> <code>${nm['avg_price']:.4f}</code>\n"
                            f"<b>New All-Sell TP (+{TP_PCT}%):</b> <code>${nm['tp_price']:.4f}</code>\n"
                            f"<b>Next Dip Buy:</b> <code>{nb_str}</code>"
                        )

                if alert_msg:
                    await notify(application, alert_msg)

            except Exception as e:
                dca_state["last_error"] = str(e)[:90]
                dca_state["status"] = "Reconnecting..."

            await asyncio.sleep(POLL_INTERVAL_SEC)
    finally:
        try:
            await ex.close()
        except Exception:
            pass


async def reset_paper_wallet():
    async with state_lock:
        dca_state["usdt_balance"] = INITIAL_USDT
        dca_state["cycle_num"] = 1
        dca_state["orders"] = []
        dca_state["total_buys"] = 0
        dca_state["completed_cycles"] = 0
        dca_state["realized_profit_usdt"] = 0.0


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ACTIVE_CHAT_ID
    chat_id = str(update.effective_chat.id)
    if not ACTIVE_CHAT_ID:
        ACTIVE_CHAT_ID = chat_id

    await update.message.reply_text(
        f"Vena MEXC DCA Bot (Paper Mode) Live! ✅\n\n"
        f"Exchange: MEXC (0% Maker Fee)\n"
        f"Pair: {SYMBOL}\n"
        f"Virtual Wallet: ${INITIAL_USDT:.2f}\n"
        f"Order Size: ${ORDER_USDT:.2f} x {MAX_ORDERS} Orders\n"
        f"Dip Step: -{DIP_STEP_PCT}% | All-Sell TP: +{TP_PCT}% (on Avg Price)\n"
        f"Tumhara CHAT_ID: {chat_id}\n\n"
        f"Commands:\n"
        f"/status - Live price, average entry, TP aur profit\n"
        f"/orders - Current cycle ke saare buys\n"
        f"/reset - Virtual $20 wallet reset karo\n"
        f"/del - Pichli chats delete karo",
        reply_markup=quick_menu_keyboard(),
    )


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        format_status_text(),
        parse_mode="HTML",
        reply_markup=quick_menu_keyboard(),
    )


async def orders_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        format_orders_text(),
        parse_mode="HTML",
        reply_markup=quick_menu_keyboard(),
    )


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await reset_paper_wallet()
    await update.message.reply_text(
        "🔄 Virtual wallet $20.00 par reset ho gaya! Agle 10 sec me fresh Cycle #1 start hoga.",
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

    if action == "status":
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=format_status_text(),
            parse_mode="HTML",
            reply_markup=quick_menu_keyboard(),
        )
    elif action == "orders":
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=format_orders_text(),
            parse_mode="HTML",
            reply_markup=quick_menu_keyboard(),
        )
    elif action == "reset":
        await reset_paper_wallet()
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text="🔄 Virtual wallet $20.00 par reset ho gaya!",
            reply_markup=quick_menu_keyboard(),
        )
    elif action == "del":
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


async def post_init(application):
    task = asyncio.create_task(run_dca_engine(application))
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
    application.add_handler(CommandHandler("orders", orders_cmd))
    application.add_handler(CommandHandler("reset", reset_cmd))
    application.add_handler(CommandHandler("del", del_cmd))
    application.add_handler(CallbackQueryHandler(handle_button))
    application.run_polling(stop_signals=None)


if __name__ == "__main__":
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
