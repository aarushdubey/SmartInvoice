# UC05 · SmartInvoice AI: Validation & Payment Automation

AI agent to process invoices from upload through validation, exception handling and mock SAP payment request creation.

Synthetic data only: no production, customer or employee data, no credentials. Files under 25 MB.

| File | What it is | Notes (columns, how it was generated) |
|---|---|---|
|data.zip |Contains synthetic pair of work-order and Invoice (one pair in each folder) | Use each pair of PDFs and classify the invoice accordingly |
|payment-request-template.json|Sample payment request in JSON format which need to be generated for every "Authorized" invoices|This file should be attached/referred in outcome.xlsx file|
|outcome.xlsx|Agent output should be recoded in this file for each pair of data|Attach/refer payment request json if the classification is "Authorized"|
