"""The Agent Kit console at ``/console/``, backed by our owner-scoped routes (P2 step 2.4, CTO-6).

The console is the harness's packaged UI (``temporal_agent_kit/ui/dist``), served
unchanged. It calls ``api/<path>`` relative to its page, so from ``/console/`` every call
lands on ``/console/api/<path>``. Those routes are ours; the packaged app
(``create_agent_kit_app``) is never mounted: it lists every session in the namespace,
sends open CORS, starts its own session manager and takes the file viewer's config from the
request.

Route map (console path -> handler):

* ``attach``, ``messages``, ``approve``, ``callback-result``, ``status/{id}``,
  ``workflow-status/{id}``, ``sessions/{id}/close``, ``agent-interface/{id}``: the same
  handlers as ``/api/agent/...`` (a second instance of :func:`create_agent_router`, same
  store, directory and auth), so ownership, Redis-backed reads and error bodies are identical.
* ``GET sessions``: the caller's own list from the session directory, newest first, in the
  paginated ``{"sessions": [...], "next_page_token": null}`` shape Agent Kit 0.17 expects,
  never a Visibility list.
* ``GET sessions/{session_id}``: owner-scoped lookup for a single session (or owned subagent
  workflow), used when opening a ``?s=`` deep link.
* ``GET agents``: CodingAgent only, marked as needing init data so the console never starts
  a session by itself on boot.
* ``GET eval-suites``, ``GET evals``, ``GET experiments``: empty lists (auth-gated) so the
  console's Home and Evals views don't error when no eval suites are registered.
* ``POST sessions``: refused (403). Sessions start from the app, which picks the model,
  posture and demo seed the console can't express.
* ``POST files/view``, ``POST files/okf-graph``: 404. There is no Code Mode VFS until P4, and
  the request's ``source`` config is never trusted.

Everything else under ``/console/api/`` (``chat`` included) is a 404. No CORS headers are
added; the console is same-origin.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from simple_chat_agent.agent.contracts import AGENT_WORKFLOW_TYPE
from simple_chat_agent.api.agent_routes import (
    NO_STORE,
    AgentApi,
    HarnessError,
    HarnessErrorRoute,
    Ownership,
    SessionDirectory,
    _summary,
    closed_flags,
    not_found,
    temporal_ui_base,
)
from simple_chat_agent.api.agent_store import AgentStore

log = logging.getLogger(__name__)

CONSOLE_PATH = "/console"
CONSOLE_API_PREFIX = f"{CONSOLE_PATH}/api"

# The agent routes the console calls and gets unchanged from the agent router.
DELEGATED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/attach"),
        ("POST", "/messages"),
        ("POST", "/approve"),
        ("POST", "/callback-result"),
        ("GET", "/status/{session_id}"),
        ("GET", "/workflow-status/{session_id}"),
        ("POST", "/sessions/{session_id}/close"),
        ("GET", "/agent-interface/{session_id}"),
    }
)

CODING_AGENT_KEY = "coding"
CODING_AGENT_LABEL = "Coding agent"
CODING_AGENT_DESCRIPTION = "Works in your session's workspace: reads, edits and runs code, with your approval."
# The console starts a session for the first agent with no required init data when it has
# nothing to reopen (ui agentRun.initialize / initData.defaultBootAgent). Marking the init data
# required stops that boot-time create; the console shows "start one from New session", and
# that create is refused with a message pointing at the app.
_INIT_DATA = {
    "required": True,
    "schema": {
        "type": "object",
        "title": "Start from the app",
        "description": "Coding sessions are started from the main app. Open one there, then use its console link.",
        "properties": {},
    },
}


# Values of CONSOLE_ENABLED that turn the console off. Anything else, including leaving it
# unset, leaves the console on, in the catalog and locally.
_CONSOLE_OFF = {"0", "false", "no", "off", "none", "disabled"}


def console_enabled() -> bool:
    """On by default. ``CONSOLE_ENABLED`` only turns it off (``0``, ``false``, ``no``, ``off``)."""
    raw = (os.environ.get("CONSOLE_ENABLED") or "").strip().lower()
    return raw not in _CONSOLE_OFF


def console_dist() -> Path | None:
    from temporal_agent_kit.ui import packaged_ui_dist

    return packaged_ui_dist()


def _temporal_workflows_url() -> str | None:
    """Base workflows URL for the console's own Temporal UI link, or ``None`` when off."""
    base = temporal_ui_base()
    if base is None:
        return None
    namespace = quote(os.environ.get("TEMPORAL_NAMESPACE", "default"), safe="")
    return f"{base}/namespaces/{namespace}/workflows"


def _console_session(
    record: dict[str, Any], *, closed: bool, workflows_url: str | None
) -> dict[str, Any]:
    """One session in the Agent Kit 0.17 console shape: ``label`` is the agent label,
    ``title`` is the session's title, and ``temporal_workflows_url`` links to Temporal UI."""
    summary = _summary(record, closed=closed)
    summary["label"] = CODING_AGENT_LABEL
    if workflows_url is not None:
        summary["temporal_workflows_url"] = workflows_url
    return summary


def create_console_router(
    *,
    agent_router: APIRouter,
    store: AgentStore,
    directory: SessionDirectory,
    temporal: Callable[[], Awaitable[Any]],
    current_user: Callable[[Request], Any],
    task_queue: str,
) -> APIRouter:
    """The console's API. Mount with ``prefix="/console/api"``.

    ``agent_router`` is a router from :func:`create_agent_router` built on the same
    ``store`` and ``directory``; only :data:`DELEGATED_ROUTES` are taken from it."""
    router = APIRouter(route_class=HarnessErrorRoute)
    owners = Ownership(store, temporal)

    def user_id(request: Request) -> str:
        return current_user(request).user_id

    @router.get("/agents")
    async def agents(uid: str = Depends(user_id)):
        return JSONResponse(
            {
                "agents": [
                    {
                        "key": CODING_AGENT_KEY,
                        "workflow_type": AGENT_WORKFLOW_TYPE,
                        "task_queue": task_queue,
                        "label": CODING_AGENT_LABEL,
                        "description": CODING_AGENT_DESCRIPTION,
                        "start": {"init_data": _INIT_DATA},
                        "retired": False,
                        "handlers": None,
                        "init_data": _INIT_DATA,
                        "worker": await _worker_readiness(temporal, task_queue),
                    }
                ]
            },
            headers=NO_STORE,
        )

    @router.get("/sessions")
    async def list_sessions(uid: str = Depends(user_id)):
        # Newest first, matching Agent Kit 0.17's SessionPage contract.
        records = sorted(await directory.list(uid), key=lambda r: float(r.get("created_at") or 0), reverse=True)
        # One Redis round trip for every session's closed flag (not one pipeline each).
        flags = await closed_flags(store, [r["session_id"] for r in records])
        workflows_url = _temporal_workflows_url()
        sessions = [
            _console_session(record, closed=closed or bool(record.get("closed")), workflows_url=workflows_url)
            for record, closed in zip(records, flags)
        ]
        return JSONResponse({"sessions": sessions, "next_page_token": None}, headers=NO_STORE)

    @router.get("/sessions/{session_id}")
    async def get_session(session_id: str, uid: str = Depends(user_id)):
        root = await owners.root_if_owned(session_id, uid)
        if root is None:
            raise not_found()
        workflows_url = _temporal_workflows_url()
        if root == session_id:
            record = await directory.get(uid, session_id)
            if record is not None:
                closed = bool(record.get("closed")) or (await closed_flags(store, [session_id]))[0]
                return JSONResponse(
                    _console_session(record, closed=closed, workflows_url=workflows_url),
                    headers=NO_STORE,
                )
        try:
            desc = await (await temporal()).get_workflow_handle(session_id).describe()
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                raise not_found() from None
            raise
        status = getattr(desc, "status", None) or WorkflowExecutionStatus.RUNNING
        closed = status != WorkflowExecutionStatus.RUNNING
        start_time = getattr(desc, "start_time", None)
        payload: dict[str, Any] = {
            "workflow_id": session_id,
            "agent_workflow_type": getattr(desc, "workflow_type", AGENT_WORKFLOW_TYPE) or AGENT_WORKFLOW_TYPE,
            "label": CODING_AGENT_LABEL if root == session_id else getattr(desc, "workflow_type", "Subagent"),
            "created_at": start_time.timestamp() if start_time is not None else 0.0,
            "execution_status": status.name,
            "closed": closed,
            "title": None,
        }
        if workflows_url is not None:
            payload["temporal_workflows_url"] = workflows_url
        return JSONResponse(payload, headers=NO_STORE)

    @router.post("/sessions")
    async def create_session(uid: str = Depends(user_id)):
        raise HarnessError(
            403, "forbidden", "Start coding sessions from the app; the console opens sessions you already have."
        )

    @router.get("/eval-suites")
    async def list_eval_suites(uid: str = Depends(user_id)):
        return JSONResponse({"eval_suites": []}, headers=NO_STORE)

    @router.get("/evals")
    async def list_evals(uid: str = Depends(user_id)):
        return JSONResponse({"evals": [], "next_page_token": None}, headers=NO_STORE)

    @router.get("/experiments")
    async def list_experiments(uid: str = Depends(user_id)):
        return JSONResponse({"experiments": [], "next_page_token": None}, headers=NO_STORE)

    @router.post("/files/view")
    async def view_file(uid: str = Depends(user_id)):
        # The body names a mount source (store config and task queue). It is never used:
        # there is no Code Mode VFS until P4, so no file belongs to any session yet.
        raise not_found("No such file.")

    @router.post("/files/okf-graph")
    async def okf_graph(uid: str = Depends(user_id)):
        raise not_found("No such file.")

    for route in agent_router.routes:
        if isinstance(route, APIRoute) and any((m, route.path) in DELEGATED_ROUTES for m in route.methods):
            router.routes.append(route)

    @router.api_route(
        "/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False
    )
    async def unknown(path: str):
        # Everything the console API doesn't serve (the packaged app's ``chat`` included),
        # rather than falling through to the static mount.
        raise HarnessError(404, "not_found", "Not found.")

    return router


async def _worker_readiness(temporal: Callable[[], Awaitable[Any]], task_queue: str) -> dict[str, Any]:
    """The agent picker's readiness chip, from DescribeTaskQueue (no Query, no worker)."""
    from dataclasses import asdict

    from temporal_agent_kit.web.task_queue_status import describe_task_queue_workers

    try:
        workers = await describe_task_queue_workers(await temporal(), [task_queue])
        return asdict(workers.for_task_queue(task_queue))
    except Exception as exc:  # noqa: BLE001 - never fail the agent list over readiness
        return {"status": "unknown", "task_queue": task_queue, "poller_count": 0, "last_seen": None, "error": type(exc).__name__}


def mount_console_routes(app: FastAPI, console_api: APIRouter, dist: Path) -> None:
    """The console API at ``/console/api`` and the static console at ``/console/``. The
    static mount goes last so it can't shadow the API."""
    app.include_router(console_api, prefix=CONSOLE_API_PREFIX)
    index_html = (dist / "index.html").read_text()

    @app.get(CONSOLE_PATH, include_in_schema=False)
    async def console_redirect(request: Request):
        query = f"?{request.url.query}" if request.url.query else ""
        # Relative, so it also works behind a path prefix.
        return RedirectResponse(f"console/{query}")

    @app.get(f"{CONSOLE_PATH}/", include_in_schema=False)
    async def console_page():
        return HTMLResponse(index_html, headers={"Cache-Control": "no-cache"})

    app.mount(CONSOLE_PATH, StaticFiles(directory=dist), name="console")


def mount_console(app: FastAPI, agent_api: AgentApi, *, app_store: Callable[[], Any] | None = None) -> bool:
    """Mount the console on the real app when :func:`console_enabled`. Returns whether it
    was mounted."""
    if not console_enabled():
        return False
    dist = console_dist()
    if dist is None:
        log.warning("the Agent Kit console is on but its assets aren't installed; /console is off")
        return False
    console_api = create_console_router(
        agent_router=agent_api.router(app_store=app_store),
        store=agent_api.store,
        directory=agent_api.directory,
        temporal=agent_api.temporal,
        current_user=agent_api.current_user,
        task_queue=agent_api.task_queue,
    )
    mount_console_routes(app, console_api, dist)
    return True
