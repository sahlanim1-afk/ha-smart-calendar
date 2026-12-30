import base64
import io
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import httpx
import pytesseract
from dateutil import parser as dateparser
from dateutil.relativedelta import relativedelta
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from icalendar import Calendar as ICalendar
from PIL import Image, ImageOps

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "calendar.db"
OPTIONS_PATH = DATA_DIR / "options.json"
STATIC_DIR = Path(__file__).parent / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_CALENDARS = [
    ("micho", "Micho", "#3b82f6", "local", ""),
    ("gigi", "Gigi", "#ec4899", "local", ""),
    ("work", "Work", "#f59e0b", "local", ""),
    ("shared", "Shared / Home", "#10b981", "local", ""),
]

HA_COLORS = ["#8b5cf6", "#06b6d4", "#f97316", "#84cc16", "#e11d48", "#14b8a6", "#6366f1"]

app = FastAPI(title="Smart Calendar (Skylight+)")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS calendars (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            color TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'local',
            source_ref TEXT DEFAULT '',
            visible INTEGER DEFAULT 1
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            calendar_id TEXT NOT NULL,
            title TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            start_time TEXT DEFAULT '',
            end_time TEXT DEFAULT '',
            all_day INTEGER DEFAULT 0,
            location TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            recurrence TEXT DEFAULT 'none',
            source TEXT DEFAULT 'local',
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")

    for cid, name, color, src, ref in DEFAULT_CALENDARS:
        cur.execute(
            "INSERT OR IGNORE INTO calendars (id, name, color, source, source_ref, visible) VALUES (?, ?, ?, ?, ?, 1)",
            (cid, name, color, src, ref),
        )
    conn.commit()
    conn.close()


init_db()


def load_addon_options() -> dict:
    if OPTIONS_PATH.exists():
        try:
            return json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def get_setting(key: str, default: str = "") -> str:
    conn = get_db()
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    if row and row["value"]:
        return row["value"]
    opts = load_addon_options()
    val = opts.get(key)
    return str(val).strip() if val else default


def set_setting(key: str, value: str) -> None:
    conn = get_db()
    if value:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value.strip()),
        )
    else:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
    conn.commit()
    conn.close()


async def ha_api_get(path: str, params: Optional[dict] = None):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=6.0) as client:
        r = await client.get(f"http://supervisor/core/api{path}", headers=headers, params=params)
        if r.status_code == 200:
            return r.json()
    return None


async def sync_ha_calendars_metadata() -> list[dict]:
    """Discover all calendar.* entities in Home Assistant and register them in calendars table."""
    states = await ha_api_get("/states")
    if not states:
        return []
    conn = get_db()
    existing_ids = {r["id"] for r in conn.execute("SELECT id FROM calendars").fetchall()}
    color_idx = len(existing_ids)
    discovered = []
    for st in states:
        eid = st.get("entity_id", "")
        if not eid.startswith("calendar."):
            continue
        fname = st.get("attributes", {}).get("friendly_name") or eid.split(".", 1)[1].replace("_", " ").title()
        cid = f"ha:{eid}"
        if cid not in existing_ids:
            col = HA_COLORS[color_idx % len(HA_COLORS)]
            color_idx += 1
            conn.execute(
                "INSERT OR IGNORE INTO calendars (id, name, color, source, source_ref, visible) VALUES (?, ?, ?, 'ha', ?, 1)",
                (cid, fname, col, eid),
            )
        discovered.append({"id": cid, "entity_id": eid, "name": fname})
    conn.commit()
    conn.close()
    return discovered


async def fetch_ha_climate_bar() -> list[dict]:
    """Pull quick indoor temps from Flair/Nest for the wall-display header."""
    targets = [
        ("Living Room", "sensor.living_room_current_temperature"),
        ("Bedroom", "sensor.bedroom_current_temperature"),
        ("Office", "sensor.office_current_temperature"),
    ]
    out = []
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return out
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=3.5) as client:
        for label, eid in targets:
            try:
                r = await client.get(f"http://supervisor/core/api/states/{eid}", headers=headers)
                if r.status_code == 200:
                    val = r.json().get("state")
                    if val not in (None, "", "unknown", "unavailable"):
                        out.append({"label": label, "temp": f"{float(val):.1f}°F"})
            except Exception:
                pass
    return out


def expand_local_events(rows: list[sqlite3.Row], range_start: date, range_end: date) -> list[dict]:
    expanded = []
    for r in rows:
        ev = dict(r)
        try:
            s_dt = date.fromisoformat(ev["start_date"])
            e_dt = date.fromisoformat(ev["end_date"] or ev["start_date"])
        except ValueError:
            continue
        span = max(0, (e_dt - s_dt).days)
        rec = ev.get("recurrence") or "none"

        if rec == "none":
            if e_dt >= range_start and s_dt <= range_end:
                expanded.append(ev)
            continue

        cur = s_dt
        guard = 0
        while cur <= range_end and guard < 400:
            guard += 1
            cur_end = cur + timedelta(days=span)
            if cur_end >= range_start and cur <= range_end:
                copy_ev = dict(ev)
                copy_ev["start_date"] = cur.isoformat()
                copy_ev["end_date"] = cur_end.isoformat()
                copy_ev["occurrence_date"] = cur.isoformat()
                expanded.append(copy_ev)
            if rec == "daily":
                cur += timedelta(days=1)
            elif rec == "weekly":
                cur += timedelta(weeks=1)
            elif rec == "biweekly":
                cur += timedelta(weeks=2)
            elif rec == "monthly":
                cur += relativedelta(months=1)
            else:
                break
    return expanded


def parse_ics_events(ics_bytes: bytes, cal_id: str, cal_name: str, cal_color: str, range_start: date, range_end: date) -> list[dict]:
    out = []
    try:
        cal = ICalendar.from_ical(ics_bytes)
    except Exception:
        return out
    for comp in cal.walk():
        if comp.name != "VEVENT":
            continue
        summary = str(comp.get("summary", "Event"))
        dtstart = comp.get("dtstart")
        dtend = comp.get("dtend")
        if not dtstart:
            continue
        sv = dtstart.dt
        ev_v = dtend.dt if dtend else sv
        all_day = not isinstance(sv, datetime)
        if all_day:
            s_d = sv
            e_d = ev_v - timedelta(days=1) if isinstance(ev_v, date) and ev_v > sv else sv
            s_t, e_t = "", ""
        else:
            s_d = sv.date()
            e_d = ev_v.date() if isinstance(ev_v, datetime) else s_d
            s_t = sv.strftime("%H:%M")
            e_t = ev_v.strftime("%H:%M") if isinstance(ev_v, datetime) else ""
        if e_d < range_start or s_d > range_end:
            continue
        out.append(
            {
                "id": f"ics:{cal_id}:{s_d.isoformat()}:{summary[:20]}",
                "calendar_id": cal_id,
                "calendar_name": cal_name,
                "color": cal_color,
                "title": summary,
                "start_date": s_d.isoformat(),
                "end_date": e_d.isoformat(),
                "start_time": s_t,
                "end_time": e_t,
                "all_day": 1 if all_day else 0,
                "location": str(comp.get("location", "") or ""),
                "notes": str(comp.get("description", "") or "")[:300],
                "recurrence": "none",
                "source": "ics",
                "readonly": True,
            }
        )
    return out


async def fetch_ha_calendar_events(cal: dict, range_start: date, range_end: date) -> list[dict]:
    eid = cal["source_ref"]
    params = {
        "start": f"{range_start.isoformat()}T00:00:00Z",
        "end": f"{(range_end + timedelta(days=1)).isoformat()}T23:59:59Z",
    }
    items = await ha_api_get(f"/calendars/{eid}", params=params)
    if not items or not isinstance(items, list):
        return []
    out = []
    for idx, item in enumerate(items):
        st = item.get("start", {})
        en = item.get("end", {})
        all_day = "date" in st and "dateTime" not in st
        if all_day:
            s_d = st["date"]
            raw_end = en.get("date", s_d)
            try:
                ed = date.fromisoformat(raw_end) - timedelta(days=1)
                e_d = max(date.fromisoformat(s_d), ed).isoformat()
            except Exception:
                e_d = s_d
            s_t, e_t = "", ""
        else:
            s_raw = st.get("dateTime", "")
            e_raw = en.get("dateTime", s_raw)
            try:
                sdt = dateparser.parse(s_raw)
                edt = dateparser.parse(e_raw)
                s_d, e_d = sdt.date().isoformat(), edt.date().isoformat()
                s_t, e_t = sdt.strftime("%H:%M"), edt.strftime("%H:%M")
            except Exception:
                continue
        out.append(
            {
                "id": f"ha:{eid}:{idx}:{s_d}",
                "calendar_id": cal["id"],
                "calendar_name": cal["name"],
                "color": cal["color"],
                "title": item.get("summary") or "Untitled",
                "start_date": s_d,
                "end_date": e_d,
                "start_time": s_t,
                "end_time": e_t,
                "all_day": 1 if all_day else 0,
                "location": item.get("location") or "",
                "notes": (item.get("description") or "")[:300],
                "recurrence": "none",
                "source": "ha",
                "readonly": True,
            }
        )
    return out


def optimize_image(raw_bytes: bytes) -> bytes:
    img = Image.open(io.BytesIO(raw_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    max_dim = 2000
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue()


def parse_schedule_ocr_text(text: str, ref_year: int, ref_month: int) -> list[dict]:
    """Offline heuristic parser for schedule/calendar OCR text."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    events = []
    cur_date = date(ref_year, ref_month, date.today().day)

    month_names = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    date_re = re.compile(
        rf"(\b{month_names}\s+\d{{1,2}}(?:,?\s*20\d{{2}})?|\b\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?|\b20\d{{2}}-\d{{1,2}}-\d{{1,2}})",
        re.IGNORECASE,
    )
    time_range_re = re.compile(
        r"(\d{1,2}(?::\d{2})?\s*(?:am|pm|a|p)?)\s*[-–—to]+\s*(\d{1,2}(?::\d{2})?\s*(?:am|pm|a|p)?)",
        re.IGNORECASE,
    )
    single_time_re = re.compile(r"\b(\d{1,2}:\d{2}\s*(?:am|pm)?|\d{1,2}\s*(?:am|pm))\b", re.IGNORECASE)

    def norm_time(t_str: str) -> str:
        t = t_str.strip().lower().replace(" ", "")
        if t.endswith("a") and not t.endswith("am"):
            t += "m"
        if t.endswith("p") and not t.endswith("pm"):
            t += "m"
        try:
            dt = dateparser.parse(t)
            return dt.strftime("%H:%M")
        except Exception:
            return ""

    for ln in lines:
        dm = date_re.search(ln)
        if dm:
            try:
                parsed = dateparser.parse(dm.group(1), default=datetime(ref_year, ref_month, 1))
                if parsed:
                    cur_date = parsed.date()
            except Exception:
                pass
            remainder = (ln[: dm.start()] + " " + ln[dm.end() :]).strip(" -:|,")
        else:
            remainder = ln

        if len(remainder) < 3:
            continue

        start_t, end_t = "", ""
        tr = time_range_re.search(remainder)
        if tr:
            start_t = norm_time(tr.group(1))
            end_t = norm_time(tr.group(2))
            title = (remainder[: tr.start()] + " " + remainder[tr.end() :]).strip(" -:|,")
        else:
            st = single_time_re.search(remainder)
            if st:
                start_t = norm_time(st.group(1))
                title = (remainder[: st.start()] + " " + remainder[st.end() :]).strip(" -:|,")
            else:
                title = remainder

        if not title or re.fullmatch(r"[\d\s\W]+", title):
            continue
        if len(title) < 3:
            continue
        # Only add lines that had a date or a time to avoid noise headers
        if dm or start_t:
            events.append(
                {
                    "title": title[:80],
                    "start_date": cur_date.isoformat(),
                    "end_date": cur_date.isoformat(),
                    "start_time": start_t,
                    "end_time": end_t,
                    "all_day": 0 if start_t else 1,
                    "location": "",
                    "notes": "",
                }
            )
    return events


async def scan_calendar_with_gemini(jpeg_bytes: bytes, api_key: str, model: str, ref_month_str: str) -> list[dict]:
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    prompt = (
        f"You are reading a photo or screenshot of a calendar or work schedule (reference month/year if omitted: {ref_month_str}). "
        "Extract EVERY calendar event, meeting, or shift visible into a JSON object with a single key 'events' containing an array. "
        "Each event object MUST have these keys: "
        "title (string), start_date (YYYY-MM-DD), end_date (YYYY-MM-DD), "
        "start_time (HH:MM in 24-hour format, or empty string if all-day), "
        "end_time (HH:MM in 24-hour format, or empty string if all-day or unknown), "
        "all_day (boolean), location (string, empty if none), notes (string, empty if none). "
        "Return ONLY raw JSON."
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    async with httpx.AsyncClient(timeout=35.0) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        raw = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
        parsed = json.loads(cleaned)
        items = parsed.get("events", parsed) if isinstance(parsed, dict) else parsed
        out = []
        for it in items:
            if not it.get("title") or not it.get("start_date"):
                continue
            out.append(
                {
                    "title": str(it["title"])[:100],
                    "start_date": str(it["start_date"]),
                    "end_date": str(it.get("end_date") or it["start_date"]),
                    "start_time": str(it.get("start_time") or ""),
                    "end_time": str(it.get("end_time") or ""),
                    "all_day": 1 if it.get("all_day") or not it.get("start_time") else 0,
                    "location": str(it.get("location") or ""),
                    "notes": str(it.get("notes") or ""),
                }
            )
        return out


@app.get("/", response_class=HTMLResponse)
async def root():
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/manifest.json")
async def manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/api/bootstrap")
async def bootstrap():
    await sync_ha_calendars_metadata()
    conn = get_db()
    cals = [dict(r) for r in conn.execute("SELECT * FROM calendars ORDER BY CASE source WHEN 'local' THEN 0 WHEN 'ha' THEN 1 ELSE 2 END, name").fetchall()]
    conn.close()
    climate = await fetch_ha_climate_bar()
    api_key = get_setting("gemini_api_key", "")
    model = get_setting("gemini_model", "gemini-2.5-flash")
    return {
        "calendars": cals,
        "climate": climate,
        "gemini_configured": bool(api_key),
        "gemini_model": model,
        "today": date.today().isoformat(),
    }


@app.post("/api/calendars")
async def create_calendar(payload: dict):
    name = str(payload.get("name", "")).strip()
    color = str(payload.get("color", "#3b82f6")).strip()
    source = str(payload.get("source", "local")).strip()
    source_ref = str(payload.get("source_ref", "")).strip()
    if not name:
        raise HTTPException(status_code=400, detail="Calendar name required")
    if source == "ics" and not source_ref.startswith(("http://", "https://", "webcal://")):
        raise HTTPException(status_code=400, detail="Valid ICS URL required")
    if source_ref.startswith("webcal://"):
        source_ref = "https://" + source_ref[9:]
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "cal"
    cid = f"{source}:{slug}_{int(datetime.utcnow().timestamp())}" if source != "local" else f"{slug}_{int(datetime.utcnow().timestamp()) % 10000}"
    conn = get_db()
    conn.execute(
        "INSERT INTO calendars (id, name, color, source, source_ref, visible) VALUES (?, ?, ?, ?, ?, 1)",
        (cid, name, color, source, source_ref),
    )
    conn.commit()
    row = dict(conn.execute("SELECT * FROM calendars WHERE id = ?", (cid,)).fetchone())
    conn.close()
    return {"calendar": row}


@app.patch("/api/calendars/{cal_id:path}")
async def update_calendar(cal_id: str, payload: dict):
    conn = get_db()
    row = conn.execute("SELECT * FROM calendars WHERE id = ?", (cal_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Calendar not found")
    name = payload.get("name", row["name"])
    color = payload.get("color", row["color"])
    visible = 1 if payload.get("visible", row["visible"]) else 0
    conn.execute("UPDATE calendars SET name = ?, color = ?, visible = ? WHERE id = ?", (name, color, visible, cal_id))
    conn.commit()
    updated = dict(conn.execute("SELECT * FROM calendars WHERE id = ?", (cal_id,)).fetchone())
    conn.close()
    return {"calendar": updated}


@app.delete("/api/calendars/{cal_id:path}")
async def delete_calendar(cal_id: str):
    conn = get_db()
    conn.execute("DELETE FROM events WHERE calendar_id = ?", (cal_id,))
    conn.execute("DELETE FROM calendars WHERE id = ?", (cal_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.get("/api/events")
async def get_events(start: str, end: str):
    try:
        r_start = date.fromisoformat(start)
        r_end = date.fromisoformat(end)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid start/end date")

    conn = get_db()
    cals = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM calendars").fetchall()}
    local_rows = conn.execute("SELECT * FROM events ORDER BY start_date ASC, start_time ASC").fetchall()
    conn.close()

    all_events = []
    for ev in expand_local_events(local_rows, r_start, r_end):
        c = cals.get(ev["calendar_id"])
        if not c or not c["visible"]:
            continue
        ev["calendar_name"] = c["name"]
        ev["color"] = c["color"]
        ev["readonly"] = False
        all_events.append(ev)

    # Fetch visible HA & ICS calendars
    for cal in cals.values():
        if not cal["visible"]:
            continue
        if cal["source"] == "ha":
            try:
                all_events.extend(await fetch_ha_calendar_events(cal, r_start, r_end))
            except Exception:
                pass
        elif cal["source"] == "ics" and cal["source_ref"]:
            try:
                async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                    resp = await client.get(cal["source_ref"])
                    if resp.status_code == 200:
                        all_events.extend(parse_ics_events(resp.content, cal["id"], cal["name"], cal["color"], r_start, r_end))
            except Exception:
                pass

    all_events.sort(key=lambda e: (e["start_date"], 0 if e.get("all_day") else 1, e.get("start_time") or ""))
    return {"events": all_events}


@app.post("/api/events")
async def create_event(payload: dict):
    title = str(payload.get("title", "")).strip()
    cal_id = str(payload.get("calendar_id", "shared")).strip()
    start_date = str(payload.get("start_date", "")).strip()
    end_date = str(payload.get("end_date") or start_date).strip()
    if not title or not start_date:
        raise HTTPException(status_code=400, detail="Title and start_date required")

    all_day = 1 if payload.get("all_day") else 0
    start_time = "" if all_day else str(payload.get("start_time") or "")
    end_time = "" if all_day else str(payload.get("end_time") or "")
    location = str(payload.get("location") or "").strip()
    notes = str(payload.get("notes") or "").strip()
    recurrence = str(payload.get("recurrence") or "none").strip()

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO events (calendar_id, title, start_date, end_date, start_time, end_time, all_day, location, notes, recurrence, source, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'local', ?)
        """,
        (cal_id, title, start_date, end_date, start_time, end_time, all_day, location, notes, recurrence, datetime.utcnow().isoformat()),
    )
    new_id = cur.lastrowid
    conn.commit()
    row = dict(conn.execute("SELECT * FROM events WHERE id = ?", (new_id,)).fetchone())
    conn.close()
    return {"event": row}


@app.put("/api/events/{event_id}")
async def update_event(event_id: int, payload: dict):
    conn = get_db()
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Event not found")
    all_day = 1 if payload.get("all_day", row["all_day"]) else 0
    conn.execute(
        """
        UPDATE events SET calendar_id=?, title=?, start_date=?, end_date=?, start_time=?, end_time=?, all_day=?, location=?, notes=?, recurrence=?
        WHERE id=?
        """,
        (
            payload.get("calendar_id", row["calendar_id"]),
            str(payload.get("title", row["title"])).strip(),
            payload.get("start_date", row["start_date"]),
            payload.get("end_date", row["end_date"]),
            "" if all_day else str(payload.get("start_time", row["start_time"]) or ""),
            "" if all_day else str(payload.get("end_time", row["end_time"]) or ""),
            all_day,
            str(payload.get("location", row["location"]) or "").strip(),
            str(payload.get("notes", row["notes"]) or "").strip(),
            payload.get("recurrence", row["recurrence"]),
            event_id,
        ),
    )
    conn.commit()
    updated = dict(conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone())
    conn.close()
    return {"event": updated}


@app.delete("/api/events/{event_id}")
async def delete_event(event_id: int):
    conn = get_db()
    conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/events/bulk")
async def bulk_import_events(payload: dict):
    cal_id = str(payload.get("calendar_id", "work")).strip()
    events = payload.get("events", [])
    if not isinstance(events, list) or not events:
        raise HTTPException(status_code=400, detail="No events provided")
    conn = get_db()
    cur = conn.cursor()
    now_iso = datetime.utcnow().isoformat()
    count = 0
    for ev in events:
        title = str(ev.get("title", "")).strip()
        sd = str(ev.get("start_date", "")).strip()
        if not title or not sd:
            continue
        ed = str(ev.get("end_date") or sd).strip()
        all_day = 1 if ev.get("all_day") or not ev.get("start_time") else 0
        cur.execute(
            """
            INSERT INTO events (calendar_id, title, start_date, end_date, start_time, end_time, all_day, location, notes, recurrence, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'none', 'scan', ?)
            """,
            (
                cal_id,
                title,
                sd,
                ed,
                "" if all_day else str(ev.get("start_time") or ""),
                "" if all_day else str(ev.get("end_time") or ""),
                all_day,
                str(ev.get("location") or "").strip(),
                str(ev.get("notes") or "").strip(),
                now_iso,
            ),
        )
        count += 1
    conn.commit()
    conn.close()
    return {"ok": True, "imported": count}


@app.post("/api/scan-photo")
async def scan_schedule_photo(file: UploadFile = File(...), ref_month: str = Form("")):
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty file")
    today = date.today()
    ref_month_str = ref_month.strip() or today.strftime("%Y-%m")
    try:
        ref_y, ref_m = [int(x) for x in ref_month_str.split("-")[:2]]
    except Exception:
        ref_y, ref_m = today.year, today.month

    # Support .ics upload right through the same endpoint if user picks an ICS file
    if (file.filename or "").lower().endswith(".ics"):
        evs = parse_ics_events(raw, "work", "Work", "#f59e0b", date(2000, 1, 1), date(2099, 12, 31))
        return {"events": evs, "method": "ics", "raw_text": ""}

    jpeg_bytes = optimize_image(raw)
    api_key = get_setting("gemini_api_key", "")
    model = get_setting("gemini_model", "gemini-2.5-flash")
    if api_key:
        try:
            evs = await scan_calendar_with_gemini(jpeg_bytes, api_key, model, ref_month_str)
            return {"events": evs, "method": f"gemini ({model})", "raw_text": ""}
        except Exception as e:
            img = Image.open(io.BytesIO(jpeg_bytes))
            text = pytesseract.image_to_string(img)
            evs = parse_schedule_ocr_text(text, ref_y, ref_m)
            return {"events": evs, "method": "tesseract", "warning": f"Gemini failed ({e}); used offline OCR.", "raw_text": text[:1500]}

    img = Image.open(io.BytesIO(jpeg_bytes))
    text = pytesseract.image_to_string(img)
    evs = parse_schedule_ocr_text(text, ref_y, ref_m)
    return {"events": evs, "method": "tesseract", "raw_text": text[:1500]}


@app.get("/api/settings")
async def get_settings_api():
    key = get_setting("gemini_api_key", "")
    model = get_setting("gemini_model", "gemini-2.5-flash")
    masked = f"{key[:4]}…{key[-4:]}" if len(key) >= 10 else ("Configured" if key else "")
    return {"gemini_configured": bool(key), "gemini_key_masked": masked, "gemini_model": model}


@app.post("/api/settings")
async def update_settings_api(payload: dict):
    if "gemini_api_key" in payload:
        set_setting("gemini_api_key", str(payload["gemini_api_key"] or "").strip())
    if "gemini_model" in payload and payload["gemini_model"]:
        set_setting("gemini_model", str(payload["gemini_model"]).strip())
    return await get_settings_api()
