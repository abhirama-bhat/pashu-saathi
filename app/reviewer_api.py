"""HTTPS tunnel origin for the reviewer portal. Bind to loopback."""

import base64
import hmac
import json
import logging
import os
import secrets
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

import httpx

from app import db, stakeholders, vaccination
from app.config import settings

_lock = Lock()
_codes = {}
_sessions = {}
_logger = logging.getLogger(__name__)


def reviewer_id(contact):
    account = json.loads(os.environ.get("REVIEWER_ACCOUNTS", "{}")).get(contact, {})
    chat_id = account.get("chat_id")
    regular, priority = stakeholders.reviewer_rosters(settings)
    if chat_id in (*regular, *priority):
        return chat_id
    return None


def dashboard_account(contact):
    reviewer = reviewer_id(contact)
    if reviewer is not None:
        return reviewer, "reviewer", ()
    entry = json.loads(os.environ.get("STAFF_ACCOUNTS", "{}")).get(contact, {})
    if not entry and len(contact) <= 16 and contact.isascii() and contact.isdigit() and not contact.startswith("0"):
        managed = stakeholders.account(int(contact))
        if managed:
            if not managed["enabled"]:
                return None
            if managed["role"] == "reviewer":
                return managed["chat_id"], "reviewer", ()
            entry = {**managed, "reviewer_chat_ids": managed["reviewer_ids"]}
    chat_id, role = entry.get("chat_id"), entry.get("role")
    if type(chat_id) is not int or chat_id < 1 or role not in {"admin", "cooperative"}:
        return None
    regular, priority = stakeholders.reviewer_rosters(settings)
    roster = (*regular, *priority)
    if chat_id in roster:
        return None
    scope = tuple(sorted({item for item in entry.get("reviewer_chat_ids", []) if type(item) is int and item in roster}))
    return chat_id, role, scope


def staff_areas(contact: str) -> tuple[str, ...]:
    entry = json.loads(os.environ.get("STAFF_ACCOUNTS", "{}")).get(contact, {})
    if not entry and len(contact) <= 16 and contact.isascii() and contact.isdigit() and not contact.startswith("0"):
        entry = stakeholders.account(int(contact)) or {}
    return tuple(dict.fromkeys(vaccination.area_key(value) for value in entry.get("areas", [])
                               if isinstance(value, str) and vaccination.area_key(value)))


def send_code(contact):
    account = dashboard_account(contact)
    if account is None:
        _logger.warning("Reviewer OTP request did not match a configured contact")
        return
    now = time.monotonic()
    with _lock:
        previous = _codes.get(contact)
        if previous and now - previous[1] < 60:
            return
        code = f"{secrets.randbelow(1000000):06d}"
        _codes[contact] = (code, now, 5, account)
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{settings.telegram_token}/sendMessage",
            json={"chat_id": account[0], "text": f"Pashu Saathi dashboard sign-in code: {code}. Expires in 5 minutes."},
            timeout=8,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
        _logger.warning("Telegram OTP delivery failed (%s)", status)
        with _lock:
            if _codes.get(contact) == (code, now, 5, account):
                _codes.pop(contact)
    else:
        _logger.info("Telegram accepted reviewer OTP delivery")


def verify_code(contact, code):
    account = dashboard_account(contact)
    with _lock:
        pending = _codes.get(contact)
        now = time.monotonic()
        if not account or not pending or pending[3] != account or now - pending[1] >= 300 or pending[2] == 0:
            return None
        expected, issued, remaining, _ = pending
        if not hmac.compare_digest(expected, code):
            _codes[contact] = (expected, issued, remaining - 1, account)
            return None
        _codes[contact] = ("", issued, 0, account)
        token = secrets.token_urlsafe(32)
        _sessions[contact] = (token, now + 3600, account)
        return token


def authenticate(header):
    scheme, _, encoded = header.partition(" ")
    if scheme != "Basic" or len(encoded) > 2048:
        return None
    try:
        contact, key = base64.b64decode(encoded, validate=True).decode().split(":", 1)
    except (ValueError, AttributeError):
        return None
    account = dashboard_account(contact)
    with _lock:
        session = _sessions.get(contact)
    if account is not None and session and account == session[2] and time.monotonic() < session[1] and key.isascii():
        if hmac.compare_digest(session[0], key):
            return contact, account
    return None


class ReviewerHandler(BaseHTTPRequestHandler):
    def reply(self, status, body):
        content = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        session = authenticate(self.headers.get("Authorization", ""))
        if not session:
            return self.reply(401, {"error": "Check your contact and access key."})
        if self.path != "/api/reviewer":
            return self.reply(404, {})
        contact, (chat_id, role, scope) = session
        if role == "admin":
            regular, priority = stakeholders.reviewer_rosters(settings)
            return self.reply(200, {"role": role, "metrics": db.admin_dashboard_metrics(),
                                    "stakeholder_management": stakeholders.enabled(),
                                    "stakeholders": db.managed_stakeholders() if stakeholders.enabled() else [],
                                    "reviewer_roster": sorted(set((*regular, *priority))),
                                    "commission_rate_bps": db.commission_rate(),
                                    "commissions": db.commission_register(),
                                    "recommendations": db.reviewer_recommendations()})
        if role == "cooperative":
            areas = staff_areas(contact)
            names = {
                row["chat_id"]: row["display_name"] for row in db.managed_stakeholders(role="reviewer")
                if row["chat_id"] in scope
            } if stakeholders.enabled() else {}
            for entry in json.loads(os.environ.get("REVIEWER_ACCOUNTS", "{}")).values():
                if isinstance(entry, dict) and entry.get("chat_id") in scope and isinstance(entry.get("name"), str):
                    names[entry["chat_id"]] = entry["name"][:80]
            return self.reply(200, {"role": role, "metrics": db.cooperative_dashboard_metrics(scope, areas),
                                    "areas": areas, "campaigns": vaccination.campaigns(contact, areas),
                                    "associated_reviewers": [names.get(id_) for id_ in scope],
                                    "recommendations": db.reviewer_recommendations(chat_id)})
        actor = f"simulated_team_member:{chat_id}"
        fields = ("id", "animal_name", "animal_id", "status", "contact_priority", "next_attempt_at",
                  "updated_at", "outcome", "cash_fee")
        cases = [
            {**{key: case[key] for key in fields},
             "observation": case["transcript"] or case["source_text"],
             "location": db.reviewer_case_location(case["id"], actor) if case["acknowledged_by"] == actor else None,
             "farmer_contact": db.assigned_farmer_contact(case["id"], actor) if case["acknowledged_by"] == actor else None,
             "photo_count": len(db.case_attachments(case["id"])),
             "photo_analysis": [
                 {"status": ("unavailable" if result["status"] == "pending" and (
                    not os.environ.get("TELEGRAM_ROLEPLAY_PHOTOS_AFTER")
                    or time.time() - datetime.fromisoformat(case["created_at"]).timestamp() >= 240
                 ) else result["status"]),
                  "findings": result.get("findings", []),
                  "possible_conditions": result.get("possible_conditions", []),
                  "limitations": result.get("limitations", "")}
                 for result in db.demo_photo_assessments(case["id"], "2000")
             ],
             "can_quote": case["status"] == "acknowledged" and case["chat_id"] is not None}
            for case in db.reviewer_cases(actor)
        ]
        self.reply(200, {"role": "reviewer", "cases": cases})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 2048 or self.headers.get_content_type() != "application/json":
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, TypeError):
            return self.reply(400, {"error": "Invalid request."})
        if self.path in ("/api/reviewer/send-code", "/api/reviewer/verify-code"):
            contact = body.get("contact")
            if not isinstance(contact, str) or not contact.isascii() or not contact.isdigit() or len(contact) > 20:
                return self.reply(400, {"error": "Enter your Telegram chat ID."})
            if self.path.endswith("/send-code"):
                send_code(contact)
                return self.reply(202, {"ok": True})
            code = body.get("code")
            if isinstance(code, str) and len(code) == 6 and code.isascii() and code.isdigit():
                token = verify_code(contact, code)
                if token:
                    return self.reply(200, {"token": token})
            return self.reply(401, {"error": "Check the Telegram code or request a new one."})
        session = authenticate(self.headers.get("Authorization", ""))
        if not session:
            return self.reply(401, {})
        contact, (chat_id, role, _) = session
        if self.path == "/api/reviewer/logout":
            with _lock:
                _sessions.pop(contact, None)
            return self.reply(200, {"ok": True})
        if self.path == "/api/reviewer/vaccination-save" and role == "cooperative":
            changed = vaccination.save_campaign(contact, staff_areas(contact), body)
            return self.reply(200 if changed else 409, {"ok": changed})
        if self.path == "/api/reviewer/vaccination-cancel" and role == "cooperative" and type(body.get("id")) is int:
            changed = vaccination.cancel_campaign(contact, staff_areas(contact), body["id"])
            return self.reply(200 if changed else 409, {"ok": changed})
        if self.path == "/api/reviewer/commission" and role == "admin":
            case_id = body.get("id")
            changed = isinstance(case_id, str) and len(case_id) <= 32 and db.record_commission_collection(
                case_id, f"admin:{chat_id}", body.get("collected_paise"),
            )
            return self.reply(200 if changed else 409, {"ok": changed})
        if self.path == "/api/reviewer/commission-rate" and role == "admin":
            changed = db.set_commission_rate(f"admin:{chat_id}", body.get("rate_bps"))
            return self.reply(200 if changed else 400, {"ok": changed})
        if self.path == "/api/reviewer/recommend-reviewer" and role == "cooperative":
            changed = body.get("consent_confirmed") is True and db.recommend_reviewer(
                chat_id, body.get("nominee"), body.get("name"),
            )
            return self.reply(200 if changed else 409, {"ok": changed})
        if self.path == "/api/reviewer/decide-recommendation" and role == "admin":
            changed = db.decide_reviewer_recommendation(body.get("id"), chat_id, body.get("decision"))
            return self.reply(200 if changed else 409, {"ok": changed})
        if self.path == "/api/reviewer/stakeholder" and role == "admin" and stakeholders.enabled():
            bootstrap = set((*settings.escalation_chat_ids, *settings.urgent_escalation_chat_ids))
            for key in ("REVIEWER_ACCOUNTS", "STAFF_ACCOUNTS"):
                for login, entry in json.loads(os.environ.get(key, "{}")).items():
                    if isinstance(entry, dict) and type(entry.get("chat_id")) is int:
                        bootstrap.add(entry["chat_id"])
                    if login.isascii() and login.isdigit() and len(login) <= 16:
                        bootstrap.add(int(login))
            changed = stakeholders.save(body, chat_id, settings, bootstrap)
            if changed:
                with _lock:
                    _codes.pop(str(body["chat_id"]), None)
                    _sessions.pop(str(body["chat_id"]), None)
            return self.reply(200 if changed else 409, {"ok": changed})
        if role != "reviewer":
            return self.reply(403, {"error": "Reviewer access required."})
        actor = f"simulated_team_member:{chat_id}"
        try:
            case_id = body["id"]
            if not isinstance(case_id, str) or len(case_id) > 32:
                raise ValueError
        except (ValueError, TypeError, KeyError):
            return self.reply(400, {"error": "Invalid request."})
        if self.path == "/api/reviewer/ack":
            changed = db.acknowledge_case(case_id, actor, assigned_only=True, notify_in_telegram=True)
        elif self.path == "/api/reviewer/fee" and type(body.get("rupees")) is int:
            changed = db.quote_cash_fee(case_id, actor, body["rupees"])
        elif self.path == "/api/reviewer/fee-correction":
            changed = db.correct_cash_fee(case_id, actor, body.get("previous"), body.get("rupees"), body.get("reason"))
        elif self.path == "/api/reviewer/outcome" and body.get("outcome") in ("completed", "follow_up"):
            changed = db.record_outcome(case_id, actor, body["outcome"], only_acknowledger=True)
        else:
            return self.reply(400, {"error": "Invalid action."})
        self.reply(200 if changed else 409, {"ok": changed})


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    _logger.setLevel(logging.INFO)
    ThreadingHTTPServer(("127.0.0.1", 8504), ReviewerHandler).serve_forever()
