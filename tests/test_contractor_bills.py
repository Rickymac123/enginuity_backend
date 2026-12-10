import json,os
from datetime import datetime,timedelta
from decimal import Decimal
import pytest
from sqlmodel import select
from tests.test_contractor_invoices import ready,upload
from tests.test_work_billing import context
from models.work_billing import ContractorBill,QuickBooksConnection,ContractorInvoice
from app import quickbooks_bills as q

@pytest.fixture
def setup(ready,monkeypatch):
 c,s,a,u,sid,objects=ready
 from app import quickbooks_attachments as attachments
 monkeypatch.setattr(attachments,'process_attachments',lambda *args,**kwargs:None)
 monkeypatch.setenv('CONTRACTOR_BILLS_ENABLED','true');monkeypatch.setenv('QBO_REALM_ID','test')
 s.add(QuickBooksConnection(id=1,realm_id='test',encrypted_refresh_token='test',encrypted_access_token='test',expires_at=datetime.utcnow()+timedelta(days=1)));s.commit()
 a[0]=u[0];inv=upload(c,sid).json();a[0]=u[3]
 class Fake:
  bills=[];posts=[];fail=False;wrong=False
  def __init__(self,s):pass
  def token(self):return 'test','test'
  def request(self,method,path,payload=None,params=None):
   if method=='POST':
    assert path=='bill','Payments and other writes are forbidden'
    self.posts.append(payload)
    bill={**payload,'Id':'101','TotalAmt':float(Decimal(inv['net_pence']+inv['vat_pence'])/100),'TxnTaxDetail':{'TotalTax':inv['vat_pence']/100},'Balance':inv['net_pence']/100}
    if self.wrong:bill['TotalAmt']=1
    self.bills.append(bill)
    if self.fail:raise RuntimeError('lost response')
    return {'Bill':bill}
   if path=='vendor/10':return {'Vendor':{'Id':'10','DisplayName':'Test supplier','Active':True,'CurrencyRef':{'value':'GBP'}}}
   if path=='account/20':return {'Account':{'Active':True,'AccountType':'Cost of Goods Sold'}}
   if path=='taxcode/30':return {'TaxCode':{'Active':True,'PurchaseTaxRateList':{'TaxRateDetail':[{'TaxRateRef':{'value':'40'}}]}}}
   if path=='taxrate/40':return {'TaxRate':{'RateValue':0}}
   if path=='query':return {'QueryResponse':{'Bill':self.bills}}
   raise AssertionError(path)
 monkeypatch.setattr(q,'QBO',Fake)
 body={'decision':'accepted','vendor_id':'10','account_id':'20','tax_code_id':'30','due_date':'2026-01-19','invoice_checked':True}
 return c,s,a,u,inv,Fake,body

def test_accept_creates_one_unpaid_bill(setup):
 c,s,a,u,inv,api,body=setup
 r=c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json=body);assert r.status_code==200,r.text
 assert r.json()['bill']['status']=='recorded'
 q.process_bills(s);assert len(api.posts)==1
 p=api.posts[0];assert p['DocNumber']=='SUP-001' and p['Line'][0]['Amount']==320 and p['DueDate']=='2026-01-19'
 assert c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json=body).status_code==409
 a[0]=u[1];assert 'contractor_invoices' not in c.get('/work-billing').json()['bookings'][0]['timesheets'][0]
 a[0]=u[0];assert c.post('/work-billing/contractor-bills/1/reconcile',json={}).status_code==403

@pytest.mark.parametrize('change',[{'invoice_checked':False},{'vendor_id':None},{'due_date':'2025-01-01'}])
def test_review_requires_confirmed_details(setup,change):
 c,s,a,u,inv,api,body=setup;body.update(change)
 assert c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json=body).status_code==422
 assert not s.exec(select(ContractorBill)).all() and not api.posts

@pytest.mark.parametrize('wrong',[False,True])
def test_uncertain_create_never_repeats(setup,wrong):
 c,s,a,u,inv,api,body=setup;api.fail=True;api.wrong=wrong
 r=c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json=body);assert r.status_code==200,r.text
 b=s.exec(select(ContractorBill)).one();assert b.status=='review'
 q.process_bills(s);assert len(api.posts)==1
 r=c.post(f'/work-billing/contractor-bills/{b.id}/reconcile',json={});assert r.status_code==200
 s.refresh(b);assert b.status==('review' if wrong else 'recorded');assert len(api.posts)==1

def test_existing_bill_is_reused(setup):
 c,s,a,u,inv,api,body=setup
 row=s.get(ContractorInvoice,inv['id']);p=q.payload(row,'10','20','30',datetime(2026,1,19).date())
 api.bills.append({**p,'Id':'existing','TotalAmt':320,'TxnTaxDetail':{'TotalTax':0}})
 assert c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json=body).status_code==200
 assert not api.posts and s.exec(select(ContractorBill)).one().provider_id=='existing'

def test_conflicting_existing_bill_held(setup):
 c,s,a,u,inv,api,body=setup
 api.bills.append({'Id':'bad','DocNumber':'sup-001','TotalAmt':1})
 assert c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json=body).status_code==200
 assert not api.posts and s.exec(select(ContractorBill)).one().status=='review'

def test_disabled_worker_no_calls(setup,monkeypatch):
 c,s,a,u,inv,api,body=setup;monkeypatch.setenv('CONTRACTOR_BILLS_ENABLED','false')
 q.process_bills(s);assert not api.posts

def test_wrong_purchase_vat_rejected(setup):
 c,s,a,u,inv,api,body=setup
 row=s.get(ContractorInvoice,inv['id']);row.vat_number='GB123456789';row.vat_pence=6400;s.add(row);s.commit()
 assert c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json=body).status_code==422
 assert not api.posts
