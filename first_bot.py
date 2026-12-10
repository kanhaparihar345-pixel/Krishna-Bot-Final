"""Fixed-₹100 Access Bot using the Main Bot's shared payment setup.

Only the access bot token and the Second Bot link are access-bot-specific. MongoDB,
UPI settings, AutoPay UPI settings, and Nobelots API keys are shared with the
Main Bot through the same database/environment. Every successful payment adds
exactly ₹100 to the user's Main Bot balance.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import os
import re
import time
import uuid
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Optional
from urllib.parse import quote

import aiohttp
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

ACCESS_AMOUNT = 100
PAYMENT_SESSION_SECONDS = 300
NOBELOTS_API_BASE = "https://famapp.nobelots.cv"

ACCESS_BOT_TOKEN = os.getenv("ACCESS_BOT_TOKEN", "").strip()
SECOND_BOT_LINK = os.getenv("SECOND_BOT_LINK", "https://t.me/KrishnnnaaOtpBot").strip()
MONGO_URI = os.getenv("MONGO_URI", "").strip()
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "krishna_otp_bot").strip() or "krishna_otp_bot"
try:
    OWNER_ID = int(os.getenv("OWNER_ID", os.getenv("ACCESS_BOT_ADMIN_ID", "0")))
except ValueError as exc:
    raise RuntimeError("OWNER_ID must be a Telegram user ID") from exc
if not ACCESS_BOT_TOKEN:
    raise RuntimeError("ACCESS_BOT_TOKEN environment variable is required")
if not MONGO_URI:
    raise RuntimeError("MONGO_URI environment variable is required")
if OWNER_ID <= 0:
    raise RuntimeError("OWNER_ID environment variable is required")

mongo_client = AsyncIOMotorClient(MONGO_URI, maxPoolSize=20, minPoolSize=0)
db = mongo_client[MONGO_DB_NAME]
users = db["users"]
upi_collection = db["upi_settings"]
deposit_collection = db["deposit_requests"]
http_session: Optional[aiohttp.ClientSession] = None


def fancy(text: str) -> str:
    return text


def key_name(account: int) -> str:
    return {1: "NOBELOTS_API_KEY", 2: "NOBELOTS_API_KEY_2", 3: "NOBELOTS_API_KEY_3"}[account]


def normalize_account(value: Any) -> int:
    account = int(value)
    if account not in {1, 2, 3}:
        raise ValueError("invalid AutoPay account")
    return account


async def shared_upi_settings() -> dict[str, Any]:
    doc = await upi_collection.find_one({"_id": "upi_settings"}) or {}
    if not isinstance(doc, dict):
        doc = {}
    return doc


def manual_upi(settings: dict[str, Any]) -> str:
    return str(settings.get("manual_upi_id") or settings.get("upi_id") or "").strip()


def autopay_upi(settings: dict[str, Any], account: int) -> str:
    value = settings.get(f"autopay_upi_{account}")
    if not value and account == 1:
        value = settings.get("upi_id")
    return str(value or "").strip()


def auto_available(settings: dict[str, Any], account: int) -> bool:
    return bool(os.getenv(key_name(account), "").strip() and autopay_upi(settings, account))


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("💳 Buy Bot Access — ₹100", callback_data="access_buy")]])


def payment_methods(settings: dict[str, Any]) -> InlineKeyboardMarkup:
    rows = []
    for account in (1, 2, 3):
        if auto_available(settings, account):
            rows.append([InlineKeyboardButton(f"UPI {account} (AutoPay)", callback_data=f"access_auto_{account}")])
    if manual_upi(settings):
        rows.append([InlineKeyboardButton("Manual UPI", callback_data="access_manual")])
    rows.append([InlineKeyboardButton("Cancel", callback_data="access_cancel")])
    return InlineKeyboardMarkup(rows)


def access_intro() -> str:
    return (
        "<b>Bot Access Purchase</b>\n\n"
        "Main Bot जैसा payment system.\n"
        "Access के लिए fixed amount: <b>₹100</b>\n"
        "Payment verify होने पर Main Bot balance में <b>+100</b> add होगा।"
    )


def qr_caption(request_id: str, amount: int, method: str, upi: str) -> str:
    return (
        f"<b>UPI Payment</b>\n\n"
        f"Request ID: <code>{html.escape(request_id)}</code>\n"
        f"Amount: <b>₹{amount}</b>\n"
        f"Method: {html.escape(method)}\n"
        f"UPI: <code>{html.escape(upi)}</code>\n"
        f"Time left: <b>05:00</b>\n\n"
        "QR scan करके payment करें। Payment के बाद Enter UTR दबाकर UTR भेजें।"
    )


def payment_keyboard(request_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Enter UTR", callback_data=f"access_utr_{request_id}")],
        [InlineKeyboardButton("Cancel Payment", callback_data=f"access_cancel_{request_id}")],
    ])


async def api_request(method: str, path: str, payload: Optional[dict[str, Any]], account: int) -> dict[str, Any]:
    global http_session
    api_key = os.getenv(key_name(account), "").strip()
    if not api_key:
        raise RuntimeError("PAYMENT_API_KEY_MISSING")
    if http_session is None or http_session.closed:
        http_session = aiohttp.ClientSession()
    headers = {"x-api-key": api_key, "Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    timeout = aiohttp.ClientTimeout(total=15, connect=3, sock_read=12)
    try:
        async with http_session.request(method, f"{NOBELOTS_API_BASE}{path}", headers=headers, json=payload, timeout=timeout) as response:
            data = await response.json(content_type=None)
            if response.status < 200 or response.status >= 300 or not isinstance(data, dict) or data.get("status") != "success":
                raise RuntimeError(str(data.get("code", f"HTTP_{response.status}")) if isinstance(data, dict) else "PAYMENT_API_ERROR")
            return data
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise RuntimeError("PAYMENT_PROVIDER_UNREACHABLE") from exc


async def generate_auto_qr(amount: int, account: int) -> dict[str, Any]:
    result = await api_request("POST", "/api/payment/generate", {"amount": amount}, account)
    data = result.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("INVALID_QR_RESPONSE")
    if round(float(data.get("amount", amount)), 2) != amount:
        raise RuntimeError("GENERATED_AMOUNT_MISMATCH")
    transaction_id = str(data.get("transaction_id", "")).strip()
    qr_image = str(data.get("qr_image", ""))
    if not transaction_id or "," not in qr_image:
        raise RuntimeError("INVALID_QR_RESPONSE")
    _, encoded = qr_image.split(",", 1)
    qr_bytes = base64.b64decode(encoded, validate=True)
    if not qr_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("INVALID_QR_IMAGE")
    return {"transaction_id": transaction_id, "qr_bytes": qr_bytes}


async def verify_auto_payment(info: dict[str, Any], utr: str) -> dict[str, Any]:
    account = normalize_account(info.get("provider_account", 1))
    transaction_id = str(info.get("provider_transaction_id", "")).strip()
    result = await api_request("POST", "/api/payment/verify", {"utr": utr, "transaction_id": transaction_id}, account)
    data = result.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("PAYMENT_NOT_VERIFIED")
    returned_id = str(data.get("transaction_id", "")).strip()
    verified_utr = re.sub(r"\s+", "", str(data.get("utr", data.get("payment_reference", "")))).upper()
    if returned_id != transaction_id or verified_utr != re.sub(r"\s+", "", utr).upper():
        raise RuntimeError("PAYMENT_DETAILS_MISMATCH")
    if str(data.get("status", "")).lower() not in {"verified", "paid", "completed"}:
        raise RuntimeError("PAYMENT_NOT_VERIFIED")
    amount = float(data.get("amount", 0))
    if round(amount, 2) != ACCESS_AMOUNT:
        raise RuntimeError("AMOUNT_MISMATCH")
    return {"transaction_id": transaction_id, "payment_reference": utr, "amount": amount, "source": "nobelots_api"}


def ledger_key(reference: str) -> str:
    return hashlib.sha256(reference.strip().upper().encode()).hexdigest()


async def credit_balance(order: dict[str, Any], payment: dict[str, Any]) -> int:
    user_id = str(int(order["user_id"]))
    reference = str(payment["payment_reference"]).strip()
    key = ledger_key(reference)
    event = {
        "request_id": str(order["_id"]), "user_id": int(user_id), "amount": ACCESS_AMOUNT,
        "transaction_id": str(payment.get("transaction_id", "")), "topup_type": "points",
        "payment_provider": payment.get("source", "manual_admin"), "paid_at": time.time(),
        "access_purchase": True,
    }
    current = await users.find_one({"_id": "referral_data"}, {"data.payment_ledger": 1, f"data.users.{user_id}.balance": 1}) or {}
    data = current.get("data", {}) if isinstance(current, dict) else {}
    existing = (data.get("payment_ledger") or {}).get(key, {})
    if existing:
        if int(existing.get("user_id", -1)) != int(user_id) or int(existing.get("amount", -1)) != ACCESS_AMOUNT:
            raise RuntimeError("PAYMENT_REFERENCE_ALREADY_USED")
        return int(existing.get("new_balance", 0))
    balance = int((((data.get("users") or {}).get(user_id) or {}).get("balance", 0)) or 0)
    new_balance = balance + ACCESS_AMOUNT
    entry = {**event, "new_balance": new_balance}
    result = await users.update_one(
        {"_id": "referral_data", f"data.payment_ledger.{key}": {"$exists": False}},
        [{"$set": {
            f"data.users.{user_id}.balance": {"$add": [{"$convert": {"input": {"$ifNull": [f"$data.users.{user_id}.balance", 0]}, "to": "long", "onError": 0, "onNull": 0}}, ACCESS_AMOUNT]},
            f"data.payment_ledger.{key}": entry,
        }}],
        upsert=True,
    )
    if getattr(result, "matched_count", 0) == 0 and getattr(result, "upserted_id", None) is None:
        latest = await users.find_one({"_id": "referral_data"}, {f"data.payment_ledger.{key}": 1}) or {}
        saved = ((latest.get("data", {}).get("payment_ledger", {}) or {}).get(key) or {})
        if saved:
            return int(saved.get("new_balance", 0))
        raise RuntimeError("BALANCE_CREDIT_NOT_CONFIRMED")
    return new_balance


async def create_request(update: Update, context: ContextTypes.DEFAULT_TYPE, mode: str, account: int = 0) -> None:
    user = update.effective_user
    settings = await shared_upi_settings()
    existing = await deposit_collection.find_one({"user_id": user.id, "status": "pending"}, sort=[("created_at", -1)])
    if existing:
        await update.effective_message.reply_text("Aapka payment session already active hai. Usi QR par payment karke Enter UTR dabayein.")
        return
    request_id = uuid.uuid4().hex[:12].upper()
    qr_bytes: bytes
    upi: str
    method: str
    provider_id = ""
    if mode == "auto":
        account = normalize_account(account)
        upi = autopay_upi(settings, account)
        generated = await generate_auto_qr(ACCESS_AMOUNT, account)
        qr_bytes, provider_id = generated["qr_bytes"], generated["transaction_id"]
        method = f"AutoPay UPI {account}"
    else:
        upi = manual_upi(settings)
        if not upi:
            raise RuntimeError("MANUAL_UPI_NOT_CONFIGURED")
        uri = f"upi://pay?pa={quote(upi)}&pn={quote(str(settings.get('name', 'Krishna Store')))}&am={ACCESS_AMOUNT}&cu=INR"
        image = qrcode.make(uri)
        output = BytesIO(); image.save(output, format="PNG"); output.seek(0); qr_bytes = output.getvalue()
        method = "Manual UPI"
    order = {
        "_id": request_id, "user_id": user.id, "username": user.username or "", "first_name": user.first_name or "",
        "amount": ACCESS_AMOUNT, "status": "pending", "mode": mode, "provider_account": account or None,
        "provider_transaction_id": provider_id, "upi_id": upi, "created_at": datetime.now(timezone.utc),
        "expires_ms": int(time.time() * 1000) + PAYMENT_SESSION_SECONDS * 1000,
    }
    await deposit_collection.insert_one(order)
    photo = BytesIO(qr_bytes); photo.name = f"access_{request_id}.png"
    sent = await update.effective_message.reply_photo(photo=photo, caption=qr_caption(request_id, ACCESS_AMOUNT, method, upi), parse_mode="HTML", reply_markup=payment_keyboard(request_id))
    await deposit_collection.update_one({"_id": request_id}, {"$set": {"message_id": sent.message_id, "chat_id": update.effective_chat.id}})


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message:
        await update.effective_message.reply_text(access_intro(), parse_mode="HTML", reply_markup=main_menu())


async def access_buy(query: Any) -> None:
    settings = await shared_upi_settings()
    await query.edit_message_text("<b>Payment method चुनें</b>\n\nMain Bot वाला UPI/AutoPay setup इस्तेमाल होगा। Amount fixed ₹100 है।", parse_mode="HTML", reply_markup=payment_methods(settings))


async def enter_utr(query: Any, context: ContextTypes.DEFAULT_TYPE, request_id: str) -> None:
    order = await deposit_collection.find_one({"_id": request_id, "user_id": query.from_user.id, "status": "pending"})
    if not order:
        await query.answer("Payment session नहीं मिला या expire हो गया।", show_alert=True); return
    context.user_data["access_utr_order"] = request_id
    await query.message.reply_text("Payment का UTR/reference number भेजें:")


async def verify_utr(update: Update, context: ContextTypes.DEFAULT_TYPE, utr: str) -> None:
    request_id = context.user_data.get("access_utr_order")
    if not request_id or not re.fullmatch(r"[A-Z0-9]{8,35}", utr):
        return
    order = await deposit_collection.find_one({"_id": request_id, "user_id": update.effective_user.id, "status": "pending"})
    if not order or int(time.time() * 1000) >= int(order.get("expires_ms", 0)):
        await update.effective_message.reply_text("Payment session expire हो गया। /start करके नया QR generate करें।"); return
    status = await update.effective_message.reply_text("Payment verify हो रही है, please wait...")
    try:
        if order.get("mode") == "auto":
            payment = await verify_auto_payment(order, utr)
            balance = await credit_balance(order, payment)
            await deposit_collection.update_one({"_id": request_id}, {"$set": {"status": "paid", "utr": utr, "new_balance": balance, "paid_at": datetime.now(timezone.utc)}})
            await status.edit_text(f"✅ <b>Payment Verified</b>\n\n₹100 Main Bot balance में add हो गया।\nNew balance: <code>{balance}</code>\n\nMain Bot: {html.escape(SECOND_BOT_LINK)}", parse_mode="HTML")
        else:
            await deposit_collection.update_one({"_id": request_id}, {"$set": {"utr": utr, "status": "awaiting_approval"}})
            await context.bot.send_message(OWNER_ID, f"🧾 <b>Access Payment Approval</b>\nUser: <code>{update.effective_user.id}</code>\nAmount: <b>₹100</b>\nUTR: <code>{html.escape(utr)}</code>\nRequest: <code>{request_id}</code>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve +100", callback_data=f"access_approve_{request_id}"), InlineKeyboardButton("❌ Reject", callback_data=f"access_reject_{request_id}")]]))
            await status.edit_text("✅ UTR receive हो गया। Admin verification के बाद ₹100 balance में add होगा।")
    except Exception:
        await status.edit_text("⚠️ Payment verify नहीं हुई। UTR और payment details check करके active session में दोबारा try करें।")
    context.user_data.pop("access_utr_order", None)


async def admin_action(query: Any, context: ContextTypes.DEFAULT_TYPE, request_id: str, approve: bool) -> None:
    if query.from_user.id != OWNER_ID:
        await query.answer("Admin only", show_alert=True); return
    order = await deposit_collection.find_one({"_id": request_id, "status": "awaiting_approval"})
    if not order:
        await query.answer("Order already closed", show_alert=True); return
    if not approve:
        await deposit_collection.update_one({"_id": request_id}, {"$set": {"status": "rejected"}})
        await query.edit_message_text("❌ Access payment rejected."); return
    payment = {"payment_reference": order.get("utr", ""), "transaction_id": "manual", "source": "manual_admin"}
    balance = await credit_balance(order, payment)
    await deposit_collection.update_one({"_id": request_id}, {"$set": {"status": "paid", "new_balance": balance, "paid_at": datetime.now(timezone.utc)}})
    await query.edit_message_text(f"✅ Approved. User credited +₹100. Balance: {balance}")
    await context.bot.send_message(order["user_id"], f"✅ <b>Payment Verified</b>\n₹100 Main Bot balance में add हो गया।\nNew balance: <code>{balance}</code>\n\nMain Bot: {html.escape(SECOND_BOT_LINK)}", parse_mode="HTML")


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query: return
    await query.answer()
    data = str(query.data or "")
    if data == "access_buy":
        await access_buy(query)
    elif data.startswith("access_auto_"):
        try: await create_request(update, context, "auto", int(data.rsplit("_", 1)[1]))
        except Exception: await query.message.reply_text("Payment QR अभी create नहीं हो सका। थोड़ी देर बाद retry करें।")
    elif data == "access_manual":
        try: await create_request(update, context, "manual")
        except Exception: await query.message.reply_text("Manual UPI अभी configured नहीं है।")
    elif data.startswith("access_utr_"):
        await enter_utr(query, context, data.rsplit("_", 1)[1])
    elif data.startswith("access_approve_"):
        await admin_action(query, context, data.rsplit("_", 1)[1], True)
    elif data.startswith("access_reject_"):
        await admin_action(query, context, data.rsplit("_", 1)[1], False)
    elif data.startswith("access_cancel"):
        await query.edit_message_text("Payment cancelled. /start करके फिर से access खरीद सकते हैं।")


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message and update.effective_message.text:
        await verify_utr(update, context, re.sub(r"\s+", "", update.effective_message.text).upper())


async def main() -> None:
    global http_session
    app = ApplicationBuilder().token(ACCESS_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    await app.initialize(); await app.start(); await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    try:
        while True:
            await __import__("asyncio").sleep(3600)
    finally:
        await app.updater.stop(); await app.stop(); await app.shutdown()
        if http_session and not http_session.closed: await http_session.close()
        mongo_client.close()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
