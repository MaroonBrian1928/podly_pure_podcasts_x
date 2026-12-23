//! Cut anomalies: named speakers whose ad-removal share is far above their
//! history on the same feed. Mirrors src/app/speaker_anomalies.py.

use anyhow::Result;
use rusqlite::{types::ValueRef, Connection, OptionalExtension};
use serde_json::{json, Value};
use std::collections::HashMap;

use super::{
    collect_appearances, format_date, intersection_length, json_f64, merge_intervals,
    parse_cut_windows, request_i64, round3, row_f64, Interval,
};

const MIN_SPEECH_SECONDS: f64 = 60.0;
const MIN_REMOVED_SECONDS: f64 = 60.0;
const MIN_CUT_SHARE: f64 = 0.20;
const MIN_HISTORY_EPISODES: usize = 5;
const MAX_HISTORY_EPISODES: usize = 20;
const MAD_SCALE: f64 = 1.4826;
const MIN_SPREAD: f64 = 0.02;
const SPREAD_MULTIPLIER: f64 = 3.0;

/// One earlier appearance: its (release date, post id) order key and cut share.
type HistoryEntry = ((String, i64), f64);

pub(crate) fn run(conn: &Connection, request: &Value) -> Result<Value> {
    let post_id = request_i64(request, "post_id")?;
    Ok(Value::Array(speaker_cut_anomalies(conn, post_id)?))
}

pub(super) fn median(values: &[f64]) -> f64 {
    let mut ordered = values.to_vec();
    ordered.sort_by(|a, b| a.total_cmp(b));
    let mid = ordered.len() / 2;
    if ordered.len() % 2 == 1 {
        ordered[mid]
    } else {
        (ordered[mid - 1] + ordered[mid]) / 2.0
    }
}

struct PostInfo {
    release: Option<String>,
    cut: Option<Vec<Interval>>,
}

pub(crate) fn speaker_cut_anomalies(conn: &Connection, post_id: i64) -> Result<Vec<Value>> {
    let has_table = conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='speaker_voiceprint'",
            [],
            |_| Ok(true),
        )
        .optional()?
        .unwrap_or(false);
    if !has_table {
        return Ok(Vec::new());
    }
    let feed_id: Option<i64> = conn
        .query_row("SELECT feed_id FROM post WHERE id = ?1", [post_id], |r| {
            r.get(0)
        })
        .optional()?;
    let Some(feed_id) = feed_id else {
        return Ok(Vec::new());
    };

    let mut posts: HashMap<i64, PostInfo> = HashMap::new();
    {
        let mut stmt = conn.prepare(
            "SELECT id, release_date, removed_ad_windows, original_duration_seconds
             FROM post WHERE feed_id = ?1",
        )?;
        let rows = stmt.query_map([feed_id], |row| {
            let removed = match row.get_ref(2)? {
                ValueRef::Text(b) => Some(String::from_utf8_lossy(b).into_owned()),
                _ => None,
            };
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, Option<String>>(1)?,
                removed,
                row_f64(row, 3)?,
            ))
        })?;
        for row in rows {
            let (id, release, removed, original) = row?;
            posts.insert(
                id,
                PostInfo {
                    release: format_date(release.as_deref()),
                    cut: parse_cut_windows(removed.as_deref(), original)
                        .map(|w| merge_intervals(&w)),
                },
            );
        }
    }
    let Some(current) = posts.get(&post_id) else {
        return Ok(Vec::new());
    };

    let (appearances, _) = collect_appearances(conn, &[feed_id], None)?;
    let mut history: HashMap<i64, Vec<HistoryEntry>> = HashMap::new();
    let mut mine = Vec::new();
    for appearance in &appearances {
        let Some(info) = posts.get(&appearance.post_id) else {
            continue;
        };
        let Some(cut) = &info.cut else { continue };
        if appearance.speech < MIN_SPEECH_SECONDS {
            continue;
        }
        let removed = intersection_length(&appearance.intervals, cut);
        if appearance.post_id == post_id {
            mine.push((appearance, removed));
        } else if let (Some(release), Some(current_release)) = (&info.release, &current.release) {
            let order = (release.clone(), appearance.post_id);
            if order < (current_release.clone(), post_id) {
                history
                    .entry(appearance.identity_id)
                    .or_default()
                    .push((order, removed / appearance.speech));
            }
        }
    }

    let mut name_stmt = conn.prepare_cached("SELECT name FROM speaker_identity WHERE id = ?1")?;
    let mut found: Vec<(f64, i64, Value)> = Vec::new();
    for (appearance, removed) in mine {
        let mut past = history.remove(&appearance.identity_id).unwrap_or_default();
        past.sort_by(|a, b| b.0.cmp(&a.0));
        let shares: Vec<f64> = past
            .iter()
            .take(MAX_HISTORY_EPISODES)
            .map(|(_, s)| *s)
            .collect();
        let name: Option<String> = name_stmt
            .query_row([appearance.identity_id], |r| r.get(0))
            .optional()?;
        let Some(name) = name else { continue };
        if shares.len() < MIN_HISTORY_EPISODES {
            continue;
        }
        let cut_share = removed / appearance.speech;
        let typical = median(&shares);
        let deviations: Vec<f64> = shares.iter().map(|x| (x - typical).abs()).collect();
        let mad = median(&deviations);
        let threshold = typical + SPREAD_MULTIPLIER * (MAD_SCALE * mad).max(MIN_SPREAD);
        if removed >= MIN_REMOVED_SECONDS && cut_share > MIN_CUT_SHARE && cut_share > threshold {
            found.push((
                cut_share,
                appearance.identity_id,
                json!({
                    "identity_id": appearance.identity_id,
                    "name": name,
                    "speaker_labels": appearance.labels.iter().collect::<Vec<_>>(),
                    "speech_seconds": json_f64(round3(appearance.speech)),
                    "removed_seconds": json_f64(round3(removed)),
                    "cut_share": json_f64(round3(cut_share)),
                    "typical_share": json_f64(round3(typical)),
                    "history_episodes": shares.len(),
                }),
            ));
        }
    }
    found.sort_by(|a, b| b.0.total_cmp(&a.0).then(a.1.cmp(&b.1)));
    Ok(found.into_iter().map(|(_, _, v)| v).collect())
}
