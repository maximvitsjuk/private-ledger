<!-- source: README.ru.md sha256:89ba1ad4bccd -->
**English** · [Русский](README.ru.md)

# Family finances on hardware we own

A money-tracking system for two people in which the data never physically
leaves the house: Firefly III on a Raspberry Pi 5, reachable only over
Tailscale, a custom mobile web app on top of the Firefly API, a Telegram bot
for quick entry, and two independent encrypted backups that are proven by
restoring them, not by trusting a log line.

This is a portfolio case: the code and documentation come from a real system
that my wife and I used every day from June to September 2026. In December
2026 the system was decommissioned: the final backup was verified by
restoring it and is archived. Real amounts, account names and addresses have
been replaced.

> **How it was built.** The code was written by AI (Claude) under my
> direction: the requirements, the architectural decisions, the things we
> chose not to build, and verification on a real device are mine. I set up
> the Pi, Docker, Firefly and the network by hand. The full, honest account is
> in [working with AI](docs/ai-collaboration.md).

## At a glance

| Question | Answer |
| --- | --- |
| What | Household finance tracking: accounts across several banks and currencies, budgets, subscriptions, savings goals, reconciliation against Revolut statements |
| Why | No third party gets access to our financial data — no aggregator, no SaaS, no cloud monitoring |
| Who | Me as architect, product owner and reviewer; Claude as the implementer; my wife as the second, non-technical user the interface was designed around |
| Where | A Raspberry Pi 5 at home; phones and a Mac connect over Tailscale; nothing is exposed to the internet |
| When | 2026-06-02 to 2026-12-14: 102 commits, with the most intensive stretch on 2026-08-19 … 2026-08-26; in daily use from June to September 2026 |

## What it looks like

[Preview video, 28 seconds](docs/screenshots/demo-preview.mp4): accounts,
balance, transactions, subscriptions, entering an expense, settings, the bot.
The interface is in English by default and switches to Russian in settings.
Amounts are hidden behind dots and revealed by pressing and holding a card.

<p>
<img src="docs/screenshots/01-login.png" width="160" alt="Sign-in">
<img src="docs/screenshots/02-accounts.png" width="160" alt="Accounts">
<img src="docs/screenshots/03-balance-settings.png" width="160" alt="Balance and settings">
<img src="docs/screenshots/04-add-expense.png" width="160" alt="New expense">
<img src="docs/screenshots/05-overview.png" width="160" alt="Overview">
<img src="docs/screenshots/06-bot-start.png" width="160" alt="Bot: start">
<img src="docs/screenshots/07-bot-help.png" width="160" alt="Bot: help">
</p>

## What's in it

| Component | What it does | Docs |
| --- | --- | --- |
| Firefly III | Ledger, API, budgets (open source, not my work) | [firefly-iii.org](https://www.firefly-iii.org/) |
| `balance-viewer/` | Mobile web app: 5 tabs, entering and editing transactions, per-user PINs, Revolut reconciliation | [README](balance-viewer/README.md) |
| `telegram-bot/` | Log an expense from a phone in a few seconds | [README](telegram-bot/README.md) |
| `currency-rates/` | ECB exchange rates: fetched on the Mac, imported into Firefly on the Pi | [README](currency-rates/README.md) |
| `ops-tui/` | Terminal maintenance panel for the Pi | [README](ops-tui/README.md) |
| `firefly/scripts/` | Backups, integrity checks, watchdogs | [Backups](docs/backup-and-recovery.md) |

## Numbers

| | |
| --- | --- |
| Code in this repository | about 20300 lines, of which about 3500 are tests |
| balance-viewer tests | 236: logic 186, HTTP layer 14, interface translation 10, real browser (Chromium) 26 |
| Telegram bot tests | 8: the translation layer |
| Independent backups | 2, both GPG-encrypted, both verified by decryption |
| Third-party services with access to financial data | 0 |

## Where to read next

- [The full case study](docs/case-study.md) — the problem, constraints, decisions, and what went wrong
- [Architecture](docs/architecture.md) — components, network, where things live
- [Security model](docs/security-model.md) — what is protected, from whom, and where the boundary is
- [Backups and recovery](docs/backup-and-recovery.md) — two paths, encryption, the watchdog
- [Working with AI](docs/ai-collaboration.md) — who did what and how it was checked

## Documentation in two languages

The Russian text is the source; English is the translation. CI runs
`tools/check_parity.py`: if a Russian file changes and its translation
doesn't, or the structure or figures drift apart, the build fails.

## Licence

[MIT](LICENSE).
