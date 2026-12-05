# SmartInvoice demo

[Download the two-minute offline walkthrough](smartinvoice-demo.mp4). It shows the running dashboard and the results from the supplied data. [Dashboard screenshots](screenshots/) and [sample mock integration outputs](samples/) are also included.

## Live walkthrough

1. Start a fresh instance and open http://127.0.0.1:8080. Select **Straight-through approval**. Inspect **Extracted fields**, then **SAP receipt**. The approved scope is five boxes and two locks for USD 490.
2. Run **Missing invoice information**. Open **Mailbox and review** and show the case ID, owner and invoice date request.
3. Run **Work-order mismatch**. Compare four serviced boxes with the six requested. This case remains in the review queue.
4. Run **Duplicate invoice**. Show the duplicate check and confirm the original mock SAP receipt remains the only receipt for that invoice.
5. Run **Scanned invoice**. Inspect OCR evidence and the ambiguous branch reference. Open **Download prepared results** to show the outcome workbook with payment JSON in the Authorised rows.
6. Open **AI mode** on the mismatch case. Run **Offline review** and expand the page and line evidence. Select **Auto** to demonstrate configured model routing or an outage fallback. Compare the provider trace and reopen **Audit trail** to see the recorded review.

[AI mode fallback screenshot](screenshots/08-ai-mode.jpg)

The organiser checklist expects an unlisted video URL in this file before the 06:00 hard freeze. Publish the walkthrough from the team account and add its URL before pushing the designated repository.
