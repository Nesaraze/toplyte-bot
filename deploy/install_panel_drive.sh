#!/bin/sh
# Add only the private archive reader. No changes to Nginx, rclone or backup timers.
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin
cd /opt/toplyte-spy
[ "$(id -u)" = 0 ]
systemctl is-active --quiet toplyte-panel.service
for f in /etc/shop-bot-rclone.conf /var/lib/spy-drive-status/target /var/lib/spy-drive-status/verified.json; do
    [ -s "$f" ] && [ ! -L "$f" ] && [ "$(stat -c %u "$f")" = 0 ] || { echo "Missing or unsafe: $f"; exit 1; }
done
units=/etc/systemd/system
reader=/usr/local/sbin/toplyte-panel-drive.py
pin=/usr/local/sbin/toplyte-panel-pin.py
drop=$units/toplyte-panel.service.d/drive-reader.conf
socket=toplyte-drive-reader.socket
service=toplyte-drive-reader@.service
for file in "$units/$socket" "$units/$service" "$reader" "$pin" "$drop"; do
    if [ -L "$file" ] || { [ -e "$file" ] && ! grep -qF '# Toplyte managed Drive reader' "$file"; }; then
        echo "Refusing to replace $file"; exit 1
    fi
done
/usr/bin/python3 -I deploy/panel_pin.py install
state=$(cat /etc/toplyte-spy/panel-drive-state)
case "$state" in *[!a-zA-Z0-9_./-]*) echo "Unsupported state path"; exit 1;; esac
if ! getent group toplyte-panel-reader >/dev/null; then groupadd --system toplyte-panel-reader; fi
install -d -m 755 "$units/toplyte-panel.service.d"
install -o root -g root -m 644 deploy/panel_drive.py "$reader"
install -o root -g root -m 644 deploy/panel_pin.py "$pin"
install -o root -g root -m 644 "deploy/$service" "deploy/$socket" "$units/"
printf 'LoadCredential=pair:%s/pair\n' "$state" >> "$units/$service"
printf '%s\n' '# Toplyte managed Drive reader' '[Service]' 'SupplementaryGroups=toplyte-panel-reader' > "$drop"
systemctl daemon-reload
systemctl start "$socket"
if ! /usr/bin/python3 -I - <<'PYCODE'
import json, socket
try:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(110)
        client.connect('/run/toplyte-drive-reader.sock')
        client.sendall(b'{"check":true}\n')
        if json.loads(client.makefile('rb').readline(256))!={'ready':True,'size':0}:
            raise ValueError
except (ValueError,OSError):
    raise SystemExit('Drive check failed; panel stays in database mode')
PYCODE
then
    systemctl disable --now "$socket"
    exit 1
fi
echo 'Drive: verified manifest and index OK'
systemctl enable "$socket"
systemctl restart toplyte-panel.service
systemctl is-active "$socket" toplyte-panel.service
