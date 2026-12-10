# Krishna Bot Final — Two-Bot Access System

This repository contains two bot programs:

- `first_bot.py` — Access Purchase Bot. It sells fixed ₹100 access, uses the Main Bot's manual UPI and AutoPay payment flow, and credits the Main Bot balance after verification.
- `second_bot.py` — the existing Krishna OTP/Main Bot, copied from the working bot.

Both programs use the same MongoDB database. After a valid payment is verified in the First Bot, it atomically adds `+100` to the user's `data.users.<telegram_id>.balance` and writes the same `data.payment_ledger` style record used by the Main Bot. The payment-reference key prevents duplicate credit if a verification callback is retried.

The First Bot reads the same `upi_settings`, `deposit_requests`, and `referral_data` documents used by the Main Bot. It uses the same `NOBELOTS_API_KEY`, `NOBELOTS_API_KEY_2`, and `NOBELOTS_API_KEY_3` AutoPay provider keys and shared UPI settings. The only payment restriction is that the access amount is always exactly ₹100.

## Environment

First Bot:

```text
ACCESS_BOT_TOKEN=<first bot token>
SECOND_BOT_LINK=https://t.me/KrishnnnaaOtpBot
```

The First Bot also reads the existing shared `MONGO_URI`, `MONGO_DB_NAME`, `OWNER_ID`, and `NOBELOTS_API_KEY*` variables from the same `.env` used by the Main Bot. Do not configure a separate UPI ID or payment API for the First Bot.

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
