"""Flask CLI commands for managing speaker voiceprints and identities."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

from app.extensions import db
from app.models import Post, SpeakerIdentity, SpeakerVoiceprint
from app.writer.client import writer_client
from podcast_processor.voiceprints import (
    canonical_space,
    encode_embedding_b64,
    run_matching_all,
)

logger = logging.getLogger("global_logger")

_VALID_IMPORT_STATUSES = frozenset({"verified", "auto", "review"})


def _resolve_post_id(record: dict[str, Any]) -> int | None:
    raw_post_id = record.get("post_id")
    if raw_post_id is not None and not isinstance(raw_post_id, bool):
        try:
            post_id = int(raw_post_id)
        except TypeError, ValueError:
            return None
        row = db.session.query(Post.id).filter(Post.id == post_id).first()
        return int(row[0]) if row is not None else None

    raw_guid = record.get("post_guid")
    if isinstance(raw_guid, str) and raw_guid.strip():
        rows = (
            db.session.query(Post.id)
            .filter(Post.guid == raw_guid.strip())
            .limit(2)
            .all()
        )
        if len(rows) > 1:
            raise ValueError("post_guid matches several episodes; use post_id")
        return int(rows[0][0]) if rows else None

    return None


def _parse_optional_clean_seconds(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("invalid clean_seconds")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError("non-finite clean_seconds")
    return val


def _parse_identity_and_status(record: dict[str, Any]) -> tuple[str | None, str | None]:
    raw_identity = record.get("identity")
    raw_status = record.get("status")
    if raw_identity is None:
        if raw_status is not None:
            raise ValueError("status set without identity")
        return None, None
    if not isinstance(raw_identity, str) or not raw_identity.strip():
        raise ValueError("invalid identity")
    identity_name = raw_identity.strip()
    if raw_status is None:
        return identity_name, "verified"
    if isinstance(raw_status, str) and raw_status in _VALID_IMPORT_STATUSES:
        return identity_name, raw_status
    raise ValueError(f"invalid status {raw_status!r}")


def _parse_optional_removed_ad_windows(raw: Any) -> list[list[float]] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError("removed_ad_windows must be a list of [start, end] pairs")
    parsed: list[list[float]] = []
    for entry in raw:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise ValueError(
                "each removed_ad_windows entry must be a [start, end] pair"
            )
        start_raw, end_raw = entry[0], entry[1]
        if (
            isinstance(start_raw, bool)
            or isinstance(end_raw, bool)
            or not isinstance(start_raw, (int, float))
            or not isinstance(end_raw, (int, float))
        ):
            raise ValueError("removed_ad_windows endpoints must be numbers")
        start_v = float(start_raw)
        end_v = float(end_raw)
        if not math.isfinite(start_v) or not math.isfinite(end_v) or end_v <= start_v:
            raise ValueError(
                "removed_ad_windows endpoints must be finite with end > start"
            )
        parsed.append([round(start_v, 3), round(end_v, 3)])
    return parsed


def _parse_import_record(
    record: Any,
) -> tuple[dict[str, Any], list[list[float]] | None]:
    if not isinstance(record, dict):
        raise ValueError("expected JSON object")
    post_id = _resolve_post_id(record)
    if post_id is None:
        raise ValueError("post not found")
    speaker_label = record.get("speaker_label")
    model = record.get("model")
    if not isinstance(speaker_label, str) or not speaker_label.strip():
        raise ValueError("invalid speaker_label")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("invalid model")

    embedding_b64, dim = encode_embedding_b64(record.get("embedding"))
    clean_seconds = _parse_optional_clean_seconds(record.get("clean_seconds"))
    identity_name, match_status = _parse_identity_and_status(record)
    removed_ad_windows = _parse_optional_removed_ad_windows(
        record.get("removed_ad_windows")
    )
    cleaned_model = model.strip()
    return (
        {
            "post_id": post_id,
            "speaker_label": speaker_label.strip(),
            "model": cleaned_model,
            "space": canonical_space(cleaned_model),
            "dim": dim,
            "embedding_b64": embedding_b64,
            "clean_seconds": clean_seconds,
            "identity_name": identity_name,
            "match_status": match_status,
        },
        removed_ad_windows,
    )


def _backfill_post_removed_ad_windows(
    windows_by_post: dict[int, list[list[float]]],
) -> int:
    if not windows_by_post:
        return 0
    existing_rows = (
        db.session.query(Post.id, Post.removed_ad_windows)
        .filter(Post.id.in_(windows_by_post.keys()))
        .all()
    )
    updated = 0
    for post_id, existing_windows in existing_rows:
        if existing_windows is not None:
            continue
        write = writer_client.update(
            "Post",
            int(post_id),
            {
                "removed_ad_windows": windows_by_post[int(post_id)],
                "cut_stats_source": "backfill",
            },
            wait=True,
        )
        if not write or not write.success:
            raise RuntimeError(
                getattr(
                    write,
                    "error",
                    f"Failed to backfill removed_ad_windows for post {post_id}",
                )
            )
        updated += 1
    return updated


def import_voiceprints_jsonl(path: Path) -> dict[str, Any]:
    """Import backfill voiceprints from a JSONL file and match unlabeled rows."""
    items: list[dict[str, Any]] = []
    removed_windows_by_post: dict[int, list[list[float]]] = {}
    skipped = 0

    with path.open("r", encoding="utf-8") as handle:
        for line_num, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
                item, removed_windows = _parse_import_record(record)
                items.append(item)
                if (
                    removed_windows is not None
                    and item["post_id"] not in removed_windows_by_post
                ):
                    removed_windows_by_post[item["post_id"]] = removed_windows
            except (json.JSONDecodeError, ValueError) as exc:
                logger.warning("[VOICEPRINTS] Skipping line %d: %s", line_num, exc)
                skipped += 1

    imported = 0
    batch_size = 200
    for start in range(0, len(items), batch_size):
        batch = items[start : start + batch_size]
        res = writer_client.action(
            "upsert_voiceprints_backfill",
            {"items": batch},
            wait=True,
        )
        if not res or not res.success:
            raise RuntimeError(
                getattr(res, "error", "Failed to import backfill voiceprints")
            )
        imported += int((res.data or {}).get("upserted") or 0)

    backfilled_windows = _backfill_post_removed_ad_windows(removed_windows_by_post)
    match_counts = run_matching_all(
        rematch_all=False, only_unassigned=True, logger=logger
    )
    return {
        "imported": imported,
        "skipped": skipped,
        "removed_ad_windows_backfilled": backfilled_windows,
        **match_counts,
    }


def name_voiceprint(
    *,
    post_id: int,
    speaker_label: str,
    name: str,
    model: str | None = None,
) -> dict[str, Any]:
    """Assign a verified speaker identity to a post's voiceprint."""
    res = writer_client.action(
        "name_speaker_voiceprint",
        {
            "post_id": int(post_id),
            "speaker_label": speaker_label.strip(),
            "identity_name": name.strip(),
            "model": model.strip() if model else None,
        },
        wait=True,
    )
    if not res or not res.success:
        raise RuntimeError(getattr(res, "error", "Failed to name speaker voiceprint"))
    return dict(res.data or {})


def list_voiceprints(*, identity_name: str | None = None) -> list[dict[str, Any]]:
    """List voiceprint appearances, optionally filtered by identity name."""
    query = (
        db.session.query(SpeakerVoiceprint, Post, SpeakerIdentity)
        .join(Post, SpeakerVoiceprint.post_id == Post.id)
        .outerjoin(
            SpeakerIdentity,
            SpeakerVoiceprint.identity_id == SpeakerIdentity.id,
        )
    )
    if identity_name is not None:
        query = query.filter(SpeakerIdentity.name == identity_name.strip())

    rows = query.order_by(
        SpeakerVoiceprint.post_id,
        SpeakerVoiceprint.speaker_label,
        SpeakerVoiceprint.model,
    ).all()

    results: list[dict[str, Any]] = []
    for vp, post, identity in rows:
        results.append(
            {
                "id": int(vp.id),
                "post_id": int(vp.post_id),
                "post_title": post.title,
                "speaker_label": vp.speaker_label,
                "identity": identity.name if identity is not None else None,
                "status": vp.match_status,
                "score": (
                    round(float(vp.match_score), 3)
                    if vp.match_score is not None
                    else None
                ),
                "source": vp.source,
                "model": vp.model,
                "space": vp.space,
            }
        )
    return results


def register_cli(app: Any) -> None:
    import click

    @app.cli.group("voiceprints")
    def voiceprints_group() -> None:
        """Manage speaker voiceprints and identities."""

    @voiceprints_group.command("backfill")
    @click.option("--feed", "feed_id", type=int)
    @click.option("--post", "post_id", type=int)
    @click.option("--limit", type=click.IntRange(min=1))
    @click.option("--dry-run", is_flag=True)
    def backfill_command(
        feed_id: int | None, post_id: int | None, limit: int | None, dry_run: bool
    ) -> None:
        """Generate missing voiceprints from retained episode audio."""
        from podcast_processor.voiceprint_backfill import (
            acquire_lock,
            run_backfill,
        )
        from podcast_processor.voiceprint_backfill import (
            dry_run as preview,
        )

        if dry_run:
            click.echo(
                json.dumps(
                    preview(feed_id=feed_id, post_id=post_id, limit=limit), indent=2
                )
            )
            return
        lock = acquire_lock(app)
        if lock is None:
            raise click.ClickException("A voiceprint backfill is already running")
        summary = run_backfill(app, lock, feed_id=feed_id, post_id=post_id, limit=limit)
        click.echo(json.dumps(summary, indent=2))

    @voiceprints_group.command("purge")
    @click.option("--feed", "feed_id", type=int, required=True)
    def purge_command(feed_id: int) -> None:
        """Delete every voiceprint of one show."""
        res = writer_client.action(
            "delete_feed_voiceprints", {"feed_id": feed_id}, wait=True
        )
        if not res or not res.success:
            raise click.ClickException(
                getattr(res, "error", None) or "Failed to delete voiceprints"
            )
        click.echo(json.dumps({"feed_id": feed_id, **(res.data or {})}))

    @voiceprints_group.command("import")
    @click.argument(
        "jsonl_file", type=click.Path(exists=True, dir_okay=False, path_type=Path)
    )
    def import_command(jsonl_file: Path) -> None:
        """Import backfill voiceprints from a JSONL file and match unlabeled rows."""
        try:
            summary = import_voiceprints_jsonl(jsonl_file)
        except Exception as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(json.dumps(summary, indent=2))

    @voiceprints_group.command("name")
    @click.argument("post_id", type=int)
    @click.argument("speaker_label", type=str)
    @click.argument("name", type=str)
    @click.option(
        "--model",
        default=None,
        help="Optional model name when a post has multiple voiceprints for the label.",
    )
    def name_command(
        post_id: int, speaker_label: str, name: str, model: str | None
    ) -> None:
        """Assign a verified speaker identity name to a post's speaker label."""
        try:
            result = name_voiceprint(
                post_id=post_id,
                speaker_label=speaker_label,
                name=name,
                model=model,
            )
        except Exception as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(json.dumps(result, indent=2))

    @voiceprints_group.command("match")
    @click.option(
        "--all",
        "rematch_all",
        is_flag=True,
        default=False,
        help="Re-match all non-verified voiceprints (including existing auto matches).",
    )
    def match_command(rematch_all: bool) -> None:
        """Run voiceprint identity matching."""
        try:
            summary = run_matching_all(rematch_all=rematch_all, logger=logger)
        except Exception as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(json.dumps(summary, indent=2))

    @voiceprints_group.command("list")
    @click.option(
        "--identity",
        "identity_name",
        default=None,
        help="Filter appearances to a specific speaker identity name.",
    )
    def list_command(identity_name: str | None) -> None:
        """List stored speaker voiceprint appearances."""
        entries = list_voiceprints(identity_name=identity_name)
        if not entries:
            click.echo("No voiceprints found.")
            return
        for entry in entries:
            identity_str = entry["identity"] or "-"
            status_str = entry["status"] or "-"
            score_str = f"{entry['score']:.3f}" if entry["score"] is not None else "-"
            click.echo(
                f"post={entry['post_id']}\tlabel={entry['speaker_label']}\t"
                f"identity={identity_str}\tstatus={status_str}\t"
                f"score={score_str}\tsource={entry['source']}\t"
                f"title={entry['post_title']}"
            )
