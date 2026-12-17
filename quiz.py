#!/usr/bin/env python3
""""Guess the Nightmare": a quiz Short mixed in with the normal videos.

Five animals, one extreme close-up each. The narrator gives a clue, a 3-2-1
countdown ticks, then the shot pulls back to the whole animal and its name.
Photos are real, species-accurate iNaturalist photos (CC licences only), so
the answer on screen is the actual animal.

Episodes live in quizzes.json and are never deleted: finished ones are recorded
in state.json ("quizzes_done"), which the workflow already commits.

Called from make_video.py (--fill-day uses QUIZ_SLOTS; --quiz forces one).
"""
import datetime as dt
import os
import shutil

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

import make_video as mv

HERE = os.path.dirname(os.path.abspath(__file__))
QUIZ_FILE = os.path.join(HERE, "quizzes.json")
SERIES = "Guess the Nightmare"
W, H, FPS = mv.W, mv.H, mv.FPS
CLOSE_ZOOM = 2.2       # how far the guess shot is cropped into the photo
COUNTDOWN = 1.5        # 3-2-1, 0.5 s each
REVEAL_HOLD = 0.4      # extra time on the answer after the name is said
QUIZ_RATE = "+12%"      # quizzes are punchier than the fact videos
ACCENT = (255, 214, 10)     # answer yellow
DANGER = (235, 48, 48)      # countdown red
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]
log = mv.log


# --------------------------------------------------------------------------- #
# bank
# --------------------------------------------------------------------------- #
def load_quizzes():
    return mv.load_json(QUIZ_FILE, [])


def next_quiz(state, quiz_id=None):
    """First quiz not yet posted, or None when the quiz bank is used up."""
    quizzes = load_quizzes()
    if quiz_id:
        for q in quizzes:
            if q["id"] == quiz_id:
                return q
        raise SystemExit(f"No quiz with id '{quiz_id}'")
    done = set(state.get("quizzes_done", []))
    for q in quizzes:
        if q["id"] not in done:
            return q
    return None


def has_quiz(state):
    return next_quiz(state) is not None


# --------------------------------------------------------------------------- #
# photos
# --------------------------------------------------------------------------- #
def _font(size):
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size)


def fetch_quiz_photo(query, out_path, min_side=700):
    """Best usable iNaturalist photo for a taxon, at the largest size offered."""
    cands = mv.fetch_inat_photos(query, 6)
    for url, who in cands:
        for size in ("original", "large"):
            try:
                mv.download_photo(url.replace("/large.", f"/{size}."), out_path)
                with Image.open(out_path) as im:
                    if min(im.size) >= min_side:
                        return who
            except Exception as e:  # noqa: BLE001
                log(f"    photo {size} failed ({e})")
    return None


# --------------------------------------------------------------------------- #
# frames (Pillow) -- every overlay is a full 1080x1920 transparent PNG
# --------------------------------------------------------------------------- #
def _cover(im, w, h):
    return ImageOps.fit(im, (w, h), Image.LANCZOS, centering=(0.5, 0.45))


def make_closeup(photo, out):
    """Tight crop into the middle of the photo, upscaled to fill the frame."""
    with Image.open(photo) as im:
        im = im.convert("RGB")
        big = _cover(im, int(W * CLOSE_ZOOM), int(H * CLOSE_ZOOM))
        x0, y0 = (big.width - W) // 2, int((big.height - H) * 0.45)
        big.crop((x0, y0, x0 + W, y0 + H)).save(out)


def make_full(photo, out, top=260, bottom=560):
    """Whole animal fitted between the header and the name, over a blurred fill."""
    with Image.open(photo) as im:
        im = im.convert("RGB")
        bg = _cover(im, W, H).filter(ImageFilter.GaussianBlur(40))
        bg = Image.blend(bg, Image.new("RGB", bg.size, (0, 0, 0)), 0.35)
        box_h = H - top - bottom
        fg = ImageOps.contain(im, (W, box_h), Image.LANCZOS)
        bg.paste(fg, ((W - fg.width) // 2, top + (box_h - fg.height) // 2))
        bg.save(out)


def _wrap(draw, text, font, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _text_block(draw, text, size, center_y, fill=(255, 255, 255), max_w=W - 140,
                stroke=10, upper=False):
    font = _font(size)
    lines = _wrap(draw, text.upper() if upper else text, font, max_w)
    lh = int(size * 1.18)
    y = center_y - lh * len(lines) // 2
    for line in lines:
        draw.text((W // 2, y + lh // 2), line, font=font, fill=fill, anchor="mm",
                  stroke_width=stroke, stroke_fill=(0, 0, 0))
        y += lh


def overlay(path, draw_fn):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(img))
    img.save(path)
    return path


def _badge(d, k):
    """Small series header + progress pill at the top of every quiz shot."""
    d.rounded_rectangle((W // 2 - 150, 120, W // 2 + 150, 200), radius=40,
                        fill=(0, 0, 0, 170))
    d.text((W // 2, 160), f"{k} / 5", font=_font(56), fill=(255, 255, 255),
           anchor="mm")


def _countdown(d, n):
    cx, cy, r = W // 2, 1250, 120
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=DANGER + (235,),
              outline=(0, 0, 0), width=8)
    d.text((cx, cy + 4), str(n), font=_font(170), fill=(255, 255, 255), anchor="mm",
           stroke_width=6, stroke_fill=(0, 0, 0))


# --------------------------------------------------------------------------- #
# ffmpeg pieces
# --------------------------------------------------------------------------- #
def motion_clip(img, out, dur, z_from, z_to, overlays=()):
    """Slow zoom on a still, with timed transparent overlays on top."""
    frames = max(1, round(dur * FPS))
    step = (z_to - z_from) / frames
    z = f"{z_from}+{step:.6f}*on"
    inputs = ["-i", img]
    for png, _, _ in overlays:
        inputs += ["-i", png]
    fc = [f"[0:v]scale={W * 2}:{H * 2}:flags=lanczos,"
          f"zoompan=z='{z}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
          f":s={W}x{H}:fps={FPS},setsar=1[b0]"]
    prev = "[b0]"
    for i, (_, a, b) in enumerate(overlays, 1):
        fc.append(f"{prev}[{i}:v]overlay=0:0:enable='between(t,{a:.3f},{b:.3f})'[b{i}]")
        prev = f"[b{i}]"
    mv.run(["ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc),
            "-map", prev, "-frames:v", str(frames), "-r", str(FPS),
            "-c:v", "libx264", "-preset", mv.PRESET, "-crf", "18",
            "-pix_fmt", "yuv420p", out])


def _sfx(run_dir):
    """Synthesised tick and reveal sting, so no audio assets are needed."""
    tick = os.path.join(run_dir, "tick.wav")
    ding = os.path.join(run_dir, "ding.wav")
    mv.run(["ffmpeg", "-y", "-f", "lavfi", "-i",
            "sine=frequency=1600:duration=0.07", "-af",
            "afade=t=out:st=0.02:d=0.05,volume=0.9", tick])
    mv.run(["ffmpeg", "-y", "-f", "lavfi", "-i",
            "sine=frequency=660:duration=0.6", "-f", "lavfi", "-i",
            "sine=frequency=990:duration=0.6", "-filter_complex",
            "[0][1]amix=inputs=2,afade=t=out:st=0.05:d=0.55,volume=1.4", ding])
    return tick, ding


def mix_audio(run_dir, cues, total, out):
    """Place every (start_s, file, gain) cue on one timeline over the bed."""
    bed = mv.build_audio_bed()
    inputs, fc, labels = [], [], []
    for i, (start, path, gain) in enumerate(cues):
        inputs += ["-i", path]
        ms = max(0, int(start * 1000))
        fc.append(f"[{i}:a]aresample=44100,aformat=channel_layouts=stereo,"
                  f"volume={gain},adelay={ms}|{ms}[c{i}]")
        labels.append(f"[c{i}]")
    b = len(cues)
    inputs += ["-stream_loop", "-1", "-i", bed]
    fc.append(f"[{b}:a]aresample=44100,aformat=channel_layouts=stereo,"
              f"volume=0.12[bed]")
    labels.append("[bed]")
    fc.append(f"{''.join(labels)}amix=inputs={len(labels)}:duration=longest:"
              f"normalize=0,atrim=0:{total:.3f}[a]")
    mv.run(["ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc),
            "-map", "[a]", "-t", f"{total:.3f}", "-c:a", "aac", "-b:a", "192k", out])


# --------------------------------------------------------------------------- #
# build
# --------------------------------------------------------------------------- #
def build_quiz(quiz, number, run_dir):
    """Render the quiz to run_dir/out.mp4. Returns (path, photo credits)."""
    # 1) five animals with usable photos (the sixth item is a spare)
    items, credits = [], []
    for it in quiz["items"]:
        if len(items) == 5:
            break
        k = len(items) + 1
        photo = os.path.join(run_dir, f"photo{k}.jpg")
        log(f"Quiz photo {k}/5: searching iNaturalist...")
        who = fetch_quiz_photo(it["photo_query"], photo)
        if not who:
            log("  no usable photo; trying the spare animal.")
            continue
        items.append(dict(it, photo=photo))
        credits.append(who)
    if len(items) < 5:
        raise RuntimeError(f"only {len(items)} of 5 quiz photos found")

    # 2) narration, one line per beat so the picture can follow it exactly
    def say(text, name):
        raw = os.path.join(run_dir, f"{name}_raw.mp3")
        mv.make_narration(text, raw, rate=QUIZ_RATE)
        # edge-tts pads every line with silence; on 12 short lines that adds
        # up to several dead seconds, so trim both ends
        p = os.path.join(run_dir, f"{name}.m4a")
        trim = "silenceremove=start_periods=1:start_threshold=-45dB"
        mv.run(["ffmpeg", "-y", "-i", raw, "-af",
                f"{trim},areverse,{trim},areverse,apad=pad_dur=0.05",
                "-c:a", "aac", "-b:a", "160k", p])
        return p, mv.ffprobe_duration(p)

    log("Generating quiz narration...")
    intro_txt = f"{quiz['theme'].capitalize()}. Name all five from one close-up."
    intro = say(intro_txt, "intro")
    clues = [say(it["clue"], f"clue{k}")
             for k, it in enumerate(items, 1)]
    names = [say(f"{it['name']}!", f"name{k}") for k, it in enumerate(items, 1)]
    outro = say("How many did you get?", "outro")
    tick, ding = _sfx(run_dir)
    log("  speech (s): intro %.1f, clues %s, names %s, outro %.1f" % (
        intro[1], [round(c[1], 1) for c in clues], [round(n[1], 1) for n in names],
        outro[1]))

    # 3) shots + timeline
    clips, cues, t = [], [], 0.0
    ov = lambda n, fn: overlay(os.path.join(run_dir, f"{n}.png"), fn)  # noqa: E731

    # intro: blurred first close-up behind the title card
    d_intro = max(intro[1] + 0.3, 2.0)
    intro_bg = os.path.join(run_dir, "intro_bg.png")
    make_closeup(items[0]["photo"], intro_bg)
    with Image.open(intro_bg) as im:
        im.filter(ImageFilter.GaussianBlur(28)).save(intro_bg)
    card = ov("intro_card", lambda d: (
        _text_block(d, SERIES, 70, 560, fill=ACCENT, upper=True),
        _text_block(d, f"#{number}", 90, 680, fill=ACCENT),
        _text_block(d, quiz["theme"], 120, 960, upper=True),
        _text_block(d, "Name all 5 from one close-up", 72, 1290)))
    clips.append(("intro.mp4", intro_bg, d_intro, 1.0, 1.06, [(card, 0, d_intro)]))
    cues.append((0.1, intro[0], 1.0))
    t += d_intro

    for k, it in enumerate(items, 1):
        close = os.path.join(run_dir, f"close{k}.png")
        full = os.path.join(run_dir, f"full{k}.png")
        make_closeup(it["photo"], close)
        make_full(it["photo"], full)
        clue_p, clue_d = clues[k - 1]
        name_p, name_d = names[k - 1]

        # guess shot: clue line, then 3-2-1
        cd_start = clue_d + 0.15
        d_guess = cd_start + COUNTDOWN
        head = ov(f"head{k}", lambda d, k=k: _badge(d, k))
        clue_ov = ov(f"clue{k}", lambda d, it=it: _text_block(
            d, it["clue"], 76, 1640))
        q_ov = ov(f"q{k}", lambda d: _text_block(d, "?", 260, 1250, fill=ACCENT))
        nums = [ov(f"cd{k}_{n}", lambda d, n=n: _countdown(d, n)) for n in (3, 2, 1)]
        overlays = [(head, 0, d_guess), (clue_ov, 0, d_guess), (q_ov, 0, cd_start)]
        for j, png in enumerate(nums):
            a = cd_start + j * COUNTDOWN / 3
            overlays.append((png, a, a + COUNTDOWN / 3 - 0.001))
            cues.append((t + a, tick, 0.8))
        clips.append((f"guess{k}.mp4", close, d_guess, 1.12, 1.0, overlays))
        cues.append((t + 0.15, clue_p, 1.0))
        t += d_guess

        # reveal shot: whole animal + its name
        d_rev = name_d + 0.15 + REVEAL_HOLD
        name_ov = ov(f"name{k}", lambda d, it=it, k=k: (
            _badge(d, k), _text_block(d, it["name"], 120, 1520, fill=ACCENT,
                                      upper=True, stroke=12)))
        clips.append((f"reveal{k}.mp4", full, d_rev, 1.0, 1.05, [(name_ov, 0, d_rev)]))
        cues.append((t, ding, 0.7))
        cues.append((t + 0.15, name_p, 1.0))
        t += d_rev

    # outro: last animal, blurred, with the comment prompt
    d_out = outro[1] + 0.9
    out_bg = os.path.join(run_dir, "outro_bg.png")
    with Image.open(os.path.join(run_dir, "full5.png")) as im:
        im.filter(ImageFilter.GaussianBlur(24)).save(out_bg)
    out_card = ov("outro_card", lambda d: (
        _text_block(d, "How many did you get?", 110, 860, upper=True),
        _text_block(d, "Comment your score", 80, 1150, fill=ACCENT)))
    clips.append(("outro.mp4", out_bg, d_out, 1.0, 1.04, [(out_card, 0, d_out)]))
    cues.append((t + 0.1, outro[0], 1.0))
    t += d_out

    # 4) render, join, mix, grade
    log(f"Rendering {len(clips)} quiz shots ({t:.1f}s)...")
    with open(os.path.join(run_dir, "concat.txt"), "w", encoding="utf-8") as f:
        for name, img, dur, z0, z1, ovs in clips:
            motion_clip(img, os.path.join(run_dir, name), dur, z0, z1, ovs)
            f.write(f"file '{name}'\n")
    mv.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "concat.txt",
            "-c", "copy", "visuals.mp4"], cwd=run_dir)
    mix_audio(run_dir, cues, t, os.path.join(run_dir, "audio.m4a"))
    mv.run(["ffmpeg", "-y", "-i", "visuals.mp4", "-i", "audio.m4a",
            "-vf", "eq=contrast=1.08:saturation=1.15,vignette=angle=PI/7",
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", mv.PRESET,
            "-crf", "20", "-c:a", "copy", "-t", f"{t:.3f}",
            "-movflags", "+faststart", "out.mp4"], cwd=run_dir)
    return os.path.join(run_dir, "out.mp4"), credits


def quiz_topic(quiz, number, credits):
    """Upload metadata in the same shape make_video.upload() expects."""
    title = f"{quiz['headline']} | {SERIES} #{number}"
    names = "; ".join(dict.fromkeys(c for c in credits if c))
    desc = (f"{SERIES} #{number}: five creatures, one close-up each. Say your "
            "answer before the countdown ends, then comment your score. "
            "A new quiz every day.\n\n#animals #quiz #nature #wildlife"
            f"\n\nPhotos: {names} (iNaturalist, CC licensed)")
    return {"id": quiz["id"], "subject": quiz["id"], "title": title,
            "description": desc, "tags": quiz.get("tags", [])}


def produce_quiz(state, args, publish_at, quiz_id=None):
    """Build and (unless --no-upload) upload one quiz. Mirrors produce_one()."""
    day = dt.datetime.now(mv.TZ).date().isoformat()
    quiz = next_quiz(state, quiz_id)
    if quiz is None:
        raise RuntimeError("quiz bank is used up")
    number = len(state.get("quizzes_done", [])) + 1
    log(f"Quiz: {quiz['id']} (#{number})")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = os.path.join(mv.RUNS_DIR, f"{stamp}-{quiz['id']}")
    os.makedirs(run_dir, exist_ok=True)

    video, credits = build_quiz(quiz, number, run_dir)
    topic = quiz_topic(quiz, number, credits)
    log(f"Quiz video ready: {video}")
    if args.no_upload:
        log(f"--no-upload set; skipping upload. Files kept in {run_dir}")
        return video
    if publish_at:
        log(f"Uploading quiz (scheduled for {publish_at})...")
        url = mv.upload(video, topic, "private", publish_at=publish_at)
        privacy = "scheduled"
    else:
        url = mv.upload(video, topic, args.privacy)
        privacy = args.privacy
    log(f"UPLOADED: {mv.safe(url)}")
    state.setdefault("quizzes_done", []).append(quiz["id"])
    mv.save_json(mv.STATE_FILE, state)
    mv.append_history(quiz["id"], url, privacy, day)
    shutil.rmtree(run_dir, ignore_errors=True)
    log("Done. Quiz recorded; run files deleted.")
    return video
