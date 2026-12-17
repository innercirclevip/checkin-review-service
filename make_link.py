"""
Generate a compact /checkin-page URL for your live Render service.
Usage:
    python make_link.py
    python make_link.py TCK-501 "Abuja, NG"
"""

import os
import sys
from itsdangerous import URLSafeTimedSerializer

BASE_URL = os.getenv("SERVICE_URL", "https://checkin-review-service.onrender.com").rstrip("/")
SECRET_KEY = os.getenv("TOKEN_SECRET", "change-me-in-production")

ticket_id = sys.argv[1] if len(sys.argv) > 1 else "T1"
service_zone = sys.argv[2] if len(sys.argv) > 2 else "Abuja, NG"

token = URLSafeTimedSerializer(SECRET_KEY, salt="checkin-link").dumps(
    {"ticket_id": ticket_id, "service_zone": service_zone}
)

print(f"{BASE_URL}/checkin-page?token={token}")