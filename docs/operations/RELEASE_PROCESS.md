# Releasing SafeData

One page for putting a new version live and taking it back. SafeData runs as a web process and
a worker (`render.yaml`, or `deploy/cpanel/` on cPanel). Both run the same code.

## Before you merge

1. Every change is a pull request with a plain description and a line in `CHANGELOG.md`.
2. The checks pass. While GitHub Actions cannot run, run them by hand from `retention_py/`:
   - tests: `pytest tests`
   - lint: `ruff check .` and `ruff format --check .`
   - dependencies: `pip-audit -r requirements.txt`
3. A database change is a new Alembic migration in `retention_py/alembic/versions/`. Write it
   so the previous release still runs on the new schema: a rollback does not undo migrations.

## Release

On Render, a change to `main` deploys both services (Render's default), and
`python -m app.cli migrate` runs first (`preDeployCommand`). On cPanel, upload the new release
over the app folder, keeping `.env`, then press **Restart** in Setup Python App: migrations run
on restart (`deploy/cpanel/README.md`). The worker runs from cron every 5 minutes and picks up
the new code on its next run.

Then check:
- `/status` shows the database and the worker working;
- you can sign in to a demo company, open the dashboard and the records list;
- `/api/v1/dashboard/metrics` answers with a read-only key.

## Roll back

On Render, open the service, pick the previous deploy and roll back; do the same for the
worker. On cPanel, upload the previous release and restart. Restore a backup only when data
itself is damaged, into a new database, as `Documents/04_TECHNICAL_ARCHITECTURE_AND_DEPLOYMENT.md`
section 9.3 describes.

## After the release

- Add the date under a new heading in `CHANGELOG.md`.
- Watch the error tracker and `/status` for an hour.
- The worker's weekly restore drill keeps proving the newest backup restores; a failure shows as
  a failed `restore_drill` job in the worker log.
