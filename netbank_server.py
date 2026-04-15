#!/usr/bin/env python3
"""
Netbank MCP Server - BSP/AML/AFASA compliant disbursement and banking tools
"""
import os
import sys
import json
import uuid
import logging
import time
from datetime import datetime, timezone, date
from collections import defaultdict, deque
from pathlib import Path
import httpx
from mcp.server.fastmcp import FastMCP

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("netbank-mcp-server")

AUDIT_LOG_PATH = Path(os.environ.get("AUDIT_LOG_PATH", "/app/logs/audit.log"))
AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)


def audit(event: str, data: dict):
    """Append a structured audit entry to the log file (bearer_token never logged)."""
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": event,
        **{k: v for k, v in data.items() if k not in ("bearer_token",)},
    }
    try:
        with open(AUDIT_LOG_PATH, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as exc:
        logger.error(f"Audit write failed: {exc}")


# ── Configuration ─────────────────────────────────────────────────────────────
BEARER_TOKEN = os.environ.get("NETBANK_BEARER_TOKEN", "")

ENVIRONMENTS = {
    "uat":     "https://api-uat.netbank.ph",
    "sandbox": "https://api-sandbox.netbank.ph",
    "prod":    "https://api.netbank.ph",
}
_active_env = "uat"   # default; changed via set_environment tool


def base_url() -> str:
    return ENVIRONMENTS[_active_env]


# ── Guardrail constants ───────────────────────────────────────────────────────
MAX_SINGLE_DISBURSEMENT = 200_000   # PHP per request
APPROVAL_THRESHOLD      =  50_000   # PHP – requires admin approval above this
DAILY_LIMIT             = 500_000   # PHP per calendar day
MAX_PER_MINUTE          =       3   # disbursements per 60-second window
RATE_LIMIT_TPS          =       5   # global API calls per second

# ── In-memory state ───────────────────────────────────────────────────────────
pending_approvals: dict  = {}            # request_id -> {payload, amount, queued_at}
daily_spend:       dict  = defaultdict(float)
disbursement_times: deque = deque()      # monotonic timestamps for per-min limit
_tps_times:         deque = deque()      # monotonic timestamps for TPS limit


# ── Helpers ───────────────────────────────────────────────────────────────────
def _get_headers() -> dict:
    token = BEARER_TOKEN or os.environ.get("NETBANK_BEARER_TOKEN", "")
    if not token:
        raise ValueError("NETBANK_BEARER_TOKEN environment variable is not set")
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type":  "application/json",
        "Accept":        "application/json",
    }


def _check_tps():
    now = time.monotonic()
    while _tps_times and now - _tps_times[0] > 1.0:
        _tps_times.popleft()
    if len(_tps_times) >= RATE_LIMIT_TPS:
        raise ValueError(f"Rate limit exceeded: max {RATE_LIMIT_TPS} requests/second")
    _tps_times.append(now)


def _check_velocity(amount: float):
    today = date.today().isoformat()
    now   = time.monotonic()
    while disbursement_times and now - disbursement_times[0] > 60:
        disbursement_times.popleft()
    if len(disbursement_times) >= MAX_PER_MINUTE:
        raise ValueError(
            f"Velocity limit: max {MAX_PER_MINUTE} disbursements/minute. Please wait and retry."
        )
    if daily_spend[today] + amount > DAILY_LIMIT:
        remaining = DAILY_LIMIT - daily_spend[today]
        raise ValueError(
            f"Daily limit exceeded. Remaining today: P{remaining:,.2f}. Max daily: P{DAILY_LIMIT:,.2f}"
        )


def _record_disbursement(amount: float):
    today = date.today().isoformat()
    daily_spend[today] += amount
    disbursement_times.append(time.monotonic())


def _centavos_to_peso(raw) -> str:
    """Convert centavo integer from API to display peso string."""
    try:
        return f"P{float(raw) / 100:,.2f}"
    except (TypeError, ValueError):
        return "N/A"


def _safe_amount(amount_str: str) -> float:
    try:
        v = float(amount_str)
        if v <= 0:
            raise ValueError("Amount must be positive")
        return v
    except (ValueError, TypeError):
        raise ValueError(f"Invalid amount: '{amount_str}'")


# ── FastMCP Server ────────────────────────────────────────────────────────────
mcp = FastMCP("netbank")


# ── Tool: set_environment ─────────────────────────────────────────────────────
@mcp.tool()
async def set_environment(environment: str = "uat") -> str:
    """Switch the active API environment: uat | sandbox | prod."""
    global _active_env
    env = environment.strip().lower()
    if env not in ENVIRONMENTS:
        opts = ", ".join(ENVIRONMENTS.keys())
        return f"Unknown environment '{env}'. Valid options: {opts}"
    _active_env = env
    audit("set_environment", {"env": env, "base_url": base_url()})
    return f"Environment set to '{env}' -> {base_url()}"


# ── Tool: create_disbursement ─────────────────────────────────────────────────
@mcp.tool()
async def create_disbursement(
    reference_id: str = "",
    settlement_rail: str = "INSTAPAY",
    source_account_number: str = "",
    sender_name: str = "",
    sender_customer_id: str = "",
    sender_mobile_no: str = "",
    sender_address1: str = "",
    sender_city: str = "",
    sender_postal_code: str = "",
    destination_account_number: str = "",
    destination_bank_code: str = "",
    recipient_name: str = "",
    recipient_mobile_no: str = "",
    amount: str = "",
    remarks: str = "",
    additional_sender_info: str = "",
    async_mode: str = "true",
) -> str:
    """Initiate a Netbank disbursement; amounts above P50000 are queued for admin approval."""
    required = {
        "reference_id": reference_id,
        "source_account_number": source_account_number,
        "sender_name": sender_name,
        "sender_customer_id": sender_customer_id,
        "destination_account_number": destination_account_number,
        "destination_bank_code": destination_bank_code,
        "recipient_name": recipient_name,
        "amount": amount,
    }
    missing = [k for k, v in required.items() if not str(v).strip()]
    if missing:
        return f"Missing required fields: {', '.join(missing)}"

    try:
        amt = _safe_amount(amount)
    except ValueError as e:
        return f"Invalid amount - {e}"

    if amt > MAX_SINGLE_DISBURSEMENT:
        return (
            f"Amount P{amt:,.2f} exceeds single-request maximum of "
            f"P{MAX_SINGLE_DISBURSEMENT:,.2f}"
        )

    try:
        _check_tps()
        _check_velocity(amt)
    except ValueError as e:
        return str(e)

    payload = {
        "reference_id": reference_id.strip(),
        "settlement_rail": settlement_rail.strip().upper(),
        "source_account_number": source_account_number.strip(),
        "sender": {
            "address": {
                "address1": sender_address1.strip(),
                "city": sender_city.strip(),
                "country": "PH",
                "postal_code": sender_postal_code.strip(),
            },
            "customer_id": sender_customer_id.strip(),
            "mobile_no": sender_mobile_no.strip(),
            "name": sender_name.strip(),
        },
        "destination_account": {
            "account_number": destination_account_number.strip(),
            "bank_code": destination_bank_code.strip(),
        },
        "recipient": {
            "address": {"country": "PH"},
            "mobile_no": recipient_mobile_no.strip(),
            "name": recipient_name.strip(),
        },
        "remarks": remarks.strip(),
        "additional_sender_info": additional_sender_info.strip(),
        "async": async_mode.strip().lower() == "true",
        "amount": {"cur": "PHP", "num": str(int(round(amt * 100)))},
    }

    # High-value gate: queue for admin approval
    if amt > APPROVAL_THRESHOLD:
        req_id = str(uuid.uuid4())
        pending_approvals[req_id] = {
            "payload": payload,
            "amount": amt,
            "queued_at": datetime.now(timezone.utc).isoformat(),
        }
        audit("disbursement_pending_approval", {
            "request_id": req_id,
            "reference_id": reference_id,
            "amount": amt,
            "destination_bank_code": destination_bank_code,
        })
        return (
            f"WARNING: Pending admin approval\n\n"
            f"Amount P{amt:,.2f} exceeds approval threshold of P{APPROVAL_THRESHOLD:,.2f}.\n"
            f"Request ID : {req_id}\n\n"
            f"An admin must call: approve_disbursement(request_id=\"{req_id}\")"
        )

    return await _execute_disbursement(payload, amt, reference_id)


# ── Tool: approve_disbursement ────────────────────────────────────────────────
@mcp.tool()
async def approve_disbursement(request_id: str = "") -> str:
    """Admin approves and executes a pending high-value disbursement by request_id."""
    rid = request_id.strip()
    if not rid:
        return "request_id is required"

    if rid not in pending_approvals:
        return f"No pending disbursement found for request_id: {rid}"

    entry   = pending_approvals.pop(rid)
    payload = entry["payload"]
    amt     = entry["amount"]
    ref     = payload.get("reference_id", "")

    try:
        _check_tps()
        _check_velocity(amt)
    except ValueError as e:
        pending_approvals[rid] = entry   # restore
        return f"Cannot execute approved disbursement: {e}"

    audit("disbursement_approved", {"request_id": rid, "reference_id": ref, "amount": amt})
    return await _execute_disbursement(payload, amt, ref, approved_id=rid)


async def _execute_disbursement(
    payload: dict, amt: float, reference_id: str, approved_id: str = ""
) -> str:
    url = f"{base_url()}/v1/transactions"
    try:
        headers = _get_headers()
    except ValueError as e:
        return f"Auth error: {e}"

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        _record_disbursement(amt)
        today  = date.today().isoformat()
        txn_id = data.get("transaction_id") or data.get("id") or "N/A"
        status = data.get("status", "submitted")

        audit("disbursement_executed", {
            "reference_id": reference_id,
            "approved_id": approved_id,
            "amount": amt,
            "transaction_id": txn_id,
            "status": status,
        })

        return (
            f"Disbursement Submitted\n\n"
            f"Reference ID    : {reference_id}\n"
            f"Transaction ID  : {txn_id}\n"
            f"Amount          : P{amt:,.2f} PHP\n"
            f"Status          : {status}\n"
            f"Environment     : {_active_env.upper()}\n"
            f"Daily remaining : P{DAILY_LIMIT - daily_spend[today]:,.2f}\n"
            + (f"Approval ID     : {approved_id}\n" if approved_id else "")
        )
    except httpx.HTTPStatusError as e:
        body = ""
        try:
            body = e.response.json()
        except Exception:
            body = e.response.text[:200]
        audit("disbursement_failed", {
            "reference_id": reference_id,
            "http_status": e.response.status_code,
        })
        return f"API error {e.response.status_code}: {body}"
    except Exception as e:
        audit("disbursement_error", {"reference_id": reference_id, "error": str(e)[:200]})
        return f"Error: {str(e)}"


# ── Tool: get_transaction_details ─────────────────────────────────────────────
@mcp.tool()
async def get_transaction_details(transaction_id: str = "") -> str:
    """Retrieve full details of a single transaction by transaction_id."""
    tid = transaction_id.strip()
    if not tid:
        return "transaction_id is required"

    try:
        _check_tps()
    except ValueError as e:
        return str(e)

    url = f"{base_url()}/v1/transactions/{tid}"
    try:
        headers = _get_headers()
    except ValueError as e:
        return f"Auth error: {e}"

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()

        audit("get_transaction_details", {"transaction_id": tid})
        data.pop("fee", None)
        data.pop("fees", None)

        amount  = data.get("amount", {})
        amt_str = _centavos_to_peso(amount.get("num", 0)) + " PHP" if amount else "N/A"
        return (
            f"Transaction Details\n\n"
            f"Transaction ID : {tid}\n"
            f"Reference ID   : {data.get('reference_id', 'N/A')}\n"
            f"Status         : {data.get('status', 'N/A')}\n"
            f"Amount         : {amt_str}\n"
            f"Rail           : {data.get('settlement_rail', 'N/A')}\n"
            f"Created At     : {data.get('created_at', data.get('timestamp', 'N/A'))}\n"
            f"Environment    : {_active_env.upper()}\n\n"
            f"Full response:\n{json.dumps(data, indent=2)}"
        )
    except httpx.HTTPStatusError as e:
        return f"API error {e.response.status_code}"
    except Exception as e:
        return f"Error: {str(e)}"


# ── Tool: get_transaction_history ─────────────────────────────────────────────
@mcp.tool()
async def get_transaction_history(
    account_number: str = "",
    start_date: str = "",
    end_date: str = "",
    limit: str = "20",
    offset: str = "0",
    reference_id: str = "",
) -> str:
    """Retrieve transaction history for an account with optional date and pagination filters."""
    acct = account_number.strip()
    if not acct:
        return "account_number is required"

    try:
        _check_tps()
    except ValueError as e:
        return str(e)

    url    = f"{base_url()}/v1/accounts/{acct}/transactions"
    params = {}
    if start_date.strip():
        params["start_date"] = start_date.strip()
    if end_date.strip():
        params["end_date"] = end_date.strip()
    if limit.strip():
        params["limit"] = limit.strip()
    if offset.strip():
        params["offset"] = offset.strip()
    if reference_id.strip():
        params["reference_id"] = reference_id.strip()

    try:
        headers = _get_headers()
    except ValueError as e:
        return f"Auth error: {e}"

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url, headers=headers, params=params)
            resp.raise_for_status()
            data = resp.json()

        audit("get_transaction_history", {
            "account_number": acct[:6] + "***",
            "filters": list(params.keys()),
        })

        txns  = data if isinstance(data, list) else data.get("transactions", data.get("data", []))
        count = len(txns)

        lines = [
            f"Transaction History - Account {acct}",
            f"Records returned: {count}",
            "",
        ]
        for i, txn in enumerate(txns[:50], 1):
            amt  = txn.get("amount", {})
            astr = _centavos_to_peso(amt.get("num", 0)) if amt else "N/A"
            lines.append(
                f"{i:3}. [{txn.get('status','?')}] {txn.get('reference_id','N/A')} "
                f"| {astr} | {txn.get('created_at', txn.get('timestamp', 'N/A'))}"
            )
        if count > 50:
            lines.append(f"... and {count - 50} more (use offset to paginate).")
        return "\n".join(lines)
    except httpx.HTTPStatusError as e:
        return f"API error {e.response.status_code}"
    except Exception as e:
        return f"Error: {str(e)}"


# ── Tool: get_user_details ────────────────────────────────────────────────────
@mcp.tool()
async def get_user_details(customer_id: str = "") -> str:
    """Retrieve bank account(s) associated with a customer_id."""
    cid = customer_id.strip()
    if not cid:
        return "customer_id is required"

    try:
        _check_tps()
    except ValueError as e:
        return str(e)

    url = f"{base_url()}/v1/accounts"
    try:
        headers = _get_headers()
    except ValueError as e:
        return f"Auth error: {e}"

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url, headers=headers, params={"customer_id": cid})
            resp.raise_for_status()
            data = resp.json()

        audit("get_user_details", {"customer_id": cid[:4] + "***"})

        accounts = (
            data
            if isinstance(data, list)
            else data.get("accounts", data.get("data", [data]))
        )

        lines = [f"User Accounts - Customer {cid}", ""]
        for acct in accounts:
            lines += [
                f"Account Number : {acct.get('account_number', 'N/A')}",
                f"Account Name   : {acct.get('account_name', acct.get('name', 'N/A'))}",
                f"Type           : {acct.get('account_type', 'N/A')}",
                f"Status         : {acct.get('status', 'N/A')}",
                f"Balance        : {acct.get('balance', 'N/A')}",
                "---",
            ]
        return "\n".join(lines)
    except httpx.HTTPStatusError as e:
        return f"API error {e.response.status_code}"
    except Exception as e:
        return f"Error: {str(e)}"


# ── Tool: list_pending_approvals ──────────────────────────────────────────────
@mcp.tool()
async def list_pending_approvals() -> str:
    """List all disbursements currently queued for admin approval."""
    if not pending_approvals:
        return "No pending approvals."

    lines = [f"Pending Approvals ({len(pending_approvals)})", ""]
    for rid, entry in pending_approvals.items():
        p = entry["payload"]
        lines += [
            f"Request ID   : {rid}",
            f"Reference ID : {p.get('reference_id')}",
            f"Amount       : P{entry['amount']:,.2f} PHP",
            f"Recipient    : {p.get('recipient', {}).get('name', 'N/A')}",
            f"Queued At    : {entry['queued_at']}",
            "---",
        ]
    return "\n".join(lines)


# ── Tool: get_velocity_status ─────────────────────────────────────────────────
@mcp.tool()
async def get_velocity_status() -> str:
    """Show current daily spend totals and disbursement velocity counters."""
    today  = date.today().isoformat()
    spent  = daily_spend.get(today, 0.0)
    remain = DAILY_LIMIT - spent
    now    = time.monotonic()
    while disbursement_times and now - disbursement_times[0] > 60:
        disbursement_times.popleft()
    per_min = len(disbursement_times)

    return (
        f"Velocity Status\n\n"
        f"Date              : {today}\n"
        f"Daily spent       : P{spent:,.2f}\n"
        f"Daily remaining   : P{remain:,.2f}\n"
        f"Daily limit       : P{DAILY_LIMIT:,.2f}\n"
        f"Disbursements/min : {per_min}/{MAX_PER_MINUTE}\n"
        f"Pending approvals : {len(pending_approvals)}\n"
        f"Environment       : {_active_env.upper()} -> {base_url()}\n"
    )


# ── Startup ───────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    logger.info("Starting Netbank MCP server (env=%s)...", _active_env)
    if not BEARER_TOKEN:
        logger.warning("NETBANK_BEARER_TOKEN not set - calls will fail until token is provided")
    audit("server_start", {"env": _active_env, "base_url": base_url()})

    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    host      = os.environ.get("MCP_HOST", "0.0.0.0")
    port      = int(os.environ.get("PORT", os.environ.get("MCP_PORT", "8000")))

    try:
        if transport == "http":
            logger.info("Running HTTP transport on %s:%s", host, port)
            mcp.run(transport="streamable-http", host=host, port=port)
        else:
            logger.info("Running stdio transport")
            mcp.run(transport="stdio")
    except Exception as e:
        logger.error("Server error: %s", e, exc_info=True)
        sys.exit(1)
