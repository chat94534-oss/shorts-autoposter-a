"""Proof that a topic or quiz can't be posted twice.

Each test runs the real make_video.py --fill-day in real git clones of a throwaway
"GitHub" repository. Only the slow or outside parts are faked: rendering, the
YouTube upload (it writes to a list instead) and the clock.

    python -m unittest discover -s tests
"""
import collections
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODE = ("make_video.py", "quiz.py", "ledger.py")

DRIVER = r'''
import datetime as dt, json, os, subprocess, sys
sys.path.insert(0, os.getcwd())
import ledger, make_video as mv, quiz
ledger.time.sleep = lambda s: None
opt = json.loads(os.environ["OPT"])
fixed = dt.datetime.fromisoformat(opt["now"]).replace(tzinfo=mv.TZ)
mv.now = lambda: fixed

def build(topic, run_dir):
    if topic["id"] in opt.get("broken", []):
        raise RuntimeError("can't render")
    return "out.mp4", ["someone"], ["pexels-" + topic["id"]]

def upload(video, topic, privacy, publish_at=None):
    if opt.get("refuse"):
        raise mv.UploadRejected("HttpError 400")
    with open(opt["uploads"], "a") as f:
        f.write(topic["id"] + "\n")
    if topic["id"] in opt.get("lost_reply", []):
        raise RuntimeError("connection reset")
    if topic["id"] == opt.get("die_after"):
        os._exit(9)          # the runner is killed right after the upload
    return "https://youtu.be/x"

mv.build_fact, mv.upload = build, upload
quiz.build_quiz = lambda q, n, d: ("out.mp4", ["someone"], ["inat-" + q["id"]])
sys.argv = ["make_video.py", "--fill-day"]
try:
    mv.main()
except Exception as e:
    print("RUN FAILED:", e)
    sys.exit(1)
finally:
    mv.release_lock()
'''


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


class NoRepeats(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.origin = os.path.join(self.dir, "origin.git")
        self.uploads = os.path.join(self.dir, "uploads.txt")
        git(self.dir, "init", "-q", "--bare", "-b", "main", self.origin)
        seed = self.clone("seed")
        for name in CODE:
            shutil.copy(os.path.join(ROOT, name), seed)
        shutil.copy(os.path.join(ROOT, ".gitignore"), seed)
        self.write(seed, "topics.json", [self.topic(f"t{i}") for i in range(12)])
        self.write(seed, "quizzes.json", [{"id": f"quiz-{i}", "headline": "h", "theme": "t"}
                                          for i in range(3)])
        self.write(seed, "state.json", {"subjects": ["old"], "quizzes_done": []})
        os.makedirs(os.path.join(seed, "logs"))
        with open(os.path.join(seed, "logs", "history.csv"), "w") as f:
            f.write("date,topic_id,privacy\n2026-12-01,old,public\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "seed")
        git(seed, "push", "-q", "origin", "HEAD:main")

    @staticmethod
    def topic(tid):
        return {"id": tid, "photo_query": tid, "title": tid, "description": "d",
                "tags": ["x"], "script": tid}

    @staticmethod
    def write(repo, name, data):
        with open(os.path.join(repo, name), "w") as f:
            json.dump(data, f, indent=2)

    def clone(self, name):
        path = os.path.join(self.dir, name)
        subprocess.run(["git", "clone", "-q", self.origin, path], check=True,
                       capture_output=True)
        git(path, "config", "user.name", "test")
        git(path, "config", "user.email", "test@example.invalid")
        return path

    def run_day(self, repo, now="2026-12-22T09:00", **opt):
        env = dict(os.environ, CLAIM_PUSH="1", GITHUB_REF_NAME="main",
                   OPT=json.dumps(dict(opt, now=now, uploads=self.uploads)))
        return subprocess.run([sys.executable, "-c", DRIVER], cwd=repo, env=env,
                              capture_output=True, text=True)

    def posted(self):
        if not os.path.exists(self.uploads):
            return []
        with open(self.uploads) as f:
            return f.read().split()

    def live(self, name):
        return git(self.origin, "show", f"main:{name}")

    def assert_no_repeats(self):
        twice = {k: n for k, n in collections.Counter(self.posted()).items() if n > 1}
        self.assertEqual(twice, {})

    def test_normal_day_then_catch_up(self):
        r = self.run_day(self.clone("a"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.posted(), ["t0", "t1", "quiz-0", "t2"])
        self.run_day(self.clone("b"))
        self.assertEqual(len(self.posted()), 4)
        self.assertIn("pexels-t0", json.loads(self.live("state.json"))["photos_used"])

    def test_queued_run_with_old_checkout(self):
        """The Final Seconds bug: a second run holding the bank from before the first."""
        first, stale = self.clone("a"), self.clone("b")
        self.run_day(first)
        self.run_day(stale)
        self.assertGreaterEqual(len(self.posted()), 4)
        self.assert_no_repeats()

    def test_no_upload_when_the_claim_cannot_be_saved(self):
        repo = self.clone("a")
        hook = os.path.join(self.origin, "hooks", "pre-receive")
        with open(hook, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(hook, 0o755)
        r = self.run_day(repo)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.posted(), [])

    def test_killed_right_after_upload(self):
        self.run_day(self.clone("a"), die_after="t0")
        self.run_day(self.clone("b"))
        self.assertEqual(self.posted().count("t0"), 1)
        self.assert_no_repeats()

    def test_upload_whose_reply_was_lost(self):
        r = self.run_day(self.clone("a"), lost_reply=["t0"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.run_day(self.clone("b"))
        self.assert_no_repeats()
        self.assertIn("t0,unconfirmed", self.live("logs/history.csv"))

    def test_refill_during_a_run_is_kept_and_cannot_bring_a_topic_back(self):
        run, refill = self.clone("a"), self.clone("refill")
        self.run_day(run)
        git(refill, "pull", "-q", "origin", "main")
        bank = json.loads(self.live("topics.json"))
        self.write(refill, "topics.json", [self.topic("t0")] + bank + [self.topic("new")])
        git(refill, "commit", "-qam", "refill")
        git(refill, "push", "-q", "origin", "HEAD:main")
        # `run` still has the old bank on disk
        self.run_day(run, now="2026-12-23T09:00")
        self.assert_no_repeats()
        self.assertEqual(len(self.posted()), 8)
        self.assertIn("new", [t["id"] for t in json.loads(self.live("topics.json"))])

    def test_refused_upload_gives_the_topic_back(self):
        r = self.run_day(self.clone("a"), refuse=True)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(json.loads(self.live("topics.json"))), 12)
        self.assertNotIn("2026-12-22", self.live("logs/history.csv"))
        self.run_day(self.clone("b"))
        self.assertEqual(len(self.posted()), 4)

    def test_one_broken_topic_does_not_block_the_day(self):
        r = self.run_day(self.clone("a"), broken=["t0"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.posted(), ["t1", "t2", "quiz-0", "t3"])
        self.assertEqual(json.loads(self.live("topics.json"))[-1]["id"], "t0")

    def test_nothing_goes_public_at_night(self):
        for now in ("2026-12-22T21:31", "2026-12-22T23:50"):
            r = self.run_day(self.clone(now[-2:]), now=now)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.posted(), [])


class Beds(unittest.TestCase):
    def test_every_background_sound_builds(self):
        """The Dec 18-21 failures: one of the three sounds could not be made."""
        if not shutil.which("ffmpeg"):
            self.skipTest("no ffmpeg")
        sys.path.insert(0, ROOT)
        import make_video as mv
        with tempfile.TemporaryDirectory() as d:
            mv.ASSETS_DIR, mv.BED_FILE = d, os.path.join(d, "bed_wind.m4a")
            for name, (color, chain) in mv.BEDS.items():
                mv.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"anoisesrc=color={color}:sample_rate=44100:duration=1",
                        "-af", chain, os.path.join(d, f"{name}.m4a")])
            mv.BEDS = dict(mv.BEDS, deep=("brown", "tremolo=f=0.07:d=0.6"))
            self.assertEqual(mv.build_audio_bed("deep"), mv.BED_FILE)


if __name__ == "__main__":
    unittest.main()
