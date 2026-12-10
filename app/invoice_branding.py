"""Brand delivered ContractPros PDFs without changing QuickBooks accounting records."""
from io import BytesIO
from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.pdfgen import canvas

MAX_BYTES = 2_000_000


def brand_invoice_pdf(pdf: bytes) -> bytes:
    if not pdf.startswith(b'%PDF-') or len(pdf) > MAX_BYTES:
        raise ValueError('Invoice PDF is invalid or exceeds the safe size limit')
    reader = PdfReader(BytesIO(pdf))
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 20:
        raise ValueError('Invoice PDF is encrypted or has an unsupported page count')
    writer = PdfWriter()
    for original in reader.pages:
        original.transfer_rotation_to_content()
        width, height = float(original.mediabox.width), float(original.mediabox.height)
        if width < 300 or height < 400:
            raise ValueError('Invoice PDF page is too small for readable branding')
        header = 64
        scale = (height - header) / height
        page = writer.add_blank_page(width, height)
        transform = (Transformation().translate(-float(original.mediabox.left), -float(original.mediabox.bottom))
                     .scale(scale).translate((width - width * scale) / 2, 0))
        page.merge_transformed_page(original, transform)
        overlay = BytesIO()
        c = canvas.Canvas(overlay, pagesize=(width, height))
        c.setFillColorRGB(.28, .13, .52)
        c.setFont('Helvetica-Bold', 22)
        c.drawString(30, height - 28, 'ContractPros')
        c.setFont('Helvetica', 8)
        c.setFillColorRGB(.22, .22, .28)
        c.drawRightString(width - 30, height - 22, 'RMC Engineering & Automation Ltd')
        c.drawRightString(width - 30, height - 35, 'www.contractpros.co.uk | info@contractpros.co.uk')
        c.setStrokeColorRGB(.48, .32, .69)
        c.line(30, height - 48, width - 30, height - 48)
        c.save()
        page.merge_page(PdfReader(overlay).pages[0])
    writer.add_metadata({'/Title': 'ContractPros | RMC Engineering & Automation Ltd', '/Author': 'RMC Engineering & Automation Ltd'})
    output = BytesIO()
    writer.write(output)
    result = output.getvalue()
    if len(result) > MAX_BYTES:
        raise ValueError('Branded invoice PDF exceeds the safe email size limit')
    return result
