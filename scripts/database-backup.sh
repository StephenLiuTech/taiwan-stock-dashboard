#!/bin/sh
set -eu
umask 077
release=$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$HOME/Library/LaunchAgents/com.stephen.pams.plist")
case "$release" in /*) ;; *) exit 1 ;; esac
exec "$release/.venv/bin/python" -I "$release/scripts/database_backup.py" "$@"
