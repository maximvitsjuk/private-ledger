#!/bin/bash
# Usage: verify-backup.sh /path/to/firefly-YYYYMMDD-HHMMSS
DIR="$1"
KEYFILE="/home/pi/firefly/.gpg.env"

[ -z "$DIR" ] && { echo "Usage: verify-backup.sh <backup-folder>"; exit 1; }
[ -d "$DIR" ] || { echo "FAIL: folder not found: $DIR"; exit 1; }

if   [ -n "$GPG_PASS" ];   then KEY="$GPG_PASS"
elif [ -f "$KEYFILE" ];    then KEY=$(cat "$KEYFILE")
else echo "FAIL: no key (set GPG_PASS or provide $KEYFILE)"; exit 1; fi

if command -v sha256sum >/dev/null 2>&1; then SHA="sha256sum"; else SHA="shasum -a 256"; fi

cd "$DIR" || exit 1
[ -f manifest.sha256 ] && [ -f manifest.sha256.hmac ] || { echo "FAIL: manifest or signature missing"; exit 1; }

expected=$(cat manifest.sha256.hmac)
actual=$(openssl dgst -sha256 -hmac "$KEY" manifest.sha256 | awk '{print $2}')
if [ "$expected" != "$actual" ]; then
  echo "FAIL: manifest signature invalid (altered or wrong key)"; exit 1
fi
echo "OK: manifest signature valid"

if $SHA -c manifest.sha256; then
  echo "OK: all files match manifest"
else
  echo "FAIL: files changed or missing"; exit 1
fi
