"""Exercise file and quota behavior without OAuth, Django or background services."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest import TestCase, mock

SERVICES = Path(__file__).resolve().parents[1] / "tapiriik" / "services"


def load_module(name, path):
    spec = spec_from_file_location(name, str(path))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


quota = load_module("quota", SERVICES / "Strava" / "quota.py")


class ArchiveTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        stubs = {
            "tapiriik.settings": {"LOCAL_ARCHIVE_ROOT": str(self.root)},
            "tapiriik.services.interchange": {
                "ActivityType": SimpleNamespace(List=lambda: ["Running"]),
            },
            "tapiriik.services.service_base": {"ServiceBase": object},
        }
        modules = {}
        for name, attributes in stubs.items():
            module = ModuleType(name)
            vars(module).update(attributes)
            modules[name] = module
        with mock.patch.dict(sys.modules, modules):
            self.adapter = load_module("local_archive", SERVICES / "local_archive.py").LocalArchiveService()
        render = mock.patch.object(self.adapter, "_render_fit",
                                   side_effect=lambda source, payload: payload["summary"]["name"].encode())
        render.start()
        self.addCleanup(render.stop)
        self.source = SimpleNamespace(ExternalID=1, Service=SimpleNamespace(ID="strava"), _id="strava")
        self.destination = SimpleNamespace(ExternalID=1)

    def activity(self, marker, activity_id=2):
        data = {"ActivityID": activity_id, "Summary": {"name": marker},
                "Detail": {"id": activity_id}, "Streams": {"time": {"data": [0, 1]}}}
        return SimpleNamespace(SourceConnection=self.source, ServiceData=data,
                               ServiceDataCollection={"strava": data})

    def test_deduplication_keeps_original_payload(self):
        activity = self.activity("first")
        self.assertFalse(self.adapter.HasActivity(self.destination, activity, self.source))
        self.adapter.UploadActivity(self.destination, activity)
        self.assertTrue(self.adapter.HasActivity(self.destination, activity, self.source))
        self.adapter.UploadActivity(self.destination, self.activity("second"))
        self.adapter.UploadActivity(self.destination, self.activity("distinct", activity_id=3))
        paths = sorted((self.root / "1").iterdir())
        self.assertEqual([path.name for path in paths], ["2.fit", "2.json", "3.fit", "3.json"])
        record = json.loads(paths[1].read_text())
        self.assertEqual(paths[0].read_bytes(), b"first")
        self.assertEqual(record["summary"]["name"], "first")
        self.assertEqual(record["streams"]["time"]["data"], [0, 1])
        self.assertEqual(paths[0].stat().st_mode & 0o777, 0o600)

    def test_concurrent_attempts_publish_only_complete_file(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(lambda number: self.adapter.UploadActivity(
                self.destination, self.activity(str(number))), range(8)))
        paths = sorted((self.root / "1").iterdir())
        self.assertEqual([path.name for path in paths], ["2.fit", "2.json"])
        snapshot = json.loads(paths[1].read_text())
        self.assertEqual(paths[0].read_text(), snapshot["summary"]["name"])

    def test_failed_fit_is_retried_from_original_json(self):
        activity = self.activity("original")
        with mock.patch.object(self.adapter, "_render_fit", side_effect=ValueError):
            with self.assertRaises(ValueError):
                self.adapter.UploadActivity(self.destination, activity)
        self.assertFalse(self.adapter.HasActivity(self.destination, activity, self.source))
        self.adapter.UploadActivity(self.destination, self.activity("later"))
        self.assertTrue(self.adapter.HasActivity(self.destination, activity, self.source))
        self.assertEqual((self.root / "1" / "2.fit").read_bytes(), b"original")

    def test_serialization_error_leaves_no_finished_or_temporary_file(self):
        activity = self.activity("invalid")
        activity.ServiceData["Streams"] = object()
        with self.assertRaises(TypeError):
            self.adapter.UploadActivity(self.destination, activity)
        self.assertEqual(list((self.root / "1").iterdir()), [])

    def test_rejects_invalid_id_and_wrong_athlete(self):
        with self.assertRaises(ValueError):
            self.adapter.UploadActivity(self.destination, self.activity("invalid", "../2"))
        with self.assertRaises(ValueError):
            self.adapter.UploadActivity(SimpleNamespace(ExternalID=9), self.activity("other"))


class QuotaTests(TestCase):
    now = datetime(2026, 12, 9, 13, 14, 5)

    def test_success_at_limit_saves_cooldown_for_next_request(self):
        redis = mock.Mock()
        gate = quota.StravaQuota(redis, 7)
        response = SimpleNamespace(status_code=200, headers={
            "X-ReadRateLimit-Limit": "100,1000", "X-ReadRateLimit-Usage": "100,500",
        })
        gate.observe(response, self.now)
        redis.set.assert_called_once_with(gate.key, "1", ex=57)
        redis.ttl.return_value = 56
        with self.assertRaises(quota.StravaQuotaDeferred) as raised:
            gate.check(self.now)
        self.assertEqual(raised.exception.retry_at, datetime(2026, 12, 9, 13, 15, 2))

    def test_daily_limit_and_retry_after_choose_latest_time(self):
        headers = {"X-ReadRateLimit-Limit": "100,1000",
                   "X-ReadRateLimit-Usage": "100,1000", "Retry-After": "120"}
        self.assertEqual(quota.retry_time(headers, 429, self.now),
                         datetime(2026, 12, 10, 0, 0, 2))
        self.assertEqual(quota.retry_time({"Retry-After": "Wed, 09 Dec 2026 13:20:00 GMT"},
                                         429, self.now),
                         datetime(2026, 12, 9, 13, 20, 2))

    def test_unclassified_429_defers_and_does_not_look_like_success(self):
        gate = quota.StravaQuota(mock.Mock(), 7)
        with self.assertRaises(quota.StravaQuotaDeferred) as raised:
            gate.observe(SimpleNamespace(status_code=429, headers={}), self.now)
        self.assertEqual(raised.exception.retry_at, datetime(2026, 12, 10, 0, 0, 2))
        self.assertIsNone(quota.retry_time({}, 200, self.now))
