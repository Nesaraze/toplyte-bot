#!/bin/sh
# Legacy entry point: delegate only to the separately installed supervisor.
exec /usr/bin/systemctl start toplyte-ops.service
