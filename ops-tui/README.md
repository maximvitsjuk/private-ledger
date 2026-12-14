<!-- source: README.ru.md sha256:0fd2e0590318 -->
**English** · [Русский](README.ru.md)

# ops-tui: the Pi maintenance panel

A terminal panel on the Pi: the state of the whole stack on one screen, and
for any problem row — its logs, a recommendation, or a fix. It replaces a
dozen commands from the operations runbook.

## What it shows

Firefly's containers, the bot and balance-viewer services, backup freshness,
the watchdog marker, disk space, Tailscale, and how fresh the exchange rates
are. Every row has a status and numbered actions.

## Controls

| Key | Action |
| --- | --- |
| `j` `k` | select a row |
| `1`–`9` | run an action for the selected row |
| `n` | jump to the next problem row |
| `Enter` | open the row's screen |
| `d` | documentation index |
| `r` | refresh |
| `q` | quit or go back |

Any action that changes system state is marked `!` and always asks for
confirmation, showing the full command. Logs are displayed with secrets
redacted.

## Modes

```bash
ops              # panel
ops --once       # text snapshot; exit code: 0 ok, 1 warnings, 2 problems
ops --help       # help
```

`--once` is handy in cron and scripts: the exit code speaks for itself.

## Installation

```bash
scp ops-tui/ops.py pi@firefly:~/ops.py
ssh pi@firefly
grep -qxF "alias ops='python3 ~/ops.py'" ~/.bashrc || echo "alias ops='python3 ~/ops.py'" >> ~/.bashrc
```

Python 3 standard library only (`curses`). Ctrl, Alt and F-keys aren't used
anywhere — the panel works in any terminal, including from a phone.
