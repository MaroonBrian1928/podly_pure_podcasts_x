#!/usr/bin/env python
"""Replay stored ad-classification chunks through a prompt variant.

For each episode, takes the transcript excerpts its latest classification run
sent to the LLM and re-sends them --runs times. Raw responses are saved so
scoring rules can be applied afterwards (see eval_ad_prompt_compare.py).

Variants:
  legacy   the stored user prompt verbatim, with --legacy-system-prompt
  current  user prompt rebuilt by this checkout's code, with its system prompt

Usage:
  uv run python scripts/eval_ad_prompt.py --db SNAPSHOT --variant current \
      --posts 1,2,3 --runs 5 --out results.json
Requires LLM_API_KEY. Point --db at a copy of the database.
--dry-run prints the prompts instead, without a key or any model call.
--speaker-roles tags voices with their role in the show's earlier episodes, as
PODLY_SPEAKER_REGULARS_PROMPT_ENABLED and PODLY_SPEAKER_AD_VOICES_PROMPT_ENABLED
do. Shows with voiceprints switched off get no roles.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

TRANSCRIPT_LINE = re.compile(r"^\[(TRANSCRIPT START|-?\d)")
AUDIO_TAG_LINE = re.compile(r"^\[-?[\d.]+\] \[(MUSIC|SILENCE|NOENERGY)\]")
SPEAKER_TAG = re.compile(r"\[speaker=[^\]]*\]")
SPEAKER_PREFIX = re.compile(
    r"^(\[[^\]]+\])\[speaker=([^\]]*?)(?: (?:regular|ad-voice))?\]", re.MULTILINE
)
SPEAKER_ROLE_CHOICES = {
    "none": (),
    "regulars": ("regular",),
    "ad-voices": ("ad-voice",),
    "both": ("regular", "ad-voice"),
}


def strip_audio_cues(body: str) -> str:
    """Drop INA tag lines and speaker labels, as an install without them sends."""
    return "\n".join(
        SPEAKER_TAG.sub("", line)
        for line in body.splitlines()
        if not AUDIO_TAG_LINE.match(line)
    )


def latest_chunks(con: sqlite3.Connection, post_id: int, model: str):
    rows = con.execute(
        "SELECT id, first_segment_sequence_num, last_segment_sequence_num, prompt "
        "FROM model_call WHERE post_id = ? AND model_name = ? AND status = 'success' "
        "AND first_segment_sequence_num >= 0 AND (prompt LIKE 'You are analyzing \"%' "
        "OR prompt LIKE 'Podcast: \"%') "
        "ORDER BY id",
        (post_id, model),
    ).fetchall()
    by_range = {}
    for row in rows:
        by_range[(row[1], row[2])] = row
    return sorted(by_range.values(), key=lambda r: r[1])


def transcript_body(stored_prompt: str) -> str:
    lines = stored_prompt.splitlines()
    for i, line in enumerate(lines):
        if TRANSCRIPT_LINE.match(line):
            return "\n".join(lines[i:])
    raise ValueError("no transcript lines in stored prompt")


def _body(stored_prompt: str, strip: bool) -> str:
    body = transcript_body(stored_prompt)
    return strip_audio_cues(body) if strip else body


def build_legacy_prompts(con, post_id: int, chunks, *, strip: bool, template_path):
    if template_path is None:
        if not strip:
            return [c[3] for c in chunks]
        return [
            "\n".join(
                line
                for line in strip_audio_cues(c[3]).splitlines()
                if not line.startswith("Speaker context:")
            )
            for c in chunks
        ]
    from jinja2 import Template

    title, description = con.execute(
        "SELECT title, description FROM post WHERE id = ?", (post_id,)
    ).fetchone()
    template = Template(template_path.read_text())
    return [
        template.render(
            podcast_title=title,
            podcast_topic=description or "",
            transcript=_body(c[3], strip),
        )
        for c in chunks
    ]


def load_speaker_roles(db_path: Path, post_id: int, choice: str) -> dict[str, str]:
    """Roles from the snapshot, treating voiceprints as on by default."""
    wanted = SPEAKER_ROLE_CHOICES[choice]
    if not wanted:
        return {}
    from flask import Flask

    from app.extensions import db
    from app.models import Post
    from app.speaker_roles import compute_speaker_roles
    from podcast_processor.voiceprints import feed_voiceprints_enabled

    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = (
        f"sqlite:///file:{db_path.resolve()}?mode=ro&uri=true"
    )
    db.init_app(app)
    with app.app_context():
        post = db.session.get(Post, post_id)
        if post is None or not feed_voiceprints_enabled(post.feed, True):
            return {}
        roles = compute_speaker_roles(post_id)
    return {label: role for label, role in roles.items() if role in wanted}


def tag_speaker_lines(body: str, speaker_roles: dict[str, str]) -> str:
    """Give stored transcript lines these roles, dropping any stored ones."""
    from podcast_processor.prompt import speaker_tag

    return SPEAKER_PREFIX.sub(
        lambda m: m.group(1) + speaker_tag(m.group(2), speaker_roles), body
    )


def build_current_prompts(
    con, post_id: int, chunks, *, strip: bool, system_path, speaker_roles=None
):
    from jinja2 import Template

    from podcast_processor.ad_prompt_context import (
        AdLine,
        build_prompt_context,
        sponsor_names_from_ad_lines,
    )
    from podcast_processor.prompt import build_speaker_context_for_prompt
    from podcast_processor.transcribe import Segment

    system = (system_path or SRC / "system_prompt.txt").read_text()
    template = Template((SRC / "user_prompt.jinja").read_text())
    feed_id, title, description, release = con.execute(
        "SELECT feed_id, title, description, release_date FROM post WHERE id = ?",
        (post_id,),
    ).fetchone()
    feed = con.execute(
        "SELECT title, description, author, rss_url FROM feed WHERE id = ?", (feed_id,)
    ).fetchone()
    recent = [
        r[0]
        for r in con.execute(
            "SELECT id FROM post WHERE feed_id = ? AND id != ? AND release_date < ? "
            "AND processed_audio_path IS NOT NULL ORDER BY release_date DESC LIMIT 20",
            (feed_id, post_id, release),
        )
    ]
    lines = []
    if recent:
        marks = ",".join("?" * len(recent))
        lines = [
            AdLine(post_id=pid, feed_id=feed_id, text=text)
            for pid, text in con.execute(
                f"SELECT t.post_id, t.text FROM transcript_segment t JOIN identification i "
                f"ON i.transcript_segment_id = t.id WHERE i.label = 'ad' AND t.post_id IN ({marks})",
                recent,
            )
        ]
    sponsors = sponsor_names_from_ad_lines(
        lines, feed_title=feed[0], feed_author=feed[2], feed_rss_url=feed[3]
    )
    segments = [
        Segment(start=s, end=e, text=t, speaker_label=sp)
        for s, e, t, sp in con.execute(
            "SELECT start_time, end_time, text, speaker_label FROM transcript_segment "
            "WHERE post_id = ? ORDER BY sequence_num",
            (post_id,),
        )
    ]
    context = build_prompt_context(
        feed_title=feed[0],
        feed_description=feed[1],
        episode_title=title,
        episode_description=description,
        known_sponsors=sponsors,
        feed_hint=None,
    )
    speaker_roles = speaker_roles or {}
    speaker_context = (
        "" if strip else build_speaker_context_for_prompt(segments, speaker_roles)
    )
    prompts = [
        template.render(
            **context,
            speaker_context=speaker_context,
            transcript=tag_speaker_lines(_body(chunk[3], strip), speaker_roles),
        )
        for chunk in chunks
    ]
    return system, prompts


async def call_model(sem, model, system, user, max_tokens, timeout):
    import litellm

    async with sem:
        for attempt in range(4):
            try:
                resp = await litellm.acompletion(
                    model=model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    max_completion_tokens=max_tokens,
                    response_format={"type": "json_object"},
                    timeout=timeout,
                    api_key=os.environ["LLM_API_KEY"],
                )
                return resp.choices[0].message.content or "", None
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(5 * (attempt + 1))
        return "", err


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--variant", required=True, choices=["legacy", "current"])
    ap.add_argument("--legacy-system-prompt", type=Path)
    ap.add_argument(
        "--legacy-user-template",
        type=Path,
        help="render this template instead of sending the stored user prompt",
    )
    ap.add_argument(
        "--system-prompt", type=Path, help="system prompt for the current variant"
    )
    ap.add_argument(
        "--strip-audio-cues",
        action="store_true",
        help="remove INA tags, speaker labels and the speaker summary",
    )
    ap.add_argument(
        "--speaker-roles",
        choices=list(SPEAKER_ROLE_CHOICES),
        default="none",
        help="tag voices with their role (current variant only)",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="print the prompts and exit without calling a model",
    )
    ap.add_argument("--posts", required=True)
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--model", default="gpt-6-luna")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--max-tokens", type=int, default=16000)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--out", type=Path, help="required unless --dry-run")
    args = ap.parse_args()
    if args.out is None and not args.dry_run:
        ap.error("--out is required unless --dry-run is given")
    if args.speaker_roles != "none" and args.variant != "current":
        ap.error("--speaker-roles needs --variant current")
    if args.speaker_roles != "none" and args.strip_audio_cues:
        ap.error("--speaker-roles can't be used with --strip-audio-cues")

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    sem = asyncio.Semaphore(args.concurrency)
    jobs = []
    prompts_by_post = {}
    for post_id in (int(p) for p in args.posts.split(",")):
        chunks = latest_chunks(con, post_id, args.model)
        if not chunks:
            print(f"post {post_id}: no stored chunks, skipped", flush=True)
            continue
        if args.variant == "legacy":
            system = args.legacy_system_prompt.read_text()
            prompts = build_legacy_prompts(
                con,
                post_id,
                chunks,
                strip=args.strip_audio_cues,
                template_path=args.legacy_user_template,
            )
        else:
            system, prompts = build_current_prompts(
                con,
                post_id,
                chunks,
                strip=args.strip_audio_cues,
                system_path=args.system_prompt,
                speaker_roles=load_speaker_roles(args.db, post_id, args.speaker_roles),
            )
        prompts_by_post[post_id] = {"system": system, "user": prompts}
        for run in range(args.runs):
            for chunk, prompt in zip(chunks, prompts, strict=True):
                jobs.append((post_id, run, chunk[1], chunk[2], system, prompt))

    if args.dry_run:
        for post_id, built in prompts_by_post.items():
            print(f"=== post {post_id} system ===\n{built['system']}")
            for number, prompt in enumerate(built["user"], start=1):
                print(f"=== post {post_id} chunk {number} ===\n{prompt}")
        return

    print(f"{len(jobs)} calls", flush=True)
    t0 = time.time()

    async def one(job):
        post_id, run, first, last, system, prompt = job
        raw, err = await call_model(
            sem, args.model, system, prompt, args.max_tokens, args.timeout
        )
        return {
            "post_id": post_id,
            "run": run,
            "first_seq": first,
            "last_seq": last,
            "raw": raw,
            "error": err,
        }

    results = await asyncio.gather(*(one(j) for j in jobs))
    errors = sum(1 for r in results if r["error"])
    print(f"done in {time.time() - t0:.0f}s, {errors} errors", flush=True)
    args.out.write_text(
        json.dumps(
            {"variant": args.variant, "results": results, "prompts": prompts_by_post},
            indent=1,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
