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

import asyncio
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


# ---- layers 1 + 2: group per card, retire what is moot -------------------

#: Runs in these states are finished; anything else (or unknown) is live.
_RUN_TERMINAL = sessions_mod.TERMINAL_STATUSES


def _run_key(run_id) -> str:
    return f"run:{run_id}"


def _card(run: dict) -> str | None:
    c = run.get("notion_task_id")
    return c if isinstance(c, str) and c.strip() else None


def plan_alert_retirements(flagged: list[dict], card_status: dict, retired: dict) -> list[tuple]:
    """``(key, card, reason)`` for flagged runs whose card is Done / Ready to
    deploy / Archived. Kept: runs already retired, runs on cards whose status
    is unknown, and runs still active (an active sibling) — a run is only
    moot once it has finished itself."""
    from .cards import TERMINAL_CARD_STATUSES, norm

    out = []
    for r in flagged:
        card, key = _card(r), _run_key(r.get("id"))
        if not card or key in retired:
            continue
        st = card_status.get(card)
        if norm(st) not in TERMINAL_CARD_STATUSES:
            continue
        if r.get("status") not in _RUN_TERMINAL:  # active or unknown run state
            continue
        out.append((key, card, f"card is {st}"))
    return out


def group_alerts(flagged: list[dict], retired: dict) -> list[dict]:
    """One row per card, cardless escalations stay individual.

    A card's open row carries the count of its still-open flagged runs, the
    latest run's state and ``context.run`` = the newest run. Its retired runs
    collapse into one resolved history row with the reason. After a retire, a
    fresh flagged run on the same card is simply a run with no retirement, so
    it opens a new row."""
    notes: list[dict] = []
    by_card: dict[str, list[dict]] = {}
    for r in flagged:
        card = _card(r)
        if card:
            by_card.setdefault(card, []).append(r)
        else:
            n = shape_escalation(r)
            info = retired.get(_run_key(r.get("id")))
            if info:
                _mark_retired(n, info)
            notes.append(n)
    for card, runs in by_card.items():
        runs.sort(key=lambda r: sessions_mod.epoch(r.get("started_at")), reverse=True)
        live = [r for r in runs if _run_key(r.get("id")) not in retired]
        gone = [r for r in runs if _run_key(r.get("id")) in retired]
        if live:
            n = shape_escalation(live[0])
            n["id"] = f"esc:card:{card}"
            n["count"] = len(live)
            n["latest_state"] = live[0].get("status") or "unknown"
            n["runs"] = [
                {"id": r.get("id"), "status": r.get("status") or "unknown",
                 "at": sessions_mod.epoch(r.get("started_at"))}
                for r in live
            ]
            notes.append(n)
        if gone:
            n = shape_escalation(gone[0])
            n["id"] = f"esc:card:{card}:retired:{gone[0].get('id')}"
            n["count"] = len(gone)
            n["latest_state"] = gone[0].get("status") or "unknown"
            _mark_retired(n, retired[_run_key(gone[0].get("id"))])
            notes.append(n)
    notes.sort(key=lambda n: n["at"], reverse=True)
    return notes


def _mark_retired(n: dict, info: dict) -> None:
    n["state"] = "resolved"
    n["retired"] = {"reason": info.get("reason"), "at": info.get("at")}


async def build_alerts(flagged: list[dict], st, reader) -> list[dict]:
    """Layers 1+2 for the escalation feed. Cleanup only records a display-time
    retirement in this app's own table: nothing is deleted, answered, resumed
    or moved on the board, and a lookup failure retires nothing."""
    retired = st.retired()
    cards = {_card(r) for r in flagged if _card(r) and _run_key(r.get("id")) not in retired}
    if cards:
        try:
            statuses = await reader.statuses(cards)
        except Exception:  # noqa: BLE001 - cleanup must never break the feed
            log.warning("card status lookup failed; nothing retired", exc_info=True)
            statuses = {}
        for key, card, reason in plan_alert_retirements(flagged, statuses, retired):
            st.retire(key, card, reason)
        retired = st.retired()
    return group_alerts(flagged, retired)


#: Cleanup is optional work: bounded in fan-out, concurrency and total time.
QUESTION_CHECK_LIMIT = 20
QUESTION_CHECK_CONCURRENCY = 4
QUESTION_CHECK_BUDGET_S = 8.0
QUESTION_CHECK_TIMEOUT_S = 4.0
_q_cursor = [0]


async def retire_cancelled_questions(notes: list[dict], base: str, token: str, st) -> list[dict]:
    """Retire PENDING questions whose asking run is confirmed ``cancelled``
    and whose session has no live run. A successful run (the session is
    waiting for this very answer), an active sibling, a missing run, any
    lookup error or an exhausted time budget keeps the question. The platform
    row is left pending: this never dismisses or answers it."""
    retired = st.retired()
    todo = [
        n for n in notes
        if n.get("kind") == "question" and n.get("state") == "open" and str(n.get("id", "")).startswith("hq:")
    ]
    pending = [n for n in todo if f"q:{n['id'][3:]}" not in retired]
    # Rotate the bounded window across polls so older questions are reached.
    start = _q_cursor[0] % len(pending) if pending else 0
    check = (pending[start:] + pending[:start])[:QUESTION_CHECK_LIMIT]
    _q_cursor[0] = start + len(check)
    if check:
        sem = asyncio.Semaphore(QUESTION_CHECK_CONCURRENCY)

        async def one(client, n):
            async with sem:
                if await _confirmed_dead(client, base, token, n.get("context") or {}):
                    st.retire(f"q:{n['id'][3:]}", (n.get("context") or {}).get("card"),
                              "asking run was cancelled")

        async with httpx.AsyncClient(timeout=QUESTION_CHECK_TIMEOUT_S) as client:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(one(client, n) for n in check)), QUESTION_CHECK_BUDGET_S
                )
            except asyncio.TimeoutError:
                log.warning("question cleanup budget exhausted; unresolved ones kept")
    retired = st.retired()
    for n in todo:
        info = retired.get(f"q:{n['id'][3:]}")
        if info:
            _mark_retired(n, info)
            n["status"], n["suggestions"] = "retired", []
    return notes


async def _confirmed_dead(client: httpx.AsyncClient, base: str, token: str, ctx: dict) -> bool:
    run_id, session = ctx.get("run"), ctx.get("session")
    if not run_id:
        return False
    try:
        run = await ap_client.get_json(client, base, token, f"/api/runs/{run_id}")
        if not isinstance(run, dict) or run.get("status") != "cancelled":
            return False
        if session:
            sib = await ap_client.get_json(
                client, base, token, "/api/runs", session_id=session, limit=50
            )
            if not isinstance(sib, list) or any(
                (r.get("status") or "pending") not in _RUN_TERMINAL for r in sib
            ):
                return False
        return True
    except (httpx.HTTPError, ap_client.APError):
        return False
