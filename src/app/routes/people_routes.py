"""Listener-facing people pages: who appears where, and how much they speak."""

from __future__ import annotations

import math

from flask import Blueprint, Response, g, jsonify, request

from app.speaker_analytics import get_speaker_analytics
from app.speaker_history import (
    accessible_feed_ids,
    get_identity,
    get_speaker_appearances,
    list_people,
    voiceprint_feed_ids,
)

people_bp = Blueprint("people", __name__)

DEFAULT_MIN_SECONDS = 60.0
MAX_MIN_SECONDS = 3600.0


def _min_seconds() -> float | None:
    raw = request.args.get("min_seconds")
    if raw is None or raw == "":
        return DEFAULT_MIN_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0 or value > MAX_MIN_SECONDS:
        return None
    return value


def _bad_min_seconds() -> tuple[Response, int]:
    return (
        jsonify(
            {"error": f"min_seconds must be a number from 0 to {MAX_MIN_SECONDS:g}"}
        ),
        400,
    )


def _feed_ids() -> list[int]:
    user = getattr(g, "current_user", None)
    return voiceprint_feed_ids(accessible_feed_ids(user))


@people_bp.route("/api/people", methods=["GET"])
def api_list_people() -> Response | tuple[Response, int]:
    min_seconds = _min_seconds()
    if min_seconds is None:
        return _bad_min_seconds()
    return jsonify({"people": list_people(_feed_ids(), min_seconds)})


@people_bp.route("/api/people/<int:identity_id>", methods=["GET"])
def api_get_person(identity_id: int) -> Response | tuple[Response, int]:
    min_seconds = _min_seconds()
    if min_seconds is None:
        return _bad_min_seconds()
    feed_ids = _feed_ids()
    identity = get_identity(identity_id, feed_ids)
    if identity is None:
        return jsonify({"error": "Person not found"}), 404
    return jsonify(
        {
            "identity": identity,
            "appearances": get_speaker_appearances(identity_id, feed_ids, min_seconds),
            "analytics": get_speaker_analytics(identity_id, feed_ids, min_seconds),
        }
    )
