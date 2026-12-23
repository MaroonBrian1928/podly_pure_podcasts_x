#!/usr/bin/env python3
"""Benchmark GET /api/voices on a seeded SQLite database, Python vs Rust.

Seeds ~12 identities, ~1,200 voiceprints over ~250 posts with transcripts and
~520 unknown voiceprints, then times the route in-process with the Rust flag off
and on (single request and concurrent). Needs the podly_tools binary
(`cargo build --release` in rust/).

Usage (from the repo root):
    uv run python scripts/bench_voices_catalogue.py --count 40 --concurrency 8
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import random
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from flask import Flask

from app.auth import AuthSettings
from app.extensions import db
from app.models import (
    Feed,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    TranscriptSegment,
)
from app.routes.voices_routes import voices_bp
from podcast_processor.voiceprints import (
    CANONICAL_WESPEAKER_SPACE,
    pack_embedding,
)

DIM = 256


def _vector(rng: random.Random) -> tuple[float, ...]:
    return tuple(rng.gauss(0.0, 1.0) for _ in range(DIM))


def seed(identities: int, posts: int, unknown: int, seed_value: int = 7) -> None:
    rng = random.Random(seed_value)
    db.create_all()
    feeds = [
        Feed(id=i, title=f"Feed {i}", rss_url=f"https://a/{i}") for i in range(1, 6)
    ]
    db.session.add_all(feeds)
    people = [SpeakerIdentity(name=f"Person {i:02d}") for i in range(identities)]
    db.session.add_all(people)
    db.session.flush()
    base = datetime(2024, 1, 1)
    all_posts = []
    for i in range(posts):
        post = Post(
            feed_id=1 + i % 5,
            guid=f"g{i}",
            download_url=f"https://a/{i}.mp3",
            title=f"Episode {i}",
            release_date=base + timedelta(days=i),
        )
        db.session.add(post)
        all_posts.append(post)
    db.session.flush()
    for post in all_posts:
        for n in range(4):
            label = f"SPEAKER_0{n}"
            db.session.add(
                TranscriptSegment(
                    post_id=post.id,
                    sequence_num=n,
                    start_time=n * 300.0,
                    end_time=n * 300.0 + rng.uniform(50, 290),
                    text="x",
                    speaker_label=label,
                )
            )
    named = 0
    for post in all_posts:
        for n in range(4):
            if named >= 1200 - unknown:
                break
            status = rng.choice(["verified", "auto", "auto"])
            person = rng.choice(people)
            db.session.add(
                SpeakerVoiceprint(
                    post_id=post.id,
                    speaker_label=f"SPEAKER_0{n}",
                    model="pyannote/a",
                    space=CANONICAL_WESPEAKER_SPACE,
                    dim=DIM,
                    embedding=pack_embedding(_vector(rng))[0],
                    clean_seconds=rng.uniform(10, 200),
                    source="server",
                    identity_id=person.id,
                    match_score=rng.uniform(0.6, 1.0),
                    match_status=status,
                )
            )
            named += 1
    for i in range(unknown):
        post = all_posts[i % len(all_posts)]
        db.session.add(
            SpeakerVoiceprint(
                post_id=post.id,
                speaker_label=f"SPEAKER_{10 + i // len(all_posts)}",
                model="pyannote/a",
                space=CANONICAL_WESPEAKER_SPACE,
                dim=DIM,
                embedding=pack_embedding(_vector(rng))[0],
                source="server",
                match_status="unknown",
            )
        )
    db.session.commit()


def make_app(db_path: Path) -> Flask:
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    app.config["AUTH_SETTINGS"] = AuthSettings(
        require_auth=False, admin_username="admin", admin_password=None
    )
    db.init_app(app)
    app.register_blueprint(voices_bp)
    return app


def timed_request(app: Flask) -> float:
    start = time.perf_counter()
    response = app.test_client().get("/api/voices")
    assert response.status_code == 200
    return time.perf_counter() - start


def bench(app: Flask, count: int, concurrency: int) -> tuple[float, float, float]:
    timed_request(app)  # warm caches and the sidecar binary
    singles = [timed_request(app) for _ in range(5)]
    start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(concurrency) as pool:
        lat = list(pool.map(lambda _: timed_request(app), range(count)))
    wall = time.perf_counter() - start
    return statistics.median(singles), statistics.median(lat), count / wall


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--identities", type=int, default=12)
    parser.add_argument("--posts", type=int, default=250)
    parser.add_argument("--unknown", type=int, default=520)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(Path(tmp) / "bench.db")
        with app.app_context():
            seed(args.identities, args.posts, args.unknown)
        for flag in ("false", "true"):
            os.environ["PODLY_RUST_VOICES_CATALOGUE_ENABLED"] = flag
            # Python still groups unknown voices in Rust; "false" isolates the catalogue.
            single, median, rps = bench(app, args.count, args.concurrency)
            print(
                f"rust_catalogue={flag}: single {single * 1000:.0f} ms, "
                f"c={args.concurrency} median {median * 1000:.0f} ms, {rps:.1f} req/s"
            )


if __name__ == "__main__":
    main()
