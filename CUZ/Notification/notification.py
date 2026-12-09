# CUZ/notification/routes.py
import logging
from fastapi import APIRouter, Depends, HTTPException, Query, Body
from typing import Optional, Dict, Any
from datetime import datetime

from CUZ.core.firebase import db
from CUZ.core.config import canonical_university, resolve_notification_universities
from firebase_admin import messaging
from google.cloud import firestore
from CUZ.core.security import get_admin_or_landlord, get_student_or_admin

logger = logging.getLogger("notification")
router = APIRouter(prefix="/notification", tags=["notification"])


def _safe_send_fcm(message: messaging.Message) -> Optional[str]:
    """Send an FCM message without aborting Firestore writes if FCM rejects or errors."""
    try:
        return messaging.send(message)
    except Exception as exc:
        logger.warning("FCM send failed (topic=%s token=%s): %s", getattr(message, "topic", None), bool(getattr(message, "token", None)), exc)
        return None


def _serialize_timestamp(val: Any) -> Any:
    if hasattr(val, "to_datetime"):
        return val.to_datetime().isoformat()
    if isinstance(val, datetime):
        return val.isoformat()
    return val


def _format_room_field(field: str) -> str:
    return (
        field.replace("_count", "")
        .replace("sharedroom_", "")
        .replace("singleroom", "single room")
        .replace("apartment", "apartment")
    )


def broadcast_boardinghouse_notification(
    universities,
    house_id: str,
    house_name: str,
    title: str,
    body: str,
    *,
    updates: Optional[Dict[str, Any]] = None,
    detail_url: Optional[str] = None,
    expand_cluster: bool = True,
) -> Dict[str, Any]:
    """Push a boardinghouse notification to FCM topics and store it per target university."""
    target_unis = resolve_notification_universities(universities, expand_cluster=expand_cluster)
    resolved_detail = detail_url or f"/home/boardinghouse/{house_id}"
    fcm_results: Dict[str, Dict[str, Optional[str]]] = {}

    for univ in target_unis:
        premium_msg = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            topic=f"boardinghouse_{univ}_premium",
            data={"boardinghouse_id": str(house_id), "detail_url": resolved_detail, "university": univ},
        )
        generic_msg = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            topic=f"boardinghouse_{univ}_generic",
            data={"boardinghouse_id": str(house_id), "detail_url": resolved_detail, "university": univ},
        )
        fcm_results[univ] = {
            "premium": _safe_send_fcm(premium_msg),
            "generic": _safe_send_fcm(generic_msg),
        }

        notif_doc: Dict[str, Any] = {
            "title": title,
            "body": body,
            "category": "boardinghouse",
            "boardinghouse_id": str(house_id),
            "boardinghouse_name": house_name,
            "detail_url": resolved_detail,
            "university": univ,
            "timestamp": datetime.utcnow(),
            "read_by": [],
        }
        if updates:
            notif_doc["updates"] = updates
        db.collection("USERS").document(univ).collection("notifications").add(notif_doc)

    return {"notified_universities": target_unis, "fcm": fcm_results}


def broadcast_event_notification(
    university: str,
    event_id: str,
    title: str,
    body: str,
    *,
    image_url: Optional[str] = None,
    video_url: Optional[str] = None,
    expand_cluster: bool = False,
) -> Dict[str, Any]:
    """Push an event notification to FCM university topics and store it per target university."""
    target_unis = resolve_notification_universities(university, expand_cluster=expand_cluster)
    fcm_results: Dict[str, Optional[str]] = {}

    for univ in target_unis:
        msg = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            topic=f"university_{univ}",
            data={
                "event_id": str(event_id or ""),
                "university": univ,
                "image_url": str(image_url or ""),
                "video_url": str(video_url or ""),
            },
        )
        fcm_results[univ] = _safe_send_fcm(msg)
        db.collection("USERS").document(univ).collection("notifications").add({
            "title": title,
            "body": body,
            "category": "university",
            "event_id": event_id,
            "image_url": image_url,
            "video_url": video_url,
            "university": univ,
            "timestamp": datetime.utcnow(),
            "read_by": [],
        })

    return {"notified_universities": target_unis, "fcm": fcm_results}

# -------------------------
# -------------------------
# Helper: safe formatter
# -------------------------
class SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"

def render_template(template: str, params: Dict[str, Any]) -> str:
    try:
        return template.format_map(SafeDict(params or {}))
    except Exception:
        return template

# -------------------------
# Template management (admin)
# -------------------------
@router.post("/{university}/templates", dependencies=[Depends(get_admin_or_landlord)])
async def create_template(
    university: str,
    name: str = Body(..., embed=True),
    category: str = Body(..., embed=True),
    title_template: str = Body(..., embed=True),
    body_template: str = Body(..., embed=True),
    current_user: dict = Depends(get_admin_or_landlord),
):
    if category not in ["party", "university", "boardinghouse"]:
        raise HTTPException(status_code=400, detail="Invalid category")

    try:
        templates_ref = db.collection("NOTIFICATION_TEMPLATES").document(university).collection(category)
        doc_ref = templates_ref.document()
        data = {
            "name": name,
            "title_template": title_template,
            "body_template": body_template,
            "category": category,
            "created_by": current_user.get("user_id"),
            "created_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
        }
        doc_ref.set(data)
        return {"message": "Template created", "id": doc_ref.id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error creating template: {e}")

@router.put("/{university}/templates/{category}/{template_id}", dependencies=[Depends(get_admin_or_landlord)])
async def update_template(
    university: str,
    category: str,
    template_id: str,
    name: Optional[str] = Body(None, embed=True),
    title_template: Optional[str] = Body(None, embed=True),
    body_template: Optional[str] = Body(None, embed=True),
    current_user: dict = Depends(get_admin_or_landlord),
):
    if category not in ["party", "university", "boardinghouse"]:
        raise HTTPException(status_code=400, detail="Invalid category")

    try:
        ref = db.collection("NOTIFICATION_TEMPLATES").document(university).collection(category).document(template_id)
        snapshot = ref.get()
        if not snapshot.exists:
            raise HTTPException(status_code=404, detail="Template not found")

        updates = {}
        if name is not None:
            updates["name"] = name
        if title_template is not None:
            updates["title_template"] = title_template
        if body_template is not None:
            updates["body_template"] = body_template

        if updates:
            updates["updated_at"] = datetime.utcnow()
            ref.update(updates)

        return {"message": "Template updated"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error updating template: {e}")

@router.get("/{university}/templates/{category}")
async def list_templates(
    university: str,
    category: str,
    current_user: dict = Depends(get_admin_or_landlord),
):
    if category not in ["party", "university", "boardinghouse"]:
        raise HTTPException(status_code=400, detail="Invalid category")
    try:
        docs = db.collection("NOTIFICATION_TEMPLATES").document(university).collection(category).stream()
        templates = [{**doc.to_dict(), "id": doc.id} for doc in docs]
        return {"data": templates}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error listing templates: {e}")


# -------------------------
# Send notification (aligned with new events)
# -------------------------
@router.post("/{university}/{category}/send")
async def send_notification(
    university: str,
    category: str,
    event_id: Optional[str] = Body(None, embed=True),
    title: Optional[str] = Body(None, embed=True),
    body: Optional[str] = Body(None, embed=True),
    template_id: Optional[str] = Body(None, embed=True),
    params: Optional[Dict[str, Any]] = Body(None, embed=True),
    target_topic: Optional[str] = Body(None, embed=True),
    target_token: Optional[str] = Body(None, embed=True),
    current_user: dict = Depends(get_student_or_admin),
):
    if category not in ["party", "university", "boardinghouse"]:
        raise HTTPException(status_code=400, detail="Invalid category")

    topic = target_topic or f"{category}_{university}"

    try:
        # ✅ If event_id is provided, fetch event details
        if category == "university" and event_id:
            event_doc = db.collection("EVENT").document(university).collection("events").document(event_id).get()
            if event_doc.exists:
                event_data = event_doc.to_dict()
                title = title or f"New Event: {event_data.get('title')}"
                body = body or f"{event_data.get('title')} scheduled on {event_data.get('date')} at {event_data.get('time')}"

        # ✅ Template rendering
        if template_id:
            templ_ref = db.collection("NOTIFICATION_TEMPLATES").document(university).collection(category).document(template_id)
            templ_snap = templ_ref.get()
            if not templ_snap.exists:
                raise HTTPException(status_code=404, detail="Template not found")
            templ = templ_snap.to_dict() or {}
            title = render_template(templ.get("title_template", ""), params or {})
            body = render_template(templ.get("body_template", ""), params or {})
        else:
            if not title or not body:
                raise HTTPException(status_code=400, detail="Provide either title/body or template_id")

        payload = {"event_id": event_id or "", "template_id": template_id or ""}

        # ✅ Send via FCM
        if target_token:
            message = messaging.Message(
                notification=messaging.Notification(title=title, body=body),
                token=target_token,
                data={k: str(v) for k, v in payload.items()},
            )
        else:
            message = messaging.Message(
                notification=messaging.Notification(title=title, body=body),
                topic=topic,
                data={k: str(v) for k, v in payload.items()},
            )
        fcm_response = _safe_send_fcm(message)

        # ✅ Store in Firestore
        canon_uni = canonical_university(university)
        notif_data = {
            "title": title,
            "body": body,
            "category": category,
            "event_id": event_id,
            "template_id": template_id,
            "params": params or {},
            "target_topic": topic if not target_token else None,
            "target_token": target_token if target_token else None,
            "sent_by": current_user.get("user_id"),
            "timestamp": datetime.utcnow(),
            "read_by": [],
        }
        db.collection("USERS").document(canon_uni).collection("notifications").add(notif_data)

        return {"message": "Notification sent", "fcm_response": fcm_response}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error sending notification: {str(e)}")
    

# -------------------------
# Fetch notifications (with structured room updates)
# -------------------------
@router.get("/{university}")
async def get_notifications(
    university: str,
    student_id: str = Query(...),
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=50),
    category: Optional[str] = Query(None, enum=["party", "university", "boardinghouse", "tracking", "payment"]),
    current_user: dict = Depends(get_student_or_admin),
):
    canon_req = canonical_university(university)
    canon_user = canonical_university(current_user.get("university"))
    is_admin = current_user.get("role") == "admin"

    # ✅ Identity enforcement
    if not is_admin and student_id != current_user.get("user_id"):
        raise HTTPException(status_code=403, detail="Invalid student ID")
    if not is_admin and canon_req != canon_user:
        raise HTTPException(status_code=403, detail="University mismatch")

    try:
        notifications_ref = db.collection("USERS").document(canon_req).collection("notifications")
        docs = list(
            notifications_ref.order_by("timestamp", direction=firestore.Query.DESCENDING).stream()
        )

        notifications = []
        for doc in docs:
            data = doc.to_dict() or {}
            doc_category = data.get("category")

            # Privacy filter: landlord tracking is private; personal student notifications belong only to that student.
            if not is_admin:
                if doc_category == "tracking":
                    continue
                owner_student_id = data.get("student_id")
                if owner_student_id and owner_student_id != student_id:
                    continue

            if category and doc_category != category:
                continue

            is_read = student_id in (data.get("read_by") or [])

            # ✅ Parse structured updates if present
            structured_updates = {}
            if "updates" in data and isinstance(data["updates"], dict):
                for field, value in data["updates"].items():
                    if field.endswith("_count") and isinstance(value, int):
                        structured_updates[_format_room_field(field)] = value
                    elif field in ["sharedroom_12", "sharedroom_6", "sharedroom_5", "sharedroom_4",
                                   "sharedroom_3", "sharedroom_2", "singleroom", "apartment"]:
                        structured_updates[_format_room_field(field)] = value

            serialized = {k: _serialize_timestamp(v) for k, v in data.items()}
            notifications.append({
                "id": doc.id,
                **serialized,
                "read": is_read,
                "structured_updates": structured_updates,
            })

        # ✅ Pagination
        start = (page - 1) * limit
        end = min(start + limit, len(notifications))
        paginated = notifications[start:end]

        return {
            "data": paginated,
            "total": len(notifications),
            "total_pages": (len(notifications) + limit - 1) // limit,
            "current_page": page,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching notifications: {str(e)}")


@router.put("/{university}/{notification_id}/read")
async def mark_notification_read(
    university: str,
    notification_id: str,
    student_id: str = Query(...),
    current_user: dict = Depends(get_student_or_admin),
):
    """Mark a university or personal notification as read by adding student_id to read_by."""
    canon_req = canonical_university(university)
    canon_user = canonical_university(current_user.get("university"))
    is_admin = current_user.get("role") == "admin"

    if not is_admin and student_id != current_user.get("user_id"):
        raise HTTPException(status_code=403, detail="Invalid student ID")
    if not is_admin and canon_req != canon_user:
        raise HTTPException(status_code=403, detail="University mismatch")

    try:
        doc_ref = (
            db.collection("USERS")
            .document(canon_req)
            .collection("notifications")
            .document(notification_id)
        )
        snap = doc_ref.get()
        if not snap.exists:
            raise HTTPException(status_code=404, detail="Notification not found")

        doc_ref.update({"read_by": firestore.ArrayUnion([student_id])})
        return {"ok": True, "id": notification_id, "read": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error marking notification read: {str(e)}")



# -------------------------
# Boardinghouse update notification
# -------------------------
@router.post("/{university}/boardinghouse/{house_id}/update_notify")
async def notify_boardinghouse_update(
    university: str,
    house_id: str,
    updates: Dict[str, Any] = Body(...),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """
    Landlord/admin triggers a boardinghouse update notification.
    Broadcasts detailed availability (room types + counts) across the house's campus cluster.
    """
    house_ref = db.collection("BOARDINGHOUSES").document(house_id)
    house_doc = house_ref.get()
    if not house_doc.exists:
        raise HTTPException(status_code=404, detail="Boardinghouse not found")

    house = house_doc.to_dict() or {}
    bh_name = house.get("name", "Boardinghouse")

    # ✅ Build detailed availability message
    room_msgs = []
    for field, value in updates.items():
        if field.endswith("_count") and isinstance(value, int):
            room_msgs.append(f"{value} space(s) in {_format_room_field(field)}")
        elif field in ["sharedroom_12", "sharedroom_6", "sharedroom_5", "sharedroom_4",
                       "sharedroom_3", "sharedroom_2", "singleroom", "apartment"]:
            norm_val = str(value or "").strip().lower()
            if "available" in norm_val and "unavailable" not in norm_val:
                room_msgs.append(f"{_format_room_field(field)} available")

    if room_msgs:
        detailed_body = f"{bh_name} has new openings: " + ", ".join(room_msgs)
    else:
        detailed_body = f"{bh_name} has updated its listings."

    detailed_title = f"Update at {bh_name}"
    source_unis = house.get("universities") or [university]
    result = broadcast_boardinghouse_notification(
        source_unis,
        house_id=house_id,
        house_name=bh_name,
        title=detailed_title,
        body=detailed_body,
        updates=updates,
        detail_url=f"/home/boardinghouse/{house_id}",
        expand_cluster=True,
    )

    return {
        "message": "Boardinghouse update notifications sent",
        "details": room_msgs,
        "notified_universities": result["notified_universities"],
    }


async def process_upcoming_events(university: str) -> Dict[str, Any]:
    """Check EVENT and Yearbook/profile/events for upcoming reminders (14, 2, 0 days away)."""
    canon_uni = canonical_university(university)
    events_by_key: Dict[str, Dict[str, Any]] = {}

    sources = [
        db.collection("EVENT").document(canon_uni).collection("events"),
        db.collection("Yearbook").document("profile").collection("events").document(canon_uni).collection("events"),
    ]
    for ref in sources:
        try:
            for doc in ref.stream():
                d = doc.to_dict() or {}
                d.setdefault("event_id", doc.id)
                key = str(d.get("event_id") or f"{d.get('title')}|{d.get('date')}")
                events_by_key.setdefault(key, d)
        except Exception as exc:
            logger.warning("Failed reading events for %s: %s", canon_uni, exc)

    now = datetime.utcnow()
    notifications_sent = []
    for e in events_by_key.values():
        raw_date = str(e.get("date") or "").strip()
        if not raw_date:
            continue
        try:
            event_date = datetime.fromisoformat(raw_date.replace("Z", "+00:00")).replace(tzinfo=None)
        except Exception:
            continue

        if event_date.month != now.month or event_date.year != now.year:
            continue

        days_to_go = (event_date.date() - now.date()).days
        ev_title = e.get("title") or "Campus Event"
        ev_time = e.get("time") or ""

        if days_to_go == 14:
            title = f"Upcoming Event: {ev_title}"
            body = f"Mark your calendars! {ev_title} is scheduled for {raw_date}" + (f" at {ev_time}." if ev_time else ".")
        elif days_to_go == 2:
            title = f"{ev_title} is Almost Here!"
            body = f"Only 48 hours to go until {ev_title} begins. Get ready!"
        elif days_to_go == 0:
            title = f"Today: {ev_title}"
            body = f"The wait is over! {ev_title} is happening today" + (f" at {ev_time}." if ev_time else ".")
        else:
            continue

        broadcast_event_notification(
            canon_uni,
            event_id=str(e.get("event_id") or ""),
            title=title,
            body=body,
            expand_cluster=False,
        )
        notifications_sent.append({"event": ev_title, "days_to_go": days_to_go})

    return {"message": "Event notifications processed", "notifications_sent": notifications_sent}


# -------------------------
# Upcoming event notifications (aligned with unified events)
# -------------------------
@router.post("/{university}/notify_events")
async def notify_upcoming_events(university: str, current_user: dict = Depends(get_student_or_admin)):
    try:
        return await process_upcoming_events(university)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error notifying events: {str(e)}")
    



# -------------------------
# Tracking arrival notification (student → landlord)
# -------------------------
@router.post("/{university}/boardinghouse/{house_id}/notify_arrival")
async def notify_student_arrival(
    university: str,
    house_id: str,
    student_id: str = Body(..., embed=True),
    current_user: dict = Depends(get_student_or_admin),
):
    """
    Notify landlords subscribed to tracking_{house_id} that a student has arrived.
    Triggered when tracking detects arrival (distance < threshold).
    """
    try:
        canon_uni = canonical_university(university)
        # Build notification payload
        title = "Student Arrival"
        body = f"Student {student_id} has arrived at boarding house {house_id}"

        # ✅ Send via FCM to landlords channel
        topic = f"tracking_{house_id}"
        message = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            topic=topic,
            data={"student_id": student_id, "boardinghouse_id": house_id},
        )
        fcm_response = _safe_send_fcm(message)

        # ✅ Store in Firestore for auditing
        notif_data = {
            "title": title,
            "body": body,
            "category": "tracking",
            "boardinghouse_id": house_id,
            "student_id": student_id,
            "timestamp": datetime.utcnow(),
            "read_by": [],
        }
        db.collection("USERS").document(canon_uni).collection("notifications").add(notif_data)

        # ✅ Return response
        return {
            "message": "Arrival notification sent",
            "fcm_response": fcm_response
        }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error sending arrival notification: {str(e)}"
        )




# -------------------------
# Payment status notification
# -------------------------
@router.post("/{university}/payment/status")
async def notify_payment_status(
    university: str,
    student_id: str = Body(..., embed=True),
    amount: float = Body(..., embed=True),
    status: str = Body(..., embed=True),  # SUCCESS | FAILED | PENDING_TIMEOUT
    operator: Optional[str] = Body(None, embed=True),
    reference: Optional[str] = Body(None, embed=True),
):
    """
    Sends a notification to the student when payment status changes.
    """

    try:
        canon_uni = canonical_university(university)
        if status == "SUCCESS":
            title = "Payment Successful"
            body = f"Your payment of {amount} via {operator} was successful. Premium is now active."

        elif status == "FAILED":
            title = "Payment Failed"
            body = f"Your payment of {amount} via {operator} could not be completed."

        elif status == "PENDING_TIMEOUT":
            title = "Payment Expired"
            body = "The payment request expired because no confirmation was received."

        else:
            raise HTTPException(status_code=400, detail="Invalid payment status")

        # 🔔 Send push notification
        topic = f"student_{student_id}"

        message = messaging.Message(
            notification=messaging.Notification(
                title=title,
                body=body
            ),
            topic=topic,
            data={
                "category": "payment",
                "reference": reference or "",
                "status": status
            }
        )

        fcm_response = _safe_send_fcm(message)

        # 🗄 Store notification under canonical university (visible only to student_id)
        notif_data = {
            "title": title,
            "body": body,
            "category": "payment",
            "student_id": student_id,
            "amount": amount,
            "operator": operator,
            "reference": reference,
            "status": status,
            "timestamp": datetime.utcnow(),
            "read_by": []
        }

        db.collection("USERS")\
          .document(canon_uni)\
          .collection("notifications")\
          .add(notif_data)

        return {
            "message": "Payment notification sent",
            "status": status,
            "fcm_response": fcm_response
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Payment notification error: {str(e)}")
