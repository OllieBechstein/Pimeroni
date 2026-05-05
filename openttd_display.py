#!/home/ollie/.virtualenvs/pimoroni/bin/python
"""
openttd_display.py — Every 15 minutes: boot OpenTTD, let the AI play for 30
seconds, take a giant map screenshot, kill everything, crop it using saved
coordinates and save for display.py to show on the Inky Impression.

Crop coordinates are stored in ~/openttd_crop.json and can be changed via the
web UI at http://photo.local:5000/openttd
"""

import datetime
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from PIL import Image, ImageEnhance

Image.MAX_IMAGE_PIXELS = None  # giant screenshots exceed PIL's default limit

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DISPLAY_NUM         = ":99"
VIRTUAL_RES         = "1600x960x24"
SCREENSHOT_INTERVAL = 15 * 60   # seconds between cycles
GAME_LOAD_WAIT      = 12        # seconds for OpenTTD to finish loading
GAME_RUN_SECONDS    = 30        # seconds to let the AI play before screenshotting
SCREENSHOT_PATH     = "/tmp/openttd_latest.png"   # cropped image — display.py watches this
GIANT_PATH          = "/tmp/openttd_giant.png"    # full map render — served by Flask UI
CROP_CONFIG_PATH    = os.path.expanduser("~/openttd_crop.json")
GAMEDATE_PATH       = os.path.expanduser("~/openttd_gamedate.txt")
UPDATE_LOG_PATH     = os.path.expanduser("~/Documents/openttd_updates.log")
OPENTTD_SHOT_DIR    = os.path.expanduser("~/.local/share/openttd/screenshot")
SATURATION          = 0.7
SAVEGAME_FILE       = os.path.expanduser("~/.local/share/openttd/save/inky.sav")
ASPECT              = 800 / 480   # 5:3 — Inky Impression aspect ratio

# ---------------------------------------------------------------------------
# Process handles
# ---------------------------------------------------------------------------
_xvfb_proc    = None
_openttd_proc = None


def _xvfb_running():
    return subprocess.run(
        ["xdpyinfo", "-display", DISPLAY_NUM],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def start_xvfb():
    global _xvfb_proc
    if _xvfb_running():
        log.info("Killing existing Xvfb on %s…", DISPLAY_NUM)
        subprocess.run(["pkill", "-f", f"Xvfb {DISPLAY_NUM}"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
    log.info("Starting Xvfb…")
    _xvfb_proc = subprocess.Popen(
        ["Xvfb", DISPLAY_NUM, "-screen", "0", VIRTUAL_RES],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(10):
        time.sleep(0.5)
        if _xvfb_running():
            log.info("Xvfb ready.")
            break
    else:
        raise RuntimeError("Xvfb did not start in time.")


def start_openttd():
    global _openttd_proc
    subprocess.run(["pkill", "-x", "openttd"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    env = {**os.environ, "DISPLAY": DISPLAY_NUM, "SDL_VIDEODRIVER": "x11"}
    cmd = ["/usr/games/openttd", "-s", "null", "-m", "null",
           "-r", "1600x960", "-g", SAVEGAME_FILE]
    log.info("Starting OpenTTD…")
    _openttd_proc = subprocess.Popen(cmd, env=env,
                                     stdout=subprocess.DEVNULL,
                                     stderr=open("/tmp/openttd_stderr.log", "w"))
    time.sleep(GAME_LOAD_WAIT)
    if _openttd_proc.poll() is not None:
        raise RuntimeError(f"OpenTTD exited immediately (code {_openttd_proc.returncode}).")
    log.info("OpenTTD loaded (pid %d). Unpausing via console…", _openttd_proc.pid)
    env = {**os.environ, "DISPLAY": DISPLAY_NUM}
    wid_r = subprocess.run(["xdotool", "search", "--pid", str(_openttd_proc.pid)],
                           env=env, capture_output=True, text=True)
    wids = wid_r.stdout.strip().split()
    if wids:
        subprocess.run(["xdotool", "windowfocus", "--sync", wids[0]],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.0)
    # Aggressively dismiss any loading dialogs (NewGRF warnings etc.)
    for key in ("Escape", "Return", "Return", "Return", "Return", "Return"):
        subprocess.run(["xdotool", "key", "--clearmodifiers", key],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.3)
    subprocess.run(
        ["xdotool", "mousemove", "799", "479"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.Popen(
        ["unclutter", "-display", DISPLAY_NUM, "-idle", "1", "-root"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    # Unpause is deferred to take_giant_screenshot() where we know the console works


def save_game():
    """Send 'save inky' via the OpenTTD console to persist AI progress."""
    if not _openttd_proc or _openttd_proc.poll() is not None:
        return
    env = {**os.environ, "DISPLAY": DISPLAY_NUM}
    wid_r = subprocess.run(["xdotool", "search", "--pid", str(_openttd_proc.pid)],
                           env=env, capture_output=True, text=True)
    wids = wid_r.stdout.strip().split()
    if wids:
        subprocess.run(["xdotool", "windowfocus", "--sync", wids[0]],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    subprocess.run(["xdotool", "key", "--clearmodifiers", "F1"], env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.4)
    subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "50", "save inky"],
                   env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.2)
    subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"], env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3)  # give OpenTTD time to write the file
    subprocess.run(["xdotool", "key", "--clearmodifiers", "F1"], env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log.info("Game saved.")


def stop_openttd_and_xvfb():
    global _openttd_proc, _xvfb_proc
    for proc in (_openttd_proc, _xvfb_proc):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    _openttd_proc = None
    _xvfb_proc = None


# ---------------------------------------------------------------------------
# Giant screenshot via in-game console
# ---------------------------------------------------------------------------
def _mem_available_mb():
    """Read MemAvailable from /proc/meminfo (works without psutil)."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        return -1


def take_giant_screenshot():
    """Send 'screenshot giant' via the OpenTTD console and wait for the file."""
    # Remove any old screenshots so we can detect the new one
    for f in glob.glob(os.path.join(OPENTTD_SHOT_DIR, "*.png")):
        os.remove(f)

    env = {**os.environ, "DISPLAY": DISPLAY_NUM}

    # Focus the game window — windowactivate raises it AND gives keyboard focus
    wid_result = subprocess.run(
        ["xdotool", "search", "--pid", str(_openttd_proc.pid)],
        env=env, capture_output=True, text=True,
    )
    wids = wid_result.stdout.strip().split()
    if wids:
        subprocess.run(["xdotool", "windowfocus", "--sync", wids[0]],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.5)

    wid = wids[0] if wids else None

    def _key(k):
        # Use --window to deliver key events directly to the OpenTTD window
        cmd = ["xdotool", "key", "--clearmodifiers"]
        if wid:
            cmd += ["--window", wid]
        cmd.append(k)
        subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _type(t):
        # xdotool type uses XTEST which sends to the *focused* window — do NOT
        # pass --window here; instead rely on windowfocus having set X focus first.
        subprocess.run(
            ["xdotool", "type", "--clearmodifiers", "--delay", "50", t],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    # Use the Pause key directly — the game always loads paused, so this
    # toggles it to running. Avoids relying on the console 'unpause' command
    # which may not clear all pause reasons (e.g. NewGRF-related pauses).
    _key("Pause")
    log.info("Pause key sent (toggle to running). Letting AI play for %ds…", GAME_RUN_SECONDS)
    time.sleep(GAME_RUN_SECONDS)

    # Check OpenTTD is still alive before sending screenshot command
    rc = _openttd_proc.poll()
    if rc is not None:
        log.error("OpenTTD died during play period (exit code %d). Dumping stderr:", rc)
        try:
            log.error(open("/tmp/openttd_stderr.log").read()[-2000:])
        except Exception:
            pass
        return False

    # Re-focus and open console for screenshot
    if wids:
        subprocess.run(["xdotool", "windowfocus", "--sync", wids[0]],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.5)
    _key("F1"); time.sleep(1.2)  # wait longer for console to fully open
    _type("screenshot giant"); time.sleep(0.5)
    _key("Return")
    log.info("Screenshot command sent. Waiting for file…")

    # Poll until file size stabilises, logging RAM every 10s
    deadline = time.time() + 600
    last_size = -1
    while time.time() < deadline:
        time.sleep(2)
        log.debug("RAM available: %d MB", _mem_available_mb())

        files = sorted(glob.glob(os.path.join(OPENTTD_SHOT_DIR, "*.png")))
        if not files:
            continue
        path = files[-1]
        size = os.path.getsize(path)
        log.debug("Screenshot size: %d bytes", size)
        if size > 0 and size == last_size:
            log.info("Giant screenshot: %s (%.1f MB)", path, size / 1_000_000)
            shutil.copy2(path, GIANT_PATH + ".tmp")
            os.replace(GIANT_PATH + ".tmp", GIANT_PATH)
            # Save in-game date parsed from filename e.g. "Unnamed, 1950-02-03.png"
            m = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(path))
            if m:
                with open(GAMEDATE_PATH, "w") as gdf:
                    gdf.write(m.group(1))
            return True
        last_size = size

    log.error("Timed out waiting for giant screenshot.")
    return False


# ---------------------------------------------------------------------------
# Crop + display
# ---------------------------------------------------------------------------
def load_crop(giant_w, giant_h):
    """Load saved crop coords, or return defaults."""
    try:
        with open(CROP_CONFIG_PATH) as f:
            c = json.load(f)
        return int(c["x"]), int(c["y"]), int(c["w"]), int(c["h"])
    except Exception:
        w = giant_w // 3
        h = int(w / ASPECT)
        x = (giant_w - w) // 2
        y = (giant_h - h) // 2
        return x, y, w, h


def save_for_display():
    """Crop the giant screenshot and save a display-ready image for display.py."""
    if not os.path.exists(GIANT_PATH):
        log.error("No giant screenshot at %s.", GIANT_PATH)
        return

    giant = Image.open(GIANT_PATH).convert("RGB")
    gw, gh = giant.size
    x, y, w, h = load_crop(gw, gh)

    # Clamp to image bounds
    x = max(0, min(x, gw - 1))
    y = max(0, min(y, gh - 1))
    w = min(w, gw - x)
    h = min(h, gh - y)

    cropped = giant.crop((x, y, x + w, y + h))
    img = cropped.resize((800, 480), Image.LANCZOS)
    img = ImageEnhance.Color(img).enhance(SATURATION)

    tmp = SCREENSHOT_PATH + ".tmp"
    img.save(tmp, format="PNG")
    os.replace(tmp, SCREENSHOT_PATH)
    log.info("Cropped (%d,%d %dx%d) → saved for display.", x, y, w, h)

    # Write update log entry with in-game date and hash of the giant screenshot
    try:
        sha = hashlib.sha256()
        with open(GIANT_PATH, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                sha.update(chunk)
        digest = sha.hexdigest()[:12]
        game_date = ""
        try:
            with open(GAMEDATE_PATH) as f:
                game_date = f.read().strip()
        except FileNotFoundError:
            pass
        entry = (
            f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')} | "
            f"in-game: {game_date or 'unknown':>12} | "
            f"hash: {digest}\n"
        )
        with open(UPDATE_LOG_PATH, "a") as lf:
            lf.write(entry)
        log.info("Update logged: %s", entry.strip())
    except Exception as e:
        log.debug("Update log failed: %s", e)


def _signal_handler(signum, frame):
    log.info("Signal %d — shutting down.", signum)
    stop_openttd_and_xvfb()
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGINT,  _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    log.info("OpenTTD display loop started. Cycle: every %d minutes.",
             SCREENSHOT_INTERVAL // 60)

    while True:
        try:
            start_xvfb()
            start_openttd()
            ok = take_giant_screenshot()
            save_game()
            stop_openttd_and_xvfb()
            if ok:
                save_for_display()
        except Exception as e:
            log.error("Cycle failed: %s", e)
            stop_openttd_and_xvfb()

        log.info("Sleeping %d minutes until next cycle…", SCREENSHOT_INTERVAL // 60)
        time.sleep(SCREENSHOT_INTERVAL)
