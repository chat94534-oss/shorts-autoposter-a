#!/usr/bin/env python3
"""Daily Short generator.

Pipeline (all free, no API keys):
  pick topic -> edge-tts narration -> 5 Pollinations images ->
  ffmpeg Ken Burns + burned-in captions -> upload to YouTube.

Usage:
  python daily/make_video.py                 # make + upload PUBLIC (the daily default)
  python daily/make_video.py --privacy unlisted
  python daily/make_video.py --no-upload     # build the mp4 only, no upload
  python daily/make_video.py --id horror-frog  # force a specific topic

Run from the project root (so token.json / youtube_upload.py resolve).
"""
import argparse
import csv
import datetime as dt
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import ledger

# Force UTF-8 stdio so emoji/unicode in titles don't crash on Windows consoles.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = HERE  # self-contained repo: uploader/token live next to this script
TOPICS_FILE = os.path.join(HERE, "topics.json")
STATE_FILE = os.path.join(HERE, "state.json")
RUNS_DIR = os.path.join(HERE, "runs")
LOGS_DIR = os.path.join(HERE, "logs")
HISTORY_CSV = os.path.join(LOGS_DIR, "history.csv")
TOKEN_EXPIRED_FLAG = os.path.join(LOGS_DIR, "TOKEN_EXPIRED.txt")
BANK_EMPTY_FLAG = os.path.join(LOGS_DIR, "BANK_EMPTY.txt")
LOCK_FILE = os.path.join(LOGS_DIR, "run.lock")
KEEP_RUNS_DAYS = 3  # auto-delete run folders older than this

# Daily publish schedule (channel-local time). One generation run builds all of
# these at once and hands them to YouTube's own scheduler via publishAt, so
# GitHub's flaky cron only has to fire ONCE/day (later runs just catch up).
TZ = ZoneInfo("America/New_York")
PUBLISH_SLOTS = [(10, 30), (13, 30), (16, 30), (19, 30)]  # 10:30a,1:30p,4:30p,7:30p
# Slots (0-based) that post a "Guess the Nightmare" quiz (quiz.py) instead of a
# fact video, while quizzes.json still has unposted episodes.
QUIZ_SLOTS = {2}  # 4:30p
# Nothing goes public outside these channel-local times. A run that starts later
# leaves its missed slots empty instead of posting at night.
POST_WINDOW = ((10, 30), (21, 30))
MAX_TOPIC_TRIES = 3  # topics tried per slot before the run gives up
CAPTION_BAND = 300  # px reserved at the bottom for the caption over real photos

VOICE = "en-US-AvaNeural"  # female narrator (warm, natural "Conversation" voice)
VOICE_RATE = "+4%"   # brisker -> shorter video; retention is length-bound
VOICE_PITCH = "-3Hz"  # slightly lower -> more natural/ominous
TOPIC_MODEL = "openai-fast"  # Pollinations free text model for idea generation
STYLE = (", dramatic close-up wildlife photography, tight framing on the subject, "
         "high contrast, deep shadows, punchy saturated color, sharp crisp detail, "
         "vivid color, bright clear well-lit subject, teal and deep blue tones, "
         "no purple, no magenta, no pink, highly detailed, ominous mood, "
         "vertical 9:16 composition")
W, H, FPS = 1080, 1920, 30
SRC_W, SRC_H = 1440, 2560  # render larger than output so panning stays sharp
XFADE = 0.25  # short dissolve; long ones ghost when two shots look alike
# Each video picks one transition and one ambience (fixed per topic id), so the
# channel doesn't look like the same template every time.
TRANSITIONS = ["fade", "fadeblack", "dissolve", "smoothup", "circleopen", "slideleft"]
PRESET = os.environ.get("X264_PRESET", "medium")  # CI sets veryfast to save minutes
SUB_FONT = "Arial" if os.name == "nt" else "Liberation Sans"
NUM_IMAGES = 8  # target scenes per video; bank prompts are expanded to reach this
PROMPT_VARIATIONS = [
    ", alternate camera angle, closer",
    ", extreme close-up detail shot",
    ", dramatic wide establishing shot",
]
ASSETS_DIR = os.path.join(HERE, "assets")
ATMOS_FILE = os.path.join(ASSETS_DIR, "atmosphere_1080x1920.mp4")
BED_FILE = os.path.join(ASSETS_DIR, "bed_wind.m4a")  # eerie ambience under narration


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
# This repository is public, which makes every Actions log world-readable.
# Titles and video URLs would identify the channel on every run, so CI sets
# REDACT_LOGS=1 and they are replaced with a stable id instead.
REDACT = os.environ.get("REDACT_LOGS", "") == "1"


def safe(text):
    """Return text locally; a placeholder when logs are public."""
    return "[redacted]" if REDACT else str(text)


def log(msg):
    stamp = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


def run(cmd, cwd=None):
    """Run a command, raising with captured output on failure."""
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(
            f"command failed ({p.returncode}): {' '.join(map(str, cmd))}\n"
            f"STDERR:\n{p.stderr[-2000:]}"
        )
    return p


def ffprobe_duration(path):
    p = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path])
    return float(p.stdout.strip())


def load_json(path, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def cleanup_runs(days=KEEP_RUNS_DAYS):
    """Delete run folders older than `days` so disk use never builds up."""
    if not os.path.isdir(RUNS_DIR):
        return
    cutoff = time.time() - days * 86400
    removed = 0
    for name in os.listdir(RUNS_DIR):
        path = os.path.join(RUNS_DIR, name)
        try:
            if os.path.isdir(path) and os.path.getmtime(path) < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            pass  # in use / permission — just skip, retry next run
    if removed:
        log(f"Cleanup: removed {removed} run folder(s) older than {days} days.")


def _try_lock(stale_minutes):
    """One attempt to take the lock. Returns True on success."""
    try:
        if os.path.exists(LOCK_FILE):
            age = time.time() - os.path.getmtime(LOCK_FILE)
            if age < stale_minutes * 60:
                return False  # someone else is genuinely running
            log("Removing stale lock from a previous crashed run.")
            os.remove(LOCK_FILE)
        with open(LOCK_FILE, "x", encoding="utf-8") as f:
            f.write(f"{os.getpid()} {dt.datetime.now().isoformat()}\n")
        global _LOCK_OWNED
        _LOCK_OWNED = True
        return True
    except (FileExistsError, OSError):
        return False


def acquire_lock(stale_minutes=45, wait_minutes=20, poll_seconds=30):
    """Prevent overlapping runs (would double-post the same topic).

    If another run holds the lock, WAIT for it to finish (builds take ~4-8 min)
    and then run — so a busy slot is delayed, not lost. Gives up only after
    wait_minutes, which normal builds never approach.
    """
    if _try_lock(stale_minutes):
        return True
    log("Another run is active — waiting for it to finish "
        f"(up to {wait_minutes} min)...")
    deadline = time.time() + wait_minutes * 60
    while time.time() < deadline:
        time.sleep(poll_seconds)
        if _try_lock(stale_minutes):
            log("Previous run finished — proceeding with this one.")
            return True
    log(f"Still locked after {wait_minutes} min — giving up on this slot.")
    return False


_LOCK_OWNED = False


def release_lock():
    global _LOCK_OWNED
    if not _LOCK_OWNED:
        return  # never delete a lock we don't own
    try:
        os.remove(LOCK_FILE)
    except OSError:
        pass
    _LOCK_OWNED = False


def clear_flag(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return s[:40] or "topic"


def _extract_json(text):
    """Pull the first JSON object out of an LLM response (tolerates fences/prose)."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text).rsplit("```", 1)[0]
    a, b = text.find("{"), text.rfind("}")
    if a == -1 or b == -1:
        raise ValueError("no JSON object in response")
    obj = json.loads(text[a:b + 1])
    # unwrap chat/reasoning-style wrappers so the real episode object surfaces
    for _ in range(3):
        if not isinstance(obj, dict) or "subject" in obj:
            break
        if isinstance(obj.get("content"), str):
            obj = _extract_json(obj["content"])
        elif isinstance(obj.get("choices"), list) and obj["choices"]:
            obj = _extract_json(obj["choices"][0]["message"]["content"])
        else:
            break
    return obj


def _ask_json(prompt):
    """One GET to Pollinations' free text model; return parsed JSON dict."""
    enc = urllib.parse.quote(prompt)
    seed = random.randint(1, 10_000_000)
    url = (f"https://text.pollinations.ai/{enc}"
           f"?model={TOPIC_MODEL}&seed={seed}&json=true")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return _extract_json(r.read().decode("utf-8", "replace"))


def _fix5(items):
    items = [str(x).strip() for x in (items or []) if str(x).strip()]
    if not items:
        raise ValueError("empty list")
    while len(items) < 5:
        items.append(items[-1])
    return items[:5]


def generate_topic(avoid, tries=3):
    """Invent a fresh episode via Pollinations' free text API (two small asks).

    The only free model is a reasoning LLM that rambles on complex prompts, so we
    keep each request tiny and derive tags/description locally. Raises on failure.
    """
    avoid_str = ", ".join(avoid[-50:]) if avoid else "none"
    last = None
    for attempt in range(1, tries + 1):
        try:
            # Ask 1: the idea + narration (small prompt -> clean JSON)
            p1 = ("Give ONE dark, bizarre, genuinely TRUE animal or nature fact for a "
                   "short horror-documentary video. Do NOT reuse any of these subjects: "
                   f"{avoid_str}. Reply with ONLY one minified JSON object and nothing "
                   'else: {"subject":"creature name","title":"catchy title with one emoji '
                   'ending in #shorts","script":"an ~85 word narration that starts with '
                   'Did you know, is eerie and conversational, uses ... for pauses, and '
                   'ends on a chilling hook"}')
            d1 = _ask_json(p1)
            subject = str(d1["subject"]).strip()
            title = str(d1["title"]).strip()
            script = str(d1["script"]).strip()
            if len(script) < 120:
                raise ValueError("script too short")
            if subject.lower() in {a.lower() for a in avoid}:
                raise ValueError(f"repeat subject: {subject}")

            # Ask 2: captions + image prompts derived from that script
            p2 = ("For this narration, write 5 very short on-screen caption lines (max ~7 "
                   "words each, following the narration's beats) and 5 vivid concrete image "
                   "scene descriptions (subjects and composition only, no style words). "
                   'Reply with ONLY one minified JSON object: {"captions":["l1","l2","l3",'
                   '"l4","l5"],"image_prompts":["p1","p2","p3","p4","p5"]}. Narration: '
                   f'"{script}"')
            d2 = _ask_json(p2)
            caps = _fix5(d2["captions"])
            prompts = _fix5(d2["image_prompts"])

            title = title if "#shorts" in title.lower() else f"{title} #shorts"
            words = re.findall(r"[a-z]+", subject.lower())
            tags = list(dict.fromkeys(
                words + ["animals", "nature", "facts", "shorts", "wildlife",
                         "didyouknow"]))[:8]
            desc = (script.split("?")[0] + "?" if "?" in script else script[:110]) \
                + " " + " ".join(f"#{t}" for t in tags[:6])
            return {
                "id": _slug(subject),
                "subject": subject,
                "title": title,
                "description": desc.strip(),
                "tags": tags,
                "script": script,
                "captions": caps,
                "image_prompts": prompts,
            }
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"  topic-gen attempt {attempt} failed: {e}; retrying...")
            time.sleep(3 * attempt)
    raise RuntimeError(f"topic generation failed after {tries} tries: {last}")


def next_bank(topics, skip=()):
    """Return the next queued episode (top of the file), or stop cleanly if empty.

    Topics that were posted before are passed over even if a refill puts them
    back. `skip` holds ids that already failed during this run.
    """
    posted = ledger.posted_ids()
    for t in topics:
        if t["id"].lower() in posted:
            log(f"  '{t['id']}' is in the bank but was already posted; skipping it.")
        elif t["id"] not in skip:
            clear_flag(BANK_EMPTY_FLAG)  # bank has content again
            return t
    if skip:
        raise RuntimeError("no other topic left in the bank to try")
    os.makedirs(LOGS_DIR, exist_ok=True)
    with open(BANK_EMPTY_FLAG, "w", encoding="utf-8") as f:
        f.write(dt.datetime.now().isoformat() + "\n")
        f.write("Topic bank is empty. Ask Claude to top up daily/topics.json.\n")
    # exit 1: an empty bank means nothing gets posted, so the run must show red
    log("BANK EMPTY — daily/topics.json has no episodes left. "
        "Ask Claude to add more.")
    sys.exit(1)


def find_topic(topics, topic_id):
    """Look up a specific episode by id (used by --id)."""
    for t in topics:
        if t["id"] == topic_id:
            return t
    raise SystemExit(f"No topic with id '{topic_id}'")


# --------------------------------------------------------------------------- #
# generation steps
# --------------------------------------------------------------------------- #
def make_narration(script, out_path, waits=(15, 30, 60, 120, 240), rate=VOICE_RATE):
    """edge-tts with backoff: the service often drops the connection mid-request."""
    for wait in (*waits, None):
        try:
            run([sys.executable, "-m", "edge_tts", "--voice", VOICE,
                 f"--rate={rate}", f"--pitch={VOICE_PITCH}",
                 "--text", script, "--write-media", out_path])
            return ffprobe_duration(out_path)
        except Exception as e:  # noqa: BLE001
            # last line only: the full error echoes the script into public logs
            err = str(e).strip().splitlines()[-1][:200]
            if wait is None:
                raise RuntimeError(
                    f"edge-tts failed after {len(waits) + 1} tries: {err}") from None
            log(f"  narration failed: {err}; retrying in {wait}s...")
            time.sleep(wait)


def fetch_image(prompt, out_path, seed, tries=6):
    """Pollinations' keyless tier allows 1 request per 45 s per IP.

    Failed requests (500/503) use up the window too. Inside the window it
    answers 402 with a Retry-After header, and asking again does not extend it.
    """
    enc = urllib.parse.quote(prompt + STYLE)
    last = None
    for attempt in range(1, tries + 1):
        # new seed each retry: a bad prompt+seed combo 500s deterministically
        url = (f"https://image.pollinations.ai/prompt/{enc}"
               f"?width={SRC_W}&height={SRC_H}&nologo=true&model=flux"
               f"&seed={seed + (attempt - 1) * 7919}")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
            if len(data) < 3000:
                raise RuntimeError(f"image too small ({len(data)} bytes)")
            # must actually be an image, not an HTML/JSON error page
            if not (data[:3] == b"\xff\xd8\xff"            # JPEG
                    or data[:8] == b"\x89PNG\r\n\x1a\n"     # PNG
                    or data[:4] == b"RIFF"):                # WebP
                raise RuntimeError(f"not an image (starts: {data[:24]!r})")
            with open(out_path, "wb") as f:
                f.write(data)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt == tries:
                break
            wait = 46
            if getattr(e, "code", None) == 402:
                after = e.headers.get("Retry-After") or ""
                if after.isdigit():
                    wait = min(int(after) + 1, 60)
            log(f"  image attempt {attempt} failed: {e}; retrying in {wait}s...")
            time.sleep(wait)
    raise RuntimeError(f"Pollinations failed after {tries} tries: {last}")


PEXELS_KEY = os.environ.get("PEXELS_API_KEY", "")


def _fresh_first(photos):
    """Put photos no earlier video used first, so footage isn't repeated.

    Searches return the same top photos every time, so two videos about one
    animal would otherwise show the same shots.
    """
    used = set(load_json(STATE_FILE, {}).get("photos_used", []))
    return sorted(photos, key=lambda p: photo_key(p[0]) in used)


def photo_key(url):
    """Short stable id of a Pexels or iNaturalist photo, whatever its size."""
    m = re.search(r"/photos/(\d+)/", url)
    if not m:
        return url
    return ("pexels-" if "pexels" in url else "inat-") + m.group(1)


def _valid_image(data):
    return (len(data) >= 3000
            and (data[:3] == b"\xff\xd8\xff"            # JPEG
                 or data[:8] == b"\x89PNG\r\n\x1a\n"     # PNG
                 or data[:4] == b"RIFF"))                # WebP


def fetch_pexels_photos(query, count):
    """Search Pexels for real photos of the subject.

    Returns up to `count` (url, photographer) pairs, portrait-oriented first.
    Empty list (no key / no results / API error) means: use AI images instead.
    """
    if not PEXELS_KEY:
        return []
    url = ("https://api.pexels.com/v1/search?query="
           + urllib.parse.quote(query) + "&per_page=24")
    try:
        req = urllib.request.Request(url, headers={
            "Authorization": PEXELS_KEY,
            "User-Agent": "Mozilla/5.0 (shorts-pipeline)",
        })
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        log(f"  Pexels search failed ({e}); using AI images.")
        return []
    photos = data.get("photos", [])
    # relevance guard: keep only photos whose alt text names the actual subject
    # ("frilled shark" must not match generic great-white photos)
    words = [w for w in query.lower().split() if len(w) > 2]
    photos = [p for p in photos
              if words and all(w in (p.get("alt") or "").lower() for w in words)]
    # portrait photos crop best into 9:16
    photos.sort(key=lambda p: 0 if p.get("height", 0) >= p.get("width", 1) else 1)
    return _fresh_first([(p["src"]["large2x"], f"{p.get('photographer', '')} / Pexels")
                         for p in photos])[:count]


def fetch_inat_photos(query, count):
    """Species-accurate photos from iNaturalist (keyless, CC-licensed).

    Photos are attached to a verified taxon, so they're the right animal by
    construction. Only licenses that allow commercial reuse are kept.
    """
    ua = {"User-Agent": "Mozilla/5.0 (shorts-pipeline)"}
    ok_licenses = ("cc0", "cc-by", "cc-by-sa")
    try:
        q = urllib.parse.quote(query)
        req = urllib.request.Request(
            f"https://api.inaturalist.org/v1/taxa?q={q}&per_page=1", headers=ua)
        with urllib.request.urlopen(req, timeout=30) as r:
            results = json.loads(r.read().decode("utf-8")).get("results", [])
        if not results:
            return []
        taxon_id = results[0]["id"]
        # observations give many more research-grade photos than the taxon record
        req = urllib.request.Request(
            f"https://api.inaturalist.org/v1/observations?taxon_id={taxon_id}"
            f"&photo_license={','.join(ok_licenses)}&quality_grade=research"
            f"&order_by=votes&per_page=30", headers=ua)
        with urllib.request.urlopen(req, timeout=30) as r:
            obs = json.loads(r.read().decode("utf-8")).get("results", [])
    except Exception as e:  # noqa: BLE001
        log(f"  iNaturalist search failed ({e}).")
        return []
    out = []
    for o in obs:
        for p in o.get("photos", []):
            if (p.get("license_code") or "") not in ok_licenses:
                continue
            url = (p.get("url") or "").replace("square", "large")
            if url:
                out.append((url, p.get("attribution") or "iNaturalist"))
            break  # one best photo per observation for variety
    return _fresh_first(out)[:count]


def download_photo(url, out_path):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    if not _valid_image(data):
        raise RuntimeError("Pexels download was not a valid image")
    with open(out_path, "wb") as f:
        f.write(data)


def kenburns_clip(img, out, dur, idx):
    """One animated clip: varied zoom + directional pan + gentle sway."""
    frames = round(dur * FPS)
    rnd = random.Random(idx * 97 + 13)  # deterministic-per-scene variety

    # zoom: alternate in/out by scene so the video breathes
    if idx % 2 == 1:
        z = "min(zoom+0.0010,1.20)"
    else:
        z = "if(lte(zoom,1.0),1.20,max(zoom-0.0010,1.0))"

    # directional pan across the (huge) prescaled source, driven by output frame 'on'
    dx = rnd.choice([-1, 0, 1])
    dy = rnd.choice([-1, 0, 1])
    if dx == 0 and dy == 0:
        dx = 1
    px = f"+({dx})*(iw*0.06)*(on/{frames})"
    py = f"+({dy})*(ih*0.06)*(on/{frames})"
    xexpr = f"iw/2-(iw/zoom/2){px}"
    yexpr = f"ih/2-(ih/zoom/2){py}"

    # gentle handheld sway: rotate a slightly oversized frame, then crop back
    amp = round(rnd.uniform(0.008, 0.016), 4)
    period = rnd.choice([6, 7, 8, 9])
    big_w, big_h = int(W * 1.12), int(H * 1.12)
    rot = f"{amp}*sin(2*PI*t/{period})"

    vf = (
        f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
        f"scale=2160:3840:flags=lanczos,"
        f"zoompan=z='{z}':d={frames}:x='{xexpr}':y='{yexpr}':s={W}x{H}:fps={FPS},"
        f"scale={big_w}:{big_h},"
        f"rotate='{rot}':ow={big_w}:oh={big_h}:c=black@0,"
        f"crop={W}:{H},setsar=1,format=yuv420p"
    )
    run(["ffmpeg", "-y", "-loop", "1", "-i", img, "-t", f"{dur}", "-r", f"{FPS}",
         "-filter_complex", f"[0:v]{vf}[v]", "-map", "[v]",
         "-c:v", "libx264", "-preset", PRESET, "-crf", "18", out])


def write_srt(captions, total_dur, path):
    n = len(captions)
    seg = total_dur / n

    def ts(sec):
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = sec % 60
        return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")

    lines = []
    for i, cap in enumerate(captions):
        start = i * seg
        end = min((i + 1) * seg, total_dur)
        lines.append(str(i + 1))
        lines.append(f"{ts(start)} --> {ts(end)}")
        lines.append(cap)
        lines.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


SUB_STYLE = (f"FontName={SUB_FONT},Fontsize=13,Bold=1,PrimaryColour=&H00FFFFFF,"
             "OutlineColour=&H00000000,Outline=3,Shadow=1,Alignment=2,MarginV=80")


def build_atmosphere():
    """Generate (once, cached) a looping drifting-light overlay on black.

    Screen-blended over each video it adds slow moving haze/glow -> depth + motion.
    """
    if os.path.exists(ATMOS_FILE):
        return ATMOS_FILE
    os.makedirs(ASSETS_DIR, exist_ok=True)
    log("Generating cached atmosphere overlay (one-time)...")
    glow = (
        "140*exp(-(pow(X-(540+260*sin(2*PI*T/12)),2)"
        "+pow(Y-(650+380*sin(2*PI*T/10)),2))/38000)"
        "+100*exp(-(pow(X-(720-240*sin(2*PI*T/11)),2)"
        "+pow(Y-(1350+320*cos(2*PI*T/9)),2))/46000)"
    )
    vf = (f"format=gray,geq=lum='{glow}':cb=128:cr=128,"
          f"gblur=sigma=26,format=yuv420p")
    run(["ffmpeg", "-y", "-f", "lavfi",
         "-i", f"color=c=black:s={W}x{H}:r={FPS}:d=12",
         "-vf", vf, "-c:v", "libx264", "-preset", PRESET,
         "-crf", "22", "-pix_fmt", "yuv420p", ATMOS_FILE])
    return ATMOS_FILE


def expand_prompts(base, target=NUM_IMAGES):
    """Grow the bank's prompt list to `target` scenes.

    Extra shots are angle/close-up variants inserted right after their base
    scene, so the narrative order is preserved (film-style coverage).
    Each fetch also gets a distinct seed, so even same-text prompts differ.
    """
    if len(base) >= target:
        return base[:target]
    extra = target - len(base)
    out = []
    for i, p in enumerate(base):
        out.append(p)
        if i < extra:
            out.append(p + PROMPT_VARIATIONS[i % len(PROMPT_VARIATIONS)])
    return out


BEDS = {  # name -> (noise colour, filter chain); all synthesised, nothing licensed
    "wind": ("pink", "highpass=f=120,lowpass=f=650,tremolo=f=0.1:d=0.5,volume=2.2"),
    "deep": ("brown", "highpass=f=40,lowpass=f=220,tremolo=f=0.1:d=0.6,volume=3.0"),
    "water": ("pink", "bandpass=f=400:width_type=h:w=500,"
                      "tremolo=f=0.25:d=0.4,volume=2.0"),
}


def build_audio_bed(name="wind"):
    """Generate (once, cached) an eerie ambience mixed under narration."""
    path = BED_FILE if name == "wind" else os.path.join(ASSETS_DIR, f"bed_{name}.m4a")
    if os.path.exists(path):
        return path
    os.makedirs(ASSETS_DIR, exist_ok=True)
    log(f"Generating cached audio bed '{name}' (one-time)...")
    color, chain = BEDS[name]
    try:
        run(["ffmpeg", "-y", "-f", "lavfi",
             "-i", f"anoisesrc=color={color}:sample_rate=44100:duration=20",
             "-af", chain, "-c:a", "aac", "-b:a", "128k", path])
    except RuntimeError as e:
        if name == "wind":
            raise
        # background ambience must never cost a post
        log(f"  bed '{name}' failed ({str(e).strip().splitlines()[-1][:200]}); "
            "using 'wind'.")
        if os.path.exists(path):
            os.remove(path)
        return build_audio_bed("wind")
    return path


def _build_xfade_visuals(run_dir, n, per, transition="fade"):
    """Cross-dissolve the clips into visuals.mp4."""
    inputs = []
    for i in range(1, n + 1):
        inputs += ["-i", f"clip{i}.mp4"]
    steps, prev = [], "[0:v]"
    for k in range(1, n):
        off = k * (per - XFADE)
        out = f"[x{k}]"
        steps.append(f"{prev}[{k}:v]xfade=transition={transition}:"
                     f"duration={XFADE}:offset={off:.3f}{out}")
        prev = out
    fc = ";".join(steps)
    run(["ffmpeg", "-y", *inputs, "-filter_complex", fc,
         "-map", prev, "-c:v", "libx264", "-preset", PRESET, "-crf", "18",
         "visuals.mp4"], cwd=run_dir)


def _finish(run_dir, audio_dur, atmos, bed):
    """Overlay atmosphere + grain + vignette, burn captions, mix narration+bed."""
    fade_out = max(audio_dur - 0.5, 0.1)
    fc = (
        f"[1:v]scale={W}:{H},format=yuv420p,setsar=1[atm];"
        f"[0:v]setsar=1[bg];"
        f"[bg][atm]blend=all_mode=screen:all_opacity=0.10[lit];"
        f"[lit]eq=contrast=1.32:saturation=1.45:brightness=-0.02,"
        f"colorchannelmixer=rr=0.82:gg=1.02:bb=1.0:br=-0.08:bg=0.06,"
        f"noise=alls=2:allf=t,unsharp=5:5:0.7,vignette=angle=PI/6[graded];"
        f"[graded]subtitles=captions.srt:force_style='{SUB_STYLE}'[subbed];"
        f"[subbed]fade=t=in:st=0:d=0.4,fade=t=out:st={fade_out:.2f}:d=0.5[v];"
        f"[3:a]volume=0.18[bed];"
        f"[2:a][bed]amix=inputs=2:duration=first:normalize=0[a]"
    )
    run(["ffmpeg", "-y", "-i", "visuals.mp4",
         "-stream_loop", "-1", "-i", atmos, "-i", "narration.mp3",
         "-stream_loop", "-1", "-i", bed,
         "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", PRESET, "-crf", "20",
         "-c:a", "aac", "-b:a", "192k", "-t", f"{audio_dur:.3f}",
         "-movflags", "+faststart", "out.mp4"], cwd=run_dir)


def _assemble_simple(run_dir, n, audio_dur):
    """Fallback: hard-cut concat + captions + narration (no overlays)."""
    with open(os.path.join(run_dir, "concat.txt"), "w", encoding="utf-8") as f:
        for i in range(1, n + 1):
            f.write(f"file 'clip{i}.mp4'\n")
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "concat.txt",
         "-c", "copy", "visuals.mp4"], cwd=run_dir)
    fade_out = max(audio_dur - 0.5, 0.1)
    vf = (f"[0:v]subtitles=captions.srt:force_style='{SUB_STYLE}',"
          f"fade=t=in:st=0:d=0.4,fade=t=out:st={fade_out:.2f}:d=0.5[v]")
    run(["ffmpeg", "-y", "-i", "visuals.mp4", "-i", "narration.mp3",
         "-filter_complex", vf, "-map", "[v]", "-map", "1:a",
         "-c:v", "libx264", "-preset", PRESET, "-crf", "20",
         "-c:a", "aac", "-b:a", "192k", "-t", f"{audio_dur:.3f}",
         "-movflags", "+faststart", "out.mp4"], cwd=run_dir)


def assemble(run_dir, n_images, audio_dur, atmos, bed, transition="fade"):
    """Enhanced build (xfade + animated overlays); falls back to simple on error."""
    try:
        _build_xfade_visuals(run_dir, n_images, _per(audio_dur, n_images),
                             transition)
        _finish(run_dir, audio_dur, atmos, bed)
    except Exception as e:  # noqa: BLE001
        log(f"  enhanced assemble failed ({e}); falling back to simple build.")
        _assemble_simple(run_dir, n_images, audio_dur)
    return os.path.join(run_dir, "out.mp4")


def _per(audio_dur, n):
    """Per-clip length so n clips with (n-1) cross-dissolves == audio length."""
    return (audio_dur + (n - 1) * XFADE) / n


class UploadBlocked(RuntimeError):
    """YouTube refuses every upload right now (daily limit, expired sign-in)."""


class UploadRejected(RuntimeError):
    """YouTube refused this video, so nothing was posted."""


def upload(video_path, topic, privacy, publish_at=None):
    """Call youtube_upload.py from the project root. Returns youtube url.

    publish_at (RFC3339 UTC) schedules YouTube's own auto-publish; the video
    uploads private and YouTube makes it public at that time.
    """
    cmd = [sys.executable, os.path.join(PROJECT_ROOT, "youtube_upload.py"),
           video_path,
           "--title", topic["title"],
           "--description", topic["description"],
           "--tags", ",".join(topic["tags"]),
           "--privacy", privacy]
    if publish_at:
        cmd += ["--publish-at", publish_at]
    p = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True, text=True)
    out = (p.stdout or "") + (p.stderr or "")
    if p.returncode != 0:
        low = out.lower()
        if "uploadlimitexceeded" in low or "exceeded the number of videos" in low:
            raise UploadBlocked(
                "DAILY UPLOAD LIMIT reached (YouTube caps uploads per 24h, "
                "stricter for new channels). Not an error in the pipeline — "
                "the topic stays queued and the next scheduled run will retry.")
        if any(k in low for k in ("invalid_grant", "refresherror", "expired",
                                  "insufficient", "token has been expired",
                                  "re-run: python youtube_authorize",
                                  "missing token.json")):
            with open(TOKEN_EXPIRED_FLAG, "w", encoding="utf-8") as f:
                f.write(dt.datetime.now().isoformat() + "\n")
                f.write("YouTube token expired. Run:\n")
                f.write("  .venv\\Scripts\\python.exe youtube_authorize.py\n")
            raise UploadBlocked("TOKEN EXPIRED — run youtube_authorize.py. "
                                f"Uploader output:\n{out[-1500:]}")
        if re.search(r"HttpError 4\d\d", out):
            raise UploadRejected(f"upload refused:\n{out[-1500:]}")
        raise RuntimeError(f"upload failed:\n{out[-1500:]}")
    # last line contains https://youtu.be/...
    clear_flag(TOKEN_EXPIRED_FLAG)  # a successful upload proves the token works
    url = ""
    for line in out.splitlines():
        if "youtu.be/" in line or "youtube.com/watch" in line:
            url = line.strip().split()[-1]
    return url or "(uploaded; url not parsed)"


class WindowClosed(RuntimeError):
    """Too early or too late in the day to make a video public now."""


def now():
    return dt.datetime.now(TZ)


def check_window(publish_at):
    """Refuse an immediate public post outside the posting window."""
    t = now()
    if publish_at is None and not (POST_WINDOW[0] <= (t.hour, t.minute) < POST_WINDOW[1]):
        raise WindowClosed(f"{t:%H:%M} ET is outside the posting window")


def claim_and_upload(video, topic, args, publish_at, day, photos=(), quiz=False):
    """Post one finished video, at most once ever.

    The topic is recorded as posted BEFORE the upload (see ledger.py). Only an
    upload that YouTube clearly refused gives the topic back.
    """
    if args.privacy == "public":
        check_window(publish_at)
    privacy = "scheduled" if publish_at else args.privacy
    ledger.claim(topic, day, privacy, photos=photos, quiz=quiz)
    log(f"Uploading ({f'scheduled for {publish_at}' if publish_at else privacy})...")
    try:
        url = upload(video, topic, "private" if publish_at else privacy,
                     publish_at=publish_at)
    except (UploadBlocked, UploadRejected):
        ledger.release(topic, day, privacy, quiz=quiz)
        raise
    except Exception:
        # The connection may have died after YouTube took the video. Posting
        # it again could make a repeat, so this topic stays used.
        ledger.mark_unconfirmed(topic["id"], day, privacy)
        raise
    log(f"UPLOADED: {safe(url)}")


def slots_filled_today():
    """How many of today's publish slots already have a video (posted or scheduled).

    Counts channel-local-today rows that went out public or were scheduled, so
    catch-up runs know how many more to build.
    """
    if not os.path.exists(HISTORY_CSV):
        return 0
    today = now().date().isoformat()
    n = 0
    with open(HISTORY_CSV, newline="", encoding="utf-8") as f:
        for row in csv.reader(f):
            if len(row) >= 3 and row[0] == today and row[2] in ("public", "scheduled"):
                n += 1
    return n


def slot_publish_time(idx):
    """RFC3339 UTC publishAt for today's slot `idx`, or None if it's already past.

    None => publish immediately (the slot's post-time has passed this run).
    """
    h, m = PUBLISH_SLOTS[idx]
    today = now().date()
    when = dt.datetime(today.year, today.month, today.day, h, m, tzinfo=TZ)
    if when <= now() + dt.timedelta(minutes=2):
        return None
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# produce one video
# --------------------------------------------------------------------------- #
def produce_one(topics, state, args, publish_at, skip=()):
    """Build and upload a single video. publish_at (RFC3339 UTC) => scheduled."""
    # fixed at the start: a build that crosses midnight still fills today's slot
    day = now().date().isoformat()
    avoid = state.setdefault("subjects", [])
    seed_avoid = [t.get("subject", t["id"]) for t in topics]

    generated = False
    if args.id:
        topic = find_topic(topics, args.id)
    elif args.source == "auto":
        try:
            log("Inventing a fresh topic (Pollinations free text)...")
            topic = generate_topic(avoid + seed_avoid)
            generated = True
        except Exception as e:  # noqa: BLE001
            log(f"  topic generation unavailable ({e}); using topic bank.")
            topic = next_bank(topics, skip)
    else:  # bank (default): consume the top of the queue
        topic = next_bank(topics, skip)
    log(f"Topic [{'AI' if generated else 'bank'}]: {topic['id']} — {safe(topic['title'])}")

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = os.path.join(RUNS_DIR, f"{stamp}-{topic['id']}")
    os.makedirs(run_dir, exist_ok=True)
    try:
        video, credits, used_photos = build_fact(topic, run_dir)
        log(f"Video ready: {video}")
        if args.no_upload:
            log(f"--no-upload set; skipping upload. Files kept in {run_dir}")
            return
        names = "; ".join(dict.fromkeys(c for c in credits if c))
        if names:
            topic = dict(topic, description=f"{topic['description']}\n\nPhotos: {names}")
        claim_and_upload(video, topic, args, publish_at, day, used_photos)
    except (WindowClosed, UploadBlocked, ledger.ClaimFailed):
        raise  # not this topic's fault
    except Exception as e:  # noqa: BLE001
        raise TopicFailed(topic["id"], e) from e

    # the video is safely on YouTube -> delete this run's local files
    shutil.rmtree(run_dir, ignore_errors=True)
    log("Done. Bank + history updated; run files deleted.")


class TopicFailed(RuntimeError):
    """This topic could not be made; another one may work."""

    def __init__(self, topic_id, cause):
        super().__init__(str(cause))
        self.topic_id = topic_id


def build_fact(topic, run_dir):
    """Render a fact video. Returns (path, photo credits, ids of photos used)."""

    # 1) narration
    log(f"Generating narration (edge-tts / {VOICE})...")
    audio = os.path.join(run_dir, "narration.mp3")
    audio_dur = make_narration(topic["script"], audio)
    log(f"  narration duration: {audio_dur:.2f}s")

    # 2) images — real photos of the subject first (Pexels), AI for the rest
    prompts = expand_prompts(topic["image_prompts"])
    n = len(prompts)
    per = _per(audio_dur, n)  # per-clip length accounting for cross-dissolves
    base_seed = int(time.time()) % 100000
    subject = topic.get("photo_query", topic["id"].replace("-", " "))
    photos = fetch_pexels_photos(subject, n)
    if not photos:
        photos = fetch_inat_photos(subject, n)
    if photos:
        log(f"Found {len(photos)} real photo(s) for '{subject}'.")
    credits, used_photos = [], []
    for i, prompt in enumerate(prompts, 1):
        raw = os.path.join(run_dir, f"raw{i}.jpg")
        done = False
        if i <= len(photos):
            purl, who = photos[i - 1]
            try:
                download_photo(purl, raw)
                credits.append(who)
                used_photos.append(photo_key(purl))
                log(f"Scene {i}/{n}: real photo ({who}).")
                done = True
            except Exception as e:  # noqa: BLE001
                log(f"  Pexels photo {i} failed ({e}); generating instead.")
        if not done:
            log(f"Generating image {i}/{n} (Pollinations)...")
            try:
                fetch_image(prompt, raw, base_seed + i)
            except Exception as e:  # noqa: BLE001
                if i == 1:
                    raise  # nothing to fall back to
                log(f"  image {i} unavailable ({e}); reusing previous scene.")
                shutil.copyfile(os.path.join(run_dir, f"raw{i - 1}.jpg"), raw)
        # normalize to exact 1080x1920.
        img = os.path.join(run_dir, f"scene{i}.png")
        if done:
            # Real photo: fit the WHOLE subject into the frame ABOVE a reserved
            # bottom caption band (over a blurred fill of itself), so the caption
            # sits in the blurred band and never covers the animal.
            top = H - CAPTION_BAND
            fit = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,"
                   f"crop={W}:{H},gblur=sigma=32[bg];"
                   f"[0:v]scale={W}:{top}:force_original_aspect_ratio=decrease[fg];"
                   f"[bg][fg]overlay=(W-w)/2:({top}-h)/2")
            run(["ffmpeg", "-y", "-i", raw, "-filter_complex", fit, img])
        else:
            # AI image is already native 9:16 -> fill the frame (caption over the
            # lower edge, the established look).
            run(["ffmpeg", "-y", "-i", raw,
                 "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,"
                        f"crop={W}:{H}", img])
        log(f"Building animated clip {i}/{n}...")
        kenburns_clip(img, os.path.join(run_dir, f"clip{i}.mp4"), per, i)

    # 3) captions + assemble (with animated overlays)
    log("Writing captions and assembling video...")
    write_srt(topic["captions"], audio_dur, os.path.join(run_dir, "captions.srt"))
    atmos = build_atmosphere()
    look = random.Random(topic["id"])
    bed = build_audio_bed(look.choice(sorted(BEDS)))
    video = assemble(run_dir, n, audio_dur, atmos, bed, look.choice(TRANSITIONS))
    return video, credits, used_photos


def _quiz_ready(state):
    """True when a quiz can be made; any problem falls back to a normal video."""
    try:
        import quiz
        return quiz.has_quiz(state)
    except Exception as e:  # noqa: BLE001
        log(f"  quiz unavailable ({e}); making a normal video.")
        return False


def fill_slot(args, publish_at):
    """Post a fact video, trying other topics if one can't be made.

    A topic that fails goes to the back of the queue. Before this, one bad topic
    at the top blocked the channel for days (Oct 21-26 and Dec 18-21).
    """
    skip = set()
    while True:
        topics = load_json(TOPICS_FILE, [])
        state = load_json(STATE_FILE, {"used": []})
        try:
            produce_one(topics, state, args, publish_at, skip)
            return
        except TopicFailed as e:
            skip.add(e.topic_id)
            ledger.defer(e.topic_id)
            if len(skip) >= MAX_TOPIC_TRIES:
                raise
            why = (str(e).strip().splitlines() or ["?"])[-1][:200]
            log(f"  '{e.topic_id}' failed ({why}); moved to the back of the bank, "
                "trying the next topic.")


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--privacy", default="public",
                    choices=["public", "unlisted", "private"])
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--id", help="force a specific topic id from the bank")
    ap.add_argument("--source", default="bank", choices=["auto", "bank"],
                    help="bank = use topics.json (Claude-authored, reliable, default); "
                         "auto = try the free text API first (unreliable), else bank")
    ap.add_argument("--fill-day", action="store_true",
                    help="build every remaining daily slot in one run and hand "
                         "them to YouTube's scheduler (past slots publish now).")
    ap.add_argument("--quiz", nargs="?", const="next", metavar="QUIZ_ID",
                    help="make a Guess the Nightmare quiz instead (next unposted, "
                         "or the given id); pair with --no-upload to preview")
    args = ap.parse_args()

    os.makedirs(RUNS_DIR, exist_ok=True)
    os.makedirs(LOGS_DIR, exist_ok=True)
    if not acquire_lock():
        return
    cleanup_runs()

    if args.quiz:
        import quiz
        state = load_json(STATE_FILE, {"used": []})
        quiz.produce_quiz(state, args, None,
                          None if args.quiz == "next" else args.quiz)
        return

    if not args.fill_day:
        topics = load_json(TOPICS_FILE, [])
        state = load_json(STATE_FILE, {"used": []})
        produce_one(topics, state, args, publish_at=None)
        return

    # fill-day: build only the slots not yet covered today. Reload topics/state
    # between videos so bank-consume + repeat-avoidance stay correct.
    total = len(PUBLISH_SLOTS)
    done = slots_filled_today()
    if done >= total:
        log(f"All {total} slots already scheduled/posted today; nothing to do.")
        return
    log(f"Filling {total - done} of {total} slots for today...")
    for idx in range(done, total):
        publish_at = slot_publish_time(idx)
        log(f"--- slot {idx + 1}/{total} -> publish "
            f"{publish_at or 'now (slot already passed)'}")
        topics = load_json(TOPICS_FILE, [])
        state = load_json(STATE_FILE, {"used": []})
        try:
            check_window(publish_at)  # don't build what can't be posted
            if idx in QUIZ_SLOTS and _quiz_ready(state):
                try:
                    import quiz
                    quiz.produce_quiz(state, args, publish_at)
                    continue
                except (WindowClosed, UploadBlocked, ledger.ClaimFailed):
                    raise
                except Exception as e:  # noqa: BLE001
                    # a quiz problem must never cost the slot
                    log(f"  quiz failed ({e}); making a normal video instead.")
            fill_slot(args, publish_at)
        except WindowClosed as e:
            log(f"{e}; leaving {total - idx} slot(s) empty today.")
            return
        except Exception as e:  # noqa: BLE001
            # stop (next cron run picks up the rest) and exit 1 so the run shows red
            raise RuntimeError(f"slot {idx + 1} failed ({e}); {total - idx} slot(s) "
                               "unfilled, a later catch-up run will retry.") from e


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log(f"ERROR: {e}")
        sys.exit(1)
    finally:
        release_lock()
