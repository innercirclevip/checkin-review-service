"""
End-to-end verification script for Check-In Review Service.
Make sure Uvicorn is running first:
    python -m uvicorn main:app --reload
Then run:
    python test_checkin.py
"""

import os
import httpx
from itsdangerous import URLSafeTimedSerializer

BASE_URL = "http://127.0.0.1:8000"
SECRET_KEY = os.getenv("TOKEN_SECRET", "change-me-in-production")
serializer = URLSafeTimedSerializer(SECRET_KEY, salt="checkin-link")


def make_token(ticket_id: str, service_zone: str = "Lagos, NG") -> str:
    """Create a valid signed check-in token."""
    return serializer.dumps({"ticket_id": ticket_id, "service_zone": service_zone})


def make_bad_token(ticket_id: str, service_zone: str = "Lagos, NG") -> str:
    """Create a token with a corrupted signature to test 400 rejection."""
    token = serializer.dumps({"ticket_id": ticket_id, "service_zone": service_zone})
    parts = token.split(".")
    return ".".join(parts[:-1] + ["expired_sig_check"])


def main() -> None:
    with httpx.Client(base_url=BASE_URL, timeout=10.0) as client:
        # 1. Health / root endpoint
        root_res = client.get("/")
        assert root_res.status_code == 200, f"Unexpected root status: {root_res.status_code}"
        print("GET /:", root_res.status_code, root_res.json())

        # Clean up test tickets from previous runs so assertions are repeatable
        for tid in ("TCK-1042", "TCK-1043", "TCK-1044"):
            client.delete(f"/checkin/{tid}")

        # 2. Declined prompt (error_code = 1) locks the ticket
        declined_token = make_token("TCK-1042")
        verify_res = client.get("/verify", params={"token": declined_token})
        assert verify_res.status_code == 200
        print("GET /verify (TCK-1042):", verify_res.status_code, verify_res.json())

        declined_res = client.post(
            "/checkin/location-status",
            json={"token": declined_token, "error_code": 1},
        )
        assert declined_res.status_code == 200
        print("POST declined:", declined_res.status_code, declined_res.json())

        locked_res = client.post(
            "/checkin/location-status",
            json={"token": declined_token, "latitude": 6.5244, "longitude": 3.3792},
        )
        assert locked_res.status_code == 200
        assert locked_res.json()["reason"] == "checkin_locked_after_failure"
        print("POST coords after decline (locked):", locked_res.status_code, locked_res.json())

        # 3. Location service off (error_code = 2)
        off_token = make_token("TCK-1043")
        off_res = client.post(
            "/checkin/location-status",
            json={"token": off_token, "error_code": 2},
        )
        assert off_res.status_code == 200
        print("POST service off:", off_res.status_code, off_res.json())

        # 4. Successful GPS verification
        ok_token = make_token("TCK-1044")
        ok_res = client.post(
            "/checkin/location-status",
            json={"token": ok_token, "latitude": 6.5244, "longitude": 3.3792},
        )
        assert ok_res.status_code == 200
        assert ok_res.json()["status"] == "location_verified"
        print("POST verified:", ok_res.status_code, ok_res.json())

        # 5. Lookup existing (200) and missing (404) records
        lookup_ok = client.get("/checkin/TCK-1044")
        assert lookup_ok.status_code == 200
        print("GET /checkin/TCK-1044:", lookup_ok.status_code, lookup_ok.json())

        lookup_missing = client.get("/checkin/TCK-9999")
        assert lookup_missing.status_code == 404
        print("GET /checkin/TCK-9999:", lookup_missing.status_code, lookup_missing.json())

        # 6. Coordinate range validation (400)
        bad_lat_res = client.post(
            "/checkin/location-status",
            json={"token": make_token("TCK-1045"), "latitude": 120.0, "longitude": 3.3792},
        )
        assert bad_lat_res.status_code == 400
        print("POST invalid latitude (400):", bad_lat_res.status_code, bad_lat_res.json())

        bad_lon_res = client.post(
            "/checkin/location-status",
            json={"token": make_token("TCK-1046"), "latitude": 6.5244, "longitude": -250.0},
        )
        assert bad_lon_res.status_code == 400
        print("POST invalid longitude (400):", bad_lon_res.status_code, bad_lon_res.json())

        # 7. Invalid / tampered token checks (400)
        bad_token_res = client.post(
            "/checkin/location-status",
            json={"token": "tampered.invalid.token", "latitude": 6.5244, "longitude": 3.3792},
        )
        assert bad_token_res.status_code == 400
        print("POST invalid token (400):", bad_token_res.status_code, bad_token_res.json())

        bad_sig_res = client.get("/verify", params={"token": make_bad_token("TCK-1047")})
        assert bad_sig_res.status_code == 400
        print("GET /verify bad signature (400):", bad_sig_res.status_code, bad_sig_res.json())

        # 8. List & filter check-ins
        all_res = client.get("/checkins")
        assert all_res.status_code == 200
        print("GET /checkins (all):", all_res.status_code, all_res.json())

        verified_res = client.get("/checkins", params={"status": "location_verified"})
        assert verified_res.status_code == 200
        print("GET /checkins?status=location_verified:", verified_res.status_code, verified_res.json())

        bad_limit_res = client.get("/checkins", params={"limit": 500})
        assert bad_limit_res.status_code == 400
        print("GET /checkins invalid limit (400):", bad_limit_res.status_code, bad_limit_res.json())

        # 9. Reviewer decision workflow (PATCH /checkin/{ticket_id}/review)
        review_ok = client.patch(
            "/checkin/TCK-1042/review",
            json={"status": "approved", "reviewer_note": "Confirmed by phone call"},
        )
        assert review_ok.status_code == 200
        assert review_ok.json()["status"] == "approved"
        assert review_ok.json()["reviewer_note"] == "Confirmed by phone call"
        print("PATCH /checkin/TCK-1042/review (approved):", review_ok.status_code, review_ok.json())

        review_bad_status = client.patch(
            "/checkin/TCK-1042/review",
            json={"status": "invalid_status"},
        )
        assert review_bad_status.status_code == 400
        print("PATCH invalid status (400):", review_bad_status.status_code, review_bad_status.json())

        review_missing = client.patch(
            "/checkin/TCK-9999/review",
            json={"status": "flagged", "reviewer_note": "Missing record"},
        )
        assert review_missing.status_code == 404
        print("PATCH missing ticket (404):", review_missing.status_code, review_missing.json())

        # 10. Browser Check-In Page (GET /checkin-page)
        page_token = make_token("TCK-1048")
        page_res = client.get("/checkin-page", params={"token": page_token})
        assert page_res.status_code == 200
        assert "text/html" in page_res.headers.get("content-type", "")
        assert "Verify My Location" in page_res.text
        print("GET /checkin-page (HTML):", page_res.status_code, f"{len(page_res.text)} bytes")

        print("\nAll checks passed!")
        print(f"\nTry opening in your browser:\n{BASE_URL}/checkin-page?token={page_token}")


if __name__ == "__main__":
    main()