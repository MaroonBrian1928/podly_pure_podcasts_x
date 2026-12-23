"""Tests for Voices page API endpoints, unknown grouping, clip time mapping, and auth."""

from __future__ import annotations

import base64
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from flask import Flask, g

from app.auth import AuthSettings
from app.auth.service import AuthenticatedUser
from app.extensions import db
from app.models import (
    Feed,
    Identification,
    ModelCall,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    SpeakerVoiceprintRejection,
    TranscriptSegment,
    User,
    UserFeed,
)
from app.routes.voices_routes import _removed_windows_for_post, voices_bp
from app.runtime_config import config as runtime_config
from podcast_processor.audio_processor import AudioProcessor
from podcast_processor.voiceprints import (
    CANONICAL_WESPEAKER_SPACE,
    UnknownClusterNode,
    group_unknown_voiceprints,
    map_original_range_to_processed,
    pack_embedding,
    select_speaker_clips,
)


def _make_voices_app(tmp_path: Path, *, require_auth: bool = False) -> Flask:
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / 'voices_api.db'}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["AUTH_SETTINGS"] = AuthSettings(
        require_auth=require_auth,
        admin_username="admin",
        admin_password="secret" if require_auth else None,
    )
    db.init_app(app)
    app.register_blueprint(voices_bp)
    return app


def _vec_angle(deg: float) -> tuple[float, float, float, float]:
    rad = math.radians(deg)
    return (math.cos(rad), math.sin(rad), 0.0, 0.0)


# ---------------------------------------------------------------------------
# 1. Unknown voice grouping
# ---------------------------------------------------------------------------


def test_group_unknown_voiceprints_stops_chains_and_separates_spaces() -> None:
    # A (0 deg) ~ B (34 deg, cos=0.829) is the strongest pair, so they group.
    # C (70 deg) passes the pair threshold against B (cos 36 deg = 0.809), but
    # the A+B centroid sits at 17 deg (cos 53 deg = 0.60 < 0.75 floor), so the
    # chain stops.
    # D (115 deg, cos(C,D)=cos(45)=0.707 < 0.80) -> separate singleton group.
    # E (0 deg, different space) -> separate singleton group despite identical vector!
    nodes = [
        UnknownClusterNode(
            10, 1, "SPEAKER_00", CANONICAL_WESPEAKER_SPACE, 4, _vec_angle(0)
        ),
        UnknownClusterNode(
            11, 2, "SPEAKER_01", CANONICAL_WESPEAKER_SPACE, 4, _vec_angle(34)
        ),
        UnknownClusterNode(
            12, 3, "SPEAKER_00", CANONICAL_WESPEAKER_SPACE, 4, _vec_angle(70)
        ),
        UnknownClusterNode(
            13, 4, "SPEAKER_00", CANONICAL_WESPEAKER_SPACE, 4, _vec_angle(115)
        ),
        UnknownClusterNode(14, 5, "SPEAKER_00", "other-space", 4, _vec_angle(0)),
    ]

    groups = group_unknown_voiceprints(nodes)
    assert len(groups) == 4

    # Largest group (2 episodes) comes first
    assert groups[0].group_number == 10
    assert groups[0].voiceprint_ids == (10, 11)
    assert groups[0].post_ids == (1, 2)

    singleton_ids = {g.voiceprint_ids for g in groups[1:]}
    assert singleton_ids == {(12,), (13,), (14,)}


# ---------------------------------------------------------------------------
# 2. Original-to-processed time mapping & clip selection
# ---------------------------------------------------------------------------


def test_map_original_range_to_processed_subtracts_removed_ad_windows() -> None:
    removed = [(30.0, 60.0), (120.0, 150.0)]

    # Before first ad -> unchanged
    assert map_original_range_to_processed(10.0, 18.0, removed) == (10.0, 18.0)

    # After first ad (30s removed) -> shifted left by 30s
    assert map_original_range_to_processed(100.0, 108.0, removed) == (70.0, 78.0)

    # After both ads (60s removed) -> shifted left by 60s
    assert map_original_range_to_processed(200.0, 208.5, removed) == (140.0, 148.5)

    # Partially overlapping an ad window (25..40 overlaps 30..60) -> keeps 25..30
    assert map_original_range_to_processed(25.0, 40.0, removed) == (25.0, 30.0)

    # Completely inside an ad window -> None
    assert map_original_range_to_processed(35.0, 50.0, removed) is None


def test_select_speaker_clips_skips_ads_coalesces_turns_and_caps_duration() -> None:
    segments = [
        # Ad segment by SPEAKER_00 -> must be excluded
        SimpleNamespace(
            id=1,
            sequence_num=0,
            start_time=30.0,
            end_time=55.0,
            speaker_label="SPEAKER_00",
            text="Buy mattress promo code PODLY.",
        ),
        # Two short consecutive non-ad turns by SPEAKER_00 after the 30s ad -> coalesce to 8s
        SimpleNamespace(
            id=2,
            sequence_num=1,
            start_time=70.0,
            end_time=74.0,
            speaker_label="SPEAKER_00",
            text="Welcome back to the show.",
        ),
        SimpleNamespace(
            id=3,
            sequence_num=2,
            start_time=74.5,
            end_time=78.5,
            speaker_label="SPEAKER_00",
            text="Today we are talking about audio.",
        ),
        # Different speaker
        SimpleNamespace(
            id=4,
            sequence_num=3,
            start_time=80.0,
            end_time=88.0,
            speaker_label="SPEAKER_01",
            text="Thanks for having me on.",
        ),
        # Very long non-ad segment by SPEAKER_00 -> playback capped to 10s
        SimpleNamespace(
            id=5,
            sequence_num=4,
            start_time=100.0,
            end_time=125.0,
            speaker_label="SPEAKER_00",
            text="This is a much longer monologue segment.",
        ),
    ]

    clips = select_speaker_clips(
        segments,
        "SPEAKER_00",
        ad_segment_ids={1},
        removed_windows=[(30.0, 60.0)],
        max_clips=3,
    )
    assert len(clips) == 2
    # Sweet-spot 8.5s coalesced clip ranks ahead of 10s capped clip
    assert (
        clips[0].text == "Welcome back to the show. Today we are talking about audio."
    )
    assert clips[0].processed_start == 40.0
    assert clips[0].processed_end == 48.5
    assert clips[0].duration_seconds == 8.5

    assert clips[1].text == "This is a much longer monologue segment."
    assert clips[1].processed_start == 70.0
    assert clips[1].processed_end == 80.0  # capped at 10s
    assert clips[1].duration_seconds == 10.0


# ---------------------------------------------------------------------------
# 3. Voices REST API workflow (catalogue, review queue, assign, reject, rename, merge)
# ---------------------------------------------------------------------------


def test_voices_api_full_catalogue_review_and_actions_flow(
    tmp_path: Path, monkeypatch
) -> None:
    app = _make_voices_app(tmp_path, require_auth=False)
    processed_mp3 = tmp_path / "ep1_processed.mp3"
    processed_mp3.write_bytes(b"fake-mp3-data")

    with app.app_context():
        db.create_all()
        feed1 = Feed(title="Show Alpha", rss_url="https://example.com/alpha.xml")
        feed2 = Feed(title="Show Beta", rss_url="https://example.com/beta.xml")
        db.session.add_all([feed1, feed2])
        db.session.flush()

        post1 = Post(
            feed_id=feed1.id,
            guid="guid-alpha-1",
            download_url="https://example.com/a1.mp3",
            title="Alpha Ep 1",
            whitelisted=True,
            processed_audio_path=str(processed_mp3),
            removed_ad_windows=[[10.0, 30.0]],
            original_duration_seconds=120.0,
        )
        post2 = Post(
            feed_id=feed2.id,
            guid="guid-beta-1",
            download_url="https://example.com/b1.mp3",
            title="Beta Ep 1",
            whitelisted=True,
        )
        post3 = Post(
            feed_id=feed2.id,
            guid="guid-beta-2",
            download_url="https://example.com/b2.mp3",
            title="Beta Ep 2",
            whitelisted=True,
        )
        db.session.add_all([post1, post2, post3])
        db.session.flush()

        # Transcript segments & ad identification on post1
        mc = ModelCall(
            post_id=post1.id,
            first_segment_sequence_num=0,
            last_segment_sequence_num=2,
            model_name="test-llm",
            prompt="p",
            status="success",
        )
        db.session.add(mc)
        db.session.flush()

        seg_ad = TranscriptSegment(
            post_id=post1.id,
            sequence_num=0,
            start_time=10.0,
            end_time=30.0,
            text="Sponsor read!",
            speaker_label="SPEAKER_01",
        )
        seg_clean = TranscriptSegment(
            post_id=post1.id,
            sequence_num=1,
            start_time=45.0,
            end_time=53.0,
            text="Hello listeners, great topic today.",
            speaker_label="SPEAKER_01",
        )
        seg_host = TranscriptSegment(
            post_id=post1.id,
            sequence_num=2,
            start_time=55.0,
            end_time=65.0,
            text="Host intro segment.",
            speaker_label="SPEAKER_00",
        )
        db.session.add_all([seg_ad, seg_clean, seg_host])
        db.session.flush()
        db.session.add(
            Identification(
                transcript_segment_id=seg_ad.id,
                model_call_id=mc.id,
                label="ad",
                confidence=0.95,
            )
        )

        # Identities
        alice = SpeakerIdentity(name="Host Alice")
        alice_dup = SpeakerIdentity(name="Alice Dup")
        db.session.add_all([alice, alice_dup])
        db.session.flush()

        # Voiceprints:
        # - post1 SPEAKER_00: verified Host Alice
        # - post1 SPEAKER_01: unknown (vec near [0, 1, 0, 0])
        # - post2 SPEAKER_00: unknown (vec near [0, 1, 0, 0]) -> should group with post1 SPEAKER_01!
        # - post3 SPEAKER_00: review suggestion for Alice Dup
        # - post3 SPEAKER_01: unknown (vec near [0, 0.99, 0.14, 0]) -> will auto-match when group assigned!
        b_alice, dim = pack_embedding([1.0, 0.0, 0.0, 0.0])
        b_unk_a, _ = pack_embedding([0.0, 1.0, 0.0, 0.0])
        b_unk_b, _ = pack_embedding([0.0, 0.98, 0.19, 0.0])
        b_review, _ = pack_embedding([0.55, 0.0, 0.835, 0.0])
        b_other, _ = pack_embedding([0.0, 0.0, 0.0, 1.0])

        vp_alice = SpeakerVoiceprint(
            post_id=post1.id,
            speaker_label="SPEAKER_00",
            model="pyannote/speaker-diarization-3.1:speaker-embeddings",
            space=CANONICAL_WESPEAKER_SPACE,
            dim=dim,
            embedding=b_alice,
            source="server",
            identity_id=alice.id,
            match_status="verified",
        )
        vp_unk_1 = SpeakerVoiceprint(
            post_id=post1.id,
            speaker_label="SPEAKER_01",
            model="pyannote/speaker-diarization-3.1:speaker-embeddings",
            space=CANONICAL_WESPEAKER_SPACE,
            dim=dim,
            embedding=b_unk_a,
            source="server",
            match_status="unknown",
        )
        vp_unk_2 = SpeakerVoiceprint(
            post_id=post2.id,
            speaker_label="SPEAKER_00",
            model="pyannote/speaker-diarization-3.1:speaker-embeddings",
            space=CANONICAL_WESPEAKER_SPACE,
            dim=dim,
            embedding=b_unk_b,
            source="server",
            match_status="unknown",
        )
        vp_review = SpeakerVoiceprint(
            post_id=post3.id,
            speaker_label="SPEAKER_00",
            model="pyannote/speaker-diarization-3.1:speaker-embeddings",
            space=CANONICAL_WESPEAKER_SPACE,
            dim=dim,
            embedding=b_review,
            source="server",
            identity_id=alice_dup.id,
            match_score=0.55,
            match_status="review",
        )
        vp_solo = SpeakerVoiceprint(
            post_id=post3.id,
            speaker_label="SPEAKER_01",
            model="pyannote/speaker-diarization-3.1:speaker-embeddings",
            space=CANONICAL_WESPEAKER_SPACE,
            dim=dim,
            embedding=b_other,
            source="server",
            match_status="unknown",
        )
        db.session.add_all([vp_alice, vp_unk_1, vp_unk_2, vp_review, vp_solo])
        db.session.commit()

        client = app.test_client()

        # 1. GET /api/voices (catalogue)
        res_cat = client.get("/api/voices")
        assert res_cat.status_code == 200
        cat_data = res_cat.get_json()
        assert cat_data["summary"]["identity_count"] == 2
        assert cat_data["summary"]["review_count"] == 1
        assert cat_data["summary"]["unknown_group_count"] == 2
        alice_entry = next(
            i for i in cat_data["identities"] if i["name"] == "Host Alice"
        )
        assert alice_entry["appearance_count"] == 1
        assert alice_entry["appearances"][0]["talk_seconds"] == 10.0

        # Filter catalogue by feed_id
        res_cat_feed = client.get(f"/api/voices?feed_id={feed1.id}")
        assert res_cat_feed.status_code == 200
        assert [i["name"] for i in res_cat_feed.get_json()["identities"]] == [
            "Host Alice"
        ]

        # 2. GET /api/voices/review-queue
        res_q = client.get("/api/voices/review-queue")
        assert res_q.status_code == 200
        q_data = res_q.get_json()
        assert len(q_data["review_cards"]) == 1
        assert q_data["review_cards"][0]["suggested_identity_name"] == "Alice Dup"

        # Unknown group combines vp_unk_1 (post1, feed1) + vp_unk_2 (post2, feed2)
        assert len(q_data["unknown_groups"]) == 2
        multi_group = q_data["unknown_groups"][0]
        assert multi_group["episode_count"] == 2
        assert multi_group["feed_count"] == 2
        assert set(multi_group["voiceprint_ids"]) == {vp_unk_1.id, vp_unk_2.id}
        # Clip from post1 skipped the ad segment and mapped 45..53 -> 25..33 (20s ad removed)
        assert len(multi_group["clips"]) == 1
        clip = multi_group["clips"][0]
        assert clip["text"] == "Hello listeners, great topic today."
        assert clip["processed_start"] == 25.0
        assert clip["processed_end"] == 33.0
        assert clip["audio_available"] is True
        assert clip["audio_url"] == f"/api/posts/guid-alpha-1/audio?feed_id={feed1.id}"

        from app.routes import voices_routes

        def unexpected_clip_work(*args, **kwargs):
            raise AssertionError("Paged requests must defer transcript clip work")

        with monkeypatch.context() as patch:
            patch.setattr(
                voices_routes, "_transcript_end_by_post", unexpected_clip_work
            )
            patch.setattr(
                voices_routes, "_clips_for_group_appearances", unexpected_clip_work
            )
            url = "/api/voices/review-queue?limit=2"
            first = client.get(url).get_json()
            last = client.get(url + "&offset=2").get_json()
            empty = client.get(url + "&offset=3").get_json()
            assert (
                first["summary"]
                == last["summary"]
                == empty["summary"]
                == cat_data["summary"]
            )
            assert first["review_cards"] == [
                dict(q_data["review_cards"][0], clips=None)
            ]
            assert first["unknown_groups"] == [dict(multi_group, clips=None)]
            assert (
                last["review_cards"]
                == empty["review_cards"]
                == empty["unknown_groups"]
                == []
            )
            assert last["unknown_groups"] == [
                dict(q_data["unknown_groups"][1], clips=None)
            ]

        for card in [multi_group, q_data["review_cards"][0]]:
            response = client.post(
                "/api/voices/clips", json={"voiceprint_ids": card["voiceprint_ids"]}
            )
            assert response.status_code == 200
            assert response.get_json()["clips"] == card["clips"]

        # 3. POST /api/voices/assign on the unknown group -> creates "Guest Bob" and verifies both
        res_assign = client.post(
            "/api/voices/assign",
            json={"voiceprint_ids": [vp_unk_1.id], "name": "Guest Bob"},
        )
        assert res_assign.status_code == 200
        assign_data = res_assign.get_json()
        assert assign_data["identity_name"] == "Guest Bob"
        assert assign_data["updated"] == 1
        # Auto-rematch should immediately pick up vp_unk_2 as 'auto' for Guest Bob!
        assert assign_data["match_summary"]["auto"] >= 1
        db.session.expire_all()
        vp_unk_2_refreshed = db.session.get(SpeakerVoiceprint, vp_unk_2.id)
        assert vp_unk_2_refreshed is not None
        assert vp_unk_2_refreshed.match_status == "auto"
        assert vp_unk_2_refreshed.identity is not None
        assert vp_unk_2_refreshed.identity.name == "Guest Bob"

        # 4. POST /api/voices/reject ("not this person") on review card
        res_reject = client.post(
            "/api/voices/reject", json={"voiceprint_ids": [vp_review.id]}
        )
        assert res_reject.status_code == 200
        assert res_reject.get_json()["updated"] == 1
        db.session.expire_all()
        vp_rev_refreshed = db.session.get(SpeakerVoiceprint, vp_review.id)
        assert vp_rev_refreshed is not None
        assert vp_rev_refreshed.identity_id is None
        assert vp_rev_refreshed.match_status == "unknown"

        # 5. PATCH /api/voices/identities/<id> (rename)
        res_rename = client.patch(
            f"/api/voices/identities/{alice.id}", json={"name": "Alice Primary"}
        )
        assert res_rename.status_code == 200
        assert res_rename.get_json()["name"] == "Alice Primary"

        # Duplicate rename fails with 400
        res_dup = client.patch(
            f"/api/voices/identities/{alice_dup.id}", json={"name": "Alice Primary"}
        )
        assert res_dup.status_code == 400

        # 6. POST /api/voices/identities/merge (merge Guest Bob into Alice Primary)
        bob_id = assign_data["identity_id"]
        res_conflict = client.post(
            "/api/voices/identities/merge",
            json={"source_identity_id": bob_id, "target_identity_id": alice.id},
        )
        assert res_conflict.status_code == 409
        conflict_body = res_conflict.get_json()
        assert conflict_body["error"] == "same_post_conflict"
        assert [c["post_id"] for c in conflict_body["conflicts"]] == [post1.id]
        assert {
            v["voiceprint_id"] for v in conflict_body["conflicts"][0]["voiceprints"]
        } == {
            vp_alice.id,
            vp_unk_1.id,
        }
        db.session.expire_all()
        assert db.session.get(SpeakerIdentity, bob_id) is not None

        res_merge = client.post(
            "/api/voices/identities/merge",
            json={
                "source_identity_id": bob_id,
                "target_identity_id": alice.id,
                "allow_same_post_ids": [post1.id],
            },
        )
        assert res_merge.status_code == 200
        assert res_merge.get_json()["reassigned"] == 2
        db.session.expire_all()
        assert db.session.get(SpeakerIdentity, bob_id) is None


# ---------------------------------------------------------------------------
# 4. Admin-only auth enforcement
# ---------------------------------------------------------------------------


def test_voice_pagination_and_clip_validation(tmp_path: Path) -> None:
    app = _make_voices_app(tmp_path)
    with app.app_context():
        db.create_all()
        client = app.test_client()
        for args in (
            "limit=0",
            "limit=101",
            "limit=x",
            "offset=1",
            "limit=1&offset=-1",
            "limit=1&offset=y",
        ):
            assert client.get("/api/voices/review-queue?" + args).status_code == 400
        for ids in ([], [True], ["1"], [0], [2**63], None):
            assert (
                client.post(
                    "/api/voices/clips", json={"voiceprint_ids": ids}
                ).status_code
                == 400
            )
        assert (
            client.post("/api/voices/clips", json={"voiceprint_ids": [999]}).status_code
            == 404
        )


def test_voices_api_enforces_admin_auth(tmp_path: Path) -> None:
    app = _make_voices_app(tmp_path, require_auth=True)
    with app.app_context():
        db.create_all()
        admin = User(username="admin", password_hash="x", role="admin")
        regular = User(username="listener", password_hash="x", role="user")
        db.session.add_all([admin, regular])
        db.session.commit()
        admin_id = admin.id
        regular_id = regular.id

    active_user: dict[str, AuthenticatedUser | None] = {"current": None}

    @app.before_request
    def _inject_user() -> None:
        g.current_user = active_user["current"]

    client = app.test_client()

    # Unauthenticated -> 401
    assert client.get("/api/voices").status_code == 401
    assert client.get("/api/voices/review-queue").status_code == 401
    assert (
        client.post("/api/voices/clips", json={"voiceprint_ids": [1]}).status_code
        == 401
    )
    assert (
        client.post(
            "/api/voices/assign", json={"voiceprint_ids": [1], "name": "X"}
        ).status_code
        == 401
    )

    # Regular user -> 403
    active_user["current"] = AuthenticatedUser(
        id=regular_id, username="listener", role="user"
    )
    assert client.get("/api/voices").status_code == 403
    assert client.get("/api/voices/review-queue").status_code == 403
    assert (
        client.post("/api/voices/clips", json={"voiceprint_ids": [1]}).status_code
        == 403
    )
    assert (
        client.post(
            "/api/voices/assign", json={"voiceprint_ids": [1], "name": "X"}
        ).status_code
        == 403
    )
    assert client.post("/api/voices/match", json={}).status_code == 403
    assert client.get("/api/voices/voiceprints/1/clips").status_code == 403

    # Admin user -> 200
    active_user["current"] = AuthenticatedUser(
        id=admin_id, username="admin", role="admin"
    )
    assert client.get("/api/voices").status_code == 200
    assert client.get("/api/voices/review-queue").status_code == 200
    assert client.post("/api/voices/match", json={}).status_code == 200


# ---------------------------------------------------------------------------
# 5. Cut-window fallback parity with AudioProcessor & chapter_data
# ---------------------------------------------------------------------------


def test_removed_windows_fallback_matches_audio_processor_exactly(
    tmp_path: Path,
) -> None:
    app = _make_voices_app(tmp_path, require_auth=False)
    with app.app_context():
        db.create_all()
        feed = Feed(title="Legacy Feed", rss_url="https://example.com/legacy.xml")
        db.session.add(feed)
        db.session.flush()

        # Legacy post with removed_ad_windows=None and refined boundaries on one ad block.
        post = Post(
            feed_id=feed.id,
            guid="guid-legacy-cut",
            download_url="https://example.com/legacy.mp3",
            title="Legacy Episode",
            whitelisted=True,
            removed_ad_windows=None,
            refined_ad_boundaries=[
                {
                    "orig_start": 100.0,
                    "orig_end": 140.0,
                    "refined_start": 102.0,
                    "refined_end": 138.0,
                }
            ],
        )
        db.session.add(post)
        db.session.flush()

        mc = ModelCall(
            post_id=post.id,
            first_segment_sequence_num=0,
            last_segment_sequence_num=6,
            model_name="test-llm",
            prompt="p",
            status="success",
        )
        db.session.add(mc)
        db.session.flush()

        # Segments exercising:
        # - short isolated ad (5s < min_ad_segment_length_seconds) -> dropped by merger
        # - low-confidence ad (0.4 < min_confidence) -> ignored by AudioProcessor
        # - two nearby ad segments (100..115 and 125..140, 10s gap) -> merged + refined to 102..138
        # - tail ad near episode end (260..285 of 300s, 15s from end < 60s sep) -> extended to 300s
        segs = [
            TranscriptSegment(
                post_id=post.id,
                sequence_num=0,
                start_time=10.0,
                end_time=15.0,
                text="tiny ad",
                speaker_label="SPEAKER_00",
            ),
            TranscriptSegment(
                post_id=post.id,
                sequence_num=1,
                start_time=40.0,
                end_time=60.0,
                text="low confidence ad",
                speaker_label="SPEAKER_00",
            ),
            TranscriptSegment(
                post_id=post.id,
                sequence_num=2,
                start_time=100.0,
                end_time=115.0,
                text="sponsor part 1",
                speaker_label="SPEAKER_00",
            ),
            TranscriptSegment(
                post_id=post.id,
                sequence_num=3,
                start_time=115.0,
                end_time=125.0,
                text="brief transition",
                speaker_label="SPEAKER_00",
            ),
            TranscriptSegment(
                post_id=post.id,
                sequence_num=4,
                start_time=125.0,
                end_time=140.0,
                text="sponsor part 2",
                speaker_label="SPEAKER_00",
            ),
            TranscriptSegment(
                post_id=post.id,
                sequence_num=5,
                start_time=260.0,
                end_time=285.0,
                text="outro sponsor",
                speaker_label="SPEAKER_00",
            ),
            TranscriptSegment(
                post_id=post.id,
                sequence_num=6,
                start_time=285.0,
                end_time=300.0,
                text="bye",
                speaker_label="SPEAKER_00",
            ),
        ]
        db.session.add_all(segs)
        db.session.flush()

        db.session.add_all(
            [
                Identification(
                    transcript_segment_id=segs[0].id,
                    model_call_id=mc.id,
                    label="ad",
                    confidence=0.95,
                ),
                Identification(
                    transcript_segment_id=segs[1].id,
                    model_call_id=mc.id,
                    label="ad",
                    confidence=0.40,
                ),
                Identification(
                    transcript_segment_id=segs[2].id,
                    model_call_id=mc.id,
                    label="ad",
                    confidence=0.95,
                ),
                Identification(
                    transcript_segment_id=segs[4].id,
                    model_call_id=mc.id,
                    label="ad",
                    confidence=0.95,
                ),
                Identification(
                    transcript_segment_id=segs[5].id,
                    model_call_id=mc.id,
                    label="ad",
                    confidence=0.95,
                ),
            ]
        )
        db.session.commit()

        # Compute windows directly via AudioProcessor's exact pipeline.
        processor = AudioProcessor(config=runtime_config, db_session=db.session)
        ad_blocks = processor.get_ad_segments(post)
        merged_ms = processor.merge_ad_segments(
            duration_ms=round(300.0 * 1000),
            ad_segments=ad_blocks,
            min_ad_segment_length_seconds=float(
                runtime_config.output.min_ad_segment_length_seconds
            ),
            min_ad_segment_separation_seconds=float(
                runtime_config.output.min_ad_segement_separation_seconds
            ),
        )
        effective_ms = processor._effective_removed_windows(
            merged_ms, int(runtime_config.output.fade_ms)
        )
        expected_windows = [(s / 1000.0, e / 1000.0) for s, e in effective_ms]

        fallback_windows = _removed_windows_for_post(post, segs)
        assert fallback_windows == expected_windows
        # Sanity check: short ad (10..15) and low-conf ad (40..60) were excluded,
        # while the merged/refined mid-roll and tail-extended outro are present.
        assert len(fallback_windows) == 2
        assert fallback_windows[0][0] >= 102.0
        assert fallback_windows[1][1] <= 300.0 and fallback_windows[1][1] > 285.0


def test_removed_windows_fallback_uses_chapter_data_chapters_removed(
    tmp_path: Path,
) -> None:
    app = _make_voices_app(tmp_path, require_auth=False)
    with app.app_context():
        db.create_all()
        feed = Feed(
            title="Chapter Feed",
            rss_url="https://example.com/ch.xml",
            ad_detection_strategy="chapter",
        )
        db.session.add(feed)
        db.session.flush()

        post = Post(
            feed_id=feed.id,
            guid="guid-chapter-cut",
            download_url="https://example.com/ch.mp3",
            title="Chapter Episode",
            whitelisted=True,
            removed_ad_windows=None,
            chapter_data=json.dumps(
                {
                    "chapters_kept": [
                        {"title": "Intro", "start_time": 0.0, "end_time": 60.0}
                    ],
                    "chapters_removed": [
                        {"title": "Sponsor A", "start_time": 60.0, "end_time": 90.0},
                        {"title": "Sponsor B", "start_time": 90.0, "end_time": 120.0},
                        {"title": "Outro Ad", "start_time": 300.0, "end_time": 330.0},
                    ],
                }
            ),
        )
        db.session.add(post)
        db.session.commit()

        assert _removed_windows_for_post(post, []) == [
            (60.0, 120.0),
            (300.0, 330.0),
        ]


# ---------------------------------------------------------------------------
# 6. High-volume (>40k segments) SQLite variable limit & /voices SPA route
# ---------------------------------------------------------------------------


def test_review_queue_handles_over_40k_segments_without_sqlite_variable_limit(
    tmp_path: Path,
) -> None:
    import sqlite3

    app = _make_voices_app(tmp_path, require_auth=False)
    db_file = tmp_path / "voices_api.db"

    with app.app_context():
        db.create_all()
        feed = Feed(title="Large Feed", rss_url="https://example.com/large.xml")
        db.session.add(feed)
        db.session.flush()
        post = Post(
            feed_id=feed.id,
            guid="guid-large-40k",
            download_url="https://example.com/large.mp3",
            title="Huge Episode",
            whitelisted=True,
            removed_ad_windows=[],
        )
        db.session.add(post)
        db.session.flush()
        mc = ModelCall(
            post_id=post.id,
            first_segment_sequence_num=0,
            last_segment_sequence_num=41999,
            model_name="test-llm",
            prompt="p",
            status="success",
        )
        db.session.add(mc)
        db.session.flush()

        blob, dim = pack_embedding([1.0, 0.0, 0.0, 0.0])
        db.session.add(
            SpeakerVoiceprint(
                post_id=post.id,
                speaker_label="SPEAKER_00",
                model="pyannote/speaker-diarization-3.1:speaker-embeddings",
                space=CANONICAL_WESPEAKER_SPACE,
                dim=dim,
                embedding=blob,
                source="server",
                match_status="unknown",
            )
        )
        db.session.commit()
        post_id = post.id
        mc_id = mc.id

    # Bulk-insert 42,000 transcript segments + 5,000 ad identifications (well over
    # SQLite's 32,766 SQLITE_MAX_VARIABLE_NUMBER limit).
    with sqlite3.connect(db_file) as conn:
        seg_rows: list[tuple[int, int, float, float, str, str]] = []
        # 5,000 long ad-labelled segments (12s each) that MUST be excluded
        for seq in range(5_000):
            start = float(seq * 12)
            seg_rows.append(
                (post_id, seq, start, start + 12.0, f"Ad read {seq}", "SPEAKER_00")
            )
        # 1 ideal 8s non-ad segment for SPEAKER_00
        target_seq = 5_000
        seg_rows.append(
            (
                post_id,
                target_seq,
                70_000.0,
                70_008.0,
                "Target clean speaker clip!",
                "SPEAKER_00",
            )
        )
        # 36,999 short filler segments for another speaker to push total > 40,000
        for seq in range(5_001, 42_000):
            start = float(71_000 + seq)
            seg_rows.append((post_id, seq, start, start + 0.8, "filler", "SPEAKER_99"))

        conn.executemany(
            "INSERT INTO transcript_segment(post_id, sequence_num, start_time, end_time, text, speaker_label) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            seg_rows,
        )
        ad_seg_ids = conn.execute(
            "SELECT id FROM transcript_segment WHERE post_id = ? AND sequence_num < 5000",
            (post_id,),
        ).fetchall()
        conn.executemany(
            "INSERT INTO identification(transcript_segment_id, model_call_id, label, confidence) "
            "VALUES (?, ?, 'ad', 0.99)",
            [(seg_id, mc_id) for (seg_id,) in ad_seg_ids],
        )
        conn.commit()

    with app.app_context():
        client = app.test_client()
        resp = client.get("/api/voices/review-queue")
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["unknown_groups"]) == 1
        clips = data["unknown_groups"][0]["clips"]
        assert len(clips) == 1
        assert clips[0]["text"] == "Target clean speaker clip!"
        assert clips[0]["processed_start"] == 70_000.0
        assert clips[0]["processed_end"] == 70_008.0


def test_direct_navigation_to_voices_spa_returns_200(tmp_path: Path) -> None:
    from app.routes.main_routes import main_bp

    static_dir = tmp_path / "static"
    static_dir.mkdir()
    templates_dir = Path(__file__).resolve().parents[1] / "app" / "templates"

    # Case 1: With built SPA static/index.html (production Docker layout)
    (static_dir / "index.html").write_text("<!doctype html><div id='root'></div>")
    app_static = Flask(
        __name__,
        static_folder=str(static_dir),
        template_folder=str(templates_dir),
    )
    app_static.config["TESTING"] = True
    app_static.config["SQLALCHEMY_DATABASE_URI"] = (
        f"sqlite:///{tmp_path / 'spa_static.db'}"
    )
    app_static.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app_static)
    app_static.register_blueprint(main_bp)

    with app_static.app_context():
        db.create_all()
        client = app_static.test_client()
        assert client.get("/voices").status_code == 200
        assert b"root" in client.get("/voices").data
        assert client.get("/voices/review").status_code == 200

    # Case 2: Without static/index.html (local dev template fallback)
    (static_dir / "index.html").unlink()
    with app_static.app_context():
        client = app_static.test_client()
        assert client.get("/voices").status_code == 200
        assert client.get("/voices/catalogue").status_code == 200


def test_catalogue_counts_one_appearance_per_label_and_guid_lookup_uses_feed(
    tmp_path: Path,
) -> None:
    from app.auth.feed_tokens import find_post_for_request

    app = _make_voices_app(tmp_path, require_auth=False)
    with app.app_context():
        db.create_all()
        feed1 = Feed(title="Show One", rss_url="https://example.com/one.xml")
        feed2 = Feed(title="Show Two", rss_url="https://example.com/two.xml")
        db.session.add_all([feed1, feed2])
        db.session.flush()
        # The same GUID in two feeds, as the (feed_id, guid) constraint allows.
        post1 = Post(
            feed_id=feed1.id,
            guid="shared-guid",
            download_url="https://example.com/1.mp3",
            title="One",
            whitelisted=True,
        )
        post2 = Post(
            feed_id=feed2.id,
            guid="shared-guid",
            download_url="https://example.com/2.mp3",
            title="Two",
            whitelisted=True,
        )
        host = SpeakerIdentity(name="Host")
        db.session.add_all([post1, post2, host])
        db.session.flush()
        for post, model in ((post1, "m1"), (post2, "m1"), (post2, "m2")):
            blob, dim = pack_embedding((1.0, 0.0, 0.0, 0.0))
            db.session.add(
                SpeakerVoiceprint(
                    post_id=post.id,
                    speaker_label="SPEAKER_00",
                    model=model,
                    space=CANONICAL_WESPEAKER_SPACE,
                    dim=dim,
                    embedding=blob,
                    source="server",
                    identity_id=host.id,
                    match_status="verified",
                )
            )
        db.session.commit()

        payload = app.test_client().get("/api/voices").get_json()
        entry = next(i for i in payload["identities"] if i["name"] == "Host")
        assert entry["appearance_count"] == 2

        with app.test_request_context(f"/?feed_id={feed2.id}"):
            g.feed_token = None
            scoped = find_post_for_request("shared-guid")
            assert scoped is not None and scoped.id == post2.id
        with app.test_request_context("/"):
            g.feed_token = None
            unscoped = find_post_for_request("shared-guid")
            assert unscoped is not None and unscoped.id == post1.id


def test_grouping_ignores_rust_groups_from_a_different_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    from app.routes import voices_routes
    from podcast_processor.voiceprints import UnknownVoiceGroup

    app = _make_voices_app(tmp_path, require_auth=False)
    with app.app_context():
        db.create_all()
        feed = Feed(title="Show", rss_url="https://example.com/snapshot.xml")
        db.session.add(feed)
        db.session.flush()
        post = Post(
            feed_id=feed.id,
            guid="snapshot-guid",
            download_url="https://example.com/s.mp3",
            title="Ep",
            whitelisted=True,
        )
        db.session.add(post)
        db.session.flush()
        blob, dim = pack_embedding((1.0, 0.0, 0.0, 0.0))
        vp = SpeakerVoiceprint(
            post_id=post.id,
            speaker_label="SPEAKER_00",
            model="m",
            space=CANONICAL_WESPEAKER_SPACE,
            dim=dim,
            embedding=blob,
            source="server",
            match_status="unknown",
        )
        db.session.add(vp)
        db.session.commit()
        voices_routes._unknown_group_cache.clear()
        # The sidecar saw a voiceprint (999) inserted after the route loaded rows.
        monkeypatch.setattr(
            voices_routes,
            "_rust_group_unknown",
            lambda threshold, centroid_floor: [
                UnknownVoiceGroup(
                    group_number=int(vp.id),
                    space=CANONICAL_WESPEAKER_SPACE,
                    voiceprint_ids=(int(vp.id), 999),
                    post_ids=(int(post.id),),
                )
            ],
        )
        groups = voices_routes._group_unknown(voices_routes._load_unknown_inputs(), 0.8)
        assert [g.voiceprint_ids for g in groups] == [(int(vp.id),)]


def test_voiceprint_clips_maps_one_appearance_to_processed_audio(
    tmp_path: Path,
) -> None:
    app = _make_voices_app(tmp_path, require_auth=False)
    with app.app_context():
        db.create_all()
        feed = Feed(title="Catalogue Feed", rss_url="https://example.com/cat.xml")
        db.session.add(feed)
        db.session.flush()
        post = Post(
            feed_id=feed.id,
            guid="guid-cat-1",
            download_url="https://example.com/cat.mp3",
            title="Catalogue Episode",
            whitelisted=True,
            removed_ad_windows=[[20.0, 30.0]],
        )
        db.session.add(post)
        db.session.flush()
        for seq, (start, end, label, text) in enumerate(
            [
                (0.0, 8.0, "SPEAKER_00", "Opening words from our host today."),
                (8.0, 16.0, "SPEAKER_01", "Somebody else is talking here."),
                (35.0, 43.0, "SPEAKER_00", "And we are back after the break."),
            ]
        ):
            db.session.add(
                TranscriptSegment(
                    post_id=post.id,
                    sequence_num=seq,
                    start_time=start,
                    end_time=end,
                    text=text,
                    speaker_label=label,
                )
            )
        blob, dim = pack_embedding([1.0, 0.0, 0.0, 0.0])
        vp = SpeakerVoiceprint(
            post_id=post.id,
            speaker_label="SPEAKER_00",
            model="m",
            space=CANONICAL_WESPEAKER_SPACE,
            dim=dim,
            embedding=blob,
            source="server",
            match_status="auto",
        )
        db.session.add(vp)
        db.session.commit()
        vp_id = vp.id
        feed_id = feed.id

        client = app.test_client()
        res = client.get(f"/api/voices/voiceprints/{vp_id}/clips")
        missing = client.get("/api/voices/voiceprints/999999/clips")

    assert missing.status_code == 404
    assert res.status_code == 200
    data = res.get_json()
    assert data["voiceprint_id"] == vp_id
    by_text = {clip["text"]: clip for clip in data["clips"]}
    assert set(by_text) == {
        "Opening words from our host today.",
        "And we are back after the break.",
    }
    after_break = by_text["And we are back after the break."]
    assert (after_break["processed_start"], after_break["processed_end"]) == (
        25.0,
        33.0,
    )
    assert after_break["audio_url"] == f"/api/posts/guid-cat-1/audio?feed_id={feed_id}"


def _seed_two_label_post(tmp_path: Path):
    app = _make_voices_app(tmp_path, require_auth=False)
    with app.app_context():
        db.create_all()
        feed = Feed(title="Show", rss_url="https://example.com/conflict.xml")
        db.session.add(feed)
        db.session.flush()
        post = Post(
            feed_id=feed.id,
            guid="conflict-guid",
            download_url="https://example.com/c.mp3",
            title="Conflict Ep",
            whitelisted=True,
        )
        db.session.add(post)
        db.session.flush()
        manny = SpeakerIdentity(name="Manny")
        db.session.add(manny)
        db.session.flush()
        blob, dim = pack_embedding((1.0, 0.0, 0.0, 0.0))
        vps = []
        for label, status, identity in (
            ("SPEAKER_00", "verified", manny.id),
            ("SPEAKER_01", "unknown", None),
            ("SPEAKER_02", "unknown", None),
        ):
            vp = SpeakerVoiceprint(
                post_id=post.id,
                speaker_label=label,
                model="m",
                space=CANONICAL_WESPEAKER_SPACE,
                dim=dim,
                embedding=blob,
                source="server",
                identity_id=identity,
                match_status=status,
            )
            db.session.add(vp)
            vps.append(vp)
        db.session.commit()
        ids = [int(vp.id) for vp in vps]
        return app, int(post.id), int(manny.id), ids


def test_assign_refuses_two_labels_of_one_post_in_a_single_request(
    tmp_path: Path,
) -> None:
    app, post_id, _manny_id, ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        client = app.test_client()
        res = client.post(
            "/api/voices/assign",
            json={"voiceprint_ids": ids[1:], "name": "Noah"},
        )
        assert res.status_code == 409
        body = res.get_json()
        assert body["error"] == "same_post_conflict"
        (conflict,) = body["conflicts"]
        assert conflict["post_id"] == post_id
        assert conflict["post_title"] == "Conflict Ep"
        assert conflict["feed_title"] == "Show"
        assert {
            v["voiceprint_id"]: v["requested"] for v in conflict["voiceprints"]
        } == {
            ids[1]: True,
            ids[2]: True,
        }
        assert db.session.query(SpeakerIdentity).filter_by(name="Noah").count() == 0


def test_assign_refuses_a_second_label_for_an_existing_verified_one(
    tmp_path: Path,
) -> None:
    app, post_id, _manny_id, ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        client = app.test_client()
        res = client.post(
            "/api/voices/assign", json={"voiceprint_ids": [ids[1]], "name": "Manny"}
        )
        assert res.status_code == 409
        (conflict,) = res.get_json()["conflicts"]
        flags = {v["voiceprint_id"]: v for v in conflict["voiceprints"]}
        assert flags[ids[0]]["requested"] is False
        assert flags[ids[0]]["identity_name"] == "Manny"
        assert flags[ids[0]]["match_status"] == "verified"
        assert flags[ids[1]]["requested"] is True

        allowed = client.post(
            "/api/voices/assign",
            json={
                "voiceprint_ids": [ids[1]],
                "name": "Manny",
                "allow_same_post_ids": [post_id],
            },
        )
        assert allowed.status_code == 200
        db.session.expire_all()
        refreshed = db.session.get(SpeakerVoiceprint, ids[1])
        assert refreshed is not None
        assert refreshed.match_status == "verified"


def test_assign_with_conflicting_episodes_left_out_succeeds(tmp_path: Path) -> None:
    app, _post_id, _manny_id, ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        client = app.test_client()
        res = client.post(
            "/api/voices/assign", json={"voiceprint_ids": [ids[1]], "name": "Manny"}
        )
        assert res.status_code == 409
        left_out = [
            v["voiceprint_id"]
            for c in res.get_json()["conflicts"]
            for v in c["voiceprints"]
            if v["requested"]
        ]
        remaining = [i for i in [ids[1]] if i not in left_out]
        assert remaining == []
        other = client.post(
            "/api/voices/assign", json={"voiceprint_ids": [ids[2]], "name": "Noah"}
        )
        assert other.status_code == 200


def test_assign_rejects_invalid_allow_list(tmp_path: Path) -> None:
    app, _post_id, _manny_id, ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        res = app.test_client().post(
            "/api/voices/assign",
            json={
                "voiceprint_ids": [ids[1]],
                "name": "Manny",
                "allow_same_post_ids": "all",
            },
        )
        assert res.status_code == 400


def test_hold_endpoint_holds_verified_row_and_lists_it_in_the_queue(
    tmp_path: Path,
) -> None:
    app, _post_id, manny_id, ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        client = app.test_client()
        res = client.post("/api/voices/hold", json={"voiceprint_ids": [ids[0]]})
        assert res.status_code == 200
        assert res.get_json()["held"] == 1
        db.session.expire_all()
        row = db.session.get(SpeakerVoiceprint, ids[0])
        assert row is not None
        assert row.match_status == "held"
        assert row.identity_id is None
        assert (
            db.session.query(SpeakerVoiceprintRejection)
            .filter_by(voiceprint_id=ids[0], identity_id=manny_id)
            .count()
            == 1
        )

        queue = client.get("/api/voices/review-queue").get_json()
        assert queue["summary"]["held_count"] == 1
        (card,) = queue["held_cards"]
        assert card["kind"] == "held"
        assert card["card_id"] == f"held-{ids[0]}"
        assert card["voiceprint_ids"] == [ids[0]]
        assert [a["voiceprint_id"] for a in card["appearances"]] == [ids[0]]
        assert all(
            ids[0] not in group["voiceprint_ids"] for group in queue["unknown_groups"]
        )
        assert client.get("/api/voices").get_json()["summary"]["held_count"] == 1

        paged = client.get("/api/voices/review-queue?limit=1&offset=0").get_json()
        assert [c["voiceprint_ids"] for c in paged["held_cards"]] == [[ids[0]]]
        assert paged["unknown_groups"] == []
        next_page = client.get("/api/voices/review-queue?limit=1&offset=1").get_json()
        assert next_page["held_cards"] == []
        assert len(next_page["unknown_groups"]) == 1


def test_hold_endpoint_holds_auto_row_and_matching_skips_it(tmp_path: Path) -> None:
    app, _post_id, manny_id, ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        row = db.session.get(SpeakerVoiceprint, ids[1])
        assert row is not None
        row.identity_id = manny_id
        row.match_status = "auto"
        db.session.commit()
        client = app.test_client()
        res = client.post("/api/voices/hold", json={"voiceprint_ids": [ids[1]]})
        assert res.status_code == 200
        assert client.post("/api/voices/match", json={"all": True}).status_code == 200
        db.session.expire_all()
        row = db.session.get(SpeakerVoiceprint, ids[1])
        assert row is not None
        assert (row.identity_id, row.match_status) == (None, "held")


def test_hold_endpoint_maps_mismatch_to_409_and_validates_input(
    tmp_path: Path, monkeypatch
) -> None:
    from app.routes import voices_routes

    app, _post_id, _manny_id, ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        client = app.test_client()
        assert client.post("/api/voices/hold", json={}).status_code == 400
        assert (
            client.post(
                "/api/voices/hold", json={"voiceprint_ids": [99999]}
            ).status_code
            == 404
        )
        monkeypatch.setattr(
            voices_routes.writer_client,
            "action",
            lambda *args, **kwargs: SimpleNamespace(
                success=False, error="hold_mismatch: voiceprint changed", data=None
            ),
        )
        res = client.post("/api/voices/hold", json={"voiceprint_ids": [ids[0]]})
        assert res.status_code == 409
        assert res.get_json()["error"].startswith("hold_mismatch")


def test_writer_same_post_error_maps_to_409(tmp_path: Path, monkeypatch) -> None:
    from app.routes import voices_routes

    app, post_id, _manny_id, ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        client = app.test_client()
        error = "same_post_conflict:" + json.dumps(
            [{"post_id": post_id, "speaker_labels": ["SPEAKER_00", "SPEAKER_01"]}]
        )
        monkeypatch.setattr(
            voices_routes.writer_client,
            "action",
            lambda *args, **kwargs: SimpleNamespace(
                success=False, error=error, data=None
            ),
        )
        res = client.post(
            "/api/voices/assign", json={"voiceprint_ids": [ids[1]], "name": "Noah"}
        )
        assert res.status_code == 409
        (conflict,) = res.get_json()["conflicts"]
        assert {v["voiceprint_id"] for v in conflict["voiceprints"]} == {ids[0], ids[1]}


def test_rust_group_with_two_voiceprints_of_one_post_is_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    from app.routes import voices_routes
    from podcast_processor.voiceprints import UnknownVoiceGroup

    app, post_id, _manny_id, ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        voices_routes._unknown_group_cache.clear()
        monkeypatch.setattr(
            voices_routes,
            "_rust_group_unknown",
            lambda threshold, centroid_floor: [
                UnknownVoiceGroup(
                    group_number=ids[1],
                    space=CANONICAL_WESPEAKER_SPACE,
                    voiceprint_ids=(ids[1], ids[2]),
                    post_ids=(post_id,),
                )
            ],
        )
        groups = voices_routes._group_unknown(voices_routes._load_unknown_inputs(), 0.8)
        assert sorted(g.voiceprint_ids for g in groups) == [(ids[1],), (ids[2],)]


def test_catalogue_is_cached_until_a_voiceprint_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.routes import voices_routes

    app = _make_voices_app(tmp_path, require_auth=False)
    calls = {"n": 0}
    real = voices_routes._voices_catalogue_python

    def counting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(voices_routes, "_rust_voices_catalogue", lambda *a: None)
    monkeypatch.setattr(voices_routes, "_voices_catalogue_python", counting)
    voices_routes._catalogue_cache.clear()

    with app.app_context():
        db.create_all()
        feed = Feed(title="Cache Feed", rss_url="https://example.com/cache.xml")
        db.session.add(feed)
        db.session.flush()
        post = Post(
            feed_id=feed.id,
            guid="guid-cache",
            download_url="https://example.com/cache.mp3",
            title="Cache Episode",
            whitelisted=True,
        )
        db.session.add(post)
        db.session.flush()
        blob, dim = pack_embedding([1.0, 0.0, 0.0, 0.0])
        vp = SpeakerVoiceprint(
            post_id=post.id,
            speaker_label="SPEAKER_00",
            model="m",
            space=CANONICAL_WESPEAKER_SPACE,
            dim=dim,
            embedding=blob,
            source="server",
            match_status="unknown",
        )
        db.session.add(vp)
        db.session.commit()

        client = app.test_client()
        first = client.get("/api/voices").get_json()
        second = client.get("/api/voices").get_json()
        assert calls["n"] == 1
        assert first == second

        vp.match_status = "review"
        db.session.commit()
        client.get("/api/voices")
        assert calls["n"] == 2

        db.session.add(SpeakerIdentity(name="New Person"))
        db.session.commit()
        client.get("/api/voices")
        assert calls["n"] == 3


# ---------------------------------------------------------------------------
# Review queue sections
# ---------------------------------------------------------------------------

_DIM = 10


def _axes(**weights: float) -> tuple[float, ...]:
    vec = [0.0] * _DIM
    for key, value in weights.items():
        vec[int(key[1:])] = value
    return tuple(vec)


def _seed_queue_sections(
    tmp_path: Path,
) -> tuple[Flask, dict[str, int], dict[str, int]]:
    from app.routes import voices_routes

    voices_routes._queue_sections_cache.clear()
    app = _make_voices_app(tmp_path)
    ids: dict[str, int] = {}
    feeds: dict[str, int] = {}
    with app.app_context():
        db.create_all()
        for name in ("A", "B"):
            feed = Feed(title=f"Show {name}", rss_url=f"https://example.com/{name}.xml")
            db.session.add(feed)
            db.session.flush()
            feeds[name] = int(feed.id)
        manny = SpeakerIdentity(name="Manny")
        noah = SpeakerIdentity(name="Noah")
        ghost = SpeakerIdentity(name="Ghost")
        db.session.add_all([manny, noah, ghost])
        db.session.flush()
        counter = 0

        def add(
            key: str,
            feed: str,
            vec: tuple[float, ...],
            status: str,
            identity: SpeakerIdentity | None = None,
            score: float | None = None,
            seconds: float = 60.0,
            post_id: int | None = None,
        ) -> None:
            nonlocal counter
            if post_id is None:
                counter += 1
                post = Post(
                    feed_id=feeds[feed],
                    guid=f"g{counter}",
                    download_url=f"https://example.com/{counter}.mp3",
                    title=f"Ep {counter}",
                    whitelisted=True,
                )
                db.session.add(post)
                db.session.flush()
                post_id = int(post.id)
            blob, dim = pack_embedding(vec)
            row = SpeakerVoiceprint(
                post_id=post_id,
                speaker_label="SPEAKER_00",
                model="m",
                space=CANONICAL_WESPEAKER_SPACE,
                dim=dim,
                embedding=blob,
                source="server",
                identity_id=identity.id if identity else None,
                match_status=status,
                match_score=score,
                clean_seconds=seconds,
            )
            db.session.add(row)
            db.session.flush()
            ids[key] = int(row.id)

        add("manny_v", "A", _axes(a0=1), "verified", manny)
        add("noah_v", "A", _axes(a1=1), "verified", noah)
        near_manny = _axes(a0=1, a8=0.05)
        add("sug", "A", near_manny, "review", manny, 0.75)
        add("sug_edge", "B", near_manny, "review", manny, 0.70)
        add("low_score", "A", near_manny, "review", manny, 0.69)
        add("tie", "A", _axes(a0=1, a1=1), "review", manny, 0.85)
        add("no_centroid", "B", _axes(a9=1), "review", ghost, 0.72)
        add("held", "B", _axes(a7=1, a8=0.1), "held")
        add("rec_1", "A", _axes(a2=1), "unknown")
        add("rec_2", "B", _axes(a2=1), "unknown")
        add("guest", "A", _axes(a3=1), "unknown", seconds=300.0)
        add("short_edge", "A", _axes(a4=1), "unknown", seconds=299.9)
        add("short", "B", _axes(a5=1), "unknown", seconds=10.0)
        db.session.commit()
    return app, ids, feeds


def _section(client: Any, name: str, query: str = "") -> dict[str, Any]:
    res = client.get(f"/api/voices/review-queue?section={name}{query}")
    assert res.status_code == 200
    return res.get_json()


def _card_ids(body: dict[str, Any]) -> set[int]:
    return {i for card in body["cards"] for i in card["voiceprint_ids"]}


def test_queue_sections_membership_and_counts(tmp_path: Path) -> None:
    app, ids, _feeds = _seed_queue_sections(tmp_path)
    with app.app_context():
        client = app.test_client()
        expected = {
            "suggestions": {ids["sug"], ids["sug_edge"], ids["no_centroid"]},
            "low_confidence": {ids["low_score"], ids["tie"]},
            "held": {ids["held"]},
            "recurring": {ids["rec_1"], ids["rec_2"]},
            "guests": {ids["guest"]},
            "short": {ids["short_edge"], ids["short"]},
        }
        for name, vp_ids in expected.items():
            body = _section(client, name)
            assert _card_ids(body) == vp_ids, name
            assert body["section"] == name
            assert body["counts"] == {
                "suggestions": 3,
                "low_confidence": 2,
                "held": 1,
                "recurring": 1,
                "guests": 1,
                "short": 2,
            }
        recurring = _section(client, "recurring")["cards"]
        assert [c["episode_count"] for c in recurring] == [2]
        assert recurring[0]["kind"] == "unknown_group"
        assert _section(client, "suggestions")["cards"][0]["kind"] == "review"
        assert _section(client, "held")["cards"][0]["kind"] == "held"
        assert client.get("/api/voices/review-queue?section=nope").status_code == 400


def test_queue_sections_score_and_lead_thresholds_are_configurable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, ids, _feeds = _seed_queue_sections(tmp_path)
    with app.app_context():
        client = app.test_client()
        monkeypatch.setenv("VOICEPRINT_SUGGESTION_MIN_SCORE", "0.80")
        body = _section(client, "suggestions")
        assert _card_ids(body) == set()
        assert body["counts"]["low_confidence"] == 5

        monkeypatch.setenv("VOICEPRINT_SUGGESTION_MIN_SCORE", "0.70")
        # Only an identity with no centroid has an unbounded lead.
        monkeypatch.setenv("VOICEPRINT_SUGGESTION_MIN_LEAD", "1.5")
        assert _card_ids(_section(client, "suggestions")) == {ids["no_centroid"]}
        monkeypatch.setenv("VOICEPRINT_SUGGESTION_MIN_LEAD", "0.0")
        assert ids["tie"] in _card_ids(_section(client, "suggestions"))


def test_queue_sections_feed_filter_and_paging(tmp_path: Path) -> None:
    app, ids, feeds = _seed_queue_sections(tmp_path)
    with app.app_context():
        client = app.test_client()
        only_b = f"&feed_id={feeds['B']}"
        body = _section(client, "suggestions", only_b)
        assert _card_ids(body) == {ids["sug_edge"], ids["no_centroid"]}
        assert body["counts"] == {
            "suggestions": 2,
            "low_confidence": 0,
            "held": 1,
            "recurring": 1,
            "guests": 0,
            "short": 1,
        }
        # A group belongs to a feed when any of its voiceprints does.
        assert _card_ids(_section(client, "recurring", only_b)) == {
            ids["rec_1"],
            ids["rec_2"],
        }
        assert {f["title"] for f in body["feeds"]} == {"Show A", "Show B"}

        first = _section(client, "suggestions", "&limit=2&offset=0")
        second = _section(client, "suggestions", "&limit=2&offset=2")
        assert len(first["cards"]) == 2 and len(second["cards"]) == 1
        assert _card_ids(first).isdisjoint(_card_ids(second))
        assert first["counts"]["suggestions"] == 3
        assert first["cards"][0]["clips"] is None
        assert _section(client, "short", "&limit=1&offset=1")["cards"] != []
        assert _section(client, "short", "&limit=1&offset=2")["cards"] == []


def test_review_queue_without_section_keeps_flat_shape(tmp_path: Path) -> None:
    app, _ids, _feeds = _seed_queue_sections(tmp_path)
    with app.app_context():
        body = app.test_client().get("/api/voices/review-queue").get_json()
        assert len(body["review_cards"]) == 5
        assert len(body["held_cards"]) == 1
        assert len(body["unknown_groups"]) == 4
        assert "cards" not in body


def test_queue_suggestions_come_highest_score_first(tmp_path: Path) -> None:
    app, ids, _feeds = _seed_queue_sections(tmp_path)
    with app.app_context():
        client = app.test_client()
        order = [
            c["voiceprint_ids"][0] for c in _section(client, "suggestions")["cards"]
        ]
        assert order == [ids["sug"], ids["no_centroid"], ids["sug_edge"]]
        low = [
            c["voiceprint_ids"][0] for c in _section(client, "low_confidence")["cards"]
        ]
        assert low == [ids["tie"], ids["low_score"]]


def test_queue_suggestions_can_sort_newest_first(tmp_path: Path) -> None:
    app, ids, _feeds = _seed_queue_sections(tmp_path)
    with app.app_context():
        client = app.test_client()
        newest = [
            c["voiceprint_ids"][0]
            for c in _section(client, "suggestions", "&sort=newest")["cards"]
        ]
        # Seeded posts get increasing ids with no release dates; newest is the
        # highest post id, which is the last one added.
        assert newest == [ids["no_centroid"], ids["sug_edge"], ids["sug"]]
        bad = client.get("/api/voices/review-queue?section=suggestions&sort=loudest")
        assert bad.status_code == 400


def test_queue_sends_voices_under_a_minute_to_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.routes import voices_routes

    monkeypatch.setenv("VOICEPRINT_REVIEW_MIN_TALK_SECONDS", "61")
    app, ids, _feeds = _seed_queue_sections(tmp_path)
    voices_routes._queue_sections_cache.clear()
    with app.app_context():
        client = app.test_client()
        # Seeded voices have 60 s of clean audio, now under the 61 s floor;
        # the two recurring voiceprints total 120 s and stay recurring.
        assert _card_ids(_section(client, "suggestions")) == set()
        assert ids["sug"] in _card_ids(_section(client, "low_confidence"))
        assert _card_ids(_section(client, "held")) == set()
        assert _card_ids(_section(client, "recurring")) == {ids["rec_1"], ids["rec_2"]}
        short = _card_ids(_section(client, "short"))
        assert {ids["held"], ids["short"], ids["short_edge"]} <= short


def test_backfill_status_lists_unmatched_episodes_until_they_have_voices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import podcast_processor.voiceprint_backfill as backfill

    app = _make_voices_app(tmp_path)
    with app.app_context():
        db.create_all()
        feed = Feed(title="Skip Feed", rss_url="https://example.com/skip.xml")
        db.session.add(feed)
        db.session.flush()
        posts = []
        for n in (1, 2):
            post = Post(
                feed_id=feed.id,
                guid=f"skip-{n}",
                download_url=f"https://example.com/skip{n}.mp3",
                title=f"Skip {n}",
                whitelisted=True,
            )
            db.session.add(post)
            db.session.flush()
            posts.append(post)
        blob, dim = pack_embedding([1.0, 0.0, 0.0, 0.0])
        db.session.add(
            SpeakerVoiceprint(
                post_id=posts[1].id,
                speaker_label="SPEAKER_00",
                model="m",
                space=CANONICAL_WESPEAKER_SPACE,
                dim=dim,
                embedding=blob,
                source="server",
                match_status="unknown",
            )
        )
        db.session.commit()
        skipped = [
            {"post_id": posts[0].id, "reason": "ambiguous_labels"},
            {"post_id": posts[1].id, "reason": "ambiguous_labels"},
        ]
        monkeypatch.setattr(
            backfill,
            "read_status",
            lambda _app: {"running": False, "done": 0, "skipped_posts": skipped},
        )
        first_id, feed_id = posts[0].id, feed.id
        body = app.test_client().get("/api/voices/backfill").get_json()

    assert body["unmatched"] == [
        {
            "post_id": first_id,
            "post_guid": "skip-1",
            "title": "Skip 1",
            "feed_id": feed_id,
            "feed_title": "Skip Feed",
            "reason": "ambiguous_labels",
        }
    ]


def test_guid_lookup_ignores_a_feed_the_session_user_cannot_see(
    tmp_path: Path,
) -> None:
    from app.auth.feed_tokens import find_post_for_request

    app = _make_voices_app(tmp_path, require_auth=True)
    with app.app_context():
        db.create_all()
        for feed_id in (1, 2, 3):
            db.session.add(
                Feed(id=feed_id, title=f"F{feed_id}", rss_url=f"https://a/{feed_id}")
            )
            db.session.add(
                Post(
                    id=feed_id,
                    feed_id=feed_id,
                    guid="shared-guid",
                    download_url=f"https://a/{feed_id}.mp3",
                    title=f"Episode {feed_id}",
                )
            )
        user = User(username="listener", password_hash="x", role="user")
        db.session.add(user)
        db.session.flush()
        db.session.add(UserFeed(user_id=user.id, feed_id=3))
        db.session.commit()
        listener = AuthenticatedUser(user.id, "listener", "user")
        admin = AuthenticatedUser(99, "admin", "admin")
        token = SimpleNamespace(resource_feed_id=2)

        def lookup(
            query: str, who: AuthenticatedUser | None, feed_token: Any = None
        ) -> int | None:
            with app.test_request_context(f"/{query}"):
                g.current_user = who
                g.feed_token = feed_token
                post = find_post_for_request("shared-guid")
                return post.id if post is not None else None

        assert lookup("?feed_id=2", listener) is None
        assert lookup("?feed_id=2", None) is None
        assert lookup("?feed_id=1", listener) == 1
        assert lookup("?feed_id=3", listener) == 3
        assert lookup("", listener) == 1
        assert lookup("?feed_id=2", admin) == 2
        assert lookup("?feed_id=2", listener, token) == 2


def test_catalogue_and_queue_caches_miss_after_a_reimport_changes_an_embedding(
    tmp_path: Path,
) -> None:
    from app.routes import voices_routes
    from app.writer.actions.voiceprints import upsert_voiceprints_backfill_action

    app, post_id, _manny_id, _ids = _seed_two_label_post(tmp_path)
    with app.app_context():

        def reimport(vector: tuple[float, ...]) -> tuple[Any, ...]:
            blob, dim = pack_embedding(vector)
            upsert_voiceprints_backfill_action(
                {
                    "items": [
                        {
                            "post_id": post_id,
                            "speaker_label": "SPEAKER_01",
                            "model": "m",
                            "space": CANONICAL_WESPEAKER_SPACE,
                            "dim": dim,
                            "embedding_b64": base64.b64encode(blob).decode(),
                        }
                    ]
                }
            )
            db.session.commit()
            return voices_routes._catalogue_fingerprint()

        first = reimport((1.0, 0.0, 0.0, 0.0))
        assert voices_routes._catalogue_fingerprint() == first
        assert reimport((0.0, 1.0, 0.0, 0.0)) != first


@pytest.mark.parametrize("bad_id", [12.9, 0, -1, True, "1", None, 2**63])
@pytest.mark.parametrize("action", ["assign", "reject"])
def test_assign_and_reject_refuse_ids_that_are_not_positive_integers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, bad_id: Any
) -> None:
    from app.routes import voices_routes

    app, _post_id, _manny_id, ids = _seed_two_label_post(tmp_path)
    sent: list[Any] = []
    monkeypatch.setattr(
        voices_routes.writer_client, "action", lambda *args, **_: sent.append(args)
    )
    with app.app_context():
        res = app.test_client().post(
            f"/api/voices/{action}",
            json={"voiceprint_ids": [ids[1], bad_id], "name": "Noah"},
        )
        assert res.status_code == 400
        assert res.get_json() == {"error": "voiceprint_ids must be positive integers."}
        assert sent == []


def test_hold_endpoint_accepts_more_ids_than_one_sql_batch(tmp_path: Path) -> None:
    app, post_id, _manny_id, _ids = _seed_two_label_post(tmp_path)
    with app.app_context():
        blob, dim = pack_embedding((1.0, 0.0, 0.0, 0.0))
        rows = [
            SpeakerVoiceprint(
                post_id=post_id,
                speaker_label=f"EXTRA_{n}",
                model="m",
                space=CANONICAL_WESPEAKER_SPACE,
                dim=dim,
                embedding=blob,
                source="server",
                match_status="unknown",
            )
            for n in range(501)
        ]
        db.session.add_all(rows)
        db.session.commit()
        res = app.test_client().post(
            "/api/voices/hold", json={"voiceprint_ids": [row.id for row in rows]}
        )
        assert res.status_code == 200
        assert res.get_json() == {"held": 501}
