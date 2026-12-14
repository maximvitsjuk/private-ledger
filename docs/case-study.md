<!-- source: case-study.ru.md sha256:52e4ec77c125 -->
**English** · [Русский](case-study.ru.md)

# Case study: family finances that can't leak

## The problem

My wife and I wanted one place to see all our accounts — several banks,
several currencies — plus a shared budget and our subscriptions. Every
off-the-shelf option asked for the same thing: full access to our finances
for a third party. A bank aggregator, a cloud budgeting app, a bot that
forwards statements somewhere.

I wrote down the constraint before choosing any tool: **the data lives only
on hardware we own**. Almost every decision below follows from that one
sentence.

## Constraints accepted on purpose

| Rejected | What it would have made easier | Why not |
| --- | --- | --- |
| Cloud backup monitoring (healthchecks.io and similar) | The standard 5-minute answer | Even "backup succeeded / failed" is metadata about a system that guards financial data. I built a watchdog across two machines instead |
| Forwarding statements through Telegram | Near-effortless expense entry | The bot only ever sees short, hand-typed lines. A leaked bot token reveals no transaction history |
| Ready-made SaaS (Monarch, YNAB, etc.) | Nothing to maintain | A third party holds the data; several lacked proper multi-currency support or an Android app |
| Writing my own ledger from scratch | Full control | Double-entry, rate history and duplicate detection are already solved in Firefly III. Building on its API is cheaper and more reliable |

## What came out of it

```
Phones / Mac
      │  Tailscale (WireGuard, point-to-point)
      ▼
Raspberry Pi 5 at home
      ├─ Firefly III (Docker)      ledger, API
      ├─ balance-viewer            mobile web app, PIN
      └─ Telegram bot              quick expense entry
      │
      ├─ backup A: USB drive, triggered by udev on plug-in
      └─ backup B: pulled by the Mac every night at 3:00 (launchd)
```

Details in [architecture](architecture.md).

## Decisions worth explaining

### 1. Tailscale is the boundary, and the service enforces it itself

Services listen on the Tailscale interface or on loopback (behind
`tailscale serve`), never on `0.0.0.0`. balance-viewer **refuses to start** if
it is handed an all-interfaces address: a configuration mistake should fail
loudly, not quietly open the page to the whole home network.

### 2. The PIN model is built on asymmetry

Creating an extra record is nearly harmless; deleting someone's record should
not be possible without a PIN. So an expense is logged without a PIN, editing
your own fresh record needs no PIN, and deleting always does. Each of the two
users has their own PIN (PBKDF2, 200000 iterations), with a lockout after 5
wrong attempts for 60 seconds. The full table is in the
[security model](security-model.md).

### 3. A backup counts only once it has been restored from

Two independent paths, both GPG-encrypted. Every morning the Mac decrypts
**every** stored backup rather than checking that a file exists. The USB
backup carries a SHA-256 manifest with an HMAC signature. Restores are
rehearsed into a separate, throwaway MariaDB container —
[details](backup-and-recovery.md).

### 4. A watchdog that watches its own blind spot

The Pi checks that the Mac backup is no older than 2 days. But if the alert
channel itself dies, the watchdog goes silent and nobody finds out. That
happened: after a bot token rotation, one copy of the token fell behind. Now
each machine checks its own channel and, if it is dead, raises the alarm
through the other machine's channel.

### 5. Check the result, not the success message

`systemctl is-active` says "the process is alive", not "the page works". So
deploying balance-viewer is a 6-step script that stops at the first failure:
file integrity, syntax, documentation-versus-code check, the full test suite,
copy, restart. Only then comes a visual check on the phone.

## What went wrong — and what became a rule

| Incident | What changed |
| --- | --- |
| Twice a secret (the GPG passphrase, the database password) was pasted into the AI chat and had to be rotated | The rule "secrets never go into the chat", safe terminal techniques for checking secrets, a dedicated rotation runbook |
| An alert said "token invalid" when it was really a network hiccup | Two attempts with a pause before alerting; the alert text claims only what was actually checked |
| The README described 13 of 36 endpoints the day after it was edited | Deployment compares the README's endpoint table with the code and refuses to ship if they differ |
| A test was committed red and the bug reached the Pi | Deployment runs every test and requires at least 150 to have actually executed: "skipped" is not "passed" |
| The deploy script was verified in a container, then failed three times on the Mac | Verify where it runs, not where it's convenient |
| While taking screenshots for this case, it turned out that the "Net" total on the balance tab and the label of a pie-chart slice showed the amount in plain text, while everything else was hidden | Two fixes and a real-browser test that failed on the old code. Hiding amounts is checked frame by frame, not by impression |
| A snapshot of the Pi's configuration before shutdown showed that the USB backup script on the Pi was older than the repository version: the safe pruning of old copies had never been deployed | The documentation was corrected to match reality. Lesson: compare what actually runs on the device with the repository instead of assuming they match |
| The phone's PNG screenshots carried metadata: device firmware, an image identifier, a timestamp | The build script for the public repository strips PNG ancillary chunks and refuses to build if any remain |

## Preparing for publication and decommissioning

In December 2026 the system was no longer needed, and I brought it to a state
where it could be shown and safely switched off:

1. The final backup was verified by restoring it into a throwaway database:
   the data fingerprints matched the live database. The archive is kept on my
   main computer
2. The web app and the bot were translated into English, with a switch back to
   Russian. The server translates the whole page, so the Russian page stayed
   byte-for-byte identical to the pre-translation version, and a test checks
   that
3. The public repository is not a copy of the private one but a build from it:
   an explicit file list, rules that replace personal data, and a scan for
   forbidden strings and metadata. It contains no real amounts, account names
   or addresses

## What this project demonstrates

- Starting from a constraint rather than a tool, and writing down what was
  rejected
- Directing an AI implementer: requirements, decisions, on-device
  verification — [how exactly](ai-collaboration.md)
- Engineering hygiene: tests at three levels, deployment that refuses an
  incomplete state, documentation that can't silently drift from the code
- Operations: two backups verified by restoring, monitoring that accounts for
  its own failure

## What isn't here

- Automatic import of bank statements: that requires licensed aggregators —
  exactly the third party this project rules out. Instead there is manual
  reconciliation against a Revolut CSV statement
- Scale: this is a system for two people, with a single-threaded server and
  in-memory sessions. That is deliberate and recorded as a known limitation
