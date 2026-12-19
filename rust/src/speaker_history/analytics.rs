//! Per-speaker analytics mirrored from src/app/speaker_analytics.py.

use anyhow::Result;
use rusqlite::Connection;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};

use super::{
    collect_appearances, identity_names, intersection_length, json_f64, load_post, merge_intervals,
    named_labels, parse_cut_windows, placeholders, post_segments, request_f64_or, request_feed_ids,
    request_i64, round3, total_length, Interval,
};

const CO_SPEAKER_LIMIT: usize = 10;

#[derive(Default)]
struct Month {
    episodes: i64,
    speech: f64,
    share: f64,
}

fn coverage(conn: &Connection, feed_ids: &[i64]) -> Result<(i64, i64)> {
    if feed_ids.is_empty() {
        return Ok((0, 0));
    }
    let base = format!(
        "SELECT id FROM post WHERE feed_id IN ({}) AND processed_audio_path IS NOT NULL AND processed_audio_path != ''",
        placeholders(feed_ids.len())
    );
    let processed: i64 = conn.query_row(
        &format!("SELECT COUNT(*) FROM ({base})"),
        rusqlite::params_from_iter(feed_ids.iter()),
        |row| row.get(0),
    )?;
    let with_voices: i64 = conn.query_row(
        &format!(
            "SELECT COUNT(DISTINCT post_id) FROM speaker_voiceprint WHERE post_id IN ({base})"
        ),
        rusqlite::params_from_iter(feed_ids.iter()),
        |row| row.get(0),
    )?;
    Ok((processed, with_voices))
}

fn co_speakers(
    conn: &Connection,
    identity_id: i64,
    feed_ids: &[i64],
    post_ids: &BTreeSet<i64>,
    min_seconds: f64,
) -> Result<Vec<Value>> {
    if post_ids.is_empty() {
        return Ok(Vec::new());
    }
    let named = named_labels(conn, feed_ids, Some(identity_id))?;
    let mut shared: BTreeMap<i64, i64> = BTreeMap::new();
    for (post_id, labels) in &named {
        if !post_ids.contains(post_id) {
            continue;
        }
        let mut by_identity: HashMap<i64, Vec<Interval>> = HashMap::new();
        for (label, interval) in post_segments(conn, *post_id)? {
            if let Some((ident, _)) = labels.get(&label) {
                if *ident != identity_id {
                    by_identity.entry(*ident).or_default().push(interval);
                }
            }
        }
        for (other, intervals) in by_identity {
            if total_length(&merge_intervals(&intervals)) >= min_seconds {
                *shared.entry(other).or_insert(0) += 1;
            }
        }
    }
    let ids: Vec<i64> = shared.keys().copied().collect();
    let names = identity_names(conn, &ids)?;
    let mut people: Vec<(i64, String, i64)> = shared
        .into_iter()
        .filter_map(|(id, count)| names.get(&id).map(|n| (id, n.clone(), count)))
        .collect();
    people.sort_by(|a, b| {
        b.2.cmp(&a.2)
            .then_with(|| a.1.cmp(&b.1))
            .then(a.0.cmp(&b.0))
    });
    people.truncate(CO_SPEAKER_LIMIT);
    Ok(people
        .into_iter()
        .map(|(id, name, count)| json!({"identity_id": id, "name": name, "shared_episodes": count}))
        .collect())
}

pub(crate) fn run(conn: &Connection, request: &Value) -> Result<Value> {
    let identity_id = request_i64(request, "identity_id")?;
    let feed_ids = request_feed_ids(request)?;
    let min_seconds = request_f64_or(request, "min_seconds", 60.0)?;
    let (appearances, episode_speech) = collect_appearances(conn, &feed_ids, Some(identity_id))?;

    let mut episodes = 0i64;
    let mut feeds: BTreeSet<i64> = BTreeSet::new();
    let mut post_ids: BTreeSet<i64> = BTreeSet::new();
    let (mut speech, mut removed, mut removed_speech) = (0.0f64, 0.0f64, 0.0f64);
    let mut known = 0i64;
    let mut months: BTreeMap<String, Month> = BTreeMap::new();
    for appearance in appearances.iter().filter(|a| a.speech >= min_seconds) {
        let post = load_post(conn, appearance.post_id)?;
        let episode = episode_speech
            .get(&appearance.post_id)
            .copied()
            .unwrap_or(0.0);
        let rounded = round3(appearance.speech);
        let share = if episode > 0.0 {
            round3(appearance.speech / episode)
        } else {
            0.0
        };
        let cut_removed = parse_cut_windows(
            post.removed_ad_windows.as_deref(),
            post.original_duration_seconds,
        )
        .map(|windows| {
            round3(intersection_length(
                &appearance.intervals,
                &merge_intervals(&windows),
            ))
        });
        episodes += 1;
        feeds.insert(post.feed_id);
        post_ids.insert(appearance.post_id);
        speech += rounded;
        if let Some(cut) = cut_removed {
            removed += cut;
            removed_speech += rounded;
            known += 1;
        }
        if let Some(release) = post.release_date.as_deref() {
            let entry = months.entry(release.chars().take(7).collect()).or_default();
            entry.episodes += 1;
            entry.speech += rounded;
            entry.share += share;
        }
    }
    let (processed, with_voices) = coverage(conn, &feed_ids)?;
    let removed_share = if removed_speech > 0.0 {
        json_f64(round3(removed / removed_speech))
    } else {
        Value::Null
    };
    Ok(json!({
        "totals": {
            "episodes": episodes,
            "feeds": feeds.len(),
            "speaking_seconds": json_f64(round3(speech)),
            "removed_seconds": json_f64(round3(removed)),
            "removed_known_episodes": known,
            "removed_share": removed_share,
        },
        "by_month": months
            .into_iter()
            .map(|(month, m)| json!({
                "month": month,
                "episodes": m.episodes,
                "speaking_seconds": json_f64(round3(m.speech)),
                "average_share": json_f64(round3(m.share / m.episodes as f64)),
            }))
            .collect::<Vec<_>>(),
        "co_speakers": co_speakers(conn, identity_id, &feed_ids, &post_ids, min_seconds)?,
        "coverage": {"processed_episodes": processed, "episodes_with_voices": with_voices},
    }))
}
