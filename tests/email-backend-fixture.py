"""Disposable loopback app: real registration/report routes; capture test verification mail."""
import os
import pytest
from tests.test_email_signup_http import email_app_context
from app.routers.marketing_metrics import router
from app.db import get_session
from models.registration_metrics import ensure_registration_coverage
from models.marketing_attribution import ensure_attribution_coverage
from sqlmodel import select, Session
from auth.models import User
import uvicorn
patch=pytest.MonkeyPatch()
context=email_app_context.__wrapped__(patch)
client,session,tokens=next(context)
app=client.app
ensure_registration_coverage(session.get_bind())
ensure_attribution_coverage(session.get_bind())
app.include_router(router)
def db(): yield session
app.dependency_overrides[get_session]=db
@app.get('/__test/account')
def test_account(email: str):
    with Session(session.get_bind()) as fresh:
        user=fresh.exec(select(User).where(User.email==email)).one()
        return {'email':user.email,'role':user.role}
@app.get('/__test/mail')
def test_mail(): return {'messages':[{'email':email,'token':token} for email,token in tokens]}
try: uvicorn.run(app,host='127.0.0.1',port=38888,log_level='warning')
finally:
    context.close()
    patch.undo()
