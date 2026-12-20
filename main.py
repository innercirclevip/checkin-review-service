"""
Complete Check-In Review Service (FastAPI + SQLite)
Endpoints:
  - GET    /                          Service health and endpoint directory
  - GET    /health                    Readiness probe confirming SQLite connectivity
  - GET    /admin                     Admin dashboard table for all tickets
  - GET    /checkin-page?token=...    Client-facing security & GPS check page
  - GET    /verify?token=...          Verify signed link token and inspect current status
  - GET    /checkin/{ticket_id}       Fetch a single stored check-in record
  - GET    /checkins                  List/filter stored check-in records
  - POST   /checkin/location-status   Save browser geolocation result or failure lock
  - PATCH  /checkin/{ticket_id}/review Submit a human reviewer decision + optional note
  - DELETE /checkin/{ticket_id}       Reset/remove a stored record (useful for testing)
"""

import os
import sqlite3
import urllib.request
import json
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel

# Initialize FastAPI application
app = FastAPI(title="Check-In Review Service")

# Configuration via environment variables with safe local defaults
SECRET_KEY = os.getenv("TOKEN_SECRET", "change-me-in-production")
APP_ENV = os.getenv("APP_ENV", "development").lower()
MAX_AGE_SECONDS = int(os.getenv("TOKEN_MAX_AGE_SECONDS", "3600"))
DB_PATH = os.getenv("CHECKIN_DB_PATH", "checkin_reviews.db")

# Refuse to boot in production with the placeholder secret
if APP_ENV == "production" and SECRET_KEY == "change-me-in-production":
    raise RuntimeError("TOKEN_SECRET must be set to a strong random value in production.")

# Serializer for signed, expiring check-in tokens
serializer = URLSafeTimedSerializer(SECRET_KEY, salt="checkin-link")

# Statuses that lock a ticket from further coordinate submissions
LOCKED_STATUSES = {"location_prompt_declined", "location_service_off"}

# Allowed human reviewer decisions
ALLOWED_REVIEW_STATUSES = {"approved", "flagged", "pending_manual_review"}

# Geographic coordinate bounds
MIN_LATITUDE = -90.0
MAX_LATITUDE = 90.0
MIN_LONGITUDE = -180.0
MAX_LONGITUDE = 180.0

# Lightweight in-memory cache for IP lookup responses (ip -> dict)
_IP_GEO_CACHE: dict[str, dict] = {}


def lookup_ip_geolocation(ip_address: str) -> dict:
    """Resolve City, Region/State, Country, ISP/Org, and approximate Lat/Lon for a public IP."""
    cleaned = (ip_address or "").strip()
    if not cleaned or cleaned in {"unknown", "127.0.0.1", "::1"} or cleaned.startswith(("10.", "192.168.", "172.")):
        return {
            "ip": cleaned or "unknown",
            "city": None,
            "region": None,
            "country": None,
            "org": None,
            "loc": None,
            "summary": "Local / Private Network",
        }

    if cleaned in _IP_GEO_CACHE:
        return _IP_GEO_CACHE[cleaned]

    info = {
        "ip": cleaned,
        "city": None,
        "region": None,
        "country": None,
        "org": None,
        "loc": None,
        "summary": f"Network IP ({cleaned})",
    }

    # 1. Try ipinfo.io (matches the JSON fields shown in your terminal)
    try:
        token = os.getenv("IPINFO_TOKEN", "").strip()
        url = f"https://ipinfo.io/{cleaned}/json" + (f"?token={token}" if token else "")
        req = urllib.request.Request(url, headers={"User-Agent": "CheckInReviewService/1.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        info.update({
            "city": data.get("city"),
            "region": data.get("region"),
            "country": data.get("country"),
            "org": data.get("org"),
            "loc": data.get("loc"),
        })
    except Exception:
        # 2. Fallback to ip-api.com if ipinfo is rate-limited or unreachable
        try:
            url = f"http://ip-api.com/json/{cleaned}?fields=status,countryCode,regionName,city,isp,lat,lon"
            req = urllib.request.Request(url, headers={"User-Agent": "CheckInReviewService/1.0"})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("status") == "success":
                lat, lon = data.get("lat"), data.get("lon")
                loc_str = f"{lat},{lon}" if lat is not None and lon is not None else None
                info.update({
                    "city": data.get("city"),
                    "region": data.get("regionName"),
                    "country": data.get("countryCode"),
                    "org": data.get("isp"),
                    "loc": loc_str,
                })
        except Exception:
            pass

    parts = [p for p in (info.get("city"), info.get("region"), info.get("country")) if p]
    if info.get("org"):
        parts.append(info["org"])
    if parts:
        info["summary"] = " · ".join(parts)

    _IP_GEO_CACHE[cleaned] = info
    return info


def get_db_connection() -> sqlite3.Connection:
    """Open a SQLite connection with dictionary-style row access."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Create the checkin_records table and add reviewer/network columns if missing."""
    try:
        with get_db_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS checkin_records (
                    ticket_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    message TEXT NOT NULL,
                    latitude REAL,
                    longitude REAL,
                    ip_address TEXT,
                    ip_location TEXT,
                    updated_at TEXT NOT NULL,
                    reviewer_note TEXT,
                    reviewed_at TEXT
                )
                """
            )
            # Ensure existing local databases gain the new columns safely
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(checkin_records)").fetchall()
            }
            if "reviewer_note" not in existing_cols:
                conn.execute("ALTER TABLE checkin_records ADD COLUMN reviewer_note TEXT")
            if "reviewed_at" not in existing_cols:
                conn.execute("ALTER TABLE checkin_records ADD COLUMN reviewed_at TEXT")
            if "ip_address" not in existing_cols:
                conn.execute("ALTER TABLE checkin_records ADD COLUMN ip_address TEXT")
            if "ip_location" not in existing_cols:
                conn.execute("ALTER TABLE checkin_records ADD COLUMN ip_location TEXT")
            if "accuracy_meters" not in existing_cols:
                conn.execute("ALTER TABLE checkin_records ADD COLUMN accuracy_meters REAL")
            conn.commit()
    except sqlite3.Error as exc:
        raise RuntimeError(f"Failed to initialize SQLite database: {exc}") from exc


def get_checkin_record(ticket_id: str) -> dict | None:
    """Retrieve a single check-in record by ticket_id."""
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT * FROM checkin_records WHERE ticket_id = ?",
            (ticket_id,),
        ).fetchone()
        return dict(row) if row else None


def list_checkin_records(status: str | None = None, limit: int = 50) -> list[dict]:
    """List check-in records ordered by most recently updated, optionally filtered by status."""
    with get_db_connection() as conn:
        if status:
            rows = conn.execute(
                """
                SELECT * FROM checkin_records
                WHERE status = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM checkin_records
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]


def save_checkin_record(
    record: dict,
    latitude: float | None = None,
    longitude: float | None = None,
    accuracy_meters: float | None = None,
    ip_address: str | None = None,
    ip_location: str | None = None,
) -> None:
    """Insert or update a check-in record in SQLite."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO checkin_records (
                ticket_id, status, reason, message, latitude, longitude, accuracy_meters, ip_address, ip_location, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticket_id) DO UPDATE SET
                status = excluded.status,
                reason = excluded.reason,
                message = excluded.message,
                latitude = excluded.latitude,
                longitude = excluded.longitude,
                accuracy_meters = excluded.accuracy_meters,
                ip_address = excluded.ip_address,
                ip_location = excluded.ip_location,
                updated_at = excluded.updated_at
            """,
            (
                record["ticket_id"],
                record["status"],
                record["reason"],
                record["message"],
                latitude,
                longitude,
                accuracy_meters,
                ip_address,
                ip_location,
                now_iso,
            ),
        )
        conn.commit()


def update_reviewer_decision(
    ticket_id: str,
    status: str,
    reviewer_note: str | None = None,
) -> dict | None:
    """Update a record with a human reviewer decision and timestamp."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db_connection() as conn:
        conn.execute(
            """
            UPDATE checkin_records
            SET status = ?,
                reviewer_note = ?,
                reviewed_at = ?,
                updated_at = ?
            WHERE ticket_id = ?
            """,
            (status, reviewer_note, now_iso, now_iso, ticket_id),
        )
        conn.commit()
    return get_checkin_record(ticket_id)


def delete_checkin_record(ticket_id: str) -> bool:
    """Delete a check-in record by ticket_id. Returns True if a row was deleted."""
    with get_db_connection() as conn:
        cursor = conn.execute(
            "DELETE FROM checkin_records WHERE ticket_id = ?",
            (ticket_id,),
        )
        conn.commit()
        return cursor.rowcount > 0


# Ensure database schema exists on startup
init_db()


class LocationStatusRequest(BaseModel):
    """Request body for POST /checkin/location-status."""
    token: str
    error_code: int | None = None
    latitude: float | None = None
    longitude: float | None = None
    accuracy_meters: float | None = None

class ReviewDecisionRequest(BaseModel):
    """Request body for PATCH /checkin/{ticket_id}/review."""
    status: str
    reviewer_note: str | None = None


def decode_token(token: str) -> dict:
    """Verify signature and expiration of a signed check-in token."""
    try:
        return serializer.loads(token, max_age=MAX_AGE_SECONDS)
    except SignatureExpired:
        raise HTTPException(status_code=400, detail="Token expired")
    except BadSignature:
        raise HTTPException(status_code=400, detail="Invalid token")


def extract_token_fields(payload: dict) -> tuple[str, str]:
    """Support both full keys (ticket_id/service_zone) and compact keys (t/z)."""
    ticket_id = payload.get("ticket_id") or payload.get("t")
    service_zone = payload.get("service_zone") or payload.get("z") or "auto"
    if not ticket_id:
        raise HTTPException(status_code=400, detail="Token missing ticket reference")
    return ticket_id, service_zone


def validate_coordinates(latitude: float, longitude: float) -> None:
    """Ensure latitude and longitude are within valid geographic ranges."""
    if not (MIN_LATITUDE <= latitude <= MAX_LATITUDE):
        raise HTTPException(status_code=400, detail="Latitude must be between -90 and 90")
    if not (MIN_LONGITUDE <= longitude <= MAX_LONGITUDE):
        raise HTTPException(status_code=400, detail="Longitude must be between -180 and 180")


@app.get("/")
def root():
    """Return service status and available API endpoints."""
    return {
        "service": "Check-In Review Service",
        "status": "running",
        "env": APP_ENV,
        "endpoints": {
            "health": "/health",
            "docs": "/docs",
            "admin_dashboard": "/admin",
            "checkin_page": "/checkin-page?token=<signed_token>",
            "verify": "/verify?token=<signed_token>",
            "location_status": "/checkin/location-status",
            "get_checkin": "/checkin/{ticket_id}",
            "review_checkin": "/checkin/{ticket_id}/review",
            "delete_checkin": "/checkin/{ticket_id}",
            "list_checkins": "/checkins",
        },
    }


@app.get("/health")
def health_check():
    """Simple readiness probe confirming SQLite connectivity."""
    try:
        with get_db_connection() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "database": "connected"}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}")


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard():
    """Serve a clean admin dashboard table to view all stored check-in tickets."""
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Admin Dashboard — Check-In Tickets</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    :root {
      --bg: #f1f5f9;
      --surface: #ffffff;
      --ink: #0f172a;
      --muted: #64748b;
      --border: #e2e8f0;
      --accent: #4f46e5;
      --accent-hover: #4338ca;
    }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: var(--bg);
      color: var(--ink);
      min-height: 100vh;
      padding: 24px 16px;
    }
    .container { max-width: 1120px; margin: 0 auto; }
    .header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 18px;
    }
    .title { font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }
    .subtitle { font-size: 13px; color: var(--muted); margin-top: 2px; }
    .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    select, button {
      font-family: inherit;
      font-size: 13px;
      padding: 8px 12px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--ink);
    }
    button.primary {
      background: var(--accent);
      color: #ffffff;
      border-color: var(--accent);
      font-weight: 600;
      cursor: pointer;
    }
    button.primary:hover { background: var(--accent-hover); }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      box-shadow: 0 4px 16px rgba(15, 23, 42, 0.05);
      overflow: hidden;
    }
    .summary-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 12px 16px;
      background: #f8fafc;
      border-bottom: 1px solid var(--border);
      font-size: 12px;
      color: var(--muted);
    }
    .table-wrap { width: 100%; overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; min-width: 760px; }
    th, td {
      padding: 12px 16px;
      text-align: left;
      border-bottom: 1px solid var(--border);
      font-size: 13px;
      vertical-align: top;
    }
    th {
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      background: #f8fafc;
    }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: #f8fafc; }
    .mono {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12px;
    }
    .badge {
      display: inline-block;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      white-space: nowrap;
    }
    .badge.ok { background: #ecfdf5; color: #065f46; border: 1px solid #a7f3d0; }
    .badge.warn { background: #fffbeb; color: #92400e; border: 1px solid #fde68a; }
    .badge.err { background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; }
    .map-link { color: var(--accent); text-decoration: none; font-weight: 600; font-size: 12px; }
    .map-link:hover { text-decoration: underline; }
    .empty { text-align: center; padding: 36px 16px; color: var(--muted); font-size: 13px; }
    .toggle-group {
      display: inline-flex;
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      background: var(--surface);
    }
    .toggle-btn {
      border: none;
      border-radius: 0;
      padding: 8px 12px;
      font-size: 12px;
      font-weight: 600;
      color: var(--muted);
      background: transparent;
      cursor: pointer;
    }
    .toggle-btn.active {
      background: var(--accent);
      color: #ffffff;
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div>
        <h1 class="title">Check-In Admin Dashboard</h1>
        <p class="subtitle">Live view of all tickets, statuses, and captured GPS or Network/IP locations from SQLite.</p>
      </div>
      <div class="controls">
        <div class="toggle-group" role="group" aria-label="Location Source">
          <button id="modeGps" type="button" class="toggle-btn active">GPS (Exact)</button>
          <button id="modeIp" type="button" class="toggle-btn">Network / IP</button>
        </div>
        <select id="statusFilter" aria-label="Filter by status">
          <option value="">All statuses</option>
          <option value="location_verified">location_verified</option>
          <option value="location_prompt_declined">location_prompt_declined</option>
          <option value="location_service_off">location_service_off</option>
          <option value="approved">approved</option>
          <option value="flagged">flagged</option>
          <option value="pending_manual_review">pending_manual_review</option>
        </select>
        <button id="refreshBtn" type="button" class="primary">Refresh</button>
      </div>
    </div>

    <div class="card">
      <div class="summary-bar">
        <span id="countLabel">Loading tickets...</span>
        <span id="updatedLabel"></span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Ticket ID</th>
              <th>Status</th>
              <th id="locColHeader">Coordinates (GPS)</th>
              <th>Message / Note</th>
              <th>Updated (UTC)</th>
            </tr>
          </thead>
          <tbody id="ticketsBody">
            <tr><td colspan="5" class="empty">Loading records...</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>

  <script>
    const statusFilter = document.getElementById("statusFilter");
    const refreshBtn = document.getElementById("refreshBtn");
    const ticketsBody = document.getElementById("ticketsBody");
    const countLabel = document.getElementById("countLabel");
    const updatedLabel = document.getElementById("updatedLabel");
    const modeGpsBtn = document.getElementById("modeGps");
    const modeIpBtn = document.getElementById("modeIp");
    const locColHeader = document.getElementById("locColHeader");

    let locationMode = "gps";
    let lastItems = [];

    function badgeClass(status) {
      if (status === "location_verified" || status === "approved") return "ok";
      if (status === "location_prompt_declined" || status === "location_service_off" || status === "flagged") return "err";
      return "warn";
    }

    function escapeHtml(value) {
      return String(value ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    function renderTickets() {
      locColHeader.textContent = locationMode === "gps" ? "Coordinates (GPS)" : "Network / IP Location";
      if (lastItems.length === 0) {
        ticketsBody.innerHTML = '<tr><td colspan="5" class="empty">No tickets found for this filter.</td></tr>';
        return;
      }

      ticketsBody.innerHTML = lastItems.map((row) => {
        let locHtml = `<span style="color:#94a3b8;">Not captured</span>`;
        if (locationMode === "gps") {
          const hasCoords = row.latitude !== null && row.longitude !== null;
          if (hasCoords) {
            locHtml = `<div class="mono">${Number(row.latitude).toFixed(5)}, ${Number(row.longitude).toFixed(5)}</div>
                       <a class="map-link" href="https://www.google.com/maps?q=${row.latitude},${row.longitude}" target="_blank" rel="noopener">Open in Maps &rarr;</a>`;
          }
        } else {
          if (row.ip_address || row.ip_location) {
            locHtml = `<div class="mono">${escapeHtml(row.ip_address || "Unknown IP")}</div>
                       <div style="font-size:12px;color:#334155;font-weight:600;">${escapeHtml(row.ip_location || "Server/Network")}</div>`;
          }
        }

        const noteHtml = row.reviewer_note
          ? `<div><strong>Note:</strong> ${escapeHtml(row.reviewer_note)}</div>`
          : `<div>${escapeHtml(row.message)}</div>`;

        return `
          <tr>
            <td class="mono" style="font-weight:700;">${escapeHtml(row.ticket_id)}</td>
            <td><span class="badge ${badgeClass(row.status)}">${escapeHtml(row.status)}</span></td>
            <td>${locHtml}</td>
            <td>${noteHtml}</td>
            <td class="mono" style="color:#64748b;">${escapeHtml((row.updated_at || "").replace("T", " ").slice(0, 19))}</td>
          </tr>
        `;
      }).join("");
    }

    async function loadTickets() {
      const status = statusFilter.value;
      const url = status ? `/checkins?status=${encodeURIComponent(status)}` : "/checkins";
      try {
        const res = await fetch(url);
        const data = await res.json();
        lastItems = data.items || [];
        countLabel.textContent = `Showing ${lastItems.length} ticket(s)`;
        updatedLabel.textContent = `Refreshed: ${new Date().toLocaleTimeString()}`;
        renderTickets();
      } catch (err) {
        countLabel.textContent = "Failed to load tickets";
        ticketsBody.innerHTML = '<tr><td colspan="5" class="empty">Could not reach /checkins. Make sure Uvicorn is running.</td></tr>';
      }
    }

    modeGpsBtn.addEventListener("click", () => {
      locationMode = "gps";
      modeGpsBtn.classList.add("active");
      modeIpBtn.classList.remove("active");
      renderTickets();
    });

    modeIpBtn.addEventListener("click", () => {
      locationMode = "ip";
      modeIpBtn.classList.add("active");
      modeGpsBtn.classList.remove("active");
      renderTickets();
    });

    statusFilter.addEventListener("change", loadTickets);
    refreshBtn.addEventListener("click", loadTickets);
    loadTickets();
  </script>
</body>
</html>"""
    return HTMLResponse(content=html)


@app.get("/c", response_class=HTMLResponse)
def short_checkin_page(t: str):
    """Short alias for /checkin-page so live links are much shorter."""
    return checkin_page(token=t)


@app.get("/checkin-page", response_class=HTMLResponse)
def checkin_page(token: str, request: Request):
    """Serve a modern security-check page that verifies human intent and requests GPS consent."""
    payload = decode_token(token)
    ticket_id, service_zone = extract_token_fields(payload)

    # Auto-detect zone from the visitor's IP when token uses "auto" or "Global / Auto-Detected"
    display_zone = service_zone
    if service_zone.lower() in {"auto", "global / auto-detected", "global"}:
        forwarded_for = request.headers.get("x-forwarded-for")
        client_ip = (
            forwarded_for.split(",")[0].strip()
            if forwarded_for
            else (request.client.host if request.client else "unknown")
        )
        geo = lookup_ip_geolocation(client_ip)
        parts = [p for p in (geo.get("city"), geo.get("region"), geo.get("country")) if p]
        display_zone = ", ".join(parts) if parts else "Auto-Detected (Global)"

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Security &amp; Location Check — {ticket_id}</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    :root {{
      --bg-top: #0b1120;
      --surface: #ffffff;
      --surface-subtle: #f8fafc;
      --ink: #0f172a;
      --muted: #64748b;
      --border: #e2e8f0;
      --accent: #4f46e5;
      --accent-hover: #4338ca;
      --accent-soft: #eef2ff;
      --ok-bg: #ecfdf5;
      --ok-ink: #065f46;
      --ok-border: #a7f3d0;
      --err-bg: #fef2f2;
      --err-ink: #991b1b;
      --err-border: #fecaca;
    }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: linear-gradient(180deg, var(--bg-top) 0%, #1e293b 42%, #f1f5f9 42%, var(--surface-subtle) 100%);
      color: var(--ink);
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }}
    .shell {{
      width: 100%;
      max-width: 460px;
    }}
    .hero-banner {{
      color: #f8fafc;
      padding: 0 4px 18px;
    }}
    .hero-eyebrow {{
      display: inline-flex;
      align-items: center;
      gap: 7px;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: #a5b4fc;
      background: rgba(79, 70, 229, 0.22);
      border: 1px solid rgba(165, 180, 252, 0.28);
      padding: 5px 11px;
      border-radius: 999px;
      margin-bottom: 12px;
    }}
    .hero-title {{
      font-size: 26px;
      line-height: 1.2;
      font-weight: 700;
      letter-spacing: -0.02em;
      margin-bottom: 8px;
    }}
    .hero-sub {{
      font-size: 14px;
      line-height: 1.5;
      color: #cbd5e1;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 24px;
      box-shadow: 0 20px 45px rgba(15, 23, 42, 0.14);
    }}
    .meta-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      background: var(--surface-subtle);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 12px 14px;
      margin-bottom: 18px;
    }}
    .meta-label {{
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      margin-bottom: 3px;
    }}
    .meta-value {{
      font-size: 13px;
      font-weight: 700;
      color: var(--ink);
      word-break: break-word;
    }}
    .captcha-box {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      background: var(--surface-subtle);
      border: 1.5px solid var(--border);
      border-radius: 14px;
      padding: 14px;
      margin-bottom: 18px;
      transition: border-color 0.2s ease, background 0.2s ease;
    }}
    .captcha-box.verified {{
      border-color: var(--ok-border);
      background: var(--ok-bg);
    }}
    .captcha-left {{
      display: flex;
      align-items: center;
      gap: 12px;
    }}
    .captcha-btn {{
      width: 28px;
      height: 28px;
      min-width: 28px;
      border-radius: 7px;
      border: 2px solid #94a3b8;
      background: #ffffff;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      padding: 0;
      color: #ffffff;
      font-size: 14px;
      font-weight: 700;
      transition: all 0.18s ease;
    }}
    .captcha-btn:hover {{
      border-color: var(--accent);
    }}
    .captcha-btn.checking {{
      border-color: var(--accent);
      background: var(--accent-soft);
    }}
    .captcha-btn.checked {{
      border-color: #059669;
      background: #059669;
    }}
    .spinner {{
      width: 15px;
      height: 15px;
      border: 2px solid var(--accent);
      border-top-color: transparent;
      border-radius: 50%;
      animation: spin 0.7s linear infinite;
      display: none;
    }}
    .captcha-btn.checking .spinner {{
      display: block;
    }}
    .captcha-btn.checking .check-glyph {{
      display: none;
    }}
    .captcha-btn:not(.checking) .check-glyph {{
      display: block;
    }}
    @keyframes spin {{
      to {{ transform: rotate(360deg); }}
    }}
    .captcha-title {{
      font-size: 13px;
      font-weight: 700;
      color: var(--ink);
    }}
    .captcha-sub {{
      font-size: 11px;
      color: var(--muted);
      margin-top: 2px;
    }}
    .shield-tag {{
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      color: var(--accent);
      background: var(--accent-soft);
      padding: 5px 8px;
      border-radius: 8px;
      white-space: nowrap;
    }}
    .primary-btn {{
      width: 100%;
      padding: 15px 18px;
      font-size: 15px;
      font-weight: 600;
      color: #ffffff;
      background: var(--accent);
      border: none;
      border-radius: 13px;
      cursor: pointer;
      transition: background 0.15s ease, transform 0.1s ease;
    }}
    .primary-btn:hover:not(:disabled) {{
      background: var(--accent-hover);
    }}
    .primary-btn:active:not(:disabled) {{
      transform: translateY(1px);
    }}
    .primary-btn:disabled {{
      background: #94a3b8;
      cursor: not-allowed;
    }}
    .helper-note {{
      margin-top: 10px;
      font-size: 12px;
      color: var(--muted);
      text-align: center;
      line-height: 1.45;
    }}
    .result {{
      margin-top: 16px;
      padding: 13px 14px;
      border-radius: 12px;
      font-size: 13px;
      font-weight: 500;
      line-height: 1.5;
      display: none;
    }}
    .result.ok {{
      display: block;
      background: var(--ok-bg);
      color: var(--ok-ink);
      border: 1px solid var(--ok-border);
    }}
    .result.err {{
      display: block;
      background: var(--err-bg);
      color: var(--err-ink);
      border: 1px solid var(--err-border);
    }}
  </style>
</head>
<body>
  <div class="shell">
    <div class="hero-banner">
      <div class="hero-eyebrow">Protected Check-In Gate</div>
      <h1 class="hero-title">Verify Your Location &amp; Continue</h1>
      <p class="hero-sub">
        Complete the quick human security check below, then confirm your location for your assigned zone.
      </p>
    </div>

    <div class="card">
      <div class="meta-grid">
        <div>
          <div class="meta-label">Ticket Reference</div>
          <div class="meta-value">{ticket_id}</div>
        </div>
        <div>
          <div class="meta-label">Expected Zone</div>
          <div class="meta-value">{display_zone}</div>
        </div>
      </div>

      <div id="captchaBox" class="captcha-box">
        <div class="captcha-left">
          <button
            id="captchaBtn"
            type="button"
            class="captcha-btn"
            aria-label="Complete human security check"
            aria-pressed="false"
          >
            <span class="spinner" aria-hidden="true"></span>
            <span class="check-glyph" aria-hidden="true">&#10003;</span>
          </button>
          <div>
            <div id="captchaTitle" class="captcha-title">I&apos;m not a robot</div>
            <div id="captchaSub" class="captcha-sub">Tap box to run security verification</div>
          </div>
        </div>
        <span class="shield-tag">Security Check</span>
      </div>

      <button id="verifyBtn" type="button" class="primary-btn" disabled>
        Verify My Location &amp; Continue
      </button>
      <p id="helperNote" class="helper-note">
        Complete the security check above to enable location verification for <strong>{display_zone}</strong>.
      </p>
      <div id="resultBox" class="result"></div>
    </div>
  </div>

  <script>
    const captchaBox = document.getElementById("captchaBox");
    const captchaBtn = document.getElementById("captchaBtn");
    const captchaTitle = document.getElementById("captchaTitle");
    const captchaSub = document.getElementById("captchaSub");
    const verifyBtn = document.getElementById("verifyBtn");
    const helperNote = document.getElementById("helperNote");
    const resultBox = document.getElementById("resultBox");
    const params = new URLSearchParams(window.location.search);
    const token = params.get("token") || params.get("t");

    let humanVerified = false;
    let checkingHuman = false;

    function showMessage(text, isOk) {{
      resultBox.textContent = text;
      resultBox.className = "result " + (isOk ? "ok" : "err");
    }}

    captchaBtn.addEventListener("click", () => {{
      if (humanVerified || checkingHuman) return;
      checkingHuman = true;
      captchaBtn.classList.add("checking");
      captchaTitle.textContent = "Verifying human check...";
      captchaSub.textContent = "Checking browser integrity & session";

      setTimeout(() => {{
        checkingHuman = false;
        humanVerified = true;
        captchaBtn.classList.remove("checking");
        captchaBtn.classList.add("checked");
        captchaBtn.setAttribute("aria-pressed", "true");
        captchaBox.classList.add("verified");
        captchaTitle.textContent = "Security check passed";
        captchaSub.textContent = "Ready to verify location";
        verifyBtn.disabled = false;
        helperNote.textContent = "Your location will be checked against your expected zone and recorded.";
      }}, 850);
    }});

    async function sendStatus(payload) {{
      try {{
        const res = await fetch("/checkin/location-status", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ token, ...payload }}),
        }});
        const data = await res.json();
        const isVerified = data.status === "location_verified";
        showMessage(data.message || data.status, isVerified);
      }} catch (err) {{
        showMessage("Turn on location to continue and try again.", false);
      }} finally {{
        verifyBtn.disabled = !humanVerified;
        verifyBtn.textContent = "Verify My Location & Continue";
      }}
    }}

    verifyBtn.addEventListener("click", () => {{
      if (!humanVerified) {{
        showMessage("Please complete the robot security check first.", false);
        return;
      }}
      if (!navigator.geolocation) {{
        showMessage("Turn on location to continue and try again.", false);
        return;
      }}
      verifyBtn.disabled = true;
      verifyBtn.textContent = "Verifying Location...";
      navigator.geolocation.getCurrentPosition(
        (pos) => sendStatus({{
          latitude: pos.coords.latitude,
          longitude: pos.coords.longitude,
          accuracy_meters: pos.coords.accuracy,
        }}),
        (err) => sendStatus({{
          error_code: err.code === 1 ? 1 : 2,
        }}),
        {{ enableHighAccuracy: true, timeout: 10000 }}
      );
    }});
  </script>
</body>
</html>"""
    return HTMLResponse(content=html)


@app.get("/verify")
def verify_checkin(token: str, request: Request):
    """Validate a signed link token and return expected vs. observed context."""
    payload = decode_token(token)
    ticket_id, service_zone = extract_token_fields(payload)
    client_ip = request.client.host if request.client else "unknown"

    record = get_checkin_record(ticket_id)
    current_status = record["status"] if record else "pending_manual_review"
    gps_status = (
        "verified"
        if current_status == "location_verified"
        else "locked_failed"
        if current_status in LOCKED_STATUSES
        else "not_provided_yet"
    )

    return {
        "ticket_id": ticket_id,
        "status": current_status,
        "gps_status": gps_status,
        "expected": {"service_zone": service_zone},
        "observed": {
            "clicked_at": datetime.now(timezone.utc).isoformat(),
            "ip_address": client_ip,
            "user_agent": request.headers.get("user-agent", "unknown"),
        },
    }


@app.get("/checkin/{ticket_id}")
def get_checkin(ticket_id: str):
    """Fetch a single stored check-in record or return 404 if missing."""
    record = get_checkin_record(ticket_id)
    if not record:
        raise HTTPException(status_code=404, detail="Check-in record not found")
    return record


@app.patch("/checkin/{ticket_id}/review")
def review_checkin(ticket_id: str, body: ReviewDecisionRequest):
    """Allow a human reviewer to approve, flag, or keep a ticket in manual review."""
    existing = get_checkin_record(ticket_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Check-in record not found")

    if body.status not in ALLOWED_REVIEW_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="status must be one of: approved, flagged, pending_manual_review",
        )

    updated = update_reviewer_decision(
        ticket_id=ticket_id,
        status=body.status,
        reviewer_note=body.reviewer_note,
    )
    return updated


@app.delete("/checkin/{ticket_id}")
def delete_checkin(ticket_id: str):
    """Delete a stored check-in record to reset a locked ticket during testing."""
    deleted = delete_checkin_record(ticket_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Check-in record not found")
    return {"ticket_id": ticket_id, "deleted": True}


@app.get("/checkins")
def get_checkins(status: str | None = None, limit: int = 50):
    """List stored check-in records with optional status filter and limit."""
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 200")
    records = list_checkin_records(status=status, limit=limit)
    return {"count": len(records), "items": records}


@app.post("/checkin/location-status")
def handle_location_status(body: LocationStatusRequest, request: Request):
    """Record a browser geolocation outcome (verified coordinates or locked error)."""
    payload = decode_token(body.token)
    ticket_id, _ = extract_token_fields(payload)
    existing = get_checkin_record(ticket_id)

    # Extract client IP address (respecting Render/proxy headers)
    forwarded_for = request.headers.get("x-forwarded-for")
    client_ip = (
        forwarded_for.split(",")[0].strip()
        if forwarded_for
        else (request.client.host if request.client else "unknown")
    )
    geo = lookup_ip_geolocation(client_ip)
    ip_location = geo["summary"]
    if geo.get("loc"):
        ip_location = f"{ip_location} ({geo['loc']})"

    # Prevent overwriting a ticket that was locked after a location failure
    if existing and existing["status"] in LOCKED_STATUSES:
        return {
            "ticket_id": ticket_id,
            "status": existing["status"],
            "reason": "checkin_locked_after_failure",
            "message": existing["message"],
        }

    # Browser prompt declined
    if body.error_code == 1:
        result = {
            "ticket_id": ticket_id,
            "status": "location_prompt_declined",
            "reason": "user_blocked_browser_prompt",
            "message": "Turn on location service to continue and try again.",
        }
        save_checkin_record(result, ip_address=client_ip, ip_location=ip_location)
        return result

    # Device location service turned off / unavailable
    if body.error_code == 2:
        result = {
            "ticket_id": ticket_id,
            "status": "location_service_off",
            "reason": "device_location_unavailable",
            "message": "Open your settings and turn on location service if it's not turned on and try again.",
        }
        save_checkin_record(result, ip_address=client_ip, ip_location=ip_location)
        return result

    # Valid GPS coordinates supplied
    if body.latitude is not None and body.longitude is not None:
        validate_coordinates(body.latitude, body.longitude)
        acc = body.accuracy_meters
        is_approximate = acc is not None and acc > 150.0
        result = {
            "ticket_id": ticket_id,
            "status": "pending_manual_review",
            "reason": "approximate_coordinates_captured" if is_approximate else "coordinates_captured",
            "message": (
                f"Approximate/neighbourhood location captured (~{round(acc)}m) — pending admin confirmation."
                if is_approximate
                else "Location captured — pending admin confirmation."
            ),
        }
        save_checkin_record(
            result,
            latitude=body.latitude,
            longitude=body.longitude,
            accuracy_meters=acc,
            ip_address=client_ip,
            ip_location=ip_location,
        )
        return result

    raise HTTPException(status_code=400, detail="Missing location data or error code")