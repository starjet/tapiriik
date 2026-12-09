"""A write-only destination for the single-player Strava installation."""

import json
import os
import re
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
        return self._source_path(source.ExternalID, source_data["ActivityID"]).is_file()

    def DownloadActivityList(self, serviceRecord, exhaustive=False):
        return [], []

    def UploadActivity(self, serviceRecord, activity):
        source = activity.SourceConnection
        if source.Service.ID != "strava" or str(source.ExternalID) != str(serviceRecord.ExternalID):
            raise ValueError("The local destination must belong to the source athlete")
        data = activity.ServiceData
        path = self._source_path(source.ExternalID, data["ActivityID"])
        if path.is_file():
            return None

        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "strava_athlete_id": source.ExternalID,
            "strava_activity_id": data["ActivityID"],
            "summary": data["Summary"],
            "detail": data["Detail"],
            "streams": data.get("Streams"),
        }
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=str(path.parent),
                                prefix=".activity-", delete=False) as temporary:
            try:
                json.dump(payload, temporary, ensure_ascii=False, allow_nan=False)
                temporary.write("\n")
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
        # The file itself is the receipt. There is no remote upload ID.
        return None

    def DeleteCachedData(self, serviceRecord):
        pass

    def RevokeAuthorization(self, serviceRecord):
        pass
