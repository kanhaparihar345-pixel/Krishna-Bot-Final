# Krishna Bot Final — Two-Bot Access System

This repository contains two bot programs:

- `first_bot.py` — Access/Deposit Bot. It mirrors the Main Bot's deposit prompts, amount presets/custom amount, UPI selection, AutoPay/manual options, custom-emoji styling, and payment request schema.
- `second_bot.py` — the existing Krishna OTP/Main Bot, copied from the working bot.

Both programs use the same `krishna_otp_bot` MongoDB database. The Access Bot offers both Points Access and Time Access. A valid Points payment is credited 1:1 to `data.users.<telegram_id>.balance`; a valid Time payment extends `data.users.<telegram_id>.referral_access_until` using the same time-top-up offers configured by the Main Bot. Both payment types are recorded in the shared `data.payment_ledger` format and guarded against duplicate credit.

The Access Bot reads the same `settings.bot_settings`, `upi_settings`, `deposit_requests`, and `users.referral_data` documents as the Main Bot. It reuses the existing `NOBELOTS_API_KEY`, `NOBELOTS_API_KEY_2`, `NOBELOTS_API_KEY_3`, and `NOBELOTS_API_KEY_4` environment variables and MongoDB UPI settings; do not add a separate UPI ID or payment API configuration. AutoPay UPI 4 is stored as `upi_settings.data.autopay_upi_4`; set it from the Main Bot admin panel, and both bots will use it automatically. Deposit minimum and preset amounts come from the shared Main Bot settings, with custom amounts supported up to ₹100,000. A successful Access Bot payment marks the Telegram user as authorized for the Main Bot, adds the points to the existing wallet balance, and sends a receipt with invoice and Main Bot link buttons. The Main Bot silently ignores non-admin users without an Access Bot purchase.

Referral/free access time in the Main Bot is frozen for users until their Access Bot purchase is confirmed (or an admin grants authorization). The remaining time is preserved in MongoDB across restarts; after authorization, the countdown resumes from the frozen balance.

## Environment

First Bot:

```text
ACCESS_BOT_TOKEN=<first bot token>
```

The Access Bot uses the shared `MONGO_URI`, `OWNER_ID`, and `NOBELOTS_API_KEY*` variables from the same `.env` used by the Main Bot. For UPI 4, add `NOBELOTS_API_KEY_4=<provider key for UPI 4>` to that environment. Both scripts must point to the same `krishna_otp_bot` database. Do not configure a separate UPI ID or payment API for the Access Bot.

## Run

Install dependencies once:

```bash
pip install -r requirements.txt
```

Run each bot as a separate process/service:

```bash
python first_bot.py
python second_bot.py
```

AutoPay payments are verified through the shared provider API. Manual UPI payments use the same UTR-to-admin approval path. After a verified payment, the shared `referral_data` balance is credited exactly once and the user receives the Second Bot link.

The Main Bot no longer hosts or requires the device-verification web app, and it no longer checks required-channel/group membership before showing the menu. After the existing Access Bot purchase authorization allows a user through, `/start` opens the Main Bot menu directly. Automatic Firebase scans are always enabled in code: the bot runs a startup pass, then repeats at five-minute intervals with up to fifteen bounded workers, including while SMS polling is active. The worker limit needs no `.env` setting; `FIREBASE_AUTO_SCAN_INTERVAL_SECONDS` can tune the cadence. Manual scan controls remain available. Admins also have a destructive **Replace & Rescan** control: after confirmation it persists an empty cached number pool, rescans every configured Firebase database with 50 workers, reads up to 300 messages per device, and applies all existing filters. Transient device/database errors retry with exponential backoff; if retries are exhausted or the scan is cancelled, the previous cached pool is restored instead of leaving a partial replacement.

Regular users can now open only one live OTP number per session. The concurrent 5–10-number mode is hidden from regular-user menus and protected server-side for owner/admin accounts only. The continuous OTP poller runs at a 0.5-second minimum interval and keeps checking every active session until its session timer expires or the user cancels it. `OTP_POLL_INTERVAL_SECONDS` may be increased for lower traffic, but values below `0.5` are clamped.

Successful OTP deliveries also send an alert directly to the `@KrishnaaAlerts` group; configure `OTP_ALERT_GROUP_CHAT_ID` if its username changes. The bot must be a member with permission to post there. The alert contains only the `Get OTP Bot` inline button. The first successfully delivered OTP creates a durable global lock in MongoDB (`locked_otp_numbers`), so that number cannot be allocated to another user/session later. A temporary lock is released only when private Telegram delivery fails, allowing a safe retry.
