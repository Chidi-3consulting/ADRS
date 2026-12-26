# Changelog

What changed in each release, newest first, in words a customer or a new engineer can follow.
Each entry names the pull request that made the change. Add a line under **Unreleased** with
every pull request.

## Unreleased

- Ready for go-live: 3Consulting's registered name, RC number, address, TIN, contact addresses
  and data providers are server settings, shown on the legal pages, the contact page and
  receipts, so no template is edited by hand. The subprocessors page and the hosting place
  named in the privacy notice and DPA follow the same settings; Sentry is listed only when
  error reports are on, and Flutterwave is now confirmed. `python -m app.core.golive` lists
  what is still unset, and `Documents/launch/09_GO_LIVE.md` explains each item. (#14)
- Paying online: an Owner pays for Starter or Growth, monthly or yearly, on the Billing page
  through Flutterwave (naira by card, bank transfer or USSD in Nigeria; US dollars by card
  elsewhere). A payment counts only after Flutterwave's own API confirms it. It activates the
  plan and adds a month or a year. Receipts can be printed. Nothing renews by itself: Owners
  are reminded seven days before the end; then the subscription is past due (everything
  works) and, 14 days later, cancelled (locked until renewed). Off until the keys are set.
- Fixed: on PostgreSQL, sending an alert to a role (escalations, approvals needed, quarterly
  reviews, audit-chain alerts) failed, because it compared whole user rows that hold JSON. The
  retention run stopped there for that organisation. It now looks up the people by id.
- A weekly restore drill: the worker restores the newest backup into a scratch database and
  checks row counts and every audit chain, once `RESTORE_DRILL_DATABASE_URL` is set. It never
  empties a database it did not mark as its own.
- Launch check: tests, scans, a restore drill and a load test, written up in
  `docs/operations/LAUNCH_CHECK.md`, with `tools/load_test.py` to repeat it on staging.
- The deployment manual's database and backup sections now match the code (PostgreSQL,
  encrypted `pg_dump` backups, the restore commands).

## December 2026: the SaaS rebuild

### Customer extras
- A disposal kit for customers' own systems (Python and Node), the signing secret shown on each
  connected system with a test call, and anonymise calls that carry the customer's own
  reference. (#10)
- A public status page and an API reference at `/developers`. (#9)

### Plans and teams
- Starter, Growth and Enterprise plans, with their limits on companies, users and records
  applied. (#8)
- A guided setup for a new company, and terms recorded for people who join by invitation. (#7)

### Look and feel
- Styling served from SafeData itself, and dashboard numbers that only show what is real. (#6)
- SafeData installs like an app on phones and laptops, with an offline page. (#5)

### Reliability and security
- Email goes through an outbox: pages never wait on the mail server, and failed sends are
  retried. (#4)
- Company walls cover bulk updates and deletes, the raw API description is off in production,
  and invitations are rate-limited. (#3)
- Generated and misplaced files removed; the README matches the code. (#2)
- Production readiness: legal pages, offboarding, the restore command, monitoring and
  regional pricing. (#1)
