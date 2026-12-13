"""Area-scoped, operator-entered vaccination schedules and Telegram confirmations."""

from datetime import date, datetime, timedelta
import json
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app import db
from app.language import ui, use_language

_ZONE = ZoneInfo("Asia/Kolkata")


def area_key(value: str) -> str:
    return " ".join(value.split()).casefold()


def save_campaign(owner: str, areas: tuple[str, ...], fields: dict) -> bool:
    try:
        area, vaccine, venue = (fields[key].strip() for key in ("area", "vaccine", "venue"))
        starts = datetime.fromisoformat(fields["starts_at"])
        if starts.tzinfo is not None:
            return False
        starts = starts.replace(tzinfo=_ZONE)
        campaign_id = fields.get("id")
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    if area_key(area) not in areas or not (0 < len(vaccine) <= 80 and 0 < len(venue) <= 160):
        return False
    now = datetime.now(_ZONE)
    if starts <= now:
        return False
    with db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        revision = 1
        if campaign_id is None:
            row = conn.execute(
                "INSERT INTO vaccination_campaigns(owner,area,vaccine,venue,starts_at) VALUES(?,?,?,?,?)",
                (owner, area, vaccine, venue, starts.isoformat()),
            )
            campaign_id = row.lastrowid
        else:
            current = conn.execute("SELECT * FROM vaccination_campaigns WHERE id=? AND owner=? AND cancelled=0",
                                   (campaign_id, owner)).fetchone()
            if not current or area_key(current["area"]) != area_key(area) or datetime.fromisoformat(current["starts_at"]) <= now:
                return False
            revision = current["revision"] + 1
            conn.execute("UPDATE vaccination_campaigns SET vaccine=?,venue=?,starts_at=?,revision=? WHERE id=?",
                         (vaccine, venue, starts.isoformat(), revision, campaign_id))
            conn.execute(
                "INSERT INTO events(event_type,actor,payload_json,created_at) VALUES(?,?,?,?)",
                ("vaccination_rescheduled", f"cooperative:{owner}", json.dumps({
                    "campaign_id": campaign_id, "previous_revision": current["revision"],
                    "previous_starts_at": current["starts_at"], "previous_venue": current["venue"],
                    "previous_vaccine": current["vaccine"], "revision": revision,
                }), db.now_iso()),
            )
        eligible = conn.execute(
            """SELECT p.chat_id,p.locality,a.id AS animal_id FROM farmer_profiles p
               JOIN households h ON h.id=p.household_id JOIN animals a ON a.household_id=h.id
               WHERE p.locality IS NOT NULL AND h.cooperative_consent=1 AND h.data_processing_consent=1"""
        ).fetchall()
        conn.executemany(
            "INSERT INTO vaccination_records(campaign_id,animal_id,chat_id,revision) VALUES(?,?,?,?)",
            ((campaign_id, row["animal_id"], row["chat_id"], revision) for row in eligible
             if area_key(row["locality"]) == area_key(area)),
        )
    return True


def cancel_campaign(owner: str, areas: tuple[str, ...], campaign_id: int) -> bool:
    with db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT area,starts_at FROM vaccination_campaigns WHERE owner=? AND id=? AND cancelled=0",
                           (owner, campaign_id)).fetchone()
        if not row or area_key(row["area"]) not in areas or datetime.fromisoformat(row["starts_at"]) <= datetime.now(_ZONE):
            return False
        conn.execute("UPDATE vaccination_campaigns SET cancelled=1 WHERE id=?", (campaign_id,))
        conn.execute(
            "INSERT INTO events(event_type,actor,payload_json,created_at) VALUES(?,?,?,?)",
            ("vaccination_cancelled", f"cooperative:{owner}", json.dumps({"campaign_id": campaign_id}), db.now_iso()),
        )
    return True


def campaigns(owner: str, areas: tuple[str, ...]) -> list[dict]:
    with db.connection() as conn:
        rows = conn.execute(
            """SELECT c.*, SUM(r.status='completed') AS completed, SUM(r.status='missed') AS missed,
                      SUM(r.status='unconfirmed') AS unconfirmed
               FROM vaccination_campaigns c LEFT JOIN vaccination_records r
               ON r.campaign_id=c.id AND r.revision=c.revision
               WHERE c.owner=? GROUP BY c.id ORDER BY c.starts_at""", (owner,),
        ).fetchall()
    return [dict(row) for row in rows if area_key(row["area"]) in areas]


def animal_history(chat_id: int, animal_id: int) -> list[dict]:
    with db.connection() as conn:
        rows = conn.execute(
            """SELECT c.vaccine,c.starts_at,c.venue,r.status FROM vaccination_records r
               JOIN vaccination_campaigns c ON c.id=r.campaign_id AND c.revision=r.revision
               WHERE r.chat_id=? AND r.animal_id=? AND c.cancelled=0 ORDER BY c.starts_at DESC LIMIT 8""",
            (chat_id, animal_id),
        ).fetchall()
    return [dict(row) for row in rows]


def confirm(record_id: int, chat_id: int, completed: bool, today: date | None = None) -> bool:
    today = today or datetime.now(_ZONE).date()
    with db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT c.starts_at,c.area,p.locality FROM vaccination_records r JOIN vaccination_campaigns c
               ON c.id=r.campaign_id AND c.revision=r.revision
               JOIN farmer_profiles p ON p.chat_id=r.chat_id JOIN households h ON h.id=p.household_id
               WHERE r.id=? AND r.chat_id=? AND r.status='scheduled' AND c.cancelled=0
               AND h.cooperative_consent=1 AND h.data_processing_consent=1""", (record_id, chat_id),
        ).fetchone()
        if (not row or area_key(row["locality"] or "") != area_key(row["area"])
                or (today - datetime.fromisoformat(row["starts_at"]).date()).days not in {1, 2}):
            return False
        conn.execute("UPDATE vaccination_records SET status=? WHERE id=?", ("completed" if completed else "missed", record_id))
    return True


async def send_due(application, today: date | None = None) -> None:
    today = today or datetime.now(_ZONE).date()
    with db.connection() as conn:
        records = conn.execute(
            """SELECT r.*,c.vaccine,c.venue,c.starts_at,c.cancelled,c.area,p.locality,a.nickname
               FROM vaccination_records r JOIN vaccination_campaigns c ON c.id=r.campaign_id AND c.revision=r.revision
               JOIN farmer_profiles p ON p.chat_id=r.chat_id JOIN households h ON h.id=p.household_id
               JOIN animals a ON a.id=r.animal_id AND a.household_id=h.id
               WHERE r.status='scheduled' AND h.cooperative_consent=1 AND h.data_processing_consent=1"""
        ).fetchall()
    for row in records:
        if area_key(row["locality"] or "") != area_key(row["area"]):
            continue
        starts = datetime.fromisoformat(row["starts_at"])
        day = (today - starts.date()).days
        if day > 2 and not row["cancelled"]:
            with db.connection() as conn:
                conn.execute("UPDATE vaccination_records SET status='unconfirmed' WHERE id=? AND status='scheduled'", (row["id"],))
            continue
        kind = "cancelled" if row["cancelled"] else {-1: "reminder", 1: "confirm", 2: "final"}.get(day)
        if kind is None and (day < 0 or (day == 0 and row["revision"] > 1)):
            kind = "schedule"
        if not kind:
            continue
        with db.connection() as conn:
            claim = conn.execute(
                """INSERT OR IGNORE INTO vaccination_notices(record_id,kind,status,created_at)
                   SELECT r.id,?,'unconfirmed',? FROM vaccination_records r JOIN vaccination_campaigns c
                   ON c.id=r.campaign_id AND c.revision=r.revision
                   WHERE r.id=? AND r.status='scheduled' AND c.cancelled=?""",
                (kind, db.now_iso(), row["id"], row["cancelled"]),
            )
        if claim.rowcount != 1:
            continue
        options = {}
        details = f"{row['nickname']} · {row['vaccine']}\n{starts:%d %b %Y, %H:%M} IST · {row['venue']}"
        with use_language(db.chat_language(row["chat_id"])):
            if kind in {"confirm", "final"}:
                text = ui("ಈ ಲಸಿಕೆ ನೀಡಲಾಗಿದೆಯೇ?", "Was this vaccination completed?") + "\n" + details
                options["reply_markup"] = InlineKeyboardMarkup([[
                    InlineKeyboardButton(ui("ಹೌದು", "Yes"), callback_data=f"vax:{row['id']}:yes"),
                    InlineKeyboardButton(ui("ಇಲ್ಲ", "No"), callback_data=f"vax:{row['id']}:no"),
                ]])
            else:
                if kind == "cancelled":
                    title = ui("ಲಸಿಕೆ ಕಾರ್ಯಕ್ರಮ ರದ್ದಾಗಿದೆ", "Vaccination schedule cancelled")
                elif row["revision"] > 1:
                    title = ui("ಲಸಿಕೆ ವೇಳಾಪಟ್ಟಿ ಬದಲಾಗಿದೆ", "Vaccination schedule updated")
                else:
                    title = ui("ಲಸಿಕೆ ವೇಳಾಪಟ್ಟಿ", "Vaccination schedule")
                text = title + "\n" + details
        try:
            await application.bot.send_message(chat_id=row["chat_id"], text=text, **options)
        except Exception:
            continue
        with db.connection() as conn:
            conn.execute("UPDATE vaccination_notices SET status='sent' WHERE record_id=? AND kind=?", (row["id"], kind))
