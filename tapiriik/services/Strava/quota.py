"""Strava's fixed UTC quota windows and HTTP Retry-After handling."""

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import math


class StravaQuotaDeferred(Exception):
    def __init__(self, retry_at):
        self.retry_at = retry_at
        super().__init__("Strava quota exhausted until {} UTC".format(retry_at))


def retry_time(headers, status, now):
    quarter = now.replace(second=0, microsecond=0, minute=(now.minute // 15) * 15)
    quarter += timedelta(minutes=15)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    deadlines = []
    has_daily_usage = False
    for prefix in ("X-ReadRateLimit-", "X-RateLimit-"):
        try:
            short_limit, daily_limit = map(int, headers[prefix + "Limit"].split(","))
            short_usage, daily_usage = map(int, headers[prefix + "Usage"].split(","))
        except (KeyError, ValueError):
            continue
        has_daily_usage = has_daily_usage or prefix == "X-ReadRateLimit-"
        if daily_usage >= daily_limit:
            deadlines.append(midnight)
        if short_usage >= short_limit:
            deadlines.append(quarter)
    if status == 429:
        hint = headers.get("Retry-After")
        if hint:
            try:
                deadline = now + timedelta(seconds=max(0, int(hint)))
            except ValueError:
                try:
                    deadline = parsedate_to_datetime(hint).astimezone(timezone.utc).replace(tzinfo=None)
                except (TypeError, ValueError, OverflowError):
                    deadline = None
            if deadline is not None:
                deadlines.append(deadline)
        if not deadlines:
            # With no usable provider guidance, distinguish known daily headroom
            # from a limit whose scope cannot be determined.
            deadlines.append(quarter if has_daily_usage else midnight)
    return max(deadlines) + timedelta(seconds=2) if deadlines else None


class StravaQuota:
    def __init__(self, redis, client_id):
        self.redis = redis
        self.key = "strava:local-archive:quota:{}".format(client_id)

    def check(self, now):
        if self.redis is None:
            raise RuntimeError("The local archive requires Redis for Strava quota tracking")
        ttl = self.redis.ttl(self.key)
        if ttl is not None and ttl >= 0:
            raise StravaQuotaDeferred(now + timedelta(seconds=ttl + 1))

    def observe(self, response, now):
        deadline = retry_time(response.headers, response.status_code, now)
        if deadline is None:
            return
        seconds = math.ceil((deadline - now).total_seconds())
        self.redis.set(self.key, "1", ex=seconds)
        if response.status_code == 429:
            raise StravaQuotaDeferred(deadline)
