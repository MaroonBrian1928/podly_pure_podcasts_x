"""Year-in-review ("Wrapped") summary of downloaded episodes.

Podly keeps one running download count per episode, with no per-user or
per-time record, so an episode counts toward a user's Wrapped when it belongs
to a feed they subscribe to and has been downloaded at least once. The year is
the episode's release year.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from flask import Blueprint, current_app, g, jsonify, request
from flask.typing import ResponseReturnValue

from app.extensions import db
from app.models import (
    Feed,
    Identification,
    ModelCall,
    Post,
    ProcessingJob,
    TranscriptSegment,
    User,
    UserFeed,
)
from app.routes.post_stats_utils import (
    _subtract_removed_windows,
    merge_time_windows,
    parse_time_windows,
)
from app.wrapped_ads import AdLine, feed_identity, most_repeated_ad, top_sponsors
from app.wrapped_rhythm import clockwork, release_hours

wrapped_bp = Blueprint("wrapped", __name__)

TOP_LIMIT = 5
MIN_YEAR = 1900
MAX_YEAR = 2999
AD_HEAVY_MIN_EPISODES = 3


@dataclass(frozen=True)
class WrappedEpisode:
    post_id: int
    guid: str
    title: str
    feed_id: int
    feed_title: str
    feed_image_url: str | None
    image_url: str | None
    release_date: datetime
    downloads: int
    original_seconds: float | None
    duration_seconds: float | None
    cut_windows: list[tuple[float, float]] | None
    bleeps: int | None = None

    @property
    def ad_seconds(self) -> float | None:
        if self.cut_windows is None:
            return None
        return sum(end - start for start, end in self.cut_windows)

    @property
    def source_seconds(self) -> float | None:
        """Pre-cut length. Chapter-based cuts leave no recorded original, so
        it is rebuilt from the processed runtime plus the removed time."""
        if self.original_seconds is not None:
            return self.original_seconds
        ad_seconds = self.ad_seconds
        if self.duration_seconds is None or ad_seconds is None:
            return None
        return self.duration_seconds + ad_seconds

    @property
    def ad_free_seconds(self) -> float:
        ad_seconds = self.ad_seconds
        if self.original_seconds is not None and ad_seconds is not None:
            return max(self.original_seconds - ad_seconds, 0.0)
        return float(self.duration_seconds or 0)


def _parse_cut_windows(raw: Any, original: Any) -> list[tuple[float, float]] | None:
    """Windows the cutter recorded; None when the episode has no cut record."""
    if raw is None or original is None or not isinstance(raw, list):
        return None
    windows: list[tuple[float, float]] = []
    for item in raw:
        try:
            start, end = float(item[0]), float(item[1])
        except TypeError, ValueError, IndexError, KeyError:
            continue
        if end > start:
            windows.append((start, end))
    return windows


def _parse_chapter_cuts(raw: Any) -> list[tuple[float, float]] | None:
    """Chapters removed by chapter-based ad removal, as cut windows."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except TypeError, ValueError:
        return None
    if not isinstance(data, dict) or "chapters_removed" not in data:
        return None
    # The cutter removes overlapping or touching chapters as one break.
    return merge_time_windows(
        parse_time_windows(data["chapters_removed"]), gap_seconds=0.0
    )


def _audible_bleeps(
    raw: Any, cut_windows: list[tuple[float, float]] | None
) -> int | None:
    """Bleeps still in the delivered audio. Bleeps are recorded on the source
    timeline, so any that fall wholly inside a cut ad were never heard."""
    if not isinstance(raw, list):
        return None
    bleeps = parse_time_windows(raw)
    if not cut_windows:
        return len(bleeps)
    return sum(1 for b in bleeps if _subtract_removed_windows(b, cut_windows))


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _downloaded(query: Any, feed_ids: list[int] | None, year: int | None) -> Any:
    """Restrict a Post query to downloaded episodes in scope (and year)."""
    query = query.filter(Post.download_count >= 1, Post.release_date.isnot(None))
    if feed_ids is not None:
        query = query.filter(Post.feed_id.in_(feed_ids))
    if year is not None:
        # release_date is stored as naive UTC
        query = query.filter(
            Post.release_date >= datetime(year, 1, 1),
            Post.release_date < datetime(year + 1, 1, 1),
        )
    return query


def _available_years(feed_ids: list[int] | None) -> list[int]:
    if feed_ids == []:
        return []
    rows = _downloaded(db.session.query(Post.release_date), feed_ids, None).all()
    return sorted({_as_utc(row[0]).year for row in rows}, reverse=True)


def _load_episodes(feed_ids: list[int] | None, year: int) -> list[WrappedEpisode]:
    if feed_ids == []:
        return []
    query = _downloaded(
        db.session.query(
            Post.id,
            Post.guid,
            Post.title,
            Post.feed_id,
            Feed.title,
            Feed.image_url,
            Post.image_url,
            Post.release_date,
            Post.download_count,
            Post.original_duration_seconds,
            Post.duration,
            Post.removed_ad_windows,
            Post.bleep_windows,
            Post.chapter_data,
        ).join(Feed, Feed.id == Post.feed_id),
        feed_ids,
        year,
    )

    episodes = []
    for row in query.all():
        cut_windows = _parse_cut_windows(row[11], row[9])
        if cut_windows is None:
            cut_windows = _parse_chapter_cuts(row[13])
        episodes.append(_episode_from_row(row, cut_windows))
    return episodes


def _episode_from_row(
    row: Any, cut_windows: list[tuple[float, float]] | None
) -> WrappedEpisode:
    return WrappedEpisode(
        post_id=row[0],
        guid=row[1],
        title=row[2],
        feed_id=row[3],
        feed_title=row[4],
        feed_image_url=row[5],
        image_url=row[6],
        release_date=_as_utc(row[7]),
        downloads=int(row[8] or 0),
        original_seconds=float(row[9]) if row[9] is not None else None,
        duration_seconds=float(row[10]) if row[10] is not None else None,
        cut_windows=cut_windows,
        bleeps=_audible_bleeps(row[12], cut_windows),
    )


def _load_ad_lines(
    feed_ids: list[int] | None, year: int, episodes: list[WrappedEpisode]
) -> list[AdLine]:
    """Transcript lines labelled as ads in the given episodes."""
    feed_of = {ep.post_id: ep.feed_id for ep in episodes}
    if not feed_of:
        return []
    # One pass driven from the ad labels, which are far fewer than the
    # episodes' transcript lines. ``post_id + 0`` stops SQLite from instead
    # walking every line of each selected post through the post_id index. A
    # line labelled twice comes back twice, which no per-episode count
    # notices, so no DISTINCT.
    query = (
        db.session.query(TranscriptSegment.post_id, TranscriptSegment.text)
        .join(
            Identification,
            Identification.transcript_segment_id == TranscriptSegment.id,
        )
        .join(Post, Post.id == TranscriptSegment.post_id + 0)
        .filter(Identification.label == "ad")
    )
    return [
        AdLine(post_id=post_id, feed_id=feed_of[post_id], text=text)
        for post_id, text in _downloaded(query, feed_ids, year).all()
        if post_id in feed_of
    ]


_ID_CHUNK = 900


def _chunks(values: list[Any]) -> Any:
    for i in range(0, len(values), _ID_CHUNK):
        yield values[i : i + _ID_CHUNK]


def _load_year_releases(feed_ids: set[int], year: int) -> list[tuple[int, datetime]]:
    """Every release in the year for these shows, downloaded or not."""
    if not feed_ids:
        return []
    rows = (
        db.session.query(Post.feed_id, Post.release_date)
        .filter(
            Post.feed_id.in_(feed_ids),
            Post.release_date >= datetime(year, 1, 1),
            Post.release_date < datetime(year + 1, 1, 1),
        )
        .all()
    )
    return [(feed_id, _as_utc(released)) for feed_id, released in rows]


def _behind_the_scenes(
    in_year: list[WrappedEpisode], include_cost: bool
) -> dict[str, Any] | None:
    """Processing jobs and model spend behind this year's episodes."""
    if not in_year:
        return None
    guids = list({ep.guid for ep in in_year})
    # Jobs reference episodes by GUID, which can repeat across feeds; skip
    # GUIDs shared with any other episode rather than misattribute their jobs.
    shared: set[str] = set()
    for chunk in _chunks(guids):
        shared.update(
            row[0]
            for row in db.session.query(Post.guid)
            .filter(Post.guid.in_(chunk))
            .group_by(Post.guid)
            .having(db.func.count(Post.id) > 1)
            .all()
        )
    jobs = 0
    seconds = 0.0
    for chunk in _chunks([guid for guid in guids if guid not in shared]):
        for started, completed in (
            db.session.query(ProcessingJob.started_at, ProcessingJob.completed_at)
            .filter(
                ProcessingJob.post_guid.in_(chunk),
                ProcessingJob.status == "completed",
                ProcessingJob.started_at.isnot(None),
                ProcessingJob.completed_at.isnot(None),
            )
            .all()
        ):
            jobs += 1
            seconds += max((completed - started).total_seconds(), 0.0)

    result: dict[str, Any] = {
        "jobs": jobs,
        "processing_seconds": round(seconds),
        "cost_usd": None,
        "model_calls": None,
        "priced_calls": None,
    }
    calls = 0
    if include_cost:
        cost = 0.0
        priced = 0
        for chunk in _chunks([ep.post_id for ep in in_year]):
            total, count, count_priced = (
                db.session.query(
                    db.func.coalesce(db.func.sum(ModelCall.estimated_cost_usd), 0.0),
                    db.func.count(ModelCall.id),
                    db.func.count(ModelCall.estimated_cost_usd),
                )
                .filter(ModelCall.post_id.in_(chunk))
                .one()
            )
            cost += float(total)
            calls += int(count)
            priced += int(count_priced)
        result.update(cost_usd=round(cost, 2), model_calls=calls, priced_calls=priced)
    if not jobs and not calls:
        return None
    return result


def _marathon(in_year: list[WrappedEpisode]) -> dict[str, Any] | None:
    timed = [(ep.source_seconds or ep.duration_seconds or 0.0, ep) for ep in in_year]
    seconds, ep = max(timed, key=lambda item: item[0], default=(0.0, None))
    if ep is None or seconds <= 0:
        return None
    return {
        "guid": ep.guid,
        "title": ep.title,
        "feed_title": ep.feed_title,
        "image_url": ep.image_url or ep.feed_image_url,
        "seconds": round(seconds),
    }


def _load_feed_identities(feed_ids: set[int]) -> dict[int, set[str]]:
    if not feed_ids:
        return {}
    rows = (
        db.session.query(
            Feed.id, Feed.title, Feed.author, Feed.description, Feed.rss_url
        )
        .filter(Feed.id.in_(feed_ids))
        .all()
    )
    return {row[0]: feed_identity(*row[1:]) for row in rows}


def _swear_jar(in_year: list[WrappedEpisode]) -> dict[str, Any] | None:
    """Bleep totals over episodes processed with profanity bleeping on."""
    per_show: dict[int, dict[str, Any]] = {}
    for ep in in_year:
        if ep.bleeps is None:
            continue
        show = per_show.setdefault(
            ep.feed_id,
            {
                "title": ep.feed_title,
                "image_url": ep.feed_image_url,
                "bleeps": 0,
                "episodes": 0,
                "seconds": 0.0,
            },
        )
        show["bleeps"] += ep.bleeps
        show["episodes"] += 1
        show["seconds"] += ep.ad_free_seconds
    total = sum(s["bleeps"] for s in per_show.values())
    if not total:
        return None
    top = max(per_show.values(), key=lambda s: (s["bleeps"], s["title"]))
    hours = top["seconds"] / 3600
    return {
        "bleeps": total,
        "episodes": sum(s["episodes"] for s in per_show.values()),
        "shows": len(per_show),
        "top_show": {
            "title": top["title"],
            "image_url": top["image_url"],
            "bleeps": top["bleeps"],
            "episodes": top["episodes"],
            "bleeps_per_hour": round(top["bleeps"] / hours, 1) if hours else None,
        },
    }


def build_wrapped(
    episodes: list[WrappedEpisode],
    year: int,
    ad_lines: list[AdLine] | None = None,
    identities: dict[int, set[str]] | None = None,
    year_releases: list[tuple[int, datetime]] | None = None,
) -> dict[str, Any]:
    """Summarize one release year of downloaded episodes.

    ``ad_lines`` must come from this year's episodes only.
    """
    in_year = [ep for ep in episodes if ep.release_date.year == year]
    ad_lines = ad_lines or []

    shows: dict[int, dict[str, Any]] = {}
    months = [
        {"month": m, "episodes": 0, "downloads": 0, "ad_seconds_removed": 0.0}
        for m in range(1, 13)
    ]
    show_cut_totals: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0, 0])
    longest_break: dict[str, Any] | None = None
    longest_seconds = 0.0
    ad_seconds_total = 0.0
    ad_breaks_total = 0
    episodes_with_cut_data = 0

    for ep in in_year:
        show = shows.setdefault(
            ep.feed_id,
            {
                "feed_id": ep.feed_id,
                "title": ep.feed_title,
                "image_url": ep.feed_image_url,
                "downloads": 0,
                "episodes": 0,
                "ad_seconds_removed": 0.0,
            },
        )
        show["downloads"] += ep.downloads
        show["episodes"] += 1

        bucket = months[ep.release_date.month - 1]
        bucket["episodes"] += 1
        bucket["downloads"] += ep.downloads

        ad_seconds = ep.ad_seconds
        if ad_seconds is None or ep.cut_windows is None:
            continue
        episodes_with_cut_data += 1
        ad_seconds_total += ad_seconds
        ad_breaks_total += len(ep.cut_windows)
        show["ad_seconds_removed"] += ad_seconds
        bucket["ad_seconds_removed"] += ad_seconds
        source_seconds = ep.source_seconds
        if source_seconds:
            totals = show_cut_totals[ep.feed_id]
            totals[0] += ad_seconds
            totals[1] += source_seconds
            totals[2] += 1
        for start, end in ep.cut_windows:
            if end - start > longest_seconds:
                longest_seconds = end - start
                longest_break = {
                    "guid": ep.guid,
                    "title": ep.title,
                    "feed_title": ep.feed_title,
                    "image_url": ep.image_url or ep.feed_image_url,
                    "seconds": round(end - start, 1),
                    "starts_at": round(start, 1),
                }

    ad_heavy: dict[str, Any] | None = None
    best_share = 0.0
    for feed_id, (ad_sec, orig_sec, count) in show_cut_totals.items():
        if count < AD_HEAVY_MIN_EPISODES or orig_sec <= 0:
            continue
        share = ad_sec / orig_sec
        if share > best_share:
            best_share = share
            show = shows[feed_id]
            ad_heavy = {
                "feed_id": feed_id,
                "title": show["title"],
                "image_url": show["image_url"],
                "ad_share": round(share, 4),
                "ad_seconds_removed": round(ad_sec, 1),
                "episodes": int(count),
            }

    top_shows = sorted(
        shows.values(), key=lambda s: (-s["downloads"], -s["episodes"], s["title"])
    )[:TOP_LIMIT]
    for show in top_shows:
        show["ad_seconds_removed"] = round(show["ad_seconds_removed"], 1)

    top_episodes = [
        {
            "guid": ep.guid,
            "title": ep.title,
            "feed_title": ep.feed_title,
            "image_url": ep.image_url or ep.feed_image_url,
            "downloads": ep.downloads,
            "release_date": ep.release_date.isoformat(),
        }
        for ep in sorted(
            in_year, key=lambda e: (-e.downloads, -e.release_date.timestamp())
        )[:TOP_LIMIT]
    ]

    for bucket in months:
        bucket["ad_seconds_removed"] = round(bucket["ad_seconds_removed"], 1)
    busiest_month = max(months, key=lambda b: (b["episodes"], -b["month"]))

    return {
        "year": year,
        "totals": {
            "episodes": len(in_year),
            "downloads": sum(ep.downloads for ep in in_year),
            "shows": len(shows),
            "ad_free_seconds": round(sum(ep.ad_free_seconds for ep in in_year), 1),
            "ad_seconds_removed": round(ad_seconds_total, 1),
            "ad_breaks_removed": ad_breaks_total,
            "episodes_with_cut_data": episodes_with_cut_data,
        },
        "top_shows": top_shows,
        "top_episodes": top_episodes,
        "most_ad_heavy_show": ad_heavy,
        "longest_ad_break": longest_break,
        "months": months,
        "busiest_month": busiest_month["month"] if busiest_month["episodes"] else None,
        "sponsors": top_sponsors(
            ad_lines,
            identities or {},
            {ep.feed_id: ep.feed_title for ep in in_year},
        ),
        "most_repeated_ad": most_repeated_ad(ad_lines),
        "swear_jar": _swear_jar(in_year),
        "marathon_episode": _marathon(in_year),
        "release_hours_utc": release_hours([ep.release_date for ep in in_year]),
        "clockwork": clockwork(
            year_releases or [],
            {
                feed_id: {
                    "feed_id": feed_id,
                    "title": show["title"],
                    "image_url": show["image_url"],
                }
                for feed_id, show in shows.items()
            },
        ),
    }


def _subscribed_feed_ids(user_id: int) -> list[int]:
    feed_ids = {
        row[0]
        for row in db.session.query(UserFeed.feed_id)
        .filter(UserFeed.user_id == user_id)
        .all()
    }
    # Matches the feed list, which treats feed 1 as every user's membership.
    if db.session.get(Feed, 1) is not None:
        feed_ids.add(1)
    return sorted(feed_ids)


@dataclass(frozen=True)
class _Scope:
    feed_ids: list[int] | None
    payload: dict[str, Any]
    users: list[dict[str, Any]] | None
    # Spend is admin information, like the cost dashboard.
    show_cost: bool = False


_EVERYONE = {"kind": "all", "user_id": None, "username": None}


def _error(message: str, status: int) -> ResponseReturnValue:
    return jsonify({"error": message}), status


def _resolve_scope(requested_user: str) -> _Scope | ResponseReturnValue:
    """Whose feeds to summarize: everyone when auth is off, else the viewer,
    or for admins any user (by id) or everyone (``all``)."""
    settings = current_app.config.get("AUTH_SETTINGS")
    if not (settings and settings.require_auth):
        return _Scope(feed_ids=None, payload=_EVERYONE, users=None, show_cost=True)

    current = getattr(g, "current_user", None)
    viewer = db.session.get(User, current.id) if current is not None else None
    if viewer is None:
        return _error("Authentication required.", 401)

    is_admin = viewer.role == "admin"
    users = (
        [
            {"id": u.id, "username": u.username}
            for u in User.query.order_by(User.username).all()
        ]
        if is_admin
        else None
    )

    if requested_user == "all":
        if not is_admin:
            return _error("Only admins can view everyone.", 403)
        return _Scope(feed_ids=None, payload=_EVERYONE, users=users, show_cost=True)

    target: User | None = viewer
    if requested_user:
        try:
            target_id = int(requested_user)
        except ValueError:
            return _error("Invalid user.", 400)
        if target_id != viewer.id:
            if not is_admin:
                return _error("Only admins can view other users.", 403)
            target = db.session.get(User, target_id)
            if target is None:
                return _error("User not found.", 404)

    assert target is not None
    return _Scope(
        feed_ids=_subscribed_feed_ids(target.id),
        payload={"kind": "user", "user_id": target.id, "username": target.username},
        users=users,
        show_cost=is_admin,
    )


@wrapped_bp.route("/api/wrapped", methods=["GET"])
def api_wrapped() -> ResponseReturnValue:
    scope = _resolve_scope(request.args.get("user", default="", type=str).strip())
    if not isinstance(scope, _Scope):
        return scope

    available_years = _available_years(scope.feed_ids)

    year = request.args.get("year", type=int)
    if year is not None and not MIN_YEAR <= year <= MAX_YEAR:
        return _error("Invalid year.", 400)
    if year is None:
        current_year = datetime.now(UTC).year
        year = (
            available_years[0]
            if available_years and current_year not in available_years
            else current_year
        )

    in_year = _load_episodes(scope.feed_ids, year)
    payload = build_wrapped(
        in_year,
        year,
        ad_lines=_load_ad_lines(scope.feed_ids, year, in_year),
        identities=_load_feed_identities({ep.feed_id for ep in in_year}),
        year_releases=_load_year_releases({ep.feed_id for ep in in_year}, year),
    )
    payload["behind_the_scenes"] = _behind_the_scenes(in_year, scope.show_cost)
    payload["available_years"] = available_years
    payload["scope"] = scope.payload
    payload["users"] = scope.users
    return jsonify(payload)
