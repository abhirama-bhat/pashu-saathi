from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import settings
from app.language import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.database_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS households (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                herd_size_estimate INTEGER NOT NULL DEFAULT 0,
                cooperative_consent INTEGER NOT NULL DEFAULT 0,
                consent_at TEXT,
                data_processing_consent INTEGER NOT NULL DEFAULT 0,
                data_processing_consent_at TEXT,
                data_processing_consent_version TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS telegram_preferences (
                chat_id INTEGER PRIMARY KEY,
                language TEXT NOT NULL CHECK(language IN ('kn', 'en'))
            );
            CREATE TABLE IF NOT EXISTS telegram_households (
                chat_id INTEGER PRIMARY KEY,
                household_id INTEGER NOT NULL UNIQUE REFERENCES households(id)
            );
            CREATE TABLE IF NOT EXISTS farmer_profiles (
                chat_id INTEGER PRIMARY KEY,
                household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
                name TEXT,
                phone TEXT,
                locality TEXT
            );
            CREATE TABLE IF NOT EXISTS animals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                household_id INTEGER NOT NULL REFERENCES households(id),
                nickname TEXT NOT NULL,
                age_band TEXT NOT NULL DEFAULT 'unknown',
                notes TEXT NOT NULL DEFAULT '',
                vet_confirmed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS animal_photos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                animal_id INTEGER NOT NULL REFERENCES animals(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cases (
                id TEXT PRIMARY KEY,
                chat_id INTEGER,
                animal_id INTEGER REFERENCES animals(id),
                source TEXT NOT NULL,
                source_text TEXT NOT NULL DEFAULT '',
                transcript TEXT NOT NULL DEFAULT '',
                facts_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL,
                triage_status TEXT NOT NULL DEFAULT 'human_review_required',
                contact_priority TEXT NOT NULL DEFAULT 'standard',
                rule_version TEXT NOT NULL DEFAULT 'disabled',
                llm_cache_hit INTEGER NOT NULL DEFAULT 0,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT,
                acknowledged_by TEXT,
                outcome TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                animal_id INTEGER NOT NULL REFERENCES animals(id),
                chat_id INTEGER,
                kind TEXT NOT NULL,
                due_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'scheduled',
                created_at TEXT NOT NULL,
                sent_at TEXT,
                completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id TEXT REFERENCES cases(id),
                event_type TEXT NOT NULL,
                actor TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS llm_cache (
                cache_key TEXT PRIMARY KEY,
                transcript TEXT NOT NULL,
                prompt_version TEXT NOT NULL,
                model TEXT NOT NULL,
                facts_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS human_contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'demo contact',
                priority INTEGER NOT NULL DEFAULT 1,
                simulated INTEGER NOT NULL DEFAULT 1,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS emergency_contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                display_name TEXT NOT NULL,
                phone_number TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 1,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS case_attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'image',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS case_locations (
                case_id TEXT PRIMARY KEY REFERENCES cases(id) ON DELETE CASCADE,
                state TEXT NOT NULL,
                latitude REAL,
                longitude REAL,
                landmark TEXT
            );
            CREATE TABLE IF NOT EXISTS emergency_windows (
                case_id TEXT PRIMARY KEY REFERENCES cases(id) ON DELETE CASCADE,
                backup_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS consultation_commissions (
                case_id TEXT PRIMARY KEY REFERENCES cases(id) ON DELETE CASCADE,
                fee_rupees INTEGER NOT NULL,
                rate_bps INTEGER NOT NULL CHECK(rate_bps BETWEEN 0 AND 10000),
                payable_paise INTEGER NOT NULL CHECK(payable_paise >= 0),
                collected_paise INTEGER NOT NULL DEFAULT 0 CHECK(collected_paise >= 0),
                recorded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS commission_policy (
                id INTEGER PRIMARY KEY CHECK(id=1),
                rate_bps INTEGER NOT NULL CHECK(rate_bps BETWEEN 0 AND 10000)
            );
            CREATE TABLE IF NOT EXISTS reviewer_recommendations (
                id INTEGER PRIMARY KEY,
                cooperative_id INTEGER NOT NULL,
                nominee_chat_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','approved','declined')),
                created_at TEXT NOT NULL,
                decided_at TEXT,
                decided_by TEXT,
                UNIQUE(cooperative_id, nominee_chat_id)
            );
            CREATE TABLE IF NOT EXISTS managed_stakeholders (
                chat_id INTEGER PRIMARY KEY,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('reviewer','cooperative')),
                enabled INTEGER NOT NULL,
                vip INTEGER NOT NULL,
                reviewer_ids_json TEXT NOT NULL,
                areas_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vaccination_campaigns (
                id INTEGER PRIMARY KEY, owner TEXT NOT NULL, area TEXT NOT NULL,
                vaccine TEXT NOT NULL, venue TEXT NOT NULL, starts_at TEXT NOT NULL,
                cancelled INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS vaccination_records (
                id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES vaccination_campaigns(id) ON DELETE CASCADE,
                animal_id INTEGER NOT NULL REFERENCES animals(id) ON DELETE CASCADE,
                chat_id INTEGER NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'scheduled',
                UNIQUE(campaign_id, animal_id, revision)
            );
            CREATE TABLE IF NOT EXISTS vaccination_notices (
                record_id INTEGER NOT NULL REFERENCES vaccination_records(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY(record_id, kind)
            );
            CREATE TABLE IF NOT EXISTS demo_photo_assessments (
                attachment_id INTEGER PRIMARY KEY REFERENCES case_attachments(id) ON DELETE CASCADE,
                assessment_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS case_transcript_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                chat_id INTEGER NOT NULL,
                revision INTEGER NOT NULL,
                source TEXT NOT NULL,
                transcript TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(case_id,revision)
            );
            CREATE INDEX IF NOT EXISTS idx_cases_status_due ON cases(status,next_attempt_at);
            CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
            CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(status,due_at);
            """
        )
        household_columns = {row["name"] for row in conn.execute("PRAGMA table_info(households)")}
        if "herd_size_estimate" not in household_columns:
            conn.execute("ALTER TABLE households ADD COLUMN herd_size_estimate INTEGER NOT NULL DEFAULT 0")
        for column, definition in (
            ("data_processing_consent", "INTEGER NOT NULL DEFAULT 0"),
            ("data_processing_consent_at", "TEXT"),
            ("data_processing_consent_version", "TEXT"),
        ):
            if column not in household_columns:
                conn.execute(f"ALTER TABLE households ADD COLUMN {column} {definition}")
        reminder_columns = {row["name"] for row in conn.execute("PRAGMA table_info(reminders)")}
        if "completed_at" not in reminder_columns:
            conn.execute("ALTER TABLE reminders ADD COLUMN completed_at TEXT")
        case_columns = {row["name"] for row in conn.execute("PRAGMA table_info(cases)")}
        if "contact_priority" not in case_columns:
            conn.execute("ALTER TABLE cases ADD COLUMN contact_priority TEXT NOT NULL DEFAULT 'standard'")


def log_event(event_type: str, *, case_id: str | None = None, actor: str = "system", payload: dict[str, Any] | None = None) -> None:
    with connection() as conn:
        conn.execute(
            "INSERT INTO events(case_id,event_type,actor,payload_json,created_at) VALUES(?,?,?,?,?)",
            (case_id, event_type, actor, json.dumps(payload or {}, ensure_ascii=False), now_iso()),
        )


def ensure_demo_household() -> int:
    with connection() as conn:
        row = conn.execute("SELECT id,name FROM households ORDER BY id LIMIT 1").fetchone()
        if row:
            if row["name"] == "Hackathon Demo Household":
                conn.execute("UPDATE households SET name=? WHERE id=?", ("Primary household", row["id"]))
                conn.execute(
                    "INSERT INTO events(case_id,event_type,actor,payload_json,created_at) VALUES(NULL,?,?,?,?)",
                    (
                        "generated_household_label_updated",
                        "system",
                        json.dumps({"household_id": int(row["id"]), "new_label": "Primary household"}),
                        now_iso(),
                    ),
                )
            return int(row["id"])
        cur = conn.execute(
            "INSERT INTO households(name,cooperative_consent,created_at) VALUES(?,0,?)",
            ("Primary household", now_iso()),
        )
        household_id = int(cur.lastrowid)
    log_event("demo_household_created", actor="system")
    return household_id


def telegram_household(chat_id: int) -> int:
    with connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT household_id FROM telegram_households WHERE chat_id=?", (chat_id,)).fetchone()
        if row:
            return int(row["household_id"])
        household = conn.execute(
            "INSERT INTO households(name,cooperative_consent,created_at) VALUES(?,0,?)",
            ("Telegram household", now_iso()),
        )
        household_id = int(household.lastrowid)
        conn.execute("INSERT INTO telegram_households VALUES(?,?)", (chat_id, household_id))
        return household_id


def farmer_profile(chat_id: int) -> dict[str, Any]:
    with connection() as conn:
        row = conn.execute("SELECT name,phone,locality FROM farmer_profiles WHERE chat_id=?", (chat_id,)).fetchone()
    return dict(row) if row else {}


def set_farmer_profile_field(chat_id: int, household_id: int, field: str, value: str | None) -> None:
    if field not in {"name", "phone", "locality"}:
        raise ValueError("Unknown farmer profile field")
    with connection() as conn:
        conn.execute(
            f"""INSERT INTO farmer_profiles(chat_id,household_id,{field}) VALUES(?,?,?)
                ON CONFLICT(chat_id) DO UPDATE SET {field}=excluded.{field}
                WHERE farmer_profiles.household_id=excluded.household_id""",
            (chat_id, household_id, value),
        )


def assigned_farmer_contact(case_id: str, actor: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            """SELECT p.name,p.phone FROM cases c JOIN farmer_profiles p ON p.chat_id=c.chat_id
               JOIN households h ON h.id=p.household_id WHERE c.id=? AND c.acknowledged_by=?
               AND h.data_processing_consent=1 AND p.name IS NOT NULL AND p.phone IS NOT NULL""",
            (case_id, actor),
        ).fetchone()
    return dict(row) if row else None


def delete_farmer_profile(chat_id: int) -> None:
    with connection() as conn:
        conn.execute("DELETE FROM farmer_profiles WHERE chat_id=?", (chat_id,))


def set_cooperative_sharing(household_id: int, enabled: bool) -> None:
    with connection() as conn:
        conn.execute("UPDATE households SET cooperative_consent=? WHERE id=?", (enabled, household_id))


def list_households() -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute("SELECT * FROM households ORDER BY id").fetchall()
    return [dict(row) for row in rows]


def chat_language(chat_id: int | None) -> str:
    if chat_id is None:
        return DEFAULT_LANGUAGE
    with connection() as conn:
        row = conn.execute("SELECT language FROM telegram_preferences WHERE chat_id=?", (chat_id,)).fetchone()
    return row["language"] if row else DEFAULT_LANGUAGE


def set_chat_language(chat_id: int, language: str) -> None:
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError("Unsupported chat language.")
    with connection() as conn:
        conn.execute(
            "INSERT INTO telegram_preferences(chat_id, language) VALUES(?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET language=excluded.language",
            (chat_id, language),
        )


def set_herd_size(household_id: int, count: int, actor: str = "caretaker") -> None:
    count = int(count)
    if count < 0:
        raise ValueError("Herd size cannot be negative.")
    with connection() as conn:
        cur = conn.execute("UPDATE households SET herd_size_estimate=? WHERE id=?", (count, household_id))
        if cur.rowcount == 0:
            raise ValueError("Household does not exist.")
    log_event("herd_size_estimate_updated", actor=actor, payload={"household_id": household_id, "count": count})


def data_processing_consent(household_id: int) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            "SELECT data_processing_consent,data_processing_consent_at,data_processing_consent_version "
            "FROM households WHERE id=?",
            (household_id,),
        ).fetchone()
    return dict(row) if row else None


def set_data_processing_consent(household_id: int, consent: bool, version: str) -> None:
    timestamp = now_iso()
    with connection() as conn:
        cur = conn.execute(
            "UPDATE households SET data_processing_consent=?,data_processing_consent_at=?,"
            "data_processing_consent_version=? WHERE id=?",
            (int(consent), timestamp, version if consent else None, household_id),
        )
        if cur.rowcount == 0:
            raise ValueError("Household does not exist.")
    log_event(
        "demo_data_consent_changed",
        actor="caretaker",
        payload={"household_id": household_id, "consent": consent, "version": version if consent else None},
    )


def create_animal(household_id: int, nickname: str, age_band: str = "unknown", notes: str = "") -> int:
    with connection() as conn:
        cur = conn.execute(
            "INSERT INTO animals(household_id,nickname,age_band,notes,created_at) VALUES(?,?,?,?,?)",
            (household_id, nickname.strip(), age_band.strip() or "unknown", notes.strip(), now_iso()),
        )
        animal_id = int(cur.lastrowid)
    log_event("animal_registered", actor="caretaker", payload={"animal_id": animal_id, "nickname": nickname.strip()})
    return animal_id


def list_animals(household_id: int | None = None) -> list[dict[str, Any]]:
    query = """SELECT a.*,h.name AS household_name,
                      (SELECT COUNT(*) FROM animal_photos p WHERE p.animal_id=a.id) AS photo_count
               FROM animals a JOIN households h ON h.id=a.household_id"""
    args: tuple[Any, ...] = ()
    if household_id is not None:
        query += " WHERE a.household_id=?"
        args = (household_id,)
    query += " ORDER BY a.id"
    with connection() as conn:
        rows = conn.execute(query, args).fetchall()
    return [dict(row) for row in rows]


def delete_reference_photos(household_id: int) -> tuple[int, int]:
    with connection() as conn:
        rows = conn.execute(
            "SELECT p.id,p.path FROM animal_photos p JOIN animals a ON a.id=p.animal_id WHERE a.household_id=?",
            (household_id,),
        ).fetchall()
        conn.execute(
            "DELETE FROM animal_photos WHERE animal_id IN (SELECT id FROM animals WHERE household_id=?)",
            (household_id,),
        )
    removed, failed = _delete_upload_files([row["path"] for row in rows])
    log_event(
        "animal_reference_photos_deleted",
        actor="caretaker",
        payload={"household_id": household_id, "records": len(rows), "files_removed": removed, "files_unavailable": failed},
    )
    return len(rows), failed


def _delete_upload_files(paths: list[str]) -> tuple[int, int]:
    upload_root = settings.uploads_path.resolve()
    removed = 0
    failed = 0
    for value in paths:
        try:
            path = Path(value).resolve()
            if upload_root not in path.parents:
                failed += 1
                continue
            if path.exists():
                path.unlink()
            removed += 1
        except OSError:
            failed += 1
    return removed, failed


def get_animal(animal_id: int) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            "SELECT a.*,h.name AS household_name FROM animals a JOIN households h ON h.id=a.household_id WHERE a.id=?",
            (animal_id,),
        ).fetchone()
    return dict(row) if row else None


def create_case(
    *,
    chat_id: int | None,
    animal_id: int | None,
    source: str,
    source_text: str = "",
    transcript: str = "",
    facts: dict[str, Any] | None = None,
    status: str = "received",
    triage_status: str = "human_review_required",
    contact_priority: str = "standard",
    llm_cache_hit: bool = False,
) -> str:
    case_id = uuid.uuid4().hex[:10].upper()
    timestamp = now_iso()
    with connection() as conn:
        conn.execute(
            """INSERT INTO cases(id,chat_id,animal_id,source,source_text,transcript,facts_json,status,
                                 triage_status,contact_priority,llm_cache_hit,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (case_id, chat_id, animal_id, source, source_text, transcript,
             json.dumps(facts or {}, ensure_ascii=False), status, triage_status, contact_priority,
             int(llm_cache_hit), timestamp, timestamp),
        )
    log_event("case_received", case_id=case_id, actor=source, payload={"animal_id": animal_id})
    return case_id


def add_case_transcript_version(case_id: str, chat_id: int, source: str, transcript: str) -> None:
    with connection() as conn:
        revision = int(
            conn.execute(
                "SELECT COALESCE(MAX(revision),0)+1 FROM case_transcript_versions WHERE case_id=?",
                (case_id,),
            ).fetchone()[0]
        )
        conn.execute(
            "INSERT INTO case_transcript_versions(case_id,chat_id,revision,source,transcript,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (case_id, chat_id, revision, source, transcript, now_iso()),
        )
    log_event(
        "caretaker_transcript_version_saved",
        case_id=case_id,
        actor="caretaker",
        payload={"revision": revision, "source": source},
    )


def add_case_attachment(case_id: str, path: Path, media_type: str = "image") -> None:
    with connection() as conn:
        conn.execute(
            "INSERT INTO case_attachments(case_id,path,media_type,created_at) VALUES(?,?,?,?)",
            (case_id, str(path), media_type, now_iso()),
        )
    log_event("case_attachment_added", case_id=case_id, actor="caretaker", payload={"media_type": media_type})


def case_attachments(case_id: str) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute("SELECT * FROM case_attachments WHERE case_id=? ORDER BY id", (case_id,)).fetchall()
    return [dict(row) for row in rows]


def list_emergency_contacts(active_only: bool = True) -> list[dict[str, Any]]:
    query = "SELECT * FROM emergency_contacts"
    if active_only:
        query += " WHERE active=1"
    query += " ORDER BY priority,id"
    with connection() as conn:
        rows = conn.execute(query).fetchall()
    return [dict(row) for row in rows]


def update_case(
    case_id: str, *, expected_status: str | None = None, **fields: Any,
) -> bool:
    allowed = {
        "animal_id", "source_text", "transcript", "facts_json", "status", "triage_status",
        "contact_priority", "rule_version", "llm_cache_hit", "attempt_count", "next_attempt_at",
        "acknowledged_by", "outcome", "chat_id",
    }
    updates = {key: value for key, value in fields.items() if key in allowed}
    if not updates:
        return False
    updates["updated_at"] = now_iso()
    assignments = ", ".join(f"{column}=?" for column in updates)
    with connection() as conn:
        row = conn.execute(
            f"UPDATE cases SET {assignments} WHERE id=? AND (? IS NULL OR status=?)",
            (*updates.values(), case_id, expected_status, expected_status),
        )
    return row.rowcount == 1


def get_case(case_id: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            """SELECT c.*,a.nickname AS animal_name,
               COALESCE((SELECT MAX(revision) FROM case_transcript_versions WHERE case_id=c.id),0) AS transcript_revision
               FROM cases c
               LEFT JOIN animals a ON a.id=c.animal_id WHERE c.id=?""",
            (case_id,),
        ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["facts"] = json.loads(result.pop("facts_json") or "{}")
    return result


def get_case_for_chat(case_id: str, chat_id: int) -> dict[str, Any] | None:
    case = get_case(case_id)
    return case if case and case.get("chat_id") == chat_id else None


def request_case_location(case_id: str, chat_id: int) -> bool:
    with connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """INSERT OR IGNORE INTO case_locations(case_id,state)
               SELECT id,'requested' FROM cases WHERE id=? AND chat_id=? AND status!='closed'""",
            (case_id, chat_id),
        )
        if row.rowcount != 1:
            return False
        conn.execute(
            """UPDATE case_locations SET state='skipped' WHERE case_id!=?
               AND state IN ('requested','manual') AND case_id IN (SELECT id FROM cases WHERE chat_id=?)""",
            (case_id, chat_id),
        )
    return True


def pending_case_location(chat_id: int) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            """SELECT l.case_id,l.state FROM case_locations l JOIN cases c ON c.id=l.case_id
               WHERE c.chat_id=? AND c.status!='closed' AND l.state IN ('requested','manual')""", (chat_id,),
        ).fetchone()
    return dict(row) if row else None


def update_case_location(
    case_id: str, chat_id: int, state: str, *, latitude: float | None = None,
    longitude: float | None = None, landmark: str | None = None,
) -> bool:
    with connection() as conn:
        row = conn.execute(
            """UPDATE case_locations SET state=?,latitude=?,longitude=?,landmark=?
               WHERE case_id=? AND state IN ('requested','manual')
               AND case_id IN (SELECT id FROM cases WHERE chat_id=? AND status!='closed')""",
            (state, latitude, longitude, landmark, case_id, chat_id),
        )
    return row.rowcount == 1


def reviewer_case_location(case_id: str, actor: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            """SELECT l.latitude,l.longitude,l.landmark FROM case_locations l JOIN cases c ON c.id=l.case_id
               WHERE l.case_id=? AND l.state='shared' AND c.acknowledged_by=?""",
            (case_id, actor),
        ).fetchone()
    return dict(row) if row else None


def delete_case_content(case_id: str, chat_id: int) -> tuple[bool, int, int]:
    """Remove report text, extracted facts, cache copy, and local case photos.

    Keep the case's minimal workflow state and event history so audit events
    still point to a real case. Paths are deleted only under uploads_path.
    """
    with connection() as conn:
        case = conn.execute(
            "SELECT id,chat_id,transcript,source_text FROM cases WHERE id=?",
            (case_id,),
        ).fetchone()
        if not case or case["chat_id"] != chat_id:
            return False, 0, 0
        attachments = conn.execute(
            "SELECT path FROM case_attachments WHERE case_id=?",
            (case_id,),
        ).fetchall()
        source_text = case["source_text"] or ""
        transcript = case["transcript"] or ""
        if transcript:
            conn.execute("DELETE FROM llm_cache WHERE transcript=?", (transcript,))
        if source_text and source_text != transcript:
            conn.execute("DELETE FROM llm_cache WHERE transcript=?", (source_text,))
        conn.execute("DELETE FROM case_attachments WHERE case_id=?", (case_id,))
        conn.execute("DELETE FROM case_locations WHERE case_id=?", (case_id,))
        transcript_versions = conn.execute(
            "SELECT COUNT(*) FROM case_transcript_versions WHERE case_id=?",
            (case_id,),
        ).fetchone()[0]
        conn.execute("DELETE FROM case_transcript_versions WHERE case_id=?", (case_id,))
        conn.execute(
            "UPDATE cases SET source_text='',transcript='',facts_json='{}',updated_at=? WHERE id=?",
            (now_iso(), case_id),
        )
    files_removed, files_unavailable = _delete_upload_files([row["path"] for row in attachments])
    log_event(
        "case_content_deleted",
        case_id=case_id,
        actor="caretaker",
        payload={
            "photo_records": len(attachments),
            "transcript_versions_removed": int(transcript_versions),
            "files_removed": files_removed,
            "files_unavailable": files_unavailable,
        },
    )
    return True, len(attachments), files_unavailable


def list_cases_for_chat(chat_id: int, *, animal_id: int | None = None, limit: int = 10) -> list[dict[str, Any]]:
    query = """SELECT c.id,c.animal_id,a.nickname AS animal_name,c.status,c.triage_status,
                      c.acknowledged_by,c.outcome,c.created_at,c.updated_at
               FROM cases c LEFT JOIN animals a ON a.id=c.animal_id WHERE c.chat_id=?"""
    params: list[Any] = [chat_id]
    if animal_id is not None:
        query += " AND c.animal_id=?"
        params.append(animal_id)
    query += " ORDER BY c.created_at DESC LIMIT ?"
    params.append(max(1, min(int(limit), 50)))
    with connection() as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def pending_cases(now: str | None = None) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """SELECT * FROM cases
               WHERE source GLOB 'telegram_*' AND ((status='routing_pending' AND next_attempt_at IS NULL)
                  OR (status IN ('awaiting_human_ack','delivery_unconfirmed')
                      AND next_attempt_at IS NOT NULL AND next_attempt_at<=?))
               ORDER BY COALESCE(next_attempt_at,created_at)""",
            (now or now_iso(),),
        ).fetchall()
    return [dict(row) for row in rows]


def claim_escalation_attempt(case_id: str, expected_status: str, expected_attempt_count: int) -> int | None:
    """Atomically claim an outbound attempt so two scheduler paths cannot send it twice."""
    if expected_status not in {"routing_pending", "delivery_unconfirmed", "awaiting_human_ack"}:
        return None
    with connection() as conn:
        cur = conn.execute(
            """UPDATE cases SET status='sending_contact',attempt_count=attempt_count+1,
                      next_attempt_at=NULL,updated_at=?
               WHERE id=? AND status=? AND attempt_count=?""",
            (now_iso(), case_id, expected_status, expected_attempt_count),
        )
        if cur.rowcount != 1:
            return None
        attempt_number = expected_attempt_count + 1
        conn.execute(
            "INSERT INTO events(case_id,event_type,actor,payload_json,created_at) VALUES(?,?,?,?,?)",
            (
                case_id,
                "escalation_attempt_started",
                "python_orchestrator",
                json.dumps({"attempt": attempt_number, "simulated": True}),
                now_iso(),
            ),
        )
    return attempt_number


def recover_interrupted_escalation_sends() -> int:
    """Make crash-interrupted contact sends explicitly uncertain and retryable."""
    with connection() as conn:
        rows = conn.execute(
            "SELECT id FROM cases WHERE status='sending_contact' AND source GLOB 'telegram_*'"
        ).fetchall()
        case_ids = [str(row["id"]) for row in rows]
        for case_id in case_ids:
            conn.execute(
                "UPDATE cases SET status='delivery_unconfirmed',next_attempt_at=?,updated_at=? WHERE id=? AND status='sending_contact'",
                (now_iso(), now_iso(), case_id),
            )
            conn.execute(
                "INSERT INTO events(case_id,event_type,actor,payload_json,created_at) VALUES(?,?,?,?,?)",
                (
                    case_id,
                    "escalation_send_interrupted",
                    "system",
                    json.dumps({"delivery_state": "unconfirmed", "simulated": True}),
                    now_iso(),
                ),
            )
    return len(case_ids)


_CURRENT_REVIEWER = """(
    SELECT json_extract(e.payload_json, '$.reviewer_actor') FROM events e
    WHERE e.case_id=cases.id AND e.event_type='escalation_summary_sent'
    ORDER BY e.id DESC LIMIT 1
)"""
_STANDARD_BROADCAST = """EXISTS (
    SELECT 1 FROM events b WHERE b.case_id=cases.id AND b.event_type='standard_broadcast_started'
)"""
_OFFER_AVAILABLE = f"""(
    (NOT EXISTS (SELECT 1 FROM emergency_windows w WHERE w.case_id=cases.id)
        AND NOT {_STANDARD_BROADCAST}
        AND {_CURRENT_REVIEWER}=:actor)
    OR EXISTS (
        SELECT 1 FROM events e WHERE e.case_id=cases.id AND e.event_type='escalation_summary_sent'
        AND json_extract(e.payload_json, '$.reviewer_actor')=:actor
        AND ({_STANDARD_BROADCAST} OR EXISTS (
            SELECT 1 FROM emergency_windows w WHERE w.case_id=cases.id AND w.expires_at>:now
        ))
    )
)"""


def emergency_window(case_id: str, backup_at: str, expires_at: str) -> dict[str, str]:
    with connection() as conn:
        conn.execute("INSERT OR IGNORE INTO emergency_windows VALUES(?,?,?)", (case_id, backup_at, expires_at))
        row = conn.execute("SELECT backup_at,expires_at FROM emergency_windows WHERE case_id=?", (case_id,)).fetchone()
    return dict(row)


def admin_dashboard_metrics() -> dict[str, int]:
    with connection() as conn:
        row = conn.execute(
            """SELECT (SELECT COUNT(*) FROM telegram_households) AS farmers,
                      (SELECT COUNT(*) FROM animals) AS animals,
                      (SELECT COUNT(*) FROM cases WHERE contact_priority='priority'
                        AND status IN ('routing_pending','sending_contact','awaiting_human_ack','delivery_unconfirmed')
                        AND (NOT EXISTS (SELECT 1 FROM emergency_windows WHERE case_id=cases.id)
                             OR EXISTS (SELECT 1 FROM emergency_windows WHERE case_id=cases.id AND expires_at>?)))
                        AS pending_emergencies,
                      (SELECT COUNT(*) FROM cases WHERE status!='closed') AS open_cases,
                      (SELECT COUNT(*) FROM cases WHERE status='closed') AS closed_cases,
                      (SELECT COALESCE(SUM(payable_paise),0) FROM consultation_commissions) AS payable_paise,
                      (SELECT COALESCE(SUM(collected_paise),0) FROM consultation_commissions) AS collected_paise""",
            (now_iso(),),
        ).fetchone()
    return dict(row)


def commission_register() -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """SELECT case_id,fee_rupees,rate_bps,payable_paise,collected_paise
               FROM consultation_commissions ORDER BY recorded_at DESC LIMIT 100"""
        ).fetchall()
    return [dict(row) for row in rows]


def commission_rate(conn: sqlite3.Connection | None = None) -> int:
    if conn is None:
        with connection() as database:
            return commission_rate(database)
    row = conn.execute("SELECT rate_bps FROM commission_policy WHERE id=1").fetchone()
    return row["rate_bps"] if row else getattr(settings, "consultation_commission_bps", 500)


def set_commission_rate(admin: str, rate_bps: int) -> bool:
    if type(rate_bps) is not int or not 0 <= rate_bps <= 10000:
        return False
    with connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = commission_rate(conn)
        if old == rate_bps:
            return True
        conn.execute(
            "INSERT INTO commission_policy VALUES(1,?) ON CONFLICT(id) DO UPDATE SET rate_bps=excluded.rate_bps",
            (rate_bps,),
        )
        conn.execute(
            "INSERT INTO events(event_type,actor,payload_json,created_at) VALUES(?,?,?,?)",
            ("commission_rate_changed", admin, json.dumps({"previous_bps": old, "rate_bps": rate_bps}), now_iso()),
        )
    return True


def record_commission_collection(case_id: str, admin: str, collected_paise: int) -> bool:
    if type(collected_paise) is not int or collected_paise < 0:
        return False
    with connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT payable_paise,collected_paise FROM consultation_commissions WHERE case_id=?",
                           (case_id,)).fetchone()
        if not row or collected_paise > row["payable_paise"] or collected_paise == row["collected_paise"]:
            return False
        conn.execute("UPDATE consultation_commissions SET collected_paise=? WHERE case_id=?", (collected_paise, case_id))
        conn.execute(
            "INSERT INTO events(case_id,event_type,actor,payload_json,created_at) VALUES(?,?,?,?,?)",
            (case_id, "commission_collection_recorded", admin, json.dumps({
                "previous_paise": row["collected_paise"], "collected_paise": collected_paise,
            }), now_iso()),
        )
    return True


def cooperative_dashboard_metrics(
    reviewer_chat_ids: tuple[int, ...], areas: tuple[str, ...] | None = None,
) -> dict[str, int]:
    actors = tuple(f"simulated_team_member:{chat_id}" for chat_id in reviewer_chat_ids)
    with connection() as conn:
        conn.create_function("area_key", 1, lambda value: " ".join((value or "").split()).casefold())
        row = conn.execute(
            """WITH scope AS (SELECT value FROM json_each(:actors)),
                 visible AS (
                   SELECT c.* FROM cases c
                   LEFT JOIN animals a ON a.id=c.animal_id
                   LEFT JOIN farmer_profiles p ON p.chat_id=c.chat_id
                   JOIN households h ON h.id=COALESCE(a.household_id,p.household_id)
                   WHERE h.cooperative_consent=1 AND h.data_processing_consent=1
                   AND (:areas IS NULL OR area_key(p.locality) IN (SELECT value FROM json_each(:areas)))
                   AND (c.acknowledged_by IN (SELECT value FROM scope)
                        OR (c.acknowledged_by IS NULL
                            AND c.status IN ('awaiting_human_ack','delivery_unconfirmed','sending_contact')
                            AND NOT EXISTS (SELECT 1 FROM emergency_windows w WHERE w.case_id=c.id AND w.expires_at<=:now)
                            AND EXISTS (SELECT 1 FROM events e WHERE e.case_id=c.id
                               AND e.event_type='escalation_summary_sent'
                               AND json_extract(e.payload_json,'$.reviewer_actor') IN (SELECT value FROM scope))))
                 )
                 SELECT COUNT(*) FILTER (WHERE status='closed' AND outcome='completed') AS closed_cases,
                        COUNT(*) FILTER (WHERE status='acknowledged') AS active_cases,
                        COUNT(*) FILTER (WHERE acknowledged_by IS NULL) AS pending_cases,
                        COUNT(*) FILTER (WHERE contact_priority='priority') AS emergency_cases
                 FROM visible""",
            {"actors": json.dumps(actors), "areas": None if areas is None else json.dumps(areas), "now": now_iso()},
        ).fetchone()
    return {"reviewers": len(actors), **dict(row)}


def recommend_reviewer(cooperative_id: int, nominee: int, name: str) -> bool:
    if type(nominee) is not int or not 1 <= nominee < 2**52 or nominee == cooperative_id:
        return False
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        return False
    with connection() as conn:
        row = conn.execute(
            """INSERT OR IGNORE INTO reviewer_recommendations(cooperative_id,nominee_chat_id,display_name,created_at)
               VALUES(?,?,?,?)""",
            (cooperative_id, nominee, name.strip(), now_iso()),
        )
    return row.rowcount == 1


def reviewer_recommendations(cooperative_id: int | None = None) -> list[dict[str, Any]]:
    with connection() as conn:
        if cooperative_id is None:
            rows = conn.execute(
                """SELECT id,display_name,state,nominee_chat_id FROM reviewer_recommendations
                   ORDER BY (state='pending') DESC,id DESC LIMIT 100"""
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT id,display_name,state FROM reviewer_recommendations
                   WHERE cooperative_id=? ORDER BY id DESC LIMIT 100""", (cooperative_id,),
            ).fetchall()
    return [dict(row) for row in rows]


def decide_reviewer_recommendation(recommendation_id: int, admin_id: int, decision: str) -> bool:
    if type(recommendation_id) is not int or decision not in ("approved", "declined"):
        return False
    with connection() as conn:
        row = conn.execute(
            """UPDATE reviewer_recommendations SET state=?,decided_by=?,decided_at=?
               WHERE id=? AND state='pending'""",
            (decision, f"admin:{admin_id}", now_iso(), recommendation_id),
        )
    return row.rowcount == 1


def managed_stakeholders(chat_id: int | None = None, role: str | None = None) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """SELECT * FROM managed_stakeholders
               WHERE (? IS NULL OR chat_id=?) AND (? IS NULL OR role=?) ORDER BY display_name,chat_id""",
            (chat_id, chat_id, role, role),
        ).fetchall()
    return [
        {**{key: row[key] for key in ("chat_id", "display_name", "role", "enabled", "vip")},
         "reviewer_ids": json.loads(row["reviewer_ids_json"]), "areas": json.loads(row["areas_json"])}
        for row in rows
    ]


def save_managed_stakeholder(account: dict[str, Any], admin: int) -> bool:
    account_id = account["chat_id"]
    values = (
        account_id, account["display_name"], account["role"], account["enabled"], account["vip"],
        json.dumps(account["reviewer_ids"]), json.dumps(account["areas"]),
    )
    with connection() as conn:
        changed = conn.execute(
            """INSERT INTO managed_stakeholders VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(chat_id) DO UPDATE SET display_name=excluded.display_name,
               enabled=excluded.enabled,vip=excluded.vip,reviewer_ids_json=excluded.reviewer_ids_json,
               areas_json=excluded.areas_json WHERE managed_stakeholders.role=excluded.role""",
            values,
        )
        if changed.rowcount != 1:
            return False
        conn.execute(
            "INSERT INTO events(event_type,actor,payload_json,created_at) VALUES(?,?,?,?)",
            ("stakeholder_account_saved", f"admin:{admin}", json.dumps({
                "chat_id": account_id, "role": account["role"], "enabled": account["enabled"],
                "vip": account["vip"], "reviewer_ids": account["reviewer_ids"], "areas": account["areas"],
            }), now_iso()),
        )
    return True


def reviewer_cases(actor: str) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            f"""SELECT cases.*, animals.nickname AS animal_name,
                (SELECT json_extract(payload_json,'$.rupees') FROM events
                 WHERE case_id=cases.id AND event_type IN ('cash_fee_quoted','cash_fee_corrected')
                 ORDER BY id DESC LIMIT 1) AS cash_fee
                FROM cases
                LEFT JOIN animals ON animals.id=cases.animal_id
                WHERE acknowledged_by=:actor OR
                (status IN ('awaiting_human_ack','delivery_unconfirmed','sending_contact') AND {_OFFER_AVAILABLE})
                ORDER BY cases.updated_at DESC""",
            {"actor": actor, "now": now_iso()},
        ).fetchall()
    return [dict(row) for row in rows]


def next_demo_photo(after: str) -> dict[str, Any] | None:
    restrict_to_test_chats = (
        getattr(settings, "open_farmer_registration", False)
        and not getattr(settings, "analyze_registered_farmer_photos", False)
    )
    allowed_chats = settings.photo_analysis_chat_ids if restrict_to_test_chats else ()
    scope = ""
    if restrict_to_test_chats:
        if not allowed_chats:
            return None
        scope = "AND c.chat_id IN (" + ",".join("?" for _ in allowed_chats) + ")"
    with connection() as conn:
        photo = conn.execute(
            f"""SELECT p.id,p.path FROM case_attachments p
               JOIN cases c ON c.id=p.case_id
               LEFT JOIN demo_photo_assessments a ON a.attachment_id=p.id
               WHERE p.media_type='image' AND p.created_at>=? AND a.attachment_id IS NULL
                 AND c.status='routing_pending' AND c.created_at>=?
                 AND c.source GLOB 'telegram_*' AND c.contact_priority!='priority'
                 {scope}
               ORDER BY p.id LIMIT 1""",
            (after, after, *allowed_chats),
        ).fetchone()
    return dict(photo) if photo else None


def save_demo_photo_assessment(attachment_id: int, assessment: dict[str, Any]) -> None:
    with connection() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO demo_photo_assessments(attachment_id,assessment_json)
               SELECT id,? FROM case_attachments WHERE id=?""",
            (json.dumps(assessment), attachment_id),
        )


def demo_photo_assessments(case_id: str, after: str) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """SELECT a.assessment_json FROM case_attachments p
               LEFT JOIN demo_photo_assessments a ON a.attachment_id=p.id
               WHERE p.case_id=? AND p.media_type='image' AND p.created_at>=? ORDER BY p.id""",
            (case_id, after),
        ).fetchall()
    return [json.loads(row["assessment_json"]) if row["assessment_json"] else {"status": "pending"} for row in rows]


def quote_cash_fee(case_id: str, actor: str, rupees: int) -> bool:
    if type(rupees) is not int or not 1 <= rupees <= 1000000:
        return False
    timestamp = now_iso()
    with connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rate_bps = commission_rate(conn)
        if not 0 <= rate_bps <= 10000:
            return False
        result = conn.execute(
            """INSERT INTO events(case_id,event_type,actor,payload_json,created_at)
               SELECT id,'cash_fee_quoted',?,?,? FROM cases
               WHERE id=? AND acknowledged_by=? AND status='acknowledged'
               AND chat_id IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM events WHERE case_id=cases.id AND event_type='cash_fee_quoted'
               )""",
            (actor, json.dumps({"rupees": rupees}), timestamp, case_id, actor),
        )
        if result.rowcount != 1:
            return False
        conn.execute(
            """INSERT INTO consultation_commissions(case_id,fee_rupees,rate_bps,payable_paise,recorded_at)
               VALUES(?,?,?,?,?)""",
            (case_id, rupees, rate_bps, (rupees * rate_bps + 50) // 100, timestamp),
        )
    return True


def correct_cash_fee(case_id: str, actor: str, previous: int, rupees: int, reason: str) -> bool:
    if type(previous) is not int or type(rupees) is not int or not 1 <= rupees <= 1000000 or previous == rupees:
        return False
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 200:
        return False
    with connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT json_extract(e.payload_json,'$.rupees') AS rupees, m.rate_bps, m.collected_paise
               FROM events e JOIN cases c ON c.id=e.case_id
               LEFT JOIN consultation_commissions m ON m.case_id=c.id
               WHERE c.id=? AND c.acknowledged_by=? AND c.status='acknowledged' AND c.chat_id IS NOT NULL
               AND e.event_type IN ('cash_fee_quoted','cash_fee_corrected') ORDER BY e.id DESC LIMIT 1""",
            (case_id, actor),
        ).fetchone()
        if row is None or row["rupees"] != previous:
            return False
        rate = row["rate_bps"] if row["rate_bps"] is not None else commission_rate(conn)
        if not 0 <= rate <= 10000:
            return False
        payable = (rupees * rate + 50) // 100
        timestamp = now_iso()
        conn.execute(
            """INSERT INTO consultation_commissions(case_id,fee_rupees,rate_bps,payable_paise,recorded_at)
               VALUES(?,?,?,?,?) ON CONFLICT(case_id) DO UPDATE SET
               fee_rupees=excluded.fee_rupees,payable_paise=excluded.payable_paise""",
            (case_id, rupees, rate, payable, timestamp),
        )
        conn.execute(
            "INSERT INTO events(case_id,event_type,actor,payload_json,created_at) VALUES(?,?,?,?,?)",
            (case_id, "cash_fee_corrected", actor, json.dumps({
                "previous_rupees": previous, "rupees": rupees, "reason": reason.strip(),
            }), timestamp),
        )
    return True


def pending_cash_fees() -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """SELECT c.id AS case_id,c.chat_id,e.id AS quote_id,e.event_type='cash_fee_corrected' AS corrected,
                      json_extract(e.payload_json,'$.rupees') AS rupees
               FROM events e JOIN cases c ON c.id=e.case_id
               WHERE e.event_type IN ('cash_fee_quoted','cash_fee_corrected') AND c.chat_id IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM events newer WHERE newer.case_id=c.id AND newer.id>e.id
                   AND newer.event_type IN ('cash_fee_quoted','cash_fee_corrected'))
               AND NOT EXISTS (SELECT 1 FROM events sent
                   WHERE sent.case_id=c.id AND sent.event_type='cash_fee_sent'
                   AND (json_extract(sent.payload_json,'$.quote_id')=e.id OR
                       (e.event_type='cash_fee_quoted' AND json_extract(sent.payload_json,'$.quote_id') IS NULL)))
               AND (NOT EXISTS (SELECT 1 FROM events ack
                   WHERE ack.case_id=c.id AND ack.event_type='web_acknowledgement_queued')
                   OR EXISTS (SELECT 1 FROM events sent
                   WHERE sent.case_id=c.id AND sent.event_type='web_acknowledgement_sent'))
               ORDER BY e.id LIMIT 20"""
        ).fetchall()
    return [dict(row) for row in rows]


def acknowledge_case(
    case_id: str, actor: str, *, assigned_only: bool = False, notify_in_telegram: bool = False,
) -> bool:
    timestamp = now_iso()
    with connection() as conn:
        cur = conn.execute(
            f"""UPDATE cases SET status='acknowledged',acknowledged_by=:actor,next_attempt_at=NULL,updated_at=:now
                WHERE id=:case_id AND status IN ('awaiting_human_ack','delivery_unconfirmed','sending_contact')
                AND ((:assigned_only=0 AND NOT {_STANDARD_BROADCAST} AND NOT EXISTS
                    (SELECT 1 FROM emergency_windows w WHERE w.case_id=cases.id)) OR {_OFFER_AVAILABLE})""",
            {"actor": actor, "now": timestamp, "case_id": case_id, "assigned_only": assigned_only},
        )
        if cur.rowcount != 1:
            return False
        conn.execute(
            "INSERT INTO events(case_id,event_type,actor,payload_json,created_at) VALUES(?,?,?,?,?)",
            (case_id, "case_acknowledged", actor, "{}", timestamp),
        )
        if notify_in_telegram:
            conn.execute(
                "INSERT INTO events(case_id,event_type,actor,payload_json,created_at) VALUES(?,?,?,?,?)",
                (case_id, "web_acknowledgement_queued", actor, "{}", timestamp),
            )
    return True


def pending_web_acknowledgements() -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """SELECT c.id AS case_id, c.chat_id FROM events e JOIN cases c ON c.id=e.case_id
               WHERE e.event_type='web_acknowledgement_queued' AND c.chat_id IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM events sent
                   WHERE sent.case_id=c.id AND sent.event_type='web_acknowledgement_sent')
               ORDER BY e.id LIMIT 20"""
        ).fetchall()
    return [dict(row) for row in rows]


def record_outcome(case_id: str, actor: str, outcome: str, *, only_acknowledger: bool = False) -> bool:
    outcome = outcome.strip()
    timestamp = now_iso()
    with connection() as conn:
        changed = conn.execute(
            """UPDATE cases SET status='closed',outcome=?,next_attempt_at=NULL,updated_at=?
               WHERE id=? AND status='acknowledged' AND (?=0 OR acknowledged_by=?)""",
            (outcome, timestamp, case_id, only_acknowledger, actor),
        ).rowcount
        if not changed:
            return False
        conn.execute(
            "INSERT INTO events(case_id,event_type,actor,payload_json,created_at) VALUES(?,?,?,?,?)",
            (case_id, "human_outcome_recorded", actor, json.dumps({"outcome": outcome}), timestamp),
        )
    return True


def add_reminder(animal_id: int, chat_id: int | None, kind: str, due_at: str) -> int:
    with connection() as conn:
        cur = conn.execute(
            "INSERT INTO reminders(animal_id,chat_id,kind,due_at,created_at) VALUES(?,?,?,?,?)",
            (animal_id, chat_id, kind, due_at, now_iso()),
        )
        reminder_id = int(cur.lastrowid)
    log_event("reminder_scheduled", actor="caretaker", payload={"reminder_id": reminder_id, "animal_id": animal_id, "kind": kind, "due_at": due_at})
    return reminder_id


def due_reminders(now: str) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """SELECT r.*,a.nickname FROM reminders r JOIN animals a ON a.id=r.animal_id
               WHERE r.status='scheduled' AND r.chat_id IS NOT NULL AND r.due_at<=? ORDER BY r.due_at""",
            (now,),
        ).fetchall()
    return [dict(row) for row in rows]


def claim_reminder(reminder_id: int) -> bool:
    with connection() as conn:
        cur = conn.execute("UPDATE reminders SET status='sending' WHERE id=? AND status='scheduled'", (reminder_id,))
        claimed = cur.rowcount > 0
    if claimed:
        log_event("reminder_send_started", actor="scheduler", payload={"reminder_id": reminder_id})
    return claimed


def mark_reminder_sent(reminder_id: int) -> None:
    with connection() as conn:
        conn.execute("UPDATE reminders SET status='sent',sent_at=? WHERE id=? AND status IN ('scheduled','sending','delivery_uncertain')", (now_iso(), reminder_id))


def mark_reminder_send_failed(reminder_id: int, error_type: str = "unknown") -> None:
    with connection() as conn:
        conn.execute("UPDATE reminders SET status='delivery_uncertain' WHERE id=? AND status IN ('scheduled','sending')", (reminder_id,))
    log_event("reminder_send_unconfirmed", actor="scheduler", payload={"reminder_id": reminder_id, "error_type": error_type})


def recover_interrupted_reminder_sends() -> int:
    """Mark crash-interrupted sends as uncertain; never claim they were sent.

    A process can stop after Telegram accepted a message but before SQLite was
    updated. Automatic replay could duplicate a reminder, so leave recovery to
    the operator's existing dashboard retry action.
    """
    with connection() as conn:
        rows = conn.execute("SELECT id FROM reminders WHERE status='sending'").fetchall()
        reminder_ids = [int(row["id"]) for row in rows]
        if reminder_ids:
            conn.executemany(
                "UPDATE reminders SET status='delivery_uncertain' WHERE id=? AND status='sending'",
                [(reminder_id,) for reminder_id in reminder_ids],
            )
    if reminder_ids:
        log_event(
            "reminder_send_interrupted",
            actor="system",
            payload={"count": len(reminder_ids), "delivery_state": "unknown_operator_review_required"},
        )
    return len(reminder_ids)


def list_reminders_for_chat(chat_id: int, limit: int = 50) -> list[dict[str, Any]]:
    with connection() as conn:
        rows = conn.execute(
            """SELECT r.*,a.nickname FROM reminders r JOIN animals a ON a.id=r.animal_id
               WHERE r.chat_id=? ORDER BY r.due_at DESC LIMIT ?""",
            (chat_id, max(1, min(int(limit), 100))),
        ).fetchall()
    return [dict(row) for row in rows]


def mark_reminder_completed(reminder_id: int, actor: str, chat_id: int | None = None) -> bool:
    with connection() as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id=?", (reminder_id,)).fetchone()
        if not row or row["status"] != "sent":
            return False
        if chat_id is not None and row["chat_id"] != chat_id:
            return False
        conn.execute("UPDATE reminders SET status='completed',completed_at=? WHERE id=?", (now_iso(), reminder_id))
    log_event("reminder_completed", actor=actor, payload={"reminder_id": reminder_id})
    return True


def get_cache(cache_key: str) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute("SELECT facts_json,model FROM llm_cache WHERE cache_key=?", (cache_key,)).fetchone()
    return {"facts": json.loads(row["facts_json"]), "model": row["model"]} if row else None


def put_cache(cache_key: str, transcript: str, prompt_version: str, model: str, facts: dict[str, Any]) -> None:
    with connection() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO llm_cache(cache_key,transcript,prompt_version,model,facts_json,created_at)
               VALUES(?,?,?,?,?,?)""",
            (cache_key, transcript, prompt_version, model, json.dumps(facts, ensure_ascii=False), now_iso()),
        )


def events_for_case(case_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    query = "SELECT * FROM events"
    params: list[Any] = []
    if case_id:
        query += " WHERE case_id=?"
        params.append(case_id)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    with connection() as conn:
        rows = conn.execute(query, params).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json") or "{}")
        result.append(item)
    return result


def cache_key(transcript: str, prompt_version: str, model: str) -> str:
    normalized = " ".join(transcript.casefold().split())
    material = json.dumps([normalized, prompt_version, model], ensure_ascii=False)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()
