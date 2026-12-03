# Windows launcher integration

This directory is the one-time integration template for the existing Windows
deployment control directory. It does not install or change Production by
itself.

1. Back up the installed `start-production.ps1`.
2. Copy `update-layout.json.example` to the protected control directory as
   `update-layout.json` and confirm the external `production_env` path.
3. Atomically write the approved absolute release path plus a newline to
   `current-release.txt`.
4. Copy `start-production.ps1` and `launch.py` to the control directory. Keep
   the installed `stop-production.ps1`, `status.ps1`, and
   `start-rollback.ps1`.
5. Run `Status` and `Check` before approving the first tool-managed update.

The start script validates the pointer target, locked Runtime, application,
and Git metadata before starting Streamlit. A checkout may use `.git`; an
exported release uses `release-git.txt`. If both exist, their SHAs must match.
The updater changes the pointer atomically and invokes only the protected local
start and stop scripts. `Rollback` uses the recorded prior pointer; it does not
restore the database.
