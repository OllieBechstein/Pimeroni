import asyncio
import json
import os
import signal
import socket
import subprocess
import tempfile
import threading
import time
import random

import requests
from PIL import Image, ImageFont, ImageDraw, ImageOps
from font_fredoka_one import FredokaOne
from inky.auto import auto
import RPi.GPIO as GPIO
from flask import Flask, request, render_template_string, send_file
from werkzeug.utils import secure_filename

# ---------------------------------------------------------------------------
# Button pins (BCM numbering — Inky Impression physical layout)
# ---------------------------------------------------------------------------
BUTTON_A = 5   # fetch new artwork
BUTTON_B = 6   # Blink camera thumbnail
BUTTON_C = 16  # OpenTTD
BUTTON_D = 24  # safe shutdown

# ---------------------------------------------------------------------------
# OpenTTD
# ---------------------------------------------------------------------------
OPENTTD_SCREENSHOT  = "/tmp/openttd_latest.png"
OPENTTD_GIANT       = "/tmp/openttd_giant.png"
OPENTTD_CROP        = os.path.expanduser("~/openttd_crop.json")

# ---------------------------------------------------------------------------
# Blink camera
# ---------------------------------------------------------------------------
BLINK_CREDS_FILE  = os.path.expanduser("~/blink_creds.json")
BLINK_CAMERA_NAME = "Indoor Camera"

# ---------------------------------------------------------------------------
# Upload storage
# ---------------------------------------------------------------------------
UPLOAD_FOLDER = os.path.expanduser("~/uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "bmp", "gif", "webp"}

_latest_image_lock = threading.Lock()
_latest_image_path = None   # set by Flask upload handler, read by Button B


def _set_latest(path):
    global _latest_image_path
    with _latest_image_lock:
        _latest_image_path = path


def _get_latest():
    with _latest_image_lock:
        return _latest_image_path


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------
inky_display = auto()
_display_lock = threading.Lock()

# Fetch the Met Museum object list once at startup (keeps Button A fast)
print("Fetching artwork catalogue from the Met Museum API…")
_met_response = requests.get(
    "https://collectionapi.metmuseum.org/public/collection/v1/search"
    "?hasImages=true&isPublicDomain=true&q=painting&departmentId=11",
    timeout=15,
)
objectIDs = _met_response.json()["objectIDs"]
print(f"Catalogue ready — {len(objectIDs)} paintings available.")

# ---------------------------------------------------------------------------
# Artwork preloading
# ---------------------------------------------------------------------------
_preload_lock = threading.Lock()
_preloaded = None   # holds (img, title, artist, medium, year) when ready


def _fetch_artwork():
    """Fetch one valid landscape artwork from the Met. Returns (img, metadata)."""
    photo_url = ""
    artwork = None
    tmp = None

    while not photo_url:
        objectID = random.choice(objectIDs)
        response = requests.get(
            "https://collectionapi.metmuseum.org/public/collection/v1/objects/"
            + str(objectID),
            timeout=10,
        )
        artwork = response.json()
        photo_url = artwork.get("primaryImage", "")
        if photo_url:
            check = requests.get(photo_url, stream=True, timeout=15)
            tmp = Image.open(check.raw)
            if tmp.width < tmp.height:
                photo_url = ""

    img = ImageOps.fit(tmp, inky_display.resolution)
    return img, artwork["title"], artwork["artistDisplayName"], artwork["medium"], artwork["objectDate"]


def _preload_next():
    """Fetch the next artwork in a background thread and store it."""
    global _preloaded
    print("Preloading next artwork…")
    try:
        result = _fetch_artwork()
        with _preload_lock:
            _preloaded = result
        print("Preload ready.")
    except Exception as e:
        print(f"Preload failed: {e}")


def _start_preload():
    t = threading.Thread(target=_preload_next, daemon=True)
    t.start()


def show_random_artwork():
    """Display the preloaded artwork (or fetch one if not ready), then preload the next."""
    global _preloaded

    with _preload_lock:
        cached = _preloaded
        _preloaded = None

    if cached:
        print("Using preloaded artwork.")
        img, title, artist, medium, year = cached
    else:
        print("No preload available — fetching now…")
        img, title, artist, medium, year = _fetch_artwork()

    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(FredokaOne, 22)

    def outlined_text(pos, text):
        x, y = pos
        for dx, dy in [(-1, -1), (1, -1), (-1, 1), (1, 1)]:
            draw.text((x + dx, y + dy), text, (255, 255, 255), font)
        draw.text(pos, text, (0, 0, 0), font)

    outlined_text((5, inky_display.height - 72), title)
    outlined_text((5, inky_display.height - 48), artist)
    outlined_text((5, inky_display.height - 24), f"{medium}, {year}")

    with _display_lock:
        inky_display.set_image(img)
        inky_display.show()
    print(f"{title} | {artist} | {medium}, {year}")

    # Preload the next one while the display refreshes
    _start_preload()


def _display_image_file(path):
    """Fit and display any image file on the e-ink screen."""
    with _display_lock:
        img = Image.open(path).convert("RGB")
        img = ImageOps.fit(img, inky_display.resolution)
        inky_display.set_image(img)
        inky_display.show()


_blink_active  = False   # True while camera view is on screen
_blink_last_url = None   # thumbnail URL from last fetch; None = unknown

BLINK_POLL_INTERVAL = 120   # seconds between polls


async def _fetch_blink_thumbnail():
    """Async: authenticate with Blink, refresh, return (tmp_path, thumbnail_url).
    Returns (None, None) on error or if the thumbnail URL hasn't changed."""
    from aiohttp import ClientSession
    from blinkpy.blinkpy import Blink
    from blinkpy.auth import Auth

    if not os.path.exists(BLINK_CREDS_FILE):
        print("No Blink credentials — run setup_blink.py first.")
        return None, None

    with open(BLINK_CREDS_FILE) as f:
        creds = json.load(f)

    async with ClientSession() as session:
        blink = Blink(session=session)
        blink.auth = Auth(creds, no_prompt=True)
        await blink.start()
        await blink.refresh()

        camera = blink.cameras.get(BLINK_CAMERA_NAME)
        if not camera:
            print(f"Camera '{BLINK_CAMERA_NAME}' not found. Available: {list(blink.cameras.keys())}")
            return None, None

        url = camera.attributes.get("thumbnail", "")
        if url and url == _blink_last_url:
            print("Blink thumbnail unchanged, skipping update.")
            return None, url   # no new image, but url is known

        tmp = tempfile.mktemp(suffix=".jpg")
        await camera.image_to_file(tmp)
        return tmp, url


def _blink_fetch_and_display():
    """Fetch thumbnail and display if it's new. Updates _blink_last_url."""
    global _blink_last_url
    try:
        tmp, url = asyncio.run(_fetch_blink_thumbnail())
        if url:
            _blink_last_url = url
        if tmp and os.path.exists(tmp):
            _display_image_file(tmp)
            os.unlink(tmp)
            print("Blink thumbnail displayed.")
    except Exception as e:
        print(f"Blink error: {e}")


def _blink_poll_loop():
    """Poll Blink every 2 minutes while the camera view is active."""
    while _blink_active:
        time.sleep(BLINK_POLL_INTERVAL)
        if _blink_active:
            print("Polling Blink for new thumbnail…")
            _blink_fetch_and_display()


def show_blink_camera():
    """Show the Blink camera immediately, then start background polling."""
    global _blink_active, _blink_last_url
    _blink_active   = True
    _blink_last_url = None   # force a fresh fetch on first press
    print(f"Fetching Blink thumbnail for '{BLINK_CAMERA_NAME}'…")
    _blink_fetch_and_display()
    threading.Thread(target=_blink_poll_loop, name="blink-poll", daemon=True).start()


def stop_blink_poll():
    """Stop background Blink polling (called when switching to another mode)."""
    global _blink_active
    _blink_active = False


# ---------------------------------------------------------------------------
# OpenTTD screenshot watcher (openttd-display.service runs independently)
# ---------------------------------------------------------------------------
def _openttd_watch_loop():
    """Always-running loop: display the OpenTTD screenshot whenever it's updated."""
    last_mtime = None
    while True:
        try:
            mtime = os.path.getmtime(OPENTTD_SCREENSHOT)
            if mtime != last_mtime:
                last_mtime = mtime
                print("New OpenTTD screenshot — displaying…")
                _display_image_file(OPENTTD_SCREENSHOT)
        except FileNotFoundError:
            pass
        time.sleep(5)


# ---------------------------------------------------------------------------
# GPIO button callbacks  (called from a GPIO background thread)
# ---------------------------------------------------------------------------
def _on_button_a(pin):
    stop_blink_poll()
    print("Button A pressed — fetching artwork…")
    show_random_artwork()


def _on_button_b(pin):
    print("Button B pressed — showing Blink camera…")
    show_blink_camera()


def _on_button_c(pin):
    stop_blink_poll()
    print("Button C pressed — showing OpenTTD map…")
    if os.path.exists(OPENTTD_SCREENSHOT):
        threading.Thread(target=_display_image_file, args=(OPENTTD_SCREENSHOT,), daemon=True).start()


def _on_button_d(pin):
    stop_blink_poll()
    print("Button D pressed — shutting down…")
    img = Image.new("RGB", inky_display.resolution, (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(FredokaOne, 48)
    draw.text((20, 160), "Shutting down…", (0, 0, 0), font=font)
    with _display_lock:
        inky_display.set_image(img)
        inky_display.show()
    subprocess.run(["sudo", "shutdown", "now"])


# ---------------------------------------------------------------------------
# Flask web server (runs in a daemon thread)
# ---------------------------------------------------------------------------
_UPLOAD_PAGE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Pi Display — Upload Image</title>
  <style>
    body { font-family: sans-serif; max-width: 480px; margin: 60px auto; padding: 0 16px; }
    h1   { font-size: 1.4rem; margin-bottom: 0.25rem; }
    p    { color: #555; margin-top: 0; }
    input[type=file] { display: block; margin: 16px 0; }
button {
      background: #222; color: #fff; border: none;
      padding: 10px 24px; border-radius: 6px; cursor: pointer; font-size: 1rem;
    }
    button:hover { background: #444; }
    .note { margin-top: 24px; font-size: 0.85rem; color: #888; }
    {% if message %}
    .msg { padding: 10px 14px; border-radius: 6px; margin-bottom: 16px;
           background: {{ '#d4edda' if success else '#f8d7da' }};
           color:      {{ '#155724' if success else '#721c24' }}; }
    {% endif %}
  </style>
</head>
<body>
  <h1>Pi Display</h1>
  <p>Upload an image to display on the e-ink screen.<br>
     Press <strong>Button B</strong> on the device to show it.</p>

  {% if message %}
  <div class="msg">{{ message }}</div>
  {% endif %}

  <form method="post" action="/upload" enctype="multipart/form-data">
    <input type="file" name="image" accept="image/*">
    <button type="submit">Upload</button>
  </form>

  {% if current %}
  <p class="note">Current image: <code>{{ current }}</code></p>
  {% endif %}

  <hr style="margin: 24px 0; border-color: #ddd;">
  <p><a href="/openttd">🎮 OpenTTD — select map view</a></p>

</body>
</html>
"""

flask_app = Flask(__name__)
flask_app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024  # 64 MB limit


def _allowed(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


@flask_app.route("/", methods=["GET"])
def index():
    current = os.path.basename(_get_latest() or "")
    return render_template_string(
        _UPLOAD_PAGE, message=None, success=False, current=current
    )


@flask_app.errorhandler(413)
def too_large(e):
    return render_template_string(
        _UPLOAD_PAGE,
        message="File too large — maximum size is 64 MB.",
        success=False,
        current=os.path.basename(_get_latest() or ""),
    ), 413


@flask_app.route("/upload", methods=["POST"])
def upload():
    f = request.files.get("image")
    if not f or f.filename == "":
        return render_template_string(
            _UPLOAD_PAGE, message="No file selected.", success=False,
            current=os.path.basename(_get_latest() or "")
        )
    if not _allowed(f.filename):
        return render_template_string(
            _UPLOAD_PAGE,
            message=f"File type not allowed. Supported: {', '.join(ALLOWED_EXTENSIONS)}",
            success=False,
            current=os.path.basename(_get_latest() or "")
        )

    # Keep only the latest upload — clear folder before saving
    for old in os.listdir(UPLOAD_FOLDER):
        try:
            os.remove(os.path.join(UPLOAD_FOLDER, old))
        except Exception:
            pass

    filename = secure_filename(f.filename)
    save_path = os.path.join(UPLOAD_FOLDER, filename)
    f.save(save_path)
    _set_latest(save_path)
    print(f"Image uploaded and displaying: {save_path}")

    # Display immediately in a background thread so the HTTP response isn't delayed
    threading.Thread(target=_display_image_file, args=(save_path,), daemon=True).start()

    return render_template_string(
        _UPLOAD_PAGE,
        message=f"'{filename}' uploaded and displaying now.",
        success=True,
        current=filename,
    )


_OPENTTD_PAGE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Pi Display — OpenTTD View</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { background: #111; color: #fff; font-family: sans-serif; display: flex;
           flex-direction: column; align-items: center; gap: 12px; padding: 16px; }
    h1 { font-size: 1.2rem; }
    p  { font-size: 0.85rem; color: #aaa; }
    #wrap { position: relative; display: inline-block; cursor: crosshair;
            max-width: 100%; border: 2px solid #333; }
    #map  { display: block; max-width: 100%; user-select: none; }
    #box  { position: absolute; border: 3px solid #ff0; cursor: move; }
    #handle { position: absolute; right: -12px; bottom: -12px;
              width: 24px; height: 24px; background: #ff0;
              cursor: nwse-resize; pointer-events: all; border-radius: 4px; }
    button { padding: 10px 28px; background: #ff0; border: none;
             border-radius: 6px; font-size: 1rem; cursor: pointer; }
    button:hover { background: #ffe44d; }
    .msg { padding: 8px 14px; border-radius: 6px; background: #d4edda; color: #155724; }
    {% if not has_map %}
    .warn { padding: 8px 14px; border-radius: 6px; background: #f8d7da; color: #721c24; }
    {% endif %}
  </style>
</head>
<body>
  <h1>OpenTTD — Select map view</h1>
  <p>Drag the yellow box to choose which part of the map shows on the Inky screen.<br>
     Drag the corner handle to resize (aspect ratio is locked to 800×480).</p>
  {% if message %}<div class="msg">{{ message }}</div>{% endif %}
  {% if not has_map %}
  <div class="warn">No giant screenshot yet — press Button C to run a cycle first.</div>
  {% else %}
  <div id="wrap"><img id="map" src="/openttd/map" draggable="false">
    <div id="box"><div id="handle"></div></div></div>
  <button id="save">Save this view</button>
  {% endif %}
  <script>
  (function () {
    const ASPECT = 800 / 480;
    const img    = document.getElementById('map');
    const box    = document.getElementById('box');
    const handle = document.getElementById('handle');
    let b = { x: 0, y: 0, w: 200, h: 200 / ASPECT };
    let drag = null;

    function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

    function render() {
      box.style.left   = b.x + 'px';
      box.style.top    = b.y + 'px';
      box.style.width  = b.w + 'px';
      box.style.height = b.h + 'px';
    }

    function toOrig(px, axis) {
      return Math.round(axis === 'x'
        ? px * img.naturalWidth  / img.clientWidth
        : px * img.naturalHeight / img.clientHeight);
    }

    function init(saved) {
      const iw = img.clientWidth, ih = img.clientHeight;
      if (saved && saved.w) {
        b.x = clamp(saved.x * iw / img.naturalWidth,  0, iw);
        b.y = clamp(saved.y * ih / img.naturalHeight, 0, ih);
        b.w = clamp(saved.w * iw / img.naturalWidth,  40, iw - b.x);
        b.h = b.w / ASPECT;
      } else {
        b.w = iw * 0.4;
        b.h = b.w / ASPECT;
        b.x = (iw - b.w) / 2;
        b.y = (ih - b.h) / 2;
      }
      render();
    }

    function getXY(e) {
      const src = e.touches ? e.touches[0] : e;
      return { x: src.clientX, y: src.clientY };
    }

    function onDragStart(type, e) {
      const p = getXY(e);
      drag = { type, sx: p.x, sy: p.y, sb: { ...b } };
      e.stopPropagation(); e.preventDefault();
    }
    function onDragMove(e) {
      if (!drag) return;
      e.preventDefault();
      const p = getXY(e);
      const iw = img.clientWidth, ih = img.clientHeight;
      if (drag.type === 'move') {
        b.x = clamp(drag.sb.x + p.x - drag.sx, 0, iw - b.w);
        b.y = clamp(drag.sb.y + p.y - drag.sy, 0, ih - b.h);
      } else {
        b.w = clamp(drag.sb.w + p.x - drag.sx, 40, iw - b.x);
        b.h = b.w / ASPECT;
      }
      render();
    }
    function onDragEnd() { drag = null; }

    handle.addEventListener('mousedown',  e => onDragStart('resize', e));
    handle.addEventListener('touchstart', e => onDragStart('resize', e), { passive: false });
    box.addEventListener('mousedown',     e => onDragStart('move', e));
    box.addEventListener('touchstart',    e => onDragStart('move', e), { passive: false });
    window.addEventListener('mousemove',  onDragMove);
    window.addEventListener('touchmove',  onDragMove, { passive: false });
    window.addEventListener('mouseup',    onDragEnd);
    window.addEventListener('touchend',   onDragEnd);

    document.getElementById('save').addEventListener('click', () => {
      fetch('/openttd/crop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ x: toOrig(b.x,'x'), y: toOrig(b.y,'y'),
                               w: toOrig(b.w,'x'), h: toOrig(b.h,'y') })
      }).then(r => r.json()).then(d => {
        location.href = '/openttd?saved=1';
      });
    });

    if (img.complete && img.naturalWidth) {
      fetch('/openttd/crop').then(r => r.json()).then(s => init(s));
    } else {
      img.onload = () => fetch('/openttd/crop').then(r => r.json()).then(s => init(s));
    }
  })();
  </script>
</body>
</html>
"""


@flask_app.route("/openttd")
def openttd_ui():
    has_map = os.path.exists(OPENTTD_GIANT)
    message = "View saved!" if request.args.get("saved") else None
    return render_template_string(_OPENTTD_PAGE, has_map=has_map, message=message)


@flask_app.route("/openttd/map")
def openttd_map():
    if not os.path.exists(OPENTTD_GIANT):
        return "No map yet", 404
    return send_file(OPENTTD_GIANT, mimetype="image/png")


@flask_app.route("/openttd/crop", methods=["GET", "POST"])
def openttd_crop():
    if request.method == "POST":
        data = request.get_json()
        with open(OPENTTD_CROP, "w") as f:
            json.dump(data, f)
        # Re-crop and display immediately
        threading.Thread(target=_apply_openttd_crop, daemon=True).start()
        return json.dumps({"ok": True})
    try:
        with open(OPENTTD_CROP) as f:
            return f.read(), 200, {"Content-Type": "application/json"}
    except FileNotFoundError:
        return "{}", 200, {"Content-Type": "application/json"}


def _apply_openttd_crop():
    if not os.path.exists(OPENTTD_GIANT):
        return
    try:
        Image.MAX_IMAGE_PIXELS = None
        giant = Image.open(OPENTTD_GIANT).convert("RGB")
        gw, gh = giant.size
        with open(OPENTTD_CROP) as f:
            c = json.load(f)
        x = max(0, min(int(c["x"]), gw - 1))
        y = max(0, min(int(c["y"]), gh - 1))
        w = min(int(c["w"]), gw - x)
        h = min(int(c["h"]), gh - y)
        img = giant.crop((x, y, x + w, y + h)).resize((800, 480), Image.LANCZOS)

        tmp = OPENTTD_SCREENSHOT + ".tmp"
        img.save(tmp, format="PNG")
        os.replace(tmp, OPENTTD_SCREENSHOT)
        _display_image_file(OPENTTD_SCREENSHOT)
    except Exception as e:
        print(f"Crop apply failed: {e}")


def _run_flask():
    # Use threaded=False so Flask doesn't spawn extra threads; werkzeug's
    # dev server is fine for single-user local access.
    flask_app.run(host="0.0.0.0", port=5000, threaded=True, use_reloader=False)


def show_ip():
    """Display the Pi's IP address on the e-ink screen at startup."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        ip = "No network"

    img = Image.new("RGB", inky_display.resolution, (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font_large = ImageFont.truetype(FredokaOne, 48)
    font_small = ImageFont.truetype(FredokaOne, 28)

    draw.text((20, 80),  "Pi Display ready.",      (0, 0, 0), font=font_small)
    draw.text((20, 140), f"{ip}:5000",             (0, 0, 0), font=font_large)
    draw.text((20, 210), "photo.local:5000",       (80, 80, 80), font=font_small)
    draw.text((20, 300), "A  — new artwork",    (0, 0, 0), font=font_small)
    draw.text((20, 340), "B  — Blink camera",  (0, 0, 0), font=font_small)
    draw.text((20, 380), "C  — OpenTTD",        (0, 0, 0), font=font_small)
    draw.text((20, 420), "D  — shutdown",      (0, 0, 0), font=font_small)

    with _display_lock:
        inky_display.set_image(img)
        inky_display.show()
    print(f"IP: {ip}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    # GPIO setup
    GPIO.setmode(GPIO.BCM)
    for pin in (BUTTON_A, BUTTON_B, BUTTON_C, BUTTON_D):
        GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    GPIO.add_event_detect(BUTTON_A, GPIO.FALLING, callback=_on_button_a, bouncetime=500)
    GPIO.add_event_detect(BUTTON_B, GPIO.FALLING, callback=_on_button_b, bouncetime=500)
    GPIO.add_event_detect(BUTTON_C, GPIO.FALLING, callback=_on_button_c, bouncetime=500)
    GPIO.add_event_detect(BUTTON_D, GPIO.FALLING, callback=_on_button_d, bouncetime=500)

    # Start Flask in a background daemon thread
    flask_thread = threading.Thread(target=_run_flask, name="flask", daemon=True)
    flask_thread.start()

    # Watch for new OpenTTD screenshots from the openttd-display service
    threading.Thread(target=_openttd_watch_loop, name="openttd-watch", daemon=True).start()

    # Show IP on screen so we can always find the Pi
    show_ip()

    # Preload the first artwork in the background while the IP screen is showing
    _start_preload()

    print()
    print("Ready.")
    print("  Button A — fetch random artwork from the Met Museum")
    print("  Button B — Blink camera")
    print("  Button C — OpenTTD")
    print(f"  Web UI   — http://photo.local:5000")
    print("Press Ctrl+C to exit.")
    print()

    try:
        signal.pause()
    finally:
        GPIO.cleanup()
