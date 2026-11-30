#!/usr/bin/env python3
"""Build ios/WhoCalled/Resources/warmup_ios.json from the PRODUCTION API.

API-driven alternative to `dbforge snapshot` for CI: it goes through the same
gate as the apps (GET /lists/access → short-lived token → paginated GET /lists),
so nothing is stored in the repo or in a public release — the file only exists
on the runner, then inside the signed IPA.

Output = ScoredNumbersFile {serverTime, numbers[]} sorted by numeric phone
(CallKit requirement). Only counts are printed, never the data.

Usage: fetch_warmup.py [--country 33] [--out PATH] [--min-count 1000]
Stdlib only.
"""
import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

API = "https://api.who-called.com/api/v1/lists"
UA = "who-called-ci-warmup/1"


def get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise
            if attempt == 3:
                raise
        except urllib.error.URLError:
            if attempt == 3:
                raise
        time.sleep(2 ** attempt * 3)


def token() -> str:
    return get_json(f"{API}/access")["token"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--country", default="33")
    ap.add_argument("--out", default="WhoCalled/Resources/warmup_ios.json")
    ap.add_argument("--limit", type=int, default=50000)
    ap.add_argument("--min-count", type=int, default=1000)
    a = ap.parse_args()

    merged: dict[str, dict] = {}
    server_time = None
    cursor = None
    tok = token()
    pages = 0
    while True:
        q = {"limit": str(a.limit), "country": a.country, "token": tok}
        if cursor:
            q["since"] = cursor
        url = f"{API}?{urllib.parse.urlencode(q)}"
        try:
            page = get_json(url)
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            tok = token()  # token TTL can expire during a long pagination
            q["token"] = tok
            page = get_json(f"{API}?{urllib.parse.urlencode(q)}")
        pages += 1
        # The baseline the app will sync deltas from = the START of the snapshot
        # (overlap with later deltas is harmless: they are upserts by phone).
        server_time = server_time or page["serverTime"]
        for n in page["numbers"]:
            merged[n["phone"]] = {
                "phone": n["phone"],
                "status": n["status"],
                "spamScore": int(n["spamScore"]),
                "category": n["category"],
                "source": "community",
            }
        nxt = page.get("next")
        print(f"[warmup] page {pages}: +{len(page['numbers'])} (total {len(merged)})", file=sys.stderr)
        if not nxt:
            break
        # `since` is exclusive (updatedAt > since): step back 1 ms so rows sharing
        # the boundary timestamp are not skipped (duplicates merge by phone).
        t = datetime.fromisoformat(nxt.replace("Z", "+00:00")) - timedelta(milliseconds=1)
        new_cursor = t.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        if new_cursor == cursor:
            print("[warmup] pagination made no progress — aborting", file=sys.stderr)
            return 1
        cursor = new_cursor
        if pages > 500:
            print("[warmup] too many pages — aborting", file=sys.stderr)
            return 1

    numbers = sorted(merged.values(), key=lambda n: int(n["phone"]))
    if len(numbers) < a.min_count:
        print(f"[warmup] only {len(numbers)} numbers (< {a.min_count}) — refusing to ship", file=sys.stderr)
        return 1
    with open(a.out, "w") as f:
        json.dump({"serverTime": server_time, "numbers": numbers}, f, separators=(",", ":"))
    blocks = sum(1 for n in numbers if n["status"] == "block")
    print(f"[warmup] wrote {a.out}: {len(numbers)} numbers ({blocks} block), {pages} page(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
