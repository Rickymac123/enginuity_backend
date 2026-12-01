from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi_users import exceptions
from pydantic import ValidationError
from sqlmodel import select

from tests.test_registration_metrics import context, payload
from auth.registration import create_account
from auth.schemas import UserCreate
from auth.models import User
from models.registration_metrics import RegistrationEvent
from models.marketing_attribution import (
    RegistrationAttribution, AttributionCoverage, ensure_attribution_coverage,
    campaign_channel, attribution_summary,
)


def test_events_share_registration_transaction_and_are_anonymous(context):
    engine, s = context
    ensure_attribution_coverage(engine)
    data = payload();data.marketing_campaign="linkedin";data.marketing_consent=True
    create_account(s, data, "synthetic")
    s.rollback()
    assert s.exec(select(User)).all() == []
    assert s.exec(select(RegistrationAttribution)).all() == []
    create_account(s, data, "synthetic");s.commit()
    event = s.exec(select(RegistrationAttribution)).one()
    assert event.channel == "linkedin" and event.role == "professional"
    assert set(event.model_dump()) == {"event_id", "created_at", "channel", "role"}
    assert s.get(RegistrationEvent,event.event_id) is not None
    with pytest.raises(exceptions.UserAlreadyExists):
        create_account(s,data,"synthetic")
    s.rollback()
    assert len(s.exec(select(RegistrationAttribution)).all()) == 1


def test_old_clients_unknown_source_and_each_account_type(context):
    _, s = context
    for role in ["professional", "company", "agency"]:
        data = payload(role+"@example.com");data.role=role
        create_account(s,data,"synthetic")
    s.commit()
    rows=s.exec(select(RegistrationAttribution)).all()
    assert {r.role for r in rows} == {"professional","company","agency"}
    assert all(r.channel=="unknown" for r in rows)
    for consent in [False,None,"true",1]:
        assert campaign_channel(SimpleNamespace(marketing_campaign="linkedin",marketing_consent=consent))=="unknown"
    for code in ["arbitrary@email.example",{},None,"LINKEDIN"]:
        assert campaign_channel(SimpleNamespace(marketing_campaign=code,marketing_consent=True))=="unknown"


def test_coverage_and_retention_do_not_invent_old_attribution(context):
    engine,s=context
    s.add(User(email="old@example.com",hashed_password="synthetic"));s.commit()
    ensure_attribution_coverage(engine)
    started=s.get(AttributionCoverage,1).started_at
    ensure_attribution_coverage(engine);s.expire_all()
    assert s.get(AttributionCoverage,1).started_at==started
    assert s.exec(select(RegistrationAttribution)).all()==[]
    coverage=s.get(AttributionCoverage,1);coverage.started_at=datetime(2026,6,1);s.add(coverage)
    for key,dt,channel in [("before",datetime(2026,7,6,22,59),"facebook"),
                            ("start",datetime(2026,7,6,23),"linkedin"),
                            ("mid",datetime(2026,7,7,10),"unknown"),
                            ("end",datetime(2026,7,7,12),"instagram"),
                            ("expired",datetime(2020,1,1),"facebook")]:
        s.add(RegistrationAttribution(event_id=key,created_at=dt,channel=channel,role="professional"))
    s.commit()
    result=attribution_summary(s,datetime(2026,7,6,23),datetime(2026,7,7,12),[{"date":"2026-07-07"}])
    assert {(r["channel"],r["count"]) for r in result["rows"]}=={("linkedin",1),("unknown",1)}
    assert s.get(RegistrationAttribution,"expired") is None
    assert "old@example.com" not in str(result) and "event_id" not in str(result)


def test_schema_does_not_accept_truthy_consent_strings():
    valid=dict(email="test@example.com",password="test-password-long",role="company",
               first_name="Test",last_name="User",phone="000",address_line1="Test",address_line2="",
               city="Test",postcode="TEST",country="UK")
    assert UserCreate(**valid).marketing_consent is False
    assert UserCreate(**valid,marketing_consent=True,marketing_campaign="linkedin").marketing_consent is True
    with pytest.raises(ValidationError):UserCreate(**valid,marketing_consent="true")
    with pytest.raises(ValidationError):UserCreate(**valid,marketing_campaign="personal@example.com")
