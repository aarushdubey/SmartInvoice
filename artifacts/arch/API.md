# Local mock API

Start SmartInvoice and visit http://127.0.0.1:8080/openapi.json for the machine-readable contract. All routes use synthetic data and local SQLite.

| Method and route | Result |
|---|---|
| GET /health | Service and integration mode |
| POST /api/invoices?workOrder=WO-101-A | New case from application/octet-stream or multipart form data with an `invoice` and up to three `attachment` files |
| POST /api/demo/success | Process the supplied passing invoice |
| GET /api/cases/{caseId} | Extracted fields, linked records, checks, audit and action |
| GET /mock/work-orders/{workOrder} | Trusted local work-order evidence |
| GET /mock/suppliers/V-204 | Supplier record |
| GET /mock/contracts/SOW-SD-2026 | Contract and rate card |
| GET /mock/approval-rules | Approval limit and accounting mapping |
| GET /mock/mailbox | Stored simulated exception email |
| POST /api/cases/{caseId}/review | Reviewer decision and reason |
| POST /api/cases/{caseId}/agent | Read-only scope review with evidence references and provider trace. Supply `{"mode":"offline"}` or `{"mode":"auto"}`. |
| GET /api/agent/metrics | Provider attempt counts, rejections, errors, latency, reported tokens and offline-policy agreement |
| POST /mock/sap/payment-requests | Validated case ID to idempotent SAP receipt |
| GET /mock/sap/payment-requests | Stored receipts |
| GET /api/batch/outcome.zip | Fresh workbook with inline payment JSON and separate matching JSON payload files |

**Demonstrate a payment**

~~~sh
curl -s -X POST http://127.0.0.1:8080/api/demo/success
~~~

Use the response id as caseId. A successful retry returns the original accepted receipt. A case with an exception returns 409. Sending application-chosen amounts or any field beyond caseId returns 422.

~~~sh
curl -s -X POST http://127.0.0.1:8080/mock/sap/payment-requests \
  -H "Content-Type: application/json" \
  -d '{"caseId":"CASE-paste-the-returned-id"}'
~~~

**Demonstrate a review**

POST /api/demo/missing creates a case with no invoice date and sends it to the mock mailbox. Review requests use JSON with action (reject or request_correction), reviewer and note. To submit corrected evidence, upload a new PDF to POST /api/invoices?correction=CASE-id and send X-Reviewer and X-Review-Note headers. Supply workOrder if needed. Corrected evidence is evaluated under the same approval rules.

**Document evidence**

PDF text uses page and extracted layout line. OCR evidence adds a normalised bounding rectangle on the deskewed page. Cents in extracted facts and rate cards are integers. Payment payload amounts are USD decimal numbers, matching the organiser template.
