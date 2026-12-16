# Goatza — backend

Django + DRF API. `CLAUDE.md` holds the working notes on each subsystem; this
file holds what you need to deploy and run it.

## Run it locally

```bash
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # then fill it in
python manage.py migrate
python manage.py runserver
```

Redis is optional in development. Without it the cache degrades to a no-op,
background jobs run inline (on a small in-process thread pool, not in the
request), and realtime chat falls back to an in-memory channel layer while
`DEBUG=True`. In production chat genuinely needs it: without `REDIS_URL` the
app logs one CRITICAL line at startup and `/healthz` reports
`"channels": "missing"`.

## Environment

Most variables are described where they are read, in `core/settings.py`. The
payment ones are listed here because getting them wrong takes money without
giving a plan.

### Behind a proxy

| Var | Default | What |
|---|---|---|
| `DRF_NUM_PROXIES` | `1` in production, unset locally | How many proxies add to `X-Forwarded-For` before a request reaches the app. If Cloudflare (or any other proxy) is ever put in front of Render, set it to `2`: otherwise every user is counted as the proxy's IP and all per-IP rate limits collapse into one bucket. The Vercel `/api` rewrite may already count as one; see "Rate limits" in `CLAUDE.md` for how to check. |

### Background jobs without a worker

With `CELERY_ENABLED` off (production today) a job "runs inline" — emails,
pushes, R2 deletes. These decide where:

| Var | Default | What |
|-----|---------|------|
| `BACKGROUND_INLINE_ASYNC` | `True` | `True` runs inline jobs on an in-process thread pool so the request returns without waiting for Resend or FCM; `False` runs them on the request thread (the old behaviour). Always off under `manage.py test`. OTP emails stay on the request thread either way. |
| `BACKGROUND_INLINE_THREADS` | `4` | Size of that pool, per web process. Each thread may hold a Postgres connection. |

### Payments (Razorpay)

All optional. Without the Razorpay keys the app boots normally and checkout
answers 503 `payments_unavailable`. Set them on the web service AND the worker,
and never log them. "Payments" in `CLAUDE.md` has the full picture.

| Var | Default | What |
|---|---|---|
| `RAZORPAY_ACCOUNT` | `primary` | The label of the Razorpay account NEW subscriptions use. Existing ones stay on the account they were made on. |
| `RAZORPAY_KEY_ID` | — | The `primary` account's key id (public: it goes to the browser). |
| `RAZORPAY_KEY_SECRET` | — | The `primary` account's API secret. |
| `RAZORPAY_WEBHOOK_SECRET` | — | The `primary` account's webhook signing secret. |
| `RAZORPAY_<LABEL>_KEY_ID`, `_KEY_SECRET`, `_WEBHOOK_SECRET` | — | The same three for any other account label, e.g. `RAZORPAY_COMPANY_KEY_ID` for label `company`. An account counts as set up only when all three are set. |
| `BILLING_SELLER_NAME` | `Goatza` | Who receipts and payment emails say was paid. |
| `BILLING_SUPPORT_EMAIL` | `shabeebtk768@gmail.com` | Support address on receipts and payment emails. |
| `BILLING_SUPPORT_PHONE` | `+91 88489 67775` | Support phone on receipts and payment emails. |
| `BILLING_RECEIPT_PREFIX` | `GZ` | Receipt numbers read `GZ-2026-000001`. |

**Webhook, one per account:** in Razorpay (Settings → Webhooks, in test mode
and again in live mode) add `https://<api host>/billing/webhooks/razorpay/<label>`
(`…/razorpay/primary` today) with that account's webhook secret, and the
`subscription.*` events plus `payment.failed`. A label without all three keys
answers 404.

**Moving new subscriptions to a second Razorpay account:** set its three
`RAZORPAY_<LABEL>_*` keys, set up its webhook, then set
`RAZORPAY_ACCOUNT=<label>`. Keep the old account's keys until its last
subscription has ended: those keep renewing there.

### Profile views

| Var | Default | What |
|---|---|---|
| `PROFILE_VIEWS_RETENTION_DAYS` | `90` | How many days a profile view is kept before the nightly purge (`profileviews.purge_old_views`, 04:15 IST) deletes it. The longest window anyone can read is 90 days, so a longer value only keeps rows nobody is shown. |

**Jobs** (beat on the worker; the same as Render Cron commands where there is
no worker): `python manage.py reconcile_subscriptions` every 30 minutes,
`send_renewal_reminders` daily 10:05 IST, `purge_provider_events` daily
04:00 IST.

Receipts are receipts, not tax invoices: the seller is not GST-registered.

### Admin connector (`apps/admin_mcp`)

The MCP endpoint at `/mcp` that Claude or ChatGPT connect to as a custom
connector, signed in with a Django-admin login that has the
`admin_mcp.use_admin_mcp` permission (superusers pass). Off by default:
while `ADMIN_MCP_ENABLED` is off, `/mcp`, `/oauth/*` and
`/.well-known/oauth-*` are plain 404s. "Admin connector" in `CLAUDE.md` has
the full picture.

| Var | Default | What |
|---|---|---|
| `ADMIN_MCP_ENABLED` | `False` | The kill switch. |
| `ADMIN_MCP_PUBLIC_URL` | — | The exact URL people paste into the connector settings, e.g. `https://api.goatza.com/mcp`. Its origin is the OAuth issuer and every metadata URL is built from it, never from a request. Required when enabled (the app refuses to start without it); https only, except `http://localhost` / `http://127.0.0.1`. |
| `ADMIN_MCP_ENV_LABEL` | `local` | `staging`, `production` or `local`. Shown on the consent page, in the server name and at the top of every tool result. |
| `ADMIN_MCP_SCRIPT_TIMEOUT` | `45` | Seconds a script may run before it is stopped and rolled back. |
| `ADMIN_MCP_STATEMENT_TIMEOUT` | `30` | Postgres `statement_timeout` (seconds) inside every query and script. |
| `ADMIN_MCP_EXTRA_REDIRECT_HOSTS` | — | Comma-separated https hosts allowed as OAuth redirect hosts on top of claude.ai, claude.com, chatgpt.com and chat.openai.com. A refused registration names the URI to add. |
| `ADMIN_MCP_TRIALS_ORGS` | — | Comma-separated org handles the `post_trials` tool may post as. |

**Jobs** (each with a command for where there is no worker):

- `admin_mcp.cleanup_oauth` daily 04:30 IST (`python manage.py
  cleanup_oauth`) deletes expired sign-in codes and tokens whose refresh
  expired more than 7 days ago.
- `admin_mcp.sweep_inbox` daily 04:40 IST (`python manage.py
  sweep_admin_inbox`) deletes media-inbox uploads left unused for 7 days
  (objects and rows) and used rows older than 30 days.

**Deploy:** `migrate` (admin_mcp 0001 + 0002), set the variables above, then
grant the permission to the staff who will use it.

## Deployment

Two Render services on this repo, plus Postgres and Redis.

### Web service

**The start command must run Daphne with `-v 0`:**

```
daphne -v 0 -b 0.0.0.0 -p $PORT core.asgi:application
```

At its default verbosity Daphne writes an access log straight to `sys.stdout`,
not through Python logging, so `core/log_redaction.py` never sees it and every
organization invite and guardian consent token in a URL is printed raw. Those
tokens are credentials: anyone reading the line can use them. No code change can
fix this, because it is the start command. `-v 0` turns off Daphne's own access
log only. App logs still go through Django's `LOGGING`, and Render's HTTP request
logs still show requests.

Set the Health Check Path to `/healthz` in the service's settings —
there is no way to declare it from code, and until it is set Render falls back
to "the port is open", which a process with a dead database still satisfies.

### Worker service (Background Worker)

Start command:

```
celery -A core worker -B -l info --concurrency=2
```

- **`CELERY_ENABLED=True` on BOTH the web service and the worker.** The web
  service publishes and the worker consumes. With it off on the web service
  nothing is ever queued; with it off on the worker the worker runs its own
  jobs inline.
- The worker needs the **same env vars** as the web service — settings refuses
  to boot without the secrets, and the Firebase init in
  `apps/notifications/apps.py` crashes without its key. Put them in a shared
  Environment Group. Background workers are not on Render's free plan.
- **`-B` embeds beat, and that is correct for exactly ONE worker process.** The
  day a second worker is added, beat moves to its own process
  (`celery -A core beat -l info`) and the workers drop `-B`. Two embedded beats
  fire every schedule twice — two announcement drains, two nightly purges, two
  of everything.
- **Health:** the `"worker"` field in `GET /healthz`, which reports `ok`,
  `stale` or `unknown` from the worker's heartbeat. It never affects the HTTP
  status: only Postgres does that, because recycling the web container would
  not bring a dead worker back and would drop every in-flight request to
  replace a healthy process.

### Cutover from Render Cron

The scheduled jobs (`CELERY_BEAT_SCHEDULE` in `core/settings.py`) used to be
Render Cron services running the management commands directly. The commands are
unchanged and still the way to run any of them by hand.

**Retire the Cron services only after the worker's heartbeat reads `"ok"` at
`/healthz`.** Until then Cron is what is actually doing the work, and running
both is harmless: every scheduled task is idempotent.

See the "Background jobs (Celery)" section of `CLAUDE.md` for the full task
table, the schedule and the fallback behaviour when there is no worker.
