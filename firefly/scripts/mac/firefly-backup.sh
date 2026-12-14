#!/bin/bash
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
source ~/.firefly-backup-config

BACKUP_DIR="$HOME/FireflyBackups"
DATE=$(date +%Y%m%d-%H%M%S)
LOG="$BACKUP_DIR/backup.log"
TMP="$BACKUP_DIR/firefly-$DATE.sql.gpg.partial"
FINAL="$BACKUP_DIR/firefly-$DATE.sql.gpg"

mkdir -p "$BACKUP_DIR"
echo "$(date): Starting Mac backup" >> "$LOG"

fail() {
  echo "$(date): FAILED — $1" >> "$LOG"
  [ -n "$TG_TOKEN" ] && curl -s "https://api.telegram.org/bot$TG_TOKEN/sendMessage" \
    -d chat_id="$TG_CHAT" -d text="⚠️ Firefly backup FAILED — $1" >/dev/null
  rm -f "$TMP"
  exit 1
}

# 1. Dump + encrypt on the Pi
ssh -o ConnectTimeout=10 pi@"$PI_HOST" "
  DB_PASS=\$(grep MYSQL_PASSWORD ~/firefly/.db.env | cut -d= -f2)
  docker exec firefly_iii_db mariadb-dump -u firefly -p\"\$DB_PASS\" firefly | \
  gpg --symmetric --cipher-algo AES256 --s2k-mode 3 --s2k-digest-algo SHA256 \
  --batch --passphrase '$GPG_PASS' > /tmp/mac-backup.sql.gpg
" 2>> "$LOG" || fail "ssh dump/encrypt on Pi failed"

# 2. Pull the file
scp -o ConnectTimeout=10 pi@"$PI_HOST":/tmp/mac-backup.sql.gpg "$TMP" 2>> "$LOG" || fail "scp transfer failed"

# 3. Validate: non-empty AND actually decrypts with our passphrase
[ -s "$TMP" ] || fail "transferred file is empty"
gpg --batch --passphrase "$GPG_PASS" --decrypt "$TMP" >/dev/null 2>>"$LOG" || fail "decryption check failed (corrupt or wrong passphrase)"

# 4. Promote to final name, then clean up the Pi
mv "$TMP" "$FINAL"
ssh -o ConnectTimeout=10 pi@"$PI_HOST" "rm -f /tmp/mac-backup.sql.gpg" 2>> "$LOG"

# 5. Prune old backups — only after a confirmed-good new one
ls -t "$BACKUP_DIR"/firefly-*.sql.gpg 2>/dev/null | tail -n +11 | xargs rm -f

# 6. Heartbeat: tell the Pi this Mac made a good backup (Pi dead-man's switch reads this file)
ssh -o ConnectTimeout=10 pi@"$PI_HOST" "touch ~/last-mac-backup-ok" 2>> "$LOG" \
  || echo "$(date): WARN — backup OK but heartbeat touch failed" >> "$LOG"

echo "$(date): Backup complete → firefly-$DATE.sql.gpg ($(du -h "$FINAL" | cut -f1))" >> "$LOG"
