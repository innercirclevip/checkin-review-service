"""
Run IP or GPS coordinate lookups from the terminal.
Usage:
    python trace_location.py --ip 102.90.82.253
    python trace_location.py --lat 9.0765 --lon 7.3986
    python trace_location.py --ticket TCK-1048 --base-url https://checkin-review-service.onrender.com
"""

import argparse
import json
import urllib.parse
import urllib.request


def fetch_json(url: str, headers: dict[str, str] | None = None) -> dict:
    """Fetch JSON from an HTTP endpoint with a short timeout."""
    req_headers = {"User-Agent": "CheckInReviewService/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def trace_ip(ip: str) -> None:
    """Print IPinfo geolocation/ISP details for an IP address."""
    data = fetch_json(f"https://ipinfo.io/{urllib.parse.quote(ip)}/json")
    print("=== IP Lookup (ipinfo.io) ===")
    print(json.dumps(data, indent=2))
    if data.get("loc"):
        lat, lon = data["loc"].split(",", 1)
        print(f"Maps URL: https://www.google.com/maps?q={lat},{lon}")


def trace_coords(lat: float, lon: float) -> None:
    """Reverse-geocode GPS coordinates via Nominatim and print a Maps link."""
    url = (
        "https://nominatim.openstreetmap.org/reverse?format=jsonv2"
        f"&lat={urllib.parse.quote(str(lat))}&lon={urllib.parse.quote(str(lon))}"
    )
    data = fetch_json(url)
    print("=== Coordinate Lookup (Nominatim) ===")
    print(f"Coordinates : {lat}, {lon}")
    print(f"Address     : {data.get('display_name', 'Unknown')}")
    print(f"Maps URL    : https://www.google.com/maps?q={lat},{lon}")


def trace_ticket(base_url: str, ticket_id: str) -> None:
    """Fetch a stored ticket from the service and trace its IP and/or GPS coordinates."""
    url = f"{base_url.rstrip('/')}/checkin/{urllib.parse.quote(ticket_id)}"
    record = fetch_json(url)
    print("=== Ticket Record ===")
    print(json.dumps(record, indent=2))
    if record.get("ip_address"):
        print()
        trace_ip(record["ip_address"])
    if record.get("latitude") is not None and record.get("longitude") is not None:
        print()
        trace_coords(float(record["latitude"]), float(record["longitude"]))


def main() -> None:
    parser = argparse.ArgumentParser(description="Trace IP or GPS coordinates from terminal.")
    parser.add_argument("--ip", help="Public IPv4/IPv6 address to look up")
    parser.add_argument("--lat", type=float, help="Latitude")
    parser.add_argument("--lon", type=float, help="Longitude")
    parser.add_argument("--ticket", help="Ticket ID to fetch from the API and trace")
    parser.add_argument(
        "--base-url",
        default="https://checkin-review-service.onrender.com",
        help="Base URL of your Check-In Review Service",
    )
    args = parser.parse_args()

    try:
        if args.ticket:
            trace_ticket(args.base_url, args.ticket)
        elif args.ip:
            trace_ip(args.ip)
        elif args.lat is not None and args.lon is not None:
            trace_coords(args.lat, args.lon)
        else:
            parser.print_help()
    except Exception as exc:
        print(f"Lookup failed: {exc}")


if __name__ == "__main__":
    main()