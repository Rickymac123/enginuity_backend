import json
from datetime import date,datetime,timedelta
from sqlmodel import select
from tests.test_work_billing import context,rate,sheet
from models.work_billing import WorkInvoice,QuickBooksClient
from app.notifications import EmailNotification
from app import quickbooks_work as q

def test_preserves_default_instructions_and_booking_reference():
 class Fake:
  def request(self,*a):return {'Preferences':{'SalesFormsPrefs':{'DefaultCustomerMessage':'BACS: TEST BANK DETAILS'}}}
 row=WorkInvoice(timesheet_id=1,company_id=2,issue_date=date.today(),due_date=date.today(),net_pence=100,vat_pence=20,payload_json=json.dumps({'CustomerMemo':{'value':'Booking 123, timesheet 1'}}))
 q.preserve_payment_instructions(Fake(),row)
 assert json.loads(row.payload_json)['CustomerMemo']['value']=='Booking 123, timesheet 1\n\nBACS: TEST BANK DETAILS'

def test_off_worker_has_no_provider_or_alert_side_effect(context,monkeypatch):
 monkeypatch.setenv('WORK_INVOICING_ENABLED','false')
 def forbidden(*a):raise AssertionError('must not run')
 monkeypatch.setattr(q,'configured',forbidden)
 q.process_pending(context[1]);assert not context[1].exec(select(EmailNotification)).all()

def test_missing_configuration_alert_is_deduplicated(context,monkeypatch):
 monkeypatch.setenv('WORK_INVOICING_ENABLED','true');monkeypatch.setattr(q,'configured',lambda s:False)
 q.process_pending(context[1]);q.process_pending(context[1])
 alerts=context[1].exec(select(EmailNotification)).all()
 assert len(alerts)==1 and alerts[0].recipient_id==4

def test_authentication_failure_alert_has_no_secret(context,monkeypatch):
 monkeypatch.setenv('WORK_INVOICING_ENABLED','true');monkeypatch.setattr(q,'configured',lambda s:True)
 class Fake:
  def __init__(self,s):pass
  def token(self):raise RuntimeError('secret-provider-error')
 monkeypatch.setattr(q,'QBO',Fake)
 q.process_pending(context[1]);q.process_pending(context[1])
 alerts=context[1].exec(select(EmailNotification)).all();assert len(alerts)==1
 assert 'secret-provider-error' not in alerts[0].message

def test_missing_payment_instructions_never_creates_invoice(context,monkeypatch):
 s=context[1];monkeypatch.setenv('WORK_INVOICING_ENABLED','true');monkeypatch.setattr(q,'configured',lambda s:True)
 row=WorkInvoice(timesheet_id=1,company_id=2,issue_date=date.today(),due_date=date.today(),net_pence=100,vat_pence=20,payload_json=json.dumps({'DocNumber':'CP-TS-1'}));s.add(row);s.commit()
 calls=[]
 class Fake:
  def __init__(self,s):pass
  def token(self):return 'test','test'
  def request(self,method,path,**kwargs):
   calls.append(method);return {'QueryResponse':{}} if path=='query' else {'Preferences':{}}
 monkeypatch.setattr(q,'QBO',Fake);q.process_pending(s);q.process_pending(s);s.refresh(row)
 assert row.status=='pending' and row.next_attempt_at>datetime.utcnow()
 assert 'POST' not in calls and len(s.exec(select(EmailNotification)).all())==1

def test_approval_through_worker_prepares_pdf_once(context,monkeypatch):
 c,s,a,u=context;monkeypatch.setenv('WORK_INVOICING_ENABLED','true');monkeypatch.setenv('WORK_INVOICE_DELIVERY','microsoft_graph')
 monkeypatch.setenv('QBO_SERVICE_ITEM_ID','1');monkeypatch.setenv('QBO_SALES_TAX_CODE_ID','6');monkeypatch.setattr(q,'configured',lambda s:True)
 s.add(QuickBooksClient(company_id=2,customer_id='10',invoice_email='client@example.test'));s.commit()
 a[0]=u[3];assert rate(c).status_code==200;a[0]=u[0];sid=c.post('/work-billing/bookings/1/timesheets',json=sheet()).json()['id']
 created=[];sent=[]
 class Fake:
  def __init__(self,s):pass
  def token(self):return 'test','test'
  def request(self,method,path,payload=None,params=None):
   if path=='query':return {'QueryResponse':{}}
   if path=='preferences':return {'Preferences':{'SalesFormsPrefs':{'DefaultCustomerMessage':'TEST BACS INSTRUCTIONS'}}}
   if method=='POST':
    assert path=='invoice';created.append(payload)
   p=created[0]
   return {'Invoice':{'Id':'99','DocNumber':p['DocNumber'],'CustomerRef':p['CustomerRef'],'CurrencyRef':{'value':'GBP'},'TotalAmt':460.8,'TxnTaxDetail':{'TotalTax':76.8},'TxnDate':p['TxnDate'],'DueDate':p['DueDate'],'Balance':460.8,'EmailStatus':'NotSet'}}
  def invoice_pdf(self,i):return b'%PDF-synthetic'
 monkeypatch.setattr(q,'QBO',Fake);monkeypatch.setattr(q,'send_invoice_pdf',lambda r,p:sent.append(p))
 a[0]=u[1];assert c.post(f'/work-billing/timesheets/{sid}/approve',json={'expected_revision':1}).status_code==200
 q.process_pending(s)
 assert len(created)==1 and sent==[b'%PDF-synthetic']
 assert 'TEST BACS INSTRUCTIONS' in created[0]['CustomerMemo']['value']
 assert s.exec(select(WorkInvoice)).one().status=='email_submitted'

def test_stalled_send_alerts_without_resending(context,monkeypatch):
 s=context[1];monkeypatch.setenv('WORK_INVOICING_ENABLED','true');monkeypatch.setattr(q,'configured',lambda s:True)
 row=WorkInvoice(timesheet_id=1,company_id=2,status='sending_microsoft',issue_date=date.today(),due_date=date.today(),net_pence=100,vat_pence=20,payload_json='{}',next_attempt_at=datetime.utcnow()-timedelta(hours=1));s.add(row);s.commit()
 class Fake:
  def __init__(self,s):pass
  def token(self):return 'test','test'
  def request(self,*a,**k):raise AssertionError('Stalled send must not be retried')
 monkeypatch.setattr(q,'QBO',Fake);q.process_pending(s);q.process_pending(s)
 s.refresh(row);assert row.status=='sending_microsoft'
 assert len(s.exec(select(EmailNotification)).all())==1
