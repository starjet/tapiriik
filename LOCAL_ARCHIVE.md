# Strava to a local folder

This mode uses Strava for sign-in and reads. tapiriik automatically connects the
write-only Local Archive destination after Strava authorization. Setting
`LOCAL_ARCHIVE_ROOT` enables this mode and exposes only those two services.
Use a fresh MongoDB state directory for this installation.

## Native setup on Debian 13 ARM64

This profile was tested with CPython 3.9.25, MongoDB 7.0.16, Redis 8.0.2
and RabbitMQ 4.0.5 on Erlang 27. All files live under the checkout and all
services run as your user. The [upstream native setup guide] describes an
older dependency set. Use the tested [archive requirements](requirements-local-archive.txt)
here. This profile still uses legacy Django and Python, so keep the web
server on loopback.

### Install on a fresh checkout

Run from the checkout root. This VM already has these dependencies installed.

```sh
umask 077
run="$PWD/.local-run"
mkdir -p "$run"/bin "$run"/native "$run"/debs
wget -qO "$run/install-uv.sh" https://astral.sh/uv/install.sh
UV_UNMANAGED_INSTALL="$run/bin" sh "$run/install-uv.sh"
export UV_PYTHON_INSTALL_DIR="$run/python" UV_CACHE_DIR="$run/uv-cache"
"$run/bin/uv" python install 3.9.25
"$run/bin/uv" venv --python 3.9.25 .venv
"$run/bin/uv" pip sync --python .venv/bin/python requirements-local-archive.txt

(
  cd "$run/debs" || exit
  apt-get download redis-server redis-tools liblzf1 socat \
    erlang-base erlang-asn1 erlang-crypto erlang-eldap erlang-ftp \
    erlang-inets erlang-mnesia erlang-os-mon erlang-parsetools \
    erlang-public-key erlang-runtime-tools erlang-snmp erlang-ssl \
    erlang-syntax-tools erlang-tftp erlang-tools erlang-xmerl &&
  for package in *.deb; do dpkg-deb -x "$package" "$run/native" || exit; done
)

wget -O "$run/mongodb.tgz" \
  https://fastdl.mongodb.org/linux/mongodb-linux-aarch64-ubuntu2204-7.0.16.tgz
tar -xzf "$run/mongodb.tgz" -C "$run/native"
wget -O "$run/rabbitmq.tar.xz" \
  https://github.com/rabbitmq/rabbitmq-server/releases/download/v4.0.5/rabbitmq-server-generic-unix-4.0.5.tar.xz
tar -xJf "$run/rabbitmq.tar.xz" -C "$run/native"
```

The binary downloads and launcher above target Debian ARM64. For another
platform, use matching native binaries and adapt the binary paths in
`scripts/local-archive`.

### Configure and start

On a fresh checkout, copy `tapiriik/local_settings.py.example` to
`tapiriik/local_settings.py`, restrict it to mode 600, and append
`.venv/bin/python credentialstore_keygen.py` output once. Set a unique, random
`SECRET_KEY`. This workspace already has the ignored settings file and
generated keys. Its Strava fields still need your values.

Use these local settings, preserving generated keys:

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
STATIC_ROOT = str(LOCAL_RUN / "static")
MONGO_CLIENT_OPTIONS = {"serverSelectionTimeoutMS": 3000}
```

Start each command in a separate terminal, or supervise the same commands
with user-level services:

```sh
scripts/local-archive mongo
scripts/local-archive redis
scripts/local-archive rabbit
```

Once those services are ready, start the application:

```sh
scripts/local-archive web
scripts/local-archive scheduler
scripts/local-archive worker
```

Open `http://localhost:8000/`. The MongoDB, Redis and AMQP listeners use
loopback ports 27017, 6379 and 5672. The launcher keeps data and broker configuration under `.local-run`. Stop
foreground processes with Ctrl+C.
Keep the scheduler and worker active for delayed retries and periodic runs.
If the VM is remote, run `ssh -L 8000:localhost:8000 YOUR_VM` from your
workstation and open the same URL there.

This VM currently runs all six components as transient systemd user units.
They do not install startup units for the next reboot. Inspect them with
`systemctl --user status 'tapiriik-archive-*'` and view a unit's output with
`journalctl --user -u tapiriik-archive-web.service`. To launch them again
from this checkout, use the following command once per component, starting
`mongo`, `redis`, and `rabbit` first and waiting for their listeners before
starting `web`, `scheduler`, and `worker`:

```sh
component=web
systemd-run --user --unit="tapiriik-archive-$component" \
  --working-directory="$PWD" "$PWD/scripts/local-archive" "$component"
```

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
4. Review your app's read and overall limits, the [Strava API Agreement]
   and the [Strava API Policy] before starting historical sync. The policy
   limits API data retention and third-party transfers. Confirm with Strava
   that your intended use is permitted before keeping a long-term API archive.
   Use Strava's [account export] for a durable copy of original device files
   and account records.
5. Restart web, scheduler and worker. For the active user units, run
   `systemctl --user restart tapiriik-archive-{web,scheduler,worker}.service`
   in Bash. Open the local dashboard, select
   **Connect with Strava** and authorize activity access. The app requests
   `read` and `activity:read_all` for this mode. Local Archive should appear
   automatically, including when you connect again after removing the
   destination. The initial backfill is queued automatically.
6. Check an archived GPS activity and a manual or private activity under
   `.local-run/archive/<athlete-id>/`. Each activity has an
   `<activity-id>.json` and an `<activity-id>.fit`. Check timestamps and file
   counts after a repeat run. The Strava configuration can opt out of private
   syncing. Files remain on disk when you disconnect.

## Format and retry behavior

The JSON file preserves Strava's list summary, detailed activity response and
available streams. The FIT Activity file reconstructs one session and lap from
the summary, with UTC-timestamped records for available GPS, altitude, distance,
speed, heart rate, cadence, power and temperature samples. It uses elapsed time
for the FIT timer because Strava's API does not expose the device timer.
Metadata such as the title, description and visibility is available in JSON.
The [Strava FIT upload documentation] describes the fields Strava uses and the
metadata that can be set separately during upload. Unknown sports use a
generic FIT sport.

Manual entries and activities without a time stream get a summary-only FIT.
Strava recovery of those workouts may require recreating them manually with
the JSON values. Strava can reject duplicate uploads. Use Strava's [account
export][account export] for original device files, photos and account records.

Each file is published atomically with mode 600. Both files together mark an
activity as complete. During the next full sync, listed activities that
already have a JSON snapshot but lack their FIT file are converted from the
saved snapshot without extra detail or stream calls. A retry after a failed
FIT write uses the same JSON. Existing complete pairs are kept with their
original contents and timestamps.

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

## Verification

With MongoDB and Redis running:

```sh
.venv/bin/python manage.py check
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m tests.smoke_local_archive
```

Chromium loaded the local dashboard and its CSS and JavaScript returned HTTP 200.
The smoke test uses temporary MongoDB databases, an isolated Redis quota
key and temporary archive files. It exercises the dashboard, OAuth callback
with mocked tokens, worker retry after a mocked 429, private and manual
activities, repeated sync deduplication and regeneration of a missing FIT
from JSON. With the optional `fitdecode` package on the test Python path, the
smoke test also checks the FIT CRC, timestamps, coordinates, sensor fields
and session totals using an independent reader. The scheduler and worker were
also verified with a synthetic job through RabbitMQ. Live Strava OAuth and
the real backfill still require your credentials.

The roughly 2 GiB VM ran the stack with one worker. MongoDB's WiredTiger
cache is capped at 256 MiB and RabbitMQ uses two Erlang schedulers and a
384 MiB memory alarm threshold. A real backfill's peak memory remains unmeasured.

[upstream native setup guide]: https://github.com/cpfair/tapiriik/wiki/Running-tapiriik-locally-without-Vagrant
[My API Application]: https://www.strava.com/settings/api
[getting started guide]: https://developers.strava.com/docs/getting-started/
[Strava rate limits]: https://developers.strava.com/docs/rate-limits/
[Strava API Agreement]: https://www.strava.com/legal/api
[Strava API Policy]: https://www.strava.com/legal/api_policy
[account export]: https://support.strava.com/en-us/articles/15401919-how-do-i-export-my-strava-data
[Strava FIT upload documentation]: https://developers.strava.com/docs/uploads/
