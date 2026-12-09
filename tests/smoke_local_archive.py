"""Run with python -m tests.smoke_local_archive against local MongoDB and Redis."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from requests import Response

from tapiriik import database, settings


def response(status, payload, headers=None):
    result = Response()
    result.status_code = status
    result.headers.update(headers or {})
    result._content = json.dumps(payload).encode("utf-8")
    return result


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tapiriik.settings")
    athlete = 7001
    run_id = uuid4().hex
    settings.STRAVA_CLIENT_ID = "smoke-" + run_id
    settings.LOCAL_ARCHIVE_STRAVA_ATHLETE_ID = athlete
    mongo = database.db.client
    database.db = mongo["tapiriik_smoke_" + run_id]
    database.cachedb = mongo["tapiriik_smoke_cache_" + run_id]

    with TemporaryDirectory() as directory:
        settings.LOCAL_ARCHIVE_ROOT = directory
        settings.USER_SYNC_LOGS = directory + "/"

        import django
        django.setup()
        from django.test import Client
        from tapiriik.services.Strava.quota import StravaQuota
        from tapiriik.sync import Sync

        activities = [
            {"id": 8001, "name": "Test GPS", "type": "Run", "manual": False,
             "private": False, "start_date": "2026-01-01T01:00:00Z",
             "timezone": "(GMT+00:00) UTC", "elapsed_time": 120,
             "moving_time": 120, "distance": 400, "start_latlng": [1.0, 2.0]},
            {"id": 8002, "name": "Test manual", "type": "Workout", "manual": True,
             "private": True, "start_date": "2026-01-01T01:00:00Z",
             "timezone": "(GMT+00:00) UTC", "elapsed_time": 120,
             "moving_time": 120, "distance": 0},
        ]
        calls = []
        blocked = True

        def mock_get(session, url, params=None, timeout=None):
            assert session.headers["Authorization"] == "Bearer fake-access"
            calls.append(url)
            if url.endswith("/athlete/activities"):
                return response(200, activities if params["page"] == 1 else [])
            if url.endswith("/streams"):
                return response(200, {"heartrate": {"data": [115, 116]}})
            activity_id = int(url.rsplit("/", 1)[1])
            if blocked and activity_id == 8002:
                return response(429, {}, {"Retry-After": "30"})
            return response(200, {"id": activity_id, "description": "Raw details"})

        gate = StravaQuota(database.redis, settings.STRAVA_CLIENT_ID)
        try:
            client = Client(HTTP_HOST="localhost")
            assert client.get("/").status_code == 200
            redirect = client.get("/auth/redirect/strava")
            state = parse_qs(urlparse(redirect["Location"]).query)["state"][0]
            with patch("requests.post", return_value=response(200, {
                "access_token": "fake-access", "refresh_token": "fake-refresh",
                "expires_at": 2000000000, "athlete": {"id": athlete},
            })) as token_exchange:
                callback = client.get("/auth/return/strava", {
                    "state": state, "code": "fake-code", "scope": "read,activity:read_all",
                })
            assert callback.status_code == 200
            assert token_exchange.call_count == 1
            user = database.db.users.find_one()
            assert {conn["Service"] for conn in user["ConnectedServices"]} == {"strava", "localarchive"}
            assert client.get("/").status_code == 200

            # Consume using the actual worker callback so the UTC retry is written to Mongo.
            generation = "smoke"
            database.db.users.update_one({"_id": user["_id"]},
                                         {"$set": {"QueuedGeneration": generation}})
            message = Mock()
            body = {"user_id": str(user["_id"]), "generation": generation}
            with patch("requests.Session.get", autospec=True, side_effect=mock_get):
                before = datetime.utcnow()
                Sync._consumeSyncTask(body, message, lambda *_: None, "smoke")
                pending = database.db.users.find_one({"_id": user["_id"]})
                assert before + timedelta(seconds=29) <= pending["NextSynchronization"]
                assert pending["NextSyncIsExhaustive"]
                assert not pending.get("SynchronizationWorker")
                message.ack.assert_called_once()
                database.redis.delete(gate.key)
                blocked = False
                Sync.PerformUserSync(pending, exhaustive=True)
                paths = sorted((Path(directory) / str(athlete)).glob("*.json"))
                assert [path.name for path in paths] == ["8001.json", "8002.json"]
                gps, manual = [json.loads(path.read_text()) for path in paths]
                assert gps["streams"]["heartrate"]["data"] == [115, 116]
                assert manual["summary"]["private"] and manual["streams"] is None
                before = [path.stat().st_mtime_ns for path in paths]
                calls.clear()
                Sync.PerformUserSync(database.db.users.find_one(), exhaustive=True)
                assert len(calls) == 2 and all(url.endswith("/athlete/activities") for url in calls)
                assert [path.stat().st_mtime_ns for path in paths] == before
            print("Dashboard, mocked OAuth, quota reschedule, private/manual archive and deduplication passed")
        finally:
            database.redis.delete(gate.key)
            mongo.drop_database(database.db.name)
            mongo.drop_database(database.cachedb.name)


if __name__ == "__main__":
    main()
