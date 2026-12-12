"""Access Bot using the Main Bot's shared deposit setup and balance ledger."""
from __future__ import annotations
import asyncio, base64, hashlib, html, os, re, time, uuid
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Optional
from urllib.parse import quote
import aiohttp, qrcode
from motor.motor_asyncio import AsyncIOMotorClient
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

PAYMENT_SESSION_SECONDS = 180
NOBELOTS_API_BASE = "https://famapp.nobelots.cv"
DEFAULT_MINIMUM_DEPOSIT = 50
DEFAULT_DEPOSIT_PRESETS = (50, 100, 500)
MAX_DEPOSIT_AMOUNT = 100000
MAX_TIME_DURATION_MINUTES = 8760 * 60
ACCESS_BOT_TOKEN = os.getenv("ACCESS_BOT_TOKEN", "").strip()
SECOND_BOT_LINK = "https://t.me/KrishnaVipApp"
MONGO_URI = os.getenv("MONGO_URI", "").strip()
MONGO_DB_NAME = "krishna_otp_bot"  # Must match second_bot.py's shared database.
try: OWNER_ID = int(os.getenv("OWNER_ID", os.getenv("ACCESS_BOT_ADMIN_ID", "0")))
except ValueError as exc: raise RuntimeError("OWNER_ID must be a Telegram user ID") from exc
if not ACCESS_BOT_TOKEN: raise RuntimeError("ACCESS_BOT_TOKEN environment variable is required")
if not MONGO_URI: raise RuntimeError("MONGO_URI environment variable is required")
if OWNER_ID <= 0: raise RuntimeError("OWNER_ID environment variable is required")
mongo_client = AsyncIOMotorClient(MONGO_URI, maxPoolSize=20, minPoolSize=0)
db = mongo_client[MONGO_DB_NAME]
users, upi_collection, settings_collection, deposit_collection = (db["users"], db["upi_settings"], db["settings"], db["deposit_requests"])
http_session: Optional[aiohttp.ClientSession] = None
_http_session_lock = asyncio.Lock()
# Short-lived caches avoid repeating identical Mongo reads for rapid button taps.
_shared_doc_cache: dict[str, tuple[float, dict]] = {}
_shared_doc_cache_lock = asyncio.Lock()
SHARED_DOC_CACHE_SECONDS = 3.0
_active_request_by_user: dict[int, str] = {}
_active_request_cache_expires = 0.0
_active_request_cache_lock = asyncio.Lock()
ACTIVE_REQUEST_CACHE_SECONDS = 2.0
_request_creation_locks: dict[int, asyncio.Lock] = {}
_admin_action_locks: dict[str, asyncio.Lock] = {}

EMOJIS = {
 "payment_method":("6168027753833570755","🔖"), "upi":("6129870117619634982","💳"),
 "below_upi":("6219642969989849168","👇"), "amount":("5332600543963522398","💰"),
 "below_amount":("6167932019012541879","👇"), "field":("6066839432441371599","➡️"),
 "scan":("6066757621904318824","▶️"), "warning":("6260529813107249797","⚠️"),
 "verified":("6219616126444247748","✅"), "detail":("6066688606074838493","😬"),
 "utr":("6307788605280492077","✅"), "welcome":("4918354603281482671","👋"),
 "rocket":("6183891619268270222","🚀"), "point_down":("6066438574553701809","👇"),
 "payment_received":("6220012341472270844","✅"), "points_added":("5039670412733055750","💎"),
 "new_balance":("5039789890133296083","💰"), "transaction":("6240216778165719416","ℹ️")}
def em(key):
    i, fallback = EMOJIS[key]
    return f'<tg-emoji emoji-id="{i}">{fallback}</tg-emoji>'
def label(text): return text

async def get_doc(collection, doc_id):
    d = await collection.find_one({"_id": doc_id}) or {}
    data = d.get("data", {}) if isinstance(d, dict) else {}
    return data if isinstance(data, dict) else {}
async def _cached_shared_doc(cache_key, collection, doc_id):
    now = time.monotonic()
    cached = _shared_doc_cache.get(cache_key)
    if cached and now < cached[0]:
        return cached[1]
    async with _shared_doc_cache_lock:
        now = time.monotonic()
        cached = _shared_doc_cache.get(cache_key)
        if cached and now < cached[0]:
            return cached[1]
        value = await get_doc(collection, doc_id)
        _shared_doc_cache[cache_key] = (time.monotonic() + SHARED_DOC_CACHE_SECONDS, value)
        return value

async def shared_upi():
    return await _cached_shared_doc("upi", upi_collection, "upi_settings")

async def shared_settings():
    return await _cached_shared_doc("settings", settings_collection, "bot_settings")
def limits(settings):
    try: minimum = int(settings.get("minimum_deposit_amount", DEFAULT_MINIMUM_DEPOSIT))
    except (ValueError, TypeError, OverflowError): minimum = DEFAULT_MINIMUM_DEPOSIT
    if not 1 <= minimum <= MAX_DEPOSIT_AMOUNT: minimum = DEFAULT_MINIMUM_DEPOSIT
    raw = settings.get("deposit_preset_amounts", DEFAULT_DEPOSIT_PRESETS)
    try: amounts = [int(x) for x in raw] if isinstance(raw, (list, tuple)) and len(raw) == 3 else []
    except (ValueError, TypeError, OverflowError): amounts = []
    if len(amounts) != 3 or len(set(amounts)) != 3 or any(not 1 <= x <= MAX_DEPOSIT_AMOUNT for x in amounts): amounts = list(DEFAULT_DEPOSIT_PRESETS)
    return minimum, [x for x in amounts if x >= minimum]
def format_time_duration(minutes):
    minutes = max(0, int(minutes))
    days, remainder = divmod(minutes, 1440)
    hours, mins = divmod(remainder, 60)
    parts = []
    if days: parts.append(f"{days}d")
    if hours: parts.append(f"{hours}h")
    if mins or not parts: parts.append(f"{mins}m")
    return " ".join(parts)
def time_offers(settings):
    minimum, amounts = limits(settings)
    configured = settings.get("time_topup_offer_minutes")
    if isinstance(configured, (list, tuple)) and len(configured) == 3:
        offers = []
        for amount, raw_minutes in zip(amounts, configured):
            try: minutes = int(raw_minutes)
            except (TypeError, ValueError, OverflowError): continue
            if amount >= minimum and 1 <= minutes <= MAX_TIME_DURATION_MINUTES:
                offers.append((amount, minutes))
        return offers
    try: legacy_price = int(settings.get("time_topup_package_price", 100))
    except (TypeError, ValueError, OverflowError): legacy_price = 100
    try: legacy_minutes = int(settings.get("time_topup_package_minutes", int(settings.get("time_topup_package_hours", 24)) * 60))
    except (TypeError, ValueError, OverflowError): legacy_minutes = 1440
    return [(legacy_price, legacy_minutes)] if legacy_price in amounts and legacy_price >= minimum and 1 <= legacy_minutes <= MAX_TIME_DURATION_MINUTES else []
def key_env(account):
    if account not in (1,2,3,4): raise ValueError("invalid AutoPay account")
    return {1:"NOBELOTS_API_KEY",2:"NOBELOTS_API_KEY_2",3:"NOBELOTS_API_KEY_3",4:"NOBELOTS_API_KEY_4"}[account]
def auto_upi(settings, account):
    upi = settings.get(f"autopay_upi_{account}")
    if not upi and account == 1: upi = settings.get("upi_id", "")
    return str(upi or "").strip()
def auto_available(settings, account): return bool(os.getenv(key_env(account), "").strip() and auto_upi(settings, account))
def manual_upi(settings, slot=1):
    try: slot = int(slot)
    except (TypeError, ValueError, OverflowError): return ""
    if slot not in (1, 2): return ""
    legacy = (settings.get("manual_upi_id") or settings.get("upi_id") or "") if slot == 1 else ""
    return str(settings.get(f"manual_upi_id_{slot}") or legacy or "").strip()

def main_menu(): return InlineKeyboardMarkup([[InlineKeyboardButton("𝐆ᴇᴛ 𝐀ᴄᴄᴇꜱꜱ", callback_data="access_buy")]])
def intro():
    return (f'{em("welcome")} <b>𝐖ᴇʟᴄᴏᴍᴇ 𝐓ᴏ 𝐀ᴄᴄᴇꜱꜱ 𝐁ᴏᴛ!</b>\n\n'
            f'{em("rocket")} <b>𝐆ᴇᴛ 𝐘ᴏᴜʀ 𝐊ʀɪꜱʜɴᴀ 𝐀ᴄᴄᴇꜱꜱ 𝐇ᴇʀᴇ.</b>\n\n'
            f'{em("point_down")} <b>𝐂ʟɪᴄᴋ 𝐆ᴇᴛ 𝐀ᴄᴄᴇꜱꜱ 𝐓ᴏ 𝐆ᴇᴛ 𝐁ᴏᴛ 𝐀ᴄᴄᴇꜱꜱ!</b>')
def method_prompt():
    return f'{em("payment_method")} <b>𝐒ᴇʟᴇᴄᴛ 𝐘ᴏᴜʀ 𝐏ʀᴇғᴇʀʀᴇᴅ 𝐏ᴀʏᴍᴇɴᴛ 𝐌ᴇᴛʜᴏᴅ</b>\n\n✦ 𝐂ʜᴏᴏsᴇ 𝐘ᴏᴜʀ 𝐏ʀᴇғᴇʀʀᴇᴅ 𝐌ᴇᴛʜᴏᴅ 𝐁ᴇʟᴏᴡ:\n\n━━━━━━━━━━━━━━━━━━━━━━━\n⌁ 𝐒ᴇʟᴇᴄᴛ 𝐎ɴᴇ 𝐎ᴘᴛɪᴏɴ 𝐓ᴏ 𝐂ᴏɴᴛɪɴᴜᴇ ⌁'
def upi_prompt(): return f'{em("upi")} <b>𝐂ʜᴏᴏsᴇ 𝐘ᴏᴜʀ 𝐏ʀᴇғᴇʀʀᴇᴅ 𝐔𝐏𝐈 𝐈𝐃</b>\n\n✦ <b>𝐒ᴇʟᴇᴄᴛ 𝐎ɴᴇ 𝐔𝐏𝐈 𝐈𝐃 𝐅ʀᴏᴍ 𝐁ᴇʟᴏᴡ</b> {em("below_upi")}'
def amount_prompt(): return f'{em("amount")} <b>𝐂ʜᴏᴏsᴇ 𝐘ᴏᴜʀ 𝐃ᴇᴘᴏꜱɪᴛ 𝐀ᴍᴏᴜɴᴛ</b>\n\n{em("below_amount")} <b>𝐒ᴇʟᴇᴄᴛ 𝐘ᴏᴜʀ 𝐏ʀᴇғᴇʀʀᴇᴅ 𝐀ᴍᴏᴜɴᴛ 𝐁ᴇʟᴏᴡ</b>'
def amount_keyboard(amounts, prefix):
    rows = [[InlineKeyboardButton(label(f"₹{n:,}"), callback_data=f"{prefix}{n}") for n in amounts[i:i+2]] for i in range(0,len(amounts),2)]
    rows += [[InlineKeyboardButton("Other Amount", callback_data=f"{prefix}other")],[InlineKeyboardButton("Back", callback_data="access_buy")]]
    return InlineKeyboardMarkup(rows)

def payment_keyboard(request_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("Enter UTR (Optional)", callback_data=f"access_utr_{request_id}")],[InlineKeyboardButton("Cancel Payment", callback_data=f"access_cancel_{request_id}")]])

async def save_request(request_id, info):
    result = await deposit_collection.update_one({"_id":"deposit_requests",f"data.{request_id}":{"$exists":False}}, {"$set":{f"data.{request_id}":info}}, upsert=True)
    if getattr(result,"matched_count",0)==0 and getattr(result,"upserted_id",None) is None: raise RuntimeError("DEPOSIT_REQUEST_COLLISION")
    try:
        _active_request_by_user[int(info["user_id"])] = request_id
    except (KeyError, TypeError, ValueError):
        pass
async def notify_owner_access_payment(context, request_id, info):
    """Send the owner the same Payment Approved-style alert used by the main bot."""
    if info.get("owner_notification_sent"):
        return
    try:
        user_id = int(info.get("user_id", 0) or 0)
        amount = int(info.get("amount", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        user_id, amount = 0, 0
    display_name = html.escape(
        " ".join(str(info.get(k, "") or "").strip() for k in ("first_name", "last_name")).strip()
        or "User"
    )
    txn = html.escape(str(info.get("transaction_id", "N/A")))
    payment_mode = "Manual" if info.get("mode") == "manual" else "Auto"
    upi_display = html.escape(str(info.get("upi_id") or "N/A"))
    alert = (
        f'{em("verified")} <b>𝐏ᴀʏᴍᴇɴᴛ 𝐀ᴘᴘʀᴏᴠᴇᴅ</b>\n\n'
        f'{em("detail")} <b>𝐔ꜱᴇʀ:</b> <a href="tg://user?id={user_id}">{display_name}</a> (<code>{user_id}</code>)\n'
        f'{em("detail")} <b>𝐃ᴇᴘᴏꜱɪᴛ:</b> <b>₹{amount:,}</b>\n'
        f'{em("detail")} <b>𝐑ᴇǫᴜᴇsᴛ 𝐈ᴅ:</b> <code>{html.escape(str(request_id))}</code>\n'
        f'{em("detail")} <b>𝐏ᴀʏᴍᴇɴᴛ 𝐌ᴏᴅᴇ:</b> {payment_mode}\n'
        f'{em("detail")} <b>𝐔𝐏𝐈:</b> <code>{upi_display}</code>\n'
        f'{em("detail")} <b>𝐓ʀᴀɴꜱᴀᴄᴛɪᴏɴ 𝐈ᴅ:</b> <code>{txn}</code>'
    )
    try:
        await context.bot.send_message(chat_id=OWNER_ID, text=alert, parse_mode="HTML")
    except Exception as exc:
        print(f"Owner Bot Access payment alert failed for {request_id}: {type(exc).__name__}")
        return
    info["owner_notification_sent"] = True
    try:
        await patch_request(request_id, {"owner_notification_sent": True})
    except Exception as exc:
        print(f"Owner Bot Access alert marker save failed for {request_id}: {type(exc).__name__}")


async def read_request(request_id):
    doc=await deposit_collection.find_one({"_id":"deposit_requests"},{f"data.{request_id}":1}) or {}
    item=(doc.get("data",{}) or {}).get(request_id)
    return item if isinstance(item,dict) else None
async def find_active_request_for_user(user_id):
    """Find a pending Access Bot payment even when Telegram context was lost."""
    doc = await deposit_collection.find_one({"_id": "deposit_requests"}, {"data": 1}) or {}
    now_ms = int(time.time() * 1000)
    matches = []
    for request_id, info in (doc.get("data", {}) or {}).items():
        if not isinstance(info, dict) or info.get("status") != "pending":
            continue
        try:
            same_user = int(info.get("user_id", 0)) == int(user_id)
            not_expired = int(info.get("expires_ms", 0)) > now_ms
        except (TypeError, ValueError, OverflowError):
            continue
        if same_user and not_expired:
            matches.append((int(info.get("created_ms", 0) or 0), str(request_id), info))
    if not matches:
        return None, None
    _, request_id, info = max(matches)
    return request_id, info
async def patch_request(request_id, patch):
    global _active_request_cache_expires
    result=await deposit_collection.update_one({"_id":"deposit_requests",f"data.{request_id}":{"$exists":True}}, {"$set":{f"data.{request_id}.{k}":v for k,v in patch.items()}})
    if getattr(result,"matched_count",1)==0: raise RuntimeError("DEPOSIT_REQUEST_MISSING")
    if "status" in patch and patch["status"] != "pending":
        _active_request_by_user.clear()
        _active_request_cache_expires = 0.0
async def active_request(user_id):
    global _active_request_cache_expires
    now = time.monotonic()
    if now >= _active_request_cache_expires:
        async with _active_request_cache_lock:
            now = time.monotonic()
            if now >= _active_request_cache_expires:
                doc=await deposit_collection.find_one({"_id":"deposit_requests"},{"data":1}) or {}
                now_ms=int(time.time()*1000)
                active = {}
                for rid,info in (doc.get("data",{}) or {}).items():
                    if not isinstance(info,dict) or info.get("status") != "pending":
                        continue
                    try:
                        uid = int(info.get("user_id",0) or 0)
                        expires = int(info.get("expires_ms",0) or 0)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if uid > 0 and expires > now_ms:
                        active[uid] = rid
                _active_request_by_user.clear()
                _active_request_by_user.update(active)
                _active_request_cache_expires = time.monotonic() + ACTIVE_REQUEST_CACHE_SECONDS
    return _active_request_by_user.get(int(user_id))

async def api_request(method,path,payload,account):
    global http_session
    api_key=os.getenv(key_env(account),"").strip()
    if not api_key: raise RuntimeError("PAYMENT_API_KEY_MISSING")
    if http_session is None or http_session.closed:
        async with _http_session_lock:
            if http_session is None or http_session.closed:
                connector = aiohttp.TCPConnector(
                    limit=40, limit_per_host=20, ttl_dns_cache=300,
                    keepalive_timeout=30)
                http_session = aiohttp.ClientSession(
                    connector=connector,
                    timeout=aiohttp.ClientTimeout(
                        total=15, connect=3, sock_read=12))
    headers={"x-api-key":api_key,"Accept":"application/json"}
    if payload is not None: headers["Content-Type"]="application/json"
    try:
        async with http_session.request(method,NOBELOTS_API_BASE+path,headers=headers,json=payload,timeout=aiohttp.ClientTimeout(total=15,connect=3,sock_read=12)) as response:
            data=await response.json(content_type=None)
            if response.status<200 or response.status>=300 or not isinstance(data,dict) or data.get("status")!="success": raise RuntimeError("PAYMENT_PROVIDER_ERROR")
            return data
    except (aiohttp.ClientError,asyncio.TimeoutError) as exc: raise RuntimeError("PAYMENT_PROVIDER_UNREACHABLE") from exc
async def generate_auto_qr(amount,account):
    result=await api_request("POST","/api/payment/generate",{"amount":amount},account); data=result.get("data")
    if not isinstance(data,dict) or round(float(data.get("amount",amount)),2)!=amount: raise RuntimeError("INVALID_QR_RESPONSE")
    txn=str(data.get("transaction_id","")).strip(); image=str(data.get("qr_image",""))
    if not txn or "," not in image: raise RuntimeError("INVALID_QR_RESPONSE")
    raw=base64.b64decode(image.split(",",1)[1],validate=True)
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"): raise RuntimeError("INVALID_QR_IMAGE")
    return txn,raw
async def verify_auto_payment(info,utr):
    account=int(info.get("provider_account",1)); txn=str(info.get("provider_transaction_id","")).strip()
    data=(await api_request("POST","/api/payment/verify",{"utr":utr,"transaction_id":txn},account)).get("data")
    if not isinstance(data,dict): raise RuntimeError("PAYMENT_NOT_VERIFIED")
    got=re.sub(r"\s+","",str(data.get("utr",data.get("payment_reference","")))).upper()
    if str(data.get("transaction_id",""))!=txn or got!=re.sub(r"\s+","",utr).upper() or str(data.get("status","")).lower() not in {"verified","paid","completed"}: raise RuntimeError("PAYMENT_DETAILS_MISMATCH")
    amount=float(data.get("amount",0))
    if round(amount,2)!=int(info["amount"]): raise RuntimeError("AMOUNT_MISMATCH")
    return {"transaction_id":txn,"payment_reference":utr,"amount":amount,"source":"nobelots_api"}

def ledger_key(reference): return hashlib.sha256(re.sub(r"\s+","",reference).upper().encode()).hexdigest()
async def credit_balance(order,payment):
    user_id=int(order["user_id"]); user_str=str(user_id); amount=int(order["amount"]); ref=str(payment["payment_reference"]).strip(); key=ledger_key(ref)
    topup_type = "time" if order.get("topup_type") == "time" else "points"
    time_minutes = int(order.get("time_minutes", 0) or 0) if topup_type == "time" else 0
    if topup_type == "time" and not 1 <= time_minutes <= MAX_TIME_DURATION_MINUTES: raise RuntimeError("INVALID_TIME_TOPUP")
    balance_path=f"data.users.{user_str}.balance"; entry_path=f"data.payment_ledger.{key}"
    access_path=f"data.users.{user_str}.referral_access_until"
    pause_path=f"data.users.{user_str}.access_time_paused_at"
    paid_at=time.time()
    await users.update_one({"_id":"referral_data"},{"$setOnInsert":{"data":{"users":{},"payment_ledger":{}}}},upsert=True)
    current=await users.find_one({"_id":"referral_data"},{"data.payment_ledger":1,balance_path:1}) or {}; data=current.get("data",{})
    existing=(data.get("payment_ledger",{}) or {}).get(key)
    if existing:
        if (existing.get("request_id")==str(order["_id"]) and int(existing.get("user_id",-1))==user_id and int(existing.get("amount",-1))==amount): return int(existing.get("new_balance",0))
        raise RuntimeError("PAYMENT_REFERENCE_ALREADY_USED")
    balance=int((((data.get("users") or {}).get(user_str) or {}).get("balance",0)) or 0); new_balance=balance if topup_type == "time" else balance+amount
    current_access={"$convert":{"input":{"$ifNull":[f"${access_path}",0]},"to":"double","onError":0,"onNull":0}}
    pause_at={"$convert":{"input":{"$ifNull":[f"${pause_path}",0]},"to":"double","onError":0,"onNull":0}}
    resumed_access={"$cond":[
        {"$and":[{"$gt":[pause_at,0]},{"$gt":[current_access,0]}]},
        {"$add":[current_access,{"$max":[0,{"$subtract":[paid_at,pause_at]}]}]},
        current_access,
    ]}
    access_clock={"$cond":[
        {"$and":[{"$gt":[pause_at,0]},{"$gt":[current_access,0]}]},
        {"$add":[current_access,{"$max":[0,{"$subtract":[paid_at,pause_at]}]}]},
        {"$max":[current_access,paid_at]},
    ]}
    new_access={"$add":[access_clock,time_minutes*60]} if topup_type == "time" else resumed_access
    entry={"request_id":str(order["_id"]),"user_id":user_id,"amount":amount,"transaction_id":str(payment.get("transaction_id","")),"topup_type":topup_type,"time_minutes":time_minutes,"time_hours":time_minutes/60,"payment_provider":payment.get("source","manual_admin"),"paid_at":paid_at,"new_balance":new_balance,"access_purchase":True}
    result = await users.update_one(
        {"_id": "referral_data", entry_path: {"$exists": False}},
        [{"$set": {
            balance_path: {"$add": [
                {"$convert": {"input": {"$ifNull": [f"${balance_path}", 0]},
                               "to": "long", "onError": 0, "onNull": 0}}, amount if topup_type == "points" else 0]},
            f"data.users.{user_str}.access_bot_authorized": True,
            f"data.users.{user_str}.access_bot_authorized_at": paid_at,
            access_path: new_access,
            pause_path: 0,
            entry_path: entry,
        }}],
    )
    if getattr(result,"matched_count",0)==0:
        doc=await users.find_one({"_id":"referral_data"},{entry_path:1}) or {}; saved=((doc.get("data",{}).get("payment_ledger",{}) or {}).get(key) or {})
        if saved and saved.get("request_id")==str(order["_id"]) and int(saved.get("user_id",-1))==user_id and int(saved.get("amount",-1))==amount: return int(saved.get("new_balance",0))
        raise RuntimeError("BALANCE_CREDIT_NOT_CONFIRMED")
    return new_balance

async def read_credit_state(user_id):
    user = str(int(user_id))
    doc = await users.find_one({"_id": "referral_data"}, {f"data.users.{user}": 1}) or {}
    record = ((doc.get("data", {}).get("users", {}) or {}).get(user, {}) or {})
    return int(record.get("balance", 0) or 0), float(record.get("referral_access_until", 0) or 0)

async def create_request(update,context,mode,amount,account=0,topup_type="points",time_minutes=0):
    user_id = int(update.effective_user.id)
    lock = _request_creation_locks.setdefault(user_id, asyncio.Lock())
    async with lock:
        await _create_request_locked(update, context, mode, amount, account, topup_type, time_minutes)

async def _create_request_locked(update,context,mode,amount,account=0,topup_type="points",time_minutes=0):
    if context.job_queue is None:
        await update.effective_message.reply_text("Payment timer unavailable. Admin ko python-telegram-bot[job-queue] enable karna hoga; abhi payment QR generate nahi kiya.")
        return
    settings_shared=await shared_settings()
    minimum,_=limits(settings_shared)
    if topup_type == "time":
        valid_offers = time_offers(settings_shared)
        if (amount, int(time_minutes)) not in valid_offers:
            await update.effective_message.reply_text("Time access offer unavailable hai. Dobara Time Access open karein."); return
    if not minimum<=amount<=MAX_DEPOSIT_AMOUNT: await update.effective_message.reply_text(f"Minimum ₹{minimum:,}; maximum ₹{MAX_DEPOSIT_AMOUNT:,}."); return
    settings=await shared_upi(); rid=uuid.uuid4().hex[:12].upper(); txn=""
    if mode=="auto":
        if not auto_available(settings,account): await update.effective_message.reply_text("AutoPay UPI/API account configured nahi hai."); return
        upi=auto_upi(settings,account); txn,qr_bytes=await generate_auto_qr(amount,account); method=f"Auto (UPI {account})"
    else:
        account = int(account) if int(account) in (1, 2) else 1
        upi=manual_upi(settings,account)
        if not upi: await update.effective_message.reply_text(f"Manual UPI {account} abhi configured nahi hai."); return
        uri=f"upi://pay?pa={quote(upi)}&pn={quote(str(settings.get('name','Krishna Store')))}&am={amount}&cu=INR"; image=qrcode.make(uri); out=BytesIO(); image.save(out,format="PNG"); qr_bytes=out.getvalue(); method=f"Manual UPI {account}"
    created=int(time.time()*1000)
    reward = f"{format_time_duration(time_minutes)} access time" if topup_type == "time" else f"{amount:,} points"
    caption=(f'{em("upi")} <b>𝐔𝐏𝐈 𝐃ᴇᴘᴏꜱɪᴛ</b>\n\n{em("field")} <b>𝐑ᴇǫᴜᴇsᴛ 𝐈ᴅ:</b> <code>{rid}</code>\n{em("field")} <b>𝐀ᴍᴏᴜɴᴛ:</b> <b>₹{amount:,} → {reward}</b>\n{em("field")} <b>𝐌ᴇᴛʜᴏᴅ:</b> {html.escape(method)}\n{em("field")} <b>𝐔𝐏𝐈:</b> <code>{html.escape(upi)}</code>\n{em("field")} <b>𝐓ɪᴍᴇ 𝐋ᴇғᴛ:</b> <b>03:00</b>\n\n{em("scan")} <b>𝐒ᴄᴀɴ 𝐓ʜᴇ 𝐐𝐑 𝐂ᴏᴅᴇ 𝐀ɴᴅ 𝐂ᴏᴍᴘʟᴇᴛᴇ 𝐘ᴏᴜʀ 𝐏ᴀʏᴍᴇɴᴛ.</b>\n{em("warning")} <b>𝐏ᴀʏᴍᴇɴᴛ 𝐊ᴇ 𝐁ᴀᴀᴅ 𝐔𝐓𝐑 𝐘ᴀ 𝐏ᴀʏᴍᴇɴᴛ 𝐒ᴄʀᴇᴇɴsʜᴏᴛ 𝐒ᴜᴍɪᴛ 𝐊ᴀʀᴇɪɴ.</b>\n{em("warning")} <b>𝐂ᴏᴍᴘʟᴇᴛᴇ 𝐏ᴀʏᴍᴇɴᴛ 𝐖ɪᴛʜɪɴ 𝐓ʜᴇ 𝐓ɪᴍᴇ 𝐋ɪᴍɪᴛ.</b>')
    info={"user_id":update.effective_user.id,"username":update.effective_user.username or "","first_name":update.effective_user.first_name or "","amount":amount,"status":"pending","mode":mode,"created_ms":created,"expires_ms":created+PAYMENT_SESSION_SECONDS*1000,"provider_transaction_id":txn,"provider_account":account if mode=="auto" else None,"autopay_upi_id":upi if mode=="auto" else "","upi_id":upi,"topup_type":topup_type,"time_minutes":int(time_minutes),"time_hours":int(time_minutes)/60,"chat_id":update.effective_chat.id,"caption_template":caption}
    photo=BytesIO(qr_bytes); photo.name=f"payment_{rid}.png"; sent=await update.effective_message.reply_photo(photo=photo,caption=caption,parse_mode="HTML",reply_markup=payment_keyboard(rid)); info["message_id"]=sent.message_id
    try: await save_request(rid,info)
    except Exception:
        try: await context.bot.delete_message(chat_id=update.effective_chat.id,message_id=sent.message_id)
        except Exception: pass
        await update.effective_message.reply_text("Payment request save nahi hua; is QR par payment na karein. Dobara try karein."); return
    context.user_data["access_utr_order"]=rid
    context.job_queue.run_repeating(
        payment_countdown_job, interval=10.0, first=1.0,
        data=rid, name=f"payment_countdown_{rid}",
        job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 20},
    )

async def show_access_types(query):
    await query.edit_message_text(
        "💳 <b>Select Access Type</b>\n\nChoose what you want to add:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Points Access", callback_data="access_points")],
            [InlineKeyboardButton("Time Access", callback_data="access_time")],
            [InlineKeyboardButton("Main Menu", callback_data="access_home")],
        ]),
    )

async def show_methods(query, topup_type="points", amount=0, time_minutes=0):
    settings=await shared_upi(); rows=[]
    auto_callback = "access_auto" if topup_type == "points" else f"access_auto_time_{amount}_{time_minutes}"
    manual_callback = "access_manual" if topup_type == "points" else f"access_manual_time_{amount}_{time_minutes}"
    if any(auto_available(settings,a) for a in (1,2,3,4)): rows.append([InlineKeyboardButton("𝐀ᴜᴛᴏ 𝐃ᴇᴘᴏꜱɪᴛ",callback_data=auto_callback)])
    if any(manual_upi(settings,slot) for slot in (1,2)): rows.append([InlineKeyboardButton("𝐌ᴀɴᴜᴀʟ 𝐃ᴇᴘᴏꜱɪᴛ",callback_data=manual_callback)])
    rows.append([InlineKeyboardButton("Back",callback_data="access_time" if topup_type == "time" else "access_points")])
    await query.edit_message_text(method_prompt(),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(rows))

async def show_time_offers(query):
    offers = time_offers(await shared_settings())
    if not offers:
        await query.edit_message_text("Time Access offers abhi configured nahi hain.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="access_buy")]]))
        return
    rows = [[InlineKeyboardButton(f"₹{amount:,} → {format_time_duration(minutes)}", callback_data=f"access_time_offer_{amount}_{minutes}")] for amount, minutes in offers]
    rows.append([InlineKeyboardButton("Back", callback_data="access_buy")])
    await query.edit_message_text("⏳ <b>Time Access</b>\n\nFixed offer choose karein:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))

async def payment_countdown_job(context):
    rid = str(context.job.data)
    info = await read_request(rid)
    if not info or info.get("status") != "pending":
        context.job.schedule_removal()
        return
    remaining_ms = int(info.get("expires_ms", 0)) - int(time.time() * 1000)
    if remaining_ms <= 0:
        await patch_request(rid, {"status": "expired", "expired_at": datetime.now(timezone.utc)})
        caption = str(info.get("caption_template", "Payment session expired.")).replace(
            "03:00", "00:00", 1) + "\n\n⌛ Payment session expired. Please create a new request."
        try:
            await context.bot.edit_message_caption(
                chat_id=int(info.get("chat_id", info["user_id"])),
                message_id=int(info["message_id"]), caption=caption,
                parse_mode="HTML", reply_markup=None,
            )
        except Exception:
            pass
        context.job.schedule_removal()
        return
    seconds_left = (remaining_ms + 999) // 1000
    minutes, seconds = divmod(seconds_left, 60)
    caption = str(info.get("caption_template", "")).replace(
        "03:00", f"{minutes:02d}:{seconds:02d}", 1)
    try:
        await context.bot.edit_message_caption(
            chat_id=int(info.get("chat_id", info["user_id"])),
            message_id=int(info["message_id"]), caption=caption,
            parse_mode="HTML", reply_markup=payment_keyboard(rid),
        )
    except Exception:
        pass
async def show_amounts(query,prefix):
    minimum,amounts=limits(await shared_settings()); amounts=amounts or [minimum]
    await query.edit_message_text(amount_prompt()+f'\n\n{em("field")} <b>𝐌ɪɴɪᴍᴜᴍ 𝐃ᴇᴘᴏꜱɪᴛ: ₹{minimum:,}</b>',parse_mode="HTML",reply_markup=amount_keyboard(amounts,prefix))
async def enter_utr(query,context,rid):
    info=await read_request(rid)
    if not info or int(info.get("user_id",0))!=query.from_user.id or info.get("status")!="pending": await query.answer("Payment session nahi mila ya band hai.",show_alert=True); return
    if int(time.time()*1000)>=int(info.get("expires_ms",0)): await patch_request(rid,{"status":"expired"}); await query.answer("Payment session expire ho gaya.",show_alert=True); return
    context.user_data["access_utr_order"]=rid
    context.user_data.pop("access_manual_wait_photo", None)
    await query.message.reply_text(f'{em("utr")} <b>𝐄ɴᴛᴇʀ 𝐘ᴏᴜʀ 𝐔𝐓𝐑 𝐅ɪʀsᴛ</b>',parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Cancel Submission",callback_data="cancel_deposit_utr")]]))
async def send_payment_success(bot, user_id, rid, info):
    amount=int(info["amount"]); balance=int(info.get("new_balance",0)); txn=str(info.get("transaction_id","manual"))
    if info.get("topup_type") == "time":
        minutes=int(info.get("time_minutes",0) or 0); expiry=float(info.get("new_access_until",0) or 0)
        expiry_text=datetime.fromtimestamp(expiry).strftime("%d-%m-%Y %I:%M %p") if expiry else "N/A"
        reward=f'{em("points_added")} <b>𝐓ɪᴍᴇ 𝐀ᴅᴅᴇᴅ:</b> +{format_time_duration(minutes)}\n<b>𝐀ᴄᴄᴇss 𝐕ᴀʟɪᴅ 𝐔ɴᴛɪʟ:</b> {expiry_text}'
    else:
        reward=f'{em("points_added")} <b>𝐏ᴏɪɴᴛs 𝐀ᴅᴅᴇᴅ:</b> +{amount}\n{em("new_balance")} <b>𝐍ᴇᴡ 𝐁ᴀʟᴀɴᴄᴇ:</b> {balance}'
    text=(f'{em("payment_received")} <b>𝐏ᴀʏᴍᴇɴᴛ 𝐑ᴇᴄᴇɪᴠᴇᴅ · ₹{amount:,}</b>\n\n{reward}\n'
          f'{em("transaction")} <b>𝐓ʀᴀɴꜱᴀᴄᴛɪᴏɴ 𝐈ᴅ:</b> <code>{html.escape(txn)}</code>')
    markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("𝐆ᴇᴛ 𝐈ɴᴠᴏɪᴄᴇ",callback_data=f"access_invoice_{rid}")],
        [InlineKeyboardButton("𝐁ᴏᴛ 𝐋ɪɴᴋ",url=SECOND_BOT_LINK)],
    ])
    await bot.send_message(chat_id=user_id,text=text,parse_mode="HTML",reply_markup=markup)
async def send_invoice(bot, chat_id, rid, info):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    amount=int(info["amount"]); balance=int(info.get("new_balance",0)); out=BytesIO(); pdf=canvas.Canvas(out,pagesize=A4)
    pdf.setTitle(f"Payment Invoice {rid}"); pdf.setFont("Helvetica-Bold",20); pdf.drawString(55,780,"PAYMENT RECEIPT")
    if info.get("topup_type") == "time":
        expiry=float(info.get("new_access_until",0) or 0)
        rows=[("Invoice ID",rid),("Payment Status","SUCCESSFUL"),("User ID",str(info.get("user_id",chat_id))),("Amount Received",f"INR {amount:.2f}"),("Top-up Type","Time"),("Time Added",format_time_duration(int(info.get("time_minutes",0) or 0))),("Access Valid Until",datetime.fromtimestamp(expiry).strftime("%d-%m-%Y %I:%M:%S %p") if expiry else "N/A"),("UPI Transaction ID",str(info.get("transaction_id","manual"))),("Date & Time",datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")),("Payment Method","UPI / verified payment")]
    else:
        rows=[("Invoice ID",rid),("Payment Status","SUCCESSFUL"),("User ID",str(info.get("user_id",chat_id))),("Amount Received",f"INR {amount:.2f}"),("Top-up Type","Points"),("Points Added",str(amount)),("New Balance",str(balance)),("UPI Transaction ID",str(info.get("transaction_id","manual"))),("Date & Time",datetime.now().strftime("%d-%m-%Y %I:%M:%S %p")),("Payment Method","UPI / verified payment")]
    y=742
    for key,value in rows:
        pdf.setFont("Helvetica-Bold",10); pdf.drawString(55,y,key+":"); pdf.setFont("Helvetica",10); pdf.drawString(205,y,str(value)[:75]); y-=25
    pdf.showPage(); pdf.save(); out.seek(0); out.name=f"invoice_{rid}.pdf"
    await bot.send_document(chat_id=chat_id,document=out,caption=f"🧾 Payment Invoice · {rid}")
async def verify_utr(update,context,utr):
    rid=context.user_data.get("access_utr_order")
    if not re.fullmatch(r"[A-Z0-9]{8,35}",utr):
        return
    if not rid:
        rid, active_info = await find_active_request_for_user(update.effective_user.id)
        if rid:
            context.user_data["access_utr_order"] = rid
        else:
            await update.effective_message.reply_text("Koi active payment request nahi mili. Pehle payment QR generate karein.")
            return
    info=await read_request(rid)
    if not info or int(info.get("user_id",0))!=update.effective_user.id or info.get("status")!="pending": context.user_data.pop("access_utr_order",None); return
    if int(time.time()*1000)>=int(info.get("expires_ms",0)): await patch_request(rid,{"status":"expired"}); await update.effective_message.reply_text("Payment session expire ho gaya. /start karke naya deposit banayein."); context.user_data.pop("access_utr_order",None); return
    if info.get("mode") == "manual":
        try:
            await patch_request(rid,{"utr":utr,"utr_submitted_at":datetime.now(timezone.utc)})
            context.user_data["access_manual_wait_photo"] = True
            await update.effective_message.reply_text("✅ UTR receive ho gaya. Ab payment receipt ka photo/screenshot bhejein:")
        except Exception:
            await update.effective_message.reply_text("⚠️ UTR save nahi ho paya. Thodi der baad dobara bhejein.")
        return
    status=await update.effective_message.reply_text("Payment verify ho rahi hai, please wait...")
    try:
        if info.get("mode")=="auto":
            payment=await verify_auto_payment(info,utr); balance=await credit_balance({**info,"_id":rid},payment); balance,access_until=await read_credit_state(info["user_id"])
            await patch_request(rid,{"status":"paid","utr":utr,"transaction_id":payment["transaction_id"],"payment_reference":utr,"new_balance":balance,"new_access_until":access_until,"paid_at":datetime.now(timezone.utc)})
            info.update({"transaction_id":payment["transaction_id"],"new_balance":balance,"new_access_until":access_until})
            await notify_owner_access_payment(context, rid, info)
            try: await status.delete()
            except Exception: pass
            await send_payment_success(context.bot,update.effective_user.id,rid,info)
    except Exception: await status.edit_text("⚠️ Payment verify nahi hui. UTR/payment details check karke active session mein dobara try karein.")
    context.user_data.pop("access_utr_order",None)

async def photo_handler(update, context):
    message = update.effective_message
    rid = context.user_data.get("access_utr_order")
    if not message or not rid:
        if message:
            await message.reply_text("Pehle active manual payment request par ‘Enter UTR / Send Screenshot’ dabayein.")
        return
    info = await read_request(rid)
    if not info or int(info.get("user_id", 0)) != update.effective_user.id or info.get("status") != "pending":
        context.user_data.pop("access_utr_order", None)
        await message.reply_text("Payment session active nahi hai. Naya manual request banayein.")
        return
    if info.get("mode") != "manual":
        await message.reply_text("Screenshot submission sirf manual payment ke liye hai. Auto payment mein UTR bhejein.")
        return
    if not context.user_data.get("access_manual_wait_photo") or not info.get("utr"):
        await message.reply_text("Pehle apna UTR bhejein; uske baad payment receipt ka photo maanga jayega.")
        return
    if int(time.time() * 1000) >= int(info.get("expires_ms", 0)):
        await patch_request(rid, {"status": "expired", "expired_at": datetime.now(timezone.utc)})
        context.user_data.pop("access_utr_order", None)
        await message.reply_text("Payment session expire ho gaya. Naya manual request banayein.")
        return
    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        file_id = message.document.file_id
    else:
        await message.reply_text("Kripya payment ka screenshot/photo bhejein.")
        return

    await patch_request(rid, {
        "status": "awaiting_approval", "proof_file_id": file_id,
        "proof_type": "photo", "proof_submitted_at": datetime.now(timezone.utc),
    })
    reward_line = (f'Amount: <b>₹{int(info["amount"]):,}</b> → <b>{format_time_duration(int(info.get("time_minutes", 0)))} time</b>\n'
                   if info.get("topup_type") == "time" else
                   f'Amount: <b>₹{int(info["amount"]):,}</b> → <b>{int(info["amount"]):,} points</b>\n')
    admin_caption = (
        f'🧾 <b>Manual Deposit Screenshot</b>\n'
        f'User: <code>{int(info["user_id"])}</code>\n'
        f'{reward_line}'
        f'UTR: <code>{html.escape(str(info.get("utr", "")))}</code>\n'
        f'Request: <code>{html.escape(str(rid))}</code>\n'
        f'UPI: <code>{html.escape(str(info.get("upi_id", "")))}</code>'
    )
    buttons = InlineKeyboardMarkup([[InlineKeyboardButton(f'✅ Approve +{int(info["amount"])}', callback_data=f"access_approve_{rid}"), InlineKeyboardButton("❌ Reject", callback_data=f"access_reject_{rid}")]])
    try:
        await context.bot.send_photo(
            chat_id=OWNER_ID, photo=file_id, caption=admin_caption,
            parse_mode="HTML", reply_markup=buttons,
        )
    except Exception:
        await patch_request(rid, {"status": "pending", "proof_file_id": None, "proof_type": None})
        await message.reply_text("Screenshot admin tak nahi pahunchi. Thodi der baad dobara bhejein.")
        return
    context.user_data.pop("access_manual_wait_photo", None)
    context.user_data.pop("access_utr_order", None)
    await message.reply_text("✅ Aapka UTR aur payment photo admin ko bhej diya gaya hai. Kripya verification ke liye pratiksha karein.")

async def update_admin_review_message(query, text):
    if query.message and query.message.photo:
        await query.edit_message_caption(caption=text, reply_markup=None)
    else:
        await query.edit_message_text(text=text, reply_markup=None)

async def admin_action(query,context,rid,approve):
    if query.from_user.id!=OWNER_ID:
        await query.answer("Admin only",show_alert=True)
        return
    lock = _admin_action_locks.setdefault(str(rid), asyncio.Lock())
    async with lock:
        info=await read_request(rid)
        if not info or info.get("status")!="awaiting_approval":
            await query.answer("Order already closed",show_alert=True)
            return
        if not approve:
            await patch_request(rid,{"status":"rejected"})
            await query.answer("Deposit rejected")
            await update_admin_review_message(query,"❌ Deposit request rejected.")
            return
        utr = str(info.get("utr", "")).strip()
        if not utr and not info.get("proof_file_id"):
            await query.answer("No UTR or payment screenshot was submitted.", show_alert=True)
            return
        reference = utr or f"PHOTO-{rid}"
        payment={"payment_reference":reference,"transaction_id":reference,"source":"manual_admin"}
        try:
            balance=await credit_balance({**info,"_id":rid},payment); balance,access_until=await read_credit_state(info["user_id"])
            await patch_request(rid,{"status":"paid","transaction_id":payment["transaction_id"],"payment_reference":reference,"new_balance":balance,"new_access_until":access_until,"paid_at":datetime.now(timezone.utc)})
        except Exception as exc:
            print(f"Manual approval failed for {rid}: {type(exc).__name__}")
            await update_admin_review_message(
                query, "⚠️ Approval failed. Balance credit nahi hua; dobara try karein.")
            await query.answer("Approval failed. Please retry.", show_alert=True)
            return
        await query.answer("Deposit approved")
        reward = f'{format_time_duration(int(info.get("time_minutes", 0)))} time' if info.get("topup_type") == "time" else f'₹{info["amount"]:,} points'
        await update_admin_review_message(query,f'✅ Approved. User credited +{reward}. Balance: {balance}')
        info.update({"transaction_id":payment["transaction_id"],"new_balance":balance,"new_access_until":access_until})
        await notify_owner_access_payment(context, rid, info)
        await send_payment_success(context.bot,info["user_id"],rid,info)
async def callback(update,context):
    q=update.callback_query
    if not q:return
    data=str(q.data or "")
    if not (data.startswith("access_approve_") or data.startswith("access_reject_")):
        await q.answer()
    if data in ("access_buy","access_home"): await show_access_types(q)
    elif data == "access_points": await show_methods(q, "points")
    elif data == "access_time": await show_time_offers(q)
    elif data.startswith("access_time_offer_"):
        try:
            amount, minutes = map(int, data.rsplit("_", 2)[-2:])
            if (amount, minutes) not in time_offers(await shared_settings()): raise ValueError
        except (ValueError, IndexError):
            await q.answer("Time offer unavailable", show_alert=True); return
        await show_methods(q, "time", amount, minutes)
    elif data.startswith("access_auto_time_"):
        parts = data.split("_")
        if len(parts) == 5:
            amount, minutes = int(parts[3]), int(parts[4]); s=await shared_upi()
            rows=[[InlineKeyboardButton(f"UPI {a}", callback_data=f"access_auto_time_{a}_{amount}_{minutes}")] for a in (1,2,3,4) if auto_available(s,a)]
            rows.append([InlineKeyboardButton("Back", callback_data=f"access_time_offer_{amount}_{minutes}")])
            await q.edit_message_text(upi_prompt(), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
        else:
            _, _, _, account, amount, minutes = parts
            await create_request(update, context, "auto", int(amount), int(account), "time", int(minutes))
    elif data.startswith("access_manual_time_"):
        parts = data.split("_")
        if len(parts) == 5:
            amount, minutes = int(parts[3]), int(parts[4]); s=await shared_upi()
            rows=[[InlineKeyboardButton(f"UPI {slot}", callback_data=f"access_manual_time_{slot}_{amount}_{minutes}")] for slot in (1,2) if manual_upi(s,slot)]
            rows.append([InlineKeyboardButton("Back", callback_data=f"access_time_offer_{amount}_{minutes}")])
            await q.edit_message_text("Choose Manual UPI:", reply_markup=InlineKeyboardMarkup(rows))
        else:
            _, _, _, slot, amount, minutes = parts
            await create_request(update, context, "manual", int(amount), int(slot), "time", int(minutes))
    elif data=="access_auto":
        s=await shared_upi(); rows=[[InlineKeyboardButton(f"UPI {a}",callback_data=f"access_account_{a}")] for a in (1,2,3,4) if auto_available(s,a)]; rows.append([InlineKeyboardButton("Back",callback_data="access_points")]); await q.edit_message_text(upi_prompt(),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(rows))
    elif data=="access_manual":
        s=await shared_upi()
        rows=[[InlineKeyboardButton(f"𝐔𝐏𝐈 {slot}",callback_data=f"access_manual_{slot}")] for slot in (1,2) if manual_upi(s,slot)]
        rows.append([InlineKeyboardButton("Back",callback_data="access_buy")])
        await q.edit_message_text("Choose Manual UPI:",reply_markup=InlineKeyboardMarkup(rows))
    elif data in ("access_manual_1","access_manual_2"):
        slot=int(data.rsplit("_",1)[1]); s=await shared_upi()
        if not manual_upi(s,slot): await q.answer(f"Manual UPI {slot} unavailable",show_alert=True); return
        context.user_data["manual_upi_slot"]=slot
        await show_amounts(q,f"manual_amt_{slot}_")
    elif data.startswith("access_account_"):
        a=int(data.rsplit("_",1)[1]); s=await shared_upi()
        if not auto_available(s,a): await q.answer("UPI/API account unavailable",show_alert=True); return
        await show_amounts(q,f"autodep_{a}_")
    elif data.startswith("manual_amt_"):
        value=data.removeprefix("manual_amt_")
        slot=1
        if value.startswith(("1_","2_")):
            slot_text,value=value.split("_",1); slot=int(slot_text)
        if value=="other": context.user_data["access_custom_mode"]=f"manual:{slot}"; context.user_data["manual_upi_slot"]=slot; low,_=limits(await shared_settings()); await q.edit_message_text(f"➕ <b>Enter Manual Deposit Amount (UPI {slot})</b>\nMinimum ₹{low:,}; maximum ₹{MAX_DEPOSIT_AMOUNT:,}:",parse_mode="HTML")
        else: await create_request(update,context,"manual",int(value),slot)
    elif data.startswith("autodep_"):
        _,a,v=data.split("_",2); a=int(a)
        if v=="other": context.user_data["access_custom_mode"]=f"auto:{a}"; low,_=limits(await shared_settings()); await q.edit_message_text(f"➕ <b>Enter Custom Deposit Amount</b>\nMinimum ₹{low:,}; maximum ₹{MAX_DEPOSIT_AMOUNT:,}:",parse_mode="HTML")
        else: await create_request(update,context,"auto",int(v),a)
    elif data.startswith("access_utr_"): await enter_utr(q,context,data.rsplit("_",1)[1])
    elif data.startswith("access_invoice_"):
        rid=data.rsplit("_",1)[1]; info=await read_request(rid)
        if not info or int(info.get("user_id",0))!=q.from_user.id or info.get("status")!="paid": await q.answer("Invoice unavailable.",show_alert=True); return
        await send_invoice(context.bot,q.from_user.id,rid,info)
    elif data=="cancel_deposit_utr": context.user_data.pop("access_utr_order",None); await q.edit_message_text("UTR entry cancelled.")
    elif data.startswith("access_approve_"): await admin_action(q,context,data.rsplit("_",1)[1],True)
    elif data.startswith("access_reject_"): await admin_action(q,context,data.rsplit("_",1)[1],False)
    elif data.startswith("access_cancel_"):
        rid=data.rsplit("_",1)[1]; info=await read_request(rid)
        if info and int(info.get("user_id",0))==q.from_user.id and info.get("status")=="pending": await patch_request(rid,{"status":"cancelled"}); context.user_data.pop("access_utr_order",None); await q.edit_message_caption("Payment cancelled. /start karke naya deposit kar sakte hain.")
async def start(update,context):
    if update.effective_message: await update.effective_message.reply_text(intro(),parse_mode="HTML",reply_markup=main_menu())
async def text_handler(update,context):
    m=update.effective_message
    if not m or not m.text:return
    mode=context.user_data.get("access_custom_mode")
    if mode:
        value=re.sub(r"[\s,₹]","",m.text); minimum,_=limits(await shared_settings())
        if not value.isdigit() or not minimum<=int(value)<=MAX_DEPOSIT_AMOUNT: await m.reply_text(f"Whole number ₹{minimum:,} se ₹{MAX_DEPOSIT_AMOUNT:,} ke beech bhejein."); return
        context.user_data.pop("access_custom_mode",None)
        if mode.startswith("manual"):
            slot=int(mode.split(":",1)[1]) if ":" in mode else 1
            await create_request(update,context,"manual",int(value),slot)
        else: await create_request(update,context,"auto",int(value),int(mode.split(":",1)[1]))
        return
    await verify_utr(update,context,re.sub(r"\s+","",m.text).upper())
async def main():
    global http_session
    app=ApplicationBuilder().token(ACCESS_BOT_TOKEN).concurrent_updates(16).build(); app.add_handler(CommandHandler("start",start)); app.add_handler(CallbackQueryHandler(callback)); app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,text_handler))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, photo_handler))
    await app.initialize(); await app.start(); await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    try:
        while True: await asyncio.sleep(3600)
    finally:
        await app.updater.stop(); await app.stop(); await app.shutdown()
        if http_session and not http_session.closed: await http_session.close()
        mongo_client.close()
if __name__=="__main__": asyncio.run(main())
