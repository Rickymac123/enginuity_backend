"""Disposable PostgreSQL rehearsal for migration and timesheet races."""
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import date, time
import pytest
from fastapi import FastAPI, Request, Depends
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlmodel import SQLModel, Session, create_engine, select
from auth.models import User
from auth.deps import current_user
from app.db import get_session
from app.routers.work_billing import router
from models.booking import Booking
from models.talent import Talent
from models.work_billing import BookingRate, WorkTimesheet, WorkInvoice, WorkAudit
from scripts.prepare_launch import migrate

pytestmark = pytest.mark.skipif(os.getenv('CONTRACTPROS_POSTGRES_TESTS') != '1', reason='Disposable PostgreSQL not configured')

@pytest.fixture
def pg_work(monkeypatch):
    url = os.environ['TEST_POSTGRES_URL']
    assert make_url(url).host in {'localhost', '127.0.0.1', 'postgres'}
    monkeypatch.setenv('WORK_INVOICING_ENABLED', 'false')
    schema = 'test_work_' + uuid.uuid4().hex
    admin = create_engine(url)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    engine = create_engine(url, connect_args={'options': f'-csearch_path={schema}'})
    try:
        # Rehearse an additive upgrade from an existing schema, twice.
        new_tables = {'workbillingsettings', 'bookingrate', 'workaudit', 'worktimesheet', 'workinvoice', 'quickbooksclient', 'quickbooksconnection', 'quickbooksflow', 'contractorinvoice', 'quickbookscustomersync', 'contractorbill', 'contractorbillattachment'}
        SQLModel.metadata.create_all(engine, tables=[t for t in SQLModel.metadata.sorted_tables if t.name not in new_tables])
        migrate(engine)
        migrate(engine)
        with Session(engine) as s:
            s.add_all([User(id=i,email=f'{i}@example.test',hashed_password='unused',role=role,is_active=True,is_verified=True) for i,role in [(1,'professional'),(2,'company')]])
            s.commit()
            s.add(Talent(id=1,user_id=1,first_name='Test',last_name='Person',profession='Engineer',profession_category='engineering',location='UK'))
            s.commit()
            s.add(Booking(id=1,booking_request_id=1,company_id=2,talent_id=1,start_date=date(2026,1,1),end_date=date(2026,1,31),start_time=time(8),end_time=time(17),site_name='Test',site_address='UK',contact_name='Test',contact_phone='0',client_payment_due_days=7))
            s.commit()
            s.add(BookingRate(booking_id=1,contractor_pence=4000,markup_bps=2000,recorded_by=2))
            s.commit()
        app = FastAPI()
        app.include_router(router)
        def db():
            with Session(engine) as s: yield s
        def who(request: Request,s: Session=Depends(get_session)):
            return s.get(User,int(request.headers['x-test-user']))
        app.dependency_overrides[get_session] = db
        app.dependency_overrides[current_user] = who
        yield app, engine
    finally:
        engine.dispose()
        with admin.begin() as c: c.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        admin.dispose()

def submit_body():
    return {'week_start':'2026-01-05','expected_revision':0,'entries':[{'start':'2026-01-05T08:00','end':'2026-01-05T17:00','break_minutes':60}]}

def race(app, calls):
    barrier = Barrier(len(calls))
    def run(call):
        path, body, user = call
        with TestClient(app) as c:
            barrier.wait(timeout=10)
            return c.post(path,json=body,headers={'x-test-user':str(user)}).status_code
    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return sorted(pool.map(run,calls))

def test_duplicate_submission_is_serialised(pg_work):
    app,engine = pg_work
    call = ('/work-billing/bookings/1/timesheets',submit_body(),1)
    assert race(app,[call,call]) == [200,409]
    with Session(engine) as s: assert len(s.exec(select(WorkTimesheet)).all()) == 1

@pytest.mark.parametrize('second_action',['approve','return'])
def test_approval_races_do_not_duplicate_or_overwrite(pg_work,second_action):
    app,engine = pg_work
    with TestClient(app) as c:
        result=c.post('/work-billing/bookings/1/timesheets',json=submit_body(),headers={'x-test-user':'1'})
        assert result.status_code == 200
        sid=result.json()['id']
    base=f'/work-billing/timesheets/{sid}'
    outcomes=race(app,[(base+'/approve',{'expected_revision':1},2),(base+'/'+second_action,{'expected_revision':1,'reason':'Check break'},2)])
    assert outcomes == ([200,200] if second_action=='approve' else [200,409])
    with Session(engine) as s:
        row=s.get(WorkTimesheet,sid)
        assert row.revision == 2
        assert not s.exec(select(WorkInvoice)).all()
        actions=s.exec(select(WorkAudit).where(WorkAudit.entity=='timesheet',WorkAudit.entity_id==sid,WorkAudit.action.in_(['approved','returned']))).all()
        assert len(actions)==1

def test_disconnect_waits_for_inflight_oauth_callback(pg_work,monkeypatch):
    from threading import Event
    from datetime import datetime,timedelta
    import hashlib
    from cryptography.fernet import Fernet
    from app.routers import quickbooks_connect as q
    from models.work_billing import QuickBooksFlow,QuickBooksConnection
    app,engine=pg_work
    for k,v in {'QBO_CLIENT_ID':'test','QBO_CLIENT_SECRET':'test','QBO_REDIRECT_URI':'http://localhost/callback','QBO_REALM_ID':'test-realm','QBO_TOKEN_ENCRYPTION_KEY':Fernet.generate_key().decode()}.items():monkeypatch.setenv(k,v)
    entered=Event();release=Event();disconnect_started=Event();calls=[]
    with Session(engine) as s:
        s.add(QuickBooksFlow(state_hash=hashlib.sha256(b'test-state').hexdigest(),admin_id=2,expires_at=datetime.utcnow()+timedelta(minutes=5)));s.commit()
    class Response:
        is_success=True;status_code=200
        def json(self):return {'access_token':'test-access','refresh_token':'test-refresh','expires_in':3600}
    def provider(url,**kwargs):
        calls.append(url)
        if url.endswith('/bearer'):
            entered.set();assert release.wait(10)
        return Response()
    monkeypatch.setattr(q.httpx,'post',provider)
    def connect():
        with Session(engine) as s:return q.callback('test-state',code='test-code',realmId='test-realm',admin=s.get(User,2),session=s)
    def disconnect():
        with Session(engine) as s:
            admin=s.get(User,2);disconnect_started.set()
            return q.disconnect(admin=admin,session=s)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(connect);assert entered.wait(10)
        second=pool.submit(disconnect);assert disconnect_started.wait(10)
        assert not second.done()
        release.set();assert first.result(timeout=10).status_code==303
        assert second.result(timeout=10)['connected'] is False
    with Session(engine) as s:assert s.get(QuickBooksConnection,1) is None
    assert len(calls)==2 and calls[-1].endswith('/revoke')


def test_duplicate_contractor_invoice_upload_is_serialised(pg_work,monkeypatch):
    from app.routers import work_billing as w
    from models.work_billing import ContractorInvoice
    app,engine=pg_work
    class Storage:
        def put_object(self,**kwargs):pass
        def delete_object(self,**kwargs):pass
    monkeypatch.setattr(w,'r2_client',Storage)
    monkeypatch.setattr(w,'private_bucket_name',lambda:'test-private')
    with TestClient(app) as c:
        sid=c.post('/work-billing/bookings/1/timesheets',json=submit_body(),headers={'x-test-user':'1'}).json()['id']
        assert c.post(f'/work-billing/timesheets/{sid}/approve',json={'expected_revision':1},headers={'x-test-user':'2'}).status_code==200
    barrier=Barrier(2)
    def send(_):
        with TestClient(app) as c:
            barrier.wait(timeout=10)
            return c.post(f'/work-billing/timesheets/{sid}/contractor-invoices',headers={'x-test-user':'1'},data={'invoice_number':'RACE-001','issue_date':'2026-01-12'},files={'file':('invoice.pdf',b'%PDF-1.7\n%%EOF','application/pdf')}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:assert sorted(pool.map(send,range(2)))==[200,409]
    with Session(engine) as s:
        assert len(s.exec(select(ContractorInvoice)).all())==1
        assert not s.exec(select(WorkInvoice)).all()


@pytest.mark.parametrize('two_accounts',[False,True])
def test_customer_transfer_concurrency_does_not_duplicate(pg_work,monkeypatch,two_accounts):
    from app import quickbooks_customers as q
    from models.company import Company
    from models.work_billing import QuickBooksConnection, QuickBooksCustomerSync, QuickBooksClient
    from datetime import datetime, timedelta
    app,engine=pg_work
    monkeypatch.setenv('QBO_REALM_ID','test');monkeypatch.setenv('QBO_ENVIRONMENT','sandbox')
    with Session(engine) as s:
        u=s.get(User,2);u.address_line1='1 Test Road';u.city='Cardiff';u.postcode='CF10 1AA';u.country='GB';s.add(u)
        s.add(Company(owner_id=2,name='Concurrent Test Ltd',postcode='CF10 1AA'))
        s.add(QuickBooksConnection(id=1,realm_id='test',encrypted_access_token='test',encrypted_refresh_token='test',expires_at=datetime.utcnow()+timedelta(hours=1)))
        s.add(QuickBooksCustomerSync(company_id=2,booking_id=1));s.commit()
        if two_accounts:
            s.add(User(id=3,email=u.email,hashed_password='unused',role='company',is_active=True,is_verified=True,address_line1=u.address_line1,city=u.city,postcode=u.postcode,country='GB'));s.commit()
            s.add(Company(owner_id=3,name='Concurrent Test Ltd',postcode='CF10 1AA'))
            s.add(Booking(id=2,booking_request_id=2,company_id=3,talent_id=1,start_date=date(2026,2,1),end_date=date(2026,2,2),start_time=time(8),end_time=time(17),site_name='Test',site_address='UK',contact_name='Test',contact_phone='0'));s.commit()
            s.add(BookingRate(booking_id=2,contractor_pence=4000,markup_bps=2000,recorded_by=2));s.add(QuickBooksCustomerSync(company_id=3,booking_id=2));s.commit()
    customers=[];writes=[]
    class Fake:
        def __init__(self,s):pass
        def token(self):return 'test','test'
        def request(self,method,path,payload=None,params=None):
            if method=='GET':return {'QueryResponse':{'Customer':customers.copy()}}
            assert path=='customer';writes.append(payload)
            customer={**payload,'Id':'10','Active':True};customers.append(customer);return {'Customer':customer}
    monkeypatch.setattr(q,'QBO',Fake)
    barrier=Barrier(2)
    def run(_):
        with Session(engine) as s:
            barrier.wait(timeout=10);q.process_customer_sync(s)
    with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(run,range(2)))
    with Session(engine) as s:
        assert len(writes)==1
        assert s.get(QuickBooksClient,2).customer_id=='10'
        assert s.get(QuickBooksCustomerSync,2).status=='linked'
        if two_accounts:assert s.get(QuickBooksCustomerSync,3).status=='review' and not s.get(QuickBooksClient,3)


def test_supplier_bill_concurrent_workers_create_once(pg_work,monkeypatch):
    import json
    from datetime import datetime,timedelta
    from app import quickbooks_bills as q
    from models.work_billing import ContractorInvoice,ContractorBill,QuickBooksConnection
    app,engine=pg_work
    monkeypatch.setenv('CONTRACTOR_BILLS_ENABLED','true');monkeypatch.setenv('QBO_REALM_ID','test')
    with TestClient(app) as c:
        sid=c.post('/work-billing/bookings/1/timesheets',json=submit_body(),headers={'x-test-user':'1'}).json()['id']
        assert c.post(f'/work-billing/timesheets/{sid}/approve',json={'expected_revision':1},headers={'x-test-user':'2'}).status_code==200
    with Session(engine) as s:
        s.add(QuickBooksConnection(id=1,realm_id='test',encrypted_refresh_token='test',encrypted_access_token='test',expires_at=datetime.utcnow()+timedelta(days=1)))
        inv=ContractorInvoice(timesheet_id=sid,supplier_id=1,version=1,invoice_number='CONCURRENT',issue_date=date(2026,1,12),net_pence=32000,vat_pence=0,key='test',status='accepted');s.add(inv);s.commit();s.refresh(inv)
        p=q.payload(inv,'10','20','30',date(2026,1,19))
        s.add(ContractorBill(contractor_invoice_id=inv.id,realm_id='test',vendor_id='10',reference_key=q.reference(inv.invoice_number),net_pence=32000,vat_pence=0,due_date=date(2026,1,19),payload_json=json.dumps(p)));s.commit()
    class Fake:
        posts=[];bills=[]
        def __init__(self,s):pass
        def token(self):return 'test','test'
        def request(self,method,path,payload=None,params=None):
            if method=='POST':
                assert path=='bill';self.posts.append(payload)
                b={**payload,'Id':'99','TotalAmt':320,'TxnTaxDetail':{'TotalTax':0}};self.bills.append(b);return {'Bill':b}
            assert path=='query';return {'QueryResponse':{'Bill':self.bills}}
    monkeypatch.setattr(q,'QBO',Fake);monkeypatch.setattr(q,'validate_mapping',lambda *args:None)
    barrier=Barrier(2)
    def worker(_):
        with Session(engine) as s:barrier.wait(timeout=10);q.process_bills(s)
    with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(worker,range(2)))
    assert len(Fake.posts)==1
    with Session(engine) as s:assert s.exec(select(ContractorBill)).one().status=='recorded'


def test_original_pdf_concurrent_workers_upload_once(pg_work,monkeypatch):
    import json
    from app import quickbooks_attachments as qa
    from models.work_billing import ContractorBill,ContractorBillAttachment
    test_supplier_bill_concurrent_workers_create_once(pg_work,monkeypatch)
    app,engine=pg_work
    with Session(engine) as s:
        bill=s.exec(select(ContractorBill)).one();p=json.loads(bill.payload_json)
        remote={**p,'Id':'99','TotalAmt':320,'TxnTaxDetail':{'TotalTax':0}}
    class Fake:
        items=[];uploads=[]
        def __init__(self,s):pass
        def token(self):return 'test','test'
        def request(self,method,path,**kw):
            assert method=='GET'
            return {'Bill':remote} if path=='bill/99' else {'QueryResponse':{'Attachable':self.items}}
    def upload(api,row,bill,data):
        Fake.uploads.append(data);item={**qa.metadata(row,bill),'Id':'attach1','Size':len(data)};Fake.items.append(item);return qa.validate_attachment(item,row,bill)
    monkeypatch.setattr(qa,'QBO',Fake);monkeypatch.setattr(qa,'original',lambda inv:b'%PDF-original\n%%EOF');monkeypatch.setattr(qa,'upload',upload)
    barrier=Barrier(2)
    def worker(_):
        with Session(engine) as s:barrier.wait(timeout=10);qa.process_attachments(s)
    with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(worker,range(2)))
    assert len(Fake.uploads)==1
    with Session(engine) as s:assert s.exec(select(ContractorBillAttachment)).one().status=='attached'
