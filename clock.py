from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def utcnow():
    """Return a naive UTC datetime for compatibility with existing DB columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utcdate():
    return utcnow().date()


def bakery_local_datetime(value=None):
    moment = value or utcnow()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(ZoneInfo("Asia/Kolkata"))
