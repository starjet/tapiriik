from django.shortcuts import redirect, render
from django.http import HttpResponse
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
from tapiriik.services import Service
from tapiriik.auth import User
from tapiriik.settings import LOCAL_ARCHIVE_ROOT, LOCAL_ARCHIVE_STRAVA_ATHLETE_ID
from tapiriik.services.api import APIException
import json


def authredirect(req, service, level=None):
    svc = Service.FromID(service)
    return redirect(svc.GenerateUserAuthorizationURL(req.session, level))


def authreturn(req, service, level=None):
    if ("error" in req.GET or "not_approved" in req.GET):
        success = False
    else:
        svc = Service.FromID(service)
        try:
            uid, authData = svc.RetrieveAuthorizationToken(req, level)
            if LOCAL_ARCHIVE_ROOT and str(uid) != str(LOCAL_ARCHIVE_STRAVA_ATHLETE_ID):
                raise APIException("This installation is configured for a different Strava athlete.")
        except Exception as e:
            return render(req, "oauth-failure.html", {
                "service": svc,
                "error": str(e)
            })
        serviceRecord = Service.EnsureServiceRecordWithAuth(svc, uid, authData)

        # auth by this service connection
        existingUser = User.AuthByService(serviceRecord)
        # only log us in as this different user in the case that we don't already have an account
        if req.user is None and existingUser is not None:
            User.Login(existingUser, req)
        else:
            User.Ensure(req)
        # link service to user account, possible merge happens behind the scenes (but doesn't effect active user)
        User.ConnectService(req.user, serviceRecord)
        if LOCAL_ARCHIVE_ROOT and svc.ID == "strava":
            from tapiriik.sync import Sync
            had_archive = User.IsServiceConnected(req.user, "localarchive")
            archive = Service.EnsureServiceRecordWithAuth(Service.FromID("localarchive"), uid, {})
            User.ConnectService(req.user, archive)
            if not had_archive:
                Sync.ScheduleImmediateSync(req.user, exhaustive=True)
        success = True

    return render(req, "oauth-return.html", {"success": 1 if success else 0})

