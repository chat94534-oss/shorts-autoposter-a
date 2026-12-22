#!/usr/bin/env python3
"""What has been posted, and the rule that nothing is posted twice.

A video is CLAIMED before it is uploaded: the topic leaves the bank and its
history row is pushed to the live branch first. If that push fails, nothing is
uploaded. So a stale checkout, two overlapping runs, or a run that dies right
after the upload can never post the same topic or quiz again. The worst case is
a skipped topic, not a repeat.

In CI (CLAIM_PUSH=1) each change is applied to a fresh copy of the live branch,
so an edit made meanwhile (the weekly refill) is kept, not overwritten.
"""
import csv
import json
import os
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TOPICS = "topics.json"
STATE = "state.json"
HISTORY = os.path.join("logs", "history.csv")
POSTED = "posted.json"
FILES = [TOPICS, STATE, HISTORY, POSTED]
UNCONFIRMED = "unconfirmed"  # upload outcome unknown: never retried, slot refilled


class AlreadyPosted(RuntimeError):
    """The topic or quiz was posted (or claimed) before."""


class ClaimFailed(RuntimeError):
    """The claim could not be saved, so the video must not be uploaded."""


def _path(name):
    return os.path.join(HERE, name)


def _load(name, default):
    if not os.path.exists(_path(name)):
        return default
    with open(_path(name), encoding="utf-8") as f:
        return json.load(f)


def _save(name, data):
    tmp = _path(name) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, _path(name))


def _rows():
    if not os.path.exists(_path(HISTORY)):
        return []
    with open(_path(HISTORY), newline="", encoding="utf-8") as f:
        return [r for r in csv.reader(f) if len(r) >= 3 and r[0] != "date"]


def _save_rows(rows):
    os.makedirs(os.path.dirname(_path(HISTORY)), exist_ok=True)
    tmp = _path(HISTORY) + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "topic_id", "privacy"])
        w.writerows(rows)
    os.replace(tmp, _path(HISTORY))


def posted_ids():
    """Every topic and quiz id ever posted, from all the records we keep."""
    state = _load(STATE, {})
    ids = {r[1] for r in _rows()}
    ids.update(state.get("subjects", []))
    ids.update(state.get("quizzes_done", []))
    return {i.lower() for i in ids}


def _git(*args, check=True):
    p = subprocess.run(["git", *args], cwd=HERE, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise ClaimFailed(f"git {args[0]} failed: {p.stderr.strip()[-300:]}")
    return p


def _commit(change, tries=5, wait=4):
    """Apply change() to the newest records and save them.

    change() edits the files on disk, and may raise to refuse. It is re-run
    from scratch on the newest copy if another push gets in first.
    """
    if os.environ.get("CLAIM_PUSH") != "1":
        change()
        return
    branch = os.environ.get("GITHUB_REF_NAME") or "main"
    last, sent = None, None
    for attempt in range(1, tries + 1):
        try:
            _git("fetch", "-q", "origin", branch)
            if sent and _git("merge-base", "--is-ancestor", sent, "FETCH_HEAD",
                             check=False).returncode == 0:
                return  # the last push did land; only its reply got lost
            _git("reset", "-q", "--hard", "FETCH_HEAD")
            change()
            _git("add", *[f for f in FILES if os.path.exists(_path(f))])
            if _git("diff", "--cached", "--quiet", check=False).returncode == 0:
                return
            stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime())
            _git("commit", "-q", "-m", f"state: {stamp} UTC [skip ci]")
            sent = _git("rev-parse", "HEAD").stdout.strip()
            _git("push", "-q", "origin", f"HEAD:{branch}")
            return
        except ClaimFailed as e:
            last = e
            if attempt < tries:
                time.sleep(wait * attempt)
    # drop the unsaved commit, so nothing later mistakes it for a real claim
    _git("reset", "-q", "--hard", "FETCH_HEAD", check=False)
    raise ClaimFailed(f"could not save the claim after {tries} tries ({last})")


def claim(topic, day, privacy, photos=(), quiz=False):
    """Record topic as posted. Raises, and so blocks the upload, if it can't."""
    tid = topic["id"]

    def change():
        if tid.lower() in posted_ids():
            raise AlreadyPosted(f"'{tid}' was already posted; not uploading it again")
        state = _load(STATE, {})
        if quiz:
            state.setdefault("quizzes_done", []).append(tid)
        else:
            state.setdefault("subjects", []).append(tid)
            subject = topic.get("subject")
            if subject and subject.lower() not in {s.lower() for s in state["subjects"]}:
                state["subjects"].append(subject)
            bank = _load(TOPICS, [])
            _save(TOPICS, [t for t in bank if t.get("id") != tid])
            posted = _load(POSTED, [])
            entry = {k: topic.get(k, "") for k in ("id", "photo_query", "title", "script")}
            entry["photo_query"] = entry["photo_query"] or tid.replace("-", " ")
            posted.append(entry)
            _save(POSTED, posted)
        seen = state.setdefault("photos_used", [])
        seen.extend(p for p in photos if p not in seen)
        _save(STATE, state)
        _save_rows(_rows() + [[day, tid, privacy]])

    _commit(change)


def release(topic, day, privacy, quiz=False):
    """Undo a claim. Only for an upload that certainly made no video."""
    tid = topic["id"]

    def change():
        rows = _rows()
        if [day, tid, privacy] in rows:
            rows.remove([day, tid, privacy])
        _save_rows(rows)
        state = _load(STATE, {})
        key = "quizzes_done" if quiz else "subjects"
        drop = {tid} if quiz else {tid, topic.get("subject")}
        state[key] = [x for x in state.get(key, []) if x not in drop]
        _save(STATE, state)
        if not quiz:
            _save(POSTED, [p for p in _load(POSTED, []) if p["id"] != tid])
            bank = _load(TOPICS, [])
            if all(t["id"] != tid for t in bank):
                _save(TOPICS, [topic] + bank)

    _commit(change)


def mark_unconfirmed(tid, day, privacy):
    """Upload outcome unknown: keep the claim, but let another video fill the slot."""
    def change():
        _save_rows([[d, i, UNCONFIRMED] if [d, i, p] == [day, tid, privacy]
                    else [d, i, p] for d, i, p in _rows()])

    _commit(change)


def defer(tid):
    """Move a topic that can't be built to the back, so it can't block the queue."""
    def change():
        bank = _load(TOPICS, [])
        _save(TOPICS, [t for t in bank if t["id"] != tid]
              + [t for t in bank if t["id"] == tid])

    _commit(change)
