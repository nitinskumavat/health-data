# Plan and assumptions

### Scope
Build a reusable Gravity service that consolidates member records for multiple agents. Store all 50,000 Palmetto members and support filtering by open CBP and EED gaps.

### Deduplication
Match records using `member_key` within a tenant. Quarantine missing or malformed keys rather than risk incorrect merges.

### Conflict resolution
The newest event time wins, not arrival time. Normalize timestamps to UTC before comparison. Quarantine future-dated records. Preserve source records for audit and review.

### Ingestion
Prefer incremental batch pulls with an assumed five-minute freshness target to minimize cost. Handle late and out-of-order records.

### Scale and performance
Support 5 million records per tenant across 50–400 feeds. Use a common ingestion pipeline without hardcoded source logic. Maintain agent lookup latency below 200 ms at p95 during ingestion.

### Agent access
Expose golden records through a read API. Use source-provided care-gap flags without recalculating HEDIS measures or overriding flags using claims.

### Open questions
Incremental API support, complete member retrieval, update volume and infrastructure budget.
