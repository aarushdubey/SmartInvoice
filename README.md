# SmartInvoice AI

SmartInvoice validates synthetic facilities invoices against approved work and commercial terms. The offline workflow records a mock SAP payment request or routes an exception with source evidence. The same case workspace provides an optional AI review. This submission covers UC05 for Team T22.

## Table of Contents

- [Problem](#problem)
- [Solution](#solution)
- [Architecture](#architecture)
- [How to run](#how-to-run)
- [Tech stack](#tech-stack)
- [Security](#security)
- [Team](#team)

## Problem

Facilities invoice reviewers compare Corrigo work orders and vendor completion notes, investigate discrepancies and prepare valid invoices for payment. The problem statement estimates 1,500 monthly reviews at five minutes per invoice. The supplied ZIP contains 20 synthetic pairs, including 10 scanned pairs. It tests quantities in words and digits, missing counts, overbilling, ambiguous service evidence and a duplicate invoice number.

## Solution

Upload a local PDF or raster image, or select one of the built-in scenarios. The app reads the invoice, retrieves its work order and synthetic reference data, and checks supplier, location, field ticket, scope, rates, totals, tax, terms, anomalies, approval limit and evidence confidence. The operator can inspect the original page and line references, see the payment receipt or mock email, and follow the audit trail. A reviewer can request corrected evidence or reject an exception. A replacement invoice follows the full validation path.

The four workbook labels are **Authorised**, **Work not done**, **Dispute** and **Need Review**. Only Authorised rows contain payment JSON in column F. The ZIP also includes separate payment payload files. See the [generated output](artifacts/evaluation/outcome.xlsx), [evaluation report](artifacts/evaluation/REPORT.md), [demo](artifacts/demo/DEMO.md), and [submission deck](docs/CodeItOn_LT_Demo_UC05_Team22_2026.pptx).

The shipped offline workflow uses OCR and domain language rules to build evidence. The payment policy is deterministic. Codex assisted with the prototype, tests and documentation.

### AI mode

Open a case, select **AI mode**, and run a review. It compares the requested, reported and billed service scope, selects a next step from the case’s open checks and cites the supporting page and lines. A disagreement prompts the reviewer to verify the cited evidence. Each run records the provider, fallback causes, latency, token usage when reported, and agreement with the offline scope check in the local audit trail.

**Offline review** runs without a model download or network. **Auto** tries Groq through Portkey when configured, or Groq directly with a Groq API key. It then tries local Ollama and finally the offline review. The hosted path accepts only bundled synthetic invoices verified by hash. For other synthetic uploads, Auto starts at Ollama. Both providers receive only typed service counts, evidence flags and check codes. The model has two enumerated outputs and no tools. Page citations come from stored evidence.

The built-in checks always enforce typed input projection and strict output validation. Optional Colang input and output flows add local deterministic checks. See [Windows setup and model configuration](#windows-installation).

## Architecture

The browser submits files to a local Python service. The service prefers PDF text and uses Tesseract's English LSTM model on raster pages by default, then normalises the extracted amounts, service descriptions and quantities. Manual invoices use the uploaded work-order register. Demo invoices use the supplied ZIP. Both use the companion fixtures for supplier, rate card, contacts, accounting and approvals. SQLite records validation, reviewer actions, mock mail and idempotent SAP receipts in transactions. Exports populate a copy of the supplied Excel template and generate payment files.

- [Architecture diagrams, trust boundaries and code map](artifacts/arch/architecture.md)
- [Mock API contract and examples](artifacts/arch/API.md)
- OpenAPI is available at GET /openapi.json when running.

## How to run

Extract the project ZIP if needed. Open PowerShell in the folder containing this README and `Start-SmartInvoice.cmd`. In this workspace it is `D:\SmartInvoice`.

### Windows installation

1. Install **64-bit Python 3.11** with the Python launcher. The project bundles Windows OCR wheels for CPython 3.11 x64. [Python Windows installer](https://www.python.org/downloads/release/python-3119/#files)
2. Open a new PowerShell window and run the commands below. On first launch, the script creates `.venv` and installs the bundled dependencies from `code/vendor`. Python, the project files and a browser are enough for the offline demo.
3. Open [SmartInvoice](http://127.0.0.1:8080) and choose **Straight-through approval**. Open **SAP receipt** to verify the mock payment or **Work-order mismatch** to see an exception. For an offline AI review, open the case’s **AI mode** tab and select **Offline review**.
4. Keep the terminal open while using the app. Press **Ctrl+C** to stop it.

~~~powershell
Set-Location 'D:\SmartInvoice'
py -3.11 -c "import struct; print(struct.calcsize('P') * 8)"
.\Start-SmartInvoice.cmd start
~~~

The Python check should print `64`. If your installation makes Python 3.11 available as `python.exe`, use the same check with `python` in place of `py -3.11`.

### Upload your own synthetic files

1. In **Manual uploads**, select your work-order PDFs or images and click **Register work orders**. Review the per-file results before submitting the corresponding invoices. Registering the same file again is safe. A different file with the same work-order number produces a conflict and the original registration stays in place.
2. Select your invoice files and click **Validate invoices**. The app submits files one at a time and continues after per-file errors. It matches the work-order number read from the invoice against your uploads. A missing match goes to **Need Review**. If you register the missing order later, re-submit the invoice through that case’s **Submit corrected evidence** form.
3. Open **Upload results** for the four report classifications, Excel download, or ZIP with payment JSON. The report includes current manual invoice cases from this workspace. Only **Authorised** cases receive mock payment requests. **Reset demo** preserves manual registrations and cases.

You can select more than 20 files. The 12 MiB limit applies per file, or to the invoice and its supporting files together. Select a single invoice to attach up to three supporting files. PDFs are limited to 12 pages, and primary images can be PNG, JPEG or single-page TIFF. The bundled supplier, contract, rate card and approval rules still govern the decision.

### Handwritten scans

Local OCR is the default. To read handwritten synthetic images or PDFs, configure an Azure Document Intelligence resource and select **Handwriting OCR · Azure** in the upload panel. This mode sends the complete selected work order or invoice to Azure. OCR text, confidence and source locations feed the same validation rules. If Azure cannot read a file, its error appears in the upload results. [Azure Document Intelligence Read OCR](https://learn.microsoft.com/en-us/azure/ai-services/document-intelligence/concept-read)

Set these variables in the PowerShell window that starts SmartInvoice. Use your resource endpoint and enter the key at the masked prompt.

~~~powershell
$env:SMARTINVOICE_AZURE_OCR_ENDPOINT = 'https://YOUR-RESOURCE.cognitiveservices.azure.com'
$env:SMARTINVOICE_AZURE_OCR_KEY = ([pscredential]::new('azure', (Read-Host 'Paste Azure OCR key' -AsSecureString))).GetNetworkCredential().Password
.\Start-SmartInvoice.cmd start
~~~

### Groq API key on Windows

The repository contains no Groq key. The Python backend reads the `GROQ_API_KEY` environment variable from the PowerShell session that starts SmartInvoice. The file `.env.example` is a reference for variable names. The app reads process environment variables. [Groq API keys](https://console.groq.com/keys) · [Groq quickstart](https://console.groq.com/docs/quickstart)

Stop any running instance before changing its configuration. In PowerShell, run the following and paste the key at the masked prompt. Keep the start command in the same terminal so the launcher inherits the value.

~~~powershell
Set-Location 'D:\SmartInvoice'
$env:GROQ_API_KEY = ([pscredential]::new('groq', (Read-Host 'Paste Groq API key' -AsSecureString))).GetNetworkCredential().Password
.\Start-SmartInvoice.cmd start
~~~

In the dashboard, choose a bundled demo such as **Work-order mismatch**, open **AI mode**, select **Auto**, and click **Run AI review**. Look for `Groq` and `accepted` in the provider trace. A custom upload skips hosted inference. The default Groq model is `openai/gpt-oss-20b`. Accounts with access to Llama 3.3 can set `$env:SMARTINVOICE_GROQ_MODEL = 'llama-3.3-70b-versatile'` before launch. Closing the PowerShell window clears a key set with the command above. [Groq model availability](https://console.groq.com/docs/deprecations)

### Optional Portkey, Ollama and Colang setup

**Portkey gateway.** Create a Groq provider integration in Portkey’s Model Catalog using your Groq credential. In the same PowerShell window that will start SmartInvoice, set the gateway key and your actual provider slug. A configured Portkey route takes precedence over direct Groq. A failed gateway call falls through to Ollama. For direct Groq, start the app with `GROQ_API_KEY` set and no `PORTKEY_API_KEY` in that session. [Portkey authentication](https://github.com/Portkey-AI/docs-core/blob/main/api-reference/inference-api/authentication.mdx)

~~~powershell
$env:PORTKEY_API_KEY = ([pscredential]::new('portkey', (Read-Host 'Paste Portkey API key' -AsSecureString))).GetNetworkCredential().Password
$env:SMARTINVOICE_PORTKEY_PROVIDER = '@groq'
~~~

**Ollama fallback.** Install Ollama for Windows and open a new terminal. Pull the local model once while online. The Windows app normally starts the server in the background. The API check below should list `llama3.2:3b`. To disable cloud features, set `OLLAMA_NO_CLOUD=1` for the Ollama process and restart it. SmartInvoice connects to `127.0.0.1:11434` from its own host or container. [Ollama for Windows](https://docs.ollama.com/windows) · [Ollama local-only mode](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features)

~~~powershell
ollama pull llama3.2:3b
Invoke-RestMethod http://127.0.0.1:11434/api/tags | Select-Object -ExpandProperty models | Select-Object name
~~~

**Colang guardrails.** After the first launch creates `.venv`, stop SmartInvoice, install the optional NeMo package while online, then enable the rails and restart. A model input blocked by the configured rail returns the offline review. Rejected output advances to the next available provider. [NeMo input and output checks](https://docs.nvidia.com/nemo/guardrails/latest/run-guardrailed-inference/using-python-apis/check-messages)

~~~powershell
.\.venv\Scripts\python.exe -m pip install -r .\code\requirements-colang.txt
$env:SMARTINVOICE_COLANG = '1'
.\Start-SmartInvoice.cmd start
~~~

### Tests and exports

~~~powershell
.\Start-SmartInvoice.cmd test
.\Start-SmartInvoice.cmd batch
~~~

Run either command from the project folder. Batch export processes the 20 supplied pairs in isolated state and writes `artifacts/generated/outcome.xlsx`, `cases.json`, `audit.jsonl`, and the `payments/` folder. **Download prepared results** in the dashboard provides the prepared workbook and payment JSONs.

Evaluate the AI review on six hand-labeled synthetic scope scenarios. Replace `offline` with `auto` to measure configured providers and fallback coverage by route.

~~~powershell
$env:PYTHONPATH = 'code/src'
.venv/Scripts/python.exe -m smartinvoice --evaluate-agent offline
~~~

In a second PowerShell window, these calls verify the running API and show its receipts after the successful demo scenario.

~~~powershell
Invoke-RestMethod http://127.0.0.1:8080/health
Invoke-RestMethod http://127.0.0.1:8080/mock/sap/payment-requests
~~~

If port 8080 is occupied, run `powershell -NoProfile -ExecutionPolicy Bypass -File code\run-offline.ps1 -Port 8081` and open http://127.0.0.1:8081.

### Provider troubleshooting

| AI mode trace | What to check |
|---|---|
| Groq unconfigured | Set the key before launch in the terminal that starts the app. Restart an already running instance. |
| Groq fixture only | Use a bundled demo invoice to verify hosted inference. |
| Groq HTTP error | Open the AI review event under **Audit trail** and check the recorded HTTP status. Check key, model access and rate limit at the provider. |
| Ollama unavailable | Confirm the Ollama service responds on port 11434 and lists the configured model tag. |
| Colang unavailable | Install the optional requirements in the project's `.venv`, then restart. |

### Docker on Linux x86-64

Prime the python:3.12-slim base image once while connected, or use the copy already available in the evaluator's image cache. The build installs all wheels from the repository with networking disabled.

~~~sh
docker build --network=none -t smartinvoice .
docker run --rm -p 127.0.0.1:8080:8080 smartinvoice
docker run --rm --network=none smartinvoice python -m pytest -q -p no:cacheprovider
~~~

For persistent demo state across container restarts, mount a Docker named volume at /state. Start with a fresh volume for a repeatable demonstration.

### Where to find the code

| Folder | Contents |
|---|---|
| [`code/src/smartinvoice/`](code/src/smartinvoice/) | API, validation rules, OCR, mock integrations, and dashboard |
| [`code/test/`](code/test/) | Offline tests for the API, sample invoices, and payment controls |
| [`docs/Data and FAQs/`](docs/Data%20and%20FAQs/) | Supplied invoice pairs and templates |
| [`artifacts/`](artifacts/) | Generated Excel, payment files, demo, and architecture |

## Tech stack

- **Frontend:** Native HTML, CSS and JavaScript.
- **Backend:** Python standard library HTTP server and local workflow rules.
- **Extraction:** pypdf (BSD-3-Clause), PDFium via pypdfium2 (Apache-2.0 or BSD-3-Clause wrapper), Pillow (HPND), and tesserocr (MIT) with Tesseract and tessdata_fast (Apache-2.0). [OCR wrapper](https://pypi.org/project/tesserocr/) · [English model source](https://github.com/tesseract-ocr/tessdata_fast/tree/4.1.0).
- **Database and test tooling:** SQLite (public domain) and pytest (MIT). Wheel archives include package licensing metadata.
- **Runtime:** vendored Python wheels and a local English OCR model. The supplied Linux wheels target Python 3.12 x86-64 and the optional native Windows set targets Python 3.11 x64.

## Security

- Use only supplied or team-created synthetic records. Optional hosted review sends the projected facts of bundled synthetic invoices only. Local validation requires no cloud access, SMTP, ERP access or bank accounts.
- Document text is data. Suspected instruction-like text is flagged. Rules and tool calls come from application code. The UI renders document text as text and the workbook writes values as literal cells.
- Upload sizes, pages, pixels and concurrent intake are bounded. Originals are processed locally in memory. Hashes, redacted excerpts and structured evidence are recorded. Intake can attach up to three supplemental files. Their digests appear in the audit and mock SAP receipt. The primary invoice and trusted work order supply validation evidence.
- The mock SAP API accepts only a case ID, applies the stored validation gate and returns an existing receipt upon retry. The write transaction serializes duplicate checks and enforces unique supplier and invoice/work-order combinations.
- Configuration names are in .env.example. Local state is ignored by git. The container uses a non-root user. The demo is designed for localhost with synthetic data. Reviewer labels are operator-entered, and a production deployment would require authenticated roles and managed document retention.
- The parser is tuned for English maintenance records. OCR can struggle with handwriting, severe degradation and unfamiliar layouts. Confidence is a quality signal. Omitted service dates use invoice date for the contract date check. The supplied documents have no bank routing or account data. Mock notifications use addresses under smartinvoice.example.

## Team

Team T22, roster recorded in [submission.yaml](submission.yaml). Presentation and submission ownership are assigned by the team.

| GitHub handle | Membership |
|---|---|
| manojkothakota | Team T22 |
| KeshavGoel597 | Team T22 |
| saimanoharigodavarty | Team T22 |
| aarushdubey | Team T22 |
| Namaha-51 | Team T22 |
