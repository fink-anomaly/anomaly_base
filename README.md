# anomaly_base

FastAPI+MongoDB based web service for storing partitioned anomalous light curves.


# Manual

1. Create a `.env` file next to `docker-compose.yml`. Use the credentials for your database and URL-encode special characters in the MongoDB URI.

   ```dotenv
   MONGO_INITDB_ROOT_USERNAME=<YOUR_MONGO_USERNAME>
   MONGO_INITDB_ROOT_PASSWORD=<YOUR_MONGO_PASSWORD>
   DATABASE_URL=mongodb://<MONGO_USERNAME>:<MONGO_PASSWORD>@database:27017/
   SECRET_KEY=<YOUR_SECRET_KEY>
   TG_TOKEN=<YOUR_TG_API_TOKEN>
   ```

2. To enable automatic Telegram webhook registration, add `ANOMALY_CONFIG_FILE=./secret_data.ini` and `TELEGRAM_WEBHOOK_SECRET=<RANDOM_URL_SAFE_SECRET>` to `.env`. Create `secret_data.ini` beside the Compose file with your public hostname.

   ```ini
   [SERVER]
   init_bot = true
   domen = anomaly.example.org
   ```

   Both Compose files mount the selected INI read-only. Its entries override matching entries in the application's existing `secret_data.ini`. With `ANOMALY_CONFIG_FILE` unset, the container reads its existing configuration. The bot uses `TG_TOKEN` when the INI omits `[NOTIF] master_pass`.

3. For HTTPS served by the API, put `privkey.pem` and `fullchain.pem` in `./.certs/` beside `docker-compose.yml`. The previous chain filename `fullchainl.pem` is also supported. With TLS terminated by a reverse proxy, point the proxy at port 8080 and leave that directory empty.
4. Set the two data bind mounts in `docker-compose.yml` to your host's directories for uploaded files and MongoDB. On an existing deployment, keep their current paths.
5. For a first installation, run `docker compose up -d --build` from the project directory.

## TNS discovery reports

The Notifications card's **TNS Submit** button opens a discovery report form.
The server fetches the object's light curve from Fink and sends one AT report
using the [TNS 2.0 bulk API](https://www.wis-tns.org/sites/default/files/api/tns2_manuals/TNS2.0_bulk_reports_manual.pdf).
It does not send classification reports or spectra.

Configure these variables on the API server (the compose service reads `.env`):

```dotenv
TNS_KEY=<BOT_API_KEY>
TNS_BOT_ID=<NUMERIC_BOT_ID>
TNS_BOT_NAME=<EXACT_BOT_NAME>
TNS_ENVIRONMENT=sandbox
```

The equivalent `secret_data.ini` section is `[TNS]`, with `key`, `bot_id`,
`bot_name` and `environment`. Environment variables take precedence. Do not
commit credentials. Every signed-in Anomaly Base user can submit reports and
check receipts through the shared bot. Existing deployments can remove the
obsolete `TNS_ALLOWED_USERS` variable and `allowed_users` INI entry. The bot
must have permission to report for Fink group 103. The ZTF data source group is 48.

Sandbox is the default. Set `TNS_ENVIRONMENT=production` only after validating
with your bot on the sandbox. The form displays the destination and requires
confirmation; a change of server environment requires reloading the form.
No external reports are sent by the automated tests.

The report uses the earliest good-quality, positive detection and the latest
preceding upper limit in the same filter, sorted by observation time. Objects
without that upper limit are rejected with an explanation; this form does not
invent archival information. Reporter names, remarks and the numeric TNS AT
type ID are supplied by the user. Only finite, supported photometry and valid
coordinates are accepted. Arbitrary braces in remarks are preserved; `{}` is
replaced by the ZTF object ID for compatibility with older remark templates.

`POST /user/submitTNS` accepts form fields `object_id`, `reporter`, `remarks`,
`at_type` (TNS ID 1–5) and `environment` (`sandbox` or `production`), with the
usual bearer authentication. HTTP 202 returns a receipt:

```json
{"status": "pending", "report_id": 123, "environment": "sandbox"}
```

This only confirms receipt. `GET /user/tns/reports/123?environment=sandbox` fetches processing
feedback, returning `pending`, `submitted`, `rejected` or `review`. `submitted`
requires TNS feedback 103 and no blocking errors, even if the outer HTTP/JSON
code is 200. The UI polls every three seconds for up to ten attempts, then
allows checking the same report ID manually. The last receipt is retained in
this browser tab's session storage, separately by account and environment.
Use the environment from the receipt for every status request. A missing or mismatched environment returns HTTP 409 before contacting TNS. The configuration endpoint `GET /user/tns/config` exposes only the destination.

Timeouts and unreadable replies can occur after TNS accepted a report. There
is no automatic retry of submissions: check TNS before sending another copy.
The browser blocks repeated attempts for an object in the current page;
there is no durable server-side submission journal or idempotency guarantee.
Keep the receipt and its environment, especially before switching deployments.
Configuration errors return 503, unavailable upstream services return 502,
and invalid input/light curves return 422. No JSON/CSV report files accumulate
on the server.

When the existing database is running and healthy, update only the API after pulling the release with `docker compose up -d --no-deps --build api`.
The image includes the JavaScript from `src/anomaly/web_js` and serves it at
`/static/assets/js/`. Existing images continue to use the persistent
`/app/static` mount. The image also supplies styles, fonts and site images for a fresh data volume. Existing custom styles and images in the volume take precedence. Reload an open browser tab to load the updated scripts.

## Per-account notification selection

In **Settings → Notification display**, choose how many days of notifications
to display. The default is 10. The window uses the UTC observation
time on each card. Increasing it brings older unreviewed cards back into view.
Choose one to three cards per row in the same section. The default is two.
The layout uses fewer columns when the available width is too small.

In **Settings → Notification selection**, leave the count blank to use Fink's
default, choose 0 to pause new notifications, or enter a limit from 1 to 500.
The filter can inherit Fink's expression, select ZTF object ID years and a
minimum absolute galactic latitude, or use a Spark SQL condition such as
`objectId LIKE 'ZTF26%' AND rb >= 0.9`. An enabled preset with both fields blank
removes the Fink custom filter for that account.

Anomaly Base validates each new Spark condition against the nightly ZTF alert
schema before saving it. It accepts row-level conditions using alert columns,
logical and arithmetic operators, and supported built-in functions. Spark
syntax or analysis errors leave the active settings intact. The API container
includes Java 17 and PySpark 3.5.8. Spark starts only when a new condition is
submitted. A local installation also needs a supported JVM on its PATH or
in `JAVA_HOME`.

Fink receives expressions that passed server validation. Open Settings and
save a condition again if it was saved before the server validator was
deployed. The code filter still provides a fallback for execution errors on
the night's observations.

The existing bearer token authorizes `GET` and `PUT /user/notification-settings`
for the signed-in account. The JSON fields are `notification_count` and `filter`
(`ztf_years` and `min_abs_galactic_latitude`, or `expression`). A `null` count or filter inherits
that field's Fink default. The nightly job falls back to the code values when
the settings endpoint is unavailable.

## Tests

From the repository root, install `requirements-test.txt` into a virtual
environment. Node.js 18+ runs the frontend behavior tests without npm packages.

```bash
python -m pip install -r requirements-test.txt
python -m pytest -q
node --test --experimental-test-coverage tests/js/tns.test.cjs
python -m coverage run --branch --source=src/anomaly -m pytest -q
python -m coverage report --include='*/TNS/client.py,*/TNS/submit.py,*/TNS/report.py' --fail-under=100
```

The Python run also launches the Node tests when Node is available; otherwise
that launcher is reported as skipped. The root `tox.ini` uses the same test
dependencies. App tests use fake credentials, a separate in-memory Mongo mock
per test and temporary storage. They supply the missing `[SERVER]` settings,
resolve image fixtures relative to the test file and block external socket
connections. No real MongoDB, Telegram or TNS configuration is required.

`tests/test_known_regressions.py` covers malformed and missing reaction dates,
image upload failures, and retrying notification deletion after a file error.

The frontend tests execute the shipped `tns.js` with stubbed DOM, HTTP,
storage and timers. They cover submit/status states, lost responses, retry
restrictions, concurrency and polling limits. They complement the previous
real-browser smoke check; they do not exercise CSS layout or the real TNS.

## Access checks, safe descriptions and Telegram webhook

Reaction updates/deletions and notification deletions require both the stored
ID and the authenticated owner in the database mutation. Bulk reaction deletion
is limited to the authenticated account. The account named `admin` gets no
implicit override for modifying somebody else's data. The guarantees are tested
against Mongo mocks and in-memory SQLite. Missing and foreign single records
both return 404.

`PUT /reaction/{id}` now accepts only `{"tag": "ANOMALY"}` (or another tag).
It rejects ownership, identity and timestamp fields with 422. The server sets
`changed_at`, preserving the existing object/candidate identity and owner.

Stored descriptions are rendered as Markdown and sanitized with `nh3` before
being marked safe for HTML. Basic formatting and HTTP/HTTPS links are retained;
embedded images, scripts, event handlers, styles and arbitrary attributes are
removed. This applies on every render, including previously uploaded rows.
Template values used in JavaScript are JSON encoded, and dynamic URL path
components are encoded. Install the updated application requirements (or rebuild
the image) to include `nh3==0.3.2`.

Telegram's webhook credential is **separate from the bot API token**. Configure
this additional environment variable in the API service's `.env`:

```dotenv
TELEGRAM_WEBHOOK_SECRET=<RANDOM_URL_SAFE_SECRET>
```

Generate a random value locally, for example with
`python -c "import secrets; print(secrets.token_urlsafe(32))"`. Telegram accepts
1–256 letters, digits, underscores and hyphens. Keep the value private.

With `[SERVER] init_bot = true` and `domen` set to the public hostname in
`secret_data.ini`, the API registers its webhook in the background using this
value as `secret_token`. Each asynchronous Bot API request has a 10-second total timeout. If
registration fails, the API retries after 60 seconds. After registration, it
checks the registered URL with `getWebhookInfo` every 60 seconds.

Optionally set `bot_proxy = socks5://127.0.0.1:3128` in the `[SERVER]` section of
`secret_data.ini`. Use a SOCKS proxy address reachable from the API container.
The service uses it for webhook registration, health checks, callback replies
and bot messages. When `bot_proxy` is omitted or blank, it connects directly.

The cabinet shows a banner while checking Telegram, after a failed check or
when registration needs administrator attention. Open or reload the page to see
the latest status. A successful check clears the banner. This status covers the
Bot API connection and webhook URL. The cabinet and `/version` remain available
during Telegram failures, provided the database initializes successfully.

With `init_bot = false`, register the webhook externally using the same
`secret_token`. In this mode the service skips automatic registration and
monitoring.

On every delivery, Telegram supplies `X-Telegram-Bot-Api-Secret-Token`. The API
compares it to the configured value using a constant-time comparison **before
reading the JSON body**. Missing or incorrect headers return 403; an unconfigured
endpoint returns 503. A reverse proxy must forward this header. Existing webhook
registrations must therefore be updated when deploying this change; setting the
environment variable alone does not change Telegram's registration. See the
[official setWebhook contract](https://core.telegram.org/bots/api#setwebhook).

Keep the existing database, static storage and `SECRET_KEY` when upgrading.
This Telegram feedback change uses the existing account, card and reaction data.
The upload response retains `message` and `id` and adds `telegram_feedback_key`.
Make sure the existing webhook is registered with `TELEGRAM_WEBHOOK_SECRET`
before enabling the new deployment.

Deploy Anomaly Base before updating the Fink anomaly notification sender to
enable the new feedback buttons. If the sender is updated first, it still
uploads cards and delivers Telegram notifications with an **Open Notifications**
link until the server includes `telegram_feedback_key` in its upload response.
New feedback messages show the Anomaly Base account and include the same link
alongside the buttons. The buttons apply only to the card's owner.

Legacy buttons contain an alert ID without an account. When tapped after the
upgrade, they leave reactions untouched and offer **Open Notifications** using
`[SERVER] domen`. The user can sign in to the intended account and label the
object there. A deleted card's button also leaves reactions untouched.

The history Change button edits a specific row by ID. Labels from Notifications
and Telegram use the account and candidate ID. Cards without a candidate ID
use the account and ZTF object ID among labels with a missing candidate ID.
If multiple historical rows match, the user can edit each row in history.
The upgrade preserves those rows and their IDs. MongoDB creates a sparse
unique index for new labels. SQL writers serialize label changes by locking
the account row within the write transaction. Deploy the updated API workers
together so all writers use these rules.
