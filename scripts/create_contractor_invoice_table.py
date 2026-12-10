"""Additive schema change only; does not enable invoicing or create financial records."""
from app.db import engine
from models.work_billing import ContractorInvoice
from auth.models import User
from models.booking import Booking
from models.work_billing import WorkTimesheet
if __name__ == '__main__':
    ContractorInvoice.__table__.create(engine,checkfirst=True)
    print('Contractor invoice table ready; invoicing settings unchanged.')
