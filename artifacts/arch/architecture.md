# SmartInvoice architecture

UC05 uses a local invoice workflow with simulated SAP and email. The operator can request an additional scope review from the same case. The validation engine owns the invoice classification and payment decision.

## 1. System and deployment

The Windows launcher starts the Python HTTP service on `127.0.0.1:8080`. OCR, work-order retrieval, rule evaluation, mock integrations and SQLite run inside the local workspace. Hosted AI is optional.

[Open the deployment diagram as SVG](system-deployment.svg)

~~~mermaid
flowchart TB
    accTitle: SmartInvoice system and deployment
    Operator["Operator or reviewer"] --> Dashboard["Browser dashboard"]
    subgraph Local["Local machine"]
        Dashboard --> API["SmartInvoice HTTP API<br/>127.0.0.1:8080"]
        API --> Intake["Case workflow<br/>PDF extraction, OCR and validation rules"]
        References[("Work orders and<br/>synthetic reference records")] --> Intake
        Intake --> Mocks["Mock SAP and mailbox"]
        Intake --> DB[("SQLite<br/>Cases, receipts, mail and audit")]
        Mocks --> DB
        API --> Review["AI mode<br/>Read-only evidence review"]
        DB -->|Case evidence| Review
        Review -->|Review audit event| DB
        Review <-->|Local inference| Ollama["Optional Ollama<br/>127.0.0.1:11434"]
        References --> Batch["Isolated batch rerun"]
        Batch --> Outputs["Outcome workbook, payment JSON and audit export"]
    end
    subgraph Hosted["Optional hosted inference"]
        Portkey["Portkey gateway"] --> Groq["Groq"]
    end
    Review -->|Typed facts from bundled fixtures via HTTPS| Portkey
    Review -->|Direct HTTPS when using a Groq key| Groq
    classDef optional fill:#eef4fd,stroke:#477598,color:#17324a
    classDef store fill:#ecf7f2,stroke:#328264,color:#174436
    class Review,Ollama,Portkey,Groq optional
    class References,DB,Outputs store
~~~

The interactive dashboard uses `state/smartinvoice.sqlite3` by default. The batch command reruns the supplied pairs in a temporary database and exports its own results. Raw invoice bytes are processed in memory. Supporting attachments are represented by SHA-256 digests in case records and mock receipts.

## 2. Invoice validation and human review

[Open the validation sequence as SVG](invoice-validation-sequence.svg)

~~~mermaid
sequenceDiagram
    accTitle: SmartInvoice invoice validation and human review
    actor Operator
    participant App as SmartInvoice API
    participant OCR as PDF and OCR
    participant Ref as Reference lookup
    participant Policy as Approval policy
    participant Store as SQLite and mocks
    Operator->>App: Upload an invoice or run a demo
    App->>OCR: Extract text and run OCR as needed
    OCR-->>App: Return fields, confidence and sources
    App->>Ref: Look up work order and reference data
    Ref-->>App: Return approved scope and commercial terms
    App->>Store: Begin transaction and read invoice history
    App->>Policy: Compare evidence and apply approval rules
    Policy-->>App: Findings, confidence and classification
    alt Every validation and approval check passes
        App->>Store: Record Authorised and create one mock SAP receipt
    else A check fails or confidence is low
        App->>Store: Save review case and mock email for the responsible role
    end
    Store-->>App: Committed case and audit events
    App-->>Operator: Show findings and receipt or exception
    opt Operator handles a queued exception
        Operator->>App: Reject or request or submit a correction
        App->>Store: Record reviewer and reason
        Note over App,Policy: A revised invoice enters full validation again.
    end
~~~

Only Authorised rows contain payment JSON in the batch workbook. The other classifications are Work not done, Dispute and Need Review. A retry to the mock SAP endpoint returns the stored receipt for the same validated case.

## 3. AI routing and guardrails

[Open the AI routing diagram as SVG](ai-provider-routing.svg)

~~~mermaid
flowchart TB
    accTitle: SmartInvoice AI provider routing and guardrails
    Start["Open AI mode for a case"] --> Data["Project typed facts and review codes"]
    Data --> Mode{"Model review allowed?"}
    Mode -->|Offline selected or input blocked| Offline["Offline scope finding and next step"]
    Mode -->|Auto and input allowed| List["Order providers:<br/>Groq for bundled fixtures, then Ollama"]
    List --> Next{"Provider left?"}
    Next -->|No| Offline
    Next -->|Yes| Call["Call next provider. Check JSON,<br/>case allowlist and optional Colang."]
    Call -->|Error or rejected output| Next
    Call -->|Accepted| Result["Resolve local citations, compare scope findings<br/>and record the provider trace"]
    Offline --> Result
    classDef local fill:#ecf7f2,stroke:#328264,color:#174436
    classDef model fill:#eef4fd,stroke:#477598,color:#17324a
    class Offline,Result local
    class List,Call model
~~~

Auto uses the offline result when extraction flags document instructions or an enabled Colang input check is unavailable or blocked. The hosted route checks the invoice hash against the bundled synthetic set. Model requests carry typed service counts, evidence flags and check codes. The application uses the credential in the authentication header and requires the model reply to contain a scope label and an allowed focus code.

The dashboard records provider outcomes, latency, token totals when reported, and agreement with the offline scope check. The labeled evaluation command reports correctness and sample coverage separately for each provider used. An accepted model reply is evidence for the reviewer. The deterministic workflow controls invoice state transitions.

## Implementation map

| Component | Code | Responsibility |
|---|---|---|
| Local HTTP API | [`__main__.py`](../../code/src/smartinvoice/__main__.py) | Intake, case decisions, advisory review and metrics endpoints |
| Document evidence | [`documents.py`](../../code/src/smartinvoice/documents.py), [`extract.py`](../../code/src/smartinvoice/extract.py) | PDF and OCR, normalized facts, source locations and redacted excerpts |
| Case policy | [`rules.py`](../../code/src/smartinvoice/rules.py), [`reference.json`](../../code/src/smartinvoice/reference.json) | Commercial validation, confidence and duplicate checks, synthetic master and policy records |
| State and mock tools | [`service.py`](../../code/src/smartinvoice/service.py) | Work-order lookup, SQLite transactions, review queue, mock email and idempotent SAP receipts |
| AI review | [`agent.py`](../../code/src/smartinvoice/agent.py), [Colang configuration](../../code/src/smartinvoice/guardrails/) | Typed context, gateway and fallback routing, output enforcement and evidence citations |
| Batch output | [`export.py`](../../code/src/smartinvoice/export.py) | Template-based workbook and separate payment and audit files |

[Windows setup](../../README.md#windows-installation) · [Mock API contract](API.md) · [Evaluation](../evaluation/REPORT.md)
