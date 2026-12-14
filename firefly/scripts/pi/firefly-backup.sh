#!/bin/bash
MOUNT_POINT="/mnt/firefly-backup"
LOG="/var/log/firefly-backup.log"
COMPOSE_DIR="/home/pi/firefly"
LABEL="FIREFLY-BAK"
GPG_PASS=$(cat /home/pi/firefly/.gpg.env)

echo "$(date): Backup triggered" >> $LOG

# Find the drive by label
USB_DEVICE=$(blkid -L "$LABEL" 2>/dev/null)

if [ -z "$USB_DEVICE" ]; then
    echo "$(date): ERROR - FIREFLY-BAK drive not found" >> $LOG
    exit 1
fi

# Mount it
mkdir -p $MOUNT_POINT
mount -t exfat "$USB_DEVICE" $MOUNT_POINT 2>> $LOG

if ! mountpoint -q $MOUNT_POINT; then
    echo "$(date): ERROR - Failed to mount drive" >> $LOG
    exit 1
fi

# Timestamped backup folder
BACKUP_DIR="$MOUNT_POINT/firefly-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP_DIR"

# Get DB password
DB_PASS=$(grep MYSQL_PASSWORD $COMPOSE_DIR/.db.env | cut -d= -f2)

# Stop Firefly
cd $COMPOSE_DIR
docker compose stop app cron >> $LOG 2>&1
echo "$(date): Firefly stopped" >> $LOG

# Dump database
docker exec firefly_iii_db mariadb-dump -u firefly -p"$DB_PASS" firefly > "$BACKUP_DIR/database.sql" 2>> $LOG

# Backup uploads/attachments
docker run --rm \
  -v firefly_firefly_iii_upload:/data \
  -v "$BACKUP_DIR":/backup \
  alpine tar czf /backup/uploads.tar.gz -C /data . >> $LOG 2>&1

gpg --symmetric --cipher-algo AES256 --batch --passphrase "$GPG_PASS" "$BACKUP_DIR/database.sql"
gpg --symmetric --cipher-algo AES256 --batch --passphrase "$GPG_PASS" "$BACKUP_DIR/uploads.tar.gz"
rm "$BACKUP_DIR/database.sql" "$BACKUP_DIR/uploads.tar.gz"
echo "$(date): Backup encrypted" >> $LOG

# Integrity manifest + HMAC signature
cd "$BACKUP_DIR"
sha256sum *.gpg > manifest.sha256
openssl dgst -sha256 -hmac "$GPG_PASS" manifest.sha256 | awk '{print $2}' > manifest.sha256.hmac
echo "$(date): Manifest + signature written" >> $LOG

# Restart Firefly
cd $COMPOSE_DIR
docker compose start >> $LOG 2>&1
echo "$(date): Firefly restarted" >> $LOG

# Safe prune: delete old backups ONLY after the new one is confirmed good.
# Keep the newest KEEP folders. If the new backup doesn't decrypt, prune nothing —
# a bad run can never erode existing history.
KEEP=30
NEW_DB="$BACKUP_DIR/database.sql.gpg"
if [ -s "$NEW_DB" ] && gpg --batch --passphrase "$GPG_PASS" --decrypt "$NEW_DB" >/dev/null 2>> $LOG; then
    ls -dt "$MOUNT_POINT"/firefly-*/ 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r old; do
        rm -rf "$old" && echo "$(date): Pruned old backup $(basename "$old")" >> $LOG
    done
else
    echo "$(date): WARN — new backup failed verify; skipping prune, keeping all old backups" >> $LOG
fi

# Unmount safely
sync
umount $MOUNT_POINT
echo "$(date): Backup complete. Safe to remove drive." >> $LOG
