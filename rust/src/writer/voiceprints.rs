use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use chrono::Utc;
use rusqlite::{OptionalExtension, Transaction};
use serde_json::{json, Map, Value};

use super::actions::{error, RpcActionResult};
use super::protocol::RpcError;

pub(super) const VOICEPRINT_ACTIONS: &[&str] = &[
    "replace_server_voiceprints",
    "upsert_voiceprints_backfill",
    "name_speaker_voiceprint",
    "update_voiceprint_matches",
    "assign_voiceprints_identity",
    "reject_voiceprint_suggestion",
    "rename_speaker_identity",
    "merge_speaker_identities",
    "delete_feed_voiceprints",
    "hold_voiceprints",
];

pub fn is_voiceprint_action(action: &str) -> bool {
    VOICEPRINT_ACTIONS.contains(&action)
}

pub fn execute(
    transaction: &Transaction<'_>,
    action: &str,
    params: &Map<String, Value>,
) -> RpcActionResult {
    match action {
        "replace_server_voiceprints" => replace_server_voiceprints(transaction, params),
        "upsert_voiceprints_backfill" => upsert_voiceprints_backfill(transaction, params),
        "name_speaker_voiceprint" => name_speaker_voiceprint(transaction, params),
        "update_voiceprint_matches" => update_voiceprint_matches(transaction, params),
        "assign_voiceprints_identity" => assign_voiceprints_identity(transaction, params),
        "reject_voiceprint_suggestion" => reject_voiceprint_suggestion(transaction, params),
        "rename_speaker_identity" => rename_speaker_identity(transaction, params),
        "merge_speaker_identities" => merge_speaker_identities(transaction, params),
        "delete_feed_voiceprints" => delete_feed_voiceprints(transaction, params),
        "hold_voiceprints" => hold_voiceprints(transaction, params),
        _ => Err(error(
            "unsupported_action",
            "writer action is not registered",
        )),
    }
}

const HELD_STATUS: &str = "held";

fn parse_allow_same_post_ids(params: &Map<String, Value>) -> Result<Vec<i64>, RpcError> {
    let invalid = || {
        error(
            "invalid_params",
            "allow_same_post_ids must be a list of integers",
        )
    };
    match params.get("allow_same_post_ids") {
        None | Some(Value::Null) => Ok(Vec::new()),
        Some(Value::Array(items)) => items
            .iter()
            .map(|item| parse_i64(item).ok_or_else(invalid))
            .collect(),
        Some(_) => Err(invalid()),
    }
}

fn labels_holding_identity(
    transaction: &Transaction<'_>,
    post_id: i64,
    identity_id: i64,
) -> Result<Vec<String>, RpcError> {
    let mut stmt = transaction
        .prepare(
            "SELECT speaker_label FROM speaker_voiceprint
             WHERE post_id=?1 AND identity_id=?2 AND match_status IN ('verified', 'auto')",
        )
        .map_err(database_error)?;
    let labels = stmt
        .query_map(rusqlite::params![post_id, identity_id], |row| {
            row.get::<_, String>(0)
        })
        .map_err(database_error)?
        .collect::<rusqlite::Result<Vec<_>>>()
        .map_err(database_error)?;
    Ok(labels)
}

/// Refuses a write that leaves one person with two labels in an episode.
fn raise_on_same_post_conflicts(
    transaction: &Transaction<'_>,
    identity_id: i64,
    post_ids: &[i64],
    allow_same_post_ids: &[i64],
) -> Result<(), RpcError> {
    let posts: std::collections::BTreeSet<i64> = post_ids
        .iter()
        .copied()
        .filter(|id| !allow_same_post_ids.contains(id))
        .collect();
    let mut conflicts: Vec<Value> = Vec::new();
    for post_id in posts {
        let labels: std::collections::BTreeSet<String> =
            labels_holding_identity(transaction, post_id, identity_id)?
                .into_iter()
                .map(|label| label.trim().to_owned())
                .collect();
        if labels.len() >= 2 {
            conflicts.push(json!({"post_id": post_id, "speaker_labels": labels}));
        }
    }
    if conflicts.is_empty() {
        return Ok(());
    }
    Err(error(
        "invalid_params",
        &format!("same_post_conflict:{}", Value::Array(conflicts)),
    ))
}

/// True when another label of this post already holds the identity.
fn would_conflict(
    transaction: &Transaction<'_>,
    post_id: i64,
    identity_id: i64,
    label: &str,
) -> Result<bool, RpcError> {
    Ok(labels_holding_identity(transaction, post_id, identity_id)?
        .iter()
        .any(|other| other.trim() != label.trim()))
}

fn hold_voiceprints(transaction: &Transaction<'_>, params: &Map<String, Value>) -> RpcActionResult {
    let items = params
        .get("voiceprints")
        .and_then(Value::as_array)
        .ok_or_else(|| error("invalid_params", "voiceprints must be a list"))?;
    let record_rejection = match params.get("record_rejection") {
        None => false,
        Some(Value::Bool(value)) => *value,
        Some(_) => {
            return Err(error(
                "invalid_params",
                "record_rejection must be a boolean",
            ))
        }
    };

    let mut parsed: Vec<(i64, Option<i64>)> = Vec::with_capacity(items.len());
    for item in items {
        let obj = item
            .as_object()
            .ok_or_else(|| error("invalid_params", "each voiceprint must be an object"))?;
        let vp_id = required_i64(obj, "id", "id is required")?;
        let expected_identity = match obj.get("expected_identity_id") {
            None | Some(Value::Null) => None,
            Some(val) => Some(parse_i64(val).ok_or_else(|| {
                error(
                    "invalid_params",
                    "expected_identity_id must be an integer or null",
                )
            })?),
        };
        let expected_status = obj
            .get("expected_status")
            .and_then(Value::as_str)
            .ok_or_else(|| error("invalid_params", "expected_status must be a string"))?;
        let row: Option<(Option<i64>, Option<String>)> = transaction
            .query_row(
                "SELECT identity_id, match_status FROM speaker_voiceprint WHERE id=?1",
                [vp_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(database_error)?;
        let Some((actual_identity, actual_status)) = row else {
            return Err(error(
                "invalid_params",
                &format!("hold_mismatch: voiceprint {vp_id} not found"),
            ));
        };
        if actual_identity != expected_identity || actual_status.as_deref() != Some(expected_status)
        {
            let show = |value: Option<i64>| value.map_or("None".to_owned(), |v| v.to_string());
            return Err(error(
                "invalid_params",
                &format!(
                    "hold_mismatch: voiceprint {vp_id} expected identity {} status {expected_status}, found identity {} status {}",
                    show(expected_identity),
                    show(actual_identity),
                    actual_status.as_deref().unwrap_or("None"),
                ),
            ));
        }
        parsed.push((vp_id, expected_identity));
    }

    for (vp_id, expected_identity) in &parsed {
        if let (true, Some(identity_id)) = (record_rejection, expected_identity) {
            transaction
                .execute(
                    "INSERT OR IGNORE INTO speaker_voiceprint_rejection(voiceprint_id, identity_id)
                     VALUES (?1, ?2)",
                    rusqlite::params![vp_id, identity_id],
                )
                .map_err(database_error)?;
        }
        transaction
            .execute(
                "UPDATE speaker_voiceprint
                 SET identity_id=NULL, match_score=NULL, match_status=?2 WHERE id=?1",
                rusqlite::params![vp_id, HELD_STATUS],
            )
            .map_err(database_error)?;
    }
    Ok(json!({"held": parsed.len()}))
}

/// Deletes every voiceprint of a show, with its rejections.
fn delete_feed_voiceprints(
    transaction: &Transaction<'_>,
    params: &Map<String, Value>,
) -> RpcActionResult {
    let feed_id = required_i64(params, "feed_id", "feed_id is required")?;
    transaction
        .execute(
            "DELETE FROM speaker_voiceprint_rejection WHERE voiceprint_id IN (
                SELECT id FROM speaker_voiceprint
                WHERE post_id IN (SELECT id FROM post WHERE feed_id = ?1))",
            [feed_id],
        )
        .map_err(database_error)?;
    let deleted = transaction
        .execute(
            "DELETE FROM speaker_voiceprint WHERE post_id IN (SELECT id FROM post WHERE feed_id = ?1)",
            [feed_id],
        )
        .map_err(database_error)?;
    Ok(json!({"deleted": deleted}))
}

fn database_error(err: rusqlite::Error) -> RpcError {
    error("database_error", &err.to_string())
}

fn utc_now_naive() -> String {
    Utc::now()
        .naive_utc()
        .format("%Y-%m-%d %H:%M:%S%.6f")
        .to_string()
}

fn required_i64(map: &Map<String, Value>, key: &str, msg: &str) -> Result<i64, RpcError> {
    let value = map.get(key).ok_or_else(|| error("invalid_params", msg))?;
    parse_i64(value).ok_or_else(|| error("invalid_params", msg))
}

fn parse_i64(value: &Value) -> Option<i64> {
    match value {
        Value::Number(num) => num.as_i64(),
        Value::String(s) => s.trim().parse::<i64>().ok(),
        _ => None,
    }
}

fn required_non_empty_str<'a>(
    map: &'a Map<String, Value>,
    key: &str,
    msg: &str,
) -> Result<&'a str, RpcError> {
    map.get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| error("invalid_params", msg))
}

fn optional_finite_f64(
    map: &Map<String, Value>,
    key: &str,
    field_name: &str,
) -> Result<Option<f64>, RpcError> {
    match map.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Number(num)) => {
            let parsed = num
                .as_f64()
                .filter(|v| v.is_finite())
                .ok_or_else(|| error("invalid_params", &format!("{field_name} must be finite")))?;
            Ok(Some(parsed))
        }
        _ => Err(error(
            "invalid_params",
            &format!("{field_name} must be a finite number or null"),
        )),
    }
}

fn decode_embedding_bytes(raw: Option<&Value>, dim: i64) -> Result<Vec<u8>, RpcError> {
    let encoded = raw
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| {
            error(
                "invalid_params",
                "embedding_b64 must be a non-empty base64 string",
            )
        })?;
    if dim <= 0 {
        return Err(error("invalid_params", "dim must be a positive integer"));
    }
    let blob = STANDARD
        .decode(encoded.as_bytes())
        .map_err(|exc| error("invalid_params", &format!("invalid embedding_b64: {exc}")))?;
    let expected_len = usize::try_from(dim)
        .ok()
        .and_then(|d| d.checked_mul(4))
        .ok_or_else(|| error("invalid_params", "dim is out of range"))?;
    if blob.len() != expected_len {
        return Err(error(
            "invalid_params",
            &format!(
                "embedding byte length {} does not match dim {} ({} bytes)",
                blob.len(),
                dim,
                expected_len
            ),
        ));
    }
    Ok(blob)
}

fn post_exists(transaction: &Transaction<'_>, post_id: i64) -> Result<bool, RpcError> {
    transaction
        .query_row("SELECT 1 FROM post WHERE id=?1", [post_id], |row| {
            row.get::<_, i64>(0)
        })
        .optional()
        .map_err(database_error)
        .map(|row| row.is_some())
}

fn get_or_create_identity(
    transaction: &Transaction<'_>,
    name: &str,
    now: &str,
) -> Result<i64, RpcError> {
    if let Some(existing) = transaction
        .query_row(
            "SELECT id FROM speaker_identity WHERE name=?1",
            [name],
            |row| row.get::<_, i64>(0),
        )
        .optional()
        .map_err(database_error)?
    {
        return Ok(existing);
    }
    transaction
        .execute(
            "INSERT INTO speaker_identity(name, created_at) VALUES (?1, ?2)",
            rusqlite::params![name, now],
        )
        .map_err(database_error)?;
    Ok(transaction.last_insert_rowid())
}

fn replace_server_voiceprints(
    transaction: &Transaction<'_>,
    params: &Map<String, Value>,
) -> RpcActionResult {
    let post_id = required_i64(params, "post_id", "post_id is required")?;
    let model = required_non_empty_str(params, "model", "model must be a non-empty string")?;
    let space = required_non_empty_str(params, "space", "space must be a non-empty string")?;
    let voiceprints = params
        .get("voiceprints")
        .and_then(Value::as_array)
        .ok_or_else(|| error("invalid_params", "voiceprints must be a list"))?;

    if !post_exists(transaction, post_id)? {
        return Err(error(
            "invalid_params",
            &format!("Post {post_id} not found"),
        ));
    }

    transaction
        .execute(
            "DELETE FROM speaker_voiceprint_rejection WHERE voiceprint_id IN
             (SELECT id FROM speaker_voiceprint WHERE post_id=?1 AND source='server')",
            [post_id],
        )
        .map_err(database_error)?;
    transaction
        .execute(
            "DELETE FROM speaker_voiceprint WHERE post_id=?1 AND source='server'",
            [post_id],
        )
        .map_err(database_error)?;

    let now = utc_now_naive();
    let mut replaced: i64 = 0;
    for item in voiceprints {
        let obj = item
            .as_object()
            .ok_or_else(|| error("invalid_params", "each voiceprint must be an object"))?;
        let label = required_non_empty_str(
            obj,
            "speaker_label",
            "speaker_label must be a non-empty string",
        )?;
        let dim = required_i64(obj, "dim", "dim must be a positive integer")?;
        let blob = decode_embedding_bytes(obj.get("embedding_b64"), dim)?;
        let clean_seconds = optional_finite_f64(obj, "clean_seconds", "clean_seconds")?;

        transaction
            .execute(
                "INSERT INTO speaker_voiceprint(
                    post_id, speaker_label, model, space, dim, embedding,
                    clean_seconds, source, identity_id, match_score, match_status, created_at
                ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, 'server', NULL, NULL, NULL, ?8)
                ON CONFLICT(post_id, speaker_label, model) DO UPDATE SET
                    space=excluded.space,
                    dim=excluded.dim,
                    embedding=excluded.embedding,
                    clean_seconds=excluded.clean_seconds,
                    source='server',
                    identity_id=NULL,
                    match_score=NULL,
                    match_status=NULL,
                    created_at=excluded.created_at",
                rusqlite::params![post_id, label, model, space, dim, blob, clean_seconds, now],
            )
            .map_err(database_error)?;
        replaced += 1;
    }

    Ok(json!({"post_id": post_id, "replaced": replaced}))
}

/// Whole milliseconds, rounded half up; mirrors `time_ms` in the Python writer.
fn time_ms(seconds: f64) -> i64 {
    (seconds * 1000.0 + 0.5).floor() as i64
}

type LabeledLine = (i64, i64, String, i64, i64);

fn labeled_segments_now(
    transaction: &Transaction<'_>,
    post_id: i64,
) -> Result<Vec<LabeledLine>, RpcError> {
    let number = |value: rusqlite::types::ValueRef<'_>| match value {
        rusqlite::types::ValueRef::Integer(v) => v as f64,
        rusqlite::types::ValueRef::Real(v) => v,
        _ => 0.0,
    };
    let mut stmt = transaction
        .prepare(
            "SELECT id, sequence_num, speaker_label, start_time, end_time
             FROM transcript_segment WHERE post_id=?1 AND speaker_label IS NOT NULL",
        )
        .map_err(database_error)?;
    let mut lines = stmt
        .query_map([post_id], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                number(row.get_ref(1)?) as i64,
                row.get::<_, String>(2)?,
                time_ms(number(row.get_ref(3)?)),
                time_ms(number(row.get_ref(4)?)),
            ))
        })
        .map_err(database_error)?
        .collect::<rusqlite::Result<Vec<_>>>()
        .map_err(database_error)?;
    lines.sort();
    Ok(lines)
}

fn parse_labeled_line(value: &Value) -> Option<LabeledLine> {
    let items = value.as_array()?;
    if items.len() != 5 {
        return None;
    }
    Some((
        items[0].as_i64()?,
        items[1].as_i64()?,
        items[2].as_str()?.to_owned(),
        items[3].as_i64()?,
        items[4].as_i64()?,
    ))
}

/// JSON equality with 1 == 1.0; mirrors `_same_json` in the Python writer.
fn same_json(left: &Value, right: &Value) -> bool {
    match (left, right) {
        (Value::Number(a), Value::Number(b)) => a.as_f64() == b.as_f64(),
        (Value::Array(a), Value::Array(b)) => {
            a.len() == b.len() && a.iter().zip(b).all(|(x, y)| same_json(x, y))
        }
        (Value::Object(a), Value::Object(b)) => {
            a.len() == b.len()
                && a.iter()
                    .all(|(key, x)| b.get(key).is_some_and(|y| same_json(x, y)))
        }
        _ => left == right,
    }
}

/// True when the post still has the cuts backfill mapped times with.
fn cut_state_unchanged(
    transaction: &Transaction<'_>,
    post_id: i64,
    guard: &Map<String, Value>,
) -> Result<bool, RpcError> {
    let expected_windows = guard.get("removed_ad_windows");
    let expected_duration = optional_finite_f64(guard, "duration", "require_unchanged.duration")?;
    if expected_windows.is_none() && !guard.contains_key("duration") {
        return Ok(true);
    }
    let current: Option<(Option<String>, Option<f64>)> = transaction
        .query_row(
            "SELECT removed_ad_windows, duration FROM post WHERE id=?1",
            [post_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()
        .map_err(database_error)?;
    let Some((windows, duration)) = current else {
        return Ok(false);
    };
    if let Some(expected) = expected_windows {
        let current = match windows {
            None => Value::Null,
            Some(raw) => serde_json::from_str(&raw)
                .map_err(|exc| error("database_error", &exc.to_string()))?,
        };
        if !same_json(&current, expected) {
            return Ok(false);
        }
    }
    Ok(!guard.contains_key("duration") || duration == expected_duration)
}

/// True when the post still has no voiceprints and the same labelled lines.
/// Mirrors `_backfill_guard_holds` in the Python writer.
fn backfill_guard_holds(
    transaction: &Transaction<'_>,
    guard: Option<&Value>,
) -> Result<bool, RpcError> {
    let guard = match guard {
        None | Some(Value::Null) => return Ok(true),
        Some(Value::Object(map)) => map,
        Some(_) => {
            return Err(error(
                "invalid_params",
                "require_unchanged must be an object",
            ))
        }
    };
    let post_id = required_i64(guard, "post_id", "require_unchanged.post_id is required")?;
    let invalid = || {
        error(
            "invalid_params",
            "require_unchanged.segments must be a list",
        )
    };
    let expected: Vec<LabeledLine> = guard
        .get("segments")
        .and_then(Value::as_array)
        .ok_or_else(invalid)?
        .iter()
        .map(|item| parse_labeled_line(item).ok_or_else(invalid))
        .collect::<Result<_, _>>()?;
    let has_voiceprints: bool = transaction
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM speaker_voiceprint WHERE post_id=?1)",
            [post_id],
            |row| row.get(0),
        )
        .map_err(database_error)?;
    if has_voiceprints {
        return Ok(false);
    }
    if labeled_segments_now(transaction, post_id)? != expected {
        return Ok(false);
    }
    if let Some(raw) = guard.get("feed_voiceprints_enabled") {
        // The show's own setting when backfill started; switching it during
        // the remote call cancels the write.
        let expected_setting = match raw {
            Value::Null => None,
            Value::Bool(value) => Some(*value),
            _ => {
                return Err(error(
                    "invalid_params",
                    "require_unchanged.feed_voiceprints_enabled must be a boolean or null",
                ))
            }
        };
        let current_setting: Option<i64> = transaction
            .query_row(
                "SELECT f.voiceprints_enabled FROM feed f JOIN post p ON p.feed_id = f.id
                 WHERE p.id = ?1",
                [post_id],
                |row| row.get::<_, Option<i64>>(0),
            )
            .optional()
            .map_err(database_error)?
            .flatten();
        if current_setting.map(|value| value != 0) != expected_setting {
            return Ok(false);
        }
    }
    cut_state_unchanged(transaction, post_id, guard)
}

fn upsert_voiceprints_backfill(
    transaction: &Transaction<'_>,
    params: &Map<String, Value>,
) -> RpcActionResult {
    let items = params
        .get("items")
        .and_then(Value::as_array)
        .ok_or_else(|| error("invalid_params", "items must be a list"))?;
    if !backfill_guard_holds(transaction, params.get("require_unchanged"))? {
        return Ok(json!({"upserted": 0, "skipped": "changed"}));
    }

    let now = utc_now_naive();
    let mut upserted: i64 = 0;
    let mut downgraded: i64 = 0;
    for item in items {
        let obj = item
            .as_object()
            .ok_or_else(|| error("invalid_params", "each backfill item must be an object"))?;
        let post_id = required_i64(obj, "post_id", "post_id is required")?;
        if !post_exists(transaction, post_id)? {
            return Err(error(
                "invalid_params",
                &format!("Post {post_id} not found"),
            ));
        }
        let label = required_non_empty_str(
            obj,
            "speaker_label",
            "speaker_label must be a non-empty string",
        )?;
        let model = required_non_empty_str(obj, "model", "model must be a non-empty string")?;
        let space = required_non_empty_str(obj, "space", "space must be a non-empty string")?;
        let dim = required_i64(obj, "dim", "dim must be a positive integer")?;
        let blob = decode_embedding_bytes(obj.get("embedding_b64"), dim)?;
        let clean_seconds = optional_finite_f64(obj, "clean_seconds", "clean_seconds")?;

        let raw_identity_name = obj.get("identity_name");
        let raw_status = obj.get("match_status");
        let (identity_id, resolved_status): (Option<i64>, Option<&str>) = match raw_identity_name {
            None | Some(Value::Null) => {
                if raw_status.is_some_and(|v| !v.is_null()) {
                    return Err(error(
                        "invalid_params",
                        "match_status cannot be set without identity_name",
                    ));
                }
                (None, None)
            }
            Some(Value::String(name_raw)) => {
                let name = name_raw.trim();
                if name.is_empty() {
                    return Err(error(
                        "invalid_params",
                        "identity_name must be a non-empty string or null",
                    ));
                }
                let id = get_or_create_identity(transaction, name, &now)?;
                let status = match raw_status {
                    None | Some(Value::Null) => "verified",
                    Some(Value::String(s))
                        if matches!(s.as_str(), "verified" | "auto" | "review") =>
                    {
                        s.as_str()
                    }
                    _ => return Err(error(
                        "invalid_params",
                        "match_status for named backfill must be 'verified', 'auto', or 'review'",
                    )),
                };
                (Some(id), Some(status))
            }
            _ => {
                return Err(error(
                    "invalid_params",
                    "identity_name must be a non-empty string or null",
                ))
            }
        };

        let existing_status: Option<Option<String>> = transaction
            .query_row(
                "SELECT match_status FROM speaker_voiceprint
                 WHERE post_id=?1 AND speaker_label=?2 AND model=?3",
                rusqlite::params![post_id, label, model],
                |r| r.get(0),
            )
            .optional()
            .map_err(database_error)?;
        if existing_status.flatten().as_deref() == Some(HELD_STATUS) {
            transaction
                .execute(
                    "UPDATE speaker_voiceprint
                     SET space=?4, dim=?5, embedding=?6, clean_seconds=?7,
                         source='backfill', created_at=?8
                     WHERE post_id=?1 AND speaker_label=?2 AND model=?3",
                    rusqlite::params![post_id, label, model, space, dim, blob, clean_seconds, now],
                )
                .map_err(database_error)?;
            upserted += 1;
            continue;
        }
        let mut resolved_status = resolved_status;
        if let (Some(identity), Some("verified" | "auto")) = (identity_id, resolved_status) {
            if would_conflict(transaction, post_id, identity, label)? {
                resolved_status = Some("review");
                downgraded += 1;
            }
        }

        transaction
            .execute(
                "INSERT INTO speaker_voiceprint(
                    post_id, speaker_label, model, space, dim, embedding,
                    clean_seconds, source, identity_id, match_score, match_status, created_at
                ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, 'backfill', ?8, NULL, ?9, ?10)
                ON CONFLICT(post_id, speaker_label, model) DO UPDATE SET
                    space=excluded.space,
                    dim=excluded.dim,
                    embedding=excluded.embedding,
                    clean_seconds=excluded.clean_seconds,
                    source='backfill',
                    identity_id=COALESCE(excluded.identity_id, speaker_voiceprint.identity_id),
                    match_score=CASE WHEN excluded.identity_id IS NULL
                        THEN speaker_voiceprint.match_score END,
                    match_status=CASE WHEN excluded.identity_id IS NULL
                        THEN speaker_voiceprint.match_status ELSE excluded.match_status END,
                    created_at=excluded.created_at",
                rusqlite::params![
                    post_id,
                    label,
                    model,
                    space,
                    dim,
                    blob,
                    clean_seconds,
                    identity_id,
                    resolved_status,
                    now
                ],
            )
            .map_err(database_error)?;
        upserted += 1;
    }

    let mut result = json!({"upserted": upserted});
    if downgraded > 0 {
        result["downgraded_conflicts"] = json!(downgraded);
    }
    Ok(result)
}

fn name_speaker_voiceprint(
    transaction: &Transaction<'_>,
    params: &Map<String, Value>,
) -> RpcActionResult {
    let post_id = required_i64(params, "post_id", "post_id is required")?;
    let label = required_non_empty_str(
        params,
        "speaker_label",
        "speaker_label must be a non-empty string",
    )?;
    let name = required_non_empty_str(
        params,
        "identity_name",
        "identity_name must be a non-empty string",
    )?;
    let model = match params.get("model") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) if !s.trim().is_empty() => Some(s.trim()),
        _ => {
            return Err(error(
                "invalid_params",
                "model must be a non-empty string or null",
            ))
        }
    };
    let allow_same_post_ids = parse_allow_same_post_ids(params)?;

    let matching_count: i64 = match model {
        Some(model_name) => transaction
            .query_row(
                "SELECT COUNT(*) FROM speaker_voiceprint WHERE post_id=?1 AND speaker_label=?2 AND model=?3",
                rusqlite::params![post_id, label, model_name],
                |row| row.get(0),
            )
            .map_err(database_error)?,
        None => transaction
            .query_row(
                "SELECT COUNT(*) FROM speaker_voiceprint WHERE post_id=?1 AND speaker_label=?2",
                rusqlite::params![post_id, label],
                |row| row.get(0),
            )
            .map_err(database_error)?,
    };

    if matching_count == 0 {
        return Err(error(
            "invalid_params",
            &format!("No voiceprint found for post {post_id} and speaker_label '{label}'"),
        ));
    }

    let now = utc_now_naive();
    let identity_id = get_or_create_identity(transaction, name, &now)?;
    let updated = match model {
        Some(model_name) => transaction
            .execute(
                "UPDATE speaker_voiceprint
                 SET identity_id=?1, match_status='verified', match_score=NULL
                 WHERE post_id=?2 AND speaker_label=?3 AND model=?4",
                rusqlite::params![identity_id, post_id, label, model_name],
            )
            .map_err(database_error)?,
        None => transaction
            .execute(
                "UPDATE speaker_voiceprint
                 SET identity_id=?1, match_status='verified', match_score=NULL
                 WHERE post_id=?2 AND speaker_label=?3",
                rusqlite::params![identity_id, post_id, label],
            )
            .map_err(database_error)?,
    };

    raise_on_same_post_conflicts(transaction, identity_id, &[post_id], &allow_same_post_ids)?;
    Ok(json!({
        "identity_id": identity_id,
        "identity_name": name,
        "updated": updated,
    }))
}

fn optional_str<'a>(map: &'a Map<String, Value>, key: &str) -> Result<Option<&'a str>, RpcError> {
    match map.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(value)) => Ok(Some(value)),
        _ => Err(error(
            "invalid_params",
            &format!("{key} must be a string or null"),
        )),
    }
}

struct MatchUpdate<'a> {
    vp_id: i64,
    post_id: i64,
    label: String,
    identity_id: Option<i64>,
    match_score: Option<f64>,
    match_status: Option<&'a str>,
    /// The row holds an identity that this update takes away.
    releases: bool,
}

fn update_voiceprint_matches(
    transaction: &Transaction<'_>,
    params: &Map<String, Value>,
) -> RpcActionResult {
    let updates = params
        .get("updates")
        .and_then(Value::as_array)
        .ok_or_else(|| error("invalid_params", "updates must be a list"))?;

    let mut accepted: Vec<MatchUpdate> = Vec::with_capacity(updates.len());
    for item in updates {
        let obj = item
            .as_object()
            .ok_or_else(|| error("invalid_params", "each match update must be an object"))?;
        let vp_id = required_i64(obj, "id", "id is required")?;
        let identity_id = match obj.get("identity_id") {
            None | Some(Value::Null) => None,
            Some(val) => Some(parse_i64(val).ok_or_else(|| {
                error("invalid_params", "identity_id must be an integer or null")
            })?),
        };
        let match_score = optional_finite_f64(obj, "match_score", "match_score")?;
        let match_status = match obj.get("match_status") {
            None | Some(Value::Null) => None,
            Some(Value::String(s))
                if matches!(s.as_str(), "auto" | "verified" | "review" | "unknown") =>
            {
                Some(s.as_str())
            }
            _ => return Err(error("invalid_params", "invalid match_status")),
        };
        let expected_post_id = match obj.get("expected_post_id") {
            None | Some(Value::Null) => None,
            Some(val) => Some(parse_i64(val).ok_or_else(|| {
                error(
                    "invalid_params",
                    "expected_post_id must be an integer or null",
                )
            })?),
        };
        let expected_label = optional_str(obj, "expected_speaker_label")?;
        let expected_name = optional_str(obj, "expected_identity_name")?;
        let expected_created_at = optional_str(obj, "expected_created_at")?;

        let row: Option<(i64, String, Option<String>, Option<i64>)> = transaction
            .query_row(
                "SELECT post_id, speaker_label, match_status, identity_id
                 FROM speaker_voiceprint
                 WHERE id=?1 AND (?2 IS NULL OR CAST(created_at AS TEXT)=?2)",
                rusqlite::params![vp_id, expected_created_at],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()
            .map_err(database_error)?;
        let Some((post_id, label, current_status, current_identity)) = row else {
            continue;
        };
        if matches!(
            current_status.as_deref(),
            Some("verified") | Some(HELD_STATUS)
        ) {
            continue;
        }
        // SQLite reuses the ids of deleted rows, so the expected values prove
        // the ids still name the same rows.
        if expected_post_id.is_some_and(|expected| expected != post_id)
            || expected_label.is_some_and(|expected| expected != label)
        {
            continue;
        }
        // Decisions are computed before this transaction; a rejection made
        // meanwhile must win.
        if let Some(identity) = identity_id {
            let name: Option<String> = transaction
                .query_row(
                    "SELECT name FROM speaker_identity WHERE id=?1",
                    [identity],
                    |r| r.get(0),
                )
                .optional()
                .map_err(database_error)?;
            let Some(name) = name else {
                continue;
            };
            if expected_name.is_some_and(|expected| expected != name) {
                continue;
            }
            let rejected: bool = transaction
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM speaker_voiceprint_rejection
                     WHERE voiceprint_id=?1 AND identity_id=?2)",
                    rusqlite::params![vp_id, identity],
                    |r| r.get(0),
                )
                .map_err(database_error)?;
            if rejected {
                continue;
            }
        }
        let releases = current_status.as_deref() == Some("auto")
            && (current_identity != identity_id
                || !matches!(match_status, Some("verified" | "auto")));
        accepted.push(MatchUpdate {
            vp_id,
            post_id,
            label,
            identity_id,
            match_score,
            match_status,
            releases,
        });
    }

    // Labels giving up an identity release it first, so the conflict check below
    // doesn't depend on the order of the updates.
    for update in accepted.iter().filter(|update| update.releases) {
        transaction
            .execute(
                "UPDATE speaker_voiceprint SET match_status=NULL WHERE id=?1",
                [update.vp_id],
            )
            .map_err(database_error)?;
    }

    let mut updated: usize = 0;
    let mut downgraded: usize = 0;
    for update in &accepted {
        let mut match_status = update.match_status;
        let mut conflict = false;
        if let (Some(identity), Some("verified" | "auto")) = (update.identity_id, match_status) {
            conflict = would_conflict(transaction, update.post_id, identity, &update.label)?;
            if conflict {
                match_status = Some("review");
            }
        }
        // An earlier update in this batch may have verified the row.
        let changed = transaction
            .execute(
                "UPDATE speaker_voiceprint
                 SET identity_id=?1, match_score=?2, match_status=?3
                 WHERE id=?4 AND COALESCE(match_status, '') != 'verified'",
                rusqlite::params![
                    update.identity_id,
                    update.match_score,
                    match_status,
                    update.vp_id
                ],
            )
            .map_err(database_error)?;
        updated += changed;
        if conflict {
            downgraded += changed;
        }
    }

    let mut result = json!({"updated": updated});
    if downgraded > 0 {
        result["downgraded_conflicts"] = json!(downgraded);
    }
    Ok(result)
}

fn parse_voiceprint_id_list(params: &Map<String, Value>) -> Result<Vec<i64>, RpcError> {
    let raw = params
        .get("voiceprint_ids")
        .and_then(Value::as_array)
        .filter(|arr| !arr.is_empty())
        .ok_or_else(|| {
            error(
                "invalid_params",
                "voiceprint_ids must be a non-empty list of integers",
            )
        })?;
    let mut ids = Vec::with_capacity(raw.len());
    for item in raw {
        let id = parse_i64(item)
            .ok_or_else(|| error("invalid_params", "voiceprint_ids must contain integers"))?;
        if !ids.contains(&id) {
            ids.push(id);
        }
    }
    Ok(ids)
}

fn assign_voiceprints_identity(
    transaction: &Transaction<'_>,
    params: &Map<String, Value>,
) -> RpcActionResult {
    let vp_ids = parse_voiceprint_id_list(params)?;
    let name = required_non_empty_str(
        params,
        "identity_name",
        "identity_name must be a non-empty string",
    )?;

    let allow_same_post_ids = parse_allow_same_post_ids(params)?;

    let mut missing: Vec<String> = Vec::new();
    let mut post_ids: Vec<i64> = Vec::new();
    for vp_id in &vp_ids {
        let post: Option<i64> = transaction
            .query_row(
                "SELECT post_id FROM speaker_voiceprint WHERE id=?1",
                [vp_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(database_error)?;
        match post {
            Some(post_id) => post_ids.push(post_id),
            None => missing.push(vp_id.to_string()),
        }
    }
    if !missing.is_empty() {
        return Err(error(
            "invalid_params",
            &format!("unknown voiceprint ids: [{}]", missing.join(", ")),
        ));
    }

    let now = utc_now_naive();
    let identity_id = get_or_create_identity(transaction, name, &now)?;
    let mut updated: usize = 0;
    for vp_id in &vp_ids {
        updated += transaction
            .execute(
                "UPDATE speaker_voiceprint
                 SET identity_id=?1, match_status='verified', match_score=NULL
                 WHERE id=?2",
                rusqlite::params![identity_id, vp_id],
            )
            .map_err(database_error)?;
    }

    raise_on_same_post_conflicts(transaction, identity_id, &post_ids, &allow_same_post_ids)?;
    Ok(json!({
        "identity_id": identity_id,
        "identity_name": name,
        "updated": updated,
    }))
}

fn reject_voiceprint_suggestion(
    transaction: &Transaction<'_>,
    params: &Map<String, Value>,
) -> RpcActionResult {
    let vp_ids = parse_voiceprint_id_list(params)?;
    let mut updated: usize = 0;
    for vp_id in &vp_ids {
        transaction
            .execute(
                "INSERT OR IGNORE INTO speaker_voiceprint_rejection(voiceprint_id, identity_id)
                 SELECT id, identity_id FROM speaker_voiceprint
                 WHERE id=?1 AND identity_id IS NOT NULL
                   AND COALESCE(match_status, '') NOT IN ('verified', 'held')",
                [vp_id],
            )
            .map_err(database_error)?;
        updated += transaction
            .execute(
                "UPDATE speaker_voiceprint
                 SET identity_id=NULL, match_score=NULL, match_status='unknown'
                 WHERE id=?1 AND COALESCE(match_status, '') NOT IN ('verified', 'held')",
                [vp_id],
            )
            .map_err(database_error)?;
    }
    Ok(json!({"updated": updated}))
}

fn rename_speaker_identity(
    transaction: &Transaction<'_>,
    params: &Map<String, Value>,
) -> RpcActionResult {
    let identity_id = required_i64(params, "identity_id", "identity_id is required")?;
    let new_name =
        required_non_empty_str(params, "new_name", "new_name must be a non-empty string")?;

    let exists: Option<i64> = transaction
        .query_row(
            "SELECT 1 FROM speaker_identity WHERE id=?1",
            [identity_id],
            |r| r.get(0),
        )
        .optional()
        .map_err(database_error)?;
    if exists.is_none() {
        return Err(error(
            "invalid_params",
            &format!("Identity {identity_id} not found"),
        ));
    }

    let conflict: Option<i64> = transaction
        .query_row(
            "SELECT id FROM speaker_identity WHERE name=?1 AND id!=?2",
            rusqlite::params![new_name, identity_id],
            |r| r.get(0),
        )
        .optional()
        .map_err(database_error)?;
    if conflict.is_some() {
        return Err(error(
            "invalid_params",
            &format!("Identity name '{new_name}' already exists"),
        ));
    }

    transaction
        .execute(
            "UPDATE speaker_identity SET name=?1 WHERE id=?2",
            rusqlite::params![new_name, identity_id],
        )
        .map_err(database_error)?;

    Ok(json!({"identity_id": identity_id, "name": new_name}))
}

fn merge_speaker_identities(
    transaction: &Transaction<'_>,
    params: &Map<String, Value>,
) -> RpcActionResult {
    let source_id = required_i64(
        params,
        "source_identity_id",
        "source_identity_id is required",
    )?;
    let target_id = required_i64(
        params,
        "target_identity_id",
        "target_identity_id is required",
    )?;
    if source_id == target_id {
        return Err(error(
            "invalid_params",
            "source_identity_id and target_identity_id must differ",
        ));
    }

    let source_exists: Option<i64> = transaction
        .query_row(
            "SELECT 1 FROM speaker_identity WHERE id=?1",
            [source_id],
            |r| r.get(0),
        )
        .optional()
        .map_err(database_error)?;
    if source_exists.is_none() {
        return Err(error(
            "invalid_params",
            &format!("Source identity {source_id} not found"),
        ));
    }

    let target_exists: Option<i64> = transaction
        .query_row(
            "SELECT 1 FROM speaker_identity WHERE id=?1",
            [target_id],
            |r| r.get(0),
        )
        .optional()
        .map_err(database_error)?;
    if target_exists.is_none() {
        return Err(error(
            "invalid_params",
            &format!("Target identity {target_id} not found"),
        ));
    }

    let allow_same_post_ids = parse_allow_same_post_ids(params)?;
    let moved_post_ids: Vec<i64> = {
        let mut stmt = transaction
            .prepare("SELECT DISTINCT post_id FROM speaker_voiceprint WHERE identity_id=?1")
            .map_err(database_error)?;
        let ids = stmt
            .query_map([source_id], |r| r.get::<_, i64>(0))
            .map_err(database_error)?
            .collect::<rusqlite::Result<Vec<_>>>()
            .map_err(database_error)?;
        ids
    };
    let reassigned = transaction
        .execute(
            "UPDATE speaker_voiceprint SET identity_id=?1 WHERE identity_id=?2",
            rusqlite::params![target_id, source_id],
        )
        .map_err(database_error)?;
    transaction
        .execute(
            "INSERT OR IGNORE INTO speaker_voiceprint_rejection(voiceprint_id, identity_id)
             SELECT voiceprint_id, ?1 FROM speaker_voiceprint_rejection WHERE identity_id=?2",
            rusqlite::params![target_id, source_id],
        )
        .map_err(database_error)?;
    transaction
        .execute(
            "DELETE FROM speaker_voiceprint_rejection WHERE identity_id=?1",
            [source_id],
        )
        .map_err(database_error)?;
    transaction
        .execute("DELETE FROM speaker_identity WHERE id=?1", [source_id])
        .map_err(database_error)?;
    raise_on_same_post_conflicts(
        transaction,
        target_id,
        &moved_post_ids,
        &allow_same_post_ids,
    )?;

    Ok(json!({
        "source_identity_id": source_id,
        "target_identity_id": target_id,
        "reassigned": reassigned,
    }))
}

#[cfg(test)]
mod tests {
    use rusqlite::Connection;
    use serde_json::json;

    use super::*;

    fn test_db() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE post(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL);
             CREATE TABLE speaker_identity(
                 id INTEGER PRIMARY KEY AUTOINCREMENT,
                 name TEXT NOT NULL UNIQUE,
                 created_at DATETIME NOT NULL
             );
             CREATE TABLE speaker_voiceprint(
                 id INTEGER PRIMARY KEY AUTOINCREMENT,
                 post_id INTEGER NOT NULL,
                 speaker_label TEXT NOT NULL,
                 model TEXT NOT NULL,
                 space TEXT NOT NULL,
                 dim INTEGER NOT NULL,
                 embedding BLOB NOT NULL,
                 clean_seconds REAL,
                 source VARCHAR(16) NOT NULL,
                 identity_id INTEGER,
                 match_score REAL,
                 match_status VARCHAR(16),
                 created_at DATETIME NOT NULL,
                 UNIQUE(post_id, speaker_label, model)
             );
             CREATE TABLE speaker_voiceprint_rejection(
                 voiceprint_id INTEGER NOT NULL, identity_id INTEGER NOT NULL,
                 PRIMARY KEY(voiceprint_id, identity_id)
             );
             INSERT INTO post(id, title) VALUES (1, 'Ep 1');",
        )
        .unwrap();
        conn
    }

    #[test]
    fn voiceprint_actions_round_trip() {
        let mut conn = test_db();
        let vec_bytes: Vec<u8> = [1.0_f32, 0.0_f32]
            .iter()
            .flat_map(|v| v.to_le_bytes())
            .collect();
        let b64 = STANDARD.encode(&vec_bytes);

        let tx = conn.transaction().unwrap();
        let res = replace_server_voiceprints(
            &tx,
            json!({
                "post_id": 1,
                "model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
                "space": "wespeaker-resnet34-lm",
                "voiceprints": [{
                    "speaker_label": "SPEAKER_00",
                    "dim": 2,
                    "embedding_b64": b64,
                    "clean_seconds": null
                }]
            })
            .as_object()
            .unwrap(),
        )
        .unwrap();
        assert_eq!(res["replaced"], 1);

        let named = name_speaker_voiceprint(
            &tx,
            json!({
                "post_id": 1,
                "speaker_label": "SPEAKER_00",
                "identity_name": "Host Alice"
            })
            .as_object()
            .unwrap(),
        )
        .unwrap();
        assert_eq!(named["updated"], 1);
        assert_eq!(named["identity_name"], "Host Alice");

        // Verified rows must not be overwritten by update_voiceprint_matches.
        let vp_id: i64 = tx
            .query_row("SELECT id FROM speaker_voiceprint", [], |r| r.get(0))
            .unwrap();
        let updated = update_voiceprint_matches(
            &tx,
            json!({
                "updates": [{
                    "id": vp_id,
                    "identity_id": null,
                    "match_score": 0.1,
                    "match_status": "unknown"
                }]
            })
            .as_object()
            .unwrap(),
        )
        .unwrap();
        assert_eq!(updated["updated"], 0);
        tx.commit().unwrap();
    }

    #[test]
    fn backfill_guard_and_rejections_are_checked_in_the_transaction() {
        let mut conn = test_db();
        conn.execute_batch(
            "CREATE TABLE transcript_segment(id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL,
                 sequence_num INTEGER, speaker_label TEXT, start_time REAL, end_time REAL);
             INSERT INTO transcript_segment VALUES (40, 1, 0, 'SPEAKER_00', 0.0, 1.25),
                                                   (41, 1, 1, NULL, 1.5, 2.0);",
        )
        .unwrap();
        let tx = conn.transaction().unwrap();
        let bytes: Vec<u8> = [1.0_f32, 0.0_f32]
            .iter()
            .flat_map(|v| v.to_le_bytes())
            .collect();
        let item = json!({"post_id": 1, "speaker_label": "SPEAKER_00", "model": "m",
                          "space": "s", "dim": 2, "embedding_b64": STANDARD.encode(&bytes)});
        let call = |end_ms: i64| {
            json!({"items": [item.clone()],
                   "require_unchanged": {"post_id": 1,
                                         "segments": [[40, 0, "SPEAKER_00", 0, end_ms]]}})
        };

        let replaced = upsert_voiceprints_backfill(&tx, call(1300).as_object().unwrap()).unwrap();
        assert_eq!(replaced["skipped"], "changed");
        let written = upsert_voiceprints_backfill(&tx, call(1250).as_object().unwrap()).unwrap();
        assert_eq!(written["upserted"], 1);
        let again = upsert_voiceprints_backfill(&tx, call(1250).as_object().unwrap()).unwrap();
        assert_eq!(again["skipped"], "changed");

        tx.execute_batch(
            "INSERT INTO speaker_identity VALUES (7, 'Rejected', 'now'), (8, 'Other', 'now');
             INSERT INTO speaker_voiceprint_rejection VALUES (1, 7);",
        )
        .unwrap();
        let update = |identity: i64| {
            json!({"updates": [{"id": 1, "identity_id": identity,
                                "match_score": 0.9, "match_status": "auto"}]})
        };
        let rejected = update_voiceprint_matches(&tx, update(7).as_object().unwrap()).unwrap();
        assert_eq!(rejected["updated"], 0);
        let accepted = update_voiceprint_matches(&tx, update(8).as_object().unwrap()).unwrap();
        assert_eq!(accepted["updated"], 1);
    }

    #[test]
    fn cut_state_compares_numbers_by_value_and_both_nulls_alike() {
        let mut conn = test_db();
        conn.execute_batch(
            "ALTER TABLE post ADD COLUMN removed_ad_windows JSON;
             ALTER TABLE post ADD COLUMN duration INTEGER;
             UPDATE post SET removed_ad_windows='[[10, 20.5]]', duration=90;",
        )
        .unwrap();
        let tx = conn.transaction().unwrap();
        let holds = |guard: Value| cut_state_unchanged(&tx, 1, guard.as_object().unwrap()).unwrap();
        assert!(holds(json!({})));
        assert!(holds(
            json!({"removed_ad_windows": [[10.0, 20.5]], "duration": 90.0})
        ));
        assert!(!holds(json!({"removed_ad_windows": [[10.0, 21.0]]})));
        assert!(!holds(json!({"removed_ad_windows": null})));
        assert!(!holds(json!({"duration": 90.5})));
        assert!(!holds(json!({"duration": null})));
        for stored in ["NULL", "'null'"] {
            tx.execute_batch(&format!("UPDATE post SET removed_ad_windows={stored}"))
                .unwrap();
            assert!(holds(json!({"removed_ad_windows": null})));
            assert!(!holds(json!({"removed_ad_windows": []})));
        }
    }

    #[test]
    fn delete_feed_voiceprints_removes_only_that_shows_rows() {
        let mut conn = test_db();
        conn.execute_batch(
            "ALTER TABLE post ADD COLUMN feed_id INTEGER;
             UPDATE post SET feed_id = 1;
             INSERT INTO post(id, title, feed_id) VALUES (2, 'Other', 2);
             INSERT INTO speaker_voiceprint(id, post_id, speaker_label, model, space, dim,
                 embedding, source, created_at)
             VALUES (1, 1, 'A', 'm', 's', 1, x'00000000', 'backfill', 'now'),
                    (2, 2, 'A', 'm', 's', 1, x'00000000', 'backfill', 'now');
             INSERT INTO speaker_voiceprint_rejection VALUES (1, 7), (2, 7);",
        )
        .unwrap();
        let tx = conn.transaction().unwrap();
        let params = json!({"feed_id": 1});
        let result = delete_feed_voiceprints(&tx, params.as_object().unwrap()).unwrap();
        assert_eq!(result["deleted"], 1);
        let remaining: Vec<i64> = tx
            .prepare("SELECT id FROM speaker_voiceprint ORDER BY id")
            .unwrap()
            .query_map([], |row| row.get(0))
            .unwrap()
            .map(Result::unwrap)
            .collect();
        assert_eq!(remaining, vec![2]);
        let rejections: i64 = tx
            .query_row(
                "SELECT COUNT(*) FROM speaker_voiceprint_rejection",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(rejections, 1);
    }

    #[test]
    fn backfill_guard_cancels_when_the_show_setting_changed() {
        let mut conn = test_db();
        conn.execute_batch(
            "CREATE TABLE feed(id INTEGER PRIMARY KEY, voiceprints_enabled BOOLEAN);
             INSERT INTO feed VALUES (1, 0);
             ALTER TABLE post ADD COLUMN feed_id INTEGER;
             UPDATE post SET feed_id = 1;
             CREATE TABLE transcript_segment(id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL,
                 sequence_num INTEGER, speaker_label TEXT, start_time REAL, end_time REAL);
             INSERT INTO transcript_segment VALUES (40, 1, 0, 'SPEAKER_00', 0.0, 1.25);",
        )
        .unwrap();
        let tx = conn.transaction().unwrap();
        let bytes: Vec<u8> = [1.0_f32, 0.0_f32]
            .iter()
            .flat_map(|v| v.to_le_bytes())
            .collect();
        let call = |setting: Value| {
            json!({"items": [{"post_id": 1, "speaker_label": "SPEAKER_00", "model": "m",
                              "space": "s", "dim": 2, "embedding_b64": STANDARD.encode(&bytes)}],
                   "require_unchanged": {"post_id": 1,
                                         "segments": [[40, 0, "SPEAKER_00", 0, 1250]],
                                         "feed_voiceprints_enabled": setting}})
        };
        let changed =
            upsert_voiceprints_backfill(&tx, call(json!(true)).as_object().unwrap()).unwrap();
        assert_eq!(changed["skipped"], "changed");
        let written =
            upsert_voiceprints_backfill(&tx, call(json!(false)).as_object().unwrap()).unwrap();
        assert_eq!(written["upserted"], 1);
    }
}
