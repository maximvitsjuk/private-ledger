<!-- source: backup-and-recovery.ru.md sha256:7763b1ed1755 -->
**English** · [Русский](backup-and-recovery.ru.md)

# Backups and recovery

The project rule: **an untested backup is not a backup.** A file that has
never been decrypted and never restored from is a hypothesis.

## Two independent paths

| | Path A: USB drive | Path B: Mac |
| --- | --- | --- |
| Trigger | udev on drive plug-in → systemd | launchd every night at 3:00 |
| What | MariaDB dump + attachments archive | MariaDB dump |
| Encryption | GPG, AES256 | GPG, AES256, the dump is encrypted on the Pi before it leaves |
| Integrity | SHA-256 manifest with an HMAC signature | decryption immediately after copying |
| Retention | every copy (see the note below) | the latest 10 |
| Pruning old copies | none | only after the new one has decrypted |

The paths don't depend on each other: a Mac failure doesn't stop the USB
backup, and vice versa.

> **A note on USB.** Since 2026-06-30 the USB backup script in the repository
> can prune old copies safely: keep the latest 30 and delete the rest only if
> the new copy has decrypted. That version never reached the Pi: when the
> configuration was captured before decommissioning, it turned out the Pi was
> running the older one, which deletes nothing. No data was lost; the drive
> simply accumulated every backup.

## Verification, not "the file is there"

**Mac, every morning at 10:00** (`firefly-verify.sh`):

1. Checks both alert channels (see below)
2. Confirms the newest backup is no older than 2 days
3. Decrypts **every** stored backup; if even one fails to open, it alerts

**USB** (`verify-backup.sh`): first checks the HMAC signature on the manifest,
and only then the files' SHA-256 sums. A tampered file won't pass as genuine
even if an attacker can write to the drive.

**Restore.** The procedure starts a throwaway MariaDB container next to the
live one, loads the decrypted dump into it, and checks the data is there. The
live database is never touched.

## A watchdog that watches itself

```
           Mac                                   Pi
  nightly backup 3:00 ──── "backup ok" marker ───►  check at 12:00:
                                                    marker older than 2 days → alert
  check at 10:00:
   ├─ own Telegram channel alive?  (getMe, 2 attempts)
   ├─ Pi channel alive?            (getMe on the Pi itself)
   └─ alerts go through whichever channel is alive
```

Why it works this way. At first the watchdog sent alerts with a single token.
After the bot token was rotated, the Mac's copy fell behind and the watchdog
lost its voice: the checks kept running, but there was no way to report a
problem. Now:

- each machine checks its own channel via `getMe` (which posts nothing to the
  chat)
- if one channel is dead, the alert goes through the other
- if both are dead — a local macOS notification and a log entry
- before declaring a channel dead — 2 attempts with a 5-second pause: a single
  network hiccup once passed itself off as a revoked token

There are no external monitoring services — on purpose (see the
[case study](case-study.md)).

## Recovering from a lost Pi — in brief

1. New memory card, OS, baseline hardening (ufw, fail2ban, key-only SSH)
2. Docker, Tailscale
3. Empty Firefly → decrypt the newest backup (USB or Mac) → load into MariaDB
4. Bot, balance-viewer, backup scripts, the watchdog's cron job
5. Checklist: Firefly opens, transactions are there, the bot replies,
   balance-viewer accepts the PIN, both backups are produced, the watchdog is
   quiet

Recovery secrets are kept in a password manager, not in the repository.
