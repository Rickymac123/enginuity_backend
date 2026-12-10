# Approved supplier bills

New RMC approvals can create unpaid QuickBooks Bills, independent of automatic client invoicing. CONTRACTOR_BILLS_ENABLED=false disables bill processing. Historical accepted invoices are not backfilled. Payments are always manual; no BillPayment, bank or transfer operations exist.

Admin downloads/checks the contractor PDF, selects an existing active GBP QuickBooks supplier, an expense/cost-of-sales account, and a purchase VAT code matching the declared0% or20%. Admin confirms identity/reference/amounts/VAT and due date (default invoice date+7 days). Complex/reverse-charge/CIS or adjusted invoices require separate accounting handling. Supplier identity is an explicit human check; no new vendor is inferred from a person's name. PDF stays in private ContractPros storage, not copied to QuickBooks in this release.

Approval and durable bill task commit together. Stable request ID, connection-row lock, one task per invoice and unique realm/vendor/normalised-reference protect duplicate processing. Existing provider bills are searched by vendor, including paid bills; exact reference/date/cost/VAT/account/currency match is reused. Conflicts or uncertain POST results are held for review and notified to admins. Check QuickBooks action is read-only reconciliation; it cannot create another bill or payment. Old manual bills require full matching details before linking. Referenced invoice numbers over21 characters require correction rather than silent truncation.

The created bill contains original supplier invoice number/date, chosen due date, contractor net cost without markup, VAT, purchase account and timesheet reference. Bill recorded is not a payment confirmation. Full paid-status reconciliation is not included.

Validation: local unit/API tests cover required admin confirmation, duplicate reuse, conflicting bill, lost POST response, incorrect total/VAT, role isolation and disabled worker. PostgreSQL race test proves one bill POST for competing workers. Real UK sandbox approval made bills187(noVAT GBP320) and188(20%VAT GBP384); repeat workers reused both and balances remained unpaid. No production bill or payment created during QA.
