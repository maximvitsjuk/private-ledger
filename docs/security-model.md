<!-- source: security-model.ru.md sha256:5f18a0fbae83 -->
**English** · [Русский](security-model.ru.md)

# Security model

## What we defend against

| Threat | Defence |
| --- | --- |
| A third party reading financial data | Data stays on our own Pi; not a single cloud service has access to it |
| Someone on the home network (a guest on Wi-Fi, a compromised device) | Web services don't listen on the LAN; ufw denies incoming traffic by default |
| SSH from the home network | The one exception to the row above: port 22 is open to the LAN so the Pi can be maintained without Tailscale. Key-only login, passwords disabled, fail2ban. Root login with a key isn't disabled: that's the Debian default, and it would have been worth turning off |
| Someone on the internet | No open ports or forwarding; Tailscale Funnel is off |
| Someone else holding an unlocked phone that's on the tailnet | Per-user PINs, amounts hidden by default, deletion only with a PIN |
| PIN guessing | PBKDF2 (200000 iterations), constant-time comparison, IP lockout after 5 failures for 60 seconds |
| A leaked Telegram bot token | The bot only sees short, hand-typed lines; no transaction history flows through it |
| A stolen or corrupted backup | GPG encryption; HMAC-signed manifest on the USB drive |

**The real boundary is Tailscale.** The PIN protects against someone holding a
device that's already on the tailnet, not against a stranger on the network.
That's stated plainly so nobody mistakes the PIN for the perimeter.

## When a PIN is required

The principle is asymmetry: an extra record is nearly harmless and easy to
delete; a deletion or a substitution is not.

| Action | PIN again |
| --- | --- |
| Create an expense, income or transfer | no |
| Create an account | no |
| Edit a record created in the same session | no |
| Edit a record if the PIN was entered less than an hour ago | no |
| Edit a record in any other case | yes |
| Rename an account | yes, but the one-hour window applies |
| **Delete a transaction or an account** | **yes, always** |
| Change your own PIN | yes, the current one |

A confirming PIN is checked against the user of the **current session**.
Originally either user's PIN was accepted — the bug was found and fixed the
same day.

## What's available without logging in — and why that's acceptable

| Address | Why no login |
| --- | --- |
| Manifest, icons, service worker | The phone requests them before login to install the home-screen icon |
| Category and account lists for the quick form | The form below needs them |
| Logging an expense from the login screen | Record a purchase in seconds without entering a PIN |

What limits the damage: these addresses can only **create an expense** — they
can't read balances or transactions. The account and category are validated on
the server, so a direct request that bypasses the form can't book an expense
against a savings account. The worst case is a junk record that either of us
deletes. If the perimeter ever changes, these addresses are the first to be
reviewed.

## Secrets

- The repository holds only `.env.example` templates; the real secrets files
  live on the Pi and the Mac with mode 600
- The Firefly token exists only in the process environment on the Pi and never
  reaches the browser
- **Secrets never go into the AI chat.** The rule came after two incidents in
  which a password (the GPG passphrase and the database password) was pasted
  into the chat and had to be rotated. Secrets are now checked in place: input
  without echo, comparison by fingerprint, file permissions instead of file
  contents
- Service logs don't go into the chat either: URLs and headers inside logs can
  contain tokens

## How this is verified

- After any change to access: the page is unreachable without logging in, from
  the LAN and locally — except for the addresses in the table above
- `test_http_smoke.py`: 401 without a session, rejection of a wrong PIN,
  logout clears the session, only the intended addresses are public
- Deployment compares the list of addresses in the code with the
  documentation: a new address without a description won't ship to the Pi
