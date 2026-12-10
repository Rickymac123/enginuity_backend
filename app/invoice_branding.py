"""Brand delivered ContractPros PDFs without changing QuickBooks accounting records."""
from io import BytesIO
from pathlib import Path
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
        header = 94
        scale = (height - header) / height
        page = writer.add_blank_page(width, height)
        transform = (Transformation().translate(-float(original.mediabox.left), -float(original.mediabox.bottom))
                     .scale(scale).translate((width - width * scale) / 2, 0))
        page.merge_transformed_page(original, transform)
        overlay = BytesIO()
        c = canvas.Canvas(overlay, pagesize=(width, height))
        c.setFillColorRGB(.075, .055, .13)
        c.rect(0, height - 82, width, 82, fill=1, stroke=0)
        c.drawImage(str(Path(__file__).parent / 'assets' / 'contractpros-logo.png'),
                    22, height - 76, width=105, height=70, preserveAspectRatio=True,
                    anchor='c', mask='auto')
        c.setFillColorRGB(1, 1, 1)
        c.setFont('Helvetica-Bold', 10)
        c.drawRightString(width - 28, height - 30, 'RMC Engineering & Automation Ltd')
        c.setFont('Helvetica', 8)
        c.drawRightString(width - 28, height - 46, 'ContractPros | www.contractpros.co.uk')
        c.drawRightString(width - 28, height - 59, 'info@contractpros.co.uk')
        c.setStrokeColorRGB(.55, .34, .83)
        c.setLineWidth(2)
        c.line(0, height - 82, width, height - 82)
        c.save()
        page.merge_page(PdfReader(overlay).pages[0])
    writer.add_metadata({'/Title': 'ContractPros | RMC Engineering & Automation Ltd', '/Author': 'RMC Engineering & Automation Ltd'})
    output = BytesIO()
    writer.write(output)
    result = output.getvalue()
    if len(result) > MAX_BYTES:
        raise ValueError('Branded invoice PDF exceeds the safe email size limit')
    return result
