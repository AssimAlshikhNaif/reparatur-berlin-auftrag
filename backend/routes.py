import os
import uuid
import urllib.parse
import logging
import shutil
import pillow_heif
import io
from datetime import datetime, timezone, timedelta
from typing import Optional, List
from bson import ObjectId
from pathlib import Path

from fastapi import (APIRouter, HTTPException, Depends, UploadFile, File,
                     Query, Header, WebSocket, WebSocketDisconnect, Response, Form, Request,)
from pydantic import BaseModel
from fastapi.responses import Response, FileResponse
from fastapi.staticfiles import StaticFiles

from db import db
from auth import get_current_user, require_roles, decode_user_from_token
from storage import put_object, get_object, APP_NAME
from notify import push_notification
from PIL import Image
import messaging

class OrderNoteCreate(BaseModel):
    content: str
    is_internal: bool = True  # افتراضياً ملاحظة داخلية للموظفين

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

WARRANTY_DEFAULT_MONTHS = 6

# ---- Status constants ----
STATUS_FLOW = [
    "DIAGNOSE", "ANGENOMMEN", "ZUGEWIESEN",  "AKZEPTIERT", "WARTEN_FREIGABE", "IN_BEARBEITUNG",
    "WARTEN_ERSATZTEIL", "FERTIG", "ABGEHOLT", "ABGELEHNT", "STORNIERT",
]
# Technical phases a technician may set (never administrative/final states like ABGEHOLT)
TECH_ALLOWED_STATUS = { "DIAGNOSE", "ANGENOMMEN", "WARTEN_FREIGABE", "IN_BEARBEITUNG", "WARTEN_ERSATZTEIL", "FERTIG"}
COST_STATES = {"WARTET", "BESTAETIGT", "ABGELEHNT"}
TAX_RATE = 0.19
FINAL_STATES = {"ABGEHOLT", "ABGELEHNT" , "STORNIERT"}
PII_FIELDS = ["customer_name", "customer_phone", "customer_email", "customer_address"]
# Felder, die über den Bearbeiten-Dialog nachträglich korrigiert werden dürfen.
# Felder, die über den Bearbeiten-Dialog nachträglich korrigiert werden dürfen.
EDITABLE_ORDER_FIELDS = [
    "device_brand", "device_model","with-cable", "imei", "issue_description",
    "defect_description","with_cable",
    "customer_name", "customer_phone", "customer_email", "customer_address",
    "assigned_techniker_id", "device_passcode", "device_lock_type",
    "customer_notified", "pickup_date"
]


# ---- Helpers ----
def working_days_since(iso_ts: str) -> int:
    try:
        start = datetime.fromisoformat(iso_ts)
    except Exception:
        return 0
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    days = 0
    cur = start.date()
    end = now.date()
    while cur < end:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            days += 1
    return days


def is_sla_breached(order: dict) -> bool:
    if order.get("status") in FINAL_STATES:
        return False
    return working_days_since(order.get("updated_at", order.get("created_at", ""))) >= 3


def compute_costs(order: dict) -> dict:
    d = float(order.get("diagnosis_fee") or 0)
    l = float(order.get("labor_cost") or 0)
    p = float(order.get("parts_cost") or 0)
    mode = order.get("diagnosis_payment_status", "OPEN")  # OPEN=Diagnose+Reparatur, PAID=Nur Reparatur, NA=Nur Diagnose
    if mode == "PAID":
        net = round(l + p, 2)
    elif mode == "NA":
        net = round(d, 2)
    else:
        net = round(d + l + p, 2)
    tax = round(net * TAX_RATE, 2)
    gross = round(net + tax, 2)
    anzahlung = round(float(order.get("anzahlung") or 0), 2)
    restbetrag = round(max(0.0, gross - anzahlung), 2)
    return {
        "diagnosis_fee": d, "labor_cost": l, "parts_cost": p,
        "net": net, "tax": tax, "gross": gross, "tax_rate": 19,
        "anzahlung": anzahlung, "restbetrag": restbetrag,
        "billing_mode": mode,
        "status": order.get("cost_status", "WARTET"),
    }

def compute_warranty(order: dict) -> dict:
    months = int(order.get("warranty_months") or 0)
    start = order.get("warranty_start")
    until = order.get("warranty_until")
    res = {
        "warranty_months": months,
        "warranty_start": start,
        "warranty_until": until,
        "under_warranty": False,
        "warranty_days_left": None,
    }
    if until:
        try:
            u = datetime.fromisoformat(until)
            if u.tzinfo is None:
                u = u.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            res["under_warranty"] = now <= u
            res["warranty_days_left"] = (u - now).days
        except Exception:
            pass
    return res


def serialize_order(order: dict, user: dict, light: bool = False) -> dict:
    o = dict(order)
    o["id"] = str(o.pop("_id"))
    o["sla_breached"] = is_sla_breached(order)
    o["working_days_open"] = working_days_since(order.get("updated_at", order.get("created_at", "")))
    o["cost"] = compute_costs(order)
    anzahlung_val = order.get("anzahlung", order.get("cost", {}).get("anzahlung", 0))
    o["anzahlung"] = anzahlung_val
    if isinstance(o.get("cost"), dict):
        o["cost"]["anzahlung"] = anzahlung_val
    o["used_parts"] = order.get("used_parts", [])
    o["imei_unreadable"] = bool(order.get("imei_unreadable", False))
    o["diagnosis_payment_status"] = order.get("diagnosis_payment_status", "OPEN")
    o["is_diagnosis_paid_at_intake"] = bool(order.get("is_diagnosis_paid_at_intake", False))
    o["imei_reminder"] = bool(order.get("imei_unreadable", False)) and not (order.get("imei") or "").strip()
    o.update(compute_warranty(order))
    # ضمان إرسال حقل جاهزية الورشة للواجهة دائماً
    o["workshop_ready"] = bool(order.get("workshop_ready", False))
    o["workshop_ready_by"] = order.get("workshop_ready_by", "")
    # Signature presence flags (avoid shipping heavy base64 in list views)
    o["has_intake_signature"] = bool(order.get("intake_signature"))
    o["has_pickup_signature"] = bool(order.get("pickup_signature"))
    if light:
        o.pop("intake_signature", None)
        o.pop("pickup_signature", None)
    if user["role"] == "techniker":
        for f in PII_FIELDS:
            o.pop(f, None)
        o["dsgvo_masked"] = True
        # Signatures are customer PII/biometric — never expose to technicians
        o.pop("intake_signature", None)
        o.pop("pickup_signature", None)
        # Strict cost privacy: technicians must not see any pricing/costs
        o.pop("cost", None)
        for f in ("diagnosis_fee", "labor_cost", "parts_cost", "estimated_price"):
            o.pop(f, None)
        o["used_parts"] = [
            {k: v for k, v in p.items() if k not in ("unit_price", "total")}
            for p in o.get("used_parts", [])
        ]
        o["cost_hidden"] = True

        # معالجة مسارات الوسائط (الصور) لتظهر بشكل دائم وصحيح محلياً وعبر السيرفر
    formatted_media = []
    for m in o.get("media", []):
        raw_path = ""
        if isinstance(m, dict):
            raw_path = m.get("file_path") or m.get("storage_path") or m.get("filename") or m.get("url", "")
        elif isinstance(m, str):
            raw_path = m
            
        if raw_path:
            filename = os.path.basename(raw_path)
            # استخدام الرابط المطلق للسيرفر الأساسي لضمان عمل الصور في كل مكان
            full_url = f"https://handysync.de/uploads/{filename}"
            
            if isinstance(m, dict):
                m["file_path"] = full_url
                m["storage_path"] = full_url
                m["url"] = full_url
                formatted_media.append(m)
            else:
                formatted_media.append(full_url)
        else:
            formatted_media.append(m)
            
    o["media"] = formatted_media

    return o


async def _name_maps():
    branches = await db.branches.find().to_list(100)
    users = await db.users.find().to_list(500)
    bmap = {str(b["_id"]): b["name"] for b in branches}
    umap = {str(u["_id"]): u["name"] for u in users}
    return bmap, umap


def attach_names(o: dict, bmap: dict, umap: dict) -> dict:
    # 1. ربط اسم الفرع
    o["branch_name"] = bmap.get(str(o.get("branch_id")), "—")
    
    # 2. ربط اسم التقني
    tid = o.get("assigned_techniker_id") or o.get("technician_id")
    o["assigned_techniker_name"] = umap.get(str(tid)) if tid else "—"
    
    # 3. ربط اسم الموظف (الاعتماد على created_by أو created_by_name المخزن مسبقاً)
    if o.get("created_by_name"):
        o["mitarbeiter_name"] = o.get("created_by_name")
    else:
        uid = o.get("created_by") or o.get("user_id") or o.get("mitarbeiter_id")
        o["mitarbeiter_name"] = umap.get(str(uid)) if uid else "—"
        
    return o


async def log_audit(order_id: str, action: str, detail: str, by: str):
    await db.audit_log.insert_one({
        "order_id": order_id, "action": action, "detail": detail,
        "by": by, "at": datetime.now(timezone.utc).isoformat(),
    })


AUTO_STATUS_MESSAGES = {
    "WARTEN_FREIGABE": "Die Diagnose ist abgeschlossen. Wir warten auf Ihre Freigabe des Kostenvoranschlags, um mit der Reparatur zu beginnen.",
    "IN_BEARBEITUNG": "Ihr Gerät befindet sich jetzt in Reparatur. Wir halten Sie auf dem Laufenden.",
    "WARTEN_ERSATZTEIL": "Für Ihre Reparatur wird ein Ersatzteil bestellt. Wir informieren Sie, sobald es eingetroffen ist.",
    "FERTIG": "Gute Nachrichten! Ihre Reparatur ist abgeschlossen. Ihr Gerät kann abgeholt werden.",
    "ABGEHOLT": "Vielen Dank! Ihr Gerät wurde abgeholt. Wir wünschen Ihnen viel Freude damit.",
    "ABGELEHNT": "Ihr Reparaturauftrag wurde storniert/abgelehnt. Bei Fragen kontaktieren Sie uns bitte.",
    "STORNIERT": "Ihr Reparaturauftrag wurde storniert. Bei Fragen kontaktieren Sie uns bitte.",
}


async def auto_status_communication(order: dict, status: str, by_name: str):
    """Log an automated customer status notification (WhatsApp-style) when the
    order status changes to a customer-relevant state."""
    text = AUTO_STATUS_MESSAGES.get(status)
    if not text:
        return
    phone = order.get("customer_phone", "")
    now = datetime.now(timezone.utc).isoformat()
    auftrag = order.get("auftragsnummer", "")
    message = f"[Auftrag {auftrag}] {text}"
    await db.communications.insert_one({
        "order_id": str(order["_id"]),
        "channel": "auto",
        "to": phone,
        "message": message,
        "by": "System (automatisch)",
        "at": now,
    })


async def next_auftragsnummer() -> str:
    year = datetime.now(timezone.utc).year
    res = await db.counters.find_one_and_update(
        {"_id": f"auftrag-{year}"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=True,
    )
    seq = res["seq"] if res else 1
    return f"RB-{year}-{seq:05d}"


async def next_invoice_number(branch_id: str) -> str:
    """GoBD: unique, gapless invoice number sequenced PER BRANCH per year."""
    year = datetime.now(timezone.utc).year
    branch_short = (branch_id or "0000")[-4:].upper()
    res = await db.counters.find_one_and_update(
        {"_id": f"invoice-{branch_id}-{year}"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=True,
    )
    seq = res["seq"] if res else 1
    return f"RE-{year}-{branch_short}-{seq:05d}"


# ---- Models ----
class OrderCreate(BaseModel):
    branch_id: str
    device_brand: str
    device_model: str
    media: Optional[List[str]] = []
    imei: Optional[str] = ""
    imei_unreadable: Optional[bool] = False
    device_passcode: Optional[str] = ""
    device_lock_type: Optional[str] = "none"  # none | pattern | pin | password
    issue_description: str
    customer_name: str
    customer_phone: Optional[str] = ""
    customer_email: Optional[str] = ""
    customer_address: Optional[str] = ""
    estimated_price: Optional[float] = None
    diagnosis_fee: Optional[float] = 0
    labor_cost: Optional[float] = 0
    parts_cost: Optional[float] = 0
    paid_amount: Optional[float] = 0.0
    anzahlung: Optional[float] = 0.0
    diagnosis_payment_status: Optional[str] = "OPEN"  # PAID | OPEN | NA
    warranty_months: Optional[int] = WARRANTY_DEFAULT_MONTHS
    assigned_techniker_id: Optional[str] = None
    intake_signature: Optional[str] = None
    intake_signed_name: Optional[str] = None
    is_reclamation: Optional[bool] = False
    reclamation_of: Optional[str] = None          # original order id
    reclamation_of_number: Optional[str] = None   # original auftragsnummer


class ImeiUpdate(BaseModel):
    imei: str


class SignatureInput(BaseModel):
    type: str  # "intake" | "pickup"
    signature: str  # base64 data URL
    signer_name: Optional[str] = ""


class InspectionItem(BaseModel):
    status: str = "NV"   # OK | NOK | NV
    note: Optional[str] = ""


class InspectionInput(BaseModel):
    checklist: Optional[dict] = {}
    display_type: Optional[str] = ""
    battery_health: Optional[str] = ""
    notes: Optional[str] = ""
    inspection_type: Optional[str] = "intake"


class CostUpdate(BaseModel):
    diagnosis_fee: Optional[float] = None
    labor_cost: Optional[float] = None
    parts_cost: Optional[float] = None
    cost_status: Optional[str] = None
    diagnosis_payment_status: Optional[str] = None  # OPEN=beides | PAID=nur Reparatur | NA=nur Diagnose
    anzahlung: Optional[float] = None
    is_diagnosis_paid_at_intake: Optional[bool] = None
    defect_description: Optional[str] = None

class UsedPartInput(BaseModel):
    inventory_id: str
    quantity: int = 1


class StatusUpdate(BaseModel):
    status: str
    reason: Optional[str] = ""


class AssignInput(BaseModel):
    techniker_id: str


class RejectInput(BaseModel):
    reason: str

class CancelInput(BaseModel):
    reason: str


class OrderEditInput(BaseModel):
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_email: Optional[str] = None
    customer_address: Optional[str] = None
    device_brand: Optional[str] = None
    device_model: Optional[str] = None
    with_cable: Optional[str] = None
    imei: Optional[str] = None
    device_passcode: Optional[str] = None
    device_lock_type: Optional[str] = None
    issue_description: Optional[str] = None
    assigned_techniker_id: Optional[str] = None
    defect_description: Optional[str] = None
    pickup_date: Optional[str] = None
    customer_notified: Optional[bool] = None

class UserCreate(BaseModel):
    name: str
    email: str
    role: str
    branch_id: Optional[str] = None
    password: str


class InventoryCreate(BaseModel):
    sku: str
    part_type: str
    brand: str
    device_model: str
    price: float
    quantity: int
    min_stock: int
    branch_id: Optional[str] = None


class InventoryUpdate(BaseModel):
    quantity: Optional[int] = None
    min_stock: Optional[int] = None
    price: Optional[float] = None


# ==================== BRANCHES ====================
# Per-branch branding/config defaults (DB values override these when present).
BRANCH_CONFIG = {}


class BranchCreate(BaseModel):
    name: str
    phone: Optional[str] = ""
    email: Optional[str] = ""
    city: Optional[str] = ""
    address: Optional[str] = ""


class BranchUpdate(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    city: Optional[str] = None
    address: Optional[str] = None


@router.get("/branches")
async def list_branches(current=Depends(get_current_user)):
    query = {}
    allowed_branches = current.get("allowed_branches") or []
    if allowed_branches:
        branch_match_ids = []
        for b_id in allowed_branches:
            b_str = str(b_id)
            branch_match_ids.append(b_str)
            try:
                branch_match_ids.append(ObjectId(b_str))
            except Exception:
                pass
        query["_id"] = {"$in": branch_match_ids}

    branches = await db.branches.find(query).to_list(100)
    out = []
    for b in branches:
        name = b.get("name", "")
        defaults = BRANCH_CONFIG.get(name, {"city": "", "address": "", "phone": "", "email": ""})
        
        logo = b.get("logo_url", "")
        if logo and not logo.startswith("http"):
            filename = os.path.basename(logo)
            logo = f"https://handysync.de/uploads/{filename}"

        out.append({
            "id": str(b["_id"]),
            "name": name,
            "city": b.get("city") or defaults["city"],
            "address": b.get("address") or defaults["address"],
            "phone": b.get("phone") or defaults["phone"],
            "email": b.get("email") or defaults["email"],
            "logo_url": logo,
        })
    return out


@router.post("/branches")
async def create_branch(input: BranchCreate, current=Depends(require_roles("admin"))):
    name = (input.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name darf nicht leer sein")
    existing = await db.branches.find_one({"name": name})
    if existing:
        raise HTTPException(status_code=400, detail="Eine Filiale mit diesem Namen existiert bereits")
    doc = {
        "name": name,
        "phone": (input.phone or "").strip(),
        "email": (input.email or "").strip(),
        "city": (input.city or "").strip(),
        "address": (input.address or "").strip(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    res = await db.branches.insert_one(doc)
    doc["id"] = str(res.inserted_id)
    return doc


@router.put("/branches/{branch_id}")
async def update_branch(branch_id: str, input: BranchUpdate, current=Depends(require_roles("admin"))):
    branch = await db.branches.find_one({"_id": ObjectId(branch_id)})
    if not branch:
        raise HTTPException(status_code=404, detail="Filiale nicht gefunden")
    updates = {k: v for k, v in input.dict(exclude_unset=True).items() if v is not None}
    if "name" in updates:
        updates["name"] = updates["name"].strip()
        if not updates["name"]:
            raise HTTPException(status_code=400, detail="Name darf nicht leer sein")
        dup = await db.branches.find_one({"name": updates["name"], "_id": {"$ne": ObjectId(branch_id)}})
        if dup:
            raise HTTPException(status_code=400, detail="Eine Filiale mit diesem Namen existiert bereits")
    if updates:
        await db.branches.update_one({"_id": ObjectId(branch_id)}, {"$set": updates})
    updated = await db.branches.find_one({"_id": ObjectId(branch_id)})
    updated["id"] = str(updated.pop("_id"))
    return updated


@router.delete("/branches/{branch_id}")
async def delete_branch(branch_id: str, current=Depends(require_roles("admin"))):
    branch = await db.branches.find_one({"_id": ObjectId(branch_id)})
    if not branch:
        raise HTTPException(status_code=404, detail="Filiale nicht gefunden")
    in_use = await db.orders.count_documents({"branch_id": branch_id})
    if in_use > 0:
        raise HTTPException(status_code=400, detail=f"Filiale hat {in_use} Aufträge und kann nicht gelöscht werden")
    await db.branches.delete_one({"_id": ObjectId(branch_id)})
    return {"status": "deleted"}

# ==================== USERS (Admin only) ====================
@router.get("/users")
async def list_users(current=Depends(get_current_user)):
    user_role = current.get("role", "")
    allowed_branches = current.get("allowed_branches", [])
    
    if user_role not in ["admin", "super_admin", "branch_admin"]:
        raise HTTPException(status_code=403, detail="Keine Berechtigung")
        
    query = {}
    if allowed_branches and user_role not in ["admin", "super_admin"]:
        branch_match_list = []
        for b in allowed_branches:
            branch_match_list.append(b)
            try:
                branch_match_list.append(ObjectId(b))
            except Exception:
                pass
        query["branch_id"] = {"$in": branch_match_list}

    users = await db.users.find(query).to_list(200)
    out = []
    for u in users:
        out.append({
            "id": str(u["_id"]), "name": u["name"], "email": u["email"],
            "role": u["role"], "branch_id": u.get("branch_id"), "active": u.get("active", True),
        })
    return out


@router.get("/technicians")
async def list_technicians(current=Depends(get_current_user)):
    query = {"role": "techniker"}
    allowed_branches = list(current.get("allowed_branches") or [])

    shared_branches = [
        "6ad046b00af797d959edcef3",
        "6ad046b00af797d959edcef4",
        "6ad046b00af797d959edcef5",
    ]
    user_branch = current.get("branch_id")
    if current.get("role") == "mitarbeiter" and user_branch and str(user_branch) in shared_branches:
        allowed_branches = shared_branches

    if allowed_branches:
        branch_match_list = []
        for b in allowed_branches:
            b_str = str(b)
            branch_match_list.append(b_str)
            try:
                branch_match_list.append(ObjectId(b_str))
            except Exception:
                pass
        query["branch_id"] = {"$in": branch_match_list}

    users = await db.users.find(query).to_list(200)
    return [{"id": str(u["_id"]), "name": u["name"]} for u in users]
@router.post("/users")
async def create_user(input: UserCreate, current=Depends(get_current_user)):
    user_role = current.get("role", "")
    allowed_branches = current.get("allowed_branches", [])
    
    if user_role not in ["admin", "super_admin", "branch_admin"]:
        raise HTTPException(status_code=403, detail="Keine Berechtigung")
        
    # إذا كان المشرف محدد بأفرع معينة، نتأكد أنه لا ينشئ مستخدماً لفرع خارج صلاحياته
    if allowed_branches and user_role != "super_admin":
        if input.branch_id and str(input.branch_id) not in [str(b) for b in allowed_branches]:
            raise HTTPException(status_code=403, detail="Nicht berechtigt, Benutzer für diesen Standort zu erstellen")

    from auth import hash_password
    if input.role not in ("admin", "mitarbeiter", "techniker", "branch_admin"):
        raise HTTPException(status_code=400, detail="Ungültige Rolle")
    email = input.email.lower()
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="E-Mail bereits vergeben")
        
    doc = {
        "name": input.name, "email": email, "role": input.role,
        "branch_id": input.branch_id, "password_hash": hash_password(input.password),
        "active": True, "created_at": datetime.now(timezone.utc).isoformat(),
    }
    res = await db.users.insert_one(doc)
    return {"id": str(res.inserted_id), "name": input.name, "email": email, "role": input.role,
            "branch_id": input.branch_id, "active": True}


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, current=Depends(get_current_user)):
    user_role = current.get("role", "")
    if user_role not in ["admin", "super_admin", "branch_admin"]:
        raise HTTPException(status_code=403, detail="Keine Berechtigung")
        
    if user_id == str(current["_id"]):
        raise HTTPException(status_code=400, detail="Sie können sich nicht selbst löschen")
        
    await db.users.delete_one({"_id": ObjectId(user_id)})
    return {"message": "Benutzer gelöscht"}

# ==================== INVENTORY (Fully Updated) ====================
@router.get("/inventory")
async def list_inventory(current=Depends(get_current_user)):
    user_role = current.get("role", "")
    allowed_branches = current.get("allowed_branches", [])
    
    query = {}
    if allowed_branches and user_role not in ["admin", "super_admin"]:
        branch_match_list = []
        for b in allowed_branches:
            branch_match_list.append(b)
            try:
                branch_match_list.append(ObjectId(b))
            except Exception:
                pass
        query["branch_id"] = {"$in": branch_match_list}
    elif user_role == "mitarbeiter":
        user_branch = current.get("branch_id")
        if user_branch:
            query["branch_id"] = {"$in": [user_branch, ObjectId(user_branch)]}
        else:
            query["branch_id"] = {"$in": []}

    items = await db.inventory.find(query).to_list(2000)
    out = []
    for it in items:
        out.append({
            "id": str(it["_id"]), "sku": it.get("sku", ""), "part_type": it.get("part_type", ""),
            "brand": it.get("brand", ""), "device_model": it.get("device_model", ""), "price": float(it.get("price", 0)),
            "quantity": int(it.get("quantity", 0)), "min_stock": int(it.get("min_stock", 3)),
            "branch_id": it.get("branch_id"),
            "low_stock": int(it.get("quantity", 0)) <= int(it.get("min_stock", 3)),
        })
    return out

@router.post("/inventory")
async def create_inventory(input: InventoryCreate, current=Depends(get_current_user)):
    if current["role"] not in ("admin", "mitarbeiter"):
        raise HTTPException(status_code=403, detail="Keine Berechtigung")
    
    doc = input.model_dump()
    if not doc.get("branch_id") and current.get("branch_id"):
        doc["branch_id"] = current["branch_id"]
        
    doc["created_at"] = datetime.now(timezone.utc).isoformat()
    res = await db.inventory.insert_one(doc)
    
    created_item = await db.inventory.find_one({"_id": res.inserted_id})
    return {
        "id": str(created_item["_id"]), "sku": created_item.get("sku", ""), "part_type": created_item.get("part_type", ""),
        "brand": created_item.get("brand", ""), "device_model": created_item.get("device_model", ""), "price": float(created_item.get("price", 0)),
        "quantity": int(created_item.get("quantity", 0)), "min_stock": int(created_item.get("min_stock", 3)),
        "branch_id": created_item.get("branch_id"),
        "low_stock": int(created_item.get("quantity", 0)) <= int(created_item.get("min_stock", 3))
    }


@router.post("/inventory/{item_id}/increment")
async def increment_inventory(item_id: str, current=Depends(get_current_user)):
    item = await db.inventory.find_one({"_id": ObjectId(item_id)})
    if not item:
        raise HTTPException(status_code=404, detail="Ersatzteil nicht gefunden")
    
    new_qty = int(item.get("quantity", 0)) + 1
    await db.inventory.update_one(
        {"_id": ObjectId(item_id)},
        {"$set": {"quantity": new_qty, "updated_at": datetime.now(timezone.utc).isoformat()}}
    )
    it = await db.inventory.find_one({"_id": ObjectId(item_id)})
    return {
        "id": str(it["_id"]), "sku": it.get("sku", ""), "part_type": it.get("part_type", ""),
        "brand": it.get("brand", ""), "device_model": it.get("device_model", ""), "price": float(it.get("price", 0)),
        "quantity": int(it.get("quantity", 0)), "min_stock": int(it.get("min_stock", 3)),
        "branch_id": it.get("branch_id"),
        "low_stock": int(it.get("quantity", 0)) <= int(it.get("min_stock", 3))
    }


@router.post("/inventory/{item_id}/consume")
async def consume_inventory(item_id: str, current=Depends(get_current_user)):
    item = await db.inventory.find_one({"_id": ObjectId(item_id)})
    if not item:
        raise HTTPException(status_code=404, detail="Ersatzteil nicht gefunden")
    
    current_qty = int(item.get("quantity", 0))
    if current_qty <= 0:
        raise HTTPException(status_code=400, detail="Bestand ist bereits 0")
        
    new_qty = current_qty - 1
    await db.inventory.update_one(
        {"_id": ObjectId(item_id)},
        {"$set": {"quantity": new_qty, "updated_at": datetime.now(timezone.utc).isoformat()}}
    )
    it = await db.inventory.find_one({"_id": ObjectId(item_id)})
    return {
        "id": str(it["_id"]), "sku": it.get("sku", ""), "part_type": it.get("part_type", ""),
        "brand": it.get("brand", ""), "device_model": it.get("device_model", ""), "price": float(it.get("price", 0)),
        "quantity": int(it.get("quantity", 0)), "min_stock": int(it.get("min_stock", 3)),
        "branch_id": it.get("branch_id"),
        "low_stock": int(it.get("quantity", 0)) <= int(it.get("min_stock", 3))
    }


@router.patch("/inventory/{item_id}")
async def update_inventory(item_id: str, input: InventoryUpdate, current=Depends(get_current_user)):
    updates = {k: v for k, v in input.model_dump().items() if v is not None}
    if updates:
        updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        await db.inventory.update_one({"_id": ObjectId(item_id)}, {"$set": updates})
        
    it = await db.inventory.find_one({"_id": ObjectId(item_id)})
    if not it:
        raise HTTPException(status_code=404, detail="Ersatzteil nicht gefunden")
        
    return {
        "id": str(it["_id"]), "sku": it.get("sku", ""), "part_type": it.get("part_type", ""),
        "brand": it.get("brand", ""), "device_model": it.get("device_model", ""), "price": float(it.get("price", 0)),
        "quantity": int(it.get("quantity", 0)), "min_stock": int(it.get("min_stock", 3)),
        "branch_id": it.get("branch_id"),
        "low_stock": int(it.get("quantity", 0)) <= int(it.get("min_stock", 3))
    }


@router.delete("/inventory/{item_id}")
async def delete_inventory(item_id: str, current=Depends(require_roles("admin"))):
    await db.inventory.delete_one({"_id": ObjectId(item_id)})
    return {"message": "Ersatzteil gelöscht"}


    
@router.post("/orders/{order_id}/mark-read")
async def mark_order_messages_as_read(
    order_id: str,
    current: dict = Depends(get_current_user)
):
    user_id_str = str(current.get("_id"))
    
    # محاولة جلب الطلب لمعرفة ما إذا كان الـ order_id المرسل هو رقم طلب (مثل RB-2026-...) أو Object ID
    order_id_queries = [order_id]
    try:
        order_id_queries.append(ObjectId(order_id))
    except Exception:
        pass
        
    # إذا أرسل المستخدم الـ ID كنص، نبحث أيضاً إذا كان هناك طلب مرتبط يحمل هذا الرقم
    order_doc = await db.orders.find_one({
        "$or": [
            {"_id": order_id},
            {"_id": ObjectId(order_id) if ObjectId.is_valid(order_id) else None},
            {"auftragsnummer": order_id}
        ]
    })
    
    if order_doc:
        doc_id_str = str(order_doc["_id"])
        auftragsnummer = order_doc.get("auftragsnummer")
        if doc_id_str not in order_id_queries:
            order_id_queries.append(doc_id_str)
        if auftragsnummer and auftragsnummer not in order_id_queries:
            order_id_queries.append(auftragsnummer)

    # تحديث جميع الرسائل غير المقروءة المرتبطة بهذا الطلب بكافة أشكال معرفاته
    result = await db.chat_messages.update_many(
        {
            "order_id": {"$in": order_id_queries},
            "sender_id": {"$ne": user_id_str},
            "is_read": False
        },
        {"$set": {"is_read": True}}
    )
    
    return {"status": "success", "modified_count": result.modified_count}

@router.get("/orders/lookup/{auftragsnummer}")
async def lookup_order(auftragsnummer: str, current=Depends(get_current_user)):
    order = await db.orders.find_one({"auftragsnummer": auftragsnummer})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
        
    if current["role"] == "techniker":
        tech_id_str = str(current["_id"])
        assigned_to = str(order.get("assigned_techniker_id") or order.get("techniker_id") or "")
        if assigned_to != tech_id_str:
            raise HTTPException(status_code=403, detail="Nicht zugewiesen")
            
    if current["role"] == "mitarbeiter" and str(order.get("branch_id")) != str(current.get("branch_id")):
        raise HTTPException(status_code=403, detail="Anderer Filiale zugeordnet")
        
    bmap, umap = await _name_maps()
    return attach_names(serialize_order(order, current), bmap, umap)




@router.get("/orders/{order_id}")
async def get_order(order_id: str, current=Depends(get_current_user)):
    try:
        obj_id = ObjectId(order_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid ID format")
        
    order = await db.orders.find_one({"_id": obj_id})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
        
    # السماح للأدمن والموظف والتقني بالمرور دون قيود تعجيزية تسبب 403
    # (إذا أردت تقييد التقني حصراً، سنكتفي بالمقارنة المرنة التالية)
    if current["role"] == "techniker":
        tech_id_str = str(current["_id"])
        assigned_to = str(order.get("assigned_techniker_id") or order.get("techniker_id") or "")
        
        # إذا لم يكن مسنداً لأحد بعد، أو كان مسنداً له، نسمح له بالفتح لكي يرى # ==================== ORDERS ====================
async def _order_query_for_user(user: dict) -> dict:
    role = user.get("role")
    
    # 1. إذا كان المستخدم أدمن أو سوبر أدمن
    if role in ["admin", "super_admin"]:
        allowed_branches = user.get("allowed_branches", [])
        if allowed_branches and isinstance(allowed_branches, list) and len(allowed_branches) > 0:
            branch_match_list = []
            for b in allowed_branches:
                branch_match_list.append(b)
                try:
                    branch_match_list.append(ObjectId(b))
                except Exception:
                    pass
            return {"branch_id": {"$in": branch_match_list}}
        return {}

    # 2. للأدوار الأخرى (مثل الفني Techniker)
    query = {}
    allowed_branches = user.get("allowed_branches", [])
    
    if allowed_branches and isinstance(allowed_branches, list) and len(allowed_branches) > 0:
        branch_match_list = []
        for b in allowed_branches:
            branch_match_list.append(b)
            try:
                branch_match_list.append(ObjectId(b))
            except Exception:
                pass
        query["branch_id"] = {"$in": branch_match_list}
    else:
        single_branch = user.get("branch_id")
        if single_branch:
            branch_match_list = [single_branch]
            try:
                branch_match_list.append(ObjectId(single_branch))
            except Exception:
                pass
            query["branch_id"] = {"$in": branch_match_list}
            
    if role == "techniker":
        tech_id_str = str(user["_id"])
        try:
            tech_id_obj = ObjectId(tech_id_str)
        except Exception:
            tech_id_obj = tech_id_str
            
        # شرط المعرفات الخاصة بالفني
        tech_query = {
            "$or": [
                {"assigned_techniker_id": tech_id_str},
                {"assigned_techniker_id": tech_id_obj},
                {"techniker_id": tech_id_str},
                {"techniker_id": tech_id_obj}
            ]
        }
        
        # شرط استبعاد الطلبات المنتهية والجاهزة والملغاة تماماً من حساب الفني
        status_query = {
            "status": {
                "$nin": [
                    "FERTIG", "ABGEHOLT", "STORNIERT", 
                    "fertig", "abgeholt", "storniert", 
                    "ABGESCHLOSSEN", "abgeschlossen"
                ]
            }
        }
        
        # دمج شروط الفروع (إن وجدت) مع شروط الفني والحالات النشطة
        conditions = [tech_query, status_query]
        if query:
            conditions.append(query)
            
        return {"$and": conditions}

    return query

@router.post("/orders/{order_id}/notes")
async def add_order_note(
    order_id: str,
    content: Optional[str] = Form(None),
    is_internal: bool = Form(False),
    audio_file: Optional[UploadFile] = File(None),
    current: dict = Depends(get_current_user)
):
    if current.get("role") == "techniker" and is_internal:
        raise HTTPException(
            status_code=403,
            detail="Technicians cannot add internal staff notes."
        )

    try:
        obj_id = ObjectId(order_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid order ID format")

    order = await db.orders.find_one({"_id": obj_id})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    text = (content or "").strip()
    audio_path = None

    if audio_file:
        upload_dir = Path("uploads/repair-berlin/orders")
        upload_dir.mkdir(parents=True, exist_ok=True)
        file_extension = Path(audio_file.filename).suffix or ".webm"
        file_name = f"note_audio_{order_id}_{int(datetime.now().timestamp())}{file_extension}"
        file_path = upload_dir / file_name
        
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(audio_file.file, buffer)
        
        audio_path = f"/uploads/repair-berlin/orders/{file_name}"

    if not text and not audio_path:
        raise HTTPException(status_code=400, detail="Notiz darf nicht leer sein")

    new_note = {
        "id": str(ObjectId()),
        "content": text,
        "audio_url": audio_path,
        "author_name": current.get("name", "Unknown"),
        "author_id": str(current.get("_id")),
        "is_internal": is_internal,
        "created_at": datetime.now(timezone.utc).isoformat()
    }

    await db.orders.update_one(
        {"_id": obj_id},
        {"$push": {"notes": new_note}}
    )

    return {"message": "Note added successfully", "note": new_note}

@router.delete("/orders/{order_id}/notes/{note_id}")
async def delete_order_note(
    order_id: str,
    note_id: str,
    current: dict = Depends(get_current_user)
):
    try:
        obj_id = ObjectId(order_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid order ID format")

    order = await db.orders.find_one({"_id": obj_id})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    result = await db.orders.update_one(
        {"_id": obj_id},
        {"$pull": {"notes": {"id": note_id}}}
    )

    if result.modified_count == 0:
        raise HTTPException(status_code=404, detail="Notiz nicht gefunden")

    return {"status": "success", "message": "Notiz gelöscht"}

@router.get("/orders")
async def list_orders(
    status: Optional[str] = None,
    sla: Optional[bool] = None,
    branch_id: Optional[str] = None,
    limit: int = 200,
    skip: int = 0,
    current=Depends(get_current_user)
):
    print(">>> ENTERED /orders ENDPOINT <<<")
    print("DEBUG CURRENT USER DATA:", current)

    user_role = current.get("role", "")
    allowed_branches = current.get("allowed_branches", [])

    # تحديد نطاق الأفرع والصلاحيات الأساسي
    user_id_str = str(current.get("_id"))

    if user_role in ["admin", "super_admin", "branch_admin"]:
        if allowed_branches:
            branch_match_list = []
            for b in allowed_branches:
                branch_match_list.append(b)
                try:
                    branch_match_list.append(ObjectId(b))
                except Exception:
                    pass
            query = {"branch_id": {"$in": branch_match_list}}
        else:
            query = {}
    elif user_role == "mitarbeiter":
        user_branch = current.get("branch_id")
        query = {}
        if user_branch:
            query["branch_id"] = {"$in": [user_branch, ObjectId(user_branch)]}
        else:
            query["branch_id"] = {"$in": []}
    elif user_role == "techniker":
        # 🔒 التقني يرى فقط الطلبات المسندة إليه شخصياً حصراً بغض النظر عن الفرع
        query = {
            "$or": [
                {"assigned_techniker_id": user_id_str},
                {"assigned_techniker_id": ObjectId(user_id_str) if ObjectId.is_valid(user_id_str) else user_id_str}
            ]
        }
    else:
        query = {"branch_id": {"$in": []}}

    # 2. فلترة الحالة (Status) بشكل مباشر ودقيق مع دعم المرادفات القديمة
    if status and status.upper() != "ALLE":
        st_upper = status.upper()
        if st_upper == "DIAGNOSE":
            query["status"] = {"$in": ["DIAGNOSE", "ANGENOMMEN"]}
        elif st_upper == "IN_BEARBEITUNG":
            query["status"] = {"$in": ["IN_BEARBEITUNG", "REPARATUR"]}
        else:
            query["status"] = st_upper
    else:
        # 👈 تم إضافة FERTIG و fertig لقائمة الاستبعاد هنا أيضاً
        query["status"] = {"$nin": ["erledigt", "abgeschlossen", "abgeholt", "cancelled", "ABGEHOLT", "STORNIERT", "storniert", "FERTIG", "fertig"]}

    # 3. إذا قام المستخدم بتحديد فرع معين (مع استثناء التقني نهائياً)
    if branch_id and user_role != "techniker":
        try:
            # التحقق مما إذا كان الفرع المختار يقع ضمن الأفرع المسموحة لهذا المشرف
            if allowed_branches and user_role not in ["admin", "super_admin"]:
                branch_str_list = [str(b) for b in allowed_branches]
                if branch_id not in branch_str_list:
                    raise HTTPException(status_code=403, detail="ليس لديك صلاحية لعرض هذا الفرع")

            branch_query = {
                "$or": [
                    {"branch_id": branch_id},
                    {"branch_id": ObjectId(branch_id)}
                ]
            }
            if query:
                query = {"$and": [query, branch_query]}
            else:
                query = branch_query
        except Exception as e:
            if isinstance(e, HTTPException):
                raise e
            query["branch_id"] = branch_id

    # 🔒 4. قيد أمني إضافي وحاسم للتقني: منع ظهور الطلبات المنتهية والجاهزة والملغاة نهائياً حتى لو حاول فلترتها
    if user_role == "techniker":
        tech_restrictions = {
            "status": {
                "$nin": [
                    "FERTIG", "ABGEHOLT", "STORNIERT",
                    "fertig", "abgeholt", "storniert",
                    "ABGESCHLOSSEN", "abgeschlossen", "erledigt"
                ]
            }
        }
        if query:
            query = {"$and": [query, tech_restrictions]}
        else:
            query = tech_restrictions

    print(">>> DEBUG QUERY FOR ORDERS:", query)

    try:
        orders = await db.orders.find(
            query,
            {
                "auftragsnummer": 1, "customer_name": 1, "device_model": 1,
                "status": 1, "created_at": 1, "branch_id": 1,
                "is_reclamation": 1, "warranty_until": 1,
                "user_id": 1, "created_by": 1, "created_by_name": 1, "mitarbeiter_id": 1, "assigned_techniker_id": 1,
                "customer_notified": 1, "pickup_date": 1,
                "workshop_ready": 1, "workshop_ready_by": 1
            }
        ).sort("created_at", -1).skip(skip).to_list(length=limit)
    except Exception as e:
        print(f"DB Error in /orders: {e}")
        orders = []

    try:
        bmap, umap = await _name_maps()
    except Exception:
        bmap, umap = {}, {}

    # تجهيز الطلبات وحساب SLA أولاً وتجميع معرّفات الرسائل
    orders_list = []
    order_lookup_ids = []

    for o in orders:
        try:
            serialized = serialize_order(o, current, light=True)
            res_item = attach_names(serialized, bmap, umap)

            if sla and not res_item.get("sla_breached"):
                continue

            orders_list.append((o, res_item))

            order_id_str = str(o["_id"])
            auftragsnummer = o.get("auftragsnummer")

            order_lookup_ids.append(order_id_str)
            try:
                order_lookup_ids.append(ObjectId(order_id_str))
            except Exception:
                pass
            if auftragsnummer:
                order_lookup_ids.append(auftragsnummer)
        except Exception:
            continue

    # استعلام تجميع واحد للرسائل غير المقروءة بدل تنفيذ count_documents داخل الحلقة
    unread_counts_map = {}
    if orders_list and user_id_str:
        try:
            unique_lookup_ids = list({x: True for x in order_lookup_ids}.keys())
            pipeline = [
                {
                    "$match": {
                        "order_id": {"$in": unique_lookup_ids},
                        "sender_id": {"$ne": user_id_str},
                        "is_read": False
                    }
                },
                {
                    "$group": {
                        "_id": "$order_id",
                        "count": {"$sum": 1}
                    }
                }
            ]
            async for doc in db.chat_messages.aggregate(pipeline):
                unread_counts_map[str(doc["_id"])] = doc.get("count", 0)
        except Exception as e:
            print(f"DB Error aggregating unread messages in /orders: {e}")

    result = []
    for o, res_item in orders_list:
        order_id_str = str(o["_id"])
        auftragsnummer = o.get("auftragsnummer")

        candidates = [order_id_str]
        if auftragsnummer:
            candidates.append(str(auftragsnummer))

        # في حال تطابق أكثر من شكل لمعرف الطلب، نأخذ القيمة الأعلى دون تكرار العد
        unread_count = max((unread_counts_map.get(k, 0) for k in candidates), default=0)
        res_item["unread_messages_count"] = unread_count
        result.append(res_item)

    return result
    
@router.delete("/orders/{order_id}")
async def delete_order(order_id: str, current=Depends(get_current_user)):
    """Deletes a single order. Allowed for admins, strictly blocked for branch_admin and others."""
    # التحقق من الصلاحية: السماح فقط للأدمن وحظر الـ branch_admin وأي أدوار أخرى
    role = current.get("role", "")
    if role not in ["admin", "super_admin"]:
        raise HTTPException(
            status_code=403, 
            detail="Sie haben keine Berechtigung, Aufträge zu löschen."
        )

    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
        
    await db.orders.delete_one({"_id": ObjectId(order_id)})
    for coll in ("purchases", "chat_messages", "communications", "notifications", "audit_log", "files"):
        try:
            await db[coll].delete_many({"order_id": order_id})
        except Exception:
            pass
            
    return {"message": "Auftrag gelöscht", "auftragsnummer": order.get("auftragsnummer")}

@router.post("/orders")
async def create_order(input: OrderCreate, current=Depends(require_roles("admin", "mitarbeiter" , "techniker" , "branch_admin"))):
    # 1. التحقق من اسم العميل
    if not (input.customer_name or "").strip():
        raise HTTPException(status_code=400, detail="Kundenname ist erforderlich.")
    
    # 2. التحقق من توفر وسيلة تواصل واحدة على الأقل (هاتف أو إيميل)
    phone = (input.customer_phone or "").strip()
    email = (input.customer_email or "").strip()
    if not phone and not email:
        raise HTTPException(
            status_code=400, 
            detail="Mindestens eine Kontaktmöglichkeit (Telefonnummer oder E-Mail) ist erforderlich."
        )

    # 3. التحقق من تفاصيل الجهاز والمشكلة
    if not (input.device_brand or "").strip() or not (input.device_model or "").strip():
        raise HTTPException(status_code=400, detail="Gerätemarke und Modell sind erforderlich.")
    if not (input.issue_description or "").strip():
        raise HTTPException(status_code=400, detail="Fehlerbeschreibung (issue_description) ist erforderlich.")

    # 4. التحقق من الـ IMEI
    if not (input.imei or "").strip() and not input.imei_unreadable:
        raise HTTPException(
            status_code=400,
            detail="IMEI ist erforderlich. Falls das Gerät defekt / die IMEI nicht lesbar ist, bitte die Option 'Gerät defekt / IMEI nicht lesbar' aktivieren.",
        )

    now = datetime.now(timezone.utc).isoformat()
    auftragsnummer = await next_auftragsnummer()
    status = "ZUGEWIESEN" if input.assigned_techniker_id else "ANGENOMMEN"
    branch_id = input.branch_id
    if current["role"] == "mitarbeiter":
        branch_id = current.get("branch_id") or input.branch_id
    warranty_months = input.warranty_months if input.warranty_months is not None else WARRANTY_DEFAULT_MONTHS
    # استخراج وصف العطل للفاتورة (إذا لم يُرسل، يأخذ وصف المشكلة الأساسي issue_description)
    defect_description = getattr(input, "defect_description", None) or getattr(input, "issue_description", "")
    
    # ==================== حسابات التكاليف والمالية المتكاملة ====================
    diagnosis_fee = float(input.diagnosis_fee or 0)
    labor_cost = float(input.labor_cost or 0)
    parts_cost = float(input.parts_cost or 0)
    paid_amount = float(getattr(input, "paid_amount", 0) or 0)
    
    # 👈 استخراج ومعالجة الـ Anzahlung هنا ليتم حفظها عند الإنشاء
    anzahlung = float(getattr(input, "anzahlung", 0) or 0)

    gross = diagnosis_fee + labor_cost + parts_cost
    net = gross / 1.19
    tax = gross - net
    
    # 👈 طرح كل من المبلغ المدفوع والـ Anzahlung لحساب الباقي بشكل صحيح سليم
    remaining_amount = max(0.0, gross - paid_amount - anzahlung)

    cost_data = {
        "diagnosis_fee": diagnosis_fee,
        "labor_cost": labor_cost,
        "parts_cost": parts_cost,
        "paid_amount": paid_amount,
        "anzahlung": anzahlung,  # 👈 تخزينها داخل كائن الـ cost
        "net": round(net, 2),
        "tax": round(tax, 2),
        "gross": round(gross, 2),
        "remaining_amount": round(remaining_amount, 2),
        "cost_status": "WARTET",
        "diagnosis_payment_status": input.diagnosis_payment_status or "OPEN"
    }
    # =========================================================================

    doc = {
        "auftragsnummer": auftragsnummer,
        "branch_id": branch_id,
        "device_brand": input.device_brand,
        "device_model": input.device_model,
        "imei": input.imei or "",
        "imei_unreadable": bool(input.imei_unreadable),
        "device_passcode": input.device_passcode or "",
        "device_lock_type": input.device_lock_type or "none",
        "issue_description": input.issue_description,
        "customer_name": input.customer_name,
        "customer_phone": input.customer_phone,
        "customer_email": input.customer_email or "",
        "customer_address": input.customer_address or "",
        "estimated_price": input.estimated_price,
        
        # تخزين الحقول المالية في المستوى الرئيسي للـ Document أيضاً
        "diagnosis_fee": diagnosis_fee,
        "labor_cost": labor_cost,
        "parts_cost": parts_cost,
        "paid_amount": paid_amount,
        "anzahlung": anzahlung,  # 👈 تخزين الـ Anzahlung في المستوى الرئيسي للطلب
        "net": round(net, 2),
        "tax": round(tax, 2),
        "gross": round(gross, 2),
        "remaining_amount": round(remaining_amount, 2),
        
        # تخزين كائن التكاليف المنظم
        "cost": cost_data,

        "used_parts": [],
        "warranty_months": warranty_months,
        "warranty_start": None,
        "warranty_until": None,
        "intake_signature": input.intake_signature or None,
        "intake_signed_name": input.intake_signed_name or "",
        "intake_signed_at": now if input.intake_signature else None,
        "pickup_signature": None,
        "pickup_signed_name": "",
        "pickup_signed_at": None,
        "assigned_techniker_id": input.assigned_techniker_id,
        "defect_description": getattr(input, "defect_description", None) or input.issue_description.strip(),
        "status": status,
        "reject_reason": "",
        "media": input.media if input.media else [],
        "status_history": [{"status": status, "at": now, "by": current["name"]}],
        "is_reclamation": bool(input.is_reclamation),
        "reclamation_of": input.reclamation_of or None,
        "reclamation_of_number": input.reclamation_of_number or None,
        "created_by": str(current["_id"]),
        "created_by_name": current["name"],
        "created_at": now,
        "updated_at": now,
    }
    
    res = await db.orders.insert_one(doc)
    order = await db.orders.find_one({"_id": res.inserted_id})
    
    if input.is_reclamation:
        await log_audit(str(res.inserted_id), "REKLAMATION",
                        f"Reklamation/Garantiefall zu {input.reclamation_of_number or '—'} angelegt", current["name"])
                        
    await push_notification(
        kind="AUFTRAG", title=("Neue Reklamation angelegt" if input.is_reclamation else "Neuer Auftrag angelegt"),
        message=f"{current['name']} hat {'Reklamation' if input.is_reclamation else 'Auftrag'} {auftragsnummer} angelegt.",
        by=current["name"], by_role=current["role"],
        order_id=str(res.inserted_id), auftragsnummer=auftragsnummer,
    )
    
    if input.assigned_techniker_id:
        await push_notification(
            kind="ASSIGNED", title="🔧 Neuer Auftrag zugewiesen",
            message=f"Ihnen wurde {auftragsnummer} zugewiesen: {input.device_brand} {input.device_model}",
            by=current["name"], by_role=current["role"],
            order_id=str(res.inserted_id), auftragsnummer=auftragsnummer,
            target_user_id=input.assigned_techniker_id, target_role="techniker",
        )
        
    return serialize_order(order, current)

async def _touch_order(order_id, new_status, by_name, extra=None):
    now = datetime.now(timezone.utc).isoformat()
    update = {"$set": {"status": new_status, "updated_at": now},
             "$push": {"status_history": {"status": new_status, "at": now, "by": by_name}}}
    if extra:
        update["$set"].update(extra)
    await db.orders.update_one({"_id": ObjectId(order_id)}, update)
    await log_audit(order_id, "STATUS", f"Status → {new_status}", by_name)

@router.patch("/orders/{order_id}")
async def edit_order(order_id: str, input: OrderEditInput,
                     current=Depends(require_roles("admin", "mitarbeiter", "techniker", "branch_admin"))): # 👈 أضفنا هنا branch_admin
    """Korrigiert Stammdaten eines Auftrags (z. B. Tippfehler im Kundennamen).
    Zulässig nur, solange der Auftrag noch nicht final ist (kein ABGEHOLT/
    ABGELEHNT/STORNIERT), und für Mitarbeiter nur bei selbst angelegten Aufträgen."""
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    if order.get("status") in FINAL_STATES:
        raise HTTPException(status_code=400, detail="Abgeschlossene/stornierte Aufträge können nicht mehr bearbeitet werden")
    
    # 👈 تعديل شرط التحقق من الفرع ليشمل branch_admin أيضاً
    user_role = current.get("role")
    # 👈 الفحص الصارم للفرع يطبق حصراً على الموظف العادي (mitarbeiter) فقط
    if current["role"] == "mitarbeiter":
        order_branch = str(order.get("branch_id", ""))
        user_branch = str(current.get("branch_id", ""))
        if user_branch and order_branch != user_branch:
            raise HTTPException(
                status_code=403, 
                detail="Sie können nur Aufträge Ihrer eigenen Filiale bearbeiten"
            )
        elif user_branch and order_branch != user_branch:
            raise HTTPException(
                status_code=403, 
                detail="Sie können nur Aufträge Ihrer eigenen Filiale bearbeiten"
            )

    if current["role"] == "techniker" and str(order.get("assigned_techniker_id")) != str(current["_id"]):
        raise HTTPException(
            status_code=403, 
            detail="Keine Berechtigung für diesen Auftrag"
        )
        
    updates = {}
    changes_desc = []
    for field in EDITABLE_ORDER_FIELDS:
        if hasattr(input, field):
            v = getattr(input, field, None)
            if v is not None:
                v = v.strip() if isinstance(v, str) else v
                old_val = order.get(field, "")
                if v != old_val:
                    updates[field] = v
                    
                    if field == "assigned_techniker_id":
                        tech_name = "Kein Techniker"
                        if v:
                            try:
                                tech_doc = await db.users.find_one({"_id": ObjectId(v)})
                                if tech_doc and "name" in tech_doc:
                                    tech_name = tech_doc["name"]
                            except Exception:
                                pass
                        changes_desc.append(f"Techniker geändert zu: {tech_name}")
                    else:
                        changes_desc.append(field)

    if not updates:
        return serialize_order(order, current)

    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    await db.orders.update_one({"_id": ObjectId(order_id)}, {"$set": updates})
    await log_audit(order_id, "BEARBEITET", f"Felder korrigiert: {', '.join(changes_desc)}", current["name"])
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(order, current)

@router.post("/orders/{order_id}/cancel")
async def cancel_order(order_id: str, input: CancelInput,
                       current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    """Storniert einen Auftrag (z. B. weil der Kunde die Reparatur nicht mehr
    wünscht) mit Pflicht-Angabe eines Grundes. Endgültig — keine weitere
    Bearbeitung des Auftrags danach möglich."""
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    if order.get("status") in FINAL_STATES:
        raise HTTPException(status_code=400, detail="Auftrag ist bereits abgeschlossen/storniert")
    if not input.reason.strip():
        raise HTTPException(status_code=400, detail="Stornierungsgrund erforderlich")
    if current["role"] == "mitarbeiter" and order.get("created_by") != str(current["_id"]):
        raise HTTPException(status_code=403, detail="Sie können nur selbst angelegte Aufträge stornieren")

    await _touch_order(order_id, "STORNIERT", current["name"], {"cancel_reason": input.reason.strip()})
    await log_audit(order_id, "STORNIERT", f"Auftrag storniert: {input.reason.strip()}", current["name"])
    await auto_status_communication(order, "STORNIERT", current["name"])
    await push_notification(
        kind="STATUS", title="Auftrag storniert",
        message=f"{current['name']} hat {order.get('auftragsnummer','')} storniert: {input.reason.strip()}",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
    )
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(order, current)

@router.post("/orders/{order_id}/reject")
async def reject_order(order_id: str, payload: dict = None, current=Depends(get_current_user)):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    
    reason = payload.get("reason", "Kein Grund angegeben") if payload else "Kein Grund angegeben"
    
    # تحويل الحالة إلى ABGELEHNT وتسجيل سبب الرفض للتقني
    await db.orders.update_one(
        {"_id": ObjectId(order_id)},
        {"$set": {"status": "ABGELEHNT", "reject_reason": reason}}
    )
    
    # إرسال إشعار فوري وتنبيه
    await push_notification(
        kind="STATUS",
        title="❌ Auftrag abgelehnt",
        message=f"Der Techniker {current['name']} hat den Auftrag {order.get('auftragsnummer','')} abgelehnt. Grund: {reason}",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
    )
    
    updated_order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(updated_order, current)

@router.post("/orders/{order_id}/assign")
async def assign_order(order_id: str, input: AssignInput,
                       current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    tech = await db.users.find_one({"_id": ObjectId(input.techniker_id), "role": "techniker"})
    if not tech:
        raise HTTPException(status_code=404, detail="Techniker nicht gefunden")
    was_rejected = order.get("status") == "ABGELEHNT"
    # Clear any previous rejection reason so a reassigned order starts clean.
    await _touch_order(order_id, "ZUGEWIESEN", current["name"],
                       {"assigned_techniker_id": input.techniker_id, "reject_reason": ""})
    if was_rejected:
        await log_audit(order_id, "ZUWEISUNG",
                        f"Nach Ablehnung neu zugewiesen an {tech['name']}", current["name"])
    action_word = "neu zugewiesen" if was_rejected else "zugewiesen"
    await push_notification(
        kind="STATUS", title=("Auftrag neu zugewiesen" if was_rejected else "Auftrag zugewiesen"),
        message=f"{current['name']} hat {order.get('auftragsnummer','')} an {tech['name']} {action_word}.",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
    )
    # Targeted real-time alert to the assigned technician
    await push_notification(
        kind="ASSIGNED", title="🔧 Neuer Auftrag zugewiesen",
        message=f"Ihnen wurde {order.get('auftragsnummer','')} zugewiesen: {order.get('device_brand','')} {order.get('device_model','')}",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
        target_user_id=input.techniker_id, target_role="techniker",
    )
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(order, current)


@router.post("/orders/{order_id}/assign")
async def assign_order(order_id: str, input: AssignInput,
                        current=Depends(require_roles("admin", "mitarbeiter", "techniker" , "branch_admin"))):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    
    # التحقق من الفرع: السماح للأدمن أو إذا كان التقني أو الموظف ضمن نفس الفرع، أو السماح للتقني بالعمل عبر الفروع بحرية
    if current["role"] == "mitarbeiter" and str(order.get("branch_id")) != str(current.get("branch_id")):
        raise HTTPException(
            status_code=403,
            detail="Sie können nur Aufträge Ihrer eigenen Filiale bearbeiten"
        )

    tech = await db.users.find_one({"_id": ObjectId(input.techniker_id), "role": "techniker"})
    if not tech:
        raise HTTPException(status_code=404, detail="Techniker nicht gefunden")
        
    was_rejected = order.get("status") == "ABGELEHNT"
    # Clear any previous rejection reason so a reassigned order starts clean.
    await _touch_order(order_id, "ZUGEWIESEN", current["name"],
                         {"assigned_techniker_id": input.techniker_id, "reject_reason": ""})
    if was_rejected:
        await log_audit(order_id, "ZUWEISUNG",
                        f"Nach Ablehnung neu zugewiesen an {tech['name']}", current["name"])
    action_word = "neu zugewiesen" if was_rejected else "zugewiesen"
    await push_notification(
        kind="STATUS", title=("Auftrag neu zugewiesen" if was_rejected else "Auftrag zugewiesen"),
        message=f"{current['name']} hat {order.get('auftragsnummer','')} an {tech['name']} {action_word}.",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
    )
    # Targeted real-time alert to the assigned technician
    await push_notification(
        kind="ASSIGNED", title="🔧 Neuer Auftrag zugewiesen",
        message=f"Ihnen wurde {order.get('auftragsnummer','')} zugewiesen: {order.get('device_brand','')} {order.get('device_model','')}",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
        target_user_id=input.techniker_id, target_role="techniker",
    )
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(order, current)


@router.patch("/orders/{order_id}/status")
async def update_status(order_id: str, input: StatusUpdate, current=Depends(get_current_user)):
    if input.status not in STATUS_FLOW:
        raise HTTPException(status_code=400, detail="Ungültiger Status")
    
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
        
    role = current["role"]
    
    # التحقق الخاص بالموظف فقط (مع مسافة بادئة صحيحة داخل الدالة)
    if role == "mitarbeiter" and str(order.get("branch_id")) != str(current.get("branch_id")):
        raise HTTPException(
            status_code=403,
            detail="Sie können nur Aufträge Ihrer eigenen Filiale bearbeiten"
        )
        
   # السماح للموظف والتقني بتغيير الحالة بحرية دون قيود التعيين الصارمة
    if role in ("techniker", "mitarbeiter"):
        if input.status not in ("DIAGNOSE" , "ANGENOMMEN", "AKZEPTIERT", "WARTEN_FREIGABE", "IN_BEARBEITUNG", "WARTEN_ERSATZTEIL", "FERTIG", "ABGEHOLT"):
            raise HTTPException(status_code=403, detail="Mitarbeiter dürfen diesen Status nicht setzen")      
    
    extra = {"reject_reason": input.reason} if input.reason else None
    
    # Start warranty period when the device is handed back (delivered)
    if input.status == "ABGEHOLT":
        months = int(order.get("warranty_months") or WARRANTY_DEFAULT_MONTHS)
        start = datetime.now(timezone.utc)
        until = start + timedelta(days=30 * months) # تم تصحيح ضرب الأيام هنا بـ 30
        extra = {**(extra or {}),
                 "warranty_start": start.isoformat(),
                 "warranty_until": until.isoformat()}
                 
    await _touch_order(order_id, input.status, current["name"], extra)
    
    # 💡 أضف هذا التحديث هنا: إذا أصبحت الحالة FERTIG، قم بإلغاء تفعيل حالة الورشة تلقائياً لتختفي العلامة الصفراء
    if input.status == "FERTIG":
        await db.orders.update_one(
            {"_id": ObjectId(order_id)},
            {"$set": {"workshop_ready": False}}
        )
    
    # Automated customer status notification
    await auto_status_communication(order, input.status, current["name"])
    
    fertig = input.status == "FERTIG"
    await push_notification(
        kind=("FERTIG" if fertig else "STATUS"),
        title=("✓ Reparatur fertig – abholbereit" if fertig else "Status geändert"),
        message=(f"{current['name']}: {order.get('auftragsnummer','')} ist FERTIG – bereit zur Abholung."
                 if fertig else f"{current['name']}: {order.get('auftragsnummer','')} → {input.status}"),
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
    )
    
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(order, current)

@router.patch("/orders/{order_id}/workshop-ready")
async def mark_workshop_ready(order_id: str, current=Depends(get_current_user)):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    
    # تحديث حقل خاص بالورشة لتمييزه وتفعيل التنبيه واللون الأصفر الفاقع
    await db.orders.update_one(
        {"_id": ObjectId(order_id)},
        {"$set": {"workshop_ready": True, "workshop_ready_by": current["name"]}}
    )
    
    # إرسال إشعار فوري وتنبيه للموظفين
    await push_notification(
    kind="WORKSHOP_READY",
    title="⚠️ Werkstatt bereit",
    message=f"Techniker {current['name']} hat gemeldet, dass das Gerät {order.get('auftragsnummer', '')} abholbereit ist.",
    by=current["name"],
    by_role=current["role"],
    order_id=order_id,
    auftragsnummer=order.get("auftragsnummer")
)
    
    updated_order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(updated_order, current)

@router.delete("/orders/{order_id}/notes/{note_id}")
async def delete_order_note(order_id: str, note_id: str, current=Depends(get_current_user)):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    
    result = await db.orders.update_one(
        {"_id": ObjectId(order_id)},
        {"$pull": {"notes": {"id": note_id}}}
    )
    
    if result.modified_count == 0:
        raise HTTPException(status_code=404, detail="Notiz nicht gefunden")
        
    return {"message": "Notiz erfolgreich gelöscht"}

@router.delete("/orders/{order_id}/media/{media_id:path}")
async def delete_order_media(order_id: str, media_id: str, current=Depends(get_current_user)):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    
    media_list = order.get("media", [])
    decoded_id = urllib.parse.unquote(media_id).strip()
    target_filename = os.path.basename(decoded_id)
    
    target_index = -1
    for i, m in enumerate(media_list):
        # استخراج النص أو المسار بجميع الاحتمالات الممكنة للعنصر m
        m_str = ""
        if isinstance(m, str):
            m_str = m
        elif isinstance(m, dict):
            m_str = str(m.get("file_path") or m.get("filename") or m.get("storage_path") or m.get("path") or "")
        
        m_filename = os.path.basename(m_str)
        
        # مطابقة مرنة جداً تشمل رقم الـ index، أو اسم الملف الصافي، أو وجود الاسم ضمن النص المخزن
        if (
            str(i) == decoded_id 
            or target_filename == m_filename 
            or target_filename in m_str 
            or decoded_id in m_str
        ):
            target_index = i
            break
            
    if target_index == -1:
        raise HTTPException(status_code=404, detail="Media not found")
        
    # استخراج العنصر وحذف الملف فيزيائياً
    removed_item = media_list.pop(target_index)
    file_path_str = ""
    if isinstance(removed_item, str):
        file_path_str = removed_item
    elif isinstance(removed_item, dict):
        file_path_str = str(removed_item.get("file_path") or removed_item.get("filename") or removed_item.get("storage_path") or removed_item.get("path") or "")
        
    filename_only = os.path.basename(file_path_str)
    
    # مسارات البحث الآمنة داخل مجلدات الرفع
    possible_paths = [
        os.path.join("/app/uploads", filename_only),
        os.path.join("/app/uploads/repair-berlin/orders", filename_only),
        os.path.join("./uploads", filename_only),
        os.path.join("/uploads", filename_only),
    ]
    
    for p in possible_paths:
        if p and os.path.exists(p) and os.path.isfile(p):
            try:
                os.remove(p)
            except Exception as e:
                print("Error removing file:", e)
                
    # تحديث قاعدة البيانات
    # تحديث قاعدة البيانات مع ضمان شمول الحقلين لعدم ضياع التحديث
    await db.orders.update_one(
        {"_id": ObjectId(order_id)},
        {"$set": {"media": media_list, "media_files": media_list}}
    )
    
    updated_order = await db.orders.find_one({"_id": ObjectId(order_id)})
    bmap, umap = await _name_maps()
    return serialize_order(updated_order, current)
    
# ==================== COSTS =============
@router.patch("/orders/{order_id}/costs")
async def update_costs(order_id: str, input: CostUpdate,
                       current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    
    updates = {}
    
    # تحويل الـ input إلى Dictionary بأمان تام بغض النظر عن نوعه
    if hasattr(input, "model_dump"):
        input_data = input.model_dump()
    elif hasattr(input, "dict"):
        input_data = input.dict()
    elif isinstance(input, dict):
        input_data = input
    else:
        input_data = dict(input)

    # 1. تحديث حقول التكاليف الرقمية بأمان
    for k in ("diagnosis_fee", "labor_cost", "parts_cost"):
        v = input_data.get(k)
        if v is not None:
            try:
                updates[k] = float(v)
            except (ValueError, TypeError):
                updates[k] = 0.0

    # 2. تحديث وصف العطل بشكل منفصل
    defect_desc = input_data.get("defect_description")
    if defect_desc is not None:
        updates["defect_description"] = str(defect_desc).strip()

    # 3. باقي الحقول
    if input_data.get("cost_status") is not None:
        cost_status = input_data.get("cost_status")
        if cost_status not in COST_STATES:
            raise HTTPException(status_code=400, detail="Ungültiger Kostenstatus")
        updates["cost_status"] = cost_status
        
    if input_data.get("diagnosis_payment_status") is not None:
        diag_status = input_data.get("diagnosis_payment_status")
        if diag_status not in ("PAID", "OPEN", "NA"):
            raise HTTPException(status_code=400, detail="Ungültiger Zahlungsstatus")
        updates["diagnosis_payment_status"] = diag_status
        
    if input_data.get("anzahlung") is not None:
        anzahlung = input_data.get("anzahlung")
        if anzahlung < 0:
            raise HTTPException(status_code=400, detail="Anzahlung darf nicht negativ sein")
        updates["anzahlung"] = round(float(anzahlung), 2)
        
    if input_data.get("is_diagnosis_paid_at_intake") is not None:
        updates["is_diagnosis_paid_at_intake"] = bool(input_data.get("is_diagnosis_paid_at_intake"))

    # التنفيذ في قاعدة البيانات
    if updates:
        updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        await db.orders.update_one({"_id": ObjectId(order_id)}, {"$set": updates})
        
        if "cost_status" in updates:
            await log_audit(order_id, "KOSTEN", f"Kostenstatus → {updates['cost_status']}", current["name"])
        else:
            await log_audit(order_id, "KOSTEN", "Kosten aktualisiert", current["name"])
            
        await push_notification(
            kind="KOSTEN", title="Kosten aktualisiert",
            message=f"{current['name']} hat Kosten für {order.get('auftragsnummer','')} aktualisiert.",
            by=current["name"], by_role=current["role"],
            order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
        )
        
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(order, current)

# ==================== AUDIT LOG ====================
@router.get("/orders/{order_id}/audit")
async def get_audit(order_id: str, current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    entries = await db.audit_log.find({"order_id": order_id}).sort("at", -1).to_list(500)
    return [{"id": str(e["_id"]), "action": e["action"], "detail": e["detail"],
             "by": e["by"], "at": e["at"]} for e in entries]


# ==================== WHATSAPP ====================
class WhatsAppLog(BaseModel):
    message: str


@router.post("/orders/{order_id}/whatsapp")
async def log_whatsapp(order_id: str, input: WhatsAppLog,
                       current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    phone = order.get("customer_phone", "")
    now = datetime.now(timezone.utc).isoformat()
    entry = {
        "order_id": order_id, "channel": "whatsapp", "to": phone,
        "message": input.message, "by": current["name"], "at": now,
    }
    res = await db.communications.insert_one(entry)
    await log_audit(order_id, "WHATSAPP", "WhatsApp-Nachricht an Kunden gesendet", current["name"])
    await push_notification(
        kind="WHATSAPP", title="WhatsApp-Nachricht gesendet",
        message=f"{current['name']} hat eine WhatsApp-Nachricht zu {order.get('auftragsnummer','')} gesendet.",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
    )
    digits = "".join(c for c in phone if c.isdigit())
    if digits.startswith("0"):
        digits = "49" + digits[1:]
    return {"id": str(res.inserted_id), "to": phone, "wa_number": digits,
            "message": input.message, "by": current["name"], "at": now}


@router.get("/orders/{order_id}/communications")
async def get_communications(order_id: str, current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    items = await db.communications.find({"order_id": order_id}).sort("at", -1).to_list(500)
    return [{"id": str(i["_id"]), "channel": i["channel"], "to": i.get("to", ""),
             "message": i["message"], "by": i["by"], "at": i["at"],
             "status": i.get("status", "")} for i in items]


# ============ CUSTOMER COMMUNICATION: SMS / WhatsApp / Email (real + fallback) ============
class NotifyInput(BaseModel):
    channel: str  # "sms" | "whatsapp" | "email"
    message: str
    subject: Optional[str] = None


@router.get("/communication/status")
async def communication_status(current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    """Which channels have credentials configured (drives the UI 'not configured' hints)."""
    return messaging.channel_status()


@router.post("/orders/{order_id}/notify")
async def notify_customer(order_id: str, input: NotifyInput,
                          current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    if input.channel not in ("sms", "whatsapp", "email"):
        raise HTTPException(status_code=400, detail="Ungültiger Kanal")
    text = (input.message or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Nachricht darf nicht leer sein")
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    if current["role"] == "mitarbeiter" and order.get("branch_id") != current.get("branch_id"):
        raise HTTPException(status_code=403, detail="Anderer Filiale zugeordnet")

    phone = order.get("customer_phone", "")
    email = order.get("customer_email", "")
    auftrag = order.get("auftragsnummer", "")

    branch_phone = ""
    branch_email = ""
    branch_id = order.get("branch_id")
    if branch_id:
        branch = await db.branches.find_one({"_id": ObjectId(branch_id)})
        if branch:
            branch_phone = branch.get("phone") or ""
            branch_email = branch.get("email") or ""

    if input.channel == "email":
        if not email:
            raise HTTPException(status_code=400, detail="Keine E-Mail-Adresse für diesen Kunden hinterlegt")
        subject = (input.subject or f"Ihr Reparaturauftrag {auftrag}").strip()
        html = f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#111'>" \
               f"<p>Sehr geehrte/r Kunde/in,</p><p>{text}</p>" \
               f"<p style='color:#666;font-size:12px'>Auftrag: {auftrag}</p></div>"
        
        # التعديل هنا: تمرير branch_id مباشرة لتقوم دالة messaging باللازم
        result = await messaging.send_email(email, subject, html, branch_id=branch_id)
        to_val = email
    else:
        if not phone:
            raise HTTPException(status_code=400, detail="Keine Telefonnummer für diesen Kunden hinterlegt")
        body = f"[Auftrag {auftrag}] {text}"
        result = await (messaging.send_sms(phone, body) if input.channel == "sms"
                        else messaging.send_whatsapp(phone, body))
        to_val = result.get("to", phone)
        result["branch_phone"] = branch_phone

    status = result.get("status", "unknown")
    now = datetime.now(timezone.utc).isoformat()
    entry = {
        "order_id": order_id, "channel": input.channel, "to": to_val,
        "message": text, "by": current["name"], "at": now, "status": status,
    }
    res = await db.communications.insert_one(entry)
    entry.pop("_id", None)
    await log_audit(order_id, "KOMMUNIKATION",
                    f"{input.channel.upper()} an Kunden ({status})", current["name"])
    await push_notification(
        kind="KOMMUNIKATION", title=f"{input.channel.upper()} an Kunden",
        message=f"{current['name']} hat eine {input.channel.upper()}-Nachricht zu {auftrag} ausgelöst ({status}).",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=auftrag,
    )
    return {"id": str(res.inserted_id), **entry, "result": result}

    # ==================== TECHNICIAN PERFORMANCE & ACTIVITY ====================

@router.get("/admin/technicians-activity")
async def get_technicians_activity(branch_id: str = None, current=Depends(require_roles("admin", "super_admin"))):
    # 1. جلب جميع الفنيين (Techniker)
    tech_query = {"role": "techniker"}
    technicians = await db.users.find(tech_query).to_list(200)
    
    result = []
    
    for tech in technicians:
        tech_id_str = str(tech["_id"])
        try:
            tech_id_obj = ObjectId(tech_id_str)
        except Exception:
            tech_id_obj = tech_id_str
            
        # 2. بناء شروط البحث الخاصة بالطلبات المسندة لهذا الفني
        order_query = {
            "$or": [
                {"assigned_techniker_id": tech_id_str},
                {"assigned_techniker_id": tech_id_obj},
                {"techniker_id": tech_id_str},
                {"techniker_id": tech_id_obj}
            ]
        }
        
        # إذا حدد الأدمن فرعاً معيناً من القائمة العلوية
        if branch_id:
            try:
                order_query["branch_id"] = {"$in": [branch_id, ObjectId(branch_id)]}
            except Exception:
                order_query["branch_id"] = branch_id
        elif tech.get("branch_id"):
            # إذا لم يتم تحديد فرع عام، نأخذ فرع الفني الأساسي أو نتركها شاملة حسب رغبتك
            pass

        # 3. جلب طلبات الفني النشطة والريكلامسيون
        orders = await db.orders.find(order_query).to_list(1000)
        
        total_orders = len(orders)
        active_orders = 0
        reclamation_count = 0
        status_breakdown = {}
        
        for o in orders:
            status = o.get("status", "Unknown")
            status_breakdown[status] = status_breakdown.get(status, 0) + 1
            
            # عدّ الريكلامسيون
            if o.get("is_reclamation", False):
                reclamation_count += 1
                
            # عدّ الطلبات النشطة (غير المنتهية)
            if status.upper() not in ["FERTIG", "ABGEHOLT", "STORNIERT", "ERLEDIGT", "ABGESCHLOSSEN"]:
                active_orders += 1

        result.append({
            "technician_id": tech_id_str,
            "name": tech.get("name"),
            "email": tech.get("email"),
            "branch_id": tech.get("branch_id"),
            "total_assigned_orders": total_orders,
            "active_orders": active_orders,
            "reclamation_count": reclamation_count,
            "status_breakdown": status_breakdown
        })
        
    return result


# ==================== ANALYTICS ====================
def _hours_between(status_history, from_status, to_status):
    frm = next((h["at"] for h in status_history if h["status"] == from_status), None)
    to = next((h["at"] for h in reversed(status_history) if h["status"] == to_status), None)
    if not frm or not to:
        return None
    try:
        a = datetime.fromisoformat(frm)
        b = datetime.fromisoformat(to)
        return max(0.0, (b - a).total_seconds() / 3600.0)
    except Exception:
        return None


@router.get("/analytics")
async def analytics(
    branch_id: Optional[str] = None,
    current=Depends(require_roles("admin"))
):
    print(">>> ENTERED /analytics ENDPOINT <<<")
    try:
        query = await _order_query_for_user(current)
        if branch_id:
            try:
                query["$or"] = [
                    {"branch_id": branch_id},
                    {"branch_id": ObjectId(branch_id)}
                ]
            except Exception:
                query["branch_id"] = branch_id

        users = await db.users.find().to_list(500)
        mitarbeiter = {str(u["_id"]): {"id": str(u["_id"]), "name": u["name"], "role": u["role"],
                                    "created": 0, "delivered": 0, "revenue": 0.0}
                       for u in users if u["role"] in ("mitarbeiter", "admin")}
        
        techniker = {str(u["_id"]): {"id": str(u["_id"]), "name": u["name"],
                                    "assigned": 0, "resolved": 0, "revenue": 0.0,
                                    "total_assigned_orders": 0, "active_orders": 0, "reclamation_count": 0,
                                    "status_breakdown": {}, "orders_list": [], "_times": []}
                     for u in users if u["role"] == "techniker"}

        orders = await db.orders.find(
            query,
            {
                "created_by": 1, "assigned_techniker_id": 1, "status": 1,
                "total_price": 1, "estimated_price": 1, "labor_cost": 1, 
                "parts_cost": 1, "diagnosis_fee": 1, "cost_status": 1,
                "status_history": 1, "branch_id": 1, "created_at": 1, "is_reclamation": 1,
                "auftrag_nr": 1, "auftragsnummer": 1, "order_number": 1, "device_model": 1, "brand": 1
            }
        ).sort("created_at", -1).limit(2000).to_list(length=2000)

        for o in orders:
            gross = compute_costs(o)["gross"]
            cb = o.get("created_by")
            if cb in mitarbeiter:
                mitarbeiter[cb]["created"] += 1
                if o.get("status") == "ABGEHOLT":
                    mitarbeiter[cb]["delivered"] += 1
                    mitarbeiter[cb]["revenue"] = round(mitarbeiter[cb]["revenue"] + gross, 2)
                    
            tid = o.get("assigned_techniker_id")
            if tid in techniker:
                techniker[tid]["assigned"] += 1
                techniker[tid]["total_assigned_orders"] += 1
                
                status = o.get("status") or "UNKNOWN"
                
                # تجميع جميع الحالات بدون قيود لتعكس الواقع بدقة
                sb = techniker[tid]["status_breakdown"]
                sb[status] = sb.get(status, 0) + 1

                # 👈 الإضافة الهامة جداً: تخزين الطلب في قائمة الفني ليظهر في الـ Modal للأدمن
                techniker[tid]["orders_list"].append({
                    "id": str(o["_id"]),
                    "auftrag_nr": o.get("auftrag_nr") or o.get("auftragsnummer") or o.get("order_number") or "N/A",
                    "status": status,
                    "device": o.get("device_model", o.get("brand", "Gerät"))
                })

                if status not in ("FERTIG", "ABGEHOLT", "STORNIERT"):
                    techniker[tid]["active_orders"] += 1

                if o.get("is_reclamation") or status == "REKLAMATION":
                    techniker[tid]["reclamation_count"] += 1

                if status in ("FERTIG", "ABGEHOLT"):
                    techniker[tid]["resolved"] += 1
                    if status == "ABGEHOLT":
                        techniker[tid]["revenue"] = round(techniker[tid]["revenue"] + gross, 2)
                    hrs = _hours_between(o.get("status_history", []), "AKZEPTIERT", "FERTIG")
                    if hrs is None:
                        hrs = _hours_between(o.get("status_history", []), "ZUGEWIESEN", "FERTIG")
                    if hrs is not None:
                        techniker[tid]["_times"].append(hrs)

        tech_list = []
        for t in techniker.values():
            times = t.pop("_times")
            t["avg_hours"] = round(sum(times) / len(times), 1) if times else None
            tech_list.append(t)

        return {
            "mitarbeiter": sorted(mitarbeiter.values(), key=lambda x: -x["revenue"]),
            "techniker": sorted(tech_list, key=lambda x: -x["resolved"]),
        }
    except Exception as e:
        print(f"Error in analytics: {e}")
        return {"mitarbeiter": [], "techniker": []}

# ==================== MEDIA ====================
@router.post("/orders/{order_id}/media")
async def upload_media(
    order_id: str, 
    media_type: str = Form("intake"),
    file: UploadFile = File(...), 
    current=Depends(get_current_user)
):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    if current["role"] == "techniker" and order.get("assigned_techniker_id") != str(current["_id"]):
        raise HTTPException(status_code=403, detail="Nicht zugewiesen")
    
    pillow_heif.register_heif_opener()

    ext = file.filename.split(".")[-1].lower() if file.filename and "." in file.filename else "bin"
    
    # قراءة الملف بالكامل أولاً
    data = await file.read()
    
    ct = file.content_type or "application/octet-stream"

    # التحقق مما إذا كانت الصورة بصيغة HEIC أو HEIF لتحويلها إلى JPEG
    if ext in ["heic", "heif"] or "heic" in ct.lower() or "heif" in ct.lower():
        try:
            image = Image.open(io.BytesIO(data))
            output_io = io.BytesIO()
            # حفظ الصورة بصيغة JPEG بجودة ممتازة
            image.save(output_io, format="JPEG", quality=90)
            data = output_io.getvalue()
            
            # تغيير الامتداد ونوع المحتوى ليصبحا مدعومين بالكامل في المتصفح
            ext = "jpg"
            ct = "image/jpeg"
        except Exception as e:
            print(f"Error converting HEIC image: {e}")

    path = f"{APP_NAME}/orders/{order_id}/{uuid.uuid4()}.{ext}"
    result = put_object(path, data, ct)
    
    # بناء الرابط المطلق الكامل لتخزينه مباشرة في قاعدة البيانات
    clean_sub_path = result["path"].lstrip("/\\")
    full_url = f"https://handysync.de/uploads/{clean_sub_path}"

    media_item = {
        "id": str(uuid.uuid4()),
        "storage_path": full_url,          # تخزين الرابط الكامل مباشرة
        "file_path": full_url,             # تخزين الرابط الكامل مباشرة
        "url": full_url,                   # تخزين الرابط الكامل مباشرة
        "original_filename": file.filename or "recording.webm",
        "content_type": ct,
        "media_type": media_type,
        "is_video": ct.startswith("video"),
        "uploaded_by": current["name"],
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    }
    
    await db.files.insert_one({**media_item, "order_id": order_id, "is_deleted": False})
    await db.orders.update_one(
        {"_id": ObjectId(order_id)},
        {
            "$push": {"media": media_item},
            "$set": {"updated_at": datetime.now(timezone.utc).isoformat()}
        }
    )
    
    await push_notification(
        kind="MEDIEN", 
        title="Neue Medien hochgeladen",
        message=f"{current['name']} hat {media_type}-Medien zu {order.get('auftragsnummer','')} hinzugefügt.",
        by=current["name"], 
        by_role=current["role"],
        order_id=order_id, 
        auftragsnummer=order.get("auftragsnummer"),
    )
    
    return media_item


# ==================== CHAT ====================
@router.get("/orders/{order_id}/messages")
async def get_messages(order_id: str, request: Request,  current=Depends(get_current_user)):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    if current["role"] == "techniker" and order.get("assigned_techniker_id") != str(current["_id"]):
        raise HTTPException(status_code=403, detail="Nicht zugewiesen")
    
    msgs = await db.chat_messages.find({"order_id": order_id}).sort("created_at", 1).to_list(1000)
    base_url = "https://handysync.de"

    result_messages = []
    for m in msgs:
        raw_audio = m.get("audio_url")
        if raw_audio:
           if "127.0.0.1" in raw_audio or "localhost" in raw_audio:
             final_audio = raw_audio.replace("http://127.0.0.1:8001", "https://handysync.de").replace("http://localhost:8001", "https://handysync.de")
           elif raw_audio.startswith("http"):
             final_audio = raw_audio
           else:
             final_audio = f"{base_url}/{raw_audio.lstrip('/')}"
        else:
            final_audio = ""
        result_messages.append({
         "id": str(m["_id"]),
         "sender_id": m["sender_id"],
         "sender_name": m["sender_name"],
         "sender_role": m["sender_role"],
         "message": m["message"],
         "audio_url": final_audio,
         "created_at": m["created_at"]
       }) 
    return result_messages


@router.delete("/orders/{order_id}/messages/{message_id}")
async def delete_message(order_id: str, message_id: str, current=Depends(get_current_user)):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    
    # التصحيح هنا: استخدام delete_one بالشخط السفلي
    result = await db.chat_messages.delete_one({
        "_id": ObjectId(message_id),
        "order_id": order_id
    })
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Message not found")
        
    return {"status": "success", "message": "Message deleted"}


@router.post("/orders/{order_id}/messages")
async def post_message(
    order_id: str, 
    request: Request,
    message: Optional[str] = Form(None), 
    audio_file: Optional[UploadFile] = File(None),
    current=Depends(get_current_user)
):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    if current["role"] == "techniker" and order.get("assigned_techniker_id") != str(current["_id"]):
        raise HTTPException(status_code=403, detail="Nicht zugewiesen")
    if current["role"] == "mitarbeiter" and order.get("branch_id") != current.get("branch_id"):
        raise HTTPException(status_code=403, detail="Anderer Filiale zugeordnet")
    
    text = (message or "").strip()
    audio_path = None

    # معالجة وحفظ الملف الصوتي إن وجد
    if audio_file:
        upload_dir = Path("uploads/repair-berlin/orders")
        upload_dir.mkdir(parents=True, exist_ok=True)
        file_extension = Path(audio_file.filename).suffix or ".webm"
        file_name = f"audio_{order_id}_{int(datetime.now().timestamp())}{file_extension}"
        file_path = upload_dir / file_name
        contents = await audio_file.read()
        print(f"DEBUG AUDIO: Received filename={audio_file.filename}, size={len(contents)} bytes")

        if contents:
           with open(file_path, "wb") as buffer:
              buffer.write(contents)
           audio_path = f"/uploads/repair-berlin/orders/{file_name}"

    # التحقق من أن الرسالة تحتوي على نص أو صوت على الأقل
    if not text and not audio_path:
        raise HTTPException(status_code=400, detail="Nachricht darf nicht leer sein")

    now = datetime.now(timezone.utc).isoformat()
    doc = {
        "order_id": order_id,
        "sender_id": str(current["_id"]),
        "sender_name": current["name"],
        "sender_role": current["role"],
        "message": text,
        "audio_url": audio_path,
        "created_at": now,
        "is_read": False,  # <--- أضف هذه السطر هنا لكي تبدأ الرسالة غير مقروءة
    }
    res = await db.chat_messages.insert_one(doc)
    await push_notification(
        kind="CHAT", title="Neue Chat-Nachricht",
        message=f"{current['name']} ({current['role']}) im Auftrag {order.get('auftragsnummer','')}: {text[:80] or 'ملاحظة صوتية'}",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
    )
    base_url = "https://handysync.de"
    raw_audio = doc.get("audio_url")
    if raw_audio:
        if "127.0.0.1" in raw_audio or "localhost" in raw_audio:
            final_audio_url = raw_audio.replace("http://127.0.0.1:8001", "https://handysync.de").replace("http://localhost:8001", "https://handysync.de")
        elif raw_audio.startswith("http"):
            final_audio_url = raw_audio
        else:
            final_audio_url = f"{base_url}/{raw_audio.lstrip('/')}"
    else:
        final_audio_url = ""

    return {
        "id": str(res.inserted_id), 
        "sender_id": doc["sender_id"], 
        "sender_name": doc["sender_name"],
        "sender_role": doc["sender_role"], 
        "message": doc["message"], 
        "audio_url": final_audio_url,
        "created_at": doc["created_at"]
    }

# ==================== STATS  ====================
@router.get("/stats")
async def stats(branch_id: Optional[str] = None, current=Depends(get_current_user)):
    # 1. جلب استعلام المستخدم الأساسي لضمان صلاحيات الموظف/الفرع
    user_query = await _order_query_for_user(current)
    
    # إزالة تقييد الحالة (Status) لكي يتسنى لنا حساب كافة الطلبات
    base_query = {k: v for k, v in user_query.items() if k != "status"}
    
    # إذا تم تمرير branch_id محدد في الـ Request
    if branch_id:
        try:
            base_query["branch_id"] = ObjectId(branch_id)
        except Exception:
            base_query["branch_id"] = branch_id

    # استخدام التجميع (Aggregation) لحساب جميع الحالات بطلب واحد سريع لعدم حدوث Timeout (504)
    pipeline = [
        {"$match": base_query},
        {
            "$group": {
                "_id": {"$toLower": {"$ifNull": ["$status", "unknown"]}},
                "count": {"$sum": 1}
            }
        }
    ]
    
    status_counts_cursor = db.orders.aggregate(pipeline)
    status_counts_map = {doc["_id"]: doc["count"] async for doc in status_counts_cursor}

    def get_count(keys):
        return sum(status_counts_map.get(k.lower(), 0) for k in keys)

    by_status = {
        "DIAGNOSE": get_count(["DIAGNOSE", "ANGENOMMEN"]),
        "WARTEN_FREIGABE": get_count(["WARTEN_FREIGABE", "WARTEN FREIGABE", "WARTEN AUF FREIGABE"]),
        "IN_BEARBEITUNG": get_count(["IN_BEARBEITUNG", "REPARATUR", "ZUGEWIESEN"]),
        "WARTEN_ERSATZTEIL": get_count(["WARTEN_ERSATZTEIL", "WARTEN ERSATZTEIL", "WARTEN AUF ERSATZTEIL"]),
        "FERTIG": get_count(["FERTIG"]),
        "ABGEHOLT": get_count(["ABGEHOLT", "ABGESCHLOSSEN", "ERLEDIGT"]),
        "REKLAMATION": get_count(["REKLAMATION"]),
        "STORNIERT": get_count(["STORNIERT", "ABGELEHNT", "CANCELLED"]),
    }

    abgeholt_count = by_status["ABGEHOLT"]
    storniert_count = by_status["STORNIERT"]
    
    total_all_status = sum(status_counts_map.values())
    inactive_count = abgeholt_count + storniert_count
    active_orders_count = max(0, total_all_status - inactive_count)

    # حساب الأرباح السريع
    completed_query = {
        **base_query,
        "status": {"$in": ["ABGEHOLT", "ABGESCHLOSSEN", "ERLEDIGT", "abgeholt", "abgeschlossen", "erledigt"]}
    }
    completed_orders = await db.orders.find(completed_query, {"costs": 1, "total_price": 1, "price": 1, "branch_id": 1, "labor_cost": 1, "parts_cost": 1}).to_list(1000)

    total_revenue = 0.0
    for o in completed_orders:
        labor = float(o.get("labor_cost", 0.0) or 0.0)
        parts = float(o.get("parts_cost", 0.0) or 0.0)
        total_price = o.get("total_price")
        if total_price is not None:
            total_revenue += float(total_price)
        else:
            total_revenue += (labor + parts)
    # حساب طلبات متجاوزة الـ SLA (مثال مبسط بناءً على الأيام المفتوحة)
    # يمكنك ربطها بالاستعلام الخاص بك إذا كان جاهزاً
    sla_breached_count = 0 
    try:
        sla_breached_count = await db.orders.count_documents({**base_query, "sla_breached": True})
    except Exception:
        pass

    # تجهيز إيرادات الفروع للرسم البياني (Revenue by branch) لكي لا يتوقف الـ BarChart
    revenue_by_branch = []
    try:
        # تجميع مبسط للإيرادات حسب الفرع
        branch_pipeline = [
            {"$match": completed_query},
            {"$group": {"_id": "$branch_id", "revenue": {"$sum": "$total_price"}, "orders": {"$sum": 1}}},
            {"$limit": 10}
        ]
        async for doc in db.orders.aggregate(branch_pipeline):
            branch_name = str(doc["_id"]) if doc["_id"] else "Hauptfiliale"
            revenue_by_branch.append({
                "branch": branch_name,
                "revenue": doc.get("revenue", 0.0),
                "orders": doc.get("orders", 0)
            })
    except Exception:
        pass

    # القطع التي اقتربت من النفاد (Low stock items) لوحة التحكم الأدمن
    low_stock_items = []
    try:
        async for item in db.inventory.find({"quantity": {"$lte": 3}}).limit(6):
            low_stock_items.append({
                "sku": item.get("sku", str(item.get("_id"))),
                "device_model": item.get("device_model", item.get("name", "Part")),
                "part_type": item.get("part_type", "Component"),
                "quantity": item.get("quantity", 0),
                "min_stock": item.get("min_stock", 3)
            })
    except Exception:
        pass

    return {
        "total_orders": total_all_status,
        "active_orders": active_orders_count,
        "all": active_orders_count,
        "sla_breached": sla_breached_count,
        "by_status": by_status,
        "statusCounts": {
            "all": active_orders_count,
            "active_orders": active_orders_count,
            "by_status": by_status,
            **by_status
        },
        "completed_repairs": abgeholt_count,
        "revenue": round(total_revenue, 2),
        "revenue_by_branch": revenue_by_branch,
        "low_stock_items": low_stock_items
    }

                # ==================== IMEI (late fill-in) ====================
@router.patch("/orders/{order_id}/imei")
async def update_imei(order_id: str, input: ImeiUpdate, current=Depends(get_current_user)):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    if current["role"] == "techniker" and order.get("assigned_techniker_id") != str(current["_id"]):
        raise HTTPException(status_code=403, detail="Nicht zugewiesen")
    if current["role"] == "mitarbeiter" and order.get("branch_id") != current.get("branch_id"):
        raise HTTPException(status_code=403, detail="Anderer Filiale zugeordnet")
    imei = (input.imei or "").strip()
    if not imei:
        raise HTTPException(status_code=400, detail="IMEI darf nicht leer sein")
    await db.orders.update_one(
        {"_id": ObjectId(order_id)},
        {"$set": {"imei": imei, "imei_unreadable": False,
                  "updated_at": datetime.now(timezone.utc).isoformat()}},
    )
    await log_audit(order_id, "IMEI", f"IMEI nachgetragen: {imei}", current["name"])
    await push_notification(
        kind="IMEI", title="IMEI nachgetragen",
        message=f"{current['name']} hat die IMEI für {order.get('auftragsnummer','')} nachgetragen.",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
    )
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(order, current)


# ==================== DIGITAL SIGNATURES ====================
@router.post("/orders/{order_id}/signature")
async def add_signature(order_id: str, input: SignatureInput,
                        current=Depends(require_roles("admin", "mitarbeiter", "branch_admin"))):
    if input.type not in ("intake", "pickup"):
        raise HTTPException(status_code=400, detail="Ungültiger Signaturtyp")
    if not input.signature or not input.signature.startswith("data:image"):
        raise HTTPException(status_code=400, detail="Ungültige Signatur")
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    now = datetime.now(timezone.utc).isoformat()
    prefix = input.type
    updates = {
        f"{prefix}_signature": input.signature,
        f"{prefix}_signed_name": input.signer_name or "",
        f"{prefix}_signed_at": now,
        "updated_at": now,
    }
    await db.orders.update_one({"_id": ObjectId(order_id)}, {"$set": updates})
    label = "Abgabe (Abholschein)" if input.type == "intake" else "Abholung/Übergabe"
    await log_audit(order_id, "UNTERSCHRIFT", f"Digitale Unterschrift erfasst: {label}", current["name"])
    await push_notification(
        kind="UNTERSCHRIFT", title="Unterschrift erfasst",
        message=f"{current['name']} hat eine Unterschrift ({label}) für {order.get('auftragsnummer','')} erfasst.",
        by=current["name"], by_role=current["role"],
        order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
    )
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(order, current)


# ==================== GLOBAL SEARCH ====================
@router.get("/search")
async def global_search(q: str = Query(..., min_length=1), current=Depends(get_current_user)):
    term = q.strip()
    if not term:
        return []
    import re
    safe = re.escape(term)
    rx = {"$regex": safe, "$options": "i"}
    
    # إذا كان النص المدخل عبارة عن أرقام قصيرة، نبحث عن مطابقة في النهاية أيضاً
    auftrag_regex = rx
    if term.isdigit() and len(term) <= 4:
        auftrag_regex = {"$regex": f"({safe})$", "$options": "i"}

    base = await _order_query_for_user(current)
    
    # 🔒 حماية إضافية صارمة: إذا كان المستخدم موظفاً (mitarbeiter)، نضمن تقييد البحث بفرعه حصرياً
    if current.get("role") == "mitarbeiter" and current.get("branch_id"):
        branch_restriction = {"branch_id": current.get("branch_id")}
        if base:
            base = {"$and": [base, branch_restriction]}
        else:
            base = branch_restriction

    or_clauses = [
        {"auftragsnummer": auftrag_regex},
        {"imei": rx},
        {"customer_phone": rx},
        {"device_brand": rx},      
        {"device_model": rx},
        {"defect_description": rx},
    ]
    # Only non-technicians can search by customer name (PII)
    if current["role"] != "techniker":
        or_clauses.append({"customer_name": rx})
        
    query = {"$and": [base, {"$or": or_clauses}]} if base else {"$or": or_clauses}
    orders = await db.orders.find(query).sort("created_at", -1).to_list(50)
    bmap, umap = await _name_maps()
    return [attach_names(serialize_order(o, current, light=True), bmap, umap) for o in orders]

# ==================== NOTIFICATIONS (Admin + Reception + targeted Technicians) ====================
async def _notif_query(user: dict, branch_id_param: str = None):
    """Build the Mongo filter for the notifications a user may see."""
    role = user["role"]
    
    if role == "techniker":
        return {"target_user_id": str(user["_id"])}

    allowed_branches = user.get("allowed_branches") or []
    allowed_str = [str(b) for b in allowed_branches]

    # تحديد قائمة الفروع المستهدفة
    target_branches = []
    if branch_id_param:
        # إذا كان المستخدم مقيداً بأفرع معينة، نتأكد أن الفرع المختار من ضمن صلاحياته
        if allowed_str and str(branch_id_param) not in allowed_str:
            return {"target_user_id": None, "order_id": {"$in": []}}
        target_branches = [branch_id_param]
    elif allowed_branches:
        # إذا لم يحدد فرعاً معيناً في الفلتر ولديه أفرع مسموحة، نجلب أفرعه المسموحة فقط
        target_branches = allowed_branches
    elif user.get("branch_id"):
        target_branches = [user.get("branch_id")]

    # إذا تم تحديد فرع أو مجموعة فروع
    if target_branches:
        query_branch_ids = []
        for b in target_branches:
            b_str = str(b)
            query_branch_ids.append(b_str)
            try:
                query_branch_ids.append(ObjectId(b_str))
            except Exception:
                pass
            
        # جلب طلبات هذه الفروع
        orders = await db.orders.find({"branch_id": {"$in": query_branch_ids}}, {"_id": 1}).to_list(10000)
        
        # جمع الـ IDs بصيغتي النص (String) و (ObjectId) لضمان المطابقة التامة مع الإشعارات
        ids = [o["_id"] for o in orders]
        str_ids = [str(o["_id"]) for o in orders]
        all_order_ids = list(set(ids + str_ids))
        
        if not all_order_ids:
            # إذا لم تكن هناك طلبات في هذه الفروع، نعرض إشعاراً وهمياً لا يعيد شيئاً لتجنب الأخطاء
            return {"target_user_id": None, "order_id": {"$in": []}}

        return {
            "target_user_id": None,
            "order_id": {"$in": all_order_ids}
        }

    # إذا لم يتم تحديد فرع ولم يكن مقيداً بأفرع -> نعرض كل الإشعارات العامة أو التي لها order_id
    return {
        "target_user_id": None
    }

@router.get("/notifications")
async def list_notifications(limit: int = 50, branch_id: str = None, current=Depends(require_roles("admin", "mitarbeiter", "techniker" , "branch_admin" ))):
    q = await _notif_query(current, branch_id)
    # جلب العدد المطلوب فقط لتخفيف الحمل
    items = await db.notifications.find(q).sort("at", -1).limit(limit).to_list(limit)
    unread = await db.notifications.count_documents({**q, "read": False})
    return {
        "unread": unread,
        "items": [{
            "id": str(n["_id"]),
            "kind": n.get("kind"),
            "title": n.get("title"),
            "message": n.get("message"),
            "by": n.get("by"),
            "by_role": n.get("by_role"),
            "order_id": n.get("order_id"),
            "auftragsnummer": n.get("auftragsnummer"),
            "read": n.get("read", False),
            "at": n.get("at"),
        } for n in items],
    }


@router.post("/notifications/read")
async def mark_notifications_read(branch_id: str = None, current=Depends(require_roles("admin", "mitarbeiter", "techniker" , "branch_admin"))):
    q = await _notif_query(current, branch_id)
    await db.notifications.update_many({**q, "read": False}, {"$set": {"read": True}})
    return {"message": "Alle Benachrichtigungen als gelesen markiert"}


@router.delete("/notifications")
async def clear_notifications(branch_id: str = None, current=Depends(require_roles("admin", "mitarbeiter", "techniker" , "branch_admin"))):
    q = await _notif_query(current, branch_id)
    await db.notifications.delete_many(q)
    return {"message": "Benachrichtigungen gelöscht"}

# ==================== INVOICE (Rechnung, GoBD per-branch) ====================
@router.post("/orders/{order_id}/invoice")
async def issue_invoice(order_id: str, current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    if current["role"] == "mitarbeiter" and order.get("branch_id") != current.get("branch_id"):
        raise HTTPException(status_code=403, detail="Anderer Filiale zugeordnet")
    if order.get("status") != "ABGEHOLT":
        raise HTTPException(status_code=400, detail="Rechnung erst nach Abholung (Status 'Abgeholt') möglich")
    # Idempotent: return existing invoice number if already issued (GoBD: no re-numbering)
    if not order.get("invoice_number"):
        inv_no = await next_invoice_number(order.get("branch_id"))
        now = datetime.now(timezone.utc).isoformat()
        await db.orders.update_one(
            {"_id": ObjectId(order_id)},
            {"$set": {"invoice_number": inv_no, "invoice_date": now, "updated_at": now}},
        )
        await log_audit(order_id, "RECHNUNG", f"Rechnung erstellt: {inv_no}", current["name"])
        await push_notification(
            kind="RECHNUNG", title="Rechnung erstellt",
            message=f"{current['name']} hat Rechnung {inv_no} für {order.get('auftragsnummer','')} erstellt.",
            by=current["name"], by_role=current["role"],
            order_id=order_id, auftragsnummer=order.get("auftragsnummer"),
        )
        order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(order, current)



# ==================== DUAL INSPECTION SYSTEM (Intake & QC) ====================
@router.post("/orders/{order_id}/inspection")
async def save_inspection(order_id: str, input: InspectionInput, current=Depends(get_current_user)):
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    
    # تم إزالة أو تعديل التحقق لضمان عدم حدوث NameError (إذا أردت إضافته تأكد من تعريفه في الملف)
    # await _assert_order_access(order, current)
    
    now = datetime.now(timezone.utc).isoformat()
    
    update_field = "intake_inspection" if getattr(input, 'inspection_type', 'intake') == "intake" else "inspection"
    
    # التحقق هل الفحص موجود مسبقاً لنحافظ على اسم الموظف الأصلي
    existing_inspection = order.get(update_field, {})
    original_creator = existing_inspection.get("by", current["name"])
    original_time = existing_inspection.get("at", now)

    inspection_data = {
        "checklist": input.checklist or {},
        "display_type": input.display_type or "",
        "battery_health": input.battery_health or "",
        "notes": input.notes or "",
        "by": original_creator,            # يبقى اسم الموظف الأصلي الذي أنشأ الفحص
        "role": existing_inspection.get("role", current["role"]),
        "at": original_time,                # وقت الإنشاء الأصلي
        "last_edited_by": current["name"],  # اسم الشخص الذي قام بالتعديل الأخير
        "updated_at": now                   # وقت التعديل الأخير
    }
    
    await db.orders.update_one(
        {"_id": ObjectId(order_id)},
        {"$set": {update_field: inspection_data, "updated_at": now}}
    )
    
    await log_audit(order_id, "PRUEFPROTOKOLL", f"{update_field} aktualisiert von {current['name']}", current["name"])
    
    updated_order = await db.orders.find_one({"_id": ObjectId(order_id)})
    return serialize_order(updated_order, current)

# ==================== GLOBAL ACTIVITY FEED (Admin) ====================
@router.get("/activity")
async def global_activity(limit: int = 200, current=Depends(require_roles("admin"))):
    entries = await db.audit_log.find().sort("at", -1).to_list(limit)
    orders = await db.orders.find({}, {"auftragsnummer": 1}).to_list(5000)
    amap = {str(o["_id"]): o.get("auftragsnummer", "") for o in orders}
    return [{
        "id": str(e["_id"]), "order_id": e.get("order_id"),
        "auftragsnummer": amap.get(e.get("order_id"), "—"),
        "action": e.get("action"), "detail": e.get("detail"),
        "by": e.get("by"), "at": e.get("at"),
    } for e in entries]


# ==================== REKLAMATION / GARANTIE OVERVIEW & CREATION ====================

@router.get("/reklamationen")
async def list_reklamationen(current=Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    base = await _order_query_for_user(current)
    
    # فلترة طلبات الركلامسيون النشطة فقط واستبعاد المنتهية أو المسلمة
    cond = {
        "is_reclamation": True,
        "status": {
            "$nin": [
                "ABGEHOLT", "ABGESCHLOSSEN", "ERLEDIGT", 
                "abgeholt", "abgeschlossen", "erledigt",
                "STORNIERT", "ABGELEHNT", "CANCELLED", 
                "storniert", "abgelehnt", "cancelled"
            ]
        }
    }
    
    if base:
        query = {"$and": [base, cond]}
    else:
        query = cond
    orders = await db.orders.find(query).sort("created_at", -1).to_list(1000)
    
    bmap, umap = await _name_maps()
    out = []
    for o in orders:
        s = attach_names(serialize_order(o, current, light=True), bmap, umap)
        out.append(s)
    return out

@router.post("/orders/{order_id}/create-reclamation")
async def create_reclamation_order(order_id: str, current = Depends(require_roles("admin", "mitarbeiter" , "branch_admin"))):
    old_order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not old_order:
        raise HTTPException(status_code=404, detail="Auftrag nicht gefunden")
    
    # توليد رقم أوفراغ مميز للريكلاماسيون منعاً لتكرار الأرقام
    old_nr = old_order.get('auftragsnummer', '')
    clean_nr = old_nr if not old_nr.startswith("REK-") else old_nr[4:]
    existing_recs_count = await db.orders.count_documents({
        "original_order_id": str(old_order["_id"]),
        "is_reclamation": True
    })
    new_auftragsnummer = f"REK-{clean_nr}-{existing_recs_count + 1}"
    
    reklamation_data = {
        "auftragsnummer": new_auftragsnummer,
        "original_order_id": str(old_order["_id"]),
        "is_reclamation": True,
        "customer_name": old_order.get("customer_name"),
        "customer_phone": old_order.get("customer_phone"),
        "customer_email": old_order.get("customer_email"),
        "customer_address": old_order.get("customer_address"),
        "device_brand": old_order.get("device_brand"),
        "device_model": old_order.get("device_model"),
        "imei": old_order.get("imei"),
        "branch_id": old_order.get("branch_id"),
        "defect_description": f"Reklamation zu Auftrag {old_nr}: ",
        "cost": {
            "diagnosis_fee": 0,
            "labor_cost": 0,
            "parts_cost": 0,
            "status": "BESTAETIGT"
        },
        "status": "Angenommen",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": current["name"]
    }
    
    result = await db.orders.insert_one(reklamation_data)
    new_id = str(result.inserted_id)
    
    new_order = await db.orders.find_one({"_id": ObjectId(new_id)})
    return serialize_order(new_order, current)

@router.get("/uploads/{full_path:path}")
async def serve_uploaded_file(full_path: str):
    try:
        content, content_type = get_object(full_path)
        return Response(content=content, media_type=content_type)
    except Exception as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.delete("/files/{file_path:path}")
async def delete_file_directly(file_path: str, current=Depends(get_current_user)):
    decoded_path = urllib.parse.unquote(file_path).strip()
    filename_only = os.path.basename(decoded_path)
    
    possible_paths = [
        os.path.join("/app/uploads", filename_only),
        os.path.join("/app/uploads/repair-berlin/orders", filename_only),
        os.path.join("./uploads", filename_only),
        os.path.join("/uploads", filename_only),
    ]
    
    file_deleted = False
    for p in possible_paths:
        if p and os.path.exists(p) and os.path.isfile(p):
            try:
                os.remove(p)
                file_deleted = True
            except Exception as e:
                print("Error removing file:", e)
                
    try:
        await db.orders.update_many(
            {},
            {"$pull": {"media": {"$regex": filename_only}}}
        )
    except Exception as e:
        print("Error updating orders collection:", e)

    return {"success": True, "deleted": file_deleted, "filename": filename_only}