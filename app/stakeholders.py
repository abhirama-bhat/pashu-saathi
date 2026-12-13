"""Operator-provisioned role accounts alongside the environment bootstrap roster."""

import os

from app import db
from app.vaccination import area_key


def enabled() -> bool:
    return os.environ.get("MANAGE_STAKEHOLDER_ACCOUNTS") == "1"


def account(chat_id: int) -> dict | None:
    if not enabled():
        return None
    return next(iter(db.managed_stakeholders(chat_id=chat_id)), None)


def reviewer_rosters(settings) -> tuple[tuple[int, ...], tuple[int, ...]]:
    regular = tuple(getattr(settings, "escalation_chat_ids", ()))
    priority = tuple(getattr(settings, "urgent_escalation_chat_ids", ()))
    if not enabled():
        return regular, priority
    managed = [row for row in db.managed_stakeholders(role="reviewer") if row["enabled"]]
    return (
        tuple(dict.fromkeys((*regular, *(row["chat_id"] for row in managed)))),
        tuple(dict.fromkeys((*priority, *(row["chat_id"] for row in managed if row["vip"])))),
    )


def save(body: dict, admin: int, settings, bootstrap: set[int]) -> bool:
    chat_id, name, role = body.get("chat_id"), body.get("display_name"), body.get("role")
    active, vip = body.get("enabled"), body.get("vip")
    scope, areas = body.get("reviewer_ids"), body.get("areas")
    if (type(chat_id) is not int or not 1 <= chat_id < 2**52 or chat_id in bootstrap
            or not isinstance(name, str) or not 1 <= len(name.strip()) <= 80
            or role not in ("reviewer", "cooperative") or type(active) is not bool or type(vip) is not bool
            or not isinstance(scope, list) or not isinstance(areas, list)
            or len(scope) > 30 or len(areas) > 15):
        return False
    existing = account(chat_id)
    if existing is None and body.get("consent_confirmed") is not True:
        return False
    if role == "reviewer":
        if scope or areas:
            return False
    else:
        regular, priority = reviewer_rosters(settings)
        if vip or any(type(item) is not int or item not in (*regular, *priority) for item in scope):
            return False
        if any(not isinstance(item, str) or not 1 <= len(area_key(item)) <= 80 for item in areas):
            return False
    return db.save_managed_stakeholder({
        "chat_id": chat_id, "display_name": name.strip(), "role": role, "enabled": active, "vip": vip,
        "reviewer_ids": sorted(set(scope)), "areas": sorted({area_key(item) for item in areas}),
    }, admin)
