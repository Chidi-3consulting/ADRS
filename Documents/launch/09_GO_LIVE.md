# SafeData: going live

Everything in the product is built. What is left is information and accounts that only
3Consulting can provide. Each item is one server setting (Render: the service's Environment
page; cPanel: `deploy/cpanel/env.example`), so no code or template is edited at go-live.

To see what is still missing, from the app's folder on the server (or Render's Shell):

```bash
python -m app.core.golive
```

It prints one line per item and ends with how many required items are missing.

## 1. Company details

Shown on the legal pages, the contact page and receipts.

| Setting | What to put |
|---|---|
| `COMPANY_LEGAL_NAME` | the registered name, exactly as on the CAC certificate (today the pages say "3Consulting Limited") |
| `COMPANY_RC_NUMBER` | the RC number |
| `COMPANY_ADDRESS` | the registered office address, on one line |
| `COMPANY_TIN` | the tax identification number, printed on receipts |
| `SUPPORT_EMAIL`, `PRIVACY_EMAIL`, `SECURITY_EMAIL` | optional. When empty the pages use support@, privacy@ and security@safedata.3consult-ng.com, so either create those three mailboxes or set addresses someone reads |
| `DPO_NAME`, `NDPC_REGISTRATION_NUMBER` | optional; named on the privacy notice only when set |

## 2. Who holds the data

Listed on the subprocessors page. A provider that is not set shows "to be confirmed".

| Setting | What to put |
|---|---|
| `HOSTING_PROVIDER`, `HOSTING_PROVIDER_LOCATION` | optional while SafeData stays on Render in Frankfurt; set both if it moves |
| `BACKUP_PROVIDER`, `BACKUP_PROVIDER_LOCATION` | the company storing encrypted backups and evidence files, and where |
| `EMAIL_PROVIDER`, `EMAIL_PROVIDER_LOCATION` | the company delivering emails, and where it handles them |

The legal texts and the privacy notice name the hosting place from these settings, so they stay
true if hosting moves (for example to Nigeria, if a bank customer asks for it).

## 3. Accounts and keys

Someone with access to each account sets these. Never paste a key into a chat, an email or git.

| Setting | Where it comes from |
|---|---|
| `SMTP_HOST`, `SMTP_USER`, `SMTP_PASS` | the email provider's SMTP page |
| `S3_BUCKET`, `S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | the backup provider (private bucket) |
| `BACKUP_ENCRYPTION_KEY` | generate once and keep a copy somewhere safe off the server; without it no backup can be restored |
| `FLUTTERWAVE_SECRET_KEY`, `FLUTTERWAVE_WEBHOOK_HASH` | 3Consulting's Flutterwave dashboard, Settings > API keys and Settings > Webhooks. Point the webhook at `https://safedata.3consult-ng.com/webhooks/flutterwave`. Turn on US dollar collection in the account, because customers outside Nigeria pay in dollars |
| `SENTRY_DSN` | optional; error reports. Sentry is listed as a subprocessor only when this is set |

## 4. Legal texts

The terms, privacy notice, data processing agreement, cookies and acceptable use pages are
complete. Until counsel has reviewed them each page says "Draft for legal review".

1. Send the pages at https://safedata.3consult-ng.com/legal to counsel.
2. Make any changes counsel asks for in `app/templates/legal/`. If a change is material,
   change `LEGAL_VERSION` in `app/core/legal.py`.
3. Set `LEGAL_DOCS_REVIEWED=1`.

## 5. Order of work

1. Fill sections 1 to 3 and run the check above until it shows nothing missing but the review.
2. Run the restore drill once by hand (`python -m app.cli backup-drill`, see
   `Documents/launch/08_INMOTION_SHARED_CPANEL_DEPLOYMENT.md` for cPanel).
3. Test a payment with a `FLWSECK_TEST-` key, then switch to the live key.
4. Counsel's review, then section 4.
5. An outside penetration test before the first large customer signs.
