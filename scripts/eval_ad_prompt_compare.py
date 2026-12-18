#!/usr/bin/env python
"""Score and compare eval_ad_prompt.py result files.

Applies each variant's cut rule to its saved responses:
  legacy   confidence minus the excerpt-level content_type penalty
  current  confidence, then the category's cut/keep setting
and reports, per episode, how much audio each run would cut and how stable
that is across runs.

Usage:
  uv run python scripts/eval_ad_prompt_compare.py --db SNAPSHOT \
      --min-confidence 0.74 legacy.json current.json
"""

from __future__ import annotations

import argparse
import itertools
import json
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path

LEGACY_PENALTY = {
    "educational/self_promo": 0.25,
    "technical_discussion": 0.25,
    "transition": 0.1,
}
POLICIES = {
    "legacy": None,
    "keep-self": {"self_promo": False, "cross_promo": True, "sponsor": True},
    "cut-all": {"self_promo": True, "cross_promo": True, "sponsor": True},
}


def first_object(raw: str):
    start = raw.find("{")
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i, ch in enumerate(raw[start:], start):
        if esc:
            esc = False
        elif in_str:
            esc = ch == "\\"
            in_str = ch != '"'
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(raw[start : i + 1])
                except ValueError:
                    return None
    return None


def match_segment(offset, segments):
    best, best_diff = None, float("inf")
    for seg in segments:
        diff = abs(seg["start"] - offset)
        contains = seg["start"] <= offset < seg["end"]
        if (contains or diff < 0.5) and diff < best_diff:
            best, best_diff = seg, diff
    return best


def score_file(path, con, min_conf, seg_cache):
    data = json.loads(Path(path).read_text())
    variant = data["variant"]
    policies = ["legacy"] if variant == "legacy" else ["keep-self", "cut-all"]
    cuts = defaultdict(set)  # (policy, post, run) -> segment ids
    category = defaultdict(lambda: defaultdict(int))  # seg id -> category -> n
    parse_fail = 0
    for r in data["results"]:
        post = r["post_id"]
        if post not in seg_cache:
            seg_cache[post] = [
                {"id": sid, "seq": seq, "start": s, "end": e, "text": t}
                for sid, seq, s, e, t in con.execute(
                    "SELECT id, sequence_num, start_time, end_time, text FROM "
                    "transcript_segment WHERE post_id = ? ORDER BY sequence_num",
                    (post,),
                )
            ]
        chunk = [
            s for s in seg_cache[post] if r["first_seq"] <= s["seq"] <= r["last_seq"]
        ]
        obj = first_object(r["raw"] or "")
        if obj is None or not isinstance(obj.get("ad_segments"), list):
            parse_fail += 1
            continue
        penalty = LEGACY_PENALTY.get(obj.get("content_type"), 0.0)
        for pred in obj["ad_segments"]:
            try:
                offset = float(pred["segment_offset"])
                conf = float(pred["confidence"])
            except KeyError, TypeError, ValueError:
                continue
            seg = match_segment(offset, chunk)
            if seg is None:
                continue
            cat = str(pred.get("category") or "sponsor")
            for policy in policies:
                if policy == "legacy":
                    if conf - penalty >= min_conf:
                        cuts[(policy, post, r["run"])].add(seg["id"])
                elif conf >= min_conf and POLICIES[policy].get(cat, True):
                    cuts[(policy, post, r["run"])].add(seg["id"])
            if variant != "legacy" and conf >= min_conf:
                category[seg["id"]][cat] += 1
    runs = sorted({r["run"] for r in data["results"]})
    posts = sorted({r["post_id"] for r in data["results"]})
    return variant, policies, cuts, category, runs, posts, parse_fail


def seconds(ids, segs_by_id):
    return sum(max(0.0, segs_by_id[i]["end"] - segs_by_id[i]["start"]) for i in ids)


def print_stability(scored, segs_by_id, titles, all_posts) -> dict:
    """Per-episode cut time and run-to-run stability; returns majority cuts."""
    majority = {}
    header = (
        f"{'episode':<28}{'policy':<22}{'cut s/run (sd)':>16}"
        f"{'always':>9}{'flaky':>8}{'jaccard':>9}"
    )
    print(header)
    print("-" * len(header))
    for post in all_posts:
        for variant, policies, cuts, _cat, runs, posts, _pf in scored:
            if post not in posts:
                continue
            for policy in policies:
                sets = [cuts[(policy, post, r)] for r in runs]
                per_run = [seconds(s, segs_by_id) for s in sets]
                counts = defaultdict(int)
                for s in sets:
                    for i in s:
                        counts[i] += 1
                always = {i for i, n in counts.items() if n == len(runs)}
                flaky = {i for i, n in counts.items() if n < len(runs)}
                jac = [
                    len(a & b) / len(a | b) if a | b else 1.0
                    for a, b in itertools.combinations(sets, 2)
                ]
                label = f"{variant}/{policy}" if variant != policy else variant
                majority[(label, post)] = (
                    {i for i, n in counts.items() if n * 2 > len(runs)},
                    counts,
                )
                sd = statistics.pstdev(per_run) if len(per_run) > 1 else 0.0
                print(
                    f"{titles.get(post, post)[:26]:<28}{label:<22}"
                    f"{statistics.mean(per_run):>9.0f} ({sd:>4.0f})"
                    f"{seconds(always, segs_by_id):>9.0f}"
                    f"{seconds(flaky, segs_by_id):>8.0f}"
                    f"{statistics.mean(jac):>9.2f}"
                )
        print()
    return majority


def print_majority_diffs(
    majority, scored, segs_by_id, titles, all_posts, samples
) -> None:
    """Segments cut by a majority of runs in one variant but not the other."""
    cat_of = {}
    for variant, _p, _c, cat, *_ in scored:
        if variant != "legacy":
            for sid, counter in cat.items():
                cat_of[sid] = max(counter, key=counter.get)
    labels = sorted({k[0] for k in majority})
    for other in (lab for lab in labels if lab != "legacy"):
        print(f"\n=== majority cuts: legacy vs {other} ===")
        for post in all_posts:
            if ("legacy", post) not in majority or (other, post) not in majority:
                continue
            a, a_counts = majority[("legacy", post)]
            b, b_counts = majority[(other, post)]
            print(
                f"\n{titles.get(post, post)} (post {post}): only legacy "
                f"{seconds(a - b, segs_by_id):.0f}s, "
                f"only {other} {seconds(b - a, segs_by_id):.0f}s"
            )
            for tag, ids, counts in (
                ("-legacy", a - b, b_counts),
                ("+" + other, b - a, a_counts),
            ):
                for sid in sorted(ids, key=lambda i: segs_by_id[i]["start"])[:samples]:
                    s = segs_by_id[sid]
                    print(
                        f"  {tag:<12} {s['start']:>8.1f}s other={counts.get(sid, 0)} "
                        f"cat={cat_of.get(sid, '-'):<11} {s['text'][:110]}"
                    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--min-confidence", type=float, default=0.74)
    ap.add_argument("--diff-samples", type=int, default=12)
    ap.add_argument("files", nargs="+")
    args = ap.parse_args()
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    seg_cache: dict = {}
    scored = [score_file(f, con, args.min_confidence, seg_cache) for f in args.files]
    titles = dict(
        con.execute("SELECT p.id, f.title FROM post p JOIN feed f ON f.id = p.feed_id")
    )
    segs_by_id = {s["id"]: s for segs in seg_cache.values() for s in segs}
    all_posts = sorted({p for s in scored for p in s[5]})

    print(f"min confidence {args.min_confidence}\n")
    for variant, *_rest, parse_fail in scored:
        if parse_fail:
            print(f"[{variant}] {parse_fail} unparseable responses")
    majority = print_stability(scored, segs_by_id, titles, all_posts)
    if any(label == "legacy" for label, _ in majority):
        print_majority_diffs(
            majority, scored, segs_by_id, titles, all_posts, args.diff_samples
        )


if __name__ == "__main__":
    sys.exit(main())
