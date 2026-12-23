#!/bin/sh
# Pull the latest code and restart the bot when something changed.
# Runs every 15 minutes from the toplyte-spy-update.timer unit.
set -e
# The checkout may live in /opt/toplyte-spy/app or directly in
# /opt/toplyte-spy; resolve it from this script's own location.
cd "$(dirname "$0")/.."
git fetch --quiet origin main
OLD=$(git rev-parse HEAD)
NEW=$(git rev-parse origin/main)
if [ "$OLD" = "$NEW" ]; then
    exit 0
fi
git reset --hard --quiet "$NEW"
systemctl restart toplyte-spy.service
