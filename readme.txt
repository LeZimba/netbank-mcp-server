# Netbank MCP Server

A Model Context Protocol (MCP) server providing secure, BSP/AML/AFASA-compliant
access to the Netbank API for disbursements, transaction queries, and user lookups.

---

## Purpose

Enables AI assistants (Claude Desktop, etc.) to initiate and monitor Netbank
transactions through a controlled interface with built-in guardrails, approval
workflows, velocity checks, and a full audit trail.

---

## Features

| Tool | Description |
|------|-------------|
| `set_environment` | Switch between UAT / Sandbox / PROD (default: UAT) |
| `create_disbursement` | Submit an InstaPay/PESONet disbursement; amounts >P50,000 enter approval queue |
| `approve_disbursement` | Admin approves a queued high-value disbursement and triggers the API call |
| `get_transaction_details` | Retrieve a single transaction by transaction_id |
| `get_transaction_history` | List transactions for an account (with date/pagination filters) |
| `get_user_details` | Look up bank accounts linked to a customer_id |
| `list_pending_approvals` | Show all disbursements awaiting admin approval |
| `get_velocity_status` | View daily spend, remaining limits, and per-minute counters |

---

## Guardrails & Compliance

| Control | Value |
|---------|-------|
| Max single disbursement | P200,000 |
| Admin approval threshold | P50,000 |
| Max daily disbursements | P500,000 |
| Max disbursements/minute | 3 |
| Global rate limit | 5 TPS |
| Audit log | /app/logs/audit.log (JSON-lines) |
| Bearer token | Never logged |
| Customer IDs | Partially masked in audit entries |
| Run as | Non-root (mcpuser, UID 1000) |

Designed to support BSP Circular 1048, AMLA RA 9160, and AFASA requirements.

---

## Prerequisites

- Docker Desktop with MCP Toolkit enabled
- A valid Netbank Bearer Token

---

## Installation

### 1. Build the image

```bash
cd netbank-mcp-server
docker build -t netbank-mcp-server .
```

### 2. Store the bearer token as a Docker secret

```bash
docker mcp secret set NETBANK_BEARER_TOKEN="your-bearer-token-here"
docker mcp secret list   # verify
```

### 3. Create the catalog entry

```bash
mkdir -p ~/.docker/mcp/catalogs
```

Create / edit `~/.docker/mcp/catalogs/custom.yaml`:

```yaml
version: 2
name: custom
displayName: Custom MCP Servers
registry:
  netbank:
    description: "BSP/AML-compliant Netbank disbursement and banking MCP server"
    title: "Netbank"
    type: server
    dateAdded: "2026-03-19T00:00:00Z"
    image: netbank-mcp-server:latest
    ref: ""
    readme: ""
    toolsUrl: ""
    source: ""
    upstream: ""
    icon: ""
    tools:
      - name: set_environment
      - name: create_disbursement
      - name: approve_disbursement
      - name: get_transaction_details
      - name: get_transaction_history
      - name: get_user_details
      - name: list_pending_approvals
      - name: get_velocity_status
    secrets:
      - name: NETBANK_BEARER_TOKEN
        env: NETBANK_BEARER_TOKEN
        example: "eyJhbGciOiJSUzI1NiJ9..."
    metadata:
      category: integration
      tags:
        - banking
        - fintech
        - philippines
        - bsp
        - instapay
      license: MIT
      owner: local
```

### 4. Update the registry

Edit `~/.docker/mcp/registry.yaml` and add under the `registry:` key:

```yaml
registry:
  netbank:
    ref: ""
```

### 5. Add the catalog to Claude Desktop config

File locations:
- macOS:   `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- Linux:   `~/.config/Claude/claude_desktop_config.json`

```json
{
  "mcpServers": {
    "mcp-toolkit-gateway": {
      "command": "docker",
      "args": [
        "run", "-i", "--rm",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "-v", "/Users/YOUR_USERNAME/.docker/mcp:/mcp",
        "docker/mcp-gateway",
        "--catalog=/mcp/catalogs/docker-mcp.yaml",
        "--catalog=/mcp/catalogs/custom.yaml",
        "--config=/mcp/config.yaml",
        "--registry=/mcp/registry.yaml",
        "--tools-config=/mcp/tools.yaml",
        "--transport=stdio"
      ]
    }
  }
}
```

Replace `/Users/YOUR_USERNAME` with your actual home path.

### 6. Restart Claude Desktop

Quit and reopen Claude Desktop. The Netbank tools will appear.

---

## Usage Examples

In Claude Desktop chat:

```
Set the environment to UAT.

Disburse P1,500 to account 9770000000036 at CUOBPHM2XXX.
  Sender: Jane Doe (customer 303474), source account 977-000-000002-0
  Recipient mobile: 91700000000, reference: TXN-2026-001

Show me transaction details for transaction ID abc123.

Get transaction history for account 977-000-000002-0 from 2026-01-01 to 2026-03-19.

Look up accounts for customer ID 303474.

Show pending approvals.

Check velocity status.
```

For high-value disbursements (>P50,000):
```
# Step 1 – Claude returns: "WARNING: Pending admin approval ... Request ID: <uuid>"
# Step 2 – Admin approves:
Approve disbursement <request_id>
```

---

## Environment URLs

| Environment | Base URL |
|------------|----------|
| UAT (default) | https://api-uat.netbank.ph |
| Sandbox | https://api-sandbox.netbank.ph |
| Production | https://api.netbank.ph |

---

## Audit Log Format

Each line in `/app/logs/audit.log` is a JSON object:

```json
{"ts": "2026-03-19T10:00:00Z", "event": "disbursement_executed", "reference_id": "TXN-001", "amount": 1500.0, "transaction_id": "abc123", "status": "submitted"}
```

Events logged: `server_start`, `set_environment`, `disbursement_pending_approval`,
`disbursement_approved`, `disbursement_executed`, `disbursement_failed`,
`disbursement_error`, `get_transaction_details`, `get_transaction_history`,
`get_user_details`.

---

## Local Testing

```bash
export NETBANK_BEARER_TOKEN="your-token"
python netbank_server.py

# MCP protocol smoke test
echo '{"jsonrpc":"2.0","method":"tools/list","id":1}' | python netbank_server.py
```

---

## Troubleshooting

**Tools not appearing** – verify Docker image built, catalog/registry files correct, Claude Desktop restarted.  
**Auth errors** – check `docker mcp secret list`; ensure `NETBANK_BEARER_TOKEN` is set.  
**Rate limit errors** – wait 1 second (TPS) or 1 minute (velocity) before retrying.  
**Daily limit reached** – check with `get_velocity_status`; resets at midnight.

---

## License

MIT License
