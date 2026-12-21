#!/usr/bin/env python3
"""
Xanax-sent ticker for a Torn profile signature.

Every INTERVAL_MIN minutes it reads new 'Item send' log entries from the Torn API,
adds up the Xanax sent, and redraws xanax.png. A tiny web server serves that one
image at /xanax.png so you can embed it on your profile.

`python ticker.py --once` does a single update and exits, with no web server
(used by the GitHub Actions workflow in .github/workflows/ticker.yml).

Env vars:
  TORN_KEY       Full Access API key (required, the 'log' selection needs it)
  INTERVAL_MIN   minutes between updates (default 15)
  XANAX_OFFSET   added to the total, for sends older than your log history (default 0)
  DATA_DIR       where state.json and xanax.png live (default /data, mount a volume here)
  PORT           web server port (default 8000)
"""
import json
import os
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageDraw, ImageFilter, ImageFont

API = "https://api.torn.com"
KEY = os.environ.get("TORN_KEY", "")
INTERVAL = int(os.environ.get("INTERVAL_MIN", "15")) * 60
OFFSET = int(os.environ.get("XANAX_OFFSET", "0"))
DATA = os.environ.get("DATA_DIR", "/data")
PORT = int(os.environ.get("PORT", "8000"))

XANAX_ID = 206
PAGE_DELAY = 0.7  # keeps well under Torn's 100 calls/min
STATE_FILE = os.path.join(DATA, "state.json")
IMG_FILE = os.path.join(DATA, "xanax.png")
HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "template.png")
FONT = os.path.join(HERE, "LiberationSans-Bold.ttf")
FONT_SIZE = 35                    # matches the template's bottom line (480px wide)
TEXT_BOX = (258, 786, 756, 824)   # area of the template's bottom line, erased
TEXT_CENTRE_X, TEXT_BASELINE = 507, 816
PAPER = (252, 252, 252)           # background colour around that line
INK = (30, 29, 30)                # colour of the template's text


# ---------- Torn API ----------

def get(path, **params):
    params["key"] = KEY
    params["comment"] = "xanticker"
    url = f"{API}/{path}?{urllib.parse.urlencode(params)}"
    # Cloudflare in front of api.torn.com rejects Python's default "Python-urllib/x.y" agent.
    req = urllib.request.Request(url, headers={
        "User-Agent": "xanax-ticker/1.0 (personal Torn profile counter)",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read(300).decode("utf-8", "replace")  # Cloudflare puts its error code here
        raise RuntimeError(f"HTTP {e.code} from {API}/{path}: {detail}") from None
    if "error" in body:
        raise RuntimeError(f"Torn API error {body['error'].get('code')}: {body['error'].get('error')}")
    return body


def item_send_log_ids():
    types = get("torn/", selections="logtypes")["logtypes"]
    ids = sorted(int(k) for k, v in types.items() if "item send" in str(v).lower())
    if not ids:
        raise RuntimeError("No 'Item send' log types found in torn/logtypes")
    return ids


def fetch(log_id, from_ts):
    """Yield (entry_id, entry) for one log type, newest first, 100 per call."""
    to_ts = None
    while True:
        params = {"selections": "log", "log": log_id}
        if from_ts:
            params["from"] = from_ts
        if to_ts:
            params["to"] = to_ts
        page = get("user/", **params).get("log") or {}
        if not page:
            return
        yield from page.items()
        oldest = min(e["timestamp"] for e in page.values())
        if len(page) < 100 or (from_ts and oldest <= from_ts):
            return
        to_ts = oldest - 1
        time.sleep(PAGE_DELAY)


def xanax_qty(data):
    if "items" in data:
        return sum(int(i.get("qty", 1)) for i in data["items"] if int(i.get("id", 0)) == XANAX_ID)
    if int(data.get("item", 0)) == XANAX_ID:
        return int(data.get("quantity", 1))
    return 0


# ---------- state ----------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"total": 0, "last_ts": 0, "boundary_ids": [], "updated": 0}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def update(state):
    """Count Xanax in send logs newer than the last run. First run walks all history."""
    last_ts = state["last_ts"]
    boundary = set(state["boundary_ids"])
    added, newest, newest_ids = 0, last_ts, set(boundary)

    for log_id in item_send_log_ids():
        for entry_id, e in fetch(log_id, last_ts or None):
            ts = e["timestamp"]
            if ts < last_ts or (ts == last_ts and entry_id in boundary):
                continue
            qty = xanax_qty(e.get("data", {}))
            if qty:
                added += qty
                state["last_send_ts"] = max(state.get("last_send_ts", 0), ts)
            if ts > newest:
                newest, newest_ids = ts, {entry_id}
            elif ts == newest:
                newest_ids.add(entry_id)
        time.sleep(PAGE_DELAY)

    state["total"] += added
    state["last_ts"] = newest
    state["boundary_ids"] = sorted(newest_ids)
    state["updated"] = int(time.time())
    return added


# ---------- image ----------

def render(total, updated_ts=None, label=None):
    """Draw '<total> XANAX SENT' over the bottom line of template.png.
    updated_ts and label are no longer shown; kept so the callers don't change."""
    img = Image.open(TEMPLATE).convert("RGB")
    # Erase only the old text (dark pixels plus a small halo), filling each pixel with the
    # paper colour from its own column so the patch blends into the background.
    box = img.crop(TEXT_BOX)
    ink = box.convert("L").point(lambda v: 255 if v < 246 else 0).filter(ImageFilter.MaxFilter(7))
    px, mk = box.load(), ink.load()
    for x in range(box.width):
        paper = sorted(px[x, y] for y in range(box.height) if not mk[x, y])
        fill = paper[len(paper) // 2] if paper else PAPER
        for y in range(box.height):
            if mk[x, y]:
                px[x, y] = fill
    img.paste(box, TEXT_BOX[:2])

    text = f"{total:,} XANAX SENT"
    size = FONT_SIZE
    font = ImageFont.truetype(FONT, size)
    while font.getlength(text) > img.width - 40 and size > 12:  # shrink only if it won't fit
        size -= 1
        font = ImageFont.truetype(FONT, size)
    # Draw onto a mask and soften it slightly to match the template's scanned-print look.
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).text((TEXT_CENTRE_X, TEXT_BASELINE), text, font=font, fill=255, anchor="ms")
    img.paste(INK, mask=mask.filter(ImageFilter.GaussianBlur(0.8)))

    tmp = IMG_FILE + ".tmp.png"
    img.save(tmp)
    os.replace(tmp, IMG_FILE)


# ---------- web server ----------

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] != "/xanax.png" or not os.path.exists(IMG_FILE):
            self.send_error(404)
            return
        with open(IMG_FILE, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=300")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # keep container logs for the updater


def updater():
    while True:
        state = load_state()
        try:
            added = update(state)
            save_state(state)
            render(state["total"] + OFFSET, state["updated"])
            print(f"[{datetime.now():%H:%M}] +{added}, total {state['total'] + OFFSET:,}", flush=True)
        except Exception:
            print("update failed, keeping last image:", flush=True)
            traceback.print_exc()
        time.sleep(INTERVAL)


def run_once():
    """One update, then exit (for GitHub Actions). The image only shows the total and the
    time of the last Xanax send, so its bytes stay identical when nothing changed and the
    workflow can skip the commit."""
    state = load_state()
    added = update(state)
    save_state(state)
    render(state["total"] + OFFSET, state.get("last_send_ts") or state["updated"], "LAST SENT")
    print(f"+{added}, total {state['total'] + OFFSET:,}", flush=True)


if __name__ == "__main__":
    if not KEY:
        raise SystemExit("Set TORN_KEY to a Full Access API key.")
    os.makedirs(DATA, exist_ok=True)
    if "--once" in sys.argv:
        run_once()
        raise SystemExit(0)
    threading.Thread(target=updater, daemon=True).start()
    print(f"serving /xanax.png on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
