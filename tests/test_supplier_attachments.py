import hashlib,json
from datetime import date,datetime,timedelta
from io import BytesIO
import pytest
from sqlmodel import select
from tests.test_contractor_invoices import ready,upload
from tests.test_work_billing import context
from models.work_billing import ContractorBill,ContractorInvoice,ContractorBillAttachment,QuickBooksConnection
from app import quickbooks_attachments as q
from app.quickbooks_bills import payload

@pytest.fixture
def attached_context(ready,monkeypatch):
 c,s,a,u,sid,objects=ready;monkeypatch.setenv('CONTRACTOR_BILLS_ENABLED','true');monkeypatch.setenv('QBO_REALM_ID','test')
 a[0]=u[0];iid=upload(c,sid).json()['id'];inv=s.get(ContractorInvoice,iid);inv.status='accepted';s.add(inv)
 s.add(QuickBooksConnection(id=1,realm_id='test',encrypted_refresh_token='unused',encrypted_access_token='unused',expires_at=datetime.utcnow()+timedelta(days=1)))
 p=payload(inv,'10','20','30',date(2026,1,19));bill=ContractorBill(contractor_invoice_id=iid,realm_id='test',vendor_id='10',reference_key='sup-001',net_pence=32000,vat_pence=0,due_date=date(2026,1,19),payload_json=json.dumps(p),status='recorded',provider_id='101');s.add(bill);s.commit();s.refresh(bill)
 remote={**p,'Id':'101','TotalAmt':320,'TxnTaxDetail':{'TotalTax':0}}
 class API:
  items=[];uploads=[];fail=False;wrong=False
  def __init__(self,s):pass
  def token(self):return 'test','secret'
  def request(self,method,path,**kwargs):
   assert method=='GET','No financial writes permitted'
   if path=='bill/101':return {'Bill':remote}
   assert path=='query';return {'QueryResponse':{'Attachable':self.items}}
 def send(api,row,b,data):
  api.uploads.append(data);m=q.metadata(row,b);item={**m,'Id':'501','Size':len(data)}
  if api.wrong:item['AttachableRef'][0]['EntityRef']['value']='999'
  api.items.append(item)
  if api.fail:raise RuntimeError('uncertain result')
  return q.validate_attachment(item,row,b)
 class Store:
  def get_object(self,**kw):return {'Body':BytesIO(objects[kw['Key']])}
 monkeypatch.setattr(q,'QBO',API);monkeypatch.setattr(q,'upload',send);monkeypatch.setattr(q,'r2_client',Store);monkeypatch.setattr(q,'private_bucket_name',lambda:'private-test')
 a[0]=u[3]
 return c,s,a,u,bill,API,objects,inv

def test_original_bytes_and_duplicate_worker(attached_context):
 c,s,a,u,b,api,objects,inv=attached_context;q.process_attachments(s)
 row=s.get(ContractorBillAttachment,b.id);assert row.status=='attached' and row.provider_id=='501'
 assert api.uploads==[objects[inv.key]] and row.sha256==hashlib.sha256(objects[inv.key]).hexdigest()
 q.process_attachments(s);q.process_attachments(s,only_bill=b.id,reconcile=True);assert len(api.uploads)==1
 a[0]=u[1];assert c.post(f'/work-billing/contractor-bills/{b.id}/attachment-check').status_code==403

@pytest.mark.parametrize('wrong',[False,True])
def test_lost_response_reconciles_without_reupload(attached_context,wrong):
 c,s,a,u,b,api,objects,inv=attached_context;api.fail=True;api.wrong=wrong;q.process_attachments(s)
 row=s.get(ContractorBillAttachment,b.id);assert row.status=='review' and row.upload_started
 assert c.post(f'/work-billing/contractor-bills/{b.id}/attachment-retry').status_code==409
 q.process_attachments(s);assert len(api.uploads)==1
 assert c.post(f'/work-billing/contractor-bills/{b.id}/attachment-check').status_code==200
 s.refresh(row);assert row.status==('review' if wrong else 'attached') and len(api.uploads)==1

def test_missing_original_safe_retry(attached_context):
 c,s,a,u,b,api,objects,inv=attached_context;data=objects.pop(inv.key);q.process_attachments(s)
 row=s.get(ContractorBillAttachment,b.id);assert row.status=='review' and not row.upload_started and not api.uploads
 objects[inv.key]=data
 assert c.post(f'/work-billing/contractor-bills/{b.id}/attachment-retry').status_code==200
 s.refresh(row);assert row.status=='attached' and len(api.uploads)==1

def test_bill_must_be_recorded_and_same_realm(attached_context):
 c,s,a,u,b,api,objects,inv=attached_context;b.status='review';s.add(b);s.commit();q.process_attachments(s);assert not api.uploads
 b.status='recorded';b.realm_id='other';s.add(b);s.commit();q.process_attachments(s);assert not api.uploads

def test_bytes_changed_after_uncertain_upload_held(attached_context):
 c,s,a,u,b,api,objects,inv=attached_context;api.fail=True;q.process_attachments(s);objects[inv.key]=b'%PDF-1.7\nchanged\n%%EOF'
 q.process_attachments(s,only_bill=b.id,reconcile=True);s.refresh(b);assert s.get(ContractorBillAttachment,b.id).status=='review' and len(api.uploads)==1

def test_multipart_original_bytes_and_link(monkeypatch):
 from app.quickbooks_attachments import upload as real_upload
 b=ContractorBill(id=1,contractor_invoice_id=2,realm_id='test',vendor_id='10',reference_key='x',net_pence=1,vat_pence=0,due_date=date.today(),payload_json='{}',provider_id='101')
 data=b'%PDF-original\n%%EOF';row=ContractorBillAttachment(bill_id=1,sha256=hashlib.sha256(data).hexdigest(),size_bytes=len(data))
 class API:
  def token(self):return 'test','secret'
 def post(url,**kw):
  assert url.endswith('/v3/company/test/upload');files=kw['files'];assert files['file_content_01'][1]==data
  m=json.loads(files['file_metadata_01'][1]);assert m['AttachableRef'][0]['EntityRef']=={'type':'Bill','value':'101'}
  assert 'Content-Type' not in kw['headers']
  class Response:
   is_success=True
   def json(self):return {'AttachableResponse':[{'Attachable':{**m,'Id':'1','Size':len(data)}}]}
  return Response()
 monkeypatch.setattr(q.httpx,'post',post);assert real_upload(API(),row,b,data)=='1'
