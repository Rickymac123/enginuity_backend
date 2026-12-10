import json
from datetime import datetime,timedelta
import pytest
from sqlmodel import select
from tests.test_work_billing import context,rate
from models.company import Company
from models.work_billing import QuickBooksConnection,QuickBooksCustomerSync,QuickBooksClient,WorkInvoice
from models.booking import Booking
from app import quickbooks_customers as q

@pytest.fixture
def ready(context,monkeypatch):
 c,s,a,u=context
 u[1].address_line1='1 Test Road';u[1].city='Cardiff';u[1].postcode='CF10 1AA';u[1].country='GB';s.add(u[1])
 s.add(Company(owner_id=2,name='Test Engineering Ltd',postcode='CF10 1AA'))
 s.add(QuickBooksConnection(id=1,realm_id='test',encrypted_refresh_token='test',encrypted_access_token='test',expires_at=datetime.utcnow()+timedelta(hours=1)));s.commit()
 monkeypatch.setenv('QBO_REALM_ID','test');monkeypatch.setenv('QBO_ENVIRONMENT','sandbox');monkeypatch.setenv('WORK_INVOICING_ENABLED','false')
 customers=[];calls=[]
 class Fake:
  def __init__(self,s):pass
  def token(self):return 'test','test'
  def request(self,method,path,payload=None,params=None):
   calls.append((method,path))
   if method=='GET':assert path=='query';return {'QueryResponse':{'Customer':customers.copy()}}
   assert path=='customer'
   customer={**payload,'Id':str(10+len(customers)),'Active':True};customers.append(customer)
   return {'Customer':customer}
 monkeypatch.setattr(q,'QBO',Fake)
 a[0]=u[3];assert rate(c).status_code==200
 return context,customers,calls,Fake

def test_confirmed_rate_queues_once_and_off_invoicing_does_not_block_customer(ready):
 (c,s,a,u),customers,calls,_=ready
 assert len(s.exec(select(QuickBooksCustomerSync)).all())==1
 q.queue_customer(s,s.get(Booking,1));s.commit();q.process_customer_sync(s);q.process_customer_sync(s)
 assert len(customers)==1 and calls.count(('POST','customer'))==1
 assert s.get(QuickBooksClient,2).invoice_email=='2@example.test'
 assert s.get(QuickBooksCustomerSync,2).status=='linked'
 assert not s.exec(select(WorkInvoice)).all()
 assert customers[0]['BillAddr']['Line1']=='1 Test Road'

def test_exact_existing_customer_reused(ready):
 (c,s,a,u),customers,calls,_=ready
 customers.append({**q.customer_payload(s,2),'Id':'9','Active':True})
 q.process_customer_sync(s)
 assert s.get(QuickBooksClient,2).customer_id=='9' and ('POST','customer') not in calls

@pytest.mark.parametrize('kind',['multiple','email_conflict','inactive','address_conflict','currency'])
def test_ambiguous_customer_never_creates_or_links(ready,kind):
 (c,s,a,u),customers,calls,_=ready
 existing={**q.customer_payload(s,2),'Id':'9','Active':True}
 if kind=='multiple':customers.append({**existing,'Id':'8'})
 if kind=='email_conflict':existing['CompanyName']='Different Business';existing['DisplayName']='Different Business'
 if kind=='inactive':existing['Active']=False
 if kind=='address_conflict':existing['BillAddr']['Line1']='Other Street'
 if kind=='currency':existing['CurrencyRef']={'value':'USD'}
 customers.append(existing);q.process_customer_sync(s)
 assert not s.get(QuickBooksClient,2) and ('POST','customer') not in calls
 assert s.get(QuickBooksCustomerSync,2).status=='review'

def test_missing_address_review_retry_and_permissions(ready):
 (c,s,a,u),customers,calls,_=ready
 u[1].address_line1='';s.add(u[1]);s.commit();q.process_customer_sync(s)
 assert s.get(QuickBooksCustomerSync,2).status=='review' and not customers
 a[0]=u[1];assert c.post('/work-billing/clients/2/retry-transfer').status_code==403
 u[1].address_line1='1 Test Road';s.add(u[1]);s.commit()
 a[0]=u[3];assert c.post('/work-billing/clients/2/retry-transfer').status_code==200
 q.process_customer_sync(s);assert s.get(QuickBooksClient,2)

def test_lost_create_response_is_never_blindly_retried(ready,monkeypatch):
 (c,s,a,u),customers,calls,Fake=ready
 class Lost(Fake):
  def request(self,method,path,payload=None,params=None):
   result=super().request(method,path,payload,params)
   if method=='POST':raise RuntimeError('secret provider detail')
   return result
 monkeypatch.setattr(q,'QBO',Lost);q.process_customer_sync(s);q.process_customer_sync(s)
 row=s.get(QuickBooksCustomerSync,2)
 assert row.status=='review' and 'secret' not in row.last_error
 assert len(customers)==1 and calls.count(('POST','customer'))==1
 assert c.post('/work-billing/clients/2/retry-transfer').status_code==409

def test_crash_after_creation_reconciles_existing_customer(ready):
 (c,s,a,u),customers,calls,_=ready
 payload=q.customer_payload(s,2);customers.append({**payload,'Id':'9','Active':True})
 row=s.get(QuickBooksCustomerSync,2);row.status='creating';row.payload_json=json.dumps(payload);row.realm_id='test';row.updated_at=datetime.utcnow()-timedelta(hours=1);s.add(row);s.commit()
 q.process_customer_sync(s)
 assert s.get(QuickBooksClient,2).customer_id=='9' and ('POST','customer') not in calls

def test_cancelled_booking_and_existing_mapping_not_transferred(ready):
 (c,s,a,u),customers,calls,_=ready
 b=s.get(Booking,1);b.status='cancelled';s.add(b);s.commit();q.process_customer_sync(s)
 assert not customers and s.get(QuickBooksCustomerSync,2).status=='cancelled'

def test_lookup_failure_retries_without_writes(ready,monkeypatch):
 (c,s,a,u),customers,calls,Fake=ready
 class Down(Fake):
  def request(self,*a,**k):raise RuntimeError('secret')
 monkeypatch.setattr(q,'QBO',Down);q.process_customer_sync(s)
 row=s.get(QuickBooksCustomerSync,2)
 assert row.status=='pending' and row.next_attempt_at>datetime.utcnow() and not customers

def test_signup_or_unpriced_booking_does_not_queue(context):
 c,s,a,u=context
 q.queue_customer(s,s.get(Booking,1));s.commit()
 assert not s.exec(select(QuickBooksCustomerSync)).all()

def test_customer_assigned_to_another_account_requires_review(ready):
 (c,s,a,u),customers,calls,_=ready
 customers.append({**q.customer_payload(s,2),'Id':'9','Active':True})
 s.add(QuickBooksClient(company_id=3,customer_id='9',invoice_email='2@example.test'));s.commit()
 q.process_customer_sync(s)
 assert not s.get(QuickBooksClient,2) and s.get(QuickBooksCustomerSync,2).status=='review'
