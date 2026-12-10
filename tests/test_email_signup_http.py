import asyncio
import secrets
from urllib.parse import urlparse, parse_qs

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine, select

from auth.models import User
from auth.schemas import UserRead, UserCreate
from auth.users import fastapi_users, get_user_manager, UserManager, auth_backend
from fastapi_users_db_sqlmodel import SQLModelUserDatabase
from models.talent import Talent
from models.social_auth import SocialFlow, SocialIdentity
from app.routers import social_auth as social
from tests.test_launch_boundaries import registration


@pytest.fixture
def email_app_context(monkeypatch):
    monkeypatch.setenv('FRONTEND_BASE_URL', 'https://www.contractpros.co.uk')
    monkeypatch.setenv('SECRET', 'test-only-' + 'x' * 40)
    for provider in ['GOOGLE', 'FACEBOOK', 'APPLE']:
        monkeypatch.setenv(provider + '_CLIENT_ID', provider.lower() + '-client')
    monkeypatch.setenv('GOOGLE_CLIENT_SECRET', 'test-secret')
    monkeypatch.setenv('FACEBOOK_CLIENT_SECRET', 'test-secret')
    monkeypatch.setenv('FACEBOOK_API_VERSION', 'v23.0')
    monkeypatch.setenv('APPLE_TEAM_ID', 'test-team')
    monkeypatch.setenv('APPLE_KEY_ID', 'test-key')
    monkeypatch.setenv('APPLE_PRIVATE_KEY', 'test-key')
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        manager = UserManager(SQLModelUserDatabase(session, User))
        tokens = []
        async def capture(self, user, token, request=None):
            tokens.append((user.email, token))
        monkeypatch.setattr(UserManager, 'on_after_request_verify', capture)
        app = FastAPI()
        app.include_router(fastapi_users.get_register_router(UserRead, UserCreate), prefix='/auth')
        app.include_router(fastapi_users.get_verify_router(UserRead), prefix='/auth')
        app.include_router(fastapi_users.get_auth_router(auth_backend), prefix='/auth/jwt')
        app.include_router(social.router)
        def db(): yield session
        async def users(): yield manager
        app.dependency_overrides[social.get_session] = db
        app.dependency_overrides[get_user_manager] = users
        yield TestClient(app), session, tokens
    engine.dispose()



from models.marketing_attribution import RegistrationAttribution, ensure_attribution_coverage

@pytest.mark.parametrize('code', ['cp-contractor-introduction-v1','cp-business-introduction-v1'])
def test_email_signup_http_and_protected_report(email_app_context, monkeypatch, code):
    from app.routers.marketing_metrics import router, get_session
    from models.registration_metrics import ensure_registration_coverage
    client, session, tokens = email_app_context
    engine=session.get_bind();ensure_registration_coverage(engine);ensure_attribution_coverage(engine)
    client.app.include_router(router);client.app.dependency_overrides[get_session]=lambda:session
    data=registration('company');data.update(marketing_consent=True,marketing_campaign=code)
    result=client.post('/auth/register',json=data);assert result.status_code==201,result.text
    assert session.exec(select(RegistrationAttribution)).one().channel==code
    assert client.post('/auth/register',json=data).status_code==400
    assert len(session.exec(select(RegistrationAttribution)).all())==1
    invalid={**data,'email':'bad-consent@example.com','marketing_consent':'true'}
    assert client.post('/auth/register',json=invalid).status_code==422
    token='synthetic-report-token-'+'a'*40;monkeypatch.setenv('MIA_SIGNUP_METRICS_TOKEN',token)
    report=client.get('/internal/marketing/signups?period=today',headers={'Authorization':'Bearer '+token})
    assert report.status_code==200,report.text
    assert sum(row['count'] for row in report.json()['conversions']['email_campaigns']['rows'] if row['campaign']==code)==1
def begin(client, provider):
    response = client.post(f'/auth/social/{provider}/start', json={})
    assert response.status_code == 200
    result = response.json()
    state = parse_qs(urlparse(result['authorization_url']).query)['state'][0]
    return dict(state=state, browser_token=result['browser_token'], code='test-provider-code')


@pytest.mark.parametrize('provider',['google','apple','facebook'])
@pytest.mark.parametrize('code',['cp-contractor-introduction-v1','cp-business-introduction-v1'])
def test_email_social_new_then_existing_account(email_app_context, monkeypatch, provider, code):
    client, session, tokens = email_app_context
    async def identity(*args): return 'provider-subject', 'social@example.com', provider != 'facebook'
    monkeypatch.setattr(social, 'provider_identity', identity)
    body = begin(client, provider)
    response = client.post(f'/auth/social/{provider}/exchange', json=body)
    assert response.status_code == 200, response.text
    ticket = response.json()['ticket']
    assert client.post(f'/auth/social/{provider}/exchange', json=body).status_code == 400
    credentials = {'token': ticket, 'browser_token': body['browser_token']}
    assert client.post('/auth/social/pending', json=credentials).json()['email'] == 'social@example.com'
    response = client.post('/auth/social/complete', json={**credentials, 'profile': {**registration('professional'), 'marketing_campaign':code, 'marketing_consent':True}})
    assert response.status_code == 200, response.text
    assert session.exec(select(User)).one().email == 'social@example.com'
    assert session.exec(select(Talent)).one().profession_category == 'other'
    assert len(session.exec(select(SocialIdentity)).all()) == 1
    assert client.post('/auth/social/complete', json={**credentials, 'profile': {**registration('professional'), 'marketing_campaign':code, 'marketing_consent':True}}).status_code == 400
    if provider == 'facebook':
        assert response.json()['status'] == 'verification_required'
        assert 'cookie' not in response.json()
        assert client.post('/auth/verify', json={'token': tokens[0][1]}).status_code == 200
    else:
        assert response.json()['status'] == 'signed_in'
    response = client.post(f'/auth/social/{provider}/exchange', json=begin(client, provider))
    assert response.json()['status'] == 'signed_in'
    assert response.json()['cookie'].startswith('enginuity_auth=')
    assert len(session.exec(select(User)).all()) == 1


    assert session.exec(select(RegistrationAttribution)).one().channel == code
