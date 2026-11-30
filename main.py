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
GRID_STEP_PCT = 1.5      # Har 1.5% dip par buy, aur +1.5% upar individual sell
MAKER_FEE_RATE = 0.0     # MEXC Spot Maker (Limit) Fee = 0%
MAX_LEVELS = 10          # 10 x $2 = $20
POLL_INTERVAL_SEC = 10

background_tasks = set()
state_lock = asyncio.Lock()

grid_state = {
    "status": "Starting...",
    "last_price": 0.0,
    "usdt_balance": INITIAL_USDT,
    "open_positions": [],  # list of dicts: id, buy_price, sol_qty, target_sell, cost_usdt
    "next_level_id": 1,
    "total_buys": 0,
    "completed_sells": 0,
    "realized_profit_usdt": 0.0,
    "scans": 0,
    "last_error": "None",
}

app = Flask(__name__)


@app.route("/")
def home():
    return "Vena MEXC Spot Grid Paper-Bot Live!"


def quick_menu_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 Status", callback_data="status:now"),
                InlineKeyboardButton("🧱 Open Grid", callback_data="grid:now"),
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


def calc_next_buy_price():
    positions = grid_state["open_positions"]
    if not positions:
        return None
    lowest_buy = min(p["buy_price"] for p in positions)
    return lowest_buy * (1.0 - GRID_STEP_PCT / 100.0)


def calc_next_sell_price():
    positions = grid_state["open_positions"]
    if not positions:
        return None
    return min(p["target_sell"] for p in positions)


def calc_portfolio_metrics():
    price = grid_state["last_price"]
    positions = grid_state["open_positions"]
    invested = sum(p["cost_usdt"] for p in positions)
    sol_held = sum(p["sol_qty"] for p in positions)
    sol_value = sol_held * price if price > 0 else invested
    unrealized_pnl = sol_value - invested
    total_equity = grid_state["usdt_balance"] + sol_value
    return invested, sol_held, unrealized_pnl, total_equity


def format_status_text():
    invested, sol_held, unreal_pnl, total_equity = calc_portfolio_metrics()
    next_buy = calc_next_buy_price()
    next_sell = calc_next_sell_price()

    next_buy_str = (
        f"${next_buy:.4f}"
        if (next_buy and len(grid_state["open_positions"]) < MAX_LEVELS and grid_state["usdt_balance"] >= ORDER_USDT - 0.001)
        else "Max Levels Full"
    )
    next_sell_str = f"${next_sell:.4f}" if next_sell else "Waiting..."

    unreal_sign = "+" if unreal_pnl >= 0 else ""
    total_net = total_equity - INITIAL_USDT
    net_sign = "+" if total_net >= 0 else ""

    return (
        f"<b>🧱 MEXC Spot Grid Status (Paper Mode)</b>\n\n"
        f"<b>Engine:</b> {grid_state['status']}\n"
        f"<b>Pair:</b> <code>{SYMBOL}</code> | <b>Fee:</b> 0% (Maker)\n"
        f"<b>Live Price:</b> <code>${grid_state['last_price']:.4f}</code>\n\n"
        f"<b>Next Buy Trigger:</b> <code>{next_buy_str}</code>\n"
        f"<b>Next Sell Target:</b> <code>{next_sell_str}</code>\n"
        f"<b>Open Levels:</b> {len(grid_state['open_positions'])}/{MAX_LEVELS}\n\n"
        f"<b>Free USDT:</b> ${grid_state['usdt_balance']:.2f}\n"
        f"<b>In SOL:</b> {sol_held:.5f} SOL (${invested:.2f} cost)\n"
        f"<b>Realized Profit:</b> <b>+${grid_state['realized_profit_usdt']:.4f}</b> ({grid_state['completed_sells']} sells)\n"
        f"<b>Unrealized PnL:</b> {unreal_sign}${unreal_pnl:.4f}\n"
        f"<b>Total Equity:</b> <b>${total_equity:.2f}</b> ({net_sign}${total_net:.4f})\n\n"
        f"<b>Scans:</b> {grid_state['scans']} | <b>Error:</b> {grid_state['last_error']}"
    )


def format_grid_text():
    positions = grid_state["open_positions"]
    price = grid_state["last_price"]
    if not positions:
        return "Abhi koi open grid level nahi hai."

    lines = [
        f"<b>🧱 Open Grid Levels ({len(positions)}/{MAX_LEVELS})</b>\n"
        f"<b>Live SOL:</b> <code>${price:.4f}</code>\n"
    ]
    sorted_pos = sorted(positions, key=lambda x: x["buy_price"], reverse=True)
    for p in sorted_pos:
        pnl_pct = ((price - p["buy_price"]) / p["buy_price"]) * 100.0 if price > 0 else 0.0
        sign = "+" if pnl_pct >= 0 else ""
        lines.append(
            f"• <b>L#{p['id']}</b> | Buy: <code>${p['buy_price']:.3f}</code> → "
            f"TP: <code>${p['target_sell']:.3f}</code> ({sign}{pnl_pct:.2f}%)"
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
        grid_state["last_error"] = f"TG: {str(e)[:60]}"


def execute_paper_buy(price, reason="Grid Dip"):
    cost = ORDER_USDT
    fee = cost * MAKER_FEE_RATE
    net_usdt = cost - fee
    sol_qty = net_usdt / price
    target_sell = price * (1.0 + GRID_STEP_PCT / 100.0)

    level_id = grid_state["next_level_id"]
    grid_state["next_level_id"] += 1
    grid_state["usdt_balance"] = round(grid_state["usdt_balance"] - cost, 6)
    grid_state["total_buys"] += 1

    pos = {
        "id": level_id,
        "buy_price": price,
        "sol_qty": sol_qty,
        "target_sell": target_sell,
        "cost_usdt": cost,
        "time": time.time(),
    }
    grid_state["open_positions"].append(pos)
    return pos, reason


async def run_grid_engine(application):
    ex = ccxt.mexc({"enableRateLimit": True, "timeout": 12000})
    grid_state["status"] = "Connecting to MEXC..."

    try:
        while True:
            try:
                ticker = await ex.fetch_ticker(SYMBOL)
                price = float(ticker.get("last") or ticker.get("bid") or 0.0)
                if price <= 0:
                    await asyncio.sleep(POLL_INTERVAL_SEC)
                    continue

                grid_state["status"] = "Running ✅ (MEXC Live)"
                grid_state["last_price"] = price
                grid_state["scans"] += 1
                grid_state["last_error"] = "None"

                alerts_to_send = []

                async with state_lock:
                    # 1. Check Individual Grid Sells (+1.5% TP)
                    remaining = []
                    for pos in grid_state["open_positions"]:
                        if price >= pos["target_sell"]:
                            sell_price = price
                            gross_usdt = pos["sol_qty"] * sell_price
                            net_usdt = gross_usdt * (1.0 - MAKER_FEE_RATE)
                            profit = net_usdt - pos["cost_usdt"]

                            grid_state["usdt_balance"] = round(
                                grid_state["usdt_balance"] + net_usdt, 6
                            )
                            grid_state["completed_sells"] += 1
                            grid_state["realized_profit_usdt"] = round(
                                grid_state["realized_profit_usdt"] + profit, 6
                            )

                            pct_gain = (profit / pos["cost_usdt"]) * 100.0
                            alerts_to_send.append(
                                f"🟢 <b>GRID SELL — L#{pos['id']} (+{pct_gain:.2f}%)</b>\n\n"
                                f"<b>Pair:</b> <code>{SYMBOL}</code> (MEXC Paper)\n"
                                f"<b>Buy:</b> <code>${pos['buy_price']:.4f}</code> → "
                                f"<b>Sell:</b> <code>${sell_price:.4f}</code>\n"
                                f"<b>Trade Profit:</b> <b>+${profit:.4f}</b> (0% Fee)\n"
                                f"<b>Total Realized:</b> +${grid_state['realized_profit_usdt']:.4f} "
                                f"({grid_state['completed_sells']} sells)\n"
                                f"<b>Free USDT:</b> ${grid_state['usdt_balance']:.2f}"
                            )
                        else:
                            remaining.append(pos)

                    grid_state["open_positions"] = remaining

                    # 2. Check Buy Conditions
                    open_cnt = len(grid_state["open_positions"])
                    can_buy = (
                        open_cnt < MAX_LEVELS
                        and grid_state["usdt_balance"] >= ORDER_USDT - 0.001
                    )

                    if can_buy:
                        if open_cnt == 0:
                            # First entry or trailing up after all levels sold
                            pos, reason = execute_paper_buy(price, "Fresh Grid Start")
                            alerts_to_send.append(
                                f"🔵 <b>GRID BUY — L#{pos['id']} ({reason})</b>\n\n"
                                f"<b>Pair:</b> <code>{SYMBOL}</code> (MEXC Paper)\n"
                                f"<b>Buy Price:</b> <code>${pos['buy_price']:.4f}</code>\n"
                                f"<b>Amount:</b> ${ORDER_USDT:.2f} ({pos['sol_qty']:.5f} SOL)\n"
                                f"<b>Sell Target (+{GRID_STEP_PCT}%):</b> <code>${pos['target_sell']:.4f}</code>\n"
                                f"<b>Next Dip Buy (-{GRID_STEP_PCT}%):</b> "
                                f"<code>${calc_next_buy_price():.4f}</code>\n"
                                f"<b>Open Levels:</b> {len(grid_state['open_positions'])}/{MAX_LEVELS}"
                            )
                        else:
                            next_buy = calc_next_buy_price()
                            if next_buy and price <= next_buy:
                                pos, reason = execute_paper_buy(price, f"-{GRID_STEP_PCT}% Dip")
                                nb = calc_next_buy_price()
                                nb_str = (
                                    f"${nb:.4f}"
                                    if len(grid_state["open_positions"]) < MAX_LEVELS
                                    else "Max Reached"
                                )
                                alerts_to_send.append(
                                    f"🔵 <b>GRID BUY — L#{pos['id']} ({reason})</b>\n\n"
                                    f"<b>Pair:</b> <code>{SYMBOL}</code> (MEXC Paper)\n"
                                    f"<b>Buy Price:</b> <code>${pos['buy_price']:.4f}</code>\n"
                                    f"<b>Amount:</b> ${ORDER_USDT:.2f} ({pos['sol_qty']:.5f} SOL)\n"
                                    f"<b>Sell Target (+{GRID_STEP_PCT}%):</b> <code>${pos['target_sell']:.4f}</code>\n"
                                    f"<b>Next Dip Buy:</b> <code>{nb_str}</code>\n"
                                    f"<b>Open Levels:</b> {len(grid_state['open_positions'])}/{MAX_LEVELS}"
                                )

                for msg in alerts_to_send:
                    await notify(application, msg)

            except Exception as e:
                grid_state["last_error"] = str(e)[:90]
                grid_state["status"] = "Reconnecting..."

            await asyncio.sleep(POLL_INTERVAL_SEC)
    finally:
        try:
            await ex.close()
        except Exception:
            pass


async def reset_paper_wallet():
    async with state_lock:
        grid_state["usdt_balance"] = INITIAL_USDT
        grid_state["open_positions"] = []
        grid_state["next_level_id"] = 1
        grid_state["total_buys"] = 0
        grid_state["completed_sells"] = 0
        grid_state["realized_profit_usdt"] = 0.0


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ACTIVE_CHAT_ID
    chat_id = str(update.effective_chat.id)
    if not ACTIVE_CHAT_ID:
        ACTIVE_CHAT_ID = chat_id

    await update.message.reply_text(
        f"Vena MEXC Spot Grid Bot (Paper Mode) Live! ✅\n\n"
        f"Exchange: MEXC (0% Maker Fee)\n"
        f"Pair: {SYMBOL}\n"
        f"Virtual Wallet: ${INITIAL_USDT:.2f}\n"
        f"Order Size: ${ORDER_USDT:.2f} x {MAX_LEVELS} Levels\n"
        f"Grid Step / Profit Target: {GRID_STEP_PCT}%\n"
        f"Tumhara CHAT_ID: {chat_id}\n\n"
        f"Commands:\n"
        f"/status - Live price, profit aur next triggers\n"
        f"/grid - Saari open grid levels aur unke targets\n"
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


async def grid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        format_grid_text(),
        parse_mode="HTML",
        reply_markup=quick_menu_keyboard(),
    )


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await reset_paper_wallet()
    await update.message.reply_text(
        "🔄 Virtual wallet $20.00 par reset ho gaya! Agle 10 sec me fresh Level 1 buy hoga.",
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
    elif action == "grid":
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=format_grid_text(),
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
    task = asyncio.create_task(run_grid_engine(application))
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
    application.add_handler(CommandHandler("grid", grid_cmd))
    application.add_handler(CommandHandler("reset", reset_cmd))
    application.add_handler(CommandHandler("del", del_cmd))
    application.add_handler(CallbackQueryHandler(handle_button))
    application.run_polling(stop_signals=None)


if __name__ == "__main__":
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
