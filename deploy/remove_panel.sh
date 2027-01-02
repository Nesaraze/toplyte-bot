#!/bin/sh
# Retire the optional Mini App installed by releases 41-44, not the backup jobs.
# Never run this where the new read-only panel (038) is installed: it removes
# a service and a site that the new installer owns with the same names.
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin
[ "$(id -u)" = 0 ] || exit 1
cd /opt/toplyte-spy
[ -f 027.sql ] && [ ! -e panel_server.py ] || exit 1
if [ -f 038.sql ]; then
    echo 'The new read-only panel is installed; remove it manually instead.' >&2
    exit 1
fi
units=/etc/systemd/system
panel=toplyte-panel.service
socket=toplyte-drive-reader.socket
reader=toplyte-drive-reader@.service
site=/etc/nginx/sites-enabled/zz-toplyte-panel.conf
hook=/etc/letsencrypt/renewal-hooks/deploy/toplyte-panel
settings=/etc/toplyte-spy/panel.env
botdrop=$units/toplyte-spy.service.d/90-panel.conf
paneldrop=$units/$panel.d/drive-reader.conf

# Refuse to remove unrelated files, links or customized bot drop-ins.
check() {
    if [ -L "$1" ] || { [ -e "$1" ] && ! grep -qF -- "$2" "$1"; }; then
        echo "Unexpected file: $1" >&2
        exit 1
    fi
}
check "$site" '# Managed by Toplyte panel'
check "$hook" 'RENEWED_LINEAGE'
check "$settings" 'PANEL_URL=https://'
check "$botdrop" "EnvironmentFile=-$settings"
check "$units/$panel" 'panel_server:application'
for file in "$paneldrop" "$units/$socket" "$units/$reader" /usr/local/sbin/toplyte-panel-drive.py /usr/local/sbin/toplyte-panel-pin.py; do
    check "$file" '# Toplyte managed Drive reader'
done
for unit in "$panel" "$socket"; do
    if [ -f "$units/$unit" ]; then systemctl disable --now "$unit"; fi
done
if [ -f "$units/$reader" ]; then systemctl stop 'toplyte-drive-reader@*.service'; fi
if [ -f "$site" ]; then
    backup=$(mktemp /etc/nginx/toplyte-removed.XXXXXX)
    mv "$site" "$backup"
    if nginx -t && systemctl reload nginx; then
        rm -f "$backup"
    else
        mv "$backup" "$site"
        exit 1
    fi
fi
rm -f "$hook" "$botdrop" "$paneldrop" "$settings" "$units/$panel" "$units/$socket" "$units/$reader" \
    /usr/local/sbin/toplyte-panel-drive.py /usr/local/sbin/toplyte-panel-pin.py \
    /etc/toplyte-spy/panel-drive-state /run/toplyte-drive-pin
systemctl daemon-reload
systemctl restart toplyte-spy.service
systemctl is-active toplyte-spy.service
echo 'Toplyte web panel removed'
