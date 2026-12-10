"""A write-only destination for the single-player Strava installation."""

import json
import os
import re
from datetime import timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from tapiriik.services.interchange import ActivityType
from tapiriik.services.service_base import ServiceBase
from tapiriik.settings import LOCAL_ARCHIVE_ROOT


class LocalArchiveService(ServiceBase):
    ID = "localarchive"
    DisplayName = "Local Archive"
    DisplayAbbreviation = "FS"
    SuppliesActivities = False
    SupportedActivities = ActivityType.List()

    def _source_path(self, athlete_id, activity_id):
        athlete_id, activity_id = str(athlete_id), str(activity_id)
        if not re.fullmatch(r"[0-9]+", athlete_id) or not re.fullmatch(r"[0-9]+", activity_id):
            raise ValueError("Invalid Strava athlete or activity ID")
        root = Path(LOCAL_ARCHIVE_ROOT)
        if not root.is_absolute():
            raise ValueError("LOCAL_ARCHIVE_ROOT must be an absolute path")
        return root / athlete_id / (activity_id + ".json")

    def HasActivity(self, destination, activity, source):
        source_data = activity.ServiceDataCollection.get(source._id)
        if not source_data or str(source.ExternalID) != str(destination.ExternalID):
            return False
        path = self._source_path(source.ExternalID, source_data["ActivityID"])
        return path.is_file() and path.with_suffix(".fit").is_file()

    def ReadSnapshot(self, athlete_id, activity_id):
        path = self._source_path(athlete_id, activity_id)
        try:
            with path.open(encoding="utf-8") as snapshot:
                return json.load(snapshot)
        except FileNotFoundError:
            return None

    def DownloadActivityList(self, serviceRecord, exhaustive=False):
        return [], []

    def UploadActivity(self, serviceRecord, activity):
        source = activity.SourceConnection
        if source.Service.ID != "strava" or str(source.ExternalID) != str(serviceRecord.ExternalID):
            raise ValueError("The local destination must belong to the source athlete")
        data = activity.ServiceData
        path = self._source_path(source.ExternalID, data["ActivityID"])
        fit_path = path.with_suffix(".fit")
        if path.is_file() and fit_path.is_file():
            return None

        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.is_file():
            payload = {
                "schema_version": 1,
                "strava_athlete_id": source.ExternalID,
                "strava_activity_id": data["ActivityID"],
                "summary": data["Summary"],
                "detail": data["Detail"],
                "streams": data.get("Streams"),
            }
            raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            self._publish(path, (raw + "\n").encode("utf-8"))
        if not fit_path.is_file():
            # Render from the published snapshot, including when another worker won the race.
            payload = self.ReadSnapshot(source.ExternalID, data["ActivityID"])
            self._publish(fit_path, self._render_fit(source, payload))
        # The file pair is the receipt. There is no remote upload ID.
        return None

    @staticmethod
    def _publish(path, contents):
        with NamedTemporaryFile(mode="wb", dir=str(path.parent),
                                prefix=".activity-", delete=False) as temporary:
            try:
                temporary.write(contents)
                temporary.flush()
                os.fsync(temporary.fileno())
                try:
                    os.link(temporary.name, str(path))
                except FileExistsError:
                    return None
                directory = os.open(str(path.parent), os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                os.unlink(temporary.name)

    @staticmethod
    def _render_fit(source, payload):
        from tapiriik.services.fit import FITIO
        from tapiriik.services.interchange import Lap, Location, Waypoint

        activity = source.Service.ActivityFromSummary(payload["summary"])
        seconds = (activity.EndTime - activity.StartTime).total_seconds()
        # Strava provides moving time but no device timer time.
        activity.Stats.TimerTime.Value = seconds
        activity.Stats.Elevation.Gain = payload["summary"].get("total_elevation_gain")
        calories = payload["detail"].get("calories")
        if calories is not None:
            activity.Stats.Energy.Value = calories
        lap = Lap(startTime=activity.StartTime, endTime=activity.EndTime, stats=activity.Stats)
        activity.Laps = [lap]
        streams = {key: stream["data"] for key, stream in (payload["streams"] or {}).items()
                   if isinstance(stream, dict) and isinstance(stream.get("data"), list)}

        def sample(key, index):
            values = streams.get(key, ())
            return values[index] if index < len(values) else None

        def numeric(value, minimum, maximum):
            return isinstance(value, (int, float)) and minimum <= value <= maximum

        def sensor(key, index, minimum, maximum):
            value = sample(key, index)
            return value if numeric(value, minimum, maximum) else None

        previous = -1
        for index, offset in enumerate(streams.get("time", ())):
            if not numeric(offset, 0, seconds) or offset <= previous:
                continue
            previous = offset
            latitude = longitude = None
            coordinates = sample("latlng", index)
            if isinstance(coordinates, list) and len(coordinates) == 2:
                lat, lon = coordinates
                if numeric(lat, -90, 90) and numeric(lon, -180, 180) and (lat or lon):
                    latitude, longitude = lat, lon
            altitude = sample("altitude", index)
            location = None
            if latitude is not None or numeric(altitude, -500, 12606.8):
                location = Location(latitude, longitude,
                                    altitude if numeric(altitude, -500, 12606.8) else None)

            lap.Waypoints.append(Waypoint(
                timestamp=activity.StartTime + timedelta(seconds=offset), location=location,
                hr=sensor("heartrate", index, 1, 254), cadence=sensor("cadence", index, 0, 254),
                power=sensor("watts", index, 0, 65534), temp=sensor("temp", index, -128, 126),
                distance=sensor("distance", index, 0, 42949672.94),
                speed=sensor("velocity_smooth", index, 0, 65.534),
            ))

        return FITIO.Dump(activity, timer_events=True)

    def DeleteCachedData(self, serviceRecord):
        pass

    def RevokeAuthorization(self, serviceRecord):
        pass
