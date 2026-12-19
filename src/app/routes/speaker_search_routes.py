"""Listener-facing search over what a person said, with playable matches."""

from flask import Blueprint, Response, g, jsonify, request

from app.speaker_history import (
    accessible_feed_ids,
    get_identity,
    voiceprint_feed_ids,
)
from app.speaker_search import search_speaker_speech

speaker_search_bp = Blueprint("speaker_search", __name__)

MIN_QUERY_CHARS = 2
MAX_QUERY_CHARS = 100
DEFAULT_LIMIT = 50
MAX_LIMIT = 100


@speaker_search_bp.route("/api/people/<int:identity_id>/speech", methods=["GET"])
def search_person_speech(identity_id: int) -> Response | tuple[Response, int]:
    query = (request.args.get("q") or "").strip()
    if not MIN_QUERY_CHARS <= len(query) <= MAX_QUERY_CHARS:
        return (
            jsonify(
                {"error": f"q must be {MIN_QUERY_CHARS}-{MAX_QUERY_CHARS} characters"}
            ),
            400,
        )
    raw_limit = request.args.get("limit", "")
    try:
        limit = int(raw_limit) if raw_limit else DEFAULT_LIMIT
    except ValueError:
        limit = 0
    if not 1 <= limit <= MAX_LIMIT:
        return jsonify({"error": f"limit must be 1-{MAX_LIMIT}"}), 400

    feed_ids = voiceprint_feed_ids(
        accessible_feed_ids(getattr(g, "current_user", None))
    )
    if get_identity(identity_id, feed_ids) is None:
        return jsonify({"error": "Person not found"}), 404

    rows = search_speaker_speech(identity_id, feed_ids, query, limit + 1)
    return jsonify({"results": rows[:limit], "truncated": len(rows) > limit})
