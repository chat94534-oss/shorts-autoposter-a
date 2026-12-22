#!/usr/bin/env python3
"""Check topics.json and quizzes.json before a refill is committed.

    python check_bank.py

Errors (exit 1): broken entries, ids used twice or already posted, a topic with
the same photo search as a posted one (same animal, same shots), and scripts
that retell a posted fact. Warnings are pairs that are close enough to read.
"""
import collections
import itertools
import json
import math
import re
import sys

import ledger

TOPIC_FIELDS = ("id", "photo_query", "title", "description", "tags", "script",
                "captions", "image_prompts")
REPEAT = 0.42   # word overlap at which two scripts tell the same story
SIMILAR = 0.30
FACTS_PER_DAY, QUIZZES_PER_DAY = 3, 1


def _words(topic):
    return set(re.findall(r"[a-z]{3,}", f"{topic['title']} {topic['script']}".lower()))


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower().replace("#shorts", "")).strip()


def check(topics, quizzes, posted, used_ids, quizzes_done):
    errors, warnings = [], []
    for kind, items in (("topic", topics), ("quiz", quizzes)):
        for i, n in collections.Counter(x.get("id") for x in items).items():
            if n > 1:
                errors.append(f"{kind} id '{i}' is in the bank {n} times")

    good = []
    for t in topics:
        missing = [f for f in TOPIC_FIELDS if not t.get(f)]
        if missing:
            errors.append(f"topic '{t.get('id')}' has no {', '.join(missing)}")
            continue
        good.append(t)
        if t["id"].lower() in used_ids:
            errors.append(f"topic '{t['id']}' was already posted")
        if not 50 <= len(t["script"].split()) <= 85:
            warnings.append(f"topic '{t['id']}' script is {len(t['script'].split())} "
                            "words (target 65-75)")

    for q in quizzes:
        items = q.get("items") or []
        if not q.get("id") or not q.get("theme") or not q.get("headline"):
            errors.append(f"quiz '{q.get('id')}' has no id, theme or headline")
        if len(items) < 5 or any(not i.get(k) for i in items
                                 for k in ("name", "photo_query", "clue")):
            errors.append(f"quiz '{q.get('id')}' needs 5+ items with name, "
                          "photo_query and clue")
    animals = collections.defaultdict(set)
    for q in quizzes:
        for i in q.get("items") or []:
            animals[_norm(i.get("photo_query", ""))].add(q.get("id"))
    for a, where in animals.items():
        if len(where) > 1:
            errors.append(f"animal '{a}' is in quizzes {', '.join(sorted(where))}")

    old = [p for p in posted if p.get("script")]
    entries = [(True, t) for t in good] + [(False, p) for p in old]
    words = [_words(t) for _, t in entries]
    df = collections.Counter(w for s in words for w in s)
    size = [sum(math.log(len(entries) / df[w]) for w in s) for s in words]
    for a, b in itertools.combinations(range(len(entries)), 2):
        (new_a, ta), (new_b, tb) = entries[a], entries[b]
        if not (new_a or new_b) or ta["id"] == tb["id"]:
            continue
        where = f"'{ta['id']}' and {'' if new_b else 'posted '}'{tb['id']}'"
        if ta["photo_query"] and _norm(ta["photo_query"]) == _norm(tb["photo_query"]):
            errors.append(f"{where} use the same photo search")
        if _norm(ta["title"]) == _norm(tb["title"]):
            errors.append(f"{where} have the same title")
        shared = sum(math.log(len(entries) / df[w]) for w in words[a] & words[b])
        score = shared / (min(size[a], size[b]) or 1)
        if score >= REPEAT:
            errors.append(f"{where} tell the same story ({score:.2f})")
        elif score >= SIMILAR:
            warnings.append(f"{where} are similar ({score:.2f}); read both")

    left_t = sum(t["id"].lower() not in used_ids for t in good)
    left_q = sum(q.get("id") not in quizzes_done for q in quizzes)
    return errors, warnings, left_t, left_q


def main():
    def load(name):
        with open(ledger._path(name), encoding="utf-8") as f:
            return json.load(f)

    state = load(ledger.STATE)
    errors, warnings, left_t, left_q = check(
        load(ledger.TOPICS), load("quizzes.json"), load(ledger.POSTED),
        ledger.posted_ids(), set(state.get("quizzes_done", [])))
    for w in warnings:
        print("warning:", w)
    for e in errors:
        print("ERROR:", e)
    print(f"{left_t} topics ({left_t / FACTS_PER_DAY:.0f} days), "
          f"{left_q} quizzes ({left_q / QUIZZES_PER_DAY:.0f} days), {len(errors)} errors")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
