<!-- source: architecture.ru.md sha256:05fd14779be6 -->
**English** · [Русский](architecture.ru.md)

# Architecture

## Overview

```
                 ┌──────────── tailnet (Tailscale, WireGuard) ────────────┐
                 │                                                        │
  Android phone ───┐                                                      │
  iPhone ──────────┼──►  Raspberry Pi 5 (at home)                         │
  Mac ─────────────┘     ├─ Docker: Firefly III + MariaDB + cron + importer│
                 │       ├─ balance-viewer        :8765 (HTTPS via         │
                 │       │                         tailscale serve)        │
                 │       ├─ Telegram bot          (outbound requests)      │
                 │       ├─ ops-tui               (terminal over SSH)      │
                 │       └─ USB backup via udev                            │
                 │                                                        │
                 │  Mac: nightly backup 3:00, morning check 10:00         │
                 └────────────────────────────────────────────────────────┘
```

The web services are reachable neither from the home network (LAN) nor from
the internet. Firefly is bound to loopback, and `tailscale serve` exposes it to
the tailnet; balance-viewer is bound to the Tailscale interface or to
loopback. ufw denies incoming traffic by default; only SSH is open (key-only
login). Tailscale Funnel — publishing to the internet — is off.

## Components

| Component | Technology | Role |
| --- | --- | --- |
| Firefly III | PHP, MariaDB, Docker | Double-entry ledger, multi-currency, budgets, subscriptions, REST API |
| balance-viewer | Python stdlib `http.server` + `requests`; framework-free HTML/CSS/JS | Mobile app for two: viewing, entering, editing, reconciling |
| Telegram bot | `python-telegram-bot` | Quick button-driven entry of expenses, income and transfers |
| currency-rates | Python stdlib | ECB rates: the Mac downloads, the Pi imports into Firefly from a local file |
| ops-tui | Python `curses` | Status panel for the whole stack and common actions on the Pi |
| Backup scripts | bash, GPG, systemd, udev, launchd | Two independent backup paths and the watchdog checks |

## Principles that hold the architecture together

1. **One source of truth.** Every transaction lives only in Firefly. Neither
   the bot nor balance-viewer keeps its own copy of the ledger: nothing to
   sync and nothing extra to protect.
2. **The Firefly token never leaves the Pi.** The browser talks to
   balance-viewer, and balance-viewer talks to the Firefly API. The token
   appears nowhere in the HTML or JS.
3. **The page is assembled into a single HTTP response.** The server inlines
   CSS and JS into the HTML. There are no separate `/static/*` paths — so no
   new paths, each of which would need its own authorisation decision.
4. **Refuse rather than degrade silently.** On start-up balance-viewer
   assembles the page and won't run if a file is missing or a placeholder
   wasn't substituted.
5. **The Mac downloads rates; the Pi only imports them.** The Pi doesn't go to
   the internet for data that can be brought in locally.

## Where things live on the Pi

| Path | Contents |
| --- | --- |
| `~/firefly/` | `docker-compose.yml` and the secrets files (chmod 600) |
| `~/finance-bot/` | the bot, its `venv`, `.env`, and balance-viewer's state (users, preferences, rates) |
| `~/balance-viewer/` | balance-viewer code only; a deploy replaces the whole directory |
| USB drive | encrypted backups, the latest 30 |

State and code are separated on purpose: a deploy can overwrite
`~/balance-viewer/` entirely without touching any data.

## Known limitations

- The balance-viewer server is single-threaded — unnoticeable with two users
- Sessions live in process memory: a restart logs both users out
- No caching of Firefly responses

The order of work if scale is ever needed: sessions on disk → TTL cache →
multi-threaded server with locks.
