"""First Access Bot.

Users purchase a fixed ₹100 access credit here. After an admin verifies the
submitted UTR, this bot atomically credits +100 to the second bot's shared
MongoDB balance document and sends the second bot link.

Required environment variables:
  ACCESS_BOT_TOKEN, ACCESS_BOT_ADMIN_ID, MONGO_URI
Optional:
  MONGO_DB_NAME (default: krishna_otp_bot)
  ACCESS_BOT_UPI_ID, ACCESS_BOT_UPI_NAME
  SECOND_BOT_LINK (default: https://t.me/KrishnnnaaOtpBot)
"""

from __future__ import annotations

import html
import os
import secrets
import time
from io import BytesIO
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote

import qrcode
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


ACCESS_BOT_TOKEN = os.getenv("ACCESS_BOT_TOKEN", "").strip()
MONGO_URI = os.getenv("MONGO_URI", "").strip()
if not ACCESS_BOT_TOKEN:
    raise RuntimeError("ACCESS_BOT_TOKEN environment variable is required")
if not MONGO_URI:
    raise RuntimeError("MONGO_URI environment variable is required")

try:
    ACCESS_BOT_ADMIN_ID = int(os.getenv("ACCESS_BOT_ADMIN_ID", "0"))
except ValueError as exc:
    raise RuntimeError("ACCESS_BOT_ADMIN_ID must be a Telegram user ID") from exc
if ACCESS_BOT_ADMIN_ID <= 0:
    raise RuntimeError("ACCESS_BOT_ADMIN_ID must be configured")

ACCESS_AMOUNT = 100
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "krishna_otp_bot").strip() or "krishna_otp_bot"
ACCESS_BOT_UPI_ID = os.getenv("ACCESS_BOT_UPI_ID", "").strip()
ACCESS_BOT_UPI_NAME = os.getenv("ACCESS_BOT_UPI_NAME", "Krishna Access").strip()
SECOND_BOT_LINK = os.getenv(
    "SECOND_BOT_LINK", "https://t.me/KrishnnnaaOtpBot").strip()

mongo_client = AsyncIOMotorClient(MONGO_URI, maxPoolSize=20, minPoolSize=0)
db = mongo_client[MONGO_DB_NAME]
orders = db["access_bot_orders"]
users = db["users"]
upi_collection = db["upi_settings"]


def admin_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Verify & Add ₹100", callback_data=f"approve:{order_id}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"reject:{order_id}"),
    ]])


def buy_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("💳 Buy Access — ₹100", callback_data="buy_access")
    ]])


def order_id_for(user_id: int) -> str:
    return f"access_{user_id}_{time.time_ns()}_{secrets.token_hex(4)}"


async def load_shared_upi_settings() -> dict[str, Any]:
    document = await upi_collection.find_one({"_id": "upi_settings"})
    data = document.get("data", {}) if isinstance(document, dict) else {}
    if not isinstance(data, dict):
        data = {}
    upi_id = str(data.get("manual_upi_id") or data.get("upi_id") or ACCESS_BOT_UPI_ID).strip()
    upi_name = str(data.get("name") or ACCESS_BOT_UPI_NAME).strip()
    return {"upi_id": upi_id, "name": upi_name}


def payment_text(order_id: str, upi_id: str = "", upi_name: str = "") -> str:
    lines = [
        "<b>Krishna Bot Access</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"Amount: <b>₹{ACCESS_AMOUNT}</b>",
        f"Order ID: <code>{html.escape(order_id)}</code>",
    ]
    upi_id = upi_id or ACCESS_BOT_UPI_ID
    upi_name = upi_name or ACCESS_BOT_UPI_NAME
    if upi_id:
        upi_url = (
            "upi://pay?pa=" + quote(upi_id)
            + "&pn=" + quote(upi_name)
            + f"&am={ACCESS_AMOUNT}&cu=INR"
        )
        lines.extend([
            f"UPI ID: <code>{html.escape(upi_id)}</code>",
            f"UPI link: <a href=\"{html.escape(upi_url, quote=True)}\">Pay ₹{ACCESS_AMOUNT}</a>",
        ])
    else:
        lines.append("Admin ka configured payment/UPI instruction follow karein.")
    lines.extend([
        "",
        "Payment ke baad UTR/transaction ID isi chat mein bhejein.",
        "Verification ke baad ₹100 aapke main bot balance mein add hoga aur main bot ka link milega.",
    ])
    return "\n".join(lines)


def build_payment_qr(order_id: str, upi_id: str, upi_name: str) -> BytesIO:
    uri = (
        "upi://pay?pa=" + quote(upi_id)
        + "&pn=" + quote(upi_name)
        + f"&am={ACCESS_AMOUNT}&cu=INR&tn={quote(order_id)}"
    )
    image = qrcode.make(uri)
    output = BytesIO()
    image.save(output, format="PNG")
    output.seek(0)
    output.name = f"access_payment_{order_id}.png"
    return output


async def send_payment_qr(message: Any, order_id: str, upi_id: str, upi_name: str) -> None:
    if message and upi_id:
        await message.reply_photo(
            photo=build_payment_qr(order_id, upi_id, upi_name),
            caption=f"Pay exactly ₹{ACCESS_AMOUNT} using this UPI QR, then send the UTR.",
        )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message:
        return
    user_id = int(update.effective_user.id)
    latest = await orders.find_one(
        {"user_id": user_id, "status": {"$in": ["awaiting_utr", "pending_review"]}},
        sort=[("created_at", -1)],
    )
    if latest:
        if latest.get("status") == "pending_review":
            await update.effective_message.reply_text(
                "Aapka payment verification ke liye pending hai. Admin approval ke baad main bot link milega."
            )
        else:
            await update.effective_message.reply_text(
                payment_text(
                    str(latest["_id"]),
                    str(latest.get("upi_id", "")),
                    str(latest.get("upi_name", "")),
                ),
                parse_mode="HTML",
            )
        return
    await update.effective_message.reply_text(
        "<b>Access Purchase Bot</b>\n\nMinimum aur fixed access purchase: <b>₹100</b>\n"
        "Payment verify hone ke baad main bot mein <b>100 balance</b> add hoga.",
        parse_mode="HTML",
        reply_markup=buy_keyboard(),
    )


async def create_access_order(query: Any) -> None:
    user = query.from_user
    existing = await orders.find_one(
        {"user_id": int(user.id), "status": {"$in": ["awaiting_utr", "pending_review"]}},
        sort=[("created_at", -1)],
    )
    if existing:
        await query.edit_message_text(
            payment_text(
                str(existing["_id"]),
                str(existing.get("upi_id", "")),
                str(existing.get("upi_name", "")),
            ),
            parse_mode="HTML",
        )
        return
    order_id = order_id_for(int(user.id))
    payment_settings = await load_shared_upi_settings()
    await orders.insert_one({
        "_id": order_id,
        "user_id": int(user.id),
        "username": user.username or "",
        "first_name": user.first_name or "",
        "amount": ACCESS_AMOUNT,
        "upi_id": payment_settings["upi_id"],
        "upi_name": payment_settings["name"],
        "status": "awaiting_utr",
        "created_at": datetime.now(timezone.utc),
    })
    await query.edit_message_text(
        payment_text(order_id, payment_settings["upi_id"], payment_settings["name"]),
        parse_mode="HTML",
    )
    await send_payment_qr(
        query.message, order_id, payment_settings["upi_id"], payment_settings["name"])


async def handle_user_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message:
        return
    user_id = int(update.effective_user.id)
    raw_utr = (update.effective_message.text or "").strip()
    if not raw_utr or len(raw_utr) > 80:
        return
    order = await orders.find_one_and_update(
        {"user_id": user_id, "status": "awaiting_utr"},
        {"$set": {
            "utr": raw_utr,
            "status": "pending_review",
            "utr_submitted_at": datetime.now(timezone.utc),
        }},
        sort=[("created_at", -1)],
        return_document=ReturnDocument.AFTER,
    )
    if not order:
        return
    await update.effective_message.reply_text(
        "✅ UTR receive ho gaya. Payment verification ke baad aapko main bot ka link mil jayega."
    )
    admin_text = (
        "<b>New Access Payment Review</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        f"User ID: <code>{user_id}</code>\n"
        f"Name: {html.escape(str(order.get('first_name', '')))}\n"
        f"Username: @{html.escape(str(order.get('username', '')).lstrip('@'))}\n"
        f"Amount: <b>₹{ACCESS_AMOUNT}</b>\n"
        f"UTR: <code>{html.escape(raw_utr)}</code>\n"
        f"Order: <code>{html.escape(str(order['_id']))}</code>"
    )
    await context.bot.send_message(
        chat_id=ACCESS_BOT_ADMIN_ID,
        text=admin_text,
        parse_mode="HTML",
        reply_markup=admin_keyboard(str(order["_id"])),
    )


async def credit_second_bot_balance(order: dict[str, Any]) -> Optional[int]:
    """Atomically add +100 once, with an order-id idempotency ledger."""
    user_id = int(order["user_id"])
    user_key = str(user_id)
    order_id = str(order["_id"])
    event = {
        "kind": "admin_add",
        "amount": ACCESS_AMOUNT,
        "actor_id": ACCESS_BOT_ADMIN_ID,
        "note": f"Verified access purchase {order_id}",
        "access_order_id": order_id,
        "at": time.time(),
    }
    await users.update_one(
        {"_id": "referral_data"},
        {"$setOnInsert": {"data": {"users": {}, "payment_ledger": {}}}},
        upsert=True,
    )
    ledger_expr = {"$cond": [
        {"$isArray": "$data.access_credit_ledger"},
        "$data.access_credit_ledger", [],
    ]}
    already_expr = {"$gt": [{"$size": {"$filter": {
        "input": ledger_expr,
        "as": "entry",
        "cond": {"$eq": ["$$entry.order_id", order_id]},
    }}}, 0]}
    current_user_expr = {"$ifNull": [f"$data.users.{user_key}", {}]}
    current_balance_expr = {"$convert": {
        "input": {"$ifNull": [f"$data.users.{user_key}.balance", 0]},
        "to": "long", "onError": 0, "onNull": 0,
    }}
    new_user_expr = {"$let": {
        "vars": {
            "current": current_user_expr,
            "already": already_expr,
            "current_ledger": {"$cond": [
                {"$isArray": f"$data.users.{user_key}.balance_ledger"},
                f"$data.users.{user_key}.balance_ledger", [],
            ]},
        },
        "in": {"$mergeObjects": [
            "$$current",
            {"balance": {"$add": [
                current_balance_expr,
                {"$cond": ["$$already", 0, ACCESS_AMOUNT]},
            ]}},
            {"balance_ledger": {"$cond": [
                "$$already", "$$current_ledger",
                {"$slice": [{"$concatArrays": ["$$current_ledger", [event]]}, -100]},
            ]}},
        ]},
    }}
    result = await users.update_one(
        {"_id": "referral_data"},
        [{"$set": {
            f"data.users.{user_key}": new_user_expr,
            "data.access_credit_ledger": {"$cond": [
                already_expr,
                ledger_expr,
                {"$slice": [{"$concatArrays": [ledger_expr, [{"order_id": order_id, "amount": ACCESS_AMOUNT, "at": time.time()}]]}, -1000]},
            ]},
        }}],
    )
    if not result.acknowledged or result.matched_count != 1:
        raise RuntimeError("Second bot balance document was not updated")
    updated = await users.find_one({"_id": "referral_data"}, {f"data.users.{user_key}.balance": 1})
    record = (((updated or {}).get("data") or {}).get("users") or {}).get(user_key) or {}
    return int(record.get("balance", 0) or 0)


async def approve_order(query: Any, context: ContextTypes.DEFAULT_TYPE, order_id: str) -> None:
    if query.from_user.id != ACCESS_BOT_ADMIN_ID:
        await query.answer("Admin only.", show_alert=True)
        return
    order = await orders.find_one({"_id": order_id})
    if not order or order.get("status") not in {"pending_review", "approved"}:
        await query.answer("Order missing or already closed.", show_alert=True)
        return
    try:
        balance = await credit_second_bot_balance(order)
        await orders.update_one(
            {"_id": order_id},
            {"$set": {"status": "approved", "approved_at": datetime.now(timezone.utc), "credited_amount": ACCESS_AMOUNT, "second_bot_balance": balance}},
        )
    except Exception:
        await query.answer("MongoDB credit failed; order was not confirmed.", show_alert=True)
        return
    await query.edit_message_text(
        f"✅ Approved\nUser <code>{order['user_id']}</code> credited +{ACCESS_AMOUNT}.\n"
        f"Second bot balance: <code>{balance}</code>", parse_mode="HTML"
    )
    await context.bot.send_message(
        chat_id=int(order["user_id"]),
        text=(
            "✅ <b>Payment Verified</b>\n\n"
            f"₹{ACCESS_AMOUNT} aapke main bot balance mein add ho gaya hai.\n"
            f"Current balance: <code>{balance}</code>\n\n"
            f"Main Bot: {html.escape(SECOND_BOT_LINK)}"
        ),
        parse_mode="HTML",
    )


async def reject_order(query: Any) -> None:
    if query.from_user.id != ACCESS_BOT_ADMIN_ID:
        await query.answer("Admin only.", show_alert=True)
        return
    order_id = str(query.data).split(":", 1)[1]
    result = await orders.update_one(
        {"_id": order_id, "status": "pending_review"},
        {"$set": {"status": "rejected", "rejected_at": datetime.now(timezone.utc)}},
    )
    if result.modified_count:
        await query.edit_message_text(f"❌ Rejected: <code>{html.escape(order_id)}</code>", parse_mode="HTML")
    else:
        await query.answer("Order already closed.", show_alert=True)


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()
    if query.data == "buy_access":
        await create_access_order(query)
    elif query.data and query.data.startswith("approve:"):
        await approve_order(query, context, query.data.split(":", 1)[1])
    elif query.data and query.data.startswith("reject:"):
        await reject_order(query)


async def main() -> None:
    app = ApplicationBuilder().token(ACCESS_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_user_text))
    await app.initialize()
    await app.start()
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    try:
        while True:
            await __import__("asyncio").sleep(3600)
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        mongo_client.close()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
