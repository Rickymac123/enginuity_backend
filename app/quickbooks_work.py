"""Server-side QuickBooks adapter; default-off, GBP only, no contractor payments."""
import json, os
from html import escape
from auth.emailer import send_email
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import quote
import httpx
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlmodel import select
from models.work_billing import QuickBooksConnection, WorkInvoice
from app.work_billing import pence

def cipher():return Fernet(os.environ['QBO_TOKEN_ENCRYPTION_KEY'].encode())
def configured(session):
    delivery = os.getenv('WORK_INVOICE_DELIVERY', 'quickbooks')
    if delivery not in ('quickbooks', 'microsoft_graph'):
        return False
    if delivery == 'microsoft_graph' and (os.getenv('MAIL_PROVIDER') != 'microsoft_graph' or not all(os.getenv(k) for k in ('MAIL_FROM', 'MS_TENANT_ID', 'MS_CLIENT_ID', 'MS_CLIENT_SECRET'))):
        return False
    return os.getenv('WORK_INVOICING_ENABLED')=='true' and os.getenv('QBO_ENVIRONMENT') in ('sandbox','production') and all(os.getenv(k) for k in ('QBO_CLIENT_ID','QBO_CLIENT_SECRET','QBO_TOKEN_ENCRYPTION_KEY','QBO_REALM_ID','QBO_SERVICE_ITEM_ID','QBO_SALES_TAX_CODE_ID')) and bool(session.get(QuickBooksConnection,1))

class QBO:
    def __init__(self,session):self.session=session
    def token(self):
        row=self.session.exec(select(QuickBooksConnection).where(QuickBooksConnection.id==1).with_for_update()).first()
        if not row or row.realm_id!=os.getenv('QBO_REALM_ID'):raise RuntimeError('QuickBooks authorisation is required')
        if row.expires_at<=datetime.utcnow()+timedelta(seconds=90):
            r=httpx.post('https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer',auth=(os.environ['QBO_CLIENT_ID'],os.environ['QBO_CLIENT_SECRET']),data={'grant_type':'refresh_token','refresh_token':cipher().decrypt(row.encrypted_refresh_token.encode()).decode()},timeout=20)
            if not r.is_success:raise RuntimeError('QuickBooks needs reconnecting')
            d=r.json();row.encrypted_refresh_token=cipher().encrypt(d['refresh_token'].encode()).decode();row.encrypted_access_token=cipher().encrypt(d['access_token'].encode()).decode();row.expires_at=datetime.utcnow()+timedelta(seconds=d['expires_in']);self.session.add(row)
            # Caller commits rotated token before invoice mutations.
        return row.realm_id,cipher().decrypt(row.encrypted_access_token.encode()).decode()
    def request(self,method,path,payload=None,params=None):
        realm,token=self.token()
        base='https://sandbox-quickbooks.api.intuit.com' if os.getenv('QBO_ENVIRONMENT')=='sandbox' else 'https://quickbooks.api.intuit.com'
        content_type='application/octet-stream' if method=='POST' and path.endswith('/send') else 'application/json'
        r=httpx.request(method,f'{base}/v3/company/{quote(realm,safe="")}/{path}',headers={'Authorization':'Bearer '+token,'Accept':'application/json','Content-Type':content_type},json=payload,params=params,timeout=20)
        if not r.is_success:raise RuntimeError(f'QuickBooks request failed ({r.status_code}); review integration logs in Intuit')
        data=r.json()
        if data.get('Fault'):raise RuntimeError('QuickBooks rejected the invoice; review account mappings')
        return data

    def invoice_pdf(self, invoice_id):
        realm, token = self.token()
        base = 'https://sandbox-quickbooks.api.intuit.com' if os.getenv('QBO_ENVIRONMENT') == 'sandbox' else 'https://quickbooks.api.intuit.com'
        response = httpx.get(f'{base}/v3/company/{quote(realm, safe="")}/invoice/{quote(str(invoice_id), safe="")}/pdf', headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/pdf'}, timeout=30)
        if not response.is_success or not response.content.startswith(b'%PDF-') or len(response.content) > 2_000_000:
            raise RuntimeError('QuickBooks did not return a valid invoice PDF within the email size limit')
        return response.content


def send_invoice_pdf(row, pdf):
    if os.getenv('MAIL_PROVIDER') != 'microsoft_graph':
        raise RuntimeError('Invoice PDF delivery requires Microsoft Graph')
    from app.invoice_branding import brand_invoice_pdf
    pdf = brand_invoice_pdf(pdf)
    test = os.getenv('QBO_ENVIRONMENT') == 'sandbox'
    number = f'CP-TS-{row.timesheet_id}'
    subject = ('TEST — DO NOT PAY — ' if test else '') + f'ContractPros invoice {number}'
    body = ('<p><strong>Test invoice only. Do not pay this invoice.</strong></p>' if test else '')
    body += f'<p>Please find your RMC Engineering &amp; Automation Ltd invoice for approved ContractPros work attached.</p><p>Invoice: <strong>{escape(number)}</strong><br>Total including VAT: £{Decimal(row.net_pence + row.vat_pence)/100:.2f}<br>Due date: {row.due_date:%d %B %Y}</p><p>Please contact info@contractpros.co.uk if you have any questions.</p>'
    send_email(json.loads(row.payload_json)['BillEmail']['Address'], subject, body, attachments=[(number + '.pdf', pdf)])

def invoice_payload(sheet,mapping,issue,due):
    return {'DocNumber':f'CP-TS-{sheet.id}','CustomerRef':{'value':mapping.customer_id},'TxnDate':issue.isoformat(),'DueDate':due.isoformat(),'CurrencyRef':{'value':'GBP'},'GlobalTaxCalculation':'TaxExcluded','BillEmail':{'Address':mapping.invoice_email},'CustomerMemo':{'value':f'ContractPros — RMC Engineering & Automation Ltd. Booking {sheet.booking_id}, week commencing {sheet.week_start}. Approved timesheet {sheet.id}.'},'PrivateNote':f'ContractPros timesheet {sheet.id}', 'Line':[{'Amount':float(Decimal(sheet.net_pence)/100),'Description':f'ContractPros approved work — booking {sheet.booking_id}, week {sheet.week_start}; {sheet.total_minutes} minutes, {sheet.unit} rate GBP{Decimal(sheet.client_rate_pence)/100:.2f}.','DetailType':'SalesItemLineDetail','SalesItemLineDetail':{'ItemRef':{'value':os.environ['QBO_SERVICE_ITEM_ID']},'TaxCodeRef':{'value':os.environ['QBO_SALES_TAX_CODE_ID']},'Qty':1,'UnitPrice':float(Decimal(sheet.net_pence)/100)}}]}

def verify_invoice(inv,row):
    expected=json.loads(row.payload_json)
    if inv.get('DocNumber')!=expected['DocNumber'] or inv.get('CustomerRef',{}).get('value')!=expected['CustomerRef']['value'] or inv.get('CurrencyRef',{}).get('value')!='GBP' or pence(Decimal(str(inv.get('TotalAmt',-1)))*100)!=row.net_pence+row.vat_pence or inv.get('DueDate')!=row.due_date.isoformat() or pence(Decimal(str(inv.get('TxnTaxDetail',{}).get('TotalTax',-1)))*100)!=row.vat_pence or inv.get('TxnDate')!=row.issue_date.isoformat():
        raise RuntimeError('QuickBooks invoice differs from approved charges; admin reconciliation required')
    return inv

def alert_invoice_admins(session, event, message):
    from auth.models import User
    from app.notifications import enqueue
    # Stable recipient locks make alert deduplication safe across worker runs.
    admins=session.exec(select(User).where(User.role=='admin',User.is_active==True,User.is_verified==True).order_by(User.id).with_for_update()).all()
    for admin in admins:
        enqueue(session,f'work-invoice-alert:{event}:{admin.id}',admin.id,
                'ContractPros invoice processing needs attention',message,
                '/dashboard/timesheets')
    session.commit()


def preserve_payment_instructions(api, row):
    payload=json.loads(row.payload_json)
    preferences=api.request('GET','preferences').get('Preferences',{})
    instructions=preferences.get('SalesFormsPrefs',{}).get('DefaultCustomerMessage','').strip()
    if not instructions:
        raise RuntimeError('QuickBooks default invoice payment instructions are required before issuing')
    memo=payload.get('CustomerMemo',{}).get('value','').strip()
    combined='\n\n'.join(x for x in (memo,instructions) if x)
    if len(combined)>1000:
        raise RuntimeError('Invoice memo plus payment instructions must fit within 1000 characters')
    payload['CustomerMemo']={'value':combined}
    row.payload_json=json.dumps(payload)


def process_pending(session,only_timesheet=None):
    if os.getenv('WORK_INVOICING_ENABLED')!='true':return
    today=datetime.utcnow().date().isoformat()
    if not configured(session):
        alert_invoice_admins(session,'configuration:'+today,'Automatic invoicing is enabled but its connection or delivery configuration is incomplete. Review settings; no invoice was issued by this attempt.')
        return
    stalled=session.exec(select(WorkInvoice).where(WorkInvoice.status.in_(['creating','sending','sending_microsoft','reconciliation_required']),WorkInvoice.next_attempt_at<=datetime.utcnow()-timedelta(minutes=15))).all()
    for item in stalled:
        alert_invoice_admins(session,f'held:{item.id}:{today}',f'Invoice task {item.id} needs manual reconciliation. Check QuickBooks and Microsoft delivery history before any resend. No automatic duplicate will be issued.')
    if os.getenv('WORK_INVOICE_DELIVERY', 'quickbooks') not in ('quickbooks', 'microsoft_graph'):
        return  # Unknown delivery configuration must never fall back to a send.
    # Rotate credentials in their own committed transaction, never commit an invoice lock here.
    try:
        QBO(session).token();session.commit()
    except Exception:
        session.rollback()
        alert_invoice_admins(session,'authentication:'+today,'QuickBooks authentication failed. Reconnect the configured RMC company; pending work remains held and no invoice was issued by this attempt.')
        return
    query=select(WorkInvoice).where(WorkInvoice.status.in_(['pending','created']),WorkInvoice.next_attempt_at<=datetime.utcnow()).order_by(WorkInvoice.id).limit(1).with_for_update(skip_locked=True)
    if only_timesheet is not None:query=query.where(WorkInvoice.timesheet_id==only_timesheet)
    rows=session.exec(query).all()
    for row in rows:
        try:
            api=QBO(session)
            if not row.provider_id:
                # requestid and deterministic DocNumber aid recovery; uncertain writes are never blindly repeated.
                found=api.request('GET','query',params={'query':f"select * from Invoice where DocNumber = 'CP-TS-{row.timesheet_id}'"}).get('QueryResponse',{}).get('Invoice',[])
                if len(found)>1:raise RuntimeError('Duplicate invoice numbers found; manual reconciliation required')
                if found:inv=found[0]
                else:
                    preserve_payment_instructions(api,row)
                    row.status='creating';session.add(row);session.commit()
                    row=session.exec(select(WorkInvoice).where(WorkInvoice.id==row.id).with_for_update()).one()
                    inv=api.request('POST','invoice',json.loads(row.payload_json),{'requestid':f'cp-timesheet-{row.timesheet_id}'}).get('Invoice',{})
                if not inv.get('Id'):raise RuntimeError('QuickBooks did not return an invoice identifier')
                row.provider_id=inv['Id'];row.invoice_number=inv.get('DocNumber')
                verify_invoice(inv,row);row.status='created';session.add(row);session.commit()
                # Reacquire after committing the external ID; competing workers must not send twice.
                row=session.exec(select(WorkInvoice).where(WorkInvoice.id==row.id).with_for_update()).one()
                if row.status!='created':continue
            inv=verify_invoice(api.request('GET',f'invoice/{row.provider_id}').get('Invoice',{}),row)
            if os.getenv('WORK_INVOICE_DELIVERY') == 'microsoft_graph':
                # Never duplicate a prior QuickBooks submission during migration.
                if inv.get('EmailStatus') == 'EmailSent':
                    raise RuntimeError('Prior QuickBooks email requires manual delivery reconciliation')
                pdf = api.invoice_pdf(row.provider_id)
                # Commit the uncertain-send marker BEFORE the external side effect.
                row.status = 'sending_microsoft'; session.add(row); session.commit()
                row = session.exec(select(WorkInvoice).where(WorkInvoice.id == row.id).with_for_update()).one()
                if row.status != 'sending_microsoft': continue
                send_invoice_pdf(row, pdf)
                row.status = 'email_submitted'
                row.sent_at = datetime.utcnow()
                row.last_error = None
                row.balance_pence = pence(Decimal(str(inv.get('Balance', 0))) * 100)
                row.attempts += 1; session.add(row); session.commit()
                continue
            if inv.get('EmailStatus')!='EmailSent':
                row.status='sending';session.add(row);session.commit()
                row=session.exec(select(WorkInvoice).where(WorkInvoice.id==row.id).with_for_update()).one()
                inv=api.request('POST',f'invoice/{row.provider_id}/send',params={'sendTo':json.loads(row.payload_json)['BillEmail']['Address'],'requestid':f'cp-send-{row.timesheet_id}'}).get('Invoice',{})
            if inv.get('EmailStatus')!='EmailSent':raise RuntimeError('QuickBooks email submission not confirmed; check delivery before retrying')
            row.status='sent';row.sent_at=datetime.utcnow();row.last_error=None;row.balance_pence=pence(Decimal(str(inv.get('Balance',0)))*100)
        except Exception as exc:
            # Provider exceptions are sanitised, never expose token-bearing request payloads.
            if row.status=='pending' and not row.provider_id:
                # Only read-only preparation failed: retrying cannot duplicate a create/send.
                row.next_attempt_at=datetime.utcnow()+timedelta(minutes=min(60,2**min(row.attempts+1,6)))
                row.last_error='Invoice preparation failed before issuing. Check QuickBooks payment instructions and connectivity; a safe retry is scheduled.'
            else:
                row.status='reconciliation_required';row.last_error='Invoice processing needs administrator reconciliation. No automatic duplicate will be issued.'
        row.attempts+=1;session.add(row);session.commit()
        if row.last_error:
            alert_invoice_admins(session,f'held:{row.id}:{today}',f'Invoice task {row.id}: {row.last_error} Check the timesheets page and provider history before any manual action.')
