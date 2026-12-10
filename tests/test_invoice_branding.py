from io import BytesIO
import pytest
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from app.invoice_branding import brand_invoice_pdf


def test_multiple_pages_keep_original_totals_and_payment_instructions():
    buf=BytesIO(); c=canvas.Canvas(buf)
    for i in range(2):
        c.drawString(30,800,f'Original invoice page {i+1}')
        c.drawString(30,30,'GBP43.20; VAT GBP7.20; TEST BANK ending1234')
        c.showPage()
    c.save(); source=buf.getvalue()
    branded=PdfReader(BytesIO(brand_invoice_pdf(source)))
    assert len(branded.pages)==2
    for i,page in enumerate(branded.pages):
        text=page.extract_text()
        assert f'Original invoice page {i+1}' in text
        assert 'GBP43.20; VAT GBP7.20; TEST BANK ending1234' in text
        assert 'ContractPros' in text and 'RMC Engineering & Automation Ltd' in text
        assert len(page.images)>=1
        assert page.mediabox==PdfReader(BytesIO(source)).pages[i].mediabox


def test_invalid_document_cannot_be_sent():
    with pytest.raises(ValueError):brand_invoice_pdf(b'not a PDF')
