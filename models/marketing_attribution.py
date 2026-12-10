"""Campaign codes on anonymous committed registration events, never user identifiers."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, delete
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel, Field, Session, select

from models.registration_metrics import utc_now

CHANNELS = frozenset({"linkedin", "facebook", "instagram"})
EMAIL_CAMPAIGNS = frozenset(('cp-contractor-introduction-v1', 'cp-business-introduction-v1'))


class RegistrationAttribution(SQLModel, table=True):
    # This references an anonymous registration event, not an account.
    event_id: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=utc_now, index=True, nullable=False)
    channel: str = Field(default="unknown", nullable=False)
    role: str = Field(nullable=False)


class AttributionCoverage(SQLModel, table=True):
    id: int = Field(default=1, primary_key=True)
    started_at: datetime = Field(default_factory=utc_now, nullable=False)


def ensure_attribution_coverage(engine):
    with Session(engine) as session:
        if session.get(AttributionCoverage, 1) is None:
            session.add(AttributionCoverage())
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                if session.get(AttributionCoverage, 1) is None:
                    raise


def campaign_channel(payload):
    code = getattr(payload, "marketing_campaign", None)
    return code if getattr(payload, "marketing_consent", False) is True and isinstance(code, str) and code in CHANNELS | EMAIL_CAMPAIGNS else "unknown"


def attribution_summary(session, start, end, daily):
    coverage = session.get(AttributionCoverage, 1)
    if coverage is None:
        return {"status": "unavailable", "goal": "New Contract Pros accounts"}
    # The reporting session owns no pending account changes. Expire only campaign records.
    session.exec(delete(RegistrationAttribution).where(RegistrationAttribution.created_at < end-timedelta(days=90)))
    session.commit()
    rows = []
    email_rows = []
    uk = ZoneInfo("Europe/London")
    for day in daily:
        a = datetime.fromisoformat(day["date"]).replace(tzinfo=uk)
        b = a + timedelta(days=1)
        low = max(start, coverage.started_at, a.astimezone(timezone.utc).replace(tzinfo=None))
        high = min(end, b.astimezone(timezone.utc).replace(tzinfo=None))
        if low >= high:
            continue
        result = session.exec(select(RegistrationAttribution.channel, func.count()).where(
            RegistrationAttribution.created_at >= low,
            RegistrationAttribution.created_at < high).group_by(RegistrationAttribution.channel)).all()
        for channel, count in result:
            if channel in EMAIL_CAMPAIGNS:
                email_rows.append({"date": day["date"], "campaign": channel, "count": count})
            rows.append({"date": day["date"], "channel": channel if channel in CHANNELS else "unknown", "count": count})
    combined = {}
    for row in rows:
        key = (row["date"], row["channel"])
        combined[key] = combined.get(key, 0) + row["count"]
    rows = [{"date": day, "channel": channel, "count": count} for (day, channel), count in combined.items()]
    return {"status": "ready", "goal": "New Contract Pros accounts",
            "coverage_started_at": coverage.started_at.isoformat()+"Z", "rows": rows,
            "email_campaigns": {"status": "ready", "rows": email_rows, "campaigns": sorted(EMAIL_CAMPAIGNS), "model": "Allowlisted visitor-reported campaign at signup with explicit analytics consent", "goal": "Completed new accounts", "notice": "Anonymous campaign-linked account creations, including test and unverified accounts. Not unique email recipients, placements, revenue or proof of causation. No historical backfill."},
            "campaign": "cp_launch_01", "content": "video_01", "medium": "organic_social",
            "model": "First recognised launch campaign with analytics consent, within 30 days",
            "notice": "Committed new professional, company and agency accounts, including unverified and test accounts. "
                      "Not verified professionals, bookings, revenue or paying customers. Campaign codes are visitor-supplied attribution, "
                      "not proof of advertising causation. No historical attribution is inferred. Campaign records expire after 90 days when reports refresh."}
