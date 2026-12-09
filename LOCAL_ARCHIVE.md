# Strava to a local folder

This mode uses Strava for sign-in and reads. tapiriik automatically connects the
write-only Local Archive destination after Strava authorization. Setting
`LOCAL_ARCHIVE_ROOT` enables this mode and exposes only those two services.
Use a fresh MongoDB state directory for this installation.

## Native setup on Linux

Run the processes as your own user. The [upstream native setup guide] lists
MongoDB 2.6–5.0, Redis, RabbitMQ and Python. This checkout has legacy Django,
PyMongo and pipeline dependencies. Python 3.12 and 3.13 are outside Django 1.8's
supported range. Use a verified native legacy runtime with compatible releases
of the dependencies or port the application to a supported stack before exposing
it to other users. Keep the legacy application on loopback.

Install a compatible Python with pip, MongoDB, Redis, and RabbitMQ with compatible
Erlang using native, architecture-matched binaries in a user-owned directory.
Put the appropriate `bin` and RabbitMQ `sbin` directories on `PATH`. Where a
binary distribution is unavailable, use a user-owned build prefix and the
vendor's build instructions. This checkout's unpinned requirements predate
current package releases. If the resolver selects incompatible releases, use
a lock from a working native installation of this revision. The dependency set
has not been resolved or verified on this host.

Run from the checkout root:

```sh
umask 077
python3.5 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
install -d -m 700 .local-run .local-run/archive .local-run/logs \
  .local-run/mongo .local-run/redis .local-run/rabbitmq
```

If `tapiriik/local_settings.py` is missing, copy
`tapiriik/local_settings.py.example`, restrict it to mode 600, and append
`python credentialstore_keygen.py` output to it once. Set a unique, random
`SECRET_KEY` there. This workspace already has an ignored settings file,
generated keys, and the private directories. Its Strava fields still need
your values. Keep the settings file and MongoDB data private.

Use these local settings, preserving generated secrets and keys:

```python
from pathlib import Path

LOCAL_RUN = Path(__file__).resolve().parent.parent / ".local-run"
LOCAL_ARCHIVE_ROOT = str(LOCAL_RUN / "archive")
LOCAL_ARCHIVE_STRAVA_ATHLETE_ID = 12345678  # Your numeric athlete ID.
LOCAL_ARCHIVE_SYNC_MINUTES = 60
TOTAL_SYNC_WORKERS = 1
WEB_ROOT = "http://localhost:8000"
ALLOWED_HOSTS = ["localhost"]
USER_SYNC_LOGS = str(LOCAL_RUN / "logs") + "/"
MONGO_CLIENT_OPTIONS = {"serverSelectionTimeoutMS": 3000}
PIPELINE_CSS_COMPRESSOR = None
PIPELINE_JS_COMPRESSOR = None
```

Start each of these in its own terminal or user service from the checkout:

```sh
mongod --bind_ip 127.0.0.1 --port 27017 --dbpath "$PWD/.local-run/mongo"
redis-server --bind 127.0.0.1 --port 6379 --dir "$PWD/.local-run/redis" --appendonly yes
RABBITMQ_NODE_IP_ADDRESS=127.0.0.1 RABBITMQ_NODENAME=tapiriik@localhost \
  RABBITMQ_MNESIA_BASE="$PWD/.local-run/rabbitmq" \
  RABBITMQ_LOG_BASE="$PWD/.local-run/logs" rabbitmq-server
```

Use a user-owned Erlang cookie or RabbitMQ's normal per-user cookie. The default
settings use MongoDB on 27017, Redis on 6379 and AMQP on 5672. Check each
dependency's startup output. Then activate the same virtual environment in
each app terminal:

```sh
python manage.py check
python manage.py runserver localhost:8000 --noreload
```

```sh
python sync_scheduler.py
```

```sh
# Upstream exits cleanly after processing one user's sync. Relaunch on success.
while python sync_worker.py; do sleep 1; done
```

Keep the scheduler and worker active for delayed retries and periodic runs.
Use these same commands in user-level process supervision for an unattended
installation. If the VM is remote, forward port 8000 from your workstation
(`ssh -L 8000:localhost:8000 YOUR_VM`) and open `http://localhost:8000/` there.
This preserves the OAuth redirect hostname.

## Strava API and first sync

1. As the subscriber who owns the activities, open [My API Application].
   Create an app for personal use or use your existing app. Strava's
   [getting started guide] explains the subscription requirement and
   single-player mode. Leave athlete capacity at one.
2. Set **Authorization Callback Domain** to `localhost`. Use only the hostname
   in Strava, without a scheme, port or path. Keep `WEB_ROOT` as above.
3. Copy the Client ID and Client Secret into the ignored
   `tapiriik/local_settings.py` as `STRAVA_CLIENT_ID` and
   `STRAVA_CLIENT_SECRET`. Set `LOCAL_ARCHIVE_STRAVA_ATHLETE_ID` to the
   number from your Strava profile URL (`/athletes/<number>`). Leave
   `STRAVA_RATE_LIMITS = []` in local mode. The app exchanges the OAuth
   code for its own tokens.
4. Review your app's read and overall limits and the [Strava API Agreement]
   before starting historical sync. Use Strava's [account export] to retain
   original device files and the account archive.
5. Restart web, scheduler and worker. Open the local dashboard, select
   **Connect with Strava** and authorize activity access. The app requests
   `read` and `activity:read_all` for this mode. Local Archive should appear
   automatically, including when you connect again after removing the
   destination. The initial backfill is queued automatically.
6. Check an archived GPS activity and a manual or private activity under
   `.local-run/archive/<athlete-id>/<activity-id>.json`. Check timestamps and
   file counts after a repeat run. The Strava configuration can opt out of
   private syncing. Existing files remain on disk when you disconnect.

## Format and retry behavior

Each JSON file contains the Strava list summary, detailed activity response,
and available time-series streams. Manual entries and activities for which
Strava returns no streams have a null `streams` field. The original upload,
photos and account-level export records are available through Strava’s account
export. The adapter takes a write-once snapshot and leaves existing files and
timestamps intact after edits. The file name uses Strava athlete and activity
IDs. Atomic publication prevents a partial file from appearing as a valid
backup or a parallel attempt from overwriting an existing file.

The hourly refresh lists the full history so late arrivals can be found. It
checks the filesystem before making detail or stream requests. A new recorded
activity can take two reads plus its share of history listing. The [Strava rate
limits] currently document 100 reads per 15 minutes and 1,000 reads per day
for the default tier. Check your app's actual response headers and dashboard.
A 600-plus backfill can span multiple days at that tier.

After a limit is reached, Redis carries the cooldown across jobs and the worker
returns an explicit next sync time. The retry uses the next UTC quarter-hour or
midnight UTC, whichever is later when both limits are reached, and respects a
later `Retry-After`. A 429 with insufficient guidance defers to midnight UTC
when daily headroom is unknown. Files already written are reused. The cooldown
branch does not spend an individual workout's retry attempts. There is no
webhook setup for the loopback installation.

## Verification on this VM

- The file and quota tests ran with system Python via
  `python3 -m unittest discover -s tests -v`. They exercise atomic publication,
  duplicates, failed writes, ID validation and simulated limit responses.
- The native serving attempt, `python3 manage.py runserver localhost:8000
  --noreload`, stopped at missing Django. System Python is 3.13 with no pip or
  ensurepip, and the available bundled Python 3.12 could not install the
  requirements. Package index DNS resolution failed. The required local
  MongoDB, Redis, and RabbitMQ executables were absent from PATH.
- No process was killed for memory pressure during testing. The host reports
  about 2 GiB RAM. Peak memory for the native services and a real backfill
  remains unmeasured. Use one worker as configured.
- The web UI, live Strava OAuth, and scheduler-to-worker flow remain unverified.

[upstream native setup guide]: https://github.com/cpfair/tapiriik/wiki/Running-tapiriik-locally-without-Vagrant
[My API Application]: https://www.strava.com/settings/api
[getting started guide]: https://developers.strava.com/docs/getting-started/
[Strava rate limits]: https://developers.strava.com/docs/rate-limits/
[Strava API Agreement]: https://www.strava.com/legal/api_policy
[account export]: https://support.strava.com/en-us/articles/15401919-how-do-i-export-my-strava-data
