"""The System surface: two notice feeds, merged into the one shape
frontend/app.js's ``S.notifs`` already renders (``noteHtml``/``sysCounts``).

Feed 1 — agent questions. ``GET /api/human-questions`` is the route
card feature:ap-mt-human-questions-list-route added specifically to unblock
this surface (the pending-questions query already existed twice internally;
only the HTTP route was missing). Answering one calls the viewer-bound
``POST /api/office/questions/{id}/answer`` with the viewer's own identity
token (never the workspace token), which — server-side, in
agents-platform-multitenant — marks the question answered and resumes the
asking agent's session with the answer as its next prompt. This module only proxies both calls; it cannot
observe the resume happen, only that the platform accepted the answer.

Feed 2 — flow escalations. Runs with ``flow_needs_human`` true, taken from
the rail's OWN sweep (``sessions.flagged_runs``, carried on every rail
response) — no second ``/api/runs`` call, in bootstrap or in the polls.

Both feeds map onto one notification:
``{id, kind, from_agent, title, body, severity, state, at,
   context: {run, session, card}, replies, suggestions}``
so the System tab (carried over from the UX-Proto prototype almost verbatim)
needs no second rendering path. ``id`` is prefixed (``hq:``/``esc:``) so the
reply route can tell a question from an alert without a second lookup.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

from . import ap_client
from . import sessions as sessions_mod

log = logging.getLogger("aw_apps.workspace_agent.notifications")

#: GET /api/human-questions newest-first; "all" (not the default "pending")
#: so an answered question stays visible under the System tab's Resolved
#: filter instead of vanishing the moment it is no longer pending.
QUESTION_LIMIT = 100

#: Replied tab window: its own query, so newer pending rows cannot crowd
#: answered ones out of a shared window. The route has no offset/search, so
#: this is the bound; older answers beyond it are not listed.
REPLIED_LIMIT = 1000

#: Id lookup for a reply: wide enough that newer rows cannot hide the target.
LOOKUP_LIMIT = 5000

#: Static quick-fills for the reply box — PO-approved copy, not derived
#: data, so it is not the mock data acceptance criterion 7 forbids.
QUESTION_SUGGESTIONS = ("Yes, proceed.", "No, stop here.", "Go with the safer option.")


def _preview(text: str, limit: int = 110) -> str:
    collapsed = " ".join(str(text or "").split())
    return collapsed[:limit] if len(collapsed) <= limit else collapsed[: limit - 1] + "…"


async def fetch_human_questions(
    client: httpx.AsyncClient, base: str, token: str, status: str = "all", limit: int = QUESTION_LIMIT
) -> list[dict]:
    rows = await ap_client.get_json(
        client, base, token, "/api/human-questions", status=status, limit=limit
    )
    return rows if isinstance(rows, list) else []


class AnswerRefused(Exception):
    """The platform refused a viewer answer. ``status`` is what the route
    returns; ``detail`` is a fixed string, never upstream text, so a denial
    cannot become an existence oracle or leak the question."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


async def answer_question(
    base: str, token: str, question_id: str, text: str, viewer_token: str
) -> dict:
    """Answer one pending question AS THE VIEWER.

    ``POST /api/office/questions/{id}/answer`` is the platform's viewer-bound
    route (HITL R2): it rechecks tenant, live workspace membership and the
    question/run/workspace binding on every call, records the actor in the
    text-free audit, and returns one byte-identical 404 for anything foreign,
    unknown or wrongly bound. The credential is the viewer's own identity
    token, never the workspace's platform token, so the ledger names a person.

    Only the question id comes from the browser. ``run_id`` and ``workspace``
    are read here, with the platform token, from the question list (and the run, for older rows with no workspace snapshot). The body
    field is ``answer``, not ``text`` (the one seam where the names differ)."""
    async with httpx.AsyncClient() as client:
        # Pending first (the common case), then any status so a retry after a
        # committed-but-lost answer still reaches the platform's own
        # already_resolved/by_you handling. LOOKUP_LIMIT, not the feed's
        # QUESTION_LIMIT: newer rows must not push the target out of the window.
        row = None
        for status in ("pending", "all"):
            rows = await fetch_human_questions(client, base, token, status=status, limit=LOOKUP_LIMIT)
            row = next((q for q in rows if q.get("id") == question_id), None)
            if row:
                break
        if not row:
            raise AnswerRefused(404, "not found")
        workspace = row.get("workspace_slug")
        if not workspace:
            # Older rows carry no workspace snapshot; the run's own workspace is
            # what the platform's authorization falls back to. A missing or
            # denied run is a 404; an outage is a 502 the viewer can retry.
            try:
                run = await ap_client.get_json(client, base, token, f"/api/runs/{row.get('run_id')}")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (403, 404):
                    raise ap_client.APError("could not look up the question's run") from exc
                run = None
            workspace = (run or {}).get("workspace") if isinstance(run, dict) else None
        if not workspace:
            raise AnswerRefused(404, "not found")
        try:
            resp = await client.post(
                f"{base.rstrip('/')}/api/office/questions/{quote(question_id, safe='')}/answer",
                headers={"Authorization": f"Bearer {viewer_token}"},
                json={"run_id": row.get("run_id"), "workspace": workspace, "answer": text},
                timeout=30.0,
            )
        except httpx.HTTPError as exc:
            raise ap_client.APError("could not reach the Agents Platform") from exc
    if resp.status_code in (401, 403, 404):
        raise AnswerRefused(404, "not found")
    if resp.status_code == 400:
        raise AnswerRefused(400, "answer must be 1 to 8000 characters")
    if resp.status_code != 200:
        raise ap_client.APError(f"the platform refused the answer ({resp.status_code})")
    try:
        data = resp.json()
    except ValueError:
        raise ap_client.APError("bad response from the platform") from None
    if data.get("outcome") == "already_resolved" and not data.get("by_you"):
        raise AnswerRefused(409, "question already answered")
    return {"ok": True}


async def dismiss_question(base: str, token: str, question_id: str) -> dict:
    """Dismiss one PENDING agent question (status ``cancelled``, persisted by
    the platform, so it stays gone after a reload).

    ``POST /api/human-questions/dismiss`` is the human-side counterpart of
    the agent's ``dismiss_human_question`` tool (that one is bound to the
    asking run and refuses a person). It is tenant-scoped by the platform
    token. The id is checked against the tenant's own pending list first, so
    only a real, still-pending question of this tenant is ever sent, and an
    unknown or foreign id is the same fixed 404 as the reply route."""
    async with httpx.AsyncClient() as client:
        rows = await fetch_human_questions(client, base, token, status="pending", limit=LOOKUP_LIMIT)
        if not any(q.get("id") == question_id for q in rows):
            raise AnswerRefused(404, "not found")
        try:
            resp = await client.post(
                f"{base.rstrip('/')}/api/human-questions/dismiss",
                headers={"Authorization": f"Bearer {token}"},
                json={"ids": [question_id]},
                timeout=30.0,
            )
        except httpx.HTTPError as exc:
            raise ap_client.APError("could not reach the Agents Platform") from exc
    if resp.status_code in (401, 403, 404):
        raise AnswerRefused(404, "not found")
    if resp.status_code != 200:
        raise ap_client.APError(f"the platform refused the dismissal ({resp.status_code})")
    try:
        dismissed = resp.json().get("dismissed")
    except (ValueError, AttributeError):
        raise ap_client.APError("bad response from the platform") from None
    if not isinstance(dismissed, list) or not all(isinstance(i, str) for i in dismissed):
        raise ap_client.APError("bad response from the platform")
    if question_id not in dismissed:
        raise AnswerRefused(409, "question already closed")
    return {"ok": True}


def shape_question(q: dict) -> dict:
    status = q.get("status") or "pending"
    state = "resolved" if status != "pending" else "open"
    agent = q.get("agent_slug") or "unknown"
    answer = q.get("answer")
    replies = (
        [{"role": "user", "text": answer, "at": sessions_mod.epoch(q.get("answered_at") or q.get("created_at"))}]
        if answer
        else []
    )
    return {
        "id": f"hq:{q.get('id')}",
        "kind": "question",
        "status": status,
        "from_agent": agent,
        "title": f"{agent} needs an answer",
        "body": q.get("question") or "",
        "severity": "action",
        "state": state,
        "at": sessions_mod.epoch(q.get("created_at")),
        "context": {
            "run": q.get("run_id"),
            "session": q.get("session_id"),
            "card": q.get("notion_task_id"),
        },
        "replies": replies,
        "suggestions": list(QUESTION_SUGGESTIONS) if state == "open" else [],
        # Replied tab: who/when/via, from the same tenant-scoped ledger rows.
        "answered": {
            "at": sessions_mod.epoch(q.get("answered_at")) if q.get("answered_at") else None,
            "via": q.get("answered_via"),
            "by": q.get("answered_by"),
        }
        if state == "resolved"
        else None,
    }


def shape_escalation(run: dict) -> dict:
    agent = run.get("source_slug") or "unknown"
    body = _preview(sessions_mod.run_prompt(run)) or "A flow run needs a human decision."
    return {
        "id": f"esc:{run.get('id')}",
        "kind": "alert",
        "from_agent": agent,
        "title": "Flow needs a human",
        "body": body,
        "severity": "critical",
        "state": "open",
        "at": sessions_mod.epoch(run.get("started_at")),
        "context": {
            "run": run.get("id"),
            "session": run.get("session_id"),
            "card": run.get("notion_task_id"),
        },
        "replies": [],
        "suggestions": [],
    }


async def build_questions(base: str, token: str) -> dict:
    """Feed 1 only: one upstream call. Feed 2 (escalations) is NOT fetched
    here — it rides on the rail's own runs sweep (``sessions.flagged_runs``),
    so the System tab adds no second ``/api/runs`` call anywhere."""
    async with httpx.AsyncClient() as client:
        # Two bounded queries instead of one shared "all" window; status
        # "superseded" and the like are not notices and never appear.
        pending = await fetch_human_questions(client, base, token, status="pending")
        answered = await fetch_human_questions(
            client, base, token, status="answered", limit=REPLIED_LIMIT
        )
    notes = [shape_question(q) for q in pending + answered]
    notes.sort(key=lambda n: n["at"], reverse=True)
    return {"notifications": notes}


def escalations(flagged: list[dict]) -> list[dict]:
    """Shape the rail's flagged runs, newest first."""
    notes = [shape_escalation(r) for r in flagged]
    notes.sort(key=lambda n: n["at"], reverse=True)
    return notes
