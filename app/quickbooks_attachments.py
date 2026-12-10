"""Upload unchanged private supplier PDFs only after their bill is verified."""
import hashlib,json,os
from datetime import datetime,timedelta
from urllib.parse import quote
import httpx
from sqlmodel import select
from models.work_billing import ContractorBill,ContractorInvoice,ContractorBillAttachment,QuickBooksConnection
from app.quickbooks_work import QBO,alert_invoice_admins
from app.quickbooks_bills import enabled,listing,verify
from app.storage.r2 import r2_client,private_bucket_name
MAX_BYTES=4*1024*1024


def original(inv):
    obj=r2_client().get_object(Bucket=private_bucket_name(),Key=inv.key)
    try:data=obj['Body'].read(MAX_BYTES+1)
    finally:obj['Body'].close()
    if not data.startswith(b'%PDF-') or len(data)>MAX_BYTES or b'%%EOF' not in data[-1024:]:
        raise ValueError('Original invoice is not a valid PDF within the 4 MB limit.')
    return data


def metadata(row,bill):
    return {'FileName':f'contractor-invoice-{bill.contractor_invoice_id}-{row.sha256[:12]}.pdf',
            'ContentType':'application/pdf','Note':f'ContractPros contractor invoice {bill.contractor_invoice_id}; SHA256 {row.sha256}',
            'AttachableRef':[{'EntityRef':{'type':'Bill','value':bill.provider_id},'IncludeOnSend':False}]}


def validate_attachment(item,row,bill):
    m=metadata(row,bill)
    refs=item.get('AttachableRef',[])
    if (not item.get('Id') or item.get('FileName')!=m['FileName'] or item.get('Note')!=m['Note']
        or item.get('ContentType')!='application/pdf' or item.get('Size')!=row.size_bytes
        or len(refs)!=1 or refs[0].get('EntityRef',{}).get('type','').lower()!='bill'
        or str(refs[0].get('EntityRef',{}).get('value'))!=str(bill.provider_id)):
        raise ValueError('Attachment metadata or bill link differs from the original invoice. Review in QuickBooks; no automatic repeat upload.')
    return str(item['Id'])


def find_attachment(api,row,bill):
    # Search by deterministic file name, including an upload left unlinked after a failure.
    name=metadata(row,bill)['FileName']
    items=listing(api,'Attachable',f"WHERE FileName = '{name}'")
    if len(items)>1:raise ValueError('Multiple matching invoice attachments found. Review in QuickBooks.')
    return validate_attachment(items[0],row,bill) if items else None


def upload(api,row,bill,data):
    realm,token=api.token()
    base='https://sandbox-quickbooks.api.intuit.com' if os.getenv('QBO_ENVIRONMENT')=='sandbox' else 'https://quickbooks.api.intuit.com'
    m=metadata(row,bill)
    files={'file_metadata_01':('attachment.json',json.dumps(m).encode(),'application/json'),
           'file_content_01':(m['FileName'],data,'application/pdf')}
    r=httpx.post(f'{base}/v3/company/{quote(realm,safe="")}/upload',headers={'Authorization':'Bearer '+token,'Accept':'application/json'},files=files,timeout=45)
    if not r.is_success:raise RuntimeError('QuickBooks attachment upload failed')
    result=r.json().get('AttachableResponse',[])
    if len(result)!=1 or result[0].get('Fault'):raise RuntimeError('QuickBooks attachment result needs review')
    return validate_attachment(result[0].get('Attachable',{}),row,bill)


def process_attachments(session,only_bill=None,reconcile=False):
    if not enabled():return
    query=select(ContractorBill.id).where(ContractorBill.status=='recorded')
    if only_bill is not None:query=query.where(ContractorBill.id==only_bill)
    # Completed attachments excluded before LIMIT so older bills cannot starve new work.
    query=query.outerjoin(ContractorBillAttachment,ContractorBillAttachment.bill_id==ContractorBill.id)
    if not reconcile:query=query.where((ContractorBillAttachment.bill_id==None) | (ContractorBillAttachment.status=='pending') | ((ContractorBillAttachment.status=='uploading') & (ContractorBillAttachment.updated_at<datetime.utcnow()-timedelta(minutes=15))))
    for bid in session.exec(query.order_by(ContractorBill.id).limit(10)).all():
        try:
            api=QBO(session);api.token();session.commit()
            con=session.exec(select(QuickBooksConnection).where(QuickBooksConnection.id==1).with_for_update()).one()
            bill=session.exec(select(ContractorBill).where(ContractorBill.id==bid).with_for_update()).one()
            if bill.status!='recorded' or not bill.provider_id:session.commit();continue
            row=session.get(ContractorBillAttachment,bid)
            if not row:row=ContractorBillAttachment(bill_id=bid);session.add(row);session.flush()
            if row.status=='attached':session.commit();continue
            if not reconcile and row.status not in ('pending','uploading'):session.commit();continue
            if not reconcile and row.status=='uploading' and row.updated_at>datetime.utcnow()-timedelta(minutes=15):session.commit();continue
            if con.realm_id!=bill.realm_id or os.getenv('QBO_REALM_ID')!=bill.realm_id:raise ValueError('Reconnect the original QuickBooks company before attaching this invoice.')
            inv=session.get(ContractorInvoice,bill.contractor_invoice_id)
            if not inv or inv.status!='accepted':raise ValueError('Supplier invoice is not approved.')
            data=original(inv);digest=hashlib.sha256(data).hexdigest()
            if row.sha256 and row.sha256!=digest:raise ValueError('Original invoice bytes changed. Review before any upload.')
            row.sha256=digest;row.size_bytes=len(data)
            verify(api.request('GET',f'bill/{bill.provider_id}').get('Bill',{}),bill)
            found=find_attachment(api,row,bill)
            if not found:
                if row.upload_started or reconcile:raise ValueError('Upload result is uncertain or no matching attachment was found. Check QuickBooks; no repeat upload was attempted.')
                row.status='uploading';row.upload_started=True;row.updated_at=datetime.utcnow();session.add(row);session.commit()
                session.exec(select(QuickBooksConnection).where(QuickBooksConnection.id==1).with_for_update()).one()
                row=session.exec(select(ContractorBillAttachment).where(ContractorBillAttachment.bill_id==bid).with_for_update()).one()
                if row.status!='uploading':session.commit();continue
                found=find_attachment(api,row,bill) or upload(api,row,bill,data)
            row.provider_id=found;row.status='attached';row.last_error=None;row.updated_at=datetime.utcnow();session.add(row);session.commit()
        except Exception as exc:
            session.rollback()
            # A stable bill lock protects the initial attachment task creation too.
            session.exec(select(ContractorBill).where(ContractorBill.id==bid).with_for_update()).one()
            row=session.get(ContractorBillAttachment,bid) or ContractorBillAttachment(bill_id=bid)
            if row.status=='attached':session.commit();continue
            row.status='review';row.updated_at=datetime.utcnow()
            row.last_error=str(exc) if isinstance(exc,ValueError) else 'Original invoice PDF transfer needs review. The supplier bill remains recorded. Check storage and QuickBooks before retrying; payments remain manual.'
            session.add(row);session.commit()
            alert_invoice_admins(session,f'supplier-pdf:{bid}',row.last_error)
