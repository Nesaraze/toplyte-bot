#!/bin/sh
# Pull the latest code and restart the bot when something changed.
# Runs every 15 minutes from the toplyte-spy-update.timer unit.
set -e
cd /opt/toplyte-spy/app
git fetch --quiet origin main
OLD=$(git rev-parse HEAD)
NEW=$(git rev-parse origin/main)
if [ "$OLD" = "$NEW" ]; then
    exit 0
fi
git reset --hard --quiet "$NEW"
systemctl restart toplyte-spy.service
