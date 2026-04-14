# CLAUDE.md — Netbank MCP Server

## What This Server Does

Exposes 8 MCP tools for interacting with the Netbank API:

| Tool | Purpose |
|------|---------|
| `set_environment` | Choose UAT / sandbox / prod endpoint |
| `create_disbursement` | POST /v1/transactions with full sender/recipient payload |
| `approve_disbursement` | Promotes a pending request to live API call |
| `get_transaction_details` | GET /v1/transactions/{id} |
| `get_transaction_history` | GET /v1/accounts/{acct}/transactions |
| `get_user_details` | GET /v1/accounts?customer_id=... |
| `list_pending_approvals` | Inspect the in-memory approval queue |
| `get_velocity_status` | View spend + rate counters |

## Approval Workflow

```
create_disbursement (amount > P50,000)
  └─► stored in pending_approvals dict  ──► returns "WARNING: Pending admin approval" + request_id
        │
        ▼  (admin action)
approve_disbursement(request_id=<uuid>)
  └─► pops from pending_approvals
  └─► re-checks velocity limits
  └─► calls _execute_disbursement() → POST /v1/transactions
```

## Guardrail Stack

1. **Input validation** – required fields, positive numeric amount
2. **Single-request cap** – max P200,000 per call
3. **Approval gate** – amounts >P50,000 queued (in-memory dict)
4. **TPS limiter** – 5 calls/second across all tools (deque + monotonic)
5. **Per-minute disbursement limit** – max 3 disbursements/60 s
6. **Daily cap** – max P500,000/calendar day (resets at midnight UTC)

## Authentication

Bearer token read from `NETBANK_BEARER_TOKEN` env var (Docker secret).
Never echoed to stdout, never written to audit log.

## Audit Trail

- File: `/app/logs/audit.log` (JSON-lines)
- All tool invocations logged with timestamp, event name, and safe metadata
- PII masking: account numbers truncated to first 6 chars + `***`; customer IDs to first 4 + `***`; bearer token excluded

## Environments

Default: **UAT** (`https://api-uat.netbank.ph`)

Switch at runtime via `set_environment(environment="prod")`.

URL map:
```python
ENVIRONMENTS = {
    "uat":     "https://api-uat.netbank.ph",
    "sandbox": "https://api-sandbox.netbank.ph",
    "prod":    "https://api.netbank.ph",
}
```

## In-Memory State

State resets on container restart (by design — MVP lightweight):

- `pending_approvals` dict – high-value disbursement queue
- `daily_spend` defaultdict – per-date PHP totals
- `disbursement_times` deque – timestamps for per-minute rate limiting
- `_tps_times` deque – timestamps for TPS limiting

## BSP / AML / AFASA Alignment

| Requirement | Implementation |
|------------|---------------|
| Transaction monitoring | Audit log with all disbursement events |
| Threshold controls | P50k approval gate; P200k single-request cap; P500k daily cap |
| Rate limiting | 3/min velocity check; 5 TPS |
| Data minimization | PII masked in logs; bearer token excluded |
| Non-repudiation | Audit trail with UTC timestamps and request IDs |
| Segregation of duties | Separate create + approve tools |
| Error containment | All exceptions caught; no raw stack traces to user |

## Adding New Tools

1. Add `@mcp.tool()` function to `netbank_server.py`
2. Follow pattern: single-line docstring, `str` params with `= ""` defaults, return `str`
3. Add `audit()` call inside the tool
4. Update `custom.yaml` catalog with new tool name
5. Rebuild: `docker build -t netbank-mcp-server .`

## Known Limitations (MVP)

- Approval queue is in-memory — lost on restart; production should use Redis or a DB
- Daily spend counter resets at midnight UTC, not PHT (UTC+8)
- No webhook/callback support for async transaction status updates
- Single bearer token; no per-user auth
