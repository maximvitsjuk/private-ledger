<!-- source: ai-collaboration.ru.md sha256:c4ae03401538 -->
**English** · [Русский](ai-collaboration.ru.md)

# How this was built with AI

The short answer to "what did you do, and what did the AI do": **Claude wrote
the code. What to build, what not to build, how it should behave and whether
it actually works — I decided and I verified.** The infrastructure — the Pi,
Docker, Firefly, Tailscale, the firewall — I set up by hand, with AI acting as
a consultant.

## Who did what

| Part | Direction and decisions | Code / configuration | Verification |
| --- | --- | --- | --- |
| Pi, Docker, Firefly III | me | me, AI advising | me |
| Tailscale, ufw, interface binding | me | me, AI advising | me |
| Backups, encryption, restore | me | Claude | me: restore drills |
| Alerts and the watchdog | me | Claude | me: real alerts firing |
| Telegram bot | me | Claude | me: daily use |
| balance-viewer | me | Claude | tests + me on the phone |
| Currency rates, ops-tui | me | Claude | me |

## How the work was organised

**Project rules in one file.** The AI's instructions lived in the repository:
principles that must not be broken (privacy, no secrets in the chat, an
untested backup is not a backup), code style (standard library only, no
frameworks) and the criteria for calling a task done. Every session started
from them.

**A separate queue and decision log.** A task queue with letters and numbers,
a decision log with the reasoning and the arguments around it, and a changelog
that only records what has been verified. A decision made once wasn't
reopened every session — but it could be reversed, in writing, if it turned
out to be wrong.

**One item — one deploy — one visual check.** A change wasn't done until I had
looked at the result on my phone.

## What I decided — examples

- **The PIN asymmetry.** Deletion always requires a PIN, even for your own
  fresh record — my call after the first version, where the rule was the same
  for both
- **Quick entry from the login screen.** My request, in my words: "add an
  expense quickly without having to log in to anything". The AI worked out
  why it's safe and what limits the damage
- **A one-hour PIN window.** A PIN on every single edit proved annoying in
  real life — the window was added at my request; deletion isn't covered by it
- **Rejecting healthchecks.io and statement forwarding** — before any code was
  written
- **CSV/TSV only for Revolut reconciliation**, with XLSX ruled out for good

## Where mistakes were caught — examples

- **My complaints from the phone.** "The interface literally jumps when I
  swipe" and three more complaints the same day came down to one structural
  cause. 6 browser tests were written for it, and every one failed on the code
  before the fix
- **My run on a real machine.** The deploy script, which the AI had verified in
  a container, failed three times in a row on my Mac — for reasons that didn't
  exist in the container
- **Measurement over inference.** The AI's morning conclusion, "the
  subscription links need backfilling", was disproved by an evening
  measurement: 8 links, not 0
- **Re-checking live.** A confirming PIN accepted the **other** user's PIN. It
  was fixed the same day; that the other PIN is now rejected was checked on the
  phone, not just by a test

## Techniques that worked

| Technique | In short |
| --- | --- |
| Check the result, not the success message | "active", "Success!", "the file is there" — none of these is proof |
| A mechanical change needs a mechanical criterion | Moving 5000 lines of markup was verified by matching the sha256 of the output, not by eye |
| Probes before code | Short read-only scripts measured how the live Firefly API behaves before anything was built on it |
| Reverse control | A test for "animations are off" is useless without a test that they're on without the setting |
| Skipped ≠ passed | Deployment refuses if fewer than 150 tests actually ran |

## What I'm not claiming

- That I wrote this code myself. I didn't — and I'm not hiding it
- That the AI didn't make mistakes. It made them regularly; the value of the
  process is that they were caught before they became my family's problem
- That this approach scales to a team unchanged: here there is one person
  directing, one implementer and two users
