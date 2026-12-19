"""Needs-you layers 1+2: group flagged runs per card, retire what is moot.

Run: python -m pytest tests/test_notice_cleanup.py -q
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workspace_agent_app import cards as cards_mod  # noqa: E402
from workspace_agent_app import notifications as notes  # noqa: E402
from workspace_agent_app.store import Store  # noqa: E402


def run(rid, card=None, status="success", at="2026-12-19T10:00:00+00:00", **extra):
    return {
        "id": rid, "session_id": f"s-{rid}", "source_slug": "coder", "flow_needs_human": True,
        "started_at": at, "status": status, "input": {"input": "x"}, "notion_task_id": card, **extra,
    }


class FakeReader:
    def __init__(self, statuses):
        self.statuses_map = statuses
        self.calls = 0

    async def statuses(self, cards):
        self.calls += 1
        return {c: self.statuses_map.get(c) for c in cards}


def build(flagged, st, statuses):
    return asyncio.run(notes.build_alerts(flagged, st, FakeReader(statuses)))


def test_groups_runs_per_card_and_keeps_cardless_separate():
    flagged = [
        run("a1", "A", at="2026-12-19T10:00:00+00:00"),
        run("a2", "A", status="running", at="2026-12-19T11:00:00+00:00"),
        run("a3", "A", at="2026-12-19T09:00:00+00:00"),
        run("b1", "B"),
        run("c1"), run("c2"),
    ]
    out = build(flagged, Store(None), {"A": "In Progress", "B": "In Progress"})
    ids = sorted(n["id"] for n in out)
    assert ids == ["esc:c1", "esc:c2", "esc:card:A", "esc:card:B"]
    a = next(n for n in out if n["id"] == "esc:card:A")
    assert a["count"] == 3 and a["latest_state"] == "running" and a["context"]["run"] == "a2"
    assert sum(1 for n in out if n["state"] == "open" and n["context"]["card"]) == 2  # 3 on A + 1 on B → 2


@pytest.mark.parametrize("status", ["Done", "Ready to deploy", "Archived", " done "])
def test_terminal_card_retires_with_reason_and_history(status):
    st = Store(None)
    out = build([run("a1", "A"), run("a2", "A")], st, {"A": status})
    assert [n["state"] for n in out] == ["resolved"]
    assert out[0]["retired"]["reason"] == f"card is {status}" and out[0]["count"] == 2
    assert set(st.retired()) == {"run:a1", "run:a2"}


def test_active_sibling_unknown_and_non_terminal_are_kept():
    st = Store(None)
    out = build([run("a1", "A"), run("a2", "A", status="running"), run("u1", "U"), run("p1", "P")],
                st, {"A": "Done", "U": None, "P": "In Progress"})
    by = {n["id"]: n for n in out}
    assert by["esc:card:U"]["state"] == "open" and by["esc:card:P"]["state"] == "open"
    assert by["esc:card:A"]["state"] == "open" and by["esc:card:A"]["count"] == 1  # a2 stays
    assert set(st.retired()) == {"run:a1"}


def test_repeated_refresh_is_idempotent_and_never_rewrites_history():
    st = Store(None)
    first = build([run("a1", "A")], st, {"A": "Done"})
    at = st.retired()["run:a1"]["at"]
    for _ in range(3):
        again = build([run("a1", "A")], st, {"A": "Archived"})
    assert again == first and st.retired()["run:a1"]["at"] == at
    assert st.retired()["run:a1"]["reason"] == "card is Done"


def test_fresh_escalation_after_reopening_is_a_new_open_row():
    st = Store(None)
    build([run("a1", "A")], st, {"A": "Done"})
    out = build([run("a1", "A"), run("a9", "A", status="running", at="2026-12-20T10:00:00+00:00")],
                st, {"A": "In Progress"})
    by = {n["id"]: n for n in out}
    assert by["esc:card:A"]["state"] == "open" and by["esc:card:A"]["context"]["run"] == "a9"
    assert by["esc:card:A"]["count"] == 1
    assert by["esc:card:A:retired:a1"]["state"] == "resolved"


def test_card_lookup_failure_retires_nothing():
    class Boom:
        async def statuses(self, cards):
            raise RuntimeError("down")

    st = Store(None)
    out = asyncio.run(notes.build_alerts([run("a1", "A")], st, Boom()))
    assert out[0]["state"] == "open" and st.retired() == {}


# ---- questions ----------------------------------------------------------

def q(qid="q1", rid="r1", session="s1"):
    return notes.shape_question({"id": qid, "run_id": rid, "session_id": session, "agent_slug": "x",
                                 "question": "?", "created_at": "2026-12-19T10:00:00+00:00"})


def fake_platform(monkeypatch, run_status, siblings=()):
    methods = []

    def handler(request):
        methods.append(request.method)
        if request.url.path == "/api/runs/r1":
            return httpx.Response(404 if run_status is None else 200, json={"status": run_status})
        if request.url.path == "/api/runs":
            return httpx.Response(200, json=list(siblings))
        return httpx.Response(404)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(*a, transport=httpx.MockTransport(handler), **k))
    return methods


def retire_q(st):
    return asyncio.run(notes.retire_cancelled_questions([q(), q("q2", "r2", "s2")], "http://ap", "t", st))


def test_cancelled_run_retires_its_question_only_and_never_mutates(monkeypatch):
    methods = fake_platform(monkeypatch, "cancelled", [{"status": "cancelled"}])
    st = Store(None)
    out = retire_q(st)
    assert out[0]["state"] == "resolved" and out[0]["status"] == "retired"
    assert out[0]["retired"]["reason"] == "asking run was cancelled" and out[0]["suggestions"] == []
    assert out[1]["state"] == "open"  # r2 unknown (404) → kept
    assert set(methods) == {"GET"}


@pytest.mark.parametrize("status,sib", [
    ("success", []),                      # session is waiting for this answer
    ("running", []),
    (None, []),                           # unknown run
    ("cancelled", [{"status": "running"}]),  # active sibling in the same session
])
def test_waiting_active_and_unknown_questions_are_kept(monkeypatch, status, sib):
    fake_platform(monkeypatch, status, sib)
    out = retire_q(Store(None))
    assert out[0]["state"] == "open" and out[0]["id"] == "hq:q1"


# ---- card status reader ---------------------------------------------------

def test_reader_unconfigured_is_unknown(monkeypatch):
    monkeypatch.delenv(cards_mod.URL_VAR, raising=False)
    monkeypatch.delenv(cards_mod.KEY_VAR, raising=False)
    assert asyncio.run(cards_mod.CardStatusReader().statuses({"A"})) == {"A": None}


def test_reader_parses_status_and_treats_errors_as_unknown(monkeypatch):
    monkeypatch.setenv(cards_mod.URL_VAR, "http://ws")
    monkeypatch.setenv(cards_mod.KEY_VAR, "k")

    def handler(request):
        card = request.url.params["page_id"]
        assert request.headers["x-api-key"] == "k"
        if card == "ok":
            return httpx.Response(200, json={"Status": "Done", "QAStatus": "done"})
        return httpx.Response(500)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(*a, transport=httpx.MockTransport(handler), **k))
    assert asyncio.run(cards_mod.CardStatusReader().statuses({"ok", "bad"})) == {"ok": "Done", "bad": None}


# ---- coverage of the remaining branches -----------------------------------

def test_reader_caches_known_statuses_and_skips_the_network(monkeypatch):
    monkeypatch.setenv(cards_mod.URL_VAR, "http://ws")
    monkeypatch.setenv(cards_mod.KEY_VAR, "k")
    hits = []

    def handler(request):
        hits.append(1)
        return httpx.Response(200, json={"Status": "In Progress"})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(*a, transport=httpx.MockTransport(handler), **k))
    rd = cards_mod.CardStatusReader()
    assert asyncio.run(rd.statuses({"A"})) == {"A": "In Progress"}
    assert asyncio.run(rd.statuses({"A"})) == {"A": "In Progress"}
    assert len(hits) == 1


def test_reader_non_json_body_is_unknown(monkeypatch):
    monkeypatch.setenv(cards_mod.URL_VAR, "http://ws")
    monkeypatch.setenv(cards_mod.KEY_VAR, "k")
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(
        *a, transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"nope")), **k))
    assert asyncio.run(cards_mod.CardStatusReader().statuses({"A"})) == {"A": None}


@pytest.mark.parametrize("body,want", [
    (["x"], None),
    ({"properties": {"Status": {"name": "Done"}}}, "Done"),
    ({"Status": {"select": {"name": "Archived"}}}, "Archived"),
    ({"Status": "  "}, None),
])
def test_status_of_shapes(body, want):
    assert cards_mod._status_of(body) == want


def test_retired_cardless_alert_is_listed_resolved_with_reason():
    st = Store(None)
    st.retire("run:c1", None, "manual")
    out = notes.group_alerts([run("c1")], st.retired())
    assert out[0]["state"] == "resolved" and out[0]["retired"]["reason"] == "manual"


def test_question_without_a_run_is_kept():
    n = q()
    n["context"]["run"] = None
    assert asyncio.run(notes._confirmed_dead(None, "http://ap", "t", n["context"])) is False


def test_store_retired_roundtrip_through_the_database():
    from test_store import FakeDb
    from workspace_agent_app import store as store_mod

    db = FakeDb(rows={store_mod.RETIRED: [("run:a", "A", "card is Done", 5.0)]})
    s = Store(db)
    assert s.retired() == {"run:a": {"card": "A", "reason": "card is Done", "at": 5.0}}
    s.retire("run:b", "B", "why")
    name, sql, params = db.last()
    assert name == store_mod.RETIRED and "ON CONFLICT (notice_key) DO NOTHING" in sql
    assert params["k"] == "run:b" and params["reason"] == "why"


def _mock(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(*a, transport=httpx.MockTransport(handler), **k))


def test_terminal_status_is_never_cached_so_a_reopened_card_is_seen(monkeypatch):
    monkeypatch.setenv(cards_mod.URL_VAR, "http://ws")
    monkeypatch.setenv(cards_mod.KEY_VAR, "k")
    seq = iter(["Done", "In Progress"])
    _mock(monkeypatch, lambda r: httpx.Response(200, json={"Status": next(seq)}))
    rd = cards_mod.CardStatusReader()
    assert asyncio.run(rd.statuses({"A"})) == {"A": "Done"}
    assert asyncio.run(rd.statuses({"A"})) == {"A": "In Progress"}


def test_request_budget_rotates_so_no_card_starves(monkeypatch):
    monkeypatch.setenv(cards_mod.URL_VAR, "http://ws")
    monkeypatch.setenv(cards_mod.KEY_VAR, "k")
    monkeypatch.setattr(cards_mod, "MAX_REQUESTS", 2)
    asked = []

    def handler(request):
        asked.append(request.url.params["page_id"])
        return httpx.Response(200, json={"Status": "Done"})

    _mock(monkeypatch, handler)
    rd = cards_mod.CardStatusReader()
    cards = {"a", "b", "c", "d", "e"}
    seen = set()
    for _ in range(3):
        out = asyncio.run(rd.statuses(cards))
        assert sum(1 for v in out.values() if v is None) == 3  # over budget = unknown, not skipped forever
    seen = set(asked)
    assert seen == cards


def test_slow_question_checks_hit_the_budget_and_keep_the_question(monkeypatch):
    monkeypatch.setattr(notes, "QUESTION_CHECK_BUDGET_S", 0.05)

    async def slow(*a, **k):
        await asyncio.sleep(1)
        return True

    monkeypatch.setattr(notes, "_confirmed_dead", slow)
    st = Store(None)
    out = asyncio.run(notes.retire_cancelled_questions([q()], "http://ap", "t", st))
    assert out[0]["state"] == "open" and st.retired() == {}


def test_question_window_rotates_so_older_cancelled_one_is_reached(monkeypatch):
    monkeypatch.setattr(notes, "_q_cursor", [0])
    monkeypatch.setattr(notes, "QUESTION_CHECK_LIMIT", 2)
    qs = [q(f"hq:{i}") if False else q() for i in range(3)]
    for i, n in enumerate(qs):
        n["id"] = f"hq:{i}"
        n["context"] = {"run": f"r{i}", "session": "s"}
    seen = []

    async def dead(client, base, token, ctx):
        seen.append(ctx["run"])
        return ctx["run"] == "r2"

    monkeypatch.setattr(notes, "_confirmed_dead", dead)
    st = Store(None)
    for _ in range(2):
        asyncio.run(notes.retire_cancelled_questions(qs, "http://ap", "t", st))
    assert "q:2" in st.retired()
