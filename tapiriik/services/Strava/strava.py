from tapiriik.settings import WEB_ROOT, STRAVA_CLIENT_SECRET, STRAVA_CLIENT_ID, STRAVA_RATE_LIMITS
from tapiriik.services.service_base import ServiceAuthenticationType, ServiceBase
from tapiriik.services.service_record import ServiceRecord
from tapiriik.database import cachedb, db, redis
from tapiriik.settings import LOCAL_ARCHIVE_ROOT
from .quota import StravaQuota
from tapiriik.services.interchange import UploadedActivity, ActivityType, ActivityStatistic, ActivityStatisticUnit, Waypoint, WaypointType, Location, Lap
from tapiriik.services.api import APIException, UserException, UserExceptionType, APIExcludeActivity
from tapiriik.services.fit import FITIO

from django.core.urlresolvers import reverse
from datetime import datetime, timedelta
from urllib.parse import urlencode
import calendar
from hmac import compare_digest
from uuid import uuid4
import requests
import os
import logging
import pytz
import re
import time
import json

logger = logging.getLogger(__name__)

class StravaService(ServiceBase):
    ID = "strava"
    DisplayName = "Strava"
    DisplayAbbreviation = "STV"
    AuthenticationType = ServiceAuthenticationType.OAuth
    UserProfileURL = "http://www.strava.com/athletes/{0}"
    UserActivityURL = "http://app.strava.com/activities/{1}"
    AuthenticationNoFrame = True  # They don't prevent the iframe, it just looks really ugly.
    PartialSyncRequiresTrigger = not LOCAL_ARCHIVE_ROOT
    ReceivesActivities = not LOCAL_ARCHIVE_ROOT
    ConfigurationDefaults = {"sync_private": True} if LOCAL_ARCHIVE_ROOT else {}
    PartialSyncTriggerStatusCode = 200
    PartialSyncTriggerRequiresSubscription = not LOCAL_ARCHIVE_ROOT
    LastUpload = None

    SupportsHR = SupportsCadence = SupportsTemp = SupportsPower = True

    SupportsActivityDeletion = not LOCAL_ARCHIVE_ROOT

    # For mapping common->Strava; no ambiguity in Strava activity type
    _activityTypeMappings = {
        ActivityType.Cycling: "Ride",
        ActivityType.MountainBiking: "Ride",
        ActivityType.Hiking: "Hike",
        ActivityType.Running: "Run",
        ActivityType.Walking: "Walk",
        ActivityType.Snowboarding: "Snowboard",
        ActivityType.Skating: "IceSkate",
        ActivityType.CrossCountrySkiing: "NordicSki",
        ActivityType.DownhillSkiing: "AlpineSki",
        ActivityType.Swimming: "Swim",
        ActivityType.Gym: "Workout",
        ActivityType.Rowing: "Rowing",
        ActivityType.Elliptical: "Elliptical",
        ActivityType.RollerSkiing: "RollerSki",
        ActivityType.StrengthTraining: "WeightTraining",
        ActivityType.Climbing: "RockClimbing",
        ActivityType.StandUpPaddling: "StandUpPaddling",
    }

    # For mapping Strava->common
    _reverseActivityTypeMappings = {
        "Ride": ActivityType.Cycling,
        "VirtualRide": ActivityType.Cycling,
        "EBikeRide": ActivityType.Cycling,
        "MountainBiking": ActivityType.MountainBiking,
        "VirtualRun": ActivityType.Running,
        "Run": ActivityType.Running,
        "Hike": ActivityType.Hiking,
        "Walk": ActivityType.Walking,
        "AlpineSki": ActivityType.DownhillSkiing,
        "CrossCountrySkiing": ActivityType.CrossCountrySkiing,
        "NordicSki": ActivityType.CrossCountrySkiing,
        "BackcountrySki": ActivityType.DownhillSkiing,
        "Snowboard": ActivityType.Snowboarding,
        "Swim": ActivityType.Swimming,
        "IceSkate": ActivityType.Skating,
        "Workout": ActivityType.Gym,
        "Rowing": ActivityType.Rowing,
        "Kayaking": ActivityType.Rowing,
        "Canoeing": ActivityType.Rowing,
        "StandUpPaddling": ActivityType.StandUpPaddling,
        "Elliptical": ActivityType.Elliptical,
        "RollerSki": ActivityType.RollerSkiing,
        "WeightTraining": ActivityType.StrengthTraining,
        "RockClimbing" : ActivityType.Climbing,
    }

    SupportedActivities = list(_activityTypeMappings.keys())

    GlobalRateLimits = STRAVA_RATE_LIMITS
    GlobalRateLimitsPreemptiveSleep = True

    def UserUploadedActivityURL(self, uploadId):
        return "https://www.strava.com/activities/%d" % uploadId

    def WebInit(self):
        if LOCAL_ARCHIVE_ROOT:
            self.UserAuthorizationURL = reverse("oauth_redirect", kwargs={"service": self.ID})
        else:
            self.UserAuthorizationURL = self._authorization_url()

    def GenerateUserAuthorizationURL(self, session, level=None):
        if not LOCAL_ARCHIVE_ROOT:
            return self.UserAuthorizationURL
        state = uuid4().hex
        session["local_archive_strava_state"] = state
        return self._authorization_url(state)

    def _authorization_url(self, state=None):
        params = {'scope': 'read,activity:read_all' if LOCAL_ARCHIVE_ROOT else 'activity:write,activity:read_all',
                  'client_id':STRAVA_CLIENT_ID,
                  'response_type':'code',
                  'redirect_uri':WEB_ROOT + reverse("oauth_return", kwargs={"service": "strava"}),
                  "approval_prompt": "auto"
        }
        if state is not None:
            params["state"] = state
        return "https://www.strava.com/oauth/authorize?" + urlencode(params)

    def _requestWithAuth(self, reqLambda, serviceRecord):
        quota = StravaQuota(redis, STRAVA_CLIENT_ID) if LOCAL_ARCHIVE_ROOT else None
        if quota:
            quota.check(datetime.utcnow())
        else:
            self._globalRateLimit()

        session = requests.Session()

        if time.time() > serviceRecord.Authorization.get("AccessTokenExpiresAt", 0) - 60:
            # Expired access token, or still running (now-deprecated) indefinite access token.
            refreshToken = serviceRecord.Authorization.get("RefreshToken",
                                                           serviceRecord.Authorization.get("OAuthToken"))
            response = requests.post("https://www.strava.com/oauth/token", data={
                "grant_type": "refresh_token",
                "refresh_token": refreshToken,
                "client_id": STRAVA_CLIENT_ID,
                "client_secret": STRAVA_CLIENT_SECRET,
            }, timeout=30)
            if quota and response.status_code == 429:
                quota.observe(response, datetime.utcnow())
            if response.status_code != 200:
                raise APIException("No authorization to refresh token", block=True, user_exception=UserException(UserExceptionType.Authorization, intervention_required=True))
            data = response.json()
            authorizationData = {
                "AccessToken": data["access_token"],
                "AccessTokenExpiresAt": data["expires_at"],
                "RefreshToken": data["refresh_token"]
            }
            serviceRecord.Authorization.update(authorizationData)
            db.connections.update({"_id": serviceRecord._id}, {"$set": {"Authorization": authorizationData}})

        session.headers.update({"Authorization": "Bearer %s" % serviceRecord.Authorization["AccessToken"]})
        try:
            response = reqLambda(session)
        finally:
            session.close()
        if quota:
            quota.observe(response, datetime.utcnow())
        return response

    def RetrieveAuthorizationToken(self, req, level):
        code = req.GET.get("code")
        if LOCAL_ARCHIVE_ROOT:
            expected = req.session.pop("local_archive_strava_state", "")
            supplied = req.GET.get("state", "")
            if not expected or len(supplied) != len(expected) or not re.match(r"^[0-9a-f]+$", supplied) or not compare_digest(expected, supplied):
                raise APIException("Invalid Strava OAuth state. Start the login again.")
            if "activity:read_all" not in req.GET.get("scope", "").split(","):
                raise APIException("Grant activity access to use the local archive.")
        params = {"grant_type": "authorization_code", "code": code, "client_id": STRAVA_CLIENT_ID, "client_secret": STRAVA_CLIENT_SECRET, "redirect_uri": WEB_ROOT + reverse("oauth_return", kwargs={"service": "strava"})}

        response = requests.post("https://www.strava.com/oauth/token", data=params, timeout=30)
        if response.status_code != 200:
            raise APIException("Invalid code")
        data = response.json()

        authorizationData = {
            "AccessToken": data["access_token"],
            "AccessTokenExpiresAt": data["expires_at"],
            "RefreshToken": data["refresh_token"]
        }
        return (data["athlete"]["id"], authorizationData)

    def RevokeAuthorization(self, serviceRecord):
        resp = self._requestWithAuth(lambda session: session.post("https://www.strava.com/oauth/deauthorize"), serviceRecord)
        if resp.status_code != 204 and resp.status_code != 200:
            raise APIException("Unable to deauthorize Strava auth token, status " + str(resp.status_code) + " resp " + resp.text)

    def DownloadActivityList(self, svcRecord, exhaustive=False):
        activities = []
        exclusions = []
        before = earliestDate = None
        page = 1
        seen = set()

        while True:
            if not LOCAL_ARCHIVE_ROOT and before is not None and before < 0:
                break # Caused by activities that "happened" before the epoch. We generally don't care about those activities...
            logger.debug("Req with before=" + str(before) + "/" + str(earliestDate))
            if LOCAL_ARCHIVE_ROOT:
                url = "https://www.strava.com/api/v3/athlete/activities"
                params = {"page": page, "per_page": 200 if exhaustive else 50}
            else:
                url = "https://www.strava.com/api/v3/athletes/{}/activities".format(svcRecord.ExternalID)
                params = {"before": before}
            resp = self._requestWithAuth(
                lambda session: session.get(url, params=params, timeout=30), svcRecord)
            if resp.status_code == 401:
                raise APIException("No authorization to retrieve activity list", block=True, user_exception=UserException(UserExceptionType.Authorization, intervention_required=True))

            if LOCAL_ARCHIVE_ROOT:
                resp.raise_for_status()
            earliestDate = None

            try:
                reqdata = resp.json()
            except ValueError:
                raise APIException("Failed parsing strava list response %s - %s" % (resp.status_code, resp.text))

            if not len(reqdata):
                break  # No more activities to see

            for ride in reqdata:
                if LOCAL_ARCHIVE_ROOT:
                    if ride["id"] in seen:
                        continue
                    seen.add(ride["id"])
                start_time = pytz.utc.localize(datetime.strptime(ride["start_date"], "%Y-%m-%dT%H:%M:%SZ"))
                logger.debug("\tActivity s/t %s: %s" % (start_time, ride["name"]))
                if not earliestDate or start_time < earliestDate:
                    earliestDate = start_time
                    before = calendar.timegm(start_time.utctimetuple())

                if not LOCAL_ARCHIVE_ROOT and ride["type"] not in self._reverseActivityTypeMappings:
                    exclusions.append(APIExcludeActivity("Unsupported activity type %s" % ride["type"], activity_id=ride["id"], user_exception=UserException(UserExceptionType.Other)))
                    logger.debug("\t\tUnknown activity")
                    continue

                activities.append(self.ActivityFromSummary(ride, start_time))

            if not exhaustive or (not LOCAL_ARCHIVE_ROOT and not earliestDate):
                break
            page += 1

        return activities, exclusions

    def ActivityFromSummary(self, ride, start_time=None):
        activity = UploadedActivity()
        timezone = re.sub(r"^\([^\)]+\)\s*", "", ride["timezone"] or "UTC")
        try:
            activity.TZ = pytz.timezone(timezone)
        except pytz.UnknownTimeZoneError:
            if not LOCAL_ARCHIVE_ROOT:
                raise
            activity.TZ = pytz.utc
        activity.StartTime = start_time or pytz.utc.localize(datetime.strptime(ride["start_date"], "%Y-%m-%dT%H:%M:%SZ"))
        activity.EndTime = activity.StartTime + timedelta(0, ride["elapsed_time"])
        activity.ServiceData = {"ActivityID": ride["id"], "Manual": ride["manual"]}
        if LOCAL_ARCHIVE_ROOT:
            activity.ServiceData["Summary"] = ride

        activity.Type = self._reverseActivityTypeMappings.get(ride["type"], ActivityType.Other)
        activity.Stats.Distance = ActivityStatistic(ActivityStatisticUnit.Meters, value=ride["distance"])
        if "max_speed" in ride or "average_speed" in ride:
            activity.Stats.Speed = ActivityStatistic(ActivityStatisticUnit.MetersPerSecond, avg=ride["average_speed"] if "average_speed" in ride else None, max=ride["max_speed"] if "max_speed" in ride else None)
        activity.Stats.MovingTime = ActivityStatistic(ActivityStatisticUnit.Seconds, value=ride["moving_time"] if "moving_time" in ride and ride["moving_time"] > 0 else None)  # They don't let you manually enter this, and I think it returns 0 for those activities.
        # Strava doesn't handle "timer time" to the best of my knowledge - although they say they do look at the FIT total_timer_time field, so...?
        if "average_watts" in ride:
            activity.Stats.Power = ActivityStatistic(ActivityStatisticUnit.Watts, avg=ride["average_watts"])
        if "average_heartrate" in ride:
            activity.Stats.HR.update(ActivityStatistic(ActivityStatisticUnit.BeatsPerMinute, avg=ride["average_heartrate"]))
        if "max_heartrate" in ride:
            activity.Stats.HR.update(ActivityStatistic(ActivityStatisticUnit.BeatsPerMinute, max=ride["max_heartrate"]))
        if "average_cadence" in ride:
            activity.Stats.Cadence.update(ActivityStatistic(ActivityStatisticUnit.RevolutionsPerMinute, avg=ride["average_cadence"]))
        if "average_temp" in ride:
            activity.Stats.Temperature.update(ActivityStatistic(ActivityStatisticUnit.DegreesCelcius, avg=ride["average_temp"]))
        if "calories" in ride:
            activity.Stats.Energy = ActivityStatistic(ActivityStatisticUnit.Kilocalories, value=ride["calories"])
        activity.Name = ride["name"]
        activity.Private = ride.get("private", ride.get("visibility") == "only_me")
        activity.Stationary = ride["manual"]
        activity.GPS = ("start_latlng" in ride) and (ride["start_latlng"] is not None)
        activity.AdjustTZ()
        if LOCAL_ARCHIVE_ROOT:
            activity.UID = "strava-{}".format(ride["id"])
        else:
            activity.CalculateUID()
        return activity

    def SubscribeToPartialSyncTrigger(self, serviceRecord):
        # There is no per-user webhook subscription with Strava.
        serviceRecord.SetPartialSyncTriggerSubscriptionState(True)

    def UnsubscribeFromPartialSyncTrigger(self, serviceRecord):
        # As above.
        serviceRecord.SetPartialSyncTriggerSubscriptionState(False)

    def ExternalIDsForPartialSyncTrigger(self, req):
        data = json.loads(req.body.decode("UTF-8"))
        return [(data["owner_id"], None)]

    def PartialSyncTriggerGET(self, req):
        # Strava requires this endpoint to echo back a challenge.
        # Only happens once during manual endpoint setup?
        from django.http import HttpResponse
        return HttpResponse(json.dumps({
            "hub.challenge": req.GET["hub.challenge"]
        }))

    def _downloadArchiveActivity(self, svcRecord, activity):
        data = dict(activity.ServiceData)
        from tapiriik.services.local_archive import LocalArchiveService

        if LocalArchiveService().ReadSnapshot(svcRecord.ExternalID, data["ActivityID"]) is not None:
            # A JSON-only archive already has everything the FIT writer needs.
            return activity
        url = "https://www.strava.com/api/v3/activities/{}".format(data["ActivityID"])
        response = self._requestWithAuth(
            lambda session: session.get(url, timeout=30), svcRecord)
        response.raise_for_status()
        data["Detail"] = response.json()
        if not isinstance(data["Detail"], dict) or data["Detail"].get("id") != data["ActivityID"]:
            raise APIException("Invalid Strava activity detail")
        if not data["Manual"]:
            params = {
                "keys": "time,altitude,heartrate,cadence,watts,temp,moving,latlng,distance,velocity_smooth,grade_smooth",
                "key_by_type": "true",
            }
            response = self._requestWithAuth(
                lambda session: session.get(url + "/streams", params=params, timeout=30), svcRecord)
            if response.status_code != 404:
                response.raise_for_status()
                data["Streams"] = response.json()
                if not isinstance(data["Streams"], dict):
                    raise APIException("Invalid Strava activity streams")
        activity.ServiceData = data
        return activity

    def DownloadActivity(self, svcRecord, activity):
        if LOCAL_ARCHIVE_ROOT:
            return self._downloadArchiveActivity(svcRecord, activity)
        if activity.ServiceData["Manual"]:  # I should really add a param to DownloadActivity for this value as opposed to constantly doing this
            # We've got as much information as we're going to get - we need to copy it into a Lap though.
            activity.Laps = [Lap(startTime=activity.StartTime, endTime=activity.EndTime, stats=activity.Stats)]
            return activity
        activityID = activity.ServiceData["ActivityID"]

        streamdata = self._requestWithAuth(lambda session: session.get("https://www.strava.com/api/v3/activities/" + str(activityID) + "/streams/time,altitude,heartrate,cadence,watts,temp,moving,latlng,distance,velocity_smooth"), svcRecord)
        if streamdata.status_code == 401:
            raise APIException("No authorization to download activity", block=True, user_exception=UserException(UserExceptionType.Authorization, intervention_required=True))

        try:
            streamdata = streamdata.json()
        except:
            raise APIException("Stream data returned is not JSON")

        if "message" in streamdata and streamdata["message"] == "Record Not Found":
            raise APIException("Could not find activity")

        ridedata = {}
        for stream in streamdata:
            ridedata[stream["type"]] = stream["data"]

        lap = Lap(stats=activity.Stats, startTime=activity.StartTime, endTime=activity.EndTime) # Strava doesn't support laps, but we need somewhere to put the waypoints.
        activity.Laps = [lap]
        lap.Waypoints = []

        hasHR = "heartrate" in ridedata and len(ridedata["heartrate"]) > 0
        hasCadence = "cadence" in ridedata and len(ridedata["cadence"]) > 0
        hasTemp = "temp" in ridedata and len(ridedata["temp"]) > 0
        hasPower = ("watts" in ridedata and len(ridedata["watts"]) > 0)
        hasAltitude = "altitude" in ridedata and len(ridedata["altitude"]) > 0
        hasDistance = "distance" in ridedata and len(ridedata["distance"]) > 0
        hasVelocity = "velocity_smooth" in ridedata and len(ridedata["velocity_smooth"]) > 0

        if "error" in ridedata:
            raise APIException("Strava error " + ridedata["error"])

        inPause = False

        waypointCt = len(ridedata["time"])
        for idx in range(0, waypointCt - 1):

            waypoint = Waypoint(activity.StartTime + timedelta(0, ridedata["time"][idx]))
            if "latlng" in ridedata:
                latlng = ridedata["latlng"][idx]
                waypoint.Location = Location(latlng[0], latlng[1], None)
                if waypoint.Location.Longitude == 0 and waypoint.Location.Latitude == 0:
                    waypoint.Location.Longitude = None
                    waypoint.Location.Latitude = None

            if hasAltitude:
                if not waypoint.Location:
                    waypoint.Location = Location(None, None, None)
                waypoint.Location.Altitude = float(ridedata["altitude"][idx])

            # When pausing, Strava sends this format:
            # idx = 100 ; time = 1000; moving = true
            # idx = 101 ; time = 1001; moving = true  => convert to Pause
            # idx = 102 ; time = 2001; moving = false => convert to Resume: (2001-1001) seconds pause
            # idx = 103 ; time = 2002; moving = true

            if idx == 0:
                waypoint.Type = WaypointType.Start
            elif idx == waypointCt - 2:
                waypoint.Type = WaypointType.End
            elif idx < waypointCt - 2 and ridedata["moving"][idx+1] and inPause:
                waypoint.Type = WaypointType.Resume
                inPause = False
            elif idx < waypointCt - 2 and not ridedata["moving"][idx+1] and not inPause:
                waypoint.Type = WaypointType.Pause
                inPause = True

            if hasHR:
                waypoint.HR = ridedata["heartrate"][idx]
            if hasCadence:
                waypoint.Cadence = ridedata["cadence"][idx]
            if hasTemp:
                waypoint.Temp = ridedata["temp"][idx]
            if hasPower:
                waypoint.Power = ridedata["watts"][idx]
            if hasVelocity:
                waypoint.Speed = ridedata["velocity_smooth"][idx]
            if hasDistance:
                waypoint.Distance = ridedata["distance"][idx]
            lap.Waypoints.append(waypoint)

        return activity

    def UploadActivity(self, serviceRecord, activity):
        logger.info("Activity tz " + str(activity.TZ) + " dt tz " + str(activity.StartTime.tzinfo) + " starttime " + str(activity.StartTime))

        if self.LastUpload is not None:
            while (datetime.now() - self.LastUpload).total_seconds() < 5:
                time.sleep(1)
                logger.debug("Inter-upload cooldown")
        source_svc = None
        if hasattr(activity, "ServiceDataCollection"):
            source_svc = str(list(activity.ServiceDataCollection.keys())[0])

        upload_id = None
        if activity.CountTotalWaypoints():
            req = {
                    "data_type": "fit",
                    "activity_name": activity.Name,
                    "description": activity.Notes, # Paul Mach said so.
                    "activity_type": self._activityTypeMappings[activity.Type],
                    "private": 1 if activity.Private else 0}

            if "fit" in activity.PrerenderedFormats:
                logger.debug("Using prerendered FIT")
                fitData = activity.PrerenderedFormats["fit"]
            else:
                # TODO: put the fit back into PrerenderedFormats once there's more RAM to go around and there's a possibility of it actually being used.
                fitData = FITIO.Dump(activity, drop_pauses=True)
            files = {"file":("tap-sync-" + activity.UID + "-" + str(os.getpid()) + ("-" + source_svc if source_svc else "") + ".fit", fitData)}

            response = self._requestWithAuth(lambda session: session.post("https://www.strava.com/api/v3/uploads", data=req, files=files), serviceRecord)
            if response.status_code != 201:
                if response.status_code == 401:
                    raise APIException("No authorization to upload activity " + activity.UID + " response " + response.text + " status " + str(response.status_code), block=True, user_exception=UserException(UserExceptionType.Authorization, intervention_required=True))
                if "duplicate of activity" in response.text:
                    logger.debug("Duplicate")
                    self.LastUpload = datetime.now()
                    return # Fine by me. The majority of these cases were caused by a dumb optimization that meant existing activities on services were never flagged as such if tapiriik didn't have to synchronize them elsewhere.
                raise APIException("Unable to upload activity " + activity.UID + " response " + response.text + " status " + str(response.status_code))

            upload_id = response.json()["id"]
            upload_poll_wait = 8 # The mode of processing times
            while not response.json()["activity_id"]:
                time.sleep(upload_poll_wait)
                response = self._requestWithAuth(lambda session: session.get("https://www.strava.com/api/v3/uploads/%s" % upload_id), serviceRecord)
                logger.debug("Waiting for upload - status %s id %s" % (response.json()["status"], response.json()["activity_id"]))
                if response.json()["error"]:
                    error = response.json()["error"]
                    if "duplicate of activity" in error:
                        self.LastUpload = datetime.now()
                        logger.debug("Duplicate")
                        return # I guess we're done here?
                    raise APIException("Strava failed while processing activity - last status %s" % response.text)
            upload_id = response.json()["activity_id"]
        else:
            localUploadTS = activity.StartTime.strftime("%Y-%m-%d %H:%M:%S")
            req = {
                    "name": activity.Name if activity.Name else activity.StartTime.strftime("%d/%m/%Y"), # This is required
                    "description": activity.Notes,
                    "type": self._activityTypeMappings[activity.Type],
                    "private": 1 if activity.Private else 0,
                    "start_date_local": localUploadTS,
                    "distance": activity.Stats.Distance.asUnits(ActivityStatisticUnit.Meters).Value,
                    "elapsed_time": round((activity.EndTime - activity.StartTime).total_seconds())
                }
            response = self._requestWithAuth(lambda session: session.post("https://www.strava.com/api/v3/activities", data=req), serviceRecord)
            # FFR this method returns the same dict as the activity listing, as REST services are wont to do.
            if response.status_code != 201:
                if response.status_code == 401:
                    raise APIException("No authorization to upload activity " + activity.UID + " response " + response.text + " status " + str(response.status_code), block=True, user_exception=UserException(UserExceptionType.Authorization, intervention_required=True))
                raise APIException("Unable to upload stationary activity " + activity.UID + " response " + response.text + " status " + str(response.status_code))
            upload_id = response.json()["id"]

        self.LastUpload = datetime.now()
        return upload_id

    def DeleteCachedData(self, serviceRecord):
        cachedb.strava_cache.remove({"Owner": serviceRecord.ExternalID})
        cachedb.strava_activity_cache.remove({"Owner": serviceRecord.ExternalID})

    def DeleteActivity(self, serviceRecord, uploadId):
        del_res = self._requestWithAuth(lambda session: session.delete("https://www.strava.com/api/v3/activities/%d" % uploadId), serviceRecord)
        del_res.raise_for_status()
