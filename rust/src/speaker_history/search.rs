//! Speaker speech search mirrored from src/app/speaker_search.py.

use anyhow::{anyhow, Result};
use rusqlite::Connection;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};

use super::{
    json_f64, load_post, merge_intervals, named_labels, parse_cut_windows, request_feed_ids,
    request_i64, round3, row_f64, Interval, PostRow,
};

struct Hit {
    post_id: i64,
    release: Option<String>,
    start: f64,
    segment_id: i64,
    value: Value,
}

fn map_time_to_edited_timeline(time: f64, removed: &[Interval]) -> f64 {
    let mut removed_before = 0.0;
    for (start, end) in removed {
        if time >= *end {
            removed_before += end - start;
            continue;
        }
        if time > *start {
            removed_before += time - start;
        }
        break;
    }
    (time - removed_before).max(0.0)
}

fn subtract_removed(window: Interval, removed: &[Interval]) -> Vec<Interval> {
    let mut remaining = vec![window];
    for (rs, re) in removed {
        let mut updated = Vec::new();
        for (ss, se) in &remaining {
            if re <= ss || rs >= se {
                updated.push((*ss, *se));
                continue;
            }
            if rs > ss {
                updated.push((*ss, *rs));
            }
            if re < se {
                updated.push((*re, *se));
            }
        }
        remaining = updated.into_iter().filter(|(s, e)| e > s).collect();
    }
    remaining
}

/// podcast_processor.voiceprints.map_original_range_to_processed
fn map_original_range_to_processed(start: f64, end: f64, windows: &[Interval]) -> Option<Interval> {
    if end <= start {
        return None;
    }
    let merged = merge_intervals(windows);
    let retained = subtract_removed((start, end), &merged);
    let mut best = *retained.first()?;
    for item in &retained[1..] {
        if item.1 - item.0 > best.1 - best.0 {
            best = *item;
        }
    }
    let edited_start = map_time_to_edited_timeline(best.0, &merged);
    let edited_end = map_time_to_edited_timeline(best.1, &merged);
    if edited_end <= edited_start {
        return None;
    }
    Some((round3(edited_start), round3(edited_end)))
}

/// urllib.parse.quote(value, safe='/')
fn quote_path(value: &str) -> String {
    let mut out = String::new();
    for byte in value.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b'-' | b'~' | b'/') {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

fn processed_range(post: &PostRow, start: f64, end: f64) -> Option<Interval> {
    if post
        .processed_audio_path
        .as_deref()
        .is_none_or(str::is_empty)
    {
        return None;
    }
    let windows = parse_cut_windows(
        post.removed_ad_windows.as_deref(),
        post.original_duration_seconds,
    )?;
    map_original_range_to_processed(start, end, &windows)
}

/// True only when known cut windows remove the whole span from the processed audio.
fn is_cut(post: &PostRow, start: f64, end: f64) -> bool {
    if post
        .processed_audio_path
        .as_deref()
        .is_none_or(str::is_empty)
    {
        return false;
    }
    parse_cut_windows(
        post.removed_ad_windows.as_deref(),
        post.original_duration_seconds,
    )
    .is_some_and(|windows| map_original_range_to_processed(start, end, &windows).is_none())
}

pub(crate) fn run(conn: &Connection, request: &Value) -> Result<Value> {
    let identity_id = request_i64(request, "identity_id")?;
    let feed_ids = request_feed_ids(request)?;
    let query = request
        .get("query")
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow!("query must be a string"))?;
    let limit = request_i64(request, "limit")?;
    let needle = query.to_ascii_lowercase();
    if needle.is_empty() || feed_ids.is_empty() || limit <= 0 {
        return Ok(json!([]));
    }

    let named = named_labels(conn, &feed_ids, Some(identity_id))?;
    let mut labels_by_post: BTreeMap<i64, BTreeSet<String>> = BTreeMap::new();
    for (post_id, labels) in &named {
        let own: BTreeSet<String> = labels
            .iter()
            .filter(|(_, (ident, _))| *ident == identity_id)
            .map(|(label, _)| label.clone())
            .collect();
        if !own.is_empty() {
            labels_by_post.insert(*post_id, own);
        }
    }

    let mut stmt = conn.prepare_cached(
        "SELECT id, speaker_label, start_time, end_time, text FROM transcript_segment
         WHERE post_id = ?1 AND speaker_label IS NOT NULL AND instr(lower(text), ?2) > 0",
    )?;
    let mut posts: HashMap<i64, PostRow> = HashMap::new();
    let mut hits: Vec<Hit> = Vec::new();
    for (post_id, labels) in &labels_by_post {
        let rows = stmt.query_map(rusqlite::params![post_id, needle], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, Option<String>>(1)?,
                row_f64(row, 2)?,
                row_f64(row, 3)?,
                row.get::<_, String>(4)?,
            ))
        })?;
        for row in rows {
            let (segment_id, label, start, end, text) = row?;
            let (Some(label), Some(start), Some(end)) = (label, start, end) else {
                continue;
            };
            if !labels.contains(label.trim()) {
                continue;
            }
            if !posts.contains_key(post_id) {
                posts.insert(*post_id, load_post(conn, *post_id)?);
            }
            let post = &posts[post_id];
            let processed = processed_range(post, start, end);
            let release = post.release_date.clone();
            hits.push(Hit {
                post_id: *post_id,
                release: release.clone(),
                start,
                segment_id,
                value: json!({
                    "post_id": post_id,
                    "post_guid": post.guid,
                    "post_title": post.title,
                    "feed_id": post.feed_id,
                    "feed_title": post.feed_title,
                    "release_date": release,
                    "segment_id": segment_id,
                    "text": text,
                    "original_start": json_f64(round3(start)),
                    "original_end": json_f64(round3(end)),
                    "processed_start": processed.map(|p| json_f64(p.0)),
                    "processed_end": processed.map(|p| json_f64(p.1)),
                    "cut": processed.is_none() && is_cut(post, start, end),
                    "audio_url": processed.map(|_| format!(
                        "/api/posts/{}/audio?feed_id={}",
                        quote_path(&post.guid),
                        post.feed_id
                    )),
                }),
            });
        }
    }
    hits.sort_by(|a, b| {
        let by_release = match (&a.release, &b.release) {
            (Some(x), Some(y)) => y.cmp(x),
            (Some(_), None) => std::cmp::Ordering::Less,
            (None, Some(_)) => std::cmp::Ordering::Greater,
            (None, None) => std::cmp::Ordering::Equal,
        };
        by_release
            .then(b.post_id.cmp(&a.post_id))
            .then(a.start.total_cmp(&b.start))
            .then(a.segment_id.cmp(&b.segment_id))
    });
    hits.truncate(limit as usize);
    Ok(Value::Array(hits.into_iter().map(|h| h.value).collect()))
}
