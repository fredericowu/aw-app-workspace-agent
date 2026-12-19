"""Coverage for workspace_agent_app/notifications.py and the System routes.

What matters most: the two feeds map onto one shape; an answer goes to the
platform with ``answer`` (not ``text``); an escalation has no reply action;
and the escalation feed reads the same runs sweep the rail uses.

Run: python -m pytest tests/test_notifications.py -q
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workspace_agent_app import ap_client  # noqa: E402
from workspace_agent_app import notifications as notes  # noqa: E402
from workspace_agent_app import routes as routes_mod  # noqa: E402


def question(**extra):
    return {
        "id": "q1",
        "token": "tok1",
        "run_id": "r1",
        "session_id": "s1",
        "agent_slug": "architect",
        "question": "Ship it?",
        "answer": None,
        "status": "pending",
        "created_at": "2026-11-14T16:00:00+00:00",
        "notion_task_id": "card1",
        **extra,
    }


def run_row(run_id="r9", flagged=True, **extra):
    return {
        "id": run_id,
        "session_id": "s9",
        "source_slug": "coder",
        "flow_needs_human": flagged,
        "started_at": "2026-11-14T17:00:00+00:00",
        "input": {"input": "  review\nthis   change "},
        "notion_task_id": None,
        **extra,
    }


class _PatchedClient(httpx.AsyncClient):
    handler = None

    def __init__(self, *a, **kw):
        kw["transport"] = httpx.MockTransport(type(self).handler)
        super().__init__(*a, **kw)


@pytest.fixture
def intercept(monkeypatch):
    calls: list[tuple[str, str, str]] = []

    def install(routes: dict):
        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path, request.url.query.decode()))
            body = routes.get(request.url.path)
            if body is None:
                return httpx.Response(404, json={"detail": "no fake"})
            return httpx.Response(200, json=body(request) if callable(body) else body)

        _PatchedClient.handler = staticmethod(handler)
        monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
        return calls

    return install


def test_preview_collapses_and_truncates():
    assert notes._preview("a\n  b") == "a b"
    assert notes._preview("x" * 200, 10) == "x" * 9 + "…"


def test_shape_question_open_has_suggestions_and_session():
    n = notes.shape_question(question())
    assert n["id"] == "hq:q1" and n["kind"] == "question" and n["state"] == "open"
    assert n["context"] == {"run": "r1", "session": "s1", "card": "card1"}
    assert n["from_agent"] == "architect" and n["body"] == "Ship it?"
    assert n["suggestions"] and n["replies"] == []


def test_shape_question_answered_is_resolved_with_the_answer_as_a_user_reply():
    n = notes.shape_question(question(status="answered", answer="yes"))
    assert n["state"] == "resolved" and n["suggestions"] == []
    assert n["replies"][0]["role"] == "user" and n["replies"][0]["text"] == "yes"


def test_shape_question_tolerates_missing_fields():
    n = notes.shape_question({"token": "t"})
    assert n["state"] == "open" and n["from_agent"] == "unknown" and n["body"] == ""


def test_shape_escalation_is_a_critical_alert_without_reply_affordances():
    n = notes.shape_escalation(run_row())
    assert n["id"] == "esc:r9" and n["kind"] == "alert" and n["severity"] == "critical"
    assert n["body"] == "review this change"
    assert n["context"]["session"] == "s9"
    assert n["suggestions"] == [] and n["replies"] == []


def test_shape_escalation_falls_back_when_there_is_no_prompt():
    n = notes.shape_escalation({"id": "r", "input": {}})
    assert n["body"] == "A flow run needs a human decision." and n["from_agent"] == "unknown"


def by_status(rows):
    """Fake /api/human-questions honouring the status and limit params."""

    def handler(request):
        q = dict(request.url.params)
        out = [r for r in rows if q.get("status") in (None, "all", r.get("status", "pending"))]
        return out[: int(q.get("limit", 100))]

    return handler


def test_build_questions_never_touches_the_runs_sweep(intercept):
    calls = intercept({"/api/human-questions": by_status([question(), question(id="q2", token="t2")])})
    out = asyncio.run(notes.build_questions("http://ap", "tok"))
    assert sorted(n["id"] for n in out["notifications"]) == ["hq:q1", "hq:q2"]
    assert [c[1] for c in calls] == ["/api/human-questions"] * 2
    assert "status=pending" in calls[0][2] and "status=answered" in calls[1][2]


def test_old_answer_survives_newer_pending_and_superseded_is_not_listed(intercept):
    rows = [question(id=f"p{i}") for i in range(150)]
    rows.append(question(id="old", status="answered", answer="a", answered_at="2026-01-01T00:00:00"))
    rows.append(question(id="sup", status="superseded"))
    intercept({"/api/human-questions": by_status(rows)})
    out = asyncio.run(notes.build_questions("http://ap", "tok"))
    ids = {n["id"] for n in out["notifications"]}
    assert "hq:old" in ids and "hq:sup" not in ids
    assert [n["status"] for n in out["notifications"] if n["id"] == "hq:old"] == ["answered"]


def test_build_questions_tolerates_a_non_list_upstream(intercept):
    intercept({"/api/human-questions": {"detail": "x"}})
    assert asyncio.run(notes.build_questions("http://ap", "tok")) == {"notifications": []}


def test_escalations_are_shaped_newest_first():
    out = notes.escalations(
        [run_row("old", started_at="2026-11-14T10:00:00+00:00"), run_row("new")]
    )
    assert [n["id"] for n in out] == ["esc:new", "esc:old"]


def test_flagged_runs_filters_the_sweep():
    from workspace_agent_app import sessions

    assert [r["id"] for r in sessions.flagged_runs([run_row("a"), run_row("b", flagged=False)])] == ["a"]


def _runs_sweep_calls(calls):
    return [c for c in calls if c[1] == "/api/runs" and "limit=1000" in c[2]]


def _bootstrap_fakes(intercept):
    return intercept(
        {
            "/api/agents": [],
            "/api/agent-groups": [],
            "/api/models": [],
            "/api/sessions": [],
            "/api/human-questions": by_status([question()]),
            "/api/runs": [run_row("r9"), run_row("r8", flagged=False)],
        }
    )


def test_bootstrap_makes_exactly_one_runs_sweep_and_still_lists_both_feeds(intercept):
    """The escalations feed must ride the rail's sweep, not issue its own."""
    calls = _bootstrap_fakes(intercept)
    body = client().get("/api/bootstrap").json()
    assert len(_runs_sweep_calls(calls)) == 1
    assert sorted(n["id"] for n in body["notifications"]) == ["esc:r9", "hq:q1"]
    assert body["stats"]["needs_you"] == 2


def test_rail_poll_carries_escalations_without_a_second_sweep(intercept):
    calls = _bootstrap_fakes(intercept)
    for url in ("/api/sessions", "/api/sessions?full=1"):
        calls.clear()
        body = client().get(url).json()
        assert [n["id"] for n in body["escalations"]] == ["esc:r9"]
        assert "flagged_runs" not in body
        assert len(_runs_sweep_calls(calls)) == 1


def test_notifications_poll_makes_no_runs_call_at_all(intercept):
    calls = _bootstrap_fakes(intercept)
    client().get("/api/notifications")
    # No runs SWEEP; the one open question costs a single-run lookup (retirement
    # needs to confirm its run is not cancelled).
    assert [c[1] for c in calls] == ["/api/human-questions"] * 2 + ["/api/runs/r1"]


def _pending(**extra):
    return question(workspace_slug="ws1", **extra)


def test_answer_posts_as_the_viewer_with_answer_field_and_server_side_scope(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/human-questions":
            return httpx.Response(200, json=[_pending()])
        seen["path"] = request.url.path
        seen["auth"] = request.headers["authorization"]
        seen["body"] = request.read()
        return httpx.Response(200, json={"outcome": "accepted"})

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    out = asyncio.run(notes.answer_question("http://ap", "platform", "q1", "yes", "viewer-jwt"))
    assert out == {"ok": True}
    assert seen["path"] == "/api/office/questions/q1/answer"
    assert seen["auth"] == "Bearer viewer-jwt" and "platform" not in seen["auth"]
    assert httpx.Response(200, content=seen["body"]).json() == {
        "answer": "yes", "run_id": "r1", "workspace": "ws1"
    }


def test_answer_unknown_or_unscoped_question_never_reaches_the_answer_route(intercept):
    calls = intercept({"/api/human-questions": [question()], "/api/runs/r1": {"workspace": None}})
    with pytest.raises(notes.AnswerRefused) as e:
        asyncio.run(notes.answer_question("http://ap", "p", "q1", "yes", "v"))
    assert e.value.status == 404
    with pytest.raises(notes.AnswerRefused):
        asyncio.run(notes.answer_question("http://ap", "p", "nope", "yes", "v"))
    assert [c[1] for c in calls] == ["/api/human-questions", "/api/runs/r1", "/api/human-questions", "/api/human-questions"]


def test_answer_legacy_row_takes_the_workspace_from_the_run(monkeypatch):
    seen = {}

    def handler(request):
        if request.url.path == "/api/human-questions":
            return httpx.Response(200, json=[question()])  # no workspace_slug
        if request.url.path == "/api/runs/r1":
            return httpx.Response(200, json={"workspace": "wsrun"})
        seen["body"] = request.read()
        return httpx.Response(200, json={"outcome": "accepted"})

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    assert asyncio.run(notes.answer_question("http://ap", "p", "q1", "yes", "v")) == {"ok": True}
    assert b"wsrun" in seen["body"]


def test_answer_retry_after_commit_reaches_the_platform_by_you(monkeypatch):
    """The row is answered by the first POST; the retry must still find it."""
    state = {"answered": False}

    def handler(request):
        if request.url.path == "/api/human-questions":
            rows = [_pending(status="answered" if state["answered"] else "pending")]
            return httpx.Response(200, json=[r for r in rows if request.url.params["status"] in ("all", r["status"])])
        state["answered"] = True
        return httpx.Response(200, json={"outcome": "already_resolved", "by_you": True})

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    for _ in range(2):
        assert asyncio.run(notes.answer_question("http://ap", "p", "q1", "yes", "v")) == {"ok": True}


@pytest.mark.parametrize("code,refused", [(404, True), (403, True), (500, False)])
def test_answer_run_lookup_denial_is_404_but_outage_is_502_path(monkeypatch, code, refused):
    def handler(request):
        if request.url.path == "/api/human-questions":
            return httpx.Response(200, json=[question()])
        return httpx.Response(code, json={})

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(notes.AnswerRefused if refused else ap_client.APError):
        asyncio.run(notes.answer_question("http://ap", "p", "q1", "yes", "v"))


def test_answer_lookup_is_not_cut_off_by_the_feed_limit(monkeypatch):
    """The lookup asks for a window wider than the feed's 100 rows."""
    limits = []

    def handler(request):
        if request.url.path == "/api/human-questions":
            limits.append(int(request.url.params["limit"]))
            return httpx.Response(200, json=[_pending()])
        return httpx.Response(200, json={"outcome": "accepted"})

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    asyncio.run(notes.answer_question("http://ap", "p", "q1", "yes", "v"))
    assert limits == [notes.LOOKUP_LIMIT] and notes.LOOKUP_LIMIT > notes.QUESTION_LIMIT


@pytest.mark.parametrize("up,status", [(401, 404), (403, 404), (404, 404), (400, 400)])
def test_answer_maps_platform_refusals_to_fixed_details(monkeypatch, up, status):
    def handler(request):
        if request.url.path == "/api/human-questions":
            return httpx.Response(200, json=[_pending()])
        return httpx.Response(up, json={"detail": "SECRET question text"})

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(notes.AnswerRefused) as e:
        asyncio.run(notes.answer_question("http://ap", "p", "q1", "yes", "v"))
    assert e.value.status == status and "SECRET" not in e.value.detail


def test_answer_lost_race_is_409_but_own_replay_is_ok(monkeypatch):
    out = {"outcome": "already_resolved", "by_you": False}

    def handler(request):
        if request.url.path == "/api/human-questions":
            return httpx.Response(200, json=[_pending()])
        return httpx.Response(200, json=out)

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(notes.AnswerRefused) as e:
        asyncio.run(notes.answer_question("http://ap", "p", "q1", "yes", "v"))
    assert e.value.status == 409
    out["by_you"] = True
    assert asyncio.run(notes.answer_question("http://ap", "p", "q1", "yes", "v")) == {"ok": True}


# ---- routes ---------------------------------------------------------------


def client(monkeypatch=None):
    return TestClient(routes_mod.build_routes(lambda: ("http://ap", "tok")))


def test_system_routes_503_when_unconfigured():
    c = TestClient(routes_mod.build_routes(lambda: ("", "")))
    assert c.get("/api/notifications").status_code == 503
    assert c.post("/api/notifications/hq:t/reply", json={"text": "x"}).status_code == 503


def test_notifications_route_passes_through_and_502s(monkeypatch):
    async def ok(base, token):
        return {"notifications": [{"id": "hq:t"}]}

    monkeypatch.setattr(notes, "build_questions", ok)
    assert client().get("/api/notifications").json() == {"notifications": [{"id": "hq:t"}]}

    async def boom(base, token):
        raise ap_client.APError("down")

    monkeypatch.setattr(notes, "build_questions", boom)
    assert client().get("/api/notifications").status_code == 502


class _Identity:
    """ASGI shim standing in for the runtime's IdentityGuard."""

    def __init__(self, app, claims):
        self.app, self.claims = app, claims

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.claims is not None:
            scope["aw_identity"] = self.claims
        await self.app(scope, receive, send)


def viewer_client(claims):
    app = routes_mod.build_routes(lambda: ("http://ap", "platform"))
    return TestClient(_Identity(app, claims))


def test_reply_forwards_the_viewers_own_token_not_the_platform_token(monkeypatch):
    seen = {}

    async def fake(base, token, qid, text, viewer):
        seen.update(token=token, qid=qid, text=text, viewer=viewer)
        return {"ok": True}

    monkeypatch.setattr(notes, "answer_question", fake)
    r = viewer_client({"sub": "7"}).post(
        "/api/notifications/hq:q1/reply", json={"text": "  go  "},
        headers={"Authorization": "Bearer viewer-jwt"},
    )
    assert r.status_code == 200
    assert seen == {"token": "platform", "qid": "q1", "text": "go", "viewer": "viewer-jwt"}
    c = viewer_client({"sub": "7"})
    c.cookies.set("aw_id_jwt", "cookie-jwt")
    assert c.post("/api/notifications/hq:q1/reply", json={"text": "go"}).status_code == 200
    assert seen["viewer"] == "cookie-jwt"


@pytest.mark.parametrize("claims", [None, {"api_key": True}, {"scoped": True}, "x"])
def test_reply_without_a_person_is_404_and_never_calls_upstream(monkeypatch, claims):
    async def boom(*a):
        raise AssertionError("upstream must not be reached")

    monkeypatch.setattr(notes, "answer_question", boom)
    r = viewer_client(claims).post(
        "/api/notifications/hq:q1/reply", json={"text": "x"},
        headers={"Authorization": "Bearer t"},
    )
    assert r.status_code == 404 and r.json() == {"detail": "not found"}


def test_reply_refusal_status_passes_through_without_upstream_text(monkeypatch):
    async def refuse(*a):
        raise notes.AnswerRefused(409, "question already answered")

    monkeypatch.setattr(notes, "answer_question", refuse)
    r = viewer_client({"sub": "7"}).post(
        "/api/notifications/hq:q1/reply", json={"text": "x"},
        headers={"Authorization": "Bearer t"},
    )
    assert r.status_code == 409 and r.json() == {"detail": "question already answered"}


def test_reply_refuses_an_escalation_and_a_blank_answer():
    c = viewer_client({"sub": "7"})
    assert c.post("/api/notifications/esc:r9/reply", json={"text": "x"}).status_code == 400
    assert c.post("/api/notifications/hq:/reply", json={"text": "x"}).status_code == 400
    assert c.post("/api/notifications/hq:t/reply", json={"text": "  "}).status_code == 400


def test_reply_surfaces_a_platform_outage_as_502(monkeypatch):
    async def down(*a):
        raise ap_client.APError("down")

    monkeypatch.setattr(notes, "answer_question", down)
    r = viewer_client({"sub": "7"}).post(
        "/api/notifications/hq:t/reply", json={"text": "x"}, headers={"Authorization": "Bearer t"}
    )
    assert r.status_code == 502


@pytest.mark.parametrize("answer", ["transport", 500, "notjson"])
def test_answer_upstream_failures_are_apierrors(monkeypatch, answer):
    def handler(request):
        if request.url.path == "/api/human-questions":
            return httpx.Response(200, json=[_pending()])
        if answer == "transport":
            raise httpx.ConnectError("down")
        if answer == "notjson":
            return httpx.Response(200, content=b"<html>")
        return httpx.Response(answer, json={"detail": "x"})

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(ap_client.APError):
        asyncio.run(notes.answer_question("http://ap", "p", "q1", "yes", "v"))


def test_answered_question_carries_replied_metadata():
    pending = notes.shape_question(question())
    assert pending["answered"] is None
    done = notes.shape_question(
        question(status="answered", answer="ok", answered_at="2026-12-08T10:00:00", answered_via="telegram", answered_by="u1")
    )
    assert done["state"] == "resolved"
    assert done["answered"]["via"] == "telegram" and done["answered"]["by"] == "u1"
    assert done["answered"]["at"] and done["replies"][0]["at"] == done["answered"]["at"]


# ---- dismiss an agent question --------------------------------------------


def _dismiss_handler(seen, pending_ids=("q1",), dismissed=("q1",), status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/human-questions":
            seen["list"] = request.url.query.decode()
            return httpx.Response(200, json=[question(id=i) for i in pending_ids])
        seen["path"] = request.url.path
        seen["auth"] = request.headers["authorization"]
        seen["body"] = httpx.Response(200, content=request.read()).json()
        return httpx.Response(status, json={"ok": True, "dismissed": list(dismissed)})

    return handler


def test_dismiss_posts_the_one_id_to_the_platform_dismiss_route(monkeypatch):
    seen = {}
    _PatchedClient.handler = staticmethod(_dismiss_handler(seen))
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    assert asyncio.run(notes.dismiss_question("http://ap", "platform", "q1")) == {"ok": True}
    assert "status=pending" in seen["list"]
    assert seen["path"] == "/api/human-questions/dismiss"
    assert seen["auth"] == "Bearer platform"
    assert seen["body"] == {"ids": ["q1"]}


def test_dismiss_unknown_or_not_pending_id_never_reaches_the_dismiss_route(monkeypatch):
    seen = {}
    _PatchedClient.handler = staticmethod(_dismiss_handler(seen, pending_ids=("other",)))
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(notes.AnswerRefused) as e:
        asyncio.run(notes.dismiss_question("http://ap", "platform", "q1"))
    assert e.value.status == 404 and "path" not in seen


def test_dismiss_lost_race_is_409(monkeypatch):
    seen = {}
    _PatchedClient.handler = staticmethod(_dismiss_handler(seen, dismissed=()))
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(notes.AnswerRefused) as e:
        asyncio.run(notes.dismiss_question("http://ap", "platform", "q1"))
    assert e.value.status == 409


@pytest.mark.parametrize("up,status", [(404, 404), (403, 404), (401, 404)])
def test_dismiss_maps_platform_denials_to_fixed_404(monkeypatch, up, status):
    _PatchedClient.handler = staticmethod(_dismiss_handler({}, status=up))
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(notes.AnswerRefused) as e:
        asyncio.run(notes.dismiss_question("http://ap", "platform", "q1"))
    assert (e.value.status, e.value.detail) == (status, "not found")


def test_dismiss_platform_error_is_an_ap_error(monkeypatch):
    _PatchedClient.handler = staticmethod(_dismiss_handler({}, status=500))
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(ap_client.APError):
        asyncio.run(notes.dismiss_question("http://ap", "platform", "q1"))


def test_cancelled_question_is_resolved_and_not_replied():
    n = notes.shape_question(question(status="cancelled"))
    assert n["state"] == "resolved" and n["status"] == "cancelled"
    assert n["suggestions"] == [] and n["replies"] == []


def test_dismiss_route_calls_dismiss_as_a_person(monkeypatch):
    seen = {}

    async def fake(base, token, qid):
        seen.update(token=token, qid=qid)
        return {"ok": True}

    monkeypatch.setattr(notes, "dismiss_question", fake)
    r = viewer_client({"sub": "7"}).post(
        "/api/notifications/hq:q1/dismiss", headers={"Authorization": "Bearer viewer-jwt"}
    )
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert seen == {"token": "platform", "qid": "q1"}


@pytest.mark.parametrize("claims", [None, {"api_key": True}, {"scoped": True}, "x"])
def test_dismiss_route_without_a_person_is_404_and_never_calls_upstream(monkeypatch, claims):
    async def boom(*a):
        raise AssertionError("upstream must not be reached")

    monkeypatch.setattr(notes, "dismiss_question", boom)
    r = viewer_client(claims).post(
        "/api/notifications/hq:q1/dismiss", headers={"Authorization": "Bearer t"}
    )
    assert r.status_code == 404 and r.json() == {"detail": "not found"}


def test_dismiss_route_refusal_passes_through_and_escalations_cannot_be_dismissed(monkeypatch):
    async def refuse(*a):
        raise notes.AnswerRefused(409, "question already closed")

    monkeypatch.setattr(notes, "dismiss_question", refuse)
    c = viewer_client({"sub": "7"})
    h = {"Authorization": "Bearer t"}
    r = c.post("/api/notifications/hq:q1/dismiss", headers=h)
    assert r.status_code == 409 and r.json() == {"detail": "question already closed"}
    assert c.post("/api/notifications/esc:r9/dismiss", headers=h).status_code == 400
    assert c.post("/api/notifications/hq:/dismiss", headers=h).status_code == 400


def test_dismiss_unreachable_platform_is_an_ap_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/human-questions":
            return httpx.Response(200, json=[question()])
        raise httpx.ConnectError("down")

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(ap_client.APError):
        asyncio.run(notes.dismiss_question("http://ap", "platform", "q1"))


@pytest.mark.parametrize(
    "content",
    [b"not json", b"[1]", b'{"dismissed": "q10"}', b'{"dismissed": true}', b"{}"],
)
def test_dismiss_bad_platform_body_is_an_ap_error(monkeypatch, content):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/human-questions":
            return httpx.Response(200, json=[question()])
        return httpx.Response(200, content=content)

    _PatchedClient.handler = staticmethod(handler)
    monkeypatch.setattr(httpx, "AsyncClient", _PatchedClient)
    with pytest.raises(ap_client.APError):
        asyncio.run(notes.dismiss_question("http://ap", "platform", "q1"))
