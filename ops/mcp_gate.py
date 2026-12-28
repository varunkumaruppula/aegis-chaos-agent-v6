"""The gate as an MCP server (idea 9): any other AI agent can ask for refunds through the same gate.

Other agents (a CRM copilot, a chat assistant) get three tools. None of them pays anything by itself: a request
goes through the same gate as the refund agent's own (live permissions, the bill, the budget, the brake,
approvals), and the bank pays only with the vault's slip. Tools return facts and reasons, never customer text.
Run over stdio:  python -m ops.mcp_gate   (reads AEGIS_* settings from the environment)
"""
from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from psycopg_pool import AsyncConnectionPool

from openfga_client import OpenFgaGuard
from people.review_queue import open_items
from policy_gate import PolicyViolationError, enqueue_refund_with_policy_gate, evaluate_refund_preflight


def build_mcp_gate(pool: AsyncConnectionPool, fga: OpenFgaGuard, *, user_id: str, agent_id: str,
                   policy_id: str = "default") -> MCPServer:
    server = MCPServer("aegis-refund-gate")

    @server.tool()
    async def refund_preflight(dispute_id: str, invoice_id: str, amount_cents: int, ticket_id: str = "") -> dict:
        """What the gate would say about a refund now: ALLOW_NOW, REQUIRE_APPROVAL or DENY, with the reason."""
        pre = await evaluate_refund_preflight(pool, fga, user_id=user_id, agent_id=agent_id, policy_id=policy_id,
                                              dispute_id=dispute_id, invoice_id=invoice_id, amount_cents=amount_cents,
                                              evidence_doc_ids=[], has_approval=False, ticket_id=ticket_id or None)
        return {"decision": pre.decision, "reason": pre.reason}

    @server.tool()
    async def request_refund(dispute_id: str, invoice_id: str, amount_cents: int, ticket_id: str,
                             approval_id: str = "") -> dict:
        """Ask for one refund for a stored customer ticket. The gate decides; a refused request says why.
        Repeating the same ticket is safe. Without a manager's approval, the amount must be one the customer wrote."""
        if not ticket_id:
            return {"accepted": False, "reason": "ticket_required"}
        try:
            outbox_id, _, created = await enqueue_refund_with_policy_gate(
                pool, fga, user_id=user_id, agent_id=agent_id, policy_id=policy_id, dispute_id=dispute_id,
                invoice_id=invoice_id, request_id=ticket_id, amount_cents=amount_cents,
                approval_id=approval_id or None, ticket_id=ticket_id)
        except PolicyViolationError as exc:
            return {"accepted": False, "reason": str(exc)}
        return {"accepted": True, "outbox_id": outbox_id, "new": created}

    @server.tool()
    async def person_queue() -> list[dict]:
        """Open items waiting for a person: reason and amounts only, no customer text."""
        return [{"item_id": i["item_id"], "reason": i["reason"], "priority": i["priority"],
                 "invoice_id": i["invoice_id"]} for i in await open_items(pool)]

    return server
