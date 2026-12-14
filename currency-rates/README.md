<!-- source: README.ru.md sha256:510b42e67ef0 -->
**English** · [Русский](README.ru.md)

# Currency rates

Firefly converts transactions into the base currency using whatever rates it
has been given. This is where those rates are collected and delivered.

## How it works

```
Mac: rates.py --update     ─► downloads the ECB daily rates, appends to rates.csv
Mac: rates.py --push       ─► copies rates.csv to the Pi
Pi:  import_rates.py       ─► writes the rates into Firefly via the API
```

- **Source** — the European Central Bank's daily reference rates (about 30
  currencies against the euro)
- **The Mac downloads; the Pi only imports.** The Pi doesn't go to the
  internet for data that can be brought in locally
- **`rates.csv` is never overwritten**, only appended to: the rate history
  accumulates and is kept in the repository
- The import can be run from ops-tui with a single key

## Commands

```bash
python3 rates.py --update     # latest rates
python3 rates.py --history    # backfill the last 90 days
python3 rates.py --push       # send to the Pi
```

Python standard library only.
