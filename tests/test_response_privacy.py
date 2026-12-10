import logging
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from app.response_privacy import BillingResponsePrivacy, RedactAccessQuery


def test_billing_errors_and_redirects_are_not_cached():
    app = FastAPI()
    app.add_middleware(BillingResponsePrivacy)

    @app.get('/work-billing')
    def denied():
        raise HTTPException(401, 'Sign in')

    @app.get('/work-billing/quickbooks/callback')
    def callback():
        return RedirectResponse('/dashboard/timesheets', status_code=303)

    client = TestClient(app)
    for url, status in [('/work-billing', 401), ('/work-billing/quickbooks/callback?code=secret', 303)]:
        response = client.get(url, follow_redirects=False)
        assert response.status_code == status
        assert response.headers['cache-control'] == 'no-store, no-cache'
        assert response.headers['referrer-policy'] == 'no-referrer'


def test_access_log_keeps_route_and_status_but_removes_oauth_values():
    record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0,
        '%s - "%s %s HTTP/%s" %d',
        ('client', 'GET', '/work-billing/quickbooks/callback?code=private-code&state=private-state', '1.1', 303), None)
    assert RedactAccessQuery().filter(record)
    result = record.getMessage()
    assert '/work-billing/quickbooks/callback' in result and '303' in result
    assert 'private-code' not in result and 'private-state' not in result
