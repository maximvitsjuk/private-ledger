<!-- source: README.ru.md sha256:b2b47cec5755 -->
**English** · [Русский](README.ru.md)

# balance-viewer

A mobile web app on top of Firefly III for two users. It runs on the Pi, is
reachable only over Tailscale, and installs on a phone's home screen like an
app (PWA).

`balance_viewer.py` is an HTTP server built on the Python standard library
plus `requests`; the markup lives in `static/` and the server inlines it into a
single response. No frameworks, no bundlers, no npm — on purpose.

## What it does

| Tab | Contents |
| --- | --- |
| Accounts | Account cards and groups, per-currency totals, a per-user visibility filter, sorting, adding accounts |
| Balance | Income, spending and net for a period; a by-category chart (pie or bars); conversion into the base currency |
| Transactions | A feed with search in Firefly's query syntax and filters; editing and deleting expenses and transfers |
| Overview | Budgets with a burn-down chart, subscriptions with their annual cost, savings goals |
| Attention | What needs fixing in the books: uncategorised expenses, subscriptions due or missed, reconciliation against a Revolut statement with undo |

Also: recording expenses, income and transfers (including cross-currency),
per-user themes (5 shades × 2 modes), amounts hidden until you press and hold,
built-in help for every tab, and quick expense entry straight from the login
screen.

## Security in brief

- Listens only on the Tailscale interface, or on loopback behind
  `tailscale serve`; refuses to start on `0.0.0.0`
- A separate PIN per user (PBKDF2), 12-hour sessions, IP lockout after 5
  failures
- Deletion always needs a PIN; creation never does; edits follow the rules
- The Firefly token stays on the server

The full picture is in the [security model](../docs/security-model.md).

## Running the tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cd balance-viewer && ../.venv/bin/python -m unittest discover -p "test_*.py"
```

| File | Tests | Covers |
| --- | --- | --- |
| `test_flow_by_category.py` | 186 | Logic: rates, aggregates, accounts, subscriptions, Revolut reconciliation |
| `test_http_smoke.py` | 14 | HTTP layer: login, 401, logout, page assembly, renaming a user |
| `test_i18n.py` | 10 | Translation: the Russian page is byte-for-byte unchanged, no untranslated Cyrillic, the English JS passes `node --check` |
| `test_ui_browser.py` | 26 | Front end in a real Chromium: swipes, modals, scrolling, animations, hidden amounts |

No network and no live Firefly needed. Without `playwright` the browser tests
are **skipped** — and "skipped" means "not checked", not "passed". In CI a skip
counts as a failure.

## Deployment

`deploy.sh` copies the directory to the Pi and stops at the first failure:

| Step | What it checks |
| --- | --- |
| 1 | Every `static/` file is present and the substitution markers are intact |
| 2 | Python and JavaScript syntax |
| 3 | The list of addresses in the code matches the table below |
| 4 | The full test suite; at least a threshold number actually executed |
| 5 | Copies the directory, deleting anything stale |
| 6 | Restarts the service and checks that it came up |

Step 3 was added after the documentation turned out to describe 13 of 36
addresses the day after it was edited: documentation drifts from code
silently.

## Server addresses

`deploy.sh` checks this table: a new address without a row here won't ship to
the Pi.

<!-- ЭНДПОИНТЫ:начало -->

| Method | Address | What it does | Login |
| --- | --- | --- | --- |
| GET | `/` | the app if there is a session, otherwise the login screen | no |
| GET | `/balance` | same as `/` | no |
| GET | `/logout` | clears the session | no |
| GET | `/manifest.json` | PWA manifest | no |
| GET | `/icon-192.png` | PWA icon, drawn in code | no |
| GET | `/icon-512.png` | PWA icon | no |
| GET | `/sw.js` | empty service worker, needed for install on Android | no |
| GET | `/api/preauth-expense-categories` | categories for the login-screen form | **no** |
| GET | `/api/preauth-expense-accounts` | accounts for the login-screen form | **no** |
| POST | `/api/preauth-expense` | **creates an expense without logging in** | **no** |
| POST | `/login` | checks the PIN against the selected user | no |
| GET | `/api/accounts` | accounts with balances | yes |
| GET | `/api/accounts-visibility` | which accounts to show this user | yes |
| POST | `/api/accounts-visibility` | saves that choice | yes |
| GET | `/api/accounts-deletable` | which accounts can be deleted | yes |
| GET | `/api/account-empty` | "is the account empty" check before deletion | yes |
| POST | `/api/account` | creates an account | yes |
| PUT | `/api/account/<id>` | renames an account | yes |
| DELETE | `/api/account/<id>` | deletes an account, PIN always | yes |
| GET | `/api/currencies` | Firefly currencies | yes |
| GET | `/api/revenue-accounts` | income sources | yes |
| GET | `/api/categories` | expense categories | yes |
| GET | `/api/spending` | spending by category for a period | yes |
| GET | `/api/income` | income by source for a period | yes |
| POST | `/api/income` | creates income | yes |
| POST | `/api/transfer` | creates a transfer, including cross-currency | yes |
| GET | `/api/category_transactions` | transactions within a category | yes |
| GET | `/api/category_places` | places within a category | yes |
| GET | `/api/transactions` | transaction feed: search and filters | yes |
| POST | `/api/transaction` | creates an expense | yes |
| PUT | `/api/transaction/<id>` | changes one field of a transaction | yes |
| DELETE | `/api/transaction/<id>` | deletes a transaction, PIN always | yes |
| GET | `/api/budgets` | budgets for a period | yes |
| GET | `/api/budget-burndown` | budget burn-down chart | yes |
| GET | `/api/piggybanks` | savings goals | yes |
| GET | `/api/bills` | upcoming subscription payments | yes |
| GET | `/api/bills-annual` | annual cost of subscriptions | yes |
| GET | `/api/attention` | Attention tab items and badge count | yes |
| GET | `/api/revolut-accounts` | accounts available for reconciliation | yes |
| POST | `/api/revolut/analyze` | parses a statement | yes |
| POST | `/api/revolut/confirm` | records the selected rows | yes |
| POST | `/api/revolut/dismiss` | discards the parse | yes |
| POST | `/api/revolut/undo` | undoes the last reconciliation, with PIN | yes |
| POST | `/api/prefs` | the user's theme | yes |
| POST | `/api/change_pin` | changes your own PIN | yes |

<!-- ЭНДПОИНТЫ:конец -->

## Known limitations

- Single-threaded server — unnoticeable with two users
- Sessions live in memory: a restart logs both users out
- No caching of Firefly responses
