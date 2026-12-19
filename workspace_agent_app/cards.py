"""Live Kanban status per card, for the System tab's self-cleaning.

The Agents Platform exposes no card status, so it is read from this
workspace's own Notion app (``GET /api/apps/notion/kanban/properties``) with
the workspace API key. Anything short of a clean answer is ``None`` =
*unknown*, and unknown never retires a notice: an unconfigured key, a down
Notion app, a renamed field and an unreadable card all leave the alert up.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

import httpx

log = logging.getLogger("aw_apps.workspace_agent.cards")

URL_VAR = "AW_WORKSPACE_API_URL"
KEY_VAR = "AW_WORKSPACE_API_KEY"
TTL_S = 60.0
TIMEOUT_S = 8.0
#: Lookups per pass; the rest wait for the next pass (rotating), never skipped.
MAX_REQUESTS = 25

#: Card statuses after which a flow escalation on the card is moot.
TERMINAL_CARD_STATUSES = frozenset({"done", "ready to deploy", "archived"})


def norm(status: str | None) -> str:
    return " ".join(str(status or "").split()).lower()


class CardStatusReader:
    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, str | None]] = {}
        self._cursor = 0

    async def statuses(self, cards: set[str]) -> dict[str, str | None]:
        base = (os.environ.get(URL_VAR) or "").strip().rstrip("/")
        key = (os.environ.get(KEY_VAR) or "").strip()
        out: dict[str, str | None] = {}
        todo: list[str] = []
        now = time.monotonic()
        for c in sorted(cards):
            hit = self._cache.get(c)
            if hit and now - hit[0] < TTL_S:
                out[c] = hit[1]
            else:
                todo.append(c)
        if not todo:
            return out
        # Budget applies to real requests only, rotating so no card starves.
        start = self._cursor % len(todo)
        todo = todo[start:] + todo[:start]
        self._cursor += MAX_REQUESTS
        out.update({c: None for c in todo[MAX_REQUESTS:]})
        todo = todo[:MAX_REQUESTS]
        if not base or not key:
            return {**out, **{c: None for c in todo}}
        sem = asyncio.Semaphore(5)

        async def one(client: httpx.AsyncClient, c: str):
            async with sem:
                try:
                    r = await client.get(
                        f"{base}/api/apps/notion/kanban/properties",
                        params={"page_id": c},
                        headers={"X-Api-Key": key},
                    )
                    if r.status_code != 200:
                        return c, None
                    return c, _status_of(r.json())
                except (httpx.HTTPError, ValueError):
                    return c, None

        async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
            for c, st in await asyncio.gather(*(one(client, c) for c in todo)):
                out[c] = st
                # Only a non-terminal status is cached: a terminal one is what
                # retires a notice, so it is always re-read (a card reopened
                # within the TTL must not retire its new escalation). Retired
                # runs drop out of the lookup, so this stays bounded.
                if st is not None and norm(st) not in TERMINAL_CARD_STATUSES:
                    self._cache[c] = (time.monotonic(), st)
        return out


def _status_of(body) -> str | None:
    if not isinstance(body, dict):
        return None
    props = body.get("properties") if isinstance(body.get("properties"), dict) else body
    val = props.get("Status") if isinstance(props, dict) else None
    if isinstance(val, dict):
        val = val.get("name") or (val.get("select") or {}).get("name")
    return val if isinstance(val, str) and val.strip() else None
