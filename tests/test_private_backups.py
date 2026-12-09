import io
import json
from datetime import datetime, timezone
from unittest.mock import Mock
import pytest
from botocore.exceptions import ClientError
from app.private_backups import snapshot
from scripts import review_reminder_cron as cron

NOW = datetime(2026, 12, 9, tzinfo=timezone.utc)

class Storage:
    def __init__(self):
        self.data = {('source', 'cv.pdf'): b'private document'}
        self.corrupt = False
    def head_object(self, Bucket, Key):
        if (Bucket, Key) not in self.data:
            raise ClientError({'Error': {'Code': '404'}}, 'HeadObject')
        return {}
    def get_paginator(self, name):
        return self
    def paginate(self, Bucket):
        yield {'Contents': [{'Key': k, 'Size': len(v), 'ETag': 'unchanged'} for (b,k),v in self.data.items() if b == Bucket]}
    def get_object(self, Bucket, Key, **kwargs):
        return {'Body': io.BytesIO(self.data[Bucket,Key]), 'ContentType': 'application/pdf'}
    def copy_object(self, Bucket, Key, CopySource, **kwargs):
        assert kwargs['CopySourceIfMatch'] == 'unchanged'
        self.data[Bucket,Key] = b'corrupt' if self.corrupt else self.data[CopySource['Bucket'],CopySource['Key']]
    def put_object(self, Bucket, Key, Body, **kwargs):
        self.data[Bucket,Key] = Body


def test_verified_backup_is_idempotent_and_preserves_source():
    storage=Storage()
    assert snapshot(storage,'source','backup',NOW)['objects']==1
    marker=json.loads(storage.data['backup','daily/2026-12-09.json'])
    assert marker['objects'][0]['content_type']=='application/pdf'
    assert storage.data['source','cv.pdf']==b'private document'
    before=dict(storage.data)
    assert snapshot(storage,'source','backup',NOW)['status']=='already_verified'
    assert storage.data==before


def test_corrupt_copy_never_marks_day_complete():
    storage=Storage(); storage.corrupt=True
    with pytest.raises(RuntimeError): snapshot(storage,'source','backup',NOW)
    assert ('backup','daily/2026-12-09.json') not in storage.data
    assert storage.data['source','cv.pdf']==b'private document'


def test_no_same_bucket():
    with pytest.raises(ValueError): snapshot(Storage(),'source','source',NOW)


def test_access_denied_is_not_mistaken_for_missing_backup():
    storage=Storage()
    storage.head_object=Mock(side_effect=ClientError({'Error':{'Code':'AccessDenied'}},'HeadObject'))
    with pytest.raises(ClientError): snapshot(storage,'source','backup',NOW)
    assert len(storage.data)==1


def test_controlled_alert_test_makes_no_network_calls(monkeypatch):
    monkeypatch.setattr(cron.sys,'argv',['cron','--alert-test'])
    post=Mock(); get=Mock()
    monkeypatch.setattr(cron.requests,'post',post); monkeypatch.setattr(cron.requests,'get',get)
    assert cron.main()==1
    post.assert_not_called(); get.assert_not_called()


@pytest.mark.parametrize('status,expected',[('verified',0),('already_verified',0),('disabled',1)])
def test_cron_backup_outcome(monkeypatch,status,expected):
    monkeypatch.setattr(cron.sys,'argv',['cron'])
    monkeypatch.setenv('CRON_TARGET_URL','https://backend.example/internal/jobs/review-reminders')
    monkeypatch.setenv('REMINDER_JOB_SECRET','test-only')
    def reply(data):
        r=Mock(); r.json.return_value=data; return r
    post=Mock(side_effect=[reply({'failed':0}),reply({'status':status})])
    monkeypatch.setattr(cron.requests,'post',post)
    monkeypatch.setattr(cron.requests,'get',Mock(return_value=reply({'ok':True})))
    assert cron.main()==expected
    assert post.call_args_list[1].args[0]=='https://backend.example/internal/jobs/private-backup'


def test_backup_endpoint_rejects_wrong_secret(monkeypatch):
    from app.routers import reviews
    from fastapi import HTTPException
    monkeypatch.setattr(reviews,'REMINDER_JOB_SECRET','expected-test-secret')
    session=Mock()
    with pytest.raises(HTTPException) as exc:
        reviews.private_document_backup(session=session,x_job_secret='wrong')
    assert exc.value.status_code==401
    session.connection.assert_not_called()


def test_backup_lock_released_on_failure(monkeypatch):
    from app import private_backups as backups
    monkeypatch.setenv('R2_BACKUP_BUCKET','backup')
    monkeypatch.setenv('R2_PRIVATE_BUCKET_NAME','source')
    connection=Mock(); connection.execute.return_value.scalar.return_value=True
    session=Mock(); session.connection.return_value=connection
    monkeypatch.setattr(backups,'r2_client',Mock(return_value=Storage()))
    monkeypatch.setattr(backups,'snapshot',Mock(side_effect=RuntimeError('failed')))
    with pytest.raises(RuntimeError): backups.run_daily_backup(session)
    assert 'pg_advisory_unlock' in str(connection.execute.call_args.args[0])
