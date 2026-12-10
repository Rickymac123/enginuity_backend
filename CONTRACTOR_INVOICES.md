# Contractor invoice submissions

Contractors and agencies submit their own PDF against an approved timesheet. Only the owning supplier and RMC administrators can read it. Client users cannot see invoice metadata, VAT number or PDF.

Submission stores the expected contractor amount from the approved rate snapshot. The supplier declares either no VAT or standard UK VAT, and confirms the PDF matches. This is not OCR or VAT-number verification: RMC must inspect the document. Other tax treatment and adjustments go to support. Administrators can return a submission with a reason, or record it checked. Replacements retain the previous version. There is no QuickBooks Bill, payment, or automatic client-invoice action on these routes.

Release: `python -m scripts.prepare_launch` creates the additive ContractorInvoice table before code starts (Render's configured pre-deploy command). Keep WORK_INVOICING_ENABLED=false. PDFs use the existing private bucket under contractor-invoices/ and are included in whole-bucket private backups. Apply the agreed accounting-evidence retention policy and legal holds; do not expose the bucket publicly. Rolling backup expiry is separate from original-document retention.

Rollback: roll code back; retain the additive table and private documents. Do not drop the table or delete submitted PDFs.

Validation: focused access-control, VAT, correction, replay, invalid-file and storage-failure tests; isolated browser upload, return, resubmit, admin review and PDF download; company view excludes supplier invoice controls. Live supplier uploads have not been exercised by this release rehearsal.
