#!/usr/bin/env python3
"""Pull your Dexcom CGM data (Dexcom API v3) to local JSON/CSV files.

Standard library only. Run it on your own computer, because the login step
opens a browser and receives the OAuth redirect on localhost.

Commands:
    python dexcom_pull.py login                    # one-time browser sign-in
    python dexcom_pull.py range                    # show which dates have data
    python dexcom_pull.py pull --days 14           # last 14 days
    python dexcom_pull.py pull --start 2026-11-01 --end 2026-11-27

Configuration (environment variables):
    DEXCOM_CLIENT_ID       required, from your app at developer.dexcom.com
    DEXCOM_CLIENT_SECRET   required
    DEXCOM_REDIRECT_URI    default http://localhost:8765/callback
                           (must exactly match a redirect URI registered on the app)
    DEXCOM_ENV             "sandbox" (default) or "production"
    DEXCOM_BASE_URL        optional override of the API base URL
    DEXCOM_TOKEN_FILE      default ~/.dexcom_tokens.json
"""

import argparse
import csv
import http.server
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_URLS = {
    "sandbox": "https://sandbox-api.dexcom.com",
    "production": "https://api.dexcom.com",
}
DEFAULT_REDIRECT = "http://localhost:8765/callback"
TIME_FMT = "%Y-%m-%dT%H:%M:%S"  # Dexcom expects no UTC offset in query dates

# Record endpoints that take startDate/endDate. The window size per request is
# kept conservative; Dexcom caps how much one request may span.
RECORD_ENDPOINTS = ["egvs", "events", "alerts", "calibrations"]
DEFAULT_WINDOW_DAYS = 30

EGV_CSV_FIELDS = [
    "systemTime", "displayTime", "value", "status", "trend", "trendRate",
    "unit", "rateUnit", "displayDevice", "displayApp",
    "transmitterGeneration", "recordId",
]
EVENT_CSV_FIELDS = [
    "systemTime", "displayTime", "eventType", "eventSubType", "value", "unit",
    "eventStatus", "displayDevice", "recordId",
]


# ---------------------------------------------------------------- config ----

def config():
    env = os.environ.get("DEXCOM_ENV", "sandbox").lower()
    if env not in BASE_URLS and "DEXCOM_BASE_URL" not in os.environ:
        sys.exit(f"DEXCOM_ENV must be 'sandbox' or 'production', got {env!r}")
    cfg = {
        "client_id": os.environ.get("DEXCOM_CLIENT_ID"),
        "client_secret": os.environ.get("DEXCOM_CLIENT_SECRET"),
        "redirect_uri": os.environ.get("DEXCOM_REDIRECT_URI", DEFAULT_REDIRECT),
        "base_url": os.environ.get("DEXCOM_BASE_URL", BASE_URLS.get(env, "")).rstrip("/"),
        "token_file": Path(os.environ.get(
            "DEXCOM_TOKEN_FILE", Path.home() / ".dexcom_tokens.json")).expanduser(),
    }
    missing = [k for k in ("client_id", "client_secret") if not cfg[k]]
    if missing:
        sys.exit("Missing environment variables: " +
                 ", ".join("DEXCOM_" + k.upper() for k in missing))
    return cfg


# ---------------------------------------------------------------- tokens ----

def save_tokens(cfg, data):
    data = dict(data)
    data["obtained_at"] = int(time.time())
    path = cfg["token_file"]
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create with owner-only permissions; these tokens read your health data.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_tokens(cfg):
    path = cfg["token_file"]
    if not path.exists():
        sys.exit(f"No tokens at {path}. Run: python dexcom_pull.py login")
    return json.loads(path.read_text())


def token_request(cfg, fields):
    body = urllib.parse.urlencode({
        **fields,
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
    }).encode()
    req = urllib.request.Request(
        cfg["base_url"] + "/v3/oauth2/token", data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        sys.exit(f"Token request failed: HTTP {e.code}: {detail}")


def refresh(cfg, tokens):
    new = token_request(cfg, {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "redirect_uri": cfg["redirect_uri"],
    })
    # Dexcom issues a new refresh token every time; the old one stops working.
    save_tokens(cfg, new)
    return load_tokens(cfg)


def valid_tokens(cfg):
    tokens = load_tokens(cfg)
    expires_at = tokens.get("obtained_at", 0) + int(tokens.get("expires_in", 0))
    if time.time() > expires_at - 120:  # refresh 2 minutes early
        tokens = refresh(cfg, tokens)
    return tokens


# ----------------------------------------------------------------- login ----

def cmd_login(cfg, _args):
    redirect = urllib.parse.urlparse(cfg["redirect_uri"])
    if redirect.hostname not in ("localhost", "127.0.0.1"):
        sys.exit("DEXCOM_REDIRECT_URI must point at localhost for this script "
                 f"to receive the code (got {cfg['redirect_uri']}).")
    port = redirect.port or 80
    state = secrets.token_urlsafe(24)
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            if url.path != (redirect.path or "/"):
                self.send_response(404)
                self.end_headers()
                return
            q = urllib.parse.parse_qs(url.query)
            result["code"] = q.get("code", [None])[0]
            result["state"] = q.get("state", [None])[0]
            result["error"] = q.get("error", [None])[0]
            ok = result["code"] and result["state"] == state
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = ("Dexcom sign-in complete. You can close this tab."
                   if ok else "Sign-in failed. Check the terminal.")
            self.wfile.write(f"<p>{msg}</p>".encode())

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer((redirect.hostname, port), Handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()

    login_url = cfg["base_url"] + "/v3/oauth2/login?" + urllib.parse.urlencode({
        "client_id": cfg["client_id"],
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "scope": "offline_access",
        "state": state,
    })
    print("Opening your browser to sign in to Dexcom. If it doesn't open, visit:")
    print(login_url)
    webbrowser.open(login_url)

    thread.join(timeout=300)
    server.server_close()
    if not result:
        sys.exit("Timed out after 5 minutes waiting for the Dexcom redirect.")
    if result.get("error"):
        sys.exit(f"Dexcom returned an error: {result['error']}")
    if result.get("state") != state:
        sys.exit("State mismatch on the redirect; aborting (possible CSRF).")
    if not result.get("code"):
        sys.exit("No authorization code in the redirect.")

    tokens = token_request(cfg, {
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": cfg["redirect_uri"],
    })
    save_tokens(cfg, tokens)
    print(f"Signed in. Tokens saved to {cfg['token_file']} (owner-only permissions).")


# ------------------------------------------------------------------- API ----

def api_get(cfg, path, params=None, _retried=False):
    tokens = valid_tokens(cfg)
    url = cfg["base_url"] + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + tokens["access_token"],
        "Accept": "application/json",
    })
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 401 and not _retried:
                refresh(cfg, load_tokens(cfg))
                return api_get(cfg, path, params, _retried=True)
            if e.code == 429 or 500 <= e.code < 600:
                wait = int(e.headers.get("Retry-After") or 2 ** (attempt + 1))
                print(f"  HTTP {e.code}; retrying in {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            detail = e.read().decode(errors="replace")[:500]
            sys.exit(f"GET {path} failed: HTTP {e.code}: {detail}")
        except urllib.error.URLError as e:
            wait = 2 ** (attempt + 1)
            print(f"  Network error ({e.reason}); retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    sys.exit(f"GET {path} failed after retries.")


def windows(start, end, days):
    cur = start
    step = timedelta(days=days)
    while cur < end:
        nxt = min(cur + step, end)
        yield cur, nxt
        cur = nxt


def fetch_records(cfg, endpoint, start, end, window_days):
    records, seen = [], set()
    for a, b in windows(start, end, window_days):
        data = api_get(cfg, f"/v3/users/self/{endpoint}", {
            "startDate": a.strftime(TIME_FMT),
            "endDate": b.strftime(TIME_FMT),
        })
        for r in data.get("records", []):
            rid = r.get("recordId")
            if rid and rid in seen:
                continue
            seen.add(rid)
            records.append(r)
    records.sort(key=lambda r: r.get("systemTime") or "")
    return records


def write_csv(path, rows, fields):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def parse_date(s):
    for fmt in (TIME_FMT, "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"Use YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS, got {s!r}")


def cmd_range(cfg, _args):
    print(json.dumps(api_get(cfg, "/v3/users/self/dataRange"), indent=2))


def cmd_pull(cfg, args):
    # Query dates are UTC (they're compared against systemTime).
    end = args.end or datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    start = args.start or end - timedelta(days=args.days)
    if start >= end:
        sys.exit("--start must be before --end")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tag = f"{start:%Y%m%d}_{end:%Y%m%d}"

    print(f"Pulling {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC "
          f"from {cfg['base_url']}")
    for ep in args.endpoints:
        recs = fetch_records(cfg, ep, start, end, args.window_days)
        (out / f"{ep}_{tag}.json").write_text(json.dumps(recs, indent=2))
        if ep == "egvs":
            write_csv(out / f"egvs_{tag}.csv", recs, EGV_CSV_FIELDS)
        elif ep == "events":
            write_csv(out / f"events_{tag}.csv", recs, EVENT_CSV_FIELDS)
        print(f"  {ep}: {len(recs)} records")

    if "devices" in args.endpoints_extra:
        devs = api_get(cfg, "/v3/users/self/devices")
        (out / "devices.json").write_text(json.dumps(devs, indent=2))
        print(f"  devices: {len(devs.get('records', []))} records")

    egv_csv = out / f"egvs_{tag}.csv"
    if egv_csv.exists():
        print(f"\nDone. Share {egv_csv} with Claude to analyze your glucose data.")


def main():
    p = argparse.ArgumentParser(description="Pull Dexcom CGM data (API v3).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="sign in via browser and save tokens")
    sub.add_parser("range", help="show the earliest/latest available data")
    pp = sub.add_parser("pull", help="download records to JSON/CSV")
    pp.add_argument("--start", type=parse_date, help="UTC start (inclusive)")
    pp.add_argument("--end", type=parse_date, help="UTC end (exclusive); default now")
    pp.add_argument("--days", type=int, default=14,
                    help="days back from --end when --start is omitted (default 14)")
    pp.add_argument("--endpoints", nargs="+", default=["egvs", "events"],
                    choices=RECORD_ENDPOINTS, help="record types (default: egvs events)")
    pp.add_argument("--devices", dest="endpoints_extra", action="append_const",
                    const="devices", default=[], help="also save device settings")
    pp.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS,
                    help="max days per request (default 30)")
    pp.add_argument("--out", default="dexcom_data", help="output folder")
    args = p.parse_args()

    cfg = config()
    {"login": cmd_login, "range": cmd_range, "pull": cmd_pull}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
