# Copyright 2025 Ralph Lemke
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""v3 Approvals: the inbox for fw.human.Approve steps.

Anyone can see what is waiting. Deciding needs the ``approve`` right, and the
decider is always the acting dashboard user, never a value in the request.
"""

from __future__ import annotations

import json
import time

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ...dependencies import get_current_user, get_store

router = APIRouter(prefix="/v3")

_COLLAPSE_AT = 2000  # characters of payload JSON shown open


def _can_decide(user) -> bool:
    from facetwork.runtime.entities.user import RIGHT_APPROVE

    return bool(user is not None and getattr(user, "email", "") and user.has_right(RIGHT_APPROVE))


def _ago(ms: int) -> str:
    h = (time.time() * 1000 - ms) / 3_600_000
    if h < 1:
        return f"{max(int(h * 60), 0)} min"
    return f"{h:.1f} h" if h < 48 else f"{h / 24:.1f} d"


def _when(ms: int | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000)) if ms else ""


def _view(a) -> dict:
    payload = "" if a.payload is None else json.dumps(a.payload, indent=2, default=str)
    d = a.decision or {}
    outcome = ""
    if d:
        outcome = (
            "failed (timeout)"
            if d.get("fail")
            else ("approved" if d.get("approved") else "rejected")
        )
    return {
        "id": a.task_id,
        "subject": a.subject or "(no subject)",
        "workflow": a.workflow_name or a.workflow_id[:12],
        "runner_id": a.runner_id,
        "submitted_by": a.submitted_by,
        "waited": _ago(a.created),
        "old": a.pending and a.age_hours() >= 24,
        "created": _when(a.created),
        "deadline": _when(a.deadline),
        "on_timeout": a.on_timeout,
        "approvers": a.approvers,
        "payload": payload,
        "payload_long": len(payload) > _COLLAPSE_AT,
        "pending": a.pending,
        "decision": d,
        "decided_at": _when(d.get("decided_at")) if d else "",
        "outcome": outcome,
    }


@router.get("/approvals")
def approvals_v3(
    request: Request,
    tab: str = "pending",
    store=Depends(get_store),
    current_user=Depends(get_current_user),
):
    from facetwork.runtime import approvals

    pending = approvals.list_pending(store)
    decided = approvals.list_decided(store) if tab == "decided" else []
    return request.app.state.templates.TemplateResponse(
        request,
        "v3/approvals/list.html",
        {
            "tab": "decided" if tab == "decided" else "pending",
            "pending": [_view(a) for a in pending],
            "decided": [_view(a) for a in decided],
            "can_decide": _can_decide(current_user),
            "active_nav": "approvals",
        },
    )


@router.get("/approvals/{task_id}")
def approval_detail_v3(
    request: Request,
    task_id: str,
    msg: str = "",
    store=Depends(get_store),
    current_user=Depends(get_current_user),
):
    from facetwork.runtime import approvals

    try:
        a = approvals.get(store, task_id)
    except approvals.NotFound:
        return RedirectResponse(url="/v3/approvals", status_code=303)
    allowed_here = approvals.may_decide(
        a.approvers, getattr(current_user, "email", ""), getattr(current_user, "teams", []) or []
    )
    return request.app.state.templates.TemplateResponse(
        request,
        "v3/approvals/detail.html",
        {
            "a": _view(a),
            "can_decide": _can_decide(current_user) and allowed_here,
            "has_right": _can_decide(current_user),
            "allowed_here": allowed_here,
            "me": getattr(current_user, "email", ""),
            "msg": msg,
            "active_nav": "approvals",
        },
    )


@router.post("/approvals/{task_id}/decide")
def approval_decide_v3(
    task_id: str,
    decision: str = Form(...),
    comment: str = Form(""),
    store=Depends(get_store),
    current_user=Depends(get_current_user),
):
    from urllib.parse import quote

    from facetwork.runtime import approvals

    back = f"/v3/approvals/{task_id}"
    if not _can_decide(current_user):
        return RedirectResponse(
            url=f"{back}?msg={quote('You need the approve right to decide (Users page).')}",
            status_code=303,
        )
    if decision not in ("approve", "reject"):
        return RedirectResponse(url=f"{back}?msg={quote('Unknown decision.')}", status_code=303)
    try:
        approvals.decide(
            store,
            task_id,
            approved=decision == "approve",
            decided_by=current_user.email,  # the session, never the form
            comment=comment.strip(),
            source="dashboard",
            teams=getattr(current_user, "teams", []) or [],
        )
        msg = "Approved." if decision == "approve" else "Rejected."
    except approvals.AlreadyDecided as exc:
        msg = f"Not recorded: {exc}."
    except approvals.ApprovalError as exc:
        msg = f"Not recorded: {exc}"
    return RedirectResponse(url=f"{back}?msg={quote(msg)}", status_code=303)
