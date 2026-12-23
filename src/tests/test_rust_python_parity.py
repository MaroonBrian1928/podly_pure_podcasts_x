"""Parity tests: Rust sidecar render functions and their Python fallbacks must
agree on the set of JSON fields they emit. Catches the class of bug where a
field is added to one path but not the other -- which has happened twice for
the `service_tier` rollout (jobs list, then stats) because the Rust path is
preferred when available and silently masks the Python addition.

The test seeds a self-contained SQLite fixture matching the production
schemas, invokes the Rust binary directly, and asserts each returned row
includes every field listed in the contract below. The contracts are derived
from the corresponding Python serializers; if you add or rename a field in
either path, update both the Python serializer and this contract.

Skipped if the `podly_tools` binary isn't present on disk (e.g. checkout
without `cargo build --release`).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest


def _rust_binary_path() -> Path | None:
    env = os.environ.get("PODLY_RUST_TOOLS_BIN")
    if env and Path(env).exists():
        return Path(env)
    repo_root = Path(__file__).resolve().parents[2]
    for candidate in (
        repo_root / "rust" / "target" / "release" / "podly_tools",
        repo_root / "rust" / "target" / "debug" / "podly_tools",
    ):
        if candidate.exists():
            return candidate
    return None


@pytest.fixture
def rust_bin() -> Path:
    path = _rust_binary_path()
    if path is None:
        pytest.skip("podly_tools binary not built; skipping Rust↔Python parity check")
    return path


# -----------------------------------------------------------------------------
# Field contracts
#
# Each set lists the JSON keys the corresponding Python serializer emits per
# row. The Rust render function MUST emit at least these keys for each row
# in the relevant collection.
#
# Source of truth for each contract:
#   JOB_LIST_FIELDS:
#     - Python: app/jobs_manager.py::list_active_jobs / list_all_jobs_detailed
#     - Rust:   rust/src/main.rs::render_jobs
#   MODEL_CALL_DETAIL_FIELDS:
#     - Python: app/routes/post_routes.py model_call_details build (~L713)
#     - Rust:   rust/src/main.rs::render_stats "model_calls" projection
# -----------------------------------------------------------------------------
JOB_LIST_FIELDS: frozenset[str] = frozenset(
    {
        "job_id",
        "post_guid",
        "post_title",
        "feed_title",
        "status",
        "priority",
        "step",
        "step_name",
        "total_steps",
        "progress_percentage",
        "created_at",
        "started_at",
        "completed_at",
        "error_message",
        "stage_history",
        "ad_windows_count",
        "had_classification_parse_error",
        "auto_retry_attempted",
        # service_tier is only present when at least one ModelCall row has a
        # non-null tier -- enforced by the seeded fixture, which includes
        # exactly that.
        "service_tier",
    }
)

MODEL_CALL_DETAIL_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "model_name",
        "status",
        "segment_range",
        "first_segment_sequence_num",
        "last_segment_sequence_num",
        "timestamp",
        "retry_attempts",
        "retry_count",
        "error_message",
        "prompt",
        "response",
        "service_tier",
    }
)


def _seed_fixture(db_path: Path) -> None:
    """Build a minimal SQLite DB with the columns the Rust renders read.

    Schemas mirror production but only include columns the renders touch.
    Both jobs-list and stats-render are exercised, so we need:
      - feed, post, processing_job (jobs list + stats post lookup)
      - model_call (stats + service_tier summary; one row with `flex`)
      - transcript_segment / audio_segment / identification (stats only)
    """
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE feed (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            ad_detection_strategy TEXT NOT NULL,
            chapter_filter_strings TEXT
        );
        CREATE TABLE post (
            id INTEGER PRIMARY KEY,
            feed_id INTEGER NOT NULL,
            guid TEXT NOT NULL,
            title TEXT NOT NULL,
            download_url TEXT NOT NULL,
            unprocessed_audio_path TEXT,
            processed_audio_path TEXT,
            release_date TEXT,
            duration REAL,
            whitelisted INTEGER NOT NULL,
            download_count INTEGER,
            chapter_data TEXT,
            bleep_windows TEXT,
            refined_ad_boundaries TEXT,
            removed_ad_windows TEXT,
            original_duration_seconds REAL,
            cut_stats_source TEXT
        );
        CREATE TABLE processing_job (
            id TEXT PRIMARY KEY,
            post_guid TEXT NOT NULL,
            status TEXT NOT NULL,
            current_step INTEGER,
            step_name TEXT,
            total_steps INTEGER,
            progress_percentage REAL,
            started_at TEXT,
            completed_at TEXT,
            error_message TEXT,
            created_at TEXT,
            stage_history TEXT,
            ad_windows_count INTEGER,
            had_classification_parse_error INTEGER NOT NULL DEFAULT 0,
            auto_retry_attempted INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE model_call (
            id INTEGER PRIMARY KEY,
            post_id INTEGER NOT NULL,
            first_segment_sequence_num INTEGER NOT NULL,
            last_segment_sequence_num INTEGER NOT NULL,
            model_name TEXT NOT NULL,
            prompt TEXT NOT NULL,
            response TEXT,
            timestamp TEXT,
            status TEXT NOT NULL,
            error_message TEXT,
            retry_attempts INTEGER,
            next_retry_at TEXT,
            service_tier TEXT,
            prompt_tokens INTEGER,
            cached_prompt_tokens INTEGER,
            completion_tokens INTEGER,
            total_tokens INTEGER
        );
        CREATE TABLE transcript_segment (
            id INTEGER PRIMARY KEY,
            post_id INTEGER NOT NULL,
            sequence_num INTEGER NOT NULL,
            start_time REAL NOT NULL,
            end_time REAL NOT NULL,
            text TEXT NOT NULL,
            speaker_label TEXT
        );
        CREATE TABLE audio_segment (
            id INTEGER PRIMARY KEY,
            post_id INTEGER NOT NULL,
            model_call_id INTEGER,
            label TEXT NOT NULL,
            start_time REAL NOT NULL,
            end_time REAL NOT NULL
        );
        CREATE TABLE identification (
            id INTEGER PRIMARY KEY,
            transcript_segment_id INTEGER NOT NULL,
            model_call_id INTEGER NOT NULL,
            confidence REAL,
            label TEXT NOT NULL
        );

        INSERT INTO feed VALUES (1, 'Parity Feed', 'llm', NULL);
        INSERT INTO post VALUES (
            1, 1, 'parity-guid', 'Parity Episode',
            'https://example.com/audio.mp3',
            '/tmp/in.mp3', '/tmp/out.mp3',
            '2026-05-26 12:00:00.000000', 90.0, 1, 2, NULL, NULL, NULL,
            NULL, NULL, NULL
        );
        INSERT INTO processing_job VALUES (
            'job-parity', 'parity-guid', 'running',
            2, 'Identifying ads', 4, 50.0,
            '2026-05-26 12:00:30', NULL, NULL,
            '2026-05-26 12:00:00', NULL, NULL, 0, 0
        );

        -- ModelCall rows: latest (by timestamp) is a `retrying` Flex call
        -- on attempt 2 -- this drives the `in_flight` subobject in the tier
        -- summary so the UI can render "(retrying 2/5)" beside the chip.
        -- The older success row contributes to the tier chip itself.
        -- The chapter-sentinel row tests the segment_range label mapping.
        INSERT INTO model_call VALUES
            (1, 1, 0, 2363, 'gemini/gemini-3-flash-preview',
                'classify prompt', 'classify response',
                '2026-05-26 12:00:45', 'success', NULL, 1, NULL, 'flex',
                NULL, NULL, NULL, NULL),
            (2, 1, -100, -100, 'gemini/gemini-3-flash-preview',
                'chapters prompt', 'chapters response',
                '2026-05-26 12:00:30', 'success', NULL, 1, NULL, NULL,
                NULL, NULL, NULL, NULL),
            (3, 1, 2400, 2500, 'gemini/gemini-3-flash-preview',
                'refine prompt', NULL,
                '2026-05-26 12:01:00', 'retrying',
                'Retrying (2/5): 503 service unavailable', 2,
                '2026-05-26 12:02:00', 'flex', NULL, NULL, NULL, NULL);

        -- llm_settings singleton so the Rust max_retries lookup hits.
        CREATE TABLE llm_settings (
            id INTEGER PRIMARY KEY,
            llm_max_retry_attempts INTEGER NOT NULL DEFAULT 5
        );
        INSERT INTO llm_settings VALUES (1, 5);

        INSERT INTO transcript_segment VALUES
            (1, 1, 0, 0.0, 10.0, 'hello', 'A'),
            (2, 1, 1, 10.0, 20.0, 'sponsored content', 'A');
        INSERT INTO audio_segment VALUES (1, 1, 1, 'speech', 0.0, 20.0);
        INSERT INTO identification VALUES (1, 2, 1, 0.95, 'ad');
        """
    )
    conn.commit()
    conn.close()


def _run_rust(rust_bin: Path, args: list[str]) -> dict:
    result = subprocess.run(
        [str(rust_bin), *args],
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"podly_tools failed: stderr={result.stderr!r}"
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return payload


def test_rust_jobs_list_includes_all_python_serializer_fields(
    tmp_path: Path, rust_bin: Path
) -> None:
    db_path = tmp_path / "parity.sqlite"
    _seed_fixture(db_path)

    payload = _run_rust(
        rust_bin, ["jobs", "active", "--db", str(db_path), "--limit", "10"]
    )
    jobs = payload.get("jobs")
    assert isinstance(jobs, list) and jobs, "expected at least one job in the fixture"

    for entry in jobs:
        missing = JOB_LIST_FIELDS - entry.keys()
        assert not missing, (
            f"Rust render_jobs is missing fields {missing} that the Python "
            f"list_active_jobs serializer emits. If either side added a field, "
            f"add it to the other path AND to JOB_LIST_FIELDS in this test."
        )


def test_rust_stats_model_calls_include_all_python_serializer_fields(
    tmp_path: Path, rust_bin: Path
) -> None:
    db_path = tmp_path / "parity.sqlite"
    log_path = tmp_path / "app.log"
    log_path.write_text("")
    _seed_fixture(db_path)

    payload = _run_rust(
        rust_bin,
        [
            "stats",
            "render",
            "--db",
            str(db_path),
            "--post-guid",
            "parity-guid",
            "--min-confidence",
            "0.8",
            "--min-ad-segment-separation-seconds",
            "60",
            "--min-ad-segment-length-seconds",
            "10.0",
            "--enable-boundary-refinement",
            "true",
            "--stats-debug",
            "false",
            "--log-path",
            str(log_path),
            "--in-root",
            str(tmp_path / "in"),
            "--srv-root",
            str(tmp_path / "srv"),
        ],
    )
    # Rust nests the model_calls list inside `stats`; mirror that.
    model_calls = payload.get("stats", {}).get("model_calls")
    assert isinstance(model_calls, list) and model_calls, (
        "expected at least one model_call entry in the fixture"
    )

    for entry in model_calls:
        missing = MODEL_CALL_DETAIL_FIELDS - entry.keys()
        assert not missing, (
            f"Rust render_stats is missing fields {missing} on model_calls "
            f"entries that the Python /post/<guid>/debug serializer emits. "
            f"If either side added a field, add it to the other path AND to "
            f"MODEL_CALL_DETAIL_FIELDS in this test."
        )


def test_rust_jobs_list_surfaces_in_flight_attempt_info(
    tmp_path: Path, rust_bin: Path
) -> None:
    """When the latest tiered ModelCall for a post is in a non-terminal
    state (pending/retrying), the jobs-list `service_tier` blob must include
    an `in_flight` subobject with `status`, `attempt`, and `max_retries`.
    Drives the "Flex Processing (Attempt 2/5)" UI line.
    """
    db_path = tmp_path / "parity.sqlite"
    _seed_fixture(db_path)

    payload = _run_rust(
        rust_bin, ["jobs", "active", "--db", str(db_path), "--limit", "10"]
    )
    jobs = payload["jobs"]
    assert jobs, "fixture should have at least one active job"
    tier = jobs[0].get("service_tier")
    assert tier is not None, "fixture seeds a tiered ModelCall; chip should attach"
    in_flight = tier.get("in_flight")
    assert in_flight is not None, (
        "latest ModelCall is `retrying`; in_flight should be populated"
    )
    assert in_flight["status"] == "retrying"
    assert in_flight["attempt"] == 2
    assert in_flight["max_retries"] == 5
    # Retrying rows carry the persisted backoff deadline so the UI can render
    # "backoff, retrying in Ns" instead of an opaque in-flight state.
    assert in_flight["backoff_until"] == "2026-05-26T12:02:00Z"


def test_rust_stats_uses_sentinel_segment_range_labels(
    tmp_path: Path, rust_bin: Path
) -> None:
    """Sentinel chapter-LLM ranges (-100/-200/-201) must be rendered as
    friendly labels, not as the raw `-100--100` string. Locks the contract
    between chapter_fallback.py (which writes sentinels) and the Rust/Python
    serializers (which translate them).
    """
    db_path = tmp_path / "parity.sqlite"
    log_path = tmp_path / "app.log"
    log_path.write_text("")
    _seed_fixture(db_path)

    payload = _run_rust(
        rust_bin,
        [
            "stats",
            "render",
            "--db",
            str(db_path),
            "--post-guid",
            "parity-guid",
            "--min-confidence",
            "0.8",
            "--min-ad-segment-separation-seconds",
            "60",
            "--min-ad-segment-length-seconds",
            "10.0",
            "--enable-boundary-refinement",
            "true",
            "--stats-debug",
            "false",
            "--log-path",
            str(log_path),
            "--in-root",
            str(tmp_path / "in"),
            "--srv-root",
            str(tmp_path / "srv"),
        ],
    )
    ranges = {entry["segment_range"] for entry in payload["stats"]["model_calls"]}
    # Real range from the classification row + sentinel-mapped chapter row.
    assert "0-2363" in ranges
    assert "chapter titles (LLM)" in ranges
    assert "-100--100" not in ranges, (
        "Rust render_stats leaked a raw sentinel range. format_segment_range_label "
        "should translate (-100,-100) to 'chapter titles (LLM)'."
    )


def _seed_merge_fixture(
    db_path: Path, *, guid: str, post_duration: float, transcript: list, ad_idx: list
) -> None:
    _seed_fixture(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM identification")
    conn.execute("DELETE FROM audio_segment")
    conn.execute("DELETE FROM transcript_segment")
    conn.execute(
        "UPDATE post SET guid = ?, duration = ?, refined_ad_boundaries = NULL",
        (guid, post_duration),
    )
    for i, (start, end) in enumerate(transcript):
        conn.execute(
            "INSERT INTO transcript_segment VALUES (?, 1, ?, ?, ?, 'text', 'A')",
            (i + 1, i, start, end),
        )
    for n, i in enumerate(ad_idx):
        conn.execute(
            "INSERT INTO identification VALUES (?, ?, 1, 0.99, 'ad')", (n + 1, i + 1)
        )
    conn.commit()
    conn.close()


def _rust_stats_via_wrapper(
    monkeypatch: pytest.MonkeyPatch, rust_bin: Path, tmp_path: Path, guid: str
) -> dict:
    from shared import rust_sidecar

    monkeypatch.setenv("PODLY_RUST_TOOLS_BIN", str(rust_bin))
    monkeypatch.setenv("PODLY_RUST_STATS_ENABLED", "true")
    log_path = tmp_path / "app.log"
    log_path.write_text("")
    stats = rust_sidecar.try_render_post_stats(
        db_path=tmp_path / "parity.sqlite",
        post_guid=guid,
        min_confidence=0.8,
        min_ad_segment_separation_seconds=60.0,
        min_ad_segment_length_seconds=10.0,
        enable_boundary_refinement=False,
        stats_debug=False,
        log_path=log_path,
        in_root=tmp_path / "in",
        srv_root=tmp_path / "srv",
    )
    # None means the wrapper fell back to Python; the Rust path must run.
    assert isinstance(stats, dict), "Rust stats render fell back to Python"
    return stats["processing_stats"]


@pytest.mark.parametrize(
    "case",
    ["tail", "close"],
)
def test_rust_stats_match_python_cutter_merge(
    app, tmp_path: Path, rust_bin: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from app.runtime_config import config as runtime_config
    from tests.test_post_routes import _stats_for_ad_windows

    if case == "tail":
        end = 11176.1
        windows = [(100.0, 200.0), (11020.5, 11120.5)]
        transcript = [(0.0, 100.0), *windows[:1], (200.0, 11020.5), windows[1]]
        transcript.append((11120.5, end))
        ad_idx = [1, 3]
        post_duration = end - (200.0 + (end - 11120.5))
    else:
        end = 1000.0
        windows = [(100.0, 160.0), (170.0, 230.0)]
        transcript = [(0.0, 100.0), windows[0], windows[1], (230.0, end)]
        ad_idx = [1, 2]
        post_duration = end - 130.0
    guid = f"parity-merge-{case}"

    runtime_config.output.min_ad_segment_length_seconds = 10
    runtime_config.output.min_ad_segment_separation_seconds = 60
    py = _stats_for_ad_windows(
        app,
        guid=guid,
        windows=windows,
        transcript_end=end,
        post_duration=post_duration,
    )

    _seed_merge_fixture(
        tmp_path / "parity.sqlite",
        guid=guid,
        post_duration=post_duration,
        transcript=transcript,
        ad_idx=ad_idx,
    )
    rs = _rust_stats_via_wrapper(monkeypatch, rust_bin, tmp_path, guid)

    for key in (
        "estimated_ad_time_seconds",
        "original_duration_seconds",
        "edited_duration_seconds",
    ):
        assert rs[key] == pytest.approx(py[key], abs=0.1), key
    assert len(rs["edited_ad_markers"]) == len(py["edited_ad_markers"])
    for r, p in zip(rs["edited_ad_markers"], py["edited_ad_markers"], strict=True):
        for field, value in p.items():
            if isinstance(value, float):
                assert r[field] == pytest.approx(value, abs=0.1), field
            else:
                assert r[field] == value, field


def test_rust_stats_prefer_stored_cut_windows_like_python(
    app, tmp_path: Path, rust_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_post_routes import _stats_for_ad_windows

    guid = "parity-stored-cut"
    windows = [[100.5, 160.5], [300.0, 330.5]]
    original = 1000.5
    post_kwargs = {
        "removed_ad_windows": windows,
        "original_duration_seconds": original,
        "cut_stats_source": "backfilled",
    }
    py = _stats_for_ad_windows(
        app,
        guid=guid,
        windows=[(1.0, 2.0)],
        transcript_end=900.0,
        post_duration=original - 90.5,
        post_kwargs=post_kwargs,
    )

    _seed_merge_fixture(
        tmp_path / "parity.sqlite",
        guid=guid,
        post_duration=original - 90.5,
        transcript=[(0.0, 900.0)],
        ad_idx=[],
    )
    conn = sqlite3.connect(tmp_path / "parity.sqlite")
    conn.execute(
        "UPDATE post SET removed_ad_windows = ?, original_duration_seconds = ?, "
        "cut_stats_source = ?",
        (json.dumps(windows), original, "backfilled"),
    )
    conn.commit()
    conn.close()
    rs = _rust_stats_via_wrapper(monkeypatch, rust_bin, tmp_path, guid)

    assert rs["cut_stats_source"] == py["cut_stats_source"] == "backfilled"
    assert rs["original_duration_seconds"] == py["original_duration_seconds"]
    assert rs["edited_duration_seconds"] == py["edited_duration_seconds"]
    assert rs["estimated_ad_time_seconds"] == py["estimated_ad_time_seconds"]
    assert rs["ad_blocks"] == py["ad_blocks"]
    assert rs["edited_ad_markers"] == py["edited_ad_markers"]


def test_rust_split_names_aac_chunks_like_python(
    monkeypatch: pytest.MonkeyPatch, rust_bin: Path, tmp_path: Path
) -> None:
    from podcast_processor import audio
    from shared import rust_sidecar

    source = Path(__file__).parent / "data" / "count_0_99_aac.mp3"
    monkeypatch.setenv("PODLY_RUST_TOOLS_BIN", str(rust_bin))
    monkeypatch.setenv("PODLY_RUST_AUDIO_ENABLED", "true")

    rust_chunks = rust_sidecar.try_split_audio(
        input_path=source, output_dir=tmp_path / "rust", chunk_size_bytes=200_000
    )
    assert rust_chunks is not None, "Rust split fell back to Python"

    # Pure Python path: neither the split nor the duration probe may use Rust.
    monkeypatch.setattr(audio, "try_split_audio", lambda **kwargs: None)
    monkeypatch.setattr(audio, "try_probe_audio_duration_ms", lambda *_args: None)
    py_chunks = audio.split_audio(source, tmp_path / "py", 200_000)

    assert [(p.name, off) for p, off in rust_chunks] == [
        (p.name, off) for p, off in py_chunks
    ]
    assert all(p.suffix == ".m4a" and p.stat().st_size > 0 for p, _ in rust_chunks)
    # Same cut points, not just the same reported offsets.
    assert [audio.get_audio_duration_ms(str(p)) for p, _ in rust_chunks] == [
        audio.get_audio_duration_ms(str(p)) for p, _ in py_chunks
    ]


def test_split_uses_the_probed_track_when_the_source_has_several(
    monkeypatch: pytest.MonkeyPatch, rust_bin: Path, tmp_path: Path
) -> None:
    """FFmpeg's default pick is the track marked default (the MP3), but chunks
    are named for track a:0 (FLAC); both split paths must copy that track."""
    import subprocess

    from podcast_processor import audio
    from shared import rust_sidecar

    source = tmp_path / "two_tracks.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=6",
            "-map", "0:a", "-map", "1:a",
            "-c:a:0", "flac", "-ac:a:0", "1",
            "-c:a:1", "libmp3lame", "-ac:a:1", "2",
            "-disposition:a:0", "0", "-disposition:a:1", "default",
            str(source),
        ],
        check=True,
    )  # fmt: skip
    monkeypatch.setenv("PODLY_RUST_TOOLS_BIN", str(rust_bin))
    monkeypatch.setenv("PODLY_RUST_AUDIO_ENABLED", "true")

    rust_chunks = rust_sidecar.try_split_audio(
        input_path=source, output_dir=tmp_path / "rust", chunk_size_bytes=50_000
    )
    assert rust_chunks is not None, "Rust split fell back to Python"

    monkeypatch.setattr(audio, "try_split_audio", lambda **kwargs: None)
    monkeypatch.setattr(audio, "try_probe_audio_duration_ms", lambda *_args: None)
    py_chunks = audio.split_audio(source, tmp_path / "py", 50_000)

    for chunks in (rust_chunks, py_chunks):
        assert len(chunks) > 1
        for path, _offset in chunks:
            assert path.suffix == ".flac"
            assert audio._probe_audio_codec(path) == "flac"


@pytest.mark.parametrize(
    "chapter_data",
    [
        # Chapter-insert posts store only the chapters written to the file.
        {
            "chapter_source": "embedded",
            "chapters_for_output": [
                {"title": "Intro", "start_time": 10.2, "end_time": 91.1},
                {"title": "Note", "start_time": 0.0, "end_time": 10.2},
            ],
        },
        {
            "chapters_kept": [
                {"title": "Story", "start_time": 60.0, "end_time": 900.0}
            ],
            "chapters_removed": [
                {"title": "Sponsor", "start_time": 0.0, "end_time": 60.0}
            ],
            "filter_strings": ["sponsor"],
        },
    ],
)
def test_rust_stats_chapters_match_python(
    app,
    tmp_path: Path,
    rust_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    chapter_data: dict,
) -> None:
    from app.models import Feed, Post
    from app.routes.post_routes import _get_chapter_stats
    from shared import rust_sidecar

    guid = "parity-chapters"
    _seed_merge_fixture(
        tmp_path / "parity.sqlite",
        guid=guid,
        post_duration=900.0,
        transcript=[(0.0, 900.0)],
        ad_idx=[],
    )
    conn = sqlite3.connect(tmp_path / "parity.sqlite")
    conn.execute("UPDATE feed SET ad_detection_strategy = 'chapter_insert'")
    conn.execute("UPDATE post SET chapter_data = ?", (json.dumps(chapter_data),))
    conn.commit()
    conn.close()

    monkeypatch.setenv("PODLY_RUST_TOOLS_BIN", str(rust_bin))
    monkeypatch.setenv("PODLY_RUST_STATS_ENABLED", "true")
    log_path = tmp_path / "app.log"
    log_path.write_text("")
    rust_stats = rust_sidecar.try_render_post_stats(
        db_path=tmp_path / "parity.sqlite",
        post_guid=guid,
        min_confidence=0.8,
        min_ad_segment_separation_seconds=60.0,
        min_ad_segment_length_seconds=10.0,
        enable_boundary_refinement=False,
        stats_debug=False,
        log_path=log_path,
        in_root=tmp_path / "in",
        srv_root=tmp_path / "srv",
    )
    assert isinstance(rust_stats, dict), "Rust stats render fell back to Python"

    with app.app_context():
        python_chapters = _get_chapter_stats(
            Post(chapter_data=json.dumps(chapter_data)),
            Feed(title="F", rss_url="https://example.com/f.xml"),
        )

    assert rust_stats["chapters"] == python_chapters


def test_feed_render_accepts_token_and_guid_values_starting_with_dash(
    tmp_path: Path, rust_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """URL-safe feed tokens can start with "-"; clap must not read them as flags.

    Passed as "--feed-token <value>", a token like "-U..." made podly_tools
    exit 2 ("unexpected argument '-U' found") and every render of that feed
    fell back to Python.
    """
    from flask import Flask

    from app.extensions import db
    from app.models import Feed, Post
    from shared import rust_sidecar

    db_path = tmp_path / "dash-token.sqlite"
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    with app.app_context():
        db.init_app(app)
        db.create_all()
        feed = Feed(title="Dash Feed", rss_url="https://example.com/dash.xml")
        db.session.add(feed)
        db.session.flush()
        db.session.add(
            Post(
                feed_id=feed.id,
                guid="-guid-starting-with-dash",
                title="Episode",
                download_url="https://example.com/episode.mp3",
                whitelisted=True,
                processed_audio_path="/srv/processed.mp3",
            )
        )
        db.session.commit()
        feed_id = feed.id

    fallbacks: list[tuple[str, str]] = []
    monkeypatch.setattr(rust_sidecar, "rust_tools_bin", lambda: rust_bin)
    monkeypatch.setattr(
        rust_sidecar, "_notify_rust_fallback", lambda *a: fallbacks.append(a)
    )
    monkeypatch.setenv(rust_sidecar.RUST_FEED_XML_ENABLED_ENV, "true")

    xml = rust_sidecar.try_render_feed_xml(
        db_path=db_path,
        feed_id=feed_id,
        base_url="https://podly.example",
        include_unprocessed=False,
        feed_token="-Utoken",
        feed_secret="-Ssecret",
    )

    assert fallbacks == []
    assert xml is not None
    assert b"-Utoken" in xml


def test_wb_resolve_accepts_guid_and_phrases_starting_with_dash(
    tmp_path: Path, rust_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from flask import Flask

    from app.extensions import db
    from app.models import Feed, Post, TranscriptSegment
    from shared import rust_sidecar

    db_path = tmp_path / "dash-guid.sqlite"
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    guid = "-guid-starting-with-dash"
    with app.app_context():
        db.init_app(app)
        db.create_all()
        feed = Feed(title="Dash Feed", rss_url="https://example.com/dash.xml")
        db.session.add(feed)
        db.session.flush()
        post = Post(
            feed_id=feed.id,
            guid=guid,
            title="Episode",
            download_url="https://example.com/episode.mp3",
            whitelisted=True,
        )
        db.session.add(post)
        db.session.flush()
        db.session.add_all(
            [
                TranscriptSegment(
                    post_id=post.id,
                    sequence_num=index,
                    start_time=index * 10.0,
                    end_time=(index + 1) * 10.0,
                    text=text,
                )
                for index, text in enumerate(
                    (
                        "welcome back to the show this week brought to you by acme",
                        "use code podcast for ten percent off now back to it",
                    )
                )
            ]
        )
        db.session.commit()

    fallbacks: list[tuple[str, str]] = []
    monkeypatch.setattr(rust_sidecar, "rust_tools_bin", lambda: rust_bin)
    monkeypatch.setattr(
        rust_sidecar, "_notify_rust_fallback", lambda *a: fallbacks.append(a)
    )
    monkeypatch.setenv(rust_sidecar.RUST_WORD_BOUNDARY_ENABLED_ENV, "true")

    payload = rust_sidecar.try_wb_resolve(
        db_path=db_path,
        post_guid=guid,
        orig_ad_start=0.0,
        orig_ad_end=20.0,
        first_seq=0,
        last_seq=1,
        start_segment_seq=0,
        start_phrase="-brought to you by",
        start_word="-brought",
        start_occurrence="-first",
        start_word_index=None,
        end_segment_seq=1,
        end_phrase="-ten percent off",
    )

    assert fallbacks == []
    assert payload is not None
    # Both boundaries move only if the segments were found under this guid.
    assert payload["start_changed"] is True
    assert payload["end_changed"] is True


def test_rust_job_estimates_match_python_on_same_database(
    tmp_path: Path, rust_bin: Path
) -> None:
    from datetime import datetime, timedelta

    from flask import Flask

    from app.extensions import db
    from app.job_eta import clear_stage_rate_cache, enrich_jobs_with_estimates
    from app.models import Feed, Post, ProcessingJob

    db_path = tmp_path / "estimate-parity.sqlite"
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    fixed_now = datetime(2026, 6, 1, 12, 0, 0)
    with app.app_context():
        db.init_app(app)
        db.create_all()
        feed = Feed(
            title="Parity Feed",
            rss_url="https://example.com/parity.xml",
            ad_detection_strategy="llm",
        )
        db.session.add(feed)
        db.session.flush()
        db.session.add(
            Post(
                feed_id=feed.id,
                guid="shared-guid",
                title="Episode",
                download_url="https://example.com/episode.mp3",
                duration=3600,
                whitelisted=True,
            )
        )
        completed_start = fixed_now - timedelta(hours=1)
        db.session.add_all(
            [
                ProcessingJob(
                    id="completed-sample",
                    post_guid="shared-guid",
                    status="completed",
                    created_at=completed_start,
                    completed_at=completed_start + timedelta(seconds=300),
                    stage_history=[
                        {
                            "step": 1,
                            "step_name": "Downloading episode",
                            "started_at": completed_start.isoformat(),
                        },
                        {
                            "step": 2,
                            "step_name": "Transcribing audio",
                            "started_at": (
                                completed_start + timedelta(seconds=30)
                            ).isoformat(),
                        },
                        {
                            "step": 3,
                            "step_name": "Identifying ads",
                            "started_at": (
                                completed_start + timedelta(seconds=210)
                            ).isoformat(),
                        },
                        {
                            "step": 4,
                            "step_name": "Processing audio",
                            "started_at": (
                                completed_start + timedelta(seconds=270)
                            ).isoformat(),
                        },
                    ],
                ),
                ProcessingJob(
                    id="running-parity",
                    post_guid="shared-guid",
                    status="running",
                    current_step=2,
                    total_steps=4,
                    created_at=fixed_now - timedelta(minutes=3),
                    started_at=fixed_now - timedelta(seconds=90),
                    stage_history=[
                        {
                            "step": 2,
                            "step_name": "Transcribing audio",
                            "started_at": (
                                fixed_now - timedelta(seconds=90)
                            ).isoformat(),
                        }
                    ],
                ),
                ProcessingJob(
                    id="pending-parity",
                    post_guid="shared-guid",
                    status="pending",
                    current_step=0,
                    total_steps=4,
                    created_at=fixed_now - timedelta(minutes=1),
                ),
            ]
        )
        db.session.commit()
        clear_stage_rate_cache()
        rust_jobs = _run_rust(
            rust_bin,
            [
                "jobs",
                "all",
                "--db",
                str(db_path),
                "--limit",
                "10",
                "--now",
                fixed_now.isoformat(),
            ],
        )["jobs"]
        python_jobs = enrich_jobs_with_estimates(
            [
                {
                    "job_id": row["job_id"],
                    "status": row["status"],
                    "feed_title": row["feed_title"],
                }
                for row in rust_jobs
            ],
            db.session,
            now=fixed_now,
        )
        fields = (
            "estimated_total_seconds",
            "estimated_remaining_seconds",
            "eta_at",
            "estimate_basis",
            "is_overrun",
        )
        assert {
            row["job_id"]: {field: row[field] for field in fields} for row in rust_jobs
        } == {
            row["job_id"]: {field: row[field] for field in fields}
            for row in python_jobs
        }
        db.session.remove()
        db.drop_all()
