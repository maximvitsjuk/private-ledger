<!-- source: README.ru.md sha256:6805cafbd2b3 -->
**English** · [Русский](README.ru.md)

# Telegram bot: quick entry

A bot for recording a transaction in Firefly III from a phone in a few
seconds. It runs on the Pi as a systemd service and talks to Firefly over the
local API.

## What it does

| Command | What it does |
| --- | --- |
| `/spend` | Expense: amount → category → account, all via buttons |
| `/income` | Income |
| `/transfer` | Transfer between our own accounts |
| `/recent` | Latest transactions |
| `/budget` | Budget status |
| `/stats` | Spending summary |
| `/piggy` | Savings goals |
| `/settings` | Personal settings |

## Privacy limits

- Responds only to users listed in `ALLOWED_USER_IDS`
- Only short, hand-typed lines pass through the bot. Statements, full balances
  and transaction history are never sent via Telegram — a leaked bot token
  doesn't expose financial history
- The bot has no database of its own: everything is written straight to
  Firefly

## Installation

```bash
mkdir -p ~/finance-bot && cd ~/finance-bot
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env    # fill in on the Pi; values never go into git
sudo cp rybka-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rybka-bot
```

The variables are listed in `.env.example`: the bot token, the Firefly URL and
token, and the list of allowed users.

## Relationship with balance-viewer

balance-viewer creates transactions in exactly the same format as the bot:
records from the two sources are indistinguishable in Firefly. The lists of
hidden categories and savings accounts are kept consistent between them.
