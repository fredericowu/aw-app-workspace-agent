"""workspace_agent_app's mode-agnostic FastAPI sub-app.

``build_routes(resolve_config, store)`` returns the same sub-app in both
modes — integrated (``plugin.py`` hands it to ``ctx.routes.register(...)``,
mounted at ``/api/apps/workspace-agent`` behind the runtime's
``IdentityGuard``) and standalone (``__main__.py`` mounts it at the same
prefix, no guard).

Every path here is RELATIVE, so both modes serve the identical shape:

    /api/apps/workspace-agent/api/bootstrap
    /api/apps/workspace-agent/api/sessions
    /api/apps/workspace-agent/api/runs/{run_id}/stream
    /api/apps/workspace-agent/              (the command-center frontend)

The frontend (frontend/app.js) does relative ``fetch('api/...')`` calls from
whatever page it was served at — this sub-app therefore serves the static
frontend at its OWN root ("/"), not under a nested path, so "api/bootstrap"
resolves to a sibling of that root rather than under some /ui/ subdirectory.
The ``/api/...`` routes are registered before the static mount so they take
priority over it for those exact paths.

``resolve_config`` is a zero-argument callable returning the current
``(agents_platform_base, agents_platform_token)`` pair — passed in rather
than read once, so a settings change takes effect on the very next request
with no restart (same pattern as aw-app-apple-automation's plugin.py).

The platform bearer never leaves this process. Every upstream call is made
here, including the SSE passthrough: that token authorises everything on the
platform API, so handing it to an iframe would be handing it to the browser.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import ap_client
from . import notifications as notifications_mod
from . import sessions as sessions_mod
from .cards import CardStatusReader
from .store import Store

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

ConfigResolver = Callable[[], tuple[str, str]]

#: The workspace identity cookie (same name aw-backend and AP-MT read).
IDENTITY_COOKIE = "aw_id_jwt"


def _viewer_token(request: Request) -> str:
    """The signed-in person's own identity token, or "" when the request is
    not a person: the runtime's IdentityGuard puts the verified claims on
    ``scope["aw_identity"]``; an API key or scoped key has no viewer."""
    claims = request.scope.get("aw_identity")
    if not isinstance(claims, dict) or claims.get("api_key") or claims.get("scoped"):
        return ""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.cookies.get(IDENTITY_COOKIE, "")


log = logging.getLogger("aw_apps.workspace_agent.routes")


class NewSession(BaseModel):
    agent: str
    first_message: str


class Message(BaseModel):
    text: str


class Rename(BaseModel):
    name: str


class Toggle(BaseModel):
    value: bool


def build_routes(
    resolve_config: ConfigResolver | None = None, store: Store | None = None
) -> FastAPI:
    """Mode-agnostic factory — call this fresh for each mode."""
    app = FastAPI(title="workspace-agent")
    resolve = resolve_config or (lambda: ("", ""))
    st = store if store is not None else Store(None)
    reader = CardStatusReader()

    async def questions(base: str, token: str) -> dict:
        out = await notifications_mod.build_questions(base, token)
        out["notifications"] = await notifications_mod.retire_cancelled_questions(
            out["notifications"], base, token, st
        )
        return out

    async def escalations(rail: dict) -> list[dict]:
        return await notifications_mod.build_alerts(rail.get("flagged_runs") or [], st, reader)

    def creds() -> tuple[str, str]:
        base, token = resolve()
        if not base or not token:
            raise HTTPException(status_code=503, detail="platform token not configured")
        return base, token

    async def guarded(coro):
        """One place to turn an upstream failure into an HTTP status, so
        every route reports a bad token and an unreachable platform the same
        way and the frontend only has one shape to render."""
        try:
            return await coro
        except ap_client.APError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # ---- fleet (card 1/3) ---------------------------------------------

    @app.get("/api/bootstrap")
    async def bootstrap() -> dict:
        base, token = creds()
        data = await guarded(ap_client.fetch_bootstrap(base, token))
        # The rail ships with the first paint rather than as a second
        # round-trip: the Sessions view is one keystroke from the landing
        # view, and an empty rail that fills in a moment later reads as
        # "you have no sessions".
        # The rail is the slowest call (/api/sessions is ~7s for 100 rows) and
        # the least essential: if it fails the fleet and System tabs must
        # still load, so it degrades to an empty rail instead of 502ing the
        # whole first paint. ``degraded`` tells the frontend it is not "no
        # sessions".
        try:
            rail = await sessions_mod.build_rail(base, token, st)
        except ap_client.APError as exc:
            log.warning("bootstrap: session rail unavailable (%s)", type(exc).__name__)
            rail = {"sessions": [], "flagged_runs": []}
            data["degraded"] = ["sessions"]
            # Only the session list failed, perhaps: the runs sweep is a
            # separate call and carries the System tab's flow escalations.
            try:
                async with httpx.AsyncClient() as client:
                    sweep = await sessions_mod.fetch_sweep(client, base, token)
                rail["flagged_runs"] = sessions_mod.flagged_runs(sweep)
            except ap_client.APError:
                pass
        data["sessions"] = rail["sessions"]
        data["stats"]["sessions_open"] = sum(1 for s in rail["sessions"] if s["state"] == "open")
        # Same reasoning for System: the bell/badge count has to be real on
        # first paint, not fill in a few seconds later.
        notes = await guarded(questions(base, token))
        data["notifications"] = sorted(
            notes["notifications"] + await escalations(rail), key=lambda n: n["at"], reverse=True
        )
        data["stats"]["needs_you"] = sum(
            1
            for n in data["notifications"]
            if n["state"] == "open" and n["severity"] in ("action", "critical")
        )
        return data

    @app.get("/api/pulse")
    async def pulse() -> dict:
        base, token = creds()
        return await guarded(ap_client.fetch_pulse(base, token))

    # ---- system notifications (card 3/3) -------------------------------

    @app.get("/api/notifications")
    async def notifications() -> dict:
        base, token = creds()
        return await guarded(questions(base, token))

    @app.post("/api/notifications/{note_id}/reply")
    async def notification_reply(note_id: str, body: Message, request: Request) -> dict:
        """Only an agent QUESTION (``hq:<question id>``) can be replied to — a
        flow escalation has no reply action in v1, it is resolved by working
        the run/card, not by a text answer. The answer is made as the
        VIEWER: their own identity token goes upstream, never the platform
        token. No viewer identity (an API key, a scoped key, standalone mode)
        is the same 404 the platform gives a foreign question."""
        base, token = creds()
        kind, _, question_id = note_id.partition(":")
        if kind != "hq" or not question_id:
            raise HTTPException(status_code=400, detail="this notice has no reply action")
        text = body.text.strip()
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        viewer = _viewer_token(request)
        if not viewer:
            raise HTTPException(status_code=404, detail="not found")
        try:
            return await guarded(
                notifications_mod.answer_question(base, token, question_id, text, viewer)
            )
        except notifications_mod.AnswerRefused as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    @app.post("/api/notifications/{note_id}/dismiss")
    async def notification_dismiss(note_id: str, request: Request) -> dict:
        """Dismiss a pending agent QUESTION (``hq:<id>``) without answering.
        Needs a signed-in person, like the reply route: no viewer identity is
        the same 404 as a foreign question. Flow escalations have no dismiss."""
        base, token = creds()
        kind, _, question_id = note_id.partition(":")
        if kind != "hq" or not question_id:
            raise HTTPException(status_code=400, detail="this notice cannot be dismissed")
        if not _viewer_token(request):
            raise HTTPException(status_code=404, detail="not found")
        try:
            return await guarded(notifications_mod.dismiss_question(base, token, question_id))
        except notifications_mod.AnswerRefused as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from None

    # ---- sessions rail -------------------------------------------------

    @app.get("/api/sessions")
    async def list_sessions(full: bool = False) -> dict:
        """The rail.

        ``full=true`` is the authoritative build (``/api/sessions`` + one
        runs sweep) — used on first paint and periodically. The default is
        the cheap one-call refresh the ~10s poll uses; build_rail's docstring
        carries the measurement that makes the split worth having.
        """
        base, token = creds()
        rail = await guarded(sessions_mod.build_rail(base, token, st, full=full))
        rail["escalations"] = await escalations(rail)
        rail.pop("flagged_runs", None)
        return rail

    @app.get("/api/sessions/{session_id}/thread")
    async def thread(session_id: str) -> dict:
        base, token = creds()
        return await guarded(sessions_mod.build_thread(base, token, st, session_id))

    @app.post("/api/sessions")
    async def start_session(body: NewSession) -> dict:
        """Open a NEW CLI session by dispatching the first message with no
        ``session_id``. Returns ``run_id`` immediately; ``session_id`` is
        null until the CLI mints it (poll ``/api/runs/{run_id}``)."""
        base, token = creds()
        text = body.first_message.strip()
        if not text:
            raise HTTPException(status_code=400, detail="first_message is required")
        return await guarded(sessions_mod.dispatch(base, token, st, body.agent, text))

    @app.post("/api/sessions/{session_id}/messages")
    async def send_message(session_id: str, body: Message) -> dict:
        """Continue an EXISTING session — the same dispatch endpoint, with
        ``session_id`` set, which is exactly how the Telegram agent resumes
        a session. While a turn is running the message is queued server-side
        (``{"queued": true, "queue_id": ...}``) and sent when the session is
        idle, with or without a browser open."""
        base, token = creds()
        text = body.text.strip()
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        agent = await guarded(_agent_for(base, token, st, session_id))
        return await guarded(
            sessions_mod.send_or_queue(base, token, st, agent, text, session_id)
        )

    @app.delete("/api/sessions/{session_id}/queue/{queue_id}")
    async def cancel_queued(session_id: str, queue_id: str) -> dict:
        """Withdraw a queued message before it is sent. 409 once it has
        already been dispatched — it is a real run by then."""
        if not st.cancel(session_id, queue_id):
            raise HTTPException(status_code=409, detail="that message was already sent")
        return {"cancelled": True}

    @app.patch("/api/sessions/{session_id}")
    async def rename_session(session_id: str, body: Rename) -> dict:
        base, token = creds()
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="name is required")
        return await guarded(sessions_mod.rename(base, token, session_id, name))

    @app.post("/api/sessions/{session_id}/pin")
    async def pin(session_id: str, body: Toggle) -> dict:
        return {"pinned": st.set_flag(session_id, "pinned", body.value)}

    @app.post("/api/sessions/{session_id}/archive")
    async def archive(session_id: str, body: Toggle) -> dict:
        return {"archived": st.set_flag(session_id, "archived", body.value)}

    # ---- runs ----------------------------------------------------------

    @app.get("/api/runs/{run_id}")
    async def run_status(run_id: str) -> dict:
        base, token = creds()
        return await guarded(sessions_mod.run_status(base, token, st, run_id))

    @app.get("/api/runs/{run_id}/events")
    async def run_events(run_id: str) -> list:
        """The tool trace, on demand — not part of the thread payload,
        because a long run's event list dwarfs its transcript."""
        base, token = creds()
        import httpx

        async def go():
            async with httpx.AsyncClient() as client:
                return await ap_client.get_json(client, base, token, f"/api/runs/{run_id}/events")

        data = await guarded(go())
        return data if isinstance(data, list) else []

    @app.get("/api/runs/{run_id}/stream")
    async def run_stream(run_id: str) -> StreamingResponse:
        base, token = creds()
        return StreamingResponse(
            ap_client.stream_sse(base, token, f"/api/runs/{run_id}/stream"),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                # Belt and braces for any proxy that ends up in front of
                # this route — Tier-1 mounts straight into the workspace
                # process, so today there is none, but a buffered SSE stream
                # fails as "the UI thinks forever" rather than as an error.
                "X-Accel-Buffering": "no",
            },
        )

    if FRONTEND_DIR.is_dir():
        app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")

    return app


async def _agent_for(base: str, token: str, store: Store, session_id: str) -> str:
    """Which agent to resume ``session_id`` with.

    ``POST /api/agents/{slug}/run`` is addressed by agent, but a session row
    carries no agent slug — so it has to come from the session's own runs.
    The cached ``agent_slug`` is the normal path; the fallback asks upstream
    for the session's most recent run, because a session the rail has never
    derived (deep in the list, or created since the last refresh) must still
    be answerable.
    """
    meta = store.meta(session_id) or {}
    if meta.get("agent_slug"):
        return str(meta["agent_slug"])

    import httpx

    async with httpx.AsyncClient() as client:
        runs = await ap_client.get_json(
            client,
            base,
            token,
            "/api/runs",
            session_id=session_id,
            summary="true",
            limit=1,
        )
    runs = runs if isinstance(runs, list) else []
    slug = runs[0].get("source_slug") if runs else None
    if not slug:
        raise ap_client.APError(
            "cannot tell which agent owns this session — it has no runs to read a slug from"
        )
    return str(slug)
