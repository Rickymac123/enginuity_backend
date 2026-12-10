"""Durable customer-only transfer. Never creates an invoice, bill or payment."""
import json, os, re
from datetime import datetime, timedelta
from sqlmodel import select
from auth.models import User
from models.company import Company
from models.booking import Booking
from models.work_billing import BookingRate, QuickBooksClient, QuickBooksConnection, QuickBooksCustomerSync
from app.quickbooks_work import QBO
from app.notifications import enqueue


def enabled():
    return os.getenv('QBO_CUSTOMER_SYNC_ENABLED', 'true') == 'true'


def eligible(session, booking_id):
    b=session.get(Booking,booking_id)
    rate=session.get(BookingRate,booking_id)
    return bool(b and b.status=='confirmed' and rate and rate.contractor_pence>0)


def queue_customer(session, booking):
    if not enabled() or not eligible(session,booking.id): return
    session.exec(select(User).where(User.id==booking.company_id).with_for_update()).one()
    if session.get(QuickBooksClient,booking.company_id): return
    row=session.get(QuickBooksCustomerSync,booking.company_id)
    if not row:
        session.add(QuickBooksCustomerSync(company_id=booking.company_id,booking_id=booking.id))
    elif row.status=='cancelled' and not row.payload_json:
        row.booking_id=booking.id;row.status='pending';row.next_attempt_at=datetime.utcnow();session.add(row)


def norm(value):
    return re.sub(r'[^a-z0-9]','',str(value or '').lower()).replace('limited','ltd')


def customer_payload(session, company_id):
    u=session.get(User,company_id)
    profiles=session.exec(select(Company).where(Company.owner_id==company_id)).all()
    if not u or not u.is_active or not u.is_verified or u.role!='company' or len(profiles)!=1:
        raise ValueError('An active verified company account and one complete business profile are required.')
    p=profiles[0]
    if not all(str(v or '').strip() for v in (p.name,u.address_line1,u.city,u.postcode,u.email)):
        raise ValueError('Complete the business name, account billing street, town, postcode and email before retrying.')
    if norm(u.country) not in ('gb','gbr','uk','unitedkingdom','greatbritain'):
        raise ValueError('A UK billing address is required.')
    if p.postcode and norm(p.postcode)!=norm(u.postcode):
        raise ValueError('Business and account postcodes differ. Review the billing address before retrying.')
    if len(p.name.strip())>85 or len(u.address_line1)>500 or len(u.address_line2)>500:
        raise ValueError('Review the business name or billing address length before retrying.')
    return {'DisplayName':f'{p.name.strip()} [CP-{u.id}]','CompanyName':p.name.strip(),
            'PrimaryEmailAddr':{'Address':u.email.strip().lower()},
            'BillAddr':{'Line1':u.address_line1.strip(),'Line2':u.address_line2.strip(),'City':u.city.strip(),'PostalCode':u.postcode.strip().upper(),'Country':'United Kingdom'},
            'CurrencyRef':{'value':'GBP'},
            'Notes':f'ContractPros company {u.id}. Registration: {p.registration_number or "not provided"}.'}


def all_customers(api):
    result=[]
    for start in range(1,10001,1000):
        page=api.request('GET','query',params={'query':f'SELECT * FROM Customer WHERE Active IN (true,false) STARTPOSITION {start} MAXRESULTS 1000'}).get('QueryResponse',{}).get('Customer',[])
        result.extend(page)
        if len(page)<1000:return result
    raise ValueError('Customer list exceeds the safe duplicate-check limit. Map the customer manually.')


def match_customer(customers,payload):
    name=norm(payload['CompanyName']);email=payload['PrimaryEmailAddr']['Address'].lower()
    candidates=[c for c in customers if email==c.get('PrimaryEmailAddr',{}).get('Address','').strip().lower()
                or name in (norm(c.get('CompanyName')),norm(c.get('DisplayName')))
                or c.get('DisplayName')==payload['DisplayName']
                or c.get('Notes','').startswith(payload['Notes'].split('. Registration:')[0]+'.')]
    if not candidates:return None
    if len(candidates)!=1:raise ValueError('Multiple possible QuickBooks customers found. Review and map the correct customer manually.')
    c=candidates[0]
    if not (c.get('Active',False) and c.get('CurrencyRef',{}).get('value','GBP')=='GBP'
            and norm(c.get('CompanyName') or c.get('DisplayName'))==name
            and c.get('PrimaryEmailAddr',{}).get('Address','').strip().lower()==email
            and norm(c.get('BillAddr',{}).get('PostalCode'))==norm(payload['BillAddr']['PostalCode'])
            and norm(c.get('BillAddr',{}).get('Line1'))==norm(payload['BillAddr']['Line1'])):
        raise ValueError('Possible existing customer has different name, email, address, currency or active status. Review and map manually.')
    return c


def notify_review(session,row):
    admins=session.exec(select(User).where(User.role=='admin',User.is_active==True,User.is_verified==True)).all()
    for admin in admins:
        enqueue(session,f'qbo-customer-review:{row.company_id}:{row.attempts}:{admin.id}',admin.id,
                'ContractPros customer transfer needs review',
                f'Client account {row.company_id}: {row.last_error} No invoice or payment was created.', '/dashboard/timesheets')


def link(session,row,customer,payload):
    other=session.exec(select(QuickBooksClient).where(QuickBooksClient.customer_id==str(customer['Id']),QuickBooksClient.company_id!=row.company_id)).first()
    if other:raise ValueError('This QuickBooks customer is already linked to another platform account. Review manually.')
    session.add(QuickBooksClient(company_id=row.company_id,customer_id=str(customer['Id']),invoice_email=payload['PrimaryEmailAddr']['Address']))
    row.status='linked';row.last_error=None


def process_customer_sync(session,limit=10):
    if not enabled():return
    now=datetime.utcnow()
    ids=session.exec(select(QuickBooksCustomerSync.company_id).where(
        ((QuickBooksCustomerSync.status=='pending') & (QuickBooksCustomerSync.next_attempt_at<=now)) |
        ((QuickBooksCustomerSync.status=='creating') & (QuickBooksCustomerSync.updated_at<now-timedelta(minutes=15)))
    ).order_by(QuickBooksCustomerSync.company_id).limit(limit)).all()
    for cid in ids:
        row=None;posting=False
        try:
            if session.get(QuickBooksConnection,1):
                QBO(session).token();session.commit()  # Persist refresh rotation before any lookup failure.
            # This shared connection-row lock serialises duplicate searches and creates across companies.
            connection=session.exec(select(QuickBooksConnection).where(QuickBooksConnection.id==1).with_for_update()).first()
            row=session.exec(select(QuickBooksCustomerSync).where(QuickBooksCustomerSync.company_id==cid).with_for_update()).one()
            if row.status not in ('pending','creating'):session.commit();continue
            if row.status=='creating' and row.updated_at>datetime.utcnow()-timedelta(minutes=15):session.commit();continue
            if session.get(QuickBooksClient,cid):row.status='linked';row.last_error=None;session.add(row);session.commit();continue
            if not eligible(session,row.booking_id):
                if row.payload_json:raise ValueError('Booking no longer eligible after creation started; review the customer manually.')
                row.status='cancelled';session.add(row);session.commit();continue
            if not connection or connection.realm_id!=os.getenv('QBO_REALM_ID') or os.getenv('QBO_ENVIRONMENT') not in ('sandbox','production'):
                raise ValueError('Connect the configured RMC QuickBooks company before retrying.')
            if row.realm_id and row.realm_id!=connection.realm_id:raise ValueError('QuickBooks company changed. Review the prior transfer before mapping.')
            payload=json.loads(row.payload_json) if row.payload_json else customer_payload(session,cid)
            api=QBO(session)
            customer=match_customer(all_customers(api),payload)
            if customer:link(session,row,customer,payload)
            elif row.status=='creating':
                raise ValueError('Previous customer creation has an uncertain result. Check QuickBooks and map manually; no automatic duplicate will be created.')
            else:
                row.payload_json=json.dumps(payload);row.realm_id=connection.realm_id;row.status='creating';row.updated_at=datetime.utcnow();session.add(row);session.commit()
                # The durable marker survives a process crash. Recheck while holding the global lock.
                session.exec(select(QuickBooksConnection).where(QuickBooksConnection.id==1).with_for_update()).one()
                row=session.exec(select(QuickBooksCustomerSync).where(QuickBooksCustomerSync.company_id==cid).with_for_update()).one()
                if row.status!='creating':session.commit();continue
                if session.get(QuickBooksClient,cid):row.status='linked';session.add(row);session.commit();continue
                customer=match_customer(all_customers(api),payload)
                if not customer:
                    posting=True
                    customer=api.request('POST','customer',payload,{'requestid':f'cp-customer-{cid}'}).get('Customer',{})
                    if not customer.get('Id') or match_customer([customer],payload) is None:raise RuntimeError('Customer creation result requires review')
                link(session,row,customer,payload)
            row.attempts+=1;row.updated_at=datetime.utcnow();session.add(row);session.commit()
        except Exception as exc:
            # Never expose provider payloads/secrets. A create failure is uncertain, never blindly retried.
            session.rollback()
            row=session.exec(select(QuickBooksCustomerSync).where(QuickBooksCustomerSync.company_id==cid).with_for_update()).one()
            if row.status=='linked':session.commit();continue
            row.attempts+=1;row.updated_at=datetime.utcnow()
            if posting or row.status=='creating':
                row.status='review';row.last_error='Customer creation may have completed. Check QuickBooks and map manually before any retry.'
            elif isinstance(exc,ValueError):row.status='review';row.last_error=str(exc)
            else:
                row.status='pending' if row.attempts<5 else 'review'
                row.next_attempt_at=datetime.utcnow()+timedelta(minutes=min(60,2**row.attempts))
                row.last_error='QuickBooks customer lookup failed. No create was attempted; a safe retry is scheduled.' if row.status=='pending' else 'QuickBooks lookup repeatedly failed. Reconnect or review before retrying.'
            session.add(row);notify_review(session,row);session.commit()
