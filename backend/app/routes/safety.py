"""Safety: report, block, SOS, live location, emergency contact, disputes,
device tokens, availability (weekly + available now)."""
import json
import re
import secrets
from datetime import datetime, timedelta
from typing import Optional, Dict, List

from fastapi import APIRouter, Request, Depends, HTTPException
from pydantic import BaseModel, Field

from routes.profile import get_current_user
from routes.notifications import create_notification

router = APIRouter()

REPORT_REASONS = {"harassment", "fake_profile", "unsafe", "no_show", "scam", "inappropriate", "other"}


# ---------- helpers ----------
async def is_blocked(db, a: str, b: str) -> bool:
    """True if either user blocked the other."""
    row = await db.prepare(
        """SELECT 1 AS x FROM user_blocks
           WHERE (blocker_id = ? AND blocked_id = ?) OR (blocker_id = ? AND blocked_id = ?)
           LIMIT 1"""
    ).bind(a, b, b, a).first()
    return bool(row)


async def _booking_for(db, booking_id: str, user_id: str) -> dict:
    row = await db.prepare("SELECT * FROM bookings WHERE id = ?").bind(booking_id).first()
    if not row:
        raise HTTPException(404, "Booking not found")
    b = dict(row)
    if user_id not in (b["customer_id"], b["rent_person_id"]):
        raise HTTPException(403, "Not allowed")
    return b


def _other(b: dict, user_id: str) -> str:
    return b["rent_person_id"] if user_id == b["customer_id"] else b["customer_id"]


# ---------- block ----------
class BlockBody(BaseModel):
    user_id: str


@router.post("/blocks")
async def block_user(data: BlockBody, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    if data.user_id == me["id"]:
        raise HTTPException(400, "You cannot block yourself")
    await db.prepare(
        "INSERT OR IGNORE INTO user_blocks (blocker_id, blocked_id) VALUES (?, ?)"
    ).bind(me["id"], data.user_id).run()
    return {"blocked": True, "user_id": data.user_id}


@router.delete("/blocks/{user_id}")
async def unblock_user(user_id: str, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    await db.prepare(
        "DELETE FROM user_blocks WHERE blocker_id = ? AND blocked_id = ?"
    ).bind(me["id"], user_id).run()
    return {"blocked": False, "user_id": user_id}


@router.get("/blocks")
async def my_blocks(request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    rows = await db.prepare(
        """SELECT u.id, u.full_name, u.image FROM user_blocks b
           LEFT JOIN users u ON u.id = b.blocked_id WHERE b.blocker_id = ?"""
    ).bind(me["id"]).all()
    items = rows.results if hasattr(rows, "results") else rows
    return {"blocks": [dict(r) for r in items]}


# ---------- report ----------
class ReportBody(BaseModel):
    user_id: str
    booking_id: Optional[str] = None
    reason: str
    details: Optional[str] = Field(None, max_length=1000)


@router.post("/reports", status_code=201)
async def report_user(data: ReportBody, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    if data.user_id == me["id"]:
        raise HTTPException(400, "You cannot report yourself")
    reason = data.reason.strip().lower()
    if reason not in REPORT_REASONS:
        reason = "other"
    rid = secrets.token_hex(8)
    await db.prepare(
        """INSERT INTO user_reports (id, reporter_id, reported_id, booking_id, reason, details)
           VALUES (?, ?, ?, ?, ?, ?)"""
    ).bind(rid, me["id"], data.user_id, data.booking_id, reason, data.details).run()
    return {"id": rid, "message": "Report received. Our team will review it."}


# ---------- emergency contact ----------
class EmergencyBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    phone: str = Field(..., min_length=10, max_length=15)


@router.put("/me/emergency-contact")
async def set_emergency_contact(data: EmergencyBody, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    phone = re.sub(r"[^\d+]", "", data.phone)
    if len(re.sub(r"\D", "", phone)) < 10:
        raise HTTPException(400, "Enter a valid phone number")
    await db.prepare(
        "UPDATE users SET emergency_contact_name = ?, emergency_contact_phone = ? WHERE id = ?"
    ).bind(data.name.strip(), phone, me["id"]).run()
    return {"name": data.name.strip(), "phone": phone}


@router.get("/me/emergency-contact")
async def get_emergency_contact(request: Request, me: dict = Depends(get_current_user)):
    return {
        "name": me.get("emergency_contact_name") or "",
        "phone": me.get("emergency_contact_phone") or "",
    }


# ---------- SOS + live location (only for an approved booking) ----------
class LocBody(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


@router.post("/bookings/{booking_id}/sos")
async def booking_sos(booking_id: str, data: LocBody, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    b = await _booking_for(db, booking_id, me["id"])
    if b.get("status") not in ("approved", "completed"):
        raise HTTPException(400, "SOS is available during an approved booking")
    eid = secrets.token_hex(8)
    await db.prepare(
        "INSERT INTO sos_events (id, booking_id, user_id, lat, lng) VALUES (?, ?, ?, ?, ?)"
    ).bind(eid, booking_id, me["id"], data.lat, data.lng).run()
    try:
        await create_notification(
            db, user_id=_other(b, me["id"]), title="Safety alert",
            body="The other person pressed SOS during your booking.",
            type="safety", data={"booking_id": booking_id},
        )
    except Exception:
        pass
    return {
        "id": eid,
        "message": "SOS recorded.",
        "emergency_contact": {
            "name": me.get("emergency_contact_name") or "",
            "phone": me.get("emergency_contact_phone") or "",
        },
        "map_link": f"https://maps.google.com/?q={data.lat},{data.lng}",
    }


@router.post("/bookings/{booking_id}/location")
async def share_location(booking_id: str, data: LocBody, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    b = await _booking_for(db, booking_id, me["id"])
    if b.get("status") != "approved":
        raise HTTPException(400, "Location sharing works only for an approved booking")
    await db.prepare(
        """INSERT INTO booking_locations (booking_id, user_id, lat, lng, updated_at)
           VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
           ON CONFLICT(booking_id, user_id)
           DO UPDATE SET lat = excluded.lat, lng = excluded.lng, updated_at = CURRENT_TIMESTAMP"""
    ).bind(booking_id, me["id"], data.lat, data.lng).run()
    return {"ok": True}


@router.get("/bookings/{booking_id}/location")
async def other_location(booking_id: str, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    b = await _booking_for(db, booking_id, me["id"])
    if b.get("status") != "approved":
        return {"location": None}
    row = await db.prepare(
        "SELECT lat, lng, updated_at FROM booking_locations WHERE booking_id = ? AND user_id = ?"
    ).bind(booking_id, _other(b, me["id"])).first()
    return {"location": dict(row) if row else None}


# ---------- no-show + dispute (money stays held until reviewed) ----------
class DisputeBody(BaseModel):
    reason: str = Field(..., min_length=3, max_length=1000)


async def _open_dispute(db, b: dict, me_id: str, reason: str, kind: str):
    if b.get("status") not in ("approved", "pending"):
        raise HTTPException(400, "This booking cannot be disputed now")
    if (b.get("dispute_status") or "") == "open":
        raise HTTPException(400, "A dispute is already open for this booking")
    await db.prepare(
        "UPDATE bookings SET dispute_status = 'open', dispute_reason = ?, dispute_by = ? WHERE id = ?"
    ).bind(f"[{kind}] {reason}", me_id, b["id"]).run()
    try:
        await create_notification(
            db, user_id=_other(b, me_id), title="Booking under review",
            body="A problem was reported for this booking. Payment stays on hold while we review.",
            type="booking", data={"booking_id": b["id"]},
        )
    except Exception:
        pass


@router.post("/bookings/{booking_id}/dispute")
async def dispute_booking(booking_id: str, data: DisputeBody, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    b = await _booking_for(db, booking_id, me["id"])
    await _open_dispute(db, b, me["id"], data.reason.strip(), "dispute")
    return {"id": booking_id, "dispute_status": "open"}


@router.post("/bookings/{booking_id}/no-show")
async def report_no_show(booking_id: str, request: Request, me: dict = Depends(get_current_user)):
    """Allowed only after the booking start time."""
    db = request.scope["env"].DB
    b = await _booking_for(db, booking_id, me["id"])
    try:
        start = datetime.strptime(f"{b['booking_date']} {b['start_time']}", "%Y-%m-%d %H:%M")
        now_ist = datetime.utcnow() + timedelta(hours=5, minutes=30)
    except Exception:
        raise HTTPException(400, "Booking time is invalid")
    if now_ist < start + timedelta(minutes=15):
        raise HTTPException(400, "You can report a no-show 15 minutes after the start time")
    await _open_dispute(db, b, me["id"], "The other person did not show up", "no_show")
    return {"id": booking_id, "dispute_status": "open"}


# ---------- device tokens (push) ----------
class DeviceBody(BaseModel):
    token: str = Field(..., min_length=20, max_length=4096)
    platform: Optional[str] = None


@router.post("/devices")
async def register_device(data: DeviceBody, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    await db.prepare(
        """INSERT INTO device_tokens (token, user_id, platform, updated_at)
           VALUES (?, ?, ?, CURRENT_TIMESTAMP)
           ON CONFLICT(token) DO UPDATE SET user_id = excluded.user_id,
             platform = excluded.platform, updated_at = CURRENT_TIMESTAMP"""
    ).bind(data.token, me["id"], data.platform).run()
    return {"ok": True}


@router.delete("/devices")
async def unregister_device(token: str, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    await db.prepare("DELETE FROM device_tokens WHERE token = ? AND user_id = ?").bind(token, me["id"]).run()
    return {"ok": True}


# ---------- availability ----------
_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_SLOT_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")


class WeeklyBody(BaseModel):
    days: Dict[str, List[str]]  # {"Mon": ["10:00-12:00"], ...}


@router.put("/me/weekly-availability")
async def set_weekly(data: WeeklyBody, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    clean: Dict[str, List[str]] = {}
    for d, slots in data.days.items():
        if d not in _DAYS:
            raise HTTPException(400, f"Unknown day: {d}")
        ok = []
        for s in slots[:5]:
            if not _SLOT_RE.match(s):
                raise HTTPException(400, f"Bad time slot: {s}")
            a, b = s.split("-")
            if a >= b:
                raise HTTPException(400, f"Slot must end after it starts: {s}")
            ok.append(s)
        if ok:
            clean[d] = ok
    await db.prepare("UPDATE users SET weekly_availability = ? WHERE id = ?").bind(json.dumps(clean), me["id"]).run()
    return {"days": clean}


@router.get("/me/weekly-availability")
async def get_weekly(request: Request, me: dict = Depends(get_current_user)):
    try:
        return {"days": json.loads(me.get("weekly_availability") or "{}")}
    except Exception:
        return {"days": {}}


class NowBody(BaseModel):
    minutes: int = Field(..., ge=0, le=240)  # 0 = turn off


@router.put("/me/available-now")
async def set_available_now(data: NowBody, request: Request, me: dict = Depends(get_current_user)):
    db = request.scope["env"].DB
    until = None
    if data.minutes > 0:
        until = (datetime.utcnow() + timedelta(minutes=data.minutes)).strftime("%Y-%m-%d %H:%M:%S")
    await db.prepare("UPDATE users SET available_now_until = ? WHERE id = ?").bind(until, me["id"]).run()
    return {"available_now_until": until}


@router.get("/people/{user_id}/availability")
async def person_availability(user_id: str, request: Request):
    db = request.scope["env"].DB
    row = await db.prepare(
        "SELECT weekly_availability, available_now_until FROM users WHERE id = ?"
    ).bind(user_id).first()
    if not row:
        raise HTTPException(404, "Not found")
    r = dict(row)
    try:
        days = json.loads(r.get("weekly_availability") or "{}")
    except Exception:
        days = {}
    until = r.get("available_now_until")
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    return {"days": days, "available_now": bool(until and until > now), "available_now_until": until}
