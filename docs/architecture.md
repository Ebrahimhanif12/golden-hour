
```mermaid
flowchart LR
  City["Byte City<br/>Test Runner / Evaluator"]
  City -- "POST /events (Bearer key)" --> Intake["Event intake<br/>auth, idempotent store, 200 at once"]
  Intake --> Q[("events table<br/>durable queue")]
  Q --> W["Per-run ordered worker<br/>restart catch-up via inbox"]
  W --> Agent["Per-case agent tasks"]
  Agent --> Triage["Triage<br/>intent, language, claims, red flags"]
  Agent --> Inv["Investigate<br/>lookups, money trace, watch"]
  Agent --> Rules["Bank rule selection<br/>in-force policies, rule changes"]
  Agent --> Act["Act<br/>freeze, confirm, release, reply, close"]
  Act -- "City API: rate limit, retries, idempotency keys" --> City
  Docs["Document ingest<br/>text + OCR, read once"] --> Pol[("Bank policies")]
  Pol --> Rules
  LLM["OpenAI gpt-4.1 / 4.1-mini<br/>cost tracked per case"] -.-> Triage & Rules & Docs
  Agent --> Rec[("Records: cases, steps,<br/>freezes, costs – Postgres")]
  Rec --> API["/api – JWT, bank scoping"]
  API --> FE["Front end<br/>admin panel, bank portal"]
```

```mermaid
sequenceDiagram
  participant C as Byte City
  participant B as Backend
  participant L as LLM
  C->>B: MESSAGE (theft claim)
  B-->>C: 200 OK at once
  B->>L: triage (intent, claims)
  B->>C: open case
  B->>C: look up transfer, trace money across banks
  B->>C: WATCH_ACCOUNT on accounts holding money
  B->>C: ASK_CALLER (evidence the bank's rule needs)
  C->>B: ACTION_RESULT (statement ST-…)
  B->>C: REQUEST_FREEZE (basis document + evidence)
  C->>B: ACTION_RESULT (ACCEPTED, TEMPORARY)
  B->>C: CONFIRM_FREEZE
  B->>C: close case (outcome, message, report, evidence)
```