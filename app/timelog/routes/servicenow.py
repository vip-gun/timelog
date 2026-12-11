"""Admin > ServiceNow data: import change exports as datasets, edit and delete them. Reporting reads all of them."""
from typing import List

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import ooh_report as ooh
from .. import reporting as rep
from ..app_settings import set_setting
from ..db import get_db
from ..models import SETTING_SN_BIZ_END, SETTING_SN_BIZ_START, OohDataset, OohIntervention, User
from ..security import admin_user, flash, verify_csrf
from ..web import redirect, render
from ..workflow import audit

BASE = "/admin/servicenow"
router = APIRouter(prefix=BASE, dependencies=[Depends(admin_user)])
PAGE_SIZE = 100
MAX_NAME = 128
MAX_FILES = 40


def _dataset(db: Session, ds_id: int) -> OohDataset:
    ds = db.get(OohDataset, ds_id)
    if ds is None:
        raise HTTPException(status_code=404, detail="Not found")
    return ds


@router.get("")
def page(request: Request, db: Session = Depends(get_db)):
    rows = db.execute(
        select(OohDataset, func.count(OohIntervention.id), func.count(func.distinct(OohIntervention.person)),
               func.min(OohIntervention.start), func.max(OohIntervention.end))
        .outerjoin(OohIntervention, OohIntervention.dataset_id == OohDataset.id)
        .group_by(OohDataset.id).order_by(OohDataset.created_at.desc(), OohDataset.id.desc()))
    start, end = rep.business_hours(db)
    return render(request, "admin/servicenow.html", {
        "datasets": [{"ds": d, "rows": n, "people": p, "first": a, "last": b} for d, n, p, a, b in rows],
        "unmatched": rep.unmatched_names(db), "biz_start": start, "biz_end": end})


@router.post("", dependencies=[Depends(verify_csrf)])
async def upload(request: Request, files: List[UploadFile] = File(...), name: str = Form(""),
                 me: User = Depends(admin_user), db: Session = Depends(get_db)):
    if len(files) > MAX_FILES:
        flash(request, f"Upload at most {MAX_FILES} files at a time.", "error")
        return redirect(BASE)
    for file in files:
        filename = file.filename or "export"
        try:
            parsed = ooh.parse_file(await file.read(ooh.max_bytes() + 1), filename)
        except ooh.OohError as exc:
            flash(request, f"{filename}: {exc}", "error")
            continue
        if not parsed.items:
            flash(request, f"{filename}: no usable row ({parsed.skipped[0].reason.lower()}).", "error")
            continue
        # identical rows within the file are stored once; a file that adds nothing is not stored at all
        unique = {}
        for i in parsed.items:
            unique[rep.row_key(i.person[:128], i.start, i.end, i.number)] = i
        repeated = len(parsed.items) - len(unique)
        stored = {rep.row_key(r.person, r.start, r.end, r.number): (r.description, r.details)
                  for r in db.scalars(select(OohIntervention))}
        known = sum(1 for k in unique if k in stored)
        if all(stored.get(k) == (i.description, i.details) for k, i in unique.items()):
            flash(request, f"{filename}: not imported, every row is already stored.", "info")
            continue
        label = ((name.strip() if len(files) == 1 else "") or filename.rsplit(".", 1)[0])[:MAX_NAME]
        ds = OohDataset(name=label, source_filename=filename[:256], created_by_id=me.id)
        ds.interventions = [OohIntervention(number=i.number, person=i.person[:128], description=i.description,
                                            details=i.details, start=i.start, end=i.end) for i in unique.values()]
        db.add(ds)
        db.flush()
        audit(db, me, "ooh_save", "ooh_dataset", ds.id, name=label, rows=len(unique), file=filename)
        db.commit()
        message = f"Imported '{label}': {len(unique)} row(s)."
        if repeated:
            message += f" {repeated} duplicate row(s) in the file ignored."
        if known:
            message += f" {known} row(s) were already stored: they are counted once."
        if parsed.skipped:
            shown = "; ".join(f"row {s.row}: {s.reason.lower()}" for s in parsed.skipped[:5])
            message += f" {len(parsed.skipped)} row(s) skipped ({shown}{'…' if len(parsed.skipped) > 5 else ''})."
        flash(request, message, "success")
    return redirect(BASE)


@router.post("/hours", dependencies=[Depends(verify_csrf)])
def hours(request: Request, biz_start: int = Form(9), biz_end: int = Form(18), me: User = Depends(admin_user),
          db: Session = Depends(get_db)):
    if not 0 <= biz_start < biz_end <= 24:
        flash(request, "Business hours must satisfy 0 <= start < end <= 24.", "error")
        return redirect(BASE)
    set_setting(db, SETTING_SN_BIZ_START, str(biz_start))
    set_setting(db, SETTING_SN_BIZ_END, str(biz_end))
    audit(db, me, "settings_update", "settings", None, servicenow_biz_start=biz_start, servicenow_biz_end=biz_end)
    db.commit()
    flash(request, "Business hours saved.", "success")
    return redirect(BASE)


# ------------------------------------------------------------------ one dataset: rename, edit rows, delete
@router.get("/datasets/{ds_id}")
def dataset(request: Request, ds_id: int, page: int = 1, person: str = "", db: Session = Depends(get_db)):
    ds = _dataset(db, ds_id)
    q = select(OohIntervention).where(OohIntervention.dataset_id == ds.id)
    if person:
        q = q.where(OohIntervention.person == person)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(page, 1), pages)
    rows = list(db.scalars(q.order_by(OohIntervention.start, OohIntervention.id).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)))
    people = list(db.scalars(select(OohIntervention.person).where(OohIntervention.dataset_id == ds.id)
                             .distinct().order_by(OohIntervention.person)))
    return render(request, "admin/servicenow_dataset.html", {"ds": ds, "rows": rows, "page": page, "pages": pages,
                                                             "total": total, "person": person, "people": people})


def _back(ds_id: int):
    return redirect(f"{BASE}/datasets/{ds_id}")


@router.post("/datasets/{ds_id}/rename", dependencies=[Depends(verify_csrf)])
def rename(request: Request, ds_id: int, name: str = Form(""), me: User = Depends(admin_user),
           db: Session = Depends(get_db)):
    ds = _dataset(db, ds_id)
    name = name.strip()[:MAX_NAME]
    if not name:
        flash(request, "The name cannot be empty.", "error")
    else:
        audit(db, me, "ooh_rename", "ooh_dataset", ds.id, old=ds.name, new=name)
        ds.name = name
        db.commit()
        flash(request, "Dataset renamed.", "success")
    return _back(ds_id)


def _parse_row(person: str, description: str, start: str, end: str, number: str = ""):
    person, description, number = person.strip(), description.strip(), number.strip()[:64]
    if not person or len(person) > 128:
        raise ValueError("Person is required (max 128 characters).")
    s, e = ooh._as_datetime(start.replace("T", " ")), ooh._as_datetime(end.replace("T", " "))
    if s is None or e is None:
        raise ValueError("Start and end must look like YYYY-MM-DD hh:mm:ss.")
    if e <= s:
        raise ValueError("The end must be after the start.")
    return person, description[:200], s, e, number


@router.post("/datasets/{ds_id}/rows", dependencies=[Depends(verify_csrf)])
def add_row(request: Request, ds_id: int, person: str = Form(""), description: str = Form(""), start: str = Form(""),
            end: str = Form(""), number: str = Form(""), me: User = Depends(admin_user), db: Session = Depends(get_db)):
    ds = _dataset(db, ds_id)
    try:
        p, d, s, e, n = _parse_row(person, description, start, end, number)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _back(ds_id)
    row = OohIntervention(dataset_id=ds.id, number=n, person=p, description=d, start=s, end=e)
    db.add(row)
    db.flush()
    audit(db, me, "ooh_row_add", "ooh_dataset", ds.id, row=row.id, person=p)
    db.commit()
    flash(request, "Change added.", "success")
    return _back(ds_id)


@router.post("/datasets/{ds_id}/rows/{row_id}", dependencies=[Depends(verify_csrf)])
def update_row(request: Request, ds_id: int, row_id: int, person: str = Form(""), description: str = Form(""),
               start: str = Form(""), end: str = Form(""), number: str = Form(""), me: User = Depends(admin_user),
               db: Session = Depends(get_db)):
    ds = _dataset(db, ds_id)
    row = db.get(OohIntervention, row_id)
    if row is None or row.dataset_id != ds.id:
        raise HTTPException(status_code=404, detail="Not found")
    try:
        row.person, row.description, row.start, row.end, row.number = _parse_row(person, description, start, end, number)
    except ValueError as exc:
        db.rollback()
        flash(request, f"Row {row_id}: {exc}", "error")
        return _back(ds_id)
    audit(db, me, "ooh_row_update", "ooh_dataset", ds.id, row=row.id)
    db.commit()
    flash(request, f"Row {row_id} saved.", "success")
    return _back(ds_id)


@router.post("/datasets/{ds_id}/rows/{row_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_row(request: Request, ds_id: int, row_id: int, me: User = Depends(admin_user), db: Session = Depends(get_db)):
    ds = _dataset(db, ds_id)
    row = db.get(OohIntervention, row_id)
    if row is None or row.dataset_id != ds.id:
        raise HTTPException(status_code=404, detail="Not found")
    audit(db, me, "ooh_row_delete", "ooh_dataset", ds.id, row=row.id, person=row.person)
    db.delete(row)
    db.commit()
    flash(request, "Change deleted.", "success")
    return _back(ds_id)


@router.post("/datasets/{ds_id}/delete", dependencies=[Depends(verify_csrf)])
def delete_dataset(request: Request, ds_id: int, confirm: str = Form(""), me: User = Depends(admin_user),
                   db: Session = Depends(get_db)):
    ds = _dataset(db, ds_id)
    if confirm != "DELETE":
        flash(request, "Type DELETE to confirm.", "error")
        return _back(ds_id)
    name = ds.name
    audit(db, me, "ooh_delete", "ooh_dataset", ds.id, name=name, rows=len(ds.interventions))
    db.delete(ds)
    db.commit()
    flash(request, f"Dataset '{name}' deleted.", "success")
    return redirect(BASE)
