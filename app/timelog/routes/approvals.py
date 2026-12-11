import datetime as dt
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import calc, workflow
from ..access import can_view_team, require_view_sheet, subordinate_ids
from ..config import get_settings
from ..db import get_db
from ..export import late_claims_pending, payroll_sheets, scope_users, work_month_sheets
from ..models import KIND_ONCALL, KIND_OVERTIME, SUBMITTED, Sheet, Signature, User
from ..security import current_user, flash, verify_csrf
from ..web import redirect, render
from .common import check_month, conflicts_for_viewer, sheet_url
from .notifications import notify_decided

router = APIRouter()


def sheet_summary(sheet: Sheet) -> str:
    if sheet.kind == KIND_ONCALL:
        amount = workflow.oncall_total(sheet)
        return f"{len(sheet.oncall_days)} day(s) - {amount:,.2f}"
    t = calc.overtime_totals(sheet.overtime_entries)
    text = f"{t.total_hours:.2f} h" + (f" ({t.paid_hours:.2f} paid, {t.til_hours:.2f} TIL)" if t.til_hours else "")
    return text + (f" - supplementary #{sheet.seq}" if sheet.seq > 1 else "")


def team_status(db: Session, me: User, year: int, month: int) -> dict:
    """Who declared what in a work month, and the late claims of that payroll month."""
    users = scope_users(db, me) if can_view_team(db, me) else []
    by_id = {u.id: u for u in users}
    current = work_month_sheets(db, users, year, month)
    rows = []
    for u in users:
        oc = (current.get((u.id, KIND_ONCALL)) or [None])[-1]
        overtime = current.get((u.id, KIND_OVERTIME), [])
        rows.append({"user": u, "oncall": oc, "overtime": overtime, "direct": u.manager_id == me.id,
                     "oc_days": len(oc.oncall_days) if oc else 0,
                     "hours": calc.overtime_totals([e for s in overtime for e in s.overtime_entries]).total_hours if overtime else None})
    late = [s for s in payroll_sheets(db, users, year, month) if s.is_late] + late_claims_pending(db, users, year, month)
    return {"year": year, "month": month, "team_rows": rows,
            "late": [{"sheet": s, "user": by_id[s.user_id], "url": sheet_url(s, me)} for s in late]}


@router.get("/approvals")
def approvals(request: Request, year: Optional[int] = None, month: Optional[int] = None,
              me: User = Depends(current_user), db: Session = Depends(get_db)):
    today = dt.date.today()
    year, month = year or today.year, month or today.month
    check_month(year, month)
    q = select(Sheet).join(User, Sheet.user_id == User.id).where(Sheet.status == SUBMITTED, Sheet.user_id != me.id)
    if not me.is_admin:
        q = q.where(User.id.in_(subordinate_ids(db, me)))   # direct reports and everyone below them (skip-level approval)
    pending = list(db.scalars(q.order_by(Sheet.submitted_at)))
    recent = list(db.scalars(
        select(Sheet).where(Sheet.decided_by_id == me.id).order_by(Sheet.decided_at.desc()).limit(20)))
    conflicts = {s.id: conflicts_for_viewer(db, me, s) for s in pending if s.kind == KIND_ONCALL}
    return render(request, "approvals.html", {
        **team_status(db, me, year, month),
        "conflicts": {sid: c for sid, c in conflicts.items() if c},
        "pending": [(s, sheet_summary(s), sheet_url(s, me)) for s in pending],
        "recent": [(s, sheet_summary(s), sheet_url(s, me)) for s in recent],
    })


@router.get("/sheets/{sheet_id}")
def open_sheet(sheet_id: int, me: User = Depends(current_user), db: Session = Depends(get_db)):
    return redirect(sheet_url(require_view_sheet(db, me, sheet_id), me))


@router.post("/sheets/{sheet_id}/decide", dependencies=[Depends(verify_csrf)])
def decide(request: Request, sheet_id: int, background: BackgroundTasks, action: str = Form(...),
           comment: str = Form(""), me: User = Depends(current_user), db: Session = Depends(get_db)):
    sheet = require_view_sheet(db, me, sheet_id)
    try:
        workflow.decide(db, get_settings(), sheet, me, approve=(action == "approve"), comment=comment)
        db.commit()
    except workflow.WorkflowError as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return redirect(sheet_url(sheet, me))
    flash(request, f"Sheet of {sheet.user.full_name} {sheet.status}.", "success")
    notify_decided(background, sheet)
    return redirect("/approvals")


@router.post("/sheets/{sheet_id}/reopen", dependencies=[Depends(verify_csrf)])
def reopen(request: Request, sheet_id: int, reason: str = Form(""),
           me: User = Depends(current_user), db: Session = Depends(get_db)):
    sheet = require_view_sheet(db, me, sheet_id)
    try:
        workflow.reopen(db, sheet, me, reason)
        db.commit()
        flash(request, "Sheet reopened as draft.", "success")
    except workflow.WorkflowError as exc:
        db.rollback()
        flash(request, str(exc), "error")
    return redirect(sheet_url(sheet, me))


def _own_sheet(db: Session, me: User, sheet_id: int) -> Sheet:
    sheet = require_view_sheet(db, me, sheet_id)
    if sheet.user_id != me.id:
        raise workflow.WorkflowError("Only the owner can do this.")
    return sheet


@router.post("/sheets/{sheet_id}/withdraw", dependencies=[Depends(verify_csrf)])
def withdraw(request: Request, sheet_id: int, me: User = Depends(current_user), db: Session = Depends(get_db)):
    sheet = require_view_sheet(db, me, sheet_id)
    try:
        workflow.withdraw(db, _own_sheet(db, me, sheet_id), me)
        db.commit()
        flash(request, "Submission withdrawn - the sheet is a draft again.", "success")
    except workflow.WorkflowError as exc:
        db.rollback()
        flash(request, str(exc), "error")
    return redirect(sheet_url(sheet, me))


@router.get("/signatures/{signature_id}.png")
def signature_image(signature_id: int, me: User = Depends(current_user), db: Session = Depends(get_db)):
    """Signature image - same visibility as the signed sheet (owner, managers above, admins)."""
    sig = db.get(Signature, signature_id)
    if sig is None:
        raise HTTPException(status_code=404, detail="Not found")
    require_view_sheet(db, me, sig.sheet_id)
    return Response(sig.image_png, media_type="image/png", headers={"Cache-Control": "private, no-store"})
