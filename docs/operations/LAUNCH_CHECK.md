# SafeData launch check

Run on 22 December 2026 against `main` at commit 8048585 (pull requests up to #10) plus this
change, on a development machine. GitHub Actions cannot run on this repository yet, so every
check here was run by hand. Repeat it on the staging server before the first paying customer:
the commands are below each section.

| Check | Result |
|---|---|
| Tests | 846 passed, 1 skipped |
| One company reaching another's data | 215 tenancy and scope tests pass |
| Lint (ruff) | clean |
| Security scan of the code (Bandit) | no medium or high findings in the app; two in the disposal kit's example server and its test, both intended (see below) |
| Known flaws in dependencies (pip-audit) | none in `requirements.txt` |
| Secrets in the repository (detect-secrets) | none live (see below) |
| Encrypted backup and restore drill, on PostgreSQL | passed, 5,000 records restored with intact audit chains |
| Load test, on PostgreSQL | no errors; numbers below |
| Outside penetration test | not done: needs a security firm, budget and a running staging copy |
| Staging sign-off | not done: needs the chosen host |

## Tests and scans

From `retention_py/`:

```bash
pytest tests
ruff check . && ruff format --check .
pip-audit -r requirements.txt
bandit -r app main.py --severity-level medium --confidence-level medium
```

- **Bandit** found nothing at medium or above in the app. In `disposal_kit/` it flags the
  example server listening on every address (a receiver has to be reachable) and a test that
  opens a local address; both are intended.
- **detect-secrets** over every tracked file: each match read. They are the local Docker
  database password, placeholders in examples, and the development-only session key, which
  `app/config.py` refuses to use in production or on any real host.
- Not run: OWASP ZAP, which needs a running copy on a reachable address. Run it against
  staging: `docker run -t ghcr.io/zaproxy/zaproxy:stable zap-baseline.py -t https://<staging>`.

## Backup and restore

A local PostgreSQL 16 database was migrated, given one company with its 10 seeded categories,
5,000 records and audit entries, then backed up with the app's own backup (`pg_dump`, encrypted
with `BACKUP_ENCRYPTION_KEY`, 337 KB, 0.2 seconds). `python -m app.cli backup-drill` restored it
into an empty database in under a second: every compared table matched the live one and every
audit chain verified.

This change also runs that drill every week in the worker (`restore_drill` job), once
`RESTORE_DRILL_DATABASE_URL` names a second, empty database. It was run three times in a row
against the PostgreSQL copy, passing each time, and refused a database holding tables it had
not put there. On Render, create the second database on the same PostgreSQL instance; on
cPanel, create it next to the main one.

## Load test

`tools/load_test.py` (no packages needed) sends requests from many clients at once and reports
times per page. Here it ran for 20 seconds per group with 10 clients, against the production
start command (`gunicorn` with 2 uvicorn workers) on the PostgreSQL copy above:

| Pages | Answers a second, each | Errors | Median | 95% under |
|---|---|---|---|---|
| Public: home, status, API reference, sign-in | 165 | 0 | 11 to 14 ms | 19 to 23 ms |
| Signed in: dashboard | 9 | 0 | 488 ms | 689 ms |
| Signed in: records, categories, audit | 9 | 0 | 138 to 229 ms | 310 to 428 ms |
| API: record status | 41 | 0 | 75 ms | 128 ms |
| API: dashboard figures | 41 | 0 | 160 ms | 229 ms |

One person opening the dashboard alone waits about 100 ms: it runs 65 database queries. The
longer waits above come from ten clients clicking without pause on two workers, so most of the
time is queueing. Before a large customer:
- give the server more workers (one or two per CPU), and
- cut the dashboard's queries; it is the slowest page.

Run the same test against staging and agree a target, for example 95% of signed-in pages
under 500 ms with 20 people working at once:

```bash
python tools/load_test.py https://<staging> / /status /developers --clients 20 --seconds 60
python tools/load_test.py https://<staging> /dashboard /records --cookie "<session cookie>" --clients 10
```

## Still to do before the first customer

1. Final legal texts with 3Consulting's details (company name, address, RC number, DPO).
2. A host, then this check again on staging, with ZAP.
3. An outside penetration test before the first bank signs.
