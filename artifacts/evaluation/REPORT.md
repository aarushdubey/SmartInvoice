# SmartInvoice evaluation

## Method

We compared the offline workflow against team-reviewed labels for the 20 supplied work-order/invoice pairs. Labels use the FAQ categories and the broader PDF controls for ambiguous field evidence, duplicate risks and unapproved rates. We read the source documents to establish the expected invoice number, date, linked work order and total. These fixtures also informed the parser and rules. The results are an in-sample demonstration without organiser ground truth or an independent production sample.

## Extraction and throughput

| Field | Correct | Total |
|---|---:|---:|
| workOrderNumber | 20 | 20 |
| invoiceNumber | 20 | 20 |
| invoiceDate | 20 | 20 |
| amount | 20 | 20 |

The Windows Python 3.11 verification run processed 20 pairs, 40 PDFs and 20 scan pages in 63.6 seconds before file export. OCR runs locally. The source PDFs report planning assumptions for the existing manual process. The demo did not measure manual turnaround or a speed-up.

## Classification and payment safety

20/20 classifications agreed with the reviewed labels. The batch produced 5 mock SAP requests. Against the review labels, incorrect automatic authorisations were 0 and missed authorisations were 0. 5 eligible invoices received a receipt.

| Reviewed label | Authorised | Work not done | Dispute | Need Review |
|---|---:|---:|---:|---:|
| Authorised | 5 | 0 | 0 | 0 |
| Work not done | 0 | 5 | 0 | 0 |
| Dispute | 0 | 0 | 6 | 0 |
| Need Review | 0 | 0 | 0 | 4 |

A nonpayment classification describes the business evidence. Every failed or review check blocks mock SAP creation. Low OCR confidence is tested independently even when the financial fields otherwise agree. An ambiguous labour description or field-ticket location remains held even if rate, quantity and total reconcile.

## Case-by-case results

| Work order | Reviewed label | App label | Mock SAP | Evidence summary |
|---|---|---|---|---|
| WO-101-A | Authorised | Authorised | Yes | Requested, completed and billed scope match. Supplier, contract, rates, tax, duplicate and approval checks passed. |
| WO-102-A | Work not done | Work not done | No | The notes report no completed work. Invoice exceptions include invoice total is zero or negative. Amount is unavailable, nonpositive, or above the USD 650.00 approval limit. |
| WO-103-A | Dispute | Dispute | No | Work order requests 6 SD box maintenance, 2 lock replacement. Notes report 4 SD box maintenance, 2 lock replacement. |
| WO-104-A | Need Review | Need Review | No | Completion language is approximate or ambiguous. Obtain a verified count. |
| WO-105-A | Authorised | Authorised | Yes | Requested, completed and billed scope match. Supplier, contract, rates, tax, duplicate and approval checks passed. |
| WO-106-A | Work not done | Work not done | No | The completion notes state no count of completed maintenance. Invoice lines, total, or the approved work-order limit could not be read. Amount is unavailable, nonpositive, or above the USD 650.00 approval limit. |
| WO-107-A | Dispute | Dispute | No | Work order requests 4 SD box maintenance, 1 lock replacement. Notes report 4 SD box maintenance, 3 lock replacement. Invoice exceptions include total exceeds approved work-order limit. |
| WO-108-A | Dispute | Dispute | No | Invoice exceptions include unit rates outside the contract, total exceeds approved work-order limit. |
| WO-109-A | Authorised | Authorised | Yes | Requested, completed and billed scope match. Supplier, contract, rates, tax, duplicate and approval checks passed. |
| WO-110-A | Work not done | Work not done | No | The notes report no completed work. Invoice exceptions include invoice total is zero or negative. Amount is unavailable, nonpositive, or above the USD 650.00 approval limit. |
| WO-111-A | Authorised | Authorised | Yes | Requested, completed and billed scope match. Supplier, contract, rates, tax, duplicate and approval checks passed. |
| WO-112-A | Work not done | Work not done | No | The completion notes state no count of completed maintenance. Invoice lines, total, or the approved work-order limit could not be read. Amount is unavailable, nonpositive, or above the USD 650.00 approval limit. |
| WO-113-A | Dispute | Dispute | No | Work order requests 6 SD box maintenance, 2 lock replacement. Notes report 6 SD box maintenance, 2 lock inspection. |
| WO-114-A | Need Review | Need Review | No | Completion language is approximate or ambiguous. Obtain a verified count. Lowest available critical-field confidence 76%; policy threshold 79%. |
| WO-115-A | Authorised | Authorised | Yes | Requested, completed and billed scope match. Supplier, contract, rates, tax, duplicate and approval checks passed. |
| WO-116-A | Work not done | Work not done | No | The completion notes state no count of completed maintenance. Invoice lines, total, or the approved work-order limit could not be read. Amount is unavailable, nonpositive, or above the USD 650.00 approval limit. |
| WO-117-A | Dispute | Dispute | No | Work order requests 5 SD box maintenance. Notes report 7 SD box maintenance. Invoice exceptions include total exceeds approved work-order limit. |
| WO-118-A | Need Review | Need Review | No | This supplier has already used the invoice number. |
| WO-119-A | Dispute | Dispute | No | Work order requests 5 lock replacement. Notes report 2 lock replacement. |
| WO-120-A | Need Review | Need Review | No | Completion language is approximate or ambiguous. Obtain a verified count. |

## Demonstration and regression coverage

- The organiser self-check passed the Docker build, offline test execution and HTTP startup probe. All 23 tests passed in Linux. The Windows offline launcher also passed all 23 tests.
- A local browser smoke test exercised the five demo scenarios and both SAP response paths. It observed one mock receipt, four exception messages and zero outbound page requests.
- WO-101-A processes a healthy invoice and returns the same mock receipt on retry.
- A team-created WO-105-A invoice with no date assigns vendor billing and stores the mock message.
- WO-103-A identifies four serviced boxes against six authorised.
- WO-108-A identifies the USD 65 unit charge against the USD 50 contract rate.
- WO-118-A repeats a previously used supplier invoice ID. Concurrent identical submissions create at most one receipt.
- WO-104-A, WO-114-A and WO-120-A illustrate ambiguous replacement, asset identity and location.
- The offline suite also covers correction and revalidation, malformed input, raster uploads, unsupported tax, wrong supplier, changed bank details and instruction-like text.

## AI review and export verification

- The current offline batch returned 5 Authorised, 5 Work not done, 6 Dispute and 4 Need Review. Five workbook payment cells parsed as JSON and matched the corresponding files in the prepared ZIP. The other 15 payment cells were blank.
- The offline AI review matched all six hand-labeled scope examples used by `--evaluate-agent`. They cover scope match, no work, mismatch and ambiguous evidence, including a price dispute where the scope itself matches. This small in-sample check measures scope review, a different task from invoice classification.
- Windows HTTP tests verified the request shape, Portkey routing, rejection of out-of-scope output, Ollama fallback, recovery to offline rules during provider failures, audit counters, and supporting-document digests. The local browser exercised the offline and automatic paths on the work-order mismatch case.
- NeMo Guardrails ran both Colang flows. The input rail accepted projected facts and blocked an extra raw invoice field. The output rail accepted valid review JSON and blocked a proposed payment action.
- Live Groq, Portkey, and Ollama response quality and latency require configured providers. Agreement with the offline scope check is an operational indicator. The evaluation command reports labeled scope agreement and sample coverage per provider, including offline fallbacks.

## Limits

The existing run covers one synthetic supplier, two service categories, English text and the supplied contract assumptions. It measures field agreement for four key fields. No validated estimate of generalisation, extraction precision across field types, or production time savings is available.
