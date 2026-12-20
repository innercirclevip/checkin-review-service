"""
Generate a compact /c?t=<token> URL for your live Render service.
Usage:
    python make_link.py
    python make_link.py TCK-501 "Los Angeles, California, USA"
"""

import os
import sys
from dotenv import load_dotenv
from itsdangerous import URLSafeTimedSerializer

load_dotenv()

BASE_URL = os.getenv("SERVICE_URL", "https://checkin-review-service.onrender.com").rstrip("/")
SECRET_KEY = os.getenv("TOKEN_SECRET", "").strip()

if not SECRET_KEY or SECRET_KEY == "change-me-in-production":
    print(
        "WARNING: TOKEN_SECRET is missing or still set to the default value.\n"
        "Set it in your PowerShell terminal first (matching Render Dashboard -> Environment -> TOKEN_SECRET):\n"
        '  $env:TOKEN_SECRET="YOUR_EXACT_RENDER_TOKEN_SECRET"\n',
        file=sys.stderr,
    )
    SECRET_KEY = "change-me-in-production"

ticket_id = sys.argv[1] if len(sys.argv) > 1 else "T1"
service_zone = sys.argv[2] if len(sys.argv) > 2 else "auto"

token = URLSafeTimedSerializer(SECRET_KEY, salt="checkin-link").dumps(
    {"t": ticket_id, "z": service_zone}
)

short_url = f"{BASE_URL}/c?t={token}"
long_url = f"{BASE_URL}/checkin-page?token={token}"

print(f"Ticket ID : {ticket_id}")
print(f"Zone      : {service_zone}")
print(f"Short URL : {short_url}")
print(f"Long URL  : {long_url}")
print(f"Admin URL : {BASE_URL}/admin")