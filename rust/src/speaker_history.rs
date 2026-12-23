//! Read-only speaker-history queries mirrored from src/app/speaker_history.py.
//! Output must match the Python implementation exactly.

use anyhow::{anyhow, Context, Result};
use chrono::{DateTime, NaiveDateTime, Timelike};
use rusqlite::{params_from_iter, types::ValueRef, Connection};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};

mod analytics;
mod anomalies;
mod roles;
mod search;

pub(crate) type Interval = (f64, f64);

/// post_id -> label -> (identity_id, match_status)
pub(crate) type NamedLabels = BTreeMap<i64, BTreeMap<String, (i64, String)>>;

type LabelChoice = (RankKey, Option<i64>, Option<String>);

pub(crate) const NAMED_STATUSES: [&str; 2] = ["verified", "auto"];

pub(crate) fn run(op: &str, conn: &Connection, request: &Value) -> Result<Value> {
    match op {
        "people" => list_people(conn, request),
        "appearances" => appearances(conn, request),
        "identity" => identity(conn, request),
        "analytics" => analytics::run(conn, request),
        "search" => search::run(conn, request),
        "anomalies" => anomalies::run(conn, request),
        "roles" => roles::run(conn, request),
        other => Err(anyhow!("unknown speakers op: {other}")),
    }
}

// ---------------------------------------------------------------------------
// Request parsing
// ---------------------------------------------------------------------------

pub(crate) fn request_feed_ids(request: &Value) -> Result<Vec<i64>> {
    let raw = request
        .get("feed_ids")
        .and_then(Value::as_array)
        .ok_or_else(|| anyhow!("feed_ids must be a list"))?;
    let mut ids = raw
        .iter()
        .map(|v| {
            v.as_i64()
                .ok_or_else(|| anyhow!("feed_ids must be integers"))
        })
        .collect::<Result<Vec<_>>>()?;
    ids.sort_unstable();
    ids.dedup();
    Ok(ids)
}

pub(crate) fn request_i64(request: &Value, key: &str) -> Result<i64> {
    request
        .get(key)
        .and_then(Value::as_i64)
        .ok_or_else(|| anyhow!("{key} must be an integer"))
}

pub(crate) fn request_f64_or(request: &Value, key: &str, default: f64) -> Result<f64> {
    match request.get(key) {
        None | Some(Value::Null) => Ok(default),
        Some(v) => v.as_f64().ok_or_else(|| anyhow!("{key} must be a number")),
    }
}

pub(crate) fn placeholders(n: usize) -> String {
    vec!["?"; n].join(",")
}

// ---------------------------------------------------------------------------
// Numeric / date helpers
// ---------------------------------------------------------------------------

/// Python `round(x, 3)`: exact decimal rounding, ties to even.
pub(crate) fn round3(value: f64) -> f64 {
    if !value.is_finite() {
        return value;
    }
    format!("{value:.3}").parse::<f64>().unwrap_or(value)
}

pub(crate) fn json_f64(value: f64) -> Value {
    serde_json::Number::from_f64(value)
        .map(Value::Number)
        .unwrap_or(Value::Null)
}

/// Tolerant REAL/INTEGER/TEXT reader for SQLite numeric columns.
pub(crate) fn value_ref_f64(value: ValueRef<'_>) -> Option<f64> {
    match value {
        ValueRef::Null | ValueRef::Blob(_) => None,
        ValueRef::Integer(v) => Some(v as f64),
        ValueRef::Real(v) => Some(v),
        ValueRef::Text(bytes) => String::from_utf8_lossy(bytes).trim().parse::<f64>().ok(),
    }
}

pub(crate) fn row_f64(row: &rusqlite::Row<'_>, idx: usize) -> rusqlite::Result<Option<f64>> {
    Ok(value_ref_f64(row.get_ref(idx)?))
}

/// Python `datetime.isoformat()` of a stored SQLAlchemy DateTime.
pub(crate) fn format_date(raw: Option<&str>) -> Option<String> {
    let raw = raw?;
    if let Ok(dt) = DateTime::parse_from_rfc3339(raw) {
        return Some(dt.to_rfc3339());
    }
    for fmt in ["%Y-%m-%d %H:%M:%S%.f", "%Y-%m-%dT%H:%M:%S%.f"] {
        if let Ok(naive) = NaiveDateTime::parse_from_str(raw, fmt) {
            let base = naive.format("%Y-%m-%dT%H:%M:%S").to_string();
            let micros = naive.nanosecond() / 1000;
            return Some(if micros == 0 {
                base
            } else {
                format!("{base}.{micros:06}")
            });
        }
    }
    Some(raw.to_string())
}

// ---------------------------------------------------------------------------
// Interval helpers
// ---------------------------------------------------------------------------

pub(crate) fn merge_intervals(intervals: &[Interval]) -> Vec<Interval> {
    let mut ordered: Vec<Interval> = intervals.iter().copied().filter(|(s, e)| e > s).collect();
    ordered.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.total_cmp(&b.1)));
    let mut merged: Vec<Interval> = Vec::with_capacity(ordered.len());
    for (start, end) in ordered {
        match merged.last_mut() {
            Some(last) if start <= last.1 => {
                if end > last.1 {
                    last.1 = end;
                }
            }
            _ => merged.push((start, end)),
        }
    }
    merged
}

pub(crate) fn total_length(merged: &[Interval]) -> f64 {
    let mut total = 0.0;
    for (start, end) in merged {
        total += end - start;
    }
    total
}

pub(crate) fn intersection_length(a: &[Interval], b: &[Interval]) -> f64 {
    let mut total = 0.0;
    let (mut i, mut j) = (0, 0);
    while i < a.len() && j < b.len() {
        let start = a[i].0.max(b[j].0);
        let end = a[i].1.min(b[j].1);
        if end > start {
            total += end - start;
        }
        if a[i].1 < b[j].1 {
            i += 1;
        } else {
            j += 1;
        }
    }
    total
}

fn json_to_f64(value: &Value) -> Option<f64> {
    match value {
        Value::Number(n) => n.as_f64(),
        Value::Bool(b) => Some(if *b { 1.0 } else { 0.0 }),
        Value::String(s) => s.trim().parse::<f64>().ok(),
        _ => None,
    }
}

/// Mirrors app.cut_stats.stored_cut_windows: None when nothing was recorded.
pub(crate) fn parse_cut_windows(
    removed_ad_windows: Option<&str>,
    original_duration_seconds: Option<f64>,
) -> Option<Vec<Interval>> {
    original_duration_seconds?;
    let parsed: Value = serde_json::from_str(removed_ad_windows?).ok()?;
    let items = parsed.as_array()?;
    let mut windows = Vec::new();
    for item in items {
        let Some(pair) = item.as_array() else {
            continue;
        };
        if pair.len() < 2 {
            continue;
        }
        if let (Some(s), Some(e)) = (json_to_f64(&pair[0]), json_to_f64(&pair[1])) {
            windows.push((s, e));
        }
    }
    Some(windows)
}

// ---------------------------------------------------------------------------
// Named-label resolution and appearances
// ---------------------------------------------------------------------------

fn status_rank(status: Option<&str>) -> u8 {
    match status {
        Some("verified") => 0,
        Some("auto") => 1,
        Some("review") => 2,
        Some("unknown") => 3,
        _ => 4,
    }
}

type RankKey = (u8, u8, f64, i64);

fn key_less(a: &RankKey, b: &RankKey) -> bool {
    (a.0, a.1)
        .cmp(&(b.0, b.1))
        .then(a.2.total_cmp(&b.2))
        .then(a.3.cmp(&b.3))
        .is_lt()
}

/// post_id -> label -> (identity_id, status) for verified/auto labels, using
/// the precedence of the stats speaker resolution (status rank, score, id).
pub(crate) fn named_labels(
    conn: &Connection,
    feed_ids: &[i64],
    identity_id: Option<i64>,
) -> Result<NamedLabels> {
    if feed_ids.is_empty() {
        return Ok(BTreeMap::new());
    }
    let mut filter = format!("p.feed_id IN ({})", placeholders(feed_ids.len()));
    let mut params: Vec<i64> = feed_ids.to_vec();
    if let Some(ident) = identity_id {
        filter.push_str(
            " AND sv.post_id IN (SELECT DISTINCT post_id FROM speaker_voiceprint WHERE identity_id = ?)",
        );
        params.push(ident);
    }
    named_labels_where(conn, &filter, &params)
}

/// `named_labels` restricted to the given episodes.
pub(crate) fn named_labels_of_posts(conn: &Connection, post_ids: &[i64]) -> Result<NamedLabels> {
    let filter = format!("sv.post_id IN ({})", placeholders(post_ids.len()));
    named_labels_where(conn, &filter, post_ids)
}

fn named_labels_where(conn: &Connection, filter: &str, params: &[i64]) -> Result<NamedLabels> {
    let mut out: NamedLabels = BTreeMap::new();
    let mut stmt = conn.prepare(&format!(
        "SELECT sv.id, sv.post_id, sv.speaker_label, sv.match_status, sv.match_score, sv.identity_id
         FROM speaker_voiceprint sv JOIN post p ON p.id = sv.post_id
         WHERE {filter}"
    ))?;
    let rows = stmt.query_map(params_from_iter(params.iter()), |row| {
        Ok((
            row.get::<_, i64>(0)?,
            row.get::<_, i64>(1)?,
            row.get::<_, Option<String>>(2)?,
            row.get::<_, Option<String>>(3)?,
            row_f64(row, 4)?,
            row.get::<_, Option<i64>>(5)?,
        ))
    })?;
    let mut best: HashMap<(i64, String), LabelChoice> = HashMap::new();
    for row in rows {
        let (vp_id, post_id, raw_label, raw_status, score, ident) = row?;
        let label = raw_label.as_deref().map(str::trim).unwrap_or("");
        if label.is_empty() {
            continue;
        }
        let status = raw_status
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        if ident.is_none() && status.is_none() {
            continue;
        }
        let key: RankKey = (
            status_rank(status.as_deref()),
            u8::from(score.is_none()),
            score.map(|s| -s).unwrap_or(0.0),
            -vp_id,
        );
        let map_key = (post_id, label.to_string());
        let replace = best
            .get(&map_key)
            .is_none_or(|(existing, _, _)| key_less(&key, existing));
        if replace {
            best.insert(map_key, (key, ident, status));
        }
    }
    for ((post_id, label), (_, ident, status)) in best {
        let (Some(ident), Some(status)) = (ident, status) else {
            continue;
        };
        if !NAMED_STATUSES.contains(&status.as_str()) {
            continue;
        }
        out.entry(post_id)
            .or_default()
            .insert(label, (ident, status));
    }
    Ok(out)
}

pub(crate) fn post_segments(conn: &Connection, post_id: i64) -> Result<Vec<(String, Interval)>> {
    let mut stmt = conn.prepare_cached(
        "SELECT speaker_label, start_time, end_time FROM transcript_segment
         WHERE post_id = ?1 AND speaker_label IS NOT NULL",
    )?;
    let rows = stmt.query_map([post_id], |row| {
        Ok((
            row.get::<_, Option<String>>(0)?,
            row_f64(row, 1)?,
            row_f64(row, 2)?,
        ))
    })?;
    let mut out = Vec::new();
    for row in rows {
        let (label, start, end) = row?;
        let label = label.as_deref().map(str::trim).unwrap_or("");
        if let (false, Some(start), Some(end)) = (label.is_empty(), start, end) {
            out.push((label.to_string(), (start, end)));
        }
    }
    Ok(out)
}

pub(crate) struct Appearance {
    pub post_id: i64,
    pub identity_id: i64,
    pub labels: BTreeSet<String>,
    pub statuses: BTreeSet<String>,
    pub intervals: Vec<Interval>,
    pub speech: f64,
}

/// Named appearances ordered by (post_id, identity_id), plus each post's
/// total labelled speech.
pub(crate) fn collect_appearances(
    conn: &Connection,
    feed_ids: &[i64],
    identity_id: Option<i64>,
) -> Result<(Vec<Appearance>, HashMap<i64, f64>)> {
    let named = named_labels(conn, feed_ids, identity_id)?;
    let mut appearances = Vec::new();
    let mut episode_speech = HashMap::new();
    for (post_id, labels) in &named {
        if let Some(ident) = identity_id {
            if !labels.values().any(|(i, _)| *i == ident) {
                continue;
            }
        }
        let segments = post_segments(conn, *post_id)?;
        let all: Vec<Interval> = segments.iter().map(|(_, i)| *i).collect();
        episode_speech.insert(*post_id, total_length(&merge_intervals(&all)));
        let mut by_identity: BTreeMap<i64, Appearance> = BTreeMap::new();
        for (label, (ident, status)) in labels {
            if identity_id.is_some_and(|want| want != *ident) {
                continue;
            }
            let entry = by_identity.entry(*ident).or_insert_with(|| Appearance {
                post_id: *post_id,
                identity_id: *ident,
                labels: BTreeSet::new(),
                statuses: BTreeSet::new(),
                intervals: Vec::new(),
                speech: 0.0,
            });
            entry.labels.insert(label.clone());
            entry.statuses.insert(status.clone());
        }
        for (label, interval) in &segments {
            if let Some((ident, _)) = labels.get(label) {
                if let Some(entry) = by_identity.get_mut(ident) {
                    entry.intervals.push(*interval);
                }
            }
        }
        for (_, mut appearance) in by_identity {
            appearance.intervals = merge_intervals(&appearance.intervals);
            appearance.speech = total_length(&appearance.intervals);
            appearances.push(appearance);
        }
    }
    Ok((appearances, episode_speech))
}

// ---------------------------------------------------------------------------
// Ops
// ---------------------------------------------------------------------------

fn identity_names(conn: &Connection, ids: &[i64]) -> Result<HashMap<i64, String>> {
    let mut out = HashMap::new();
    let mut stmt = conn.prepare_cached("SELECT name FROM speaker_identity WHERE id = ?1")?;
    for id in ids {
        let name: Option<String> = stmt
            .query_map([id], |row| row.get::<_, String>(0))?
            .next()
            .transpose()?;
        if let Some(name) = name {
            out.insert(*id, name);
        }
    }
    Ok(out)
}

struct PostRow {
    guid: String,
    title: String,
    release_date: Option<String>,
    feed_id: i64,
    feed_title: Option<String>,
    processed_audio_path: Option<String>,
    removed_ad_windows: Option<String>,
    original_duration_seconds: Option<f64>,
}

fn load_post(conn: &Connection, post_id: i64) -> Result<PostRow> {
    let mut stmt = conn.prepare_cached(
        "SELECT p.guid, p.title, p.release_date, p.feed_id, f.title, p.processed_audio_path,
                p.removed_ad_windows, p.original_duration_seconds
         FROM post p LEFT JOIN feed f ON f.id = p.feed_id WHERE p.id = ?1",
    )?;
    stmt.query_row([post_id], |row| {
        Ok(PostRow {
            guid: row.get(0)?,
            title: row.get(1)?,
            release_date: format_date(row.get::<_, Option<String>>(2)?.as_deref()),
            feed_id: row.get(3)?,
            feed_title: row.get(4)?,
            processed_audio_path: row.get(5)?,
            removed_ad_windows: match row.get_ref(6)? {
                ValueRef::Text(b) => Some(String::from_utf8_lossy(b).into_owned()),
                _ => None,
            },
            original_duration_seconds: row_f64(row, 7)?,
        })
    })
    .with_context(|| format!("failed to load post {post_id}"))
}

fn list_people(conn: &Connection, request: &Value) -> Result<Value> {
    let feed_ids = request_feed_ids(request)?;
    let min_seconds = request_f64_or(request, "min_seconds", 60.0)?;
    let (appearances, _) = collect_appearances(conn, &feed_ids, None)?;
    let qualifying: Vec<&Appearance> = appearances
        .iter()
        .filter(|a| a.speech >= min_seconds)
        .collect();
    let ids: Vec<i64> = qualifying
        .iter()
        .map(|a| a.identity_id)
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    let names = identity_names(conn, &ids)?;

    struct Totals {
        name: String,
        episodes: i64,
        feeds: BTreeSet<i64>,
        speech: f64,
        last: Option<String>,
    }
    let mut totals: BTreeMap<i64, Totals> = BTreeMap::new();
    let mut posts: HashMap<i64, (i64, Option<String>)> = HashMap::new();
    for appearance in qualifying {
        let Some(name) = names.get(&appearance.identity_id) else {
            continue;
        };
        if let std::collections::hash_map::Entry::Vacant(slot) = posts.entry(appearance.post_id) {
            let post = load_post(conn, appearance.post_id)?;
            slot.insert((post.feed_id, post.release_date));
        }
        let (feed_id, release) = &posts[&appearance.post_id];
        let entry = totals
            .entry(appearance.identity_id)
            .or_insert_with(|| Totals {
                name: name.clone(),
                episodes: 0,
                feeds: BTreeSet::new(),
                speech: 0.0,
                last: None,
            });
        entry.episodes += 1;
        entry.feeds.insert(*feed_id);
        entry.speech += appearance.speech;
        if let Some(release) = release {
            if entry.last.as_ref().is_none_or(|last| release > last) {
                entry.last = Some(release.clone());
            }
        }
    }
    let mut people: Vec<(i64, Totals, f64)> = totals
        .into_iter()
        .map(|(id, t)| {
            let rounded = round3(t.speech);
            (id, t, rounded)
        })
        .collect();
    people.sort_by(|a, b| {
        b.2.total_cmp(&a.2)
            .then_with(|| a.1.name.cmp(&b.1.name))
            .then(a.0.cmp(&b.0))
    });
    Ok(Value::Array(
        people
            .into_iter()
            .map(|(id, t, speech)| {
                json!({
                    "identity_id": id,
                    "name": t.name,
                    "episode_count": t.episodes,
                    "feed_count": t.feeds.len(),
                    "speaking_seconds": json_f64(speech),
                    "last_appearance": t.last,
                })
            })
            .collect(),
    ))
}

fn appearances(conn: &Connection, request: &Value) -> Result<Value> {
    let identity_id = request_i64(request, "identity_id")?;
    let feed_ids = request_feed_ids(request)?;
    let min_seconds = request_f64_or(request, "min_seconds", 60.0)?;
    let (appearances, episode_speech) = collect_appearances(conn, &feed_ids, Some(identity_id))?;
    let mut rows: Vec<(Option<String>, i64, Value)> = Vec::new();
    for appearance in appearances.iter().filter(|a| a.speech >= min_seconds) {
        let post = load_post(conn, appearance.post_id)?;
        let episode = episode_speech
            .get(&appearance.post_id)
            .copied()
            .unwrap_or(0.0);
        let removed = parse_cut_windows(
            post.removed_ad_windows.as_deref(),
            post.original_duration_seconds,
        )
        .map(|windows| {
            round3(intersection_length(
                &appearance.intervals,
                &merge_intervals(&windows),
            ))
        });
        let share = if episode > 0.0 {
            round3(appearance.speech / episode)
        } else {
            0.0
        };
        let status = if appearance.statuses.contains("verified") {
            "verified"
        } else {
            "auto"
        };
        let audio_available = post
            .processed_audio_path
            .as_deref()
            .is_some_and(|p| !p.is_empty());
        let value = json!({
            "post_id": appearance.post_id,
            "post_guid": post.guid,
            "post_title": post.title,
            "release_date": post.release_date,
            "feed_id": post.feed_id,
            "feed_title": post.feed_title,
            "speaker_labels": appearance.labels.iter().collect::<Vec<_>>(),
            "match_status": status,
            "speaking_seconds": json_f64(round3(appearance.speech)),
            "episode_speech_seconds": json_f64(round3(episode)),
            "share": json_f64(share),
            "removed_seconds": removed.map(json_f64),
            "audio_available": audio_available,
        });
        rows.push((post.release_date.clone(), appearance.post_id, value));
    }
    rows.sort_by(|a, b| match (&a.0, &b.0) {
        (Some(x), Some(y)) => y.cmp(x).then(b.1.cmp(&a.1)),
        (Some(_), None) => std::cmp::Ordering::Less,
        (None, Some(_)) => std::cmp::Ordering::Greater,
        (None, None) => b.1.cmp(&a.1),
    });
    Ok(Value::Array(rows.into_iter().map(|(_, _, v)| v).collect()))
}

fn identity(conn: &Connection, request: &Value) -> Result<Value> {
    let identity_id = request_i64(request, "identity_id")?;
    let feed_ids = request_feed_ids(request)?;
    let (appearances, _) = collect_appearances(conn, &feed_ids, Some(identity_id))?;
    if !appearances.iter().any(|a| a.speech > 0.0) {
        return Ok(json!({ "identity": null }));
    }
    let names = identity_names(conn, &[identity_id])?;
    Ok(json!({
        "identity": names
            .get(&identity_id)
            .map(|name| json!({ "identity_id": identity_id, "name": name })),
    }))
}
