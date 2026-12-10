from io import BytesIO
import pytest
from sqlmodel import select
from tests.test_work_billing import context,rate,sheet
from models.work_billing import ContractorInvoice,WorkInvoice
from app.routers import work_billing as w

@pytest.fixture
def ready(context,monkeypatch):
 c,s,a,u=context
 monkeypatch.setenv('CONTRACTOR_BILLS_ENABLED','false')
 monkeypatch.setenv('WORK_INVOICING_ENABLED','false')
 a[0]=u[3];assert rate(c).status_code==200
 a[0]=u[0];sid=c.post('/work-billing/bookings/1/timesheets',json=sheet()).json()['id']
 a[0]=u[1];assert c.post(f'/work-billing/timesheets/{sid}/approve',json={'expected_revision':1}).status_code==200
 objects={}
 class Store:
  def put_object(self,**kw):objects[kw['Key']]=kw['Body']
  def get_object(self,**kw):return {'Body':BytesIO(objects[kw['Key']])}
  def delete_object(self,**kw):objects.pop(kw['Key'],None)
 monkeypatch.setattr(w,'r2_client',Store);monkeypatch.setattr(w,'private_bucket_name',lambda:'private-test')
 return c,s,a,u,sid,objects

def upload(c,sid,version=0,**changes):
 data=dict(invoice_number='SUP-001',issue_date='2026-01-12',vat_registered='false',expected_version=str(version));data.update(changes)
 return c.post(f'/work-billing/timesheets/{sid}/contractor-invoices',data=data,files={'file':('invoice.pdf',b'%PDF-1.7\nsynthetic\n%%EOF','application/pdf')})

def test_private_submission_correction_review_no_financial_writes(ready):
 c,s,a,u,sid,objects=ready
 assert upload(c,sid).status_code==404 # client excluded
 a[0]=u[3];assert upload(c,sid).status_code==403
 a[0]=u[0];r=upload(c,sid);assert r.status_code==200,r.text
 inv=r.json();assert inv['net_pence']==32000 and inv['vat_pence']==0
 assert 'key' not in inv
 assert upload(c,sid).status_code==409
 assert c.get(f"/work-billing/contractor-invoices/{inv['id']}/pdf").headers['content-disposition'].startswith('attachment')
 a[0]=u[1];data=c.get('/work-billing').json();assert 'contractor_invoices' not in data['bookings'][0]['timesheets'][0]
 assert c.get(f"/work-billing/contractor-invoices/{inv['id']}/pdf").status_code==404
 assert c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json={'decision':'accepted'}).status_code==403
 a[0]=u[3];assert c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json={'decision':'returned'}).status_code==422
 assert c.post(f"/work-billing/contractor-invoices/{inv['id']}/review",json={'decision':'returned','reason':'Correct VAT'}).status_code==200
 a[0]=u[0];assert upload(c,sid,0).status_code==409
 r=upload(c,sid,1,vat_registered='true',vat_number='GB123456789');assert r.status_code==200,r.text
 assert r.json()['vat_pence']==6400
 a[0]=u[3];iid=r.json()['id'];assert c.post(f'/work-billing/contractor-invoices/{iid}/review',json={'decision':'accepted'}).status_code==200
 assert c.post(f'/work-billing/contractor-invoices/{iid}/review',json={'decision':'accepted'}).status_code==409
 assert not s.exec(select(WorkInvoice)).all()
 assert len(s.exec(select(ContractorInvoice)).all())==2 and len(objects)==2

@pytest.mark.parametrize('values',[{'invoice_number':' '},{'issue_date':'2099-01-01'},{'vat_registered':'true','vat_number':'bad'}])
def test_validation(ready,values):
 c,s,a,u,sid,objects=ready;a[0]=u[0];assert upload(c,sid,**values).status_code==422;assert not objects

def test_storage_failure_and_invalid_pdf(ready,monkeypatch):
 c,s,a,u,sid,objects=ready;a[0]=u[0]
 r=c.post(f'/work-billing/timesheets/{sid}/contractor-invoices',data={'invoice_number':'X','issue_date':'2026-01-12'},files={'file':('bad.pdf',b'not a pdf','application/pdf')});assert r.status_code==422
 def unavailable():raise RuntimeError('offline')
 monkeypatch.setattr(w,'r2_client',unavailable);assert upload(c,sid).status_code==503
 assert not s.exec(select(ContractorInvoice)).all()

def test_agency_owns_submission_and_unrelated_supplier_denied(ready):
 from models.talent import Talent
 c,s,a,u,sid,objects=ready
 t=s.get(Talent,1);t.user_id=None;t.agency_id=u[4].id;s.add(t);s.commit()
 a[0]=u[0];assert upload(c,sid).status_code==404
 a[0]=u[4];r=upload(c,sid);assert r.status_code==200
 assert c.get(f"/work-billing/contractor-invoices/{r.json()['id']}/pdf").status_code==200
 a[0]=u[0];assert c.get(f"/work-billing/contractor-invoices/{r.json()['id']}/pdf").status_code==404

def test_unapproved_sheet_cannot_receive_invoice(ready):
 from models.work_billing import WorkTimesheet
 c,s,a,u,sid,objects=ready
 row=s.get(WorkTimesheet,sid);row.status='submitted';s.add(row);s.commit()
 a[0]=u[0];assert upload(c,sid).status_code==409;assert not objects

def test_submission_notification_and_audit_recorded(ready):
 from models.work_billing import WorkAudit
 c,s,a,u,sid,objects=ready;a[0]=u[0];assert upload(c,sid).status_code==200
 audit=s.exec(select(WorkAudit).where(WorkAudit.entity=='contractor_invoice')).one()
 assert audit.action=='submitted' and audit.actor_id==u[0].id
