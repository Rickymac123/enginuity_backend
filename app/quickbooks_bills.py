"""Approved supplier bills only. No payments, vendor creation or historical backfill."""
import json, os, re
from datetime import datetime, timedelta
from decimal import Decimal
from sqlmodel import select
from models.work_billing import ContractorBill, ContractorInvoice, QuickBooksConnection
from app.quickbooks_work import QBO, alert_invoice_admins
from app.work_billing import pence


def enabled():
    return os.getenv('CONTRACTOR_BILLS_ENABLED', 'true') == 'true'


def reference(value):
    return re.sub(r'\s+', '', str(value or '')).casefold()


def listing(api, entity, where=''):
    rows=[]
    for start in range(1,10001,1000):
        page=api.request('GET','query',params={'query':f'SELECT * FROM {entity} {where} STARTPOSITION {start} MAXRESULTS 1000'}).get('QueryResponse',{}).get(entity,[])
        rows.extend(page)
        if len(page)<1000:return rows
    raise ValueError('QuickBooks results exceed the safe lookup limit. Review manually.')


def validate_mapping(api, inv, vendor_id, account_id, tax_id):
    vendor=api.request('GET',f'vendor/{vendor_id}').get('Vendor',{})
    account=api.request('GET',f'account/{account_id}').get('Account',{})
    tax=api.request('GET',f'taxcode/{tax_id}').get('TaxCode',{})
    if not vendor.get('Active') or vendor.get('CurrencyRef',{}).get('value','GBP')!='GBP':
        raise ValueError('Choose an active GBP supplier.')
    if not account.get('Active') or account.get('AccountType') not in ('Expense','Cost of Goods Sold'):
        raise ValueError('Choose an active expense or cost-of-sales account.')
    if not tax.get('Active'):raise ValueError('Choose an active purchase VAT code.')
    rates=tax.get('PurchaseTaxRateList',{}).get('TaxRateDetail',[])
    if not rates:raise ValueError('The selected code must have an explicit purchase VAT rate.')
    # Reject compound, reverse-charge and mixed taxes; supported workflow is simple 0% or 20% only.
    if len(rates)!=1:raise ValueError('Complex purchase VAT requires manual accounting review.')
    rate=api.request('GET','taxrate/'+rates[0]['TaxRateRef']['value']).get('TaxRate',{})
    expected=Decimal('20') if inv.vat_number else Decimal('0')
    if Decimal(str(rate.get('RateValue',-1)))!=expected or (rate.get('SpecialTaxType') not in (None,'NONE')):
        raise ValueError('Purchase VAT code does not match the reviewed supplier invoice.')
    if inv.vat_pence!=pence(Decimal(inv.net_pence)*expected/100):raise ValueError('Invoice VAT does not match the approved cost.')
    return vendor


def payload(inv, vendor_id, account_id, tax_id, due_date):
    return {'VendorRef':{'value':vendor_id},'DocNumber':inv.invoice_number,'TxnDate':inv.issue_date.isoformat(),
            'DueDate':due_date.isoformat(),'CurrencyRef':{'value':'GBP'},'GlobalTaxCalculation':'TaxExcluded',
            'PrivateNote':f'ContractPros contractor invoice {inv.id}; timesheet {inv.timesheet_id}. Payment remains manual.',
            'Line':[{'Amount':float(Decimal(inv.net_pence)/100),'Description':f'ContractPros approved contractor cost, timesheet {inv.timesheet_id}',
                     'DetailType':'AccountBasedExpenseLineDetail','AccountBasedExpenseLineDetail':{
                         'AccountRef':{'value':account_id},'TaxCodeRef':{'value':tax_id},'BillableStatus':'NotBillable'}}]}


def verify(bill, row):
    p=json.loads(row.payload_json)
    lines=[x for x in bill.get('Line',[]) if x.get('DetailType')=='AccountBasedExpenseLineDetail']
    expected=p['Line'][0]['AccountBasedExpenseLineDetail']
    if (not bill.get('Id') or reference(bill.get('DocNumber'))!=reference(p['DocNumber'])
        or bill.get('VendorRef',{}).get('value')!=p['VendorRef']['value']
        or bill.get('CurrencyRef',{}).get('value')!='GBP'
        or bill.get('TxnDate')!=p['TxnDate'] or bill.get('DueDate')!=p['DueDate']
        or pence(Decimal(str(bill.get('TotalAmt',-1)))*100)!=row.net_pence+row.vat_pence
        or pence(Decimal(str(bill.get('TxnTaxDetail',{}).get('TotalTax',0)))*100)!=row.vat_pence
        or len(lines)!=1 or pence(Decimal(str(lines[0].get('Amount',-1)))*100)!=row.net_pence
        or any(lines[0].get('AccountBasedExpenseLineDetail',{}).get(k,{}).get('value')!=expected[k]['value'] for k in ('AccountRef','TaxCodeRef'))):
        raise ValueError('Existing or created bill differs from the approved supplier, reference, dates, account, cost or VAT. Review in QuickBooks; no repeat bill will be created.')
    return bill


def existing(api,row):
    # Numeric vendor ID validated at input. Read all vendor bills, including already-paid bills.
    bills=listing(api,'Bill',f"WHERE VendorRef = '{row.vendor_id}'")
    matches=[b for b in bills if reference(b.get('DocNumber'))==row.reference_key]
    if len(matches)>1:raise ValueError('Multiple supplier bills use this reference. Resolve duplicates in QuickBooks.')
    return verify(matches[0],row) if matches else None


def process_bills(session, only_id=None, reconcile=False):
    if not enabled():return
    now=datetime.utcnow()
    query=select(ContractorBill.id).where((ContractorBill.status=='pending') | ((ContractorBill.status=='creating') & (ContractorBill.updated_at<now-timedelta(minutes=15))))
    if only_id is not None:query=select(ContractorBill.id).where(ContractorBill.id==only_id)
    for bid in session.exec(query.order_by(ContractorBill.id).limit(10)).all():
        try:
            api=QBO(session);api.token();session.commit()
            # Serialise all bill searches/creates with the provider connection row.
            connection=session.exec(select(QuickBooksConnection).where(QuickBooksConnection.id==1).with_for_update()).one()
            row=session.exec(select(ContractorBill).where(ContractorBill.id==bid).with_for_update()).one()
            if row.status=='recorded':session.commit();continue
            if not reconcile and row.status not in ('pending','creating'):session.commit();continue
            if not reconcile and row.status=='creating' and row.updated_at>now-timedelta(minutes=15):session.commit();continue
            if connection.realm_id!=row.realm_id or os.getenv('QBO_REALM_ID')!=row.realm_id:
                raise ValueError('QuickBooks company changed. Reconnect the original company before reconciliation.')
            inv=session.get(ContractorInvoice,row.contractor_invoice_id)
            if not inv or inv.status!='accepted':raise ValueError('Supplier invoice is not approved.')
            found=existing(api,row)
            if not found:
                if reconcile or row.status=='creating':raise ValueError('No matching bill found. Result remains held; check QuickBooks before any manual action.')
                p=json.loads(row.payload_json);line=p['Line'][0]['AccountBasedExpenseLineDetail']
                validate_mapping(api,inv,row.vendor_id,line['AccountRef']['value'],line['TaxCodeRef']['value'])
                row.status='creating';row.updated_at=datetime.utcnow();session.add(row);session.commit()
                session.exec(select(QuickBooksConnection).where(QuickBooksConnection.id==1).with_for_update()).one()
                row=session.exec(select(ContractorBill).where(ContractorBill.id==bid).with_for_update()).one()
                if row.status!='creating':session.commit();continue
                found=existing(api,row)
                if not found:
                    found=api.request('POST','bill',p,{'requestid':f'cp-contractor-bill-{row.contractor_invoice_id}'}).get('Bill',{})
                verify(found,row)
            row.provider_id=str(found['Id']);row.status='recorded';row.last_error=None;row.updated_at=datetime.utcnow();session.add(row);session.commit()
        except Exception as exc:
            session.rollback()
            row=session.exec(select(ContractorBill).where(ContractorBill.id==bid).with_for_update()).one()
            if row.status=='recorded':session.commit();continue
            row.status='review';row.updated_at=datetime.utcnow()
            row.last_error=str(exc) if isinstance(exc,ValueError) else 'QuickBooks bill transfer needs review. A bill may already exist. Check QuickBooks before any manual action; no automatic repeat or payment will occur.'
            session.add(row);session.commit()
            alert_invoice_admins(session,f'supplier-bill:{row.id}',f'Supplier bill task {row.id}: {row.last_error}')
