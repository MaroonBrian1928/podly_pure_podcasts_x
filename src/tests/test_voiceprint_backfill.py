"""Focused regression tests for in-app voiceprint backfill."""

from types import SimpleNamespace

import pytest
from flask import Flask

from app.extensions import db
from podcast_processor.voiceprint_backfill import (
    acquire_lock,
    align_speakers,
    map_stored_segments,
    read_status,
    run_backfill,
)


def _seg(start, end, label):
    return SimpleNamespace(
        start_time=float(start), end_time=float(end), speaker_label=label
    )


def _remote(start, end, label):
    return SimpleNamespace(start=float(start), end=float(end), speaker_label=label)


def test_processed_audio_mapping_uses_merged_cutter_windows():
    stored = [
        _seg(2, 8, "HOST"),
        _seg(18, 22, "HOST"),
        _seg(25, 30, "GUEST"),
        _seg(38, 43, "GUEST"),
        _seg(48, 52, "HOST"),
    ]
    # The first two cuts overlap and represent one removed interval.
    mapped = map_stored_segments(
        stored, [(10.0, 15.0), (14.0, 20.0), (32.0, 36.0)], original=False
    )
    assert mapped == [
        (2, 8, "HOST"),
        (15, 20, "GUEST"),
        (24, 29, "GUEST"),
        (34, 38, "HOST"),
    ]


def test_overlap_assignment_uses_times_not_server_label_names():
    stored = [(0.0, 12.0, "SPEAKER_01"), (12.0, 24.0, "SPEAKER_00")]
    remote = [_remote(0, 12, "SPEAKER_00"), _remote(12, 24, "SPEAKER_01")]
    assert align_speakers(stored, remote, {"SPEAKER_00", "SPEAKER_01"}) == {
        "SPEAKER_00": ("SPEAKER_01", 12.0),
        "SPEAKER_01": ("SPEAKER_00", 12.0),
    }


def test_ambiguous_overlap_is_not_assigned():
    stored = [(0.0, 10.0, "A"), (10.0, 20.0, "B")]
    remote = [_remote(0, 20, "SPEAKER_00")]
    assert align_speakers(stored, remote, {"SPEAKER_00"}) == {}


def test_backfill_lock_is_exclusive_and_released(tmp_path):
    app = Flask(__name__, instance_path=str(tmp_path))
    first = acquire_lock(app)
    assert first is not None
    assert acquire_lock(app) is None
    first.close()
    second = acquire_lock(app)
    assert second is not None
    second.close()


def test_backfill_status_counts_done_skip_and_failure(tmp_path, monkeypatch):
    import podcast_processor.voiceprint_backfill as backfill

    app = Flask(__name__, instance_path=str(tmp_path))
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / 'status.db'}"
    db.init_app(app)
    monkeypatch.setattr(backfill, "eligible_posts", lambda **_kwargs: [1, 2, 3])

    def process(pid):
        if pid == 3:
            raise RuntimeError("remote failed")
        return "done" if pid == 1 else "missing_audio"

    monkeypatch.setattr(backfill, "backfill_post", process)
    lock = acquire_lock(app)
    assert lock is not None
    result = run_backfill(app, lock)
    assert result == {
        "running": False,
        "done": 1,
        "skipped": {"missing_audio": 1},
        "skipped_posts": [],
        "failed": 1,
        "current_post": None,
        "total": 3,
    }
    assert read_status(app) == result
    next_lock = acquire_lock(app)
    assert next_lock is not None
    next_lock.close()


def test_backfill_records_episodes_a_reprocess_would_fix(tmp_path, monkeypatch):
    import podcast_processor.voiceprint_backfill as backfill

    app = Flask(__name__, instance_path=str(tmp_path))
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / 'skips.db'}"
    db.init_app(app)
    monkeypatch.setattr(backfill, "eligible_posts", lambda **_kwargs: [1, 2, 3])
    outcomes = {1: "ambiguous_labels", 2: "voiceprints_off", 3: "no_embeddings"}
    monkeypatch.setattr(backfill, "backfill_post", lambda pid: outcomes[pid])
    lock = acquire_lock(app)
    assert lock is not None
    result = run_backfill(app, lock)
    assert result["skipped_posts"] == [
        {"post_id": 1, "reason": "ambiguous_labels"},
        {"post_id": 3, "reason": "no_embeddings"},
    ]


# ---------------------------------------------------------------------------
# Database-backed behaviour: eligibility, resume, priority, end-to-end, CLI, API
# ---------------------------------------------------------------------------

import json  # noqa: E402
from pathlib import Path  # noqa: E402

from app.models import (  # noqa: E402
    Feed,
    Post,
    ProcessingJob,
    SpeakerVoiceprint,
    TranscriptSegment,
)
from app.voiceprints_cli import register_cli  # noqa: E402
from podcast_processor import voiceprint_backfill as backfill  # noqa: E402
from shared.config import RemoteWhisperConfig  # noqa: E402


def _make_app(tmp_path: Path) -> Flask:
    from app.auth import AuthSettings
    from app.routes.voices_routes import voices_bp

    app = Flask(__name__, instance_path=str(tmp_path / "instance"))
    app.config["TESTING"] = True
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / 'bf.db'}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["AUTH_SETTINGS"] = AuthSettings(
        require_auth=False, admin_username="admin", admin_password=None
    )
    db.init_app(app)
    app.register_blueprint(voices_bp)
    register_cli(app)
    return app


def _seed_post(
    feed: Feed, n: int, *, labels=("HOST", "GUEST"), audio: Path | None = None, **kw
) -> Post:
    post = Post(
        feed_id=feed.id,
        guid=f"bf-{n}",
        download_url=f"https://example.com/{n}.mp3",
        title=f"Ep {n}",
        whitelisted=True,
        processed_audio_path=str(audio) if audio else "/nonexistent.mp3",
        **kw,
    )
    db.session.add(post)
    db.session.flush()
    for idx, label in enumerate(labels):
        db.session.add(
            TranscriptSegment(
                post_id=post.id,
                sequence_num=idx,
                start_time=idx * 20.0,
                end_time=idx * 20.0 + 18.0,
                text="x",
                speaker_label=label,
            )
        )
    return post


def test_eligible_posts_skip_done_resume_and_filters(tmp_path, monkeypatch):
    monkeypatch.setattr(
        backfill.runtime_config,
        "whisper",
        RemoteWhisperConfig(
            api_key="k",
            base_url="http://remote.invalid",
            diarize=True,
            speaker_embeddings=True,
        ),
        raising=False,
    )
    app = _make_app(tmp_path)
    with app.app_context():
        db.create_all()
        feed = Feed(title="F", rss_url="https://example.com/f.xml")
        other = Feed(title="G", rss_url="https://example.com/g.xml")
        db.session.add_all([feed, other])
        db.session.flush()
        p1 = _seed_post(feed, 1)
        p2 = _seed_post(feed, 2)
        p3 = _seed_post(other, 3)
        db.session.add(
            SpeakerVoiceprint(
                post_id=p1.id,
                speaker_label="HOST",
                model="m",
                space="s",
                dim=1,
                embedding=b"\x00\x00\x00\x00",
                source="live",
            )
        )
        db.session.commit()
        assert backfill.eligible_posts() == [p3.id, p2.id]
        assert backfill.eligible_posts(feed_id=feed.id) == [p2.id]
        assert backfill.eligible_posts(post_id=p3.id) == [p3.id]
        assert backfill.eligible_posts(limit=1) == [p3.id]
        assert backfill.backfill_post(p1.id) == "already_done"


def test_priority_yield_waits_while_jobs_pending(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    with app.app_context():
        db.create_all()
        db.session.add(ProcessingJob(post_guid="g", status="running"))
        db.session.commit()
        real = backfill._live_jobs_waiting
        assert real() is True
        ProcessingJob.query.delete()
        db.session.commit()
        assert real() is False
        states = iter([True, True, False])
        sleeps: list[float] = []
        monkeypatch.setattr(backfill, "_live_jobs_waiting", lambda: next(states))
        monkeypatch.setattr(backfill.time, "sleep", sleeps.append)
        backfill._wait_for_idle()
        assert len(sleeps) == 2


def test_backfill_post_processed_audio_end_to_end(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    audio = tmp_path / "processed.mp3"
    audio.write_bytes(b"x")
    calls: dict = {}

    class FakeTranscriber:
        def __init__(self, _logger, config):
            calls["config"] = config
            self.last_speaker_embeddings = None

        def diarize_with_embeddings(self, path):
            # Older ParakeetX without the diarization-only route.
            return None

        def transcribe(self, path, progress_callback=None):
            calls["path"] = path
            self.last_speaker_embeddings = SimpleNamespace(
                model="pyannote/wespeaker-voxceleb-resnet34-LM",
                embeddings={"SPEAKER_00": [3.0, 4.0], "SPEAKER_01": [0.0, 2.0]},
            )
            # Processed timeline: HOST 0-18 kept; GUEST 20-38 -> 18.4-36.4 after a 1.6s cut.
            return [
                _remote(0, 18, "SPEAKER_01"),
                _remote(18.4, 36.4, "SPEAKER_00"),
            ]

    writes: list = []

    class Result:
        success = True
        data = {"upserted": 1}

    monkeypatch.setattr(backfill, "OpenAIWhisperTranscriber", FakeTranscriber)
    monkeypatch.setattr(
        backfill.writer_client,
        "action",
        lambda name, params, wait=True: writes.append((name, params)) or Result(),
    )
    matched: list[int] = []
    monkeypatch.setattr(
        backfill,
        "run_matching_for_post",
        lambda post_id, logger: matched.append(post_id),
    )
    monkeypatch.setattr(backfill, "_wait_for_idle", lambda: None)
    monkeypatch.setattr(
        backfill.runtime_config,
        "whisper",
        RemoteWhisperConfig(
            api_key="k",
            base_url="http://remote.invalid",
            diarize=True,
            speaker_embeddings=True,
        ),
        raising=False,
    )
    with app.app_context():
        db.create_all()
        feed = Feed(title="F", rss_url="https://example.com/f.xml")
        db.session.add(feed)
        db.session.flush()
        post = _seed_post(
            feed, 1, audio=audio, removed_ad_windows=[[18.2, 19.8]], duration=100
        )
        db.session.commit()
        assert backfill.backfill_post(post.id) == "done"
    assert calls["path"] == str(audio)
    assert calls["config"].diarize and calls["config"].speaker_embeddings
    ((name, params),) = writes
    assert name == "upsert_voiceprints_backfill"
    by_label = {i["speaker_label"]: i for i in params["items"]}
    assert set(by_label) == {"HOST", "GUEST"}
    assert by_label["HOST"]["dim"] == 2
    assert by_label["HOST"]["space"] == "wespeaker-resnet34-lm"
    assert matched == [post.id]


def test_backfill_post_skips_missing_audio(tmp_path):
    app = _make_app(tmp_path)
    with app.app_context():
        db.create_all()
        feed = Feed(
            title="F", rss_url="https://example.com/f.xml", voiceprints_enabled=True
        )
        db.session.add(feed)
        db.session.flush()
        post = _seed_post(feed, 1)
        db.session.commit()
        assert backfill.backfill_post(post.id) == "missing_audio"


def test_cli_dry_run_makes_no_remote_calls_or_writes(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    monkeypatch.setattr(backfill, "OpenAIWhisperTranscriber", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(backfill.writer_client, "action", lambda *a, **k: 1 / 0)
    with app.app_context():
        db.create_all()
        feed = Feed(
            title="F", rss_url="https://example.com/f.xml", voiceprints_enabled=True
        )
        db.session.add(feed)
        db.session.flush()
        post = _seed_post(feed, 1)
        db.session.commit()
        pid = post.id
    res = app.test_cli_runner().invoke(
        args=["voiceprints", "backfill", "--dry-run", "--post", str(pid)]
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["total"] == 1 and out["posts"][0]["post_id"] == pid
    assert not (Path(app.instance_path) / "voiceprint_backfill.json").exists()


def test_cli_runs_backfill_and_refuses_when_locked(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    seen: dict[str, object] = {}

    def fake_run(app_, lock, **kwargs):
        seen.update(kwargs)
        lock.close()
        return {"done": 0}

    monkeypatch.setattr(backfill, "run_backfill", fake_run)
    runner = app.test_cli_runner()
    res = runner.invoke(args=["voiceprints", "backfill", "--feed", "3", "--limit", "5"])
    assert res.exit_code == 0, res.output
    assert seen == {"feed_id": 3, "post_id": None, "limit": 5}
    held = acquire_lock(app)
    assert held is not None
    res = runner.invoke(args=["voiceprints", "backfill"])
    assert res.exit_code != 0
    assert "already running" in res.output
    held.close()


def test_api_backfill_starts_once_and_reports_status(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    release = __import__("threading").Event()
    started = __import__("threading").Event()

    seen: dict[str, object] = {}

    def fake_run(app_, lock, **_kwargs):
        # Runs in a thread outside any request or app context, as in
        # production: a current_app proxy would raise here.
        try:
            seen["instance_path"] = app_.instance_path
        except RuntimeError as exc:
            seen["error"] = str(exc)
        started.set()
        release.wait(5)
        lock.close()

    monkeypatch.setattr(backfill, "run_backfill", fake_run)
    client = app.test_client()
    assert client.get("/api/voices/backfill").get_json()["running"] is False
    first = client.post("/api/voices/backfill")
    assert first.status_code == 202
    assert started.wait(5)
    assert seen == {"instance_path": app.instance_path}
    assert client.post("/api/voices/backfill").status_code == 409
    release.set()


def test_api_backfill_requires_admin(tmp_path):
    from app.auth import AuthSettings

    app = _make_app(tmp_path)
    app.config["AUTH_SETTINGS"] = AuthSettings(
        require_auth=True, admin_username="admin", admin_password="secret"
    )
    client = app.test_client()
    assert client.post("/api/voices/backfill").status_code == 401
    assert client.get("/api/voices/backfill").status_code == 401


def test_read_status_clears_running_left_by_a_killed_run(tmp_path):
    app = SimpleNamespace(instance_path=str(tmp_path))
    _, status_path = backfill._files(app)
    status_path.write_text(json.dumps({"running": True, "done": 2, "current_post": 9}))

    status = read_status(app)
    assert status["running"] is False
    assert status["current_post"] is None
    assert status["done"] == 2

    held = acquire_lock(app)
    assert held is not None
    try:
        status_path.write_text(json.dumps({"running": True, "done": 3}))
        assert read_status(app)["running"] is True
    finally:
        held.close()


def test_backfill_post_skips_write_when_episode_changed(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    audio = tmp_path / "processed.mp3"
    audio.write_bytes(b"x")

    class FakeTranscriber:
        def __init__(self, _logger, _config):
            self.last_speaker_embeddings = None

        def diarize_with_embeddings(self, path):
            return None

        def transcribe(self, path, progress_callback=None):
            self.last_speaker_embeddings = SimpleNamespace(
                model="pyannote/wespeaker-voxceleb-resnet34-LM",
                embeddings={"SPEAKER_00": [3.0, 4.0], "SPEAKER_01": [0.0, 2.0]},
            )
            return [_remote(0, 18, "SPEAKER_01"), _remote(18.4, 36.4, "SPEAKER_00")]

    writes: list = []

    class Changed:
        success = True
        data = {"upserted": 0, "skipped": "changed"}

    monkeypatch.setattr(backfill, "OpenAIWhisperTranscriber", FakeTranscriber)
    monkeypatch.setattr(
        backfill.writer_client,
        "action",
        lambda name, params, wait=True: writes.append(params) or Changed(),
    )
    matched: list[int] = []
    monkeypatch.setattr(
        backfill,
        "run_matching_for_post",
        lambda post_id, logger: matched.append(post_id),
    )
    monkeypatch.setattr(backfill, "_wait_for_idle", lambda: None)
    monkeypatch.setattr(
        backfill.runtime_config,
        "whisper",
        RemoteWhisperConfig(
            api_key="k",
            base_url="http://remote.invalid",
            diarize=True,
            speaker_embeddings=True,
        ),
        raising=False,
    )
    with app.app_context():
        db.create_all()
        feed = Feed(title="F", rss_url="https://example.com/f.xml")
        db.session.add(feed)
        db.session.flush()
        post = _seed_post(
            feed, 1, audio=audio, removed_ad_windows=[[18.2, 19.8]], duration=100
        )
        db.session.commit()
        expected = backfill.labeled_transcript_fingerprint(
            TranscriptSegment.query.filter_by(post_id=post.id).all()
        )
        assert backfill.backfill_post(post.id) == "changed_during_backfill"
    assert writes[0]["require_unchanged"] == {
        "post_id": post.id,
        "segments": expected,
        "feed_voiceprints_enabled": None,
        "removed_ad_windows": [[18.2, 19.8]],
        "duration": 100,
    }
    assert matched == []


def test_backfill_post_uses_diarization_route_when_available(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    audio = tmp_path / "processed.mp3"
    audio.write_bytes(b"x")
    calls: list[str] = []

    class FakeTranscriber:
        def __init__(self, _logger, _config):
            self.last_speaker_embeddings = None

        def diarize_with_embeddings(self, path):
            calls.append("diarize")
            return (
                [_remote(0, 18, "SPEAKER_01"), _remote(18.4, 36.4, "SPEAKER_00")],
                SimpleNamespace(
                    model="speakrs/avencera-speakrs-models@a785ebd:wespeaker-resnet34-LM",
                    embeddings={"SPEAKER_00": [3.0, 4.0], "SPEAKER_01": [0.0, 2.0]},
                ),
            )

        def transcribe(self, path, progress_callback=None):
            calls.append("transcribe")
            raise AssertionError("diarization route was available")

    writes: list = []

    class Result:
        success = True
        data = {"upserted": 2}

    monkeypatch.setattr(backfill, "OpenAIWhisperTranscriber", FakeTranscriber)
    monkeypatch.setattr(
        backfill.writer_client,
        "action",
        lambda name, params, wait=True: writes.append(params) or Result(),
    )
    monkeypatch.setattr(backfill, "run_matching_for_post", lambda post_id, logger: None)
    monkeypatch.setattr(backfill, "_wait_for_idle", lambda: None)
    monkeypatch.setattr(
        backfill.runtime_config,
        "whisper",
        RemoteWhisperConfig(
            api_key="k",
            base_url="http://remote.invalid",
            diarize=True,
            speaker_embeddings=True,
        ),
        raising=False,
    )
    with app.app_context():
        db.create_all()
        feed = Feed(title="F", rss_url="https://example.com/f.xml")
        db.session.add(feed)
        db.session.flush()
        post = _seed_post(
            feed, 1, audio=audio, removed_ad_windows=[[18.2, 19.8]], duration=100
        )
        db.session.commit()
        assert backfill.backfill_post(post.id) == "done"
    assert calls == ["diarize"]
    by_label = {i["speaker_label"]: i for i in writes[0]["items"]}
    assert set(by_label) == {"HOST", "GUEST"}
    assert by_label["HOST"]["space"] == "wespeaker-resnet34-lm"


def test_backfill_only_covers_feeds_with_voiceprints_on(tmp_path, monkeypatch):
    # Global default off: an allow list of feeds switched on.
    monkeypatch.setattr(
        backfill.runtime_config,
        "whisper",
        RemoteWhisperConfig(
            api_key="k", base_url="http://remote.invalid", diarize=True
        ),
        raising=False,
    )
    app = _make_app(tmp_path)
    with app.app_context():
        db.create_all()
        allowed = Feed(
            title="A", rss_url="https://example.com/a.xml", voiceprints_enabled=True
        )
        inherit = Feed(title="I", rss_url="https://example.com/i.xml")
        blocked = Feed(
            title="B", rss_url="https://example.com/b.xml", voiceprints_enabled=False
        )
        db.session.add_all([allowed, inherit, blocked])
        db.session.flush()
        p_allowed = _seed_post(allowed, 1)
        p_inherit = _seed_post(inherit, 2)
        p_blocked = _seed_post(blocked, 3)
        db.session.commit()

        assert backfill.eligible_posts() == [p_allowed.id]
        assert backfill.backfill_post(p_inherit.id) == "voiceprints_off"
        assert backfill.backfill_post(p_blocked.id) == "voiceprints_off"

        # Global default on: a block list.
        monkeypatch.setattr(
            backfill.runtime_config,
            "whisper",
            RemoteWhisperConfig(
                api_key="k",
                base_url="http://remote.invalid",
                diarize=True,
                speaker_embeddings=True,
            ),
            raising=False,
        )
        assert backfill.eligible_posts() == [p_inherit.id, p_allowed.id]


def test_backfill_post_rechecks_the_show_after_waiting(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    audio = tmp_path / "processed.mp3"
    audio.write_bytes(b"x")
    uploads: list[str] = []

    class FakeTranscriber:
        def __init__(self, _logger, _config):
            self.last_speaker_embeddings = None

        def diarize_with_embeddings(self, path):
            uploads.append(path)

    monkeypatch.setattr(backfill, "OpenAIWhisperTranscriber", FakeTranscriber)
    monkeypatch.setattr(
        backfill.runtime_config,
        "whisper",
        RemoteWhisperConfig(
            api_key="k", base_url="http://remote.invalid", diarize=True
        ),
        raising=False,
    )
    with app.app_context():
        db.create_all()
        feed = Feed(
            title="F", rss_url="https://example.com/f.xml", voiceprints_enabled=True
        )
        db.session.add(feed)
        db.session.flush()
        post = _seed_post(
            feed, 1, audio=audio, removed_ad_windows=[[18.2, 19.8]], duration=100
        )
        db.session.commit()
        feed_id = feed.id

        def admin_switches_show_off() -> None:
            db.session.query(Feed).filter_by(id=feed_id).update(
                {"voiceprints_enabled": False}
            )
            db.session.commit()

        monkeypatch.setattr(backfill, "_wait_for_idle", admin_switches_show_off)
        assert backfill.backfill_post(post.id) == "voiceprints_off"
    assert uploads == []


def test_eligible_posts_are_newest_release_first(tmp_path, monkeypatch):
    from datetime import datetime

    monkeypatch.setattr(
        backfill.runtime_config,
        "whisper",
        RemoteWhisperConfig(
            api_key="k", base_url="http://remote.invalid", diarize=True
        ),
        raising=False,
    )
    app = _make_app(tmp_path)
    with app.app_context():
        db.create_all()
        feed = Feed(
            title="F", rss_url="https://example.com/f.xml", voiceprints_enabled=True
        )
        db.session.add(feed)
        db.session.flush()
        old = _seed_post(feed, 1, release_date=datetime(2026, 1, 1))
        undated = _seed_post(feed, 2)
        new = _seed_post(feed, 3, release_date=datetime(2026, 12, 1))
        middle = _seed_post(feed, 4, release_date=datetime(2026, 6, 1))
        db.session.commit()

        assert backfill.eligible_posts() == [new.id, middle.id, old.id, undated.id]


def _reprocess(post_id: int, *, windows: list[list[float]], label: str) -> None:
    """Replace the transcript and cuts as a finished reprocess leaves them."""
    TranscriptSegment.query.filter_by(post_id=post_id).delete()
    db.session.add(
        TranscriptSegment(
            post_id=post_id,
            sequence_num=0,
            start_time=20.0,
            end_time=38.0,
            text="x",
            speaker_label=label,
        )
    )
    Post.query.filter_by(id=post_id).update(
        {"removed_ad_windows": windows, "duration": 90}
    )
    db.session.commit()


def _run_backfill_with_real_writer(
    tmp_path: Path, monkeypatch, *, remote, during_wait=None, during_remote=None
) -> tuple[str, list[str]]:
    from app.writer.actions.voiceprints import upsert_voiceprints_backfill_action

    app = _make_app(tmp_path)
    audio = tmp_path / "processed.mp3"
    audio.write_bytes(b"x")

    with app.app_context():
        db.create_all()
        feed = Feed(title="F", rss_url="https://example.com/f.xml")
        db.session.add(feed)
        db.session.flush()
        post = _seed_post(
            feed, 1, audio=audio, removed_ad_windows=[[18.2, 19.8]], duration=100
        )
        db.session.commit()
        post_id = post.id

        class FakeTranscriber:
            def __init__(self, _logger, _config):
                self.last_speaker_embeddings = None

            def diarize_with_embeddings(self, path):
                if during_remote is not None:
                    during_remote(post_id)
                return remote, SimpleNamespace(
                    model="m", embeddings={"SPEAKER_00": [3.0, 4.0]}
                )

        def write(_name, params, wait=True):
            data = upsert_voiceprints_backfill_action(params)
            db.session.commit()
            return SimpleNamespace(success=True, data=data)

        monkeypatch.setattr(backfill, "OpenAIWhisperTranscriber", FakeTranscriber)
        monkeypatch.setattr(backfill.writer_client, "action", write)
        monkeypatch.setattr(
            backfill, "run_matching_for_post", lambda post_id, logger: None
        )
        monkeypatch.setattr(
            backfill,
            "_wait_for_idle",
            lambda: during_wait(post_id) if during_wait is not None else None,
        )
        monkeypatch.setattr(
            backfill.runtime_config,
            "whisper",
            RemoteWhisperConfig(
                api_key="k",
                base_url="http://remote.invalid",
                diarize=True,
                speaker_embeddings=True,
            ),
            raising=False,
        )
        outcome = backfill.backfill_post(post_id)
        labels = [vp.speaker_label for vp in SpeakerVoiceprint.query.all()]
    return outcome, labels


def test_backfill_post_maps_the_episode_as_it_is_after_the_wait(tmp_path, monkeypatch):
    # The 20-38s turn sits at 10-28s in the audio once 10s are cut before it.
    outcome, labels = _run_backfill_with_real_writer(
        tmp_path,
        monkeypatch,
        remote=[_remote(10, 28, "SPEAKER_00")],
        during_wait=lambda post_id: _reprocess(
            post_id, windows=[[5.0, 15.0]], label="NEW"
        ),
    )
    assert (outcome, labels) == ("done", ["NEW"])


@pytest.mark.parametrize(
    "change", [{"removed_ad_windows": [[5.0, 15.0]]}, {"duration": 90}, {}]
)
def test_backfill_post_skips_write_when_cuts_changed_during_the_upload(
    tmp_path, monkeypatch, change
):
    def recut(post_id: int) -> None:
        if change:
            Post.query.filter_by(id=post_id).update(change)
            db.session.commit()

    outcome, labels = _run_backfill_with_real_writer(
        tmp_path,
        monkeypatch,
        remote=[_remote(0, 18, "SPEAKER_00")],
        during_remote=recut,
    )
    expected = ("changed_during_backfill", []) if change else ("done", ["HOST"])
    assert (outcome, labels) == expected


@pytest.mark.parametrize(
    ("duration", "reason"),
    [
        # The last line ends at 38s, so 8s of cuts are unaccounted for.
        (30, "missing_cut_map"),
        # Audio running past the last line is an outro.
        (60, None),
        (None, None),
    ],
)
def test_prepare_audio_refuses_an_episode_with_unknown_cuts(tmp_path, duration, reason):
    app = _make_app(tmp_path)
    audio = tmp_path / "processed.mp3"
    audio.write_bytes(b"x")
    with app.app_context():
        db.create_all()
        feed = Feed(title="F", rss_url="https://example.com/f.xml")
        db.session.add(feed)
        db.session.flush()
        post = _seed_post(feed, 1, audio=audio, duration=duration)
        db.session.commit()
        segments = TranscriptSegment.query.filter_by(post_id=post.id).all()

        path, _, skipped = backfill._prepare_audio(post, segments)

    assert skipped == reason
    assert (path is None) == (reason is not None)
