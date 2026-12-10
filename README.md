# Krishna Bot Final — Two-Bot Access System

This repository contains two bot programs:

- `first_bot.py` — Access Purchase Bot. It sells a fixed ₹100 access credit, accepts a UTR, and sends the order to the admin for manual payment verification.
- `second_bot.py` — the existing Krishna OTP/Main Bot, copied from the working bot.

Both programs use the same MongoDB database. After the admin approves a valid payment in the First Bot, it atomically adds `+100` to the user's `data.users.<telegram_id>.balance` in the `referral_data` document and appends a `kind=admin_add` balance-ledger event. That is the ledger format already recognized by the Second Bot's paid-access checks. An order-id ledger prevents duplicate credit if an approval callback is retried.

The First Bot reads the same `upi_settings` document used by the main wallet, including its `manual_upi_id` and merchant name, and generates the same UPI payment style with the amount locked to exactly ₹100. It does not expose the main bot's larger deposit amounts.

## Environment

First Bot:

```text
ACCESS_BOT_TOKEN=<first bot token>
ACCESS_BOT_ADMIN_ID=<admin Telegram ID>
MONGO_URI=<shared MongoDB URI>
MONGO_DB_NAME=krishna_otp_bot
ACCESS_BOT_UPI_ID=<optional fallback only; shared MongoDB UPI is preferred>
ACCESS_BOT_UPI_NAME=Krishna Access
SECOND_BOT_LINK=https://t.me/KrishnnnaaOtpBot
```

Second Bot keeps its existing variables, including `BOT_TOKEN`, `MONGO_URI`, and `BOT_USERNAME`. Use the same `MONGO_URI` and database name for both processes.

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

The First Bot does not claim automatic payment verification. The admin must verify the UTR/payment before pressing **Verify & Add ₹100**. Remote payment data is not deleted or altered; only the shared balance and access-order records are updated.
