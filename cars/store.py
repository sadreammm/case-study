import csv
import json
import logging
import os
import secrets
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from cars.inventory import connect, public_text
from cars.titles import TITLE_VERSION, UNTITLED_CHAT, opening_title, tidy_title

DUBAI = ZoneInfo("Asia/Dubai")
SLOT = timedelta(minutes=30)
LOG = logging.getLogger("uvicorn.error")


def edit_shortlist(current, add=(), remove=()):
    removed = set(remove)
    return [identity for identity in dict.fromkeys([*current, *add]) if identity not in removed][-30:]


class Problem(Exception):
    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def public_needs(value):
    return " ".join(public_text(value or "").split())[:250]


def fresh_state():
    return {"filters": None, "shown": [], "focus": None, "offset": 0, "personal": False}


class Store:
    def __init__(self, database, csv_path, now=lambda: datetime.now(DUBAI)):
        self.database = database
        self.csv_path = Path(csv_path)
        self.now = now
        with closing(connect(database)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS profiles (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES profiles(id),
                    state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, title TEXT
                );
                CREATE TABLE IF NOT EXISTS turns (
                    session_id TEXT NOT NULL REFERENCES sessions(id), request_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, message TEXT NOT NULL, result TEXT NOT NULL,
                    PRIMARY KEY(session_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS bookings (
                    id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES profiles(id),
                    listing_id INTEGER NOT NULL, slot TEXT NOT NULL, request_id TEXT NOT NULL,
                    UNIQUE(listing_id, slot), UNIQUE(profile_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS viewing_events (
                    sequence INTEGER PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES profiles(id),
                    booking_id TEXT NOT NULL, listing_id INTEGER NOT NULL, slot TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('booked','replayed','rescheduled','cancelled')),
                    request_id TEXT, previous_slot TEXT, recorded_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS leads (
                    profile_id TEXT PRIMARY KEY REFERENCES profiles(id),
                    min_price INTEGER, max_price INTEGER NOT NULL, needs TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pending_actions (
                    token TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES profiles(id),
                    kind TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL, used_at TEXT
                );
                CREATE TABLE IF NOT EXISTS contact_requests (
                    reference TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES profiles(id),
                    listing_id INTEGER NOT NULL, min_price INTEGER, max_price INTEGER,
                    needs TEXT NOT NULL, preferred_time TEXT NOT NULL, status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS search_alerts (
                    id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES profiles(id),
                    filters TEXT NOT NULL, label TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS alerts_profile ON search_alerts (profile_id);
                CREATE INDEX IF NOT EXISTS sessions_profile ON sessions (profile_id);
                CREATE INDEX IF NOT EXISTS turns_session_revision ON turns (session_id, revision);
                CREATE INDEX IF NOT EXISTS bookings_profile_slot ON bookings (profile_id, slot);
                CREATE UNIQUE INDEX IF NOT EXISTS viewing_receipt ON viewing_events (profile_id, request_id)
                    WHERE action IN ('booked','replayed');
                CREATE INDEX IF NOT EXISTS viewing_activity ON viewing_events (profile_id, action, sequence);
            """)
        with self.transaction() as db:
            if "title" not in {column["name"] for column in db.execute("PRAGMA table_info(sessions)")}:
                db.execute("ALTER TABLE sessions ADD COLUMN title TEXT")
            existing = db.execute("""SELECT id, state FROM sessions WHERE revision>0 AND title IS NULL
                                    AND coalesce(json_extract(state, '$.title_version'), 0) < ?""", (TITLE_VERSION,)).fetchall()
            for session in existing:
                state = json.loads(session["state"])
                title = None
                for turn in db.execute("SELECT message, result FROM turns WHERE session_id=? ORDER BY revision", (session["id"],)):
                    title = self.make_title(db, turn["message"], json.loads(turn["result"]))
                    if title:
                        break
                self.set_title_state(state, title)
                db.execute("UPDATE sessions SET state=? WHERE id=?", (json.dumps(state), session["id"]))
            db.execute("""
                INSERT OR IGNORE INTO viewing_events (profile_id,booking_id,listing_id,slot,action,request_id,recorded_at)
                SELECT profile_id,id,listing_id,slot,'booked',request_id,? FROM bookings
            """, (self.now().isoformat(),))

    @contextmanager
    def transaction(self):
        with closing(connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def start(self, token=None):
        with self.transaction() as db:
            if token:
                profile = self.profile_from(db, token)
            else:
                token = secrets.token_urlsafe(24)
                profile = {"saved": [], "budget_min": None, "budget_max": None, "needs": "", "last_search": None, "inquiries": []}
                db.execute("INSERT INTO profiles VALUES (?,?)", (token, json.dumps(profile)))
            session = uuid4().hex
            db.execute("INSERT INTO sessions (id,profile_id,state) VALUES (?,?,?)", (session, token, json.dumps(fresh_state())))
        return {"session_id": session, "profile_token": token, "profile": profile}

    @staticmethod
    def profile_from(db, token):
        row = db.execute("SELECT data FROM profiles WHERE id=?", (token,)).fetchone()
        if not row:
            raise Problem("Profile or session could not be found.", 404)
        return json.loads(row["data"])

    @staticmethod
    def require_session(db, token, session):
        row = db.execute("SELECT * FROM sessions WHERE id=? AND profile_id=?", (session, token)).fetchone()
        if not row:
            raise Problem("Profile or session could not be found.", 404)
        return row

    def profile(self, token):
        with closing(connect(self.database)) as db:
            return self.profile_from(db, token)

    @staticmethod
    def make_title(db, message, reply, generated=None):
        return opening_title(message, reply, lambda identity: db.execute(
            "SELECT id, make, model FROM inventory WHERE id=?", (identity,)).fetchone(), generated)

    @staticmethod
    def set_title_state(state, title):
        state.pop("title_rank", None)
        state.pop("title_topic", None)
        state.update(opening_title_set=bool(title), title_version=TITLE_VERSION, chat_title=tidy_title(title) or UNTITLED_CHAT)

    def sessions(self, token, query, limit):
        with closing(connect(self.database)) as db:
            self.profile_from(db, token)
            rows = db.execute("""
                SELECT s.id, coalesce(s.title,json_extract(s.state,'$.chat_title')) AS display_title,
                       (SELECT MAX(rowid) FROM turns WHERE session_id=s.id) AS latest
                FROM sessions s
                WHERE profile_id=? AND revision>0
                  AND (? = '' OR instr(lower(coalesce(s.title,json_extract(s.state,'$.chat_title'),'')), lower(?)) > 0
                    OR EXISTS (
                      SELECT 1 FROM turns t WHERE t.session_id=s.id
                      AND (instr(lower(t.message), lower(?)) > 0
                           OR instr(lower(json_extract(t.result, '$.text')), lower(?)) > 0)
                    ))
                ORDER BY latest DESC LIMIT ?
            """, (token, query, query, query, query, limit)).fetchall()
        return [{"id": row["id"], "title": row["display_title"] or UNTITLED_CHAT} for row in rows]

    def conversation(self, token, session):
        with closing(connect(self.database)) as db:
            row = self.require_session(db, token, session)
            turns = db.execute(
                "SELECT message,result FROM turns WHERE session_id=? ORDER BY revision", (session,)
            ).fetchall()
        return {"id": session, "title": row["title"] or json.loads(row["state"]).get("chat_title", "New chat"),
                "turns": [{"message": turn["message"], "reply": json.loads(turn["result"])} for turn in turns]}

    def rename(self, token, session, title):
        with self.transaction() as db:
            self.require_session(db, token, session)
            db.execute("UPDATE sessions SET title=? WHERE id=?", (tidy_title(title) or "New chat", session))
        return self.conversation(token, session)

    def set_saved(self, token, listing_id, saved):
        with self.transaction() as db:
            profile = self.profile_from(db, token)
            profile["saved"] = edit_shortlist(profile["saved"], add=[listing_id] if saved else [], remove=[] if saved else [listing_id])
            db.execute("UPDATE profiles SET data=? WHERE id=?", (json.dumps(profile), token))
        return {"saved": saved}

    def bookings(self, token, include_cancelled=False):
        with closing(connect(self.database)) as db:
            self.profile_from(db, token)
            rows = self.active_bookings(db, token)
            if include_cancelled:
                rows.extend(self.cancelled_bookings(db, token))
        now = self.now()
        return [{**row, "upcoming": row.get("status") != "cancelled" and datetime.fromisoformat(row["slot"]) > now}
                for row in sorted(rows, key=lambda item: item["slot"])]

    @staticmethod
    def active_bookings(db, token):
        return [dict(row) for row in db.execute(
            "SELECT id,listing_id,slot FROM bookings WHERE profile_id=? ORDER BY slot", (token,)
        )]

    @staticmethod
    def cancelled_bookings(db, token):
        return [{**dict(row), "status": "cancelled"} for row in db.execute(
            "SELECT booking_id AS id,listing_id,slot FROM viewing_events WHERE profile_id=? AND action='cancelled' ORDER BY slot",
            (token,),
        )]

    def snapshot(self, token, session):
        with closing(connect(self.database)) as db:
            row = self.require_session(db, token, session)
            recent = db.execute(
                "SELECT message,result FROM turns WHERE session_id=? ORDER BY revision DESC LIMIT 4", (session,)
            ).fetchall()
            history = [{"user": turn["message"], "assistant": json.loads(turn["result"])["text"]} for turn in reversed(recent)]
            state = json.loads(row["state"])
            return {"session": state, "revision": row["revision"], "needs_title": not row["title"] and not state.get("opening_title_set"),
                    "profile": self.profile_from(db, token), "history": history}

    def agent_snapshot(self, token, session, limit=20):
        """Conversation context for the agent: recent turns verbatim, older turns summarised."""
        with closing(connect(self.database)) as db:
            row = self.require_session(db, token, session)
            turns = db.execute(
                "SELECT message,result FROM turns WHERE session_id=? ORDER BY revision", (session,)
            ).fetchall()
            profile = self.profile_from(db, token)
        total = len(turns)
        recent = turns[-limit:]
        older = turns[:-limit]
        topics = [turn["message"].strip().split("\n")[0][:90] for turn in older[-12:]]
        summary = ("Earlier in this chat: " + f"{len(older)} turns. Topics: " + "; ".join(topics) + ".") if older else ""
        history = [{"user": turn["message"], "assistant": json.loads(turn["result"]).get("text", "")}
                   for turn in recent]
        state = json.loads(row["state"])
        return {"session": state, "revision": row["revision"], "profile": profile,
                "needs_title": not row["title"] and not state.get("opening_title_set"),
                "history": history, "older_summary": summary, "turn_count": total}

    def create_action(self, token, kind, payload, ttl_minutes=30):
        now = self.now()
        action_token = secrets.token_urlsafe(12)
        with self.transaction() as db:
            self.profile_from(db, token)
            db.execute("INSERT INTO pending_actions VALUES (?,?,?,?,?,?,NULL)", (
                action_token, token, kind, json.dumps(payload, ensure_ascii=False), now.isoformat(),
                (now + timedelta(minutes=ttl_minutes)).isoformat(),
            ))
        return action_token

    def consume_action(self, token, action_token, kind, *, current_request=None):
        """Validate and burn a proposal token. Returns the stored payload or raises Problem.

        A token created during the current turn cannot be consumed in that same turn:
        the buyer must see the proposal and confirm in a later message.
        """
        with self.transaction() as db:
            self.profile_from(db, token)
            row = db.execute("SELECT * FROM pending_actions WHERE token=?", (action_token,)).fetchone()
            if row is None or row["profile_id"] != token or row["kind"] != kind:
                raise Problem("That confirmation has expired or is not valid. Ask me for a fresh proposal.",
                              409, "confirmation_invalid")
            if row["used_at"] is not None:
                raise Problem("That confirmation was already used. Ask me to check the current state.",
                              409, "confirmation_reused")
            if row["expires_at"] <= self.now().isoformat():
                raise Problem("That confirmation has expired. Ask me for a fresh proposal.", 409, "confirmation_expired")
            payload = json.loads(row["payload"])
            if current_request is not None and payload.get("created_request") == current_request:
                raise Problem("The buyer has not confirmed yet. Show the proposal and wait for their next message.",
                              409, "confirmation_too_soon")
            db.execute("UPDATE pending_actions SET used_at=? WHERE token=?", (self.now().isoformat(), action_token))
        return payload

    def contact_request(self, token, listing_id, *, min_price=None, max_price=None, needs="", preferred_time=""):
        reference = "CR-" + secrets.token_hex(4).upper()
        with self.transaction() as db:
            self.profile_from(db, token)
            db.execute("INSERT INTO contact_requests VALUES (?,?,?,?,?,?,?,?,?)", (
                reference, token, listing_id, min_price, max_price, public_needs(needs), preferred_time,
                "recorded", self.now().isoformat(),
            ))
        return reference

    def contact_requests(self, token):
        with closing(connect(self.database)) as db:
            self.profile_from(db, token)
            return [dict(row) for row in db.execute(
                "SELECT * FROM contact_requests WHERE profile_id=? ORDER BY created_at", (token,))]

    def create_alert(self, token, filters, label):
        alert_id = "AL-" + secrets.token_hex(4).upper()
        with self.transaction() as db:
            self.profile_from(db, token)
            db.execute("INSERT INTO search_alerts VALUES (?,?,?,?,?)", (
                alert_id, token, json.dumps(filters, ensure_ascii=False), label[:140], self.now().isoformat()))
        return alert_id

    def alerts(self, token):
        with closing(connect(self.database)) as db:
            self.profile_from(db, token)
            return [{**dict(row), "filters": json.loads(row["filters"])} for row in db.execute(
                "SELECT * FROM search_alerts WHERE profile_id=? ORDER BY created_at", (token,))]

    def get_turn(self, token, session, request_id, message=None):
        with closing(connect(self.database)) as db:
            self.require_session(db, token, session)
            return self.turn_from(db, session, request_id, message)

    @staticmethod
    def turn_from(db, session, request_id, message):
        row = db.execute(
            "SELECT message,result FROM turns WHERE session_id=? AND request_id=?", (session, request_id)
        ).fetchone()
        if row and message is not None and row["message"] != message:
            raise Problem("This request ID was already used for a different message.", 409)
        return json.loads(row["result"]) if row else None

    def update_profile(self, token, changes):
        with self.transaction() as db:
            profile = self.profile_from(db, token)
            self.merge_profile(db, token, profile, changes)
        self.refresh_leads_csv()
        return profile

    def record_search(self, token, label, filters):
        """Remember a search for long-term memory without touching budget, needs or the leads CSV."""
        if not label:
            return
        with self.transaction() as db:
            profile = self.profile_from(db, token)
            if not profile["inquiries"] or profile["inquiries"][-1] != label:
                profile["inquiries"] = (profile["inquiries"] + [label])[-5:]
            profile["last_search"] = filters
            db.execute("UPDATE profiles SET data=? WHERE id=?", (json.dumps(profile), token))

    def merge_profile(self, db, token, profile, changes):
        add, remove = changes.pop("shortlist_add", ()), changes.pop("shortlist_remove", ())
        if add or remove:
            profile["saved"] = edit_shortlist(profile["saved"], add, remove)
        inquiry = changes.pop("inquiry", None)
        if inquiry and (not profile["inquiries"] or inquiry != profile["inquiries"][-1]):
            profile["inquiries"] = (profile["inquiries"] + [inquiry])[-5:]
        profile.update(changes)
        low, high = profile["budget_min"], profile["budget_max"]
        if low is not None and high is not None and low > high:
            raise Problem("The minimum budget exceeds the maximum budget.")
        db.execute("UPDATE profiles SET data=? WHERE id=?", (json.dumps(profile), token))
        if high is not None and profile["needs"]:
            db.execute("""
                INSERT INTO leads VALUES (?,?,?,?,?)
                ON CONFLICT(profile_id) DO UPDATE SET
                min_price=excluded.min_price,max_price=excluded.max_price,
                needs=excluded.needs,updated_at=excluded.updated_at
            """, (token, low, high, profile["needs"], self.now().isoformat()))
        else:
            db.execute("DELETE FROM leads WHERE profile_id=?", (token,))

    def complete(self, token, session, request_id, message, revision, state, reply, changes, action=None, proposed_title=None):
        with self.transaction() as db:
            row = self.require_session(db, token, session)
            previous = self.turn_from(db, session, request_id, message)
            if previous:
                return previous
            if row["revision"] != revision:
                raise Problem("A newer message changed this chat. Resend your message to continue.", 409, "conversation_changed")
            if action:
                action(db)
            if changes:
                self.merge_profile(db, token, self.profile_from(db, token), dict(changes))
            if not row["title"] and not state.get("opening_title_set"):
                self.set_title_state(state, self.make_title(db, message, reply, proposed_title))
            reply["chat_title"] = row["title"] or state.get("chat_title", UNTITLED_CHAT)
            db.execute("UPDATE sessions SET state=?,revision=? WHERE id=?", (json.dumps(state), revision + 1, session))
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?)", (session, request_id, revision + 1, message, json.dumps(reply)))
        if changes:
            self.refresh_leads_csv()
        return reply

    def refresh_leads_csv(self):
        try:
            self.export_leads()
        except (OSError, sqlite3.Error):
            LOG.exception("Lead CSV export failed after SQLite saved the profile")

    def slots(self, listing, day: date, token=None, booking_id=None):
        self.require_managed(listing)
        with closing(connect(self.database)) as db:
            if token:
                self.profile_from(db, token)
            if booking_id:
                booking = self.owned_booking(db, token, booking_id)
                if listing["id"] != booking["listing_id"]:
                    raise Problem("That booking is for a different listing.", 404, "booking_not_found")
            return self.available_slots(db, listing["id"], day, token, self.now(), exclude=booking_id)

    @staticmethod
    def available_slots(db, listing_id, day, token, now, exclude=None):
        if day.weekday() == 6 or not 0 <= (day - now.date()).days <= 30:
            return []
        start = datetime.combine(day, time(8), DUBAI)
        taken = {row["slot"] for row in db.execute(
            "SELECT slot FROM bookings WHERE (listing_id=? OR profile_id=?) AND (? IS NULL OR id<>?) AND slot>=? AND slot<?",
            (listing_id, token, exclude, exclude, start.isoformat(), (start + timedelta(days=1)).isoformat()),
        )}
        slots = [start + SLOT * i for i in range(24)]
        return [slot.isoformat() for slot in slots if slot > now and slot.isoformat() not in taken]

    @staticmethod
    def require_managed(listing):
        if not listing or not listing["managed"]:
            raise Problem("This listing has no demo viewing calendar.", 404, "unmanaged")

    @staticmethod
    def parse_slot(raw_slot):
        try:
            requested = datetime.fromisoformat(raw_slot)
            if requested.tzinfo is None:
                raise ValueError
            return requested.astimezone(DUBAI)
        except (ValueError, OverflowError) as error:
            raise Problem("Choose a viewing slot with a timezone.", code="invalid_slot") from error

    @staticmethod
    def check_slot(db, token, listing_id, slot, now, exclude=None):
        if slot <= now:
            raise Problem("That time has already passed in Dubai.", code="past")
        if (slot.date() - now.date()).days > 30:
            raise Problem("The demo calendar opens 30 days ahead.", code="horizon")
        if slot.weekday() == 6 or not 8 <= slot.hour < 20:
            raise Problem("Viewings run Monday to Saturday, 08:00–20:00 Dubai time.", code="closed")
        if slot.minute not in (0, 30) or slot.second or slot.microsecond:
            raise Problem("Viewings start on the hour or half-hour.", code="increment")
        for row in db.execute(
            "SELECT id,listing_id,profile_id FROM bookings WHERE slot=? AND (listing_id=? OR profile_id=?)",
            (slot.isoformat(), listing_id, token),
        ):
            if row["id"] == exclude:
                continue
            if row["listing_id"] == listing_id:
                raise Problem("That viewing time is already taken.", 409, "taken")
            raise Problem("You already have another viewing at that time.", 409, "overlap")

    @staticmethod
    def record_viewing(db, token, booking, action, now, *, request_id=None, previous_slot=None):
        db.execute("""
            INSERT INTO viewing_events (profile_id,booking_id,listing_id,slot,action,request_id,previous_slot,recorded_at)
            VALUES (?,?,?,?,?,?,?,?)
        """, (token, booking["id"], booking["listing_id"], booking["slot"], action, request_id, previous_slot, now.isoformat()))

    def create_viewing(self, db, token, listing_id, slot, request_id, now):
        slot_text = slot.isoformat()
        receipt = db.execute("""
            SELECT booking_id AS id,listing_id,slot FROM viewing_events
            WHERE profile_id=? AND request_id=? AND action IN ('booked','replayed')
        """, (token, request_id)).fetchone()
        if receipt:
            if receipt["slot"] != slot_text or receipt["listing_id"] != listing_id:
                raise Problem("This request ID belongs to a different booking.", 409, "request_conflict")
            return dict(receipt)
        same = db.execute("SELECT id,listing_id,slot FROM bookings WHERE profile_id=? AND listing_id=? AND slot=?",
                          (token, listing_id, slot_text)).fetchone()
        if same and slot > now:
            booking = dict(same)
            self.record_viewing(db, token, booking, "replayed", now, request_id=request_id)
            return booking
        self.check_slot(db, token, listing_id, slot, now)
        booking = {"id": uuid4().hex[:12], "listing_id": listing_id, "slot": slot_text}
        db.execute("INSERT INTO bookings VALUES (?,?,?,?,?)", (booking["id"], token, listing_id, slot_text, request_id))
        self.record_viewing(db, token, booking, "booked", now, request_id=request_id)
        return booking

    def move_viewing(self, db, token, booking, slot, now):
        self.check_slot(db, token, booking["listing_id"], slot, now, exclude=booking["id"])
        if slot.isoformat() == booking["slot"]:
            return booking
        updated = {**booking, "slot": slot.isoformat()}
        db.execute("UPDATE bookings SET slot=? WHERE id=? AND profile_id=?", (updated["slot"], booking["id"], token))
        self.record_viewing(db, token, updated, "rescheduled", now, previous_slot=booking["slot"])
        return updated

    def cancel_viewing(self, db, token, booking, now):
        db.execute("DELETE FROM bookings WHERE profile_id=? AND id=?", (token, booking["id"]))
        self.record_viewing(db, token, booking, "cancelled", now)

    def book(self, token, listing, raw_slot, request_id):
        self.require_managed(listing)
        slot = self.parse_slot(raw_slot)
        with self.transaction() as db:
            self.profile_from(db, token)
            return self.create_viewing(db, token, listing["id"], slot, request_id, self.now())

    @staticmethod
    def owned_booking(db, token, booking_id):
        row = db.execute("SELECT id,listing_id,slot FROM bookings WHERE profile_id=? AND id=?",
                         (token, booking_id)).fetchone()
        if row is None:
            raise Problem("This upcoming booking could not be found.", 404, "booking_not_found")
        return dict(row)

    def change_booking(self, token, booking_id, expected_slot, new_slot=None):
        with self.transaction() as db:
            self.profile_from(db, token)
            if new_slot is None:
                cancelled = next((row for row in self.cancelled_bookings(db, token) if row["id"] == booking_id), None)
                if cancelled and cancelled["slot"] == expected_slot:
                    return cancelled
            booking = self.owned_booking(db, token, booking_id)
            now = self.now()
            if booking["slot"] <= now.isoformat():
                raise Problem("This viewing time has already passed in Dubai.", code="past")
            if new_slot is not None and booking["slot"] == new_slot.isoformat():
                return booking
            if booking["slot"] != expected_slot:
                raise Problem("This booking has changed. Reload Bookings before trying again.", 409, "booking_changed")
            if new_slot is not None:
                return self.move_viewing(db, token, booking, new_slot, now)
            self.cancel_viewing(db, token, booking, now)
            return {**booking, "status": "cancelled"}

    def export_leads(self):
        fields = ["profile_ref", "min_price", "max_price", "needs", "updated_at"]
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            rows = db.execute("SELECT * FROM leads ORDER BY profile_id").fetchall()
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=self.csv_path.parent, delete=False) as handle:
                temporary = Path(handle.name)
            try:
                with temporary.open("w", encoding="utf-8", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(fields)
                    for row in rows:
                        needs = row["needs"]
                        if needs.lstrip().startswith(("=", "+", "-", "@")):
                            needs = "'" + needs
                        reference = sha256(row["profile_id"].encode()).hexdigest()[:16]
                        writer.writerow([reference, row["min_price"], row["max_price"], needs, row["updated_at"]])
                os.replace(temporary, self.csv_path)
            finally:
                temporary.unlink(missing_ok=True)
