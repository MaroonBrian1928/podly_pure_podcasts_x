//! Coarse roles of an episode's voices for the ad prompt, from the show's
//! earlier episodes. Mirrors src/app/speaker_roles.py.

use anyhow::{Context, Result};
use rusqlite::{params_from_iter, types::ValueRef, Connection, OptionalExtension};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};

use super::{
    anomalies::median, merge_intervals, named_labels_of_posts, placeholders, row_f64, total_length,
    Interval, NamedLabels,
};
use crate::voiceprint_match::{cosine, decode_embedding};

const ROLE_REGULAR: &str = "regular";
const ROLE_AD_VOICE: &str = "ad-voice";
const RELEASE_KEY: &str = "strftime('%Y-%m-%d %H:%M:%f', release_date)";

#[derive(Deserialize)]
struct Request {
    post_id: i64,
    max_history_episodes: usize,
    regular_min_history_episodes: usize,
    regular_min_episode_seconds: f64,
    regular_min_episode_fraction: f64,
    regular_min_median_share: f64,
    ad_voice_min_episodes: usize,
    ad_voice_min_ad_share: f64,
    ad_voice_min_similarity: f64,
    ad_voice_min_label_seconds: f64,
    content_voice_max_ad_share: f64,
}

#[derive(Default)]
struct Speech {
    intervals: Vec<Interval>,
    ad_intervals: Vec<Interval>,
}

impl Speech {
    fn combined<'a>(parts: impl Iterator<Item = &'a Speech>) -> Speech {
        let mut out = Speech::default();
        for part in parts {
            out.intervals.extend_from_slice(&part.intervals);
            out.ad_intervals.extend_from_slice(&part.ad_intervals);
        }
        out
    }

    /// Speech and ad seconds, counting overlapping segments once.
    fn seconds(&self) -> (f64, f64) {
        (
            total_length(&merge_intervals(&self.intervals)),
            total_length(&merge_intervals(&self.ad_intervals)),
        )
    }
}

type PostSpeech = HashMap<i64, BTreeMap<String, Speech>>;

pub(crate) fn run(conn: &Connection, request: &Value) -> Result<Value> {
    let request: Request =
        serde_json::from_value(request.clone()).context("invalid roles request")?;
    let history = history_post_ids(conn, &request)?;
    if history.is_empty() {
        return Ok(json!({}));
    }
    let mut post_ids = vec![request.post_id];
    post_ids.extend_from_slice(&history);
    let named = named_labels_of_posts(conn, &post_ids)?;
    let speech = post_speech(conn, &history)?;
    let mut roles: BTreeMap<String, &str> = BTreeMap::new();
    if let Some(labels) = named.get(&request.post_id) {
        for (label, (identity_id, _)) in labels {
            if let Some(role) = identity_role(&request, *identity_id, &history, &named, &speech) {
                roles.insert(label.clone(), role);
            }
        }
    }
    for label in voices_like_past_ads(conn, &request, &post_ids, &speech)? {
        roles.entry(label).or_insert(ROLE_AD_VOICE);
    }
    Ok(json!(roles))
}

/// Latest earlier episodes of the feed that have voiceprints, newest first.
fn history_post_ids(conn: &Connection, request: &Request) -> Result<Vec<i64>> {
    let current: Option<(i64, Option<String>)> = conn
        .query_row(
            &format!("SELECT feed_id, {RELEASE_KEY} FROM post WHERE id = ?1"),
            [request.post_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((feed_id, Some(released))) = current else {
        return Ok(Vec::new());
    };
    let mut stmt = conn.prepare(&format!(
        "SELECT id FROM post
         WHERE feed_id = ?1
           AND ({RELEASE_KEY} < ?2 OR ({RELEASE_KEY} = ?2 AND id < ?3))
           AND EXISTS (SELECT 1 FROM speaker_voiceprint sv WHERE sv.post_id = post.id)
         ORDER BY {RELEASE_KEY} DESC, id DESC LIMIT ?4"
    ))?;
    let rows = stmt.query_map(
        rusqlite::params![
            feed_id,
            released,
            request.post_id,
            request.max_history_episodes as i64
        ],
        |row| row.get(0),
    )?;
    Ok(rows.collect::<rusqlite::Result<Vec<i64>>>()?)
}

fn post_speech(conn: &Connection, post_ids: &[i64]) -> Result<PostSpeech> {
    let mut stmt = conn.prepare(&format!(
        "SELECT ts.post_id, ts.speaker_label, ts.start_time, ts.end_time,
                EXISTS (SELECT 1 FROM identification i
                        WHERE i.transcript_segment_id = ts.id AND i.label = 'ad')
         FROM transcript_segment ts
         WHERE ts.post_id IN ({}) AND ts.speaker_label IS NOT NULL",
        placeholders(post_ids.len())
    ))?;
    let rows = stmt.query_map(params_from_iter(post_ids.iter()), |row| {
        Ok((
            row.get::<_, i64>(0)?,
            row.get::<_, String>(1)?,
            row_f64(row, 2)?,
            row_f64(row, 3)?,
            row.get::<_, bool>(4)?,
        ))
    })?;
    let mut speech: PostSpeech = post_ids.iter().map(|id| (*id, BTreeMap::new())).collect();
    for row in rows {
        let (post_id, label, start, end, is_ad) = row?;
        let label = label.trim();
        let (false, Some(start), Some(end)) = (label.is_empty(), start, end) else {
            continue;
        };
        let entry = speech
            .entry(post_id)
            .or_default()
            .entry(label.to_string())
            .or_default();
        entry.intervals.push((start, end));
        if is_ad {
            entry.ad_intervals.push((start, end));
        }
    }
    Ok(speech)
}

fn identity_role(
    request: &Request,
    identity_id: i64,
    history: &[i64],
    named: &NamedLabels,
    speech: &PostSpeech,
) -> Option<&'static str> {
    let mut shares = Vec::new();
    let mut long_episodes = 0_usize;
    let (mut pooled_total, mut pooled_ad) = (0.0, 0.0);
    for post_id in history {
        let (Some(labels), Some(names)) = (speech.get(post_id), named.get(post_id)) else {
            continue;
        };
        let (total, ad) = Speech::combined(
            names
                .iter()
                .filter(|(_, (ident, _))| *ident == identity_id)
                .filter_map(|(label, _)| labels.get(label)),
        )
        .seconds();
        if total <= 0.0 {
            continue;
        }
        let (episode_total, _) = Speech::combined(labels.values()).seconds();
        shares.push(total / episode_total);
        pooled_total += total;
        pooled_ad += ad;
        if total >= request.regular_min_episode_seconds {
            long_episodes += 1;
        }
    }
    if shares.is_empty() {
        return None;
    }
    if pooled_ad / pooled_total >= request.ad_voice_min_ad_share {
        return (shares.len() >= request.ad_voice_min_episodes).then_some(ROLE_AD_VOICE);
    }
    let regular = history.len() >= request.regular_min_history_episodes
        && long_episodes as f64 / history.len() as f64 >= request.regular_min_episode_fraction
        && median(&shares) >= request.regular_min_median_share;
    regular.then_some(ROLE_REGULAR)
}

struct Voiceprint {
    post_id: i64,
    label: String,
    space: String,
    vector: Vec<f64>,
}

fn voiceprints(conn: &Connection, post_ids: &[i64]) -> Result<Vec<Voiceprint>> {
    let mut stmt = conn.prepare(&format!(
        "SELECT post_id, speaker_label, space, dim, embedding
         FROM speaker_voiceprint WHERE post_id IN ({})",
        placeholders(post_ids.len())
    ))?;
    let rows = stmt.query_map(params_from_iter(post_ids.iter()), |row| {
        let dim = row_f64(row, 3)?.unwrap_or(0.0) as i64;
        let vector = match row.get_ref(4)? {
            ValueRef::Blob(raw) => decode_embedding(dim, raw),
            _ => Vec::new(),
        };
        Ok(Voiceprint {
            post_id: row.get(0)?,
            label: row.get::<_, String>(1)?.trim().to_string(),
            space: row.get(2)?,
            vector,
        })
    })?;
    let mut out = rows.collect::<rusqlite::Result<Vec<_>>>()?;
    out.retain(|v| !v.vector.is_empty());
    Ok(out)
}

/// Labels of the episode that sound like ad voices of earlier episodes.
/// `post_ids` is the episode itself followed by its history.
fn voices_like_past_ads(
    conn: &Connection,
    request: &Request,
    post_ids: &[i64],
    speech: &PostSpeech,
) -> Result<BTreeSet<String>> {
    // (post_id, label) -> whether that voice was heard in ads or in content.
    let mut heard_in_ads: HashMap<(i64, &str), bool> = HashMap::new();
    for (past_id, labels) in speech {
        for (label, entry) in labels {
            let (total, ad) = entry.seconds();
            if total <= 0.0 {
                continue;
            }
            let share = ad / total;
            if share < request.content_voice_max_ad_share {
                heard_in_ads.insert((*past_id, label), false);
            } else if share >= request.ad_voice_min_ad_share
                && total >= request.ad_voice_min_label_seconds
            {
                heard_in_ads.insert((*past_id, label), true);
            }
        }
    }
    let ad_posts: BTreeSet<i64> = heard_in_ads
        .iter()
        .filter(|(_, in_ads)| **in_ads)
        .map(|((past_id, _), _)| *past_id)
        .collect();
    if ad_posts.len() < request.ad_voice_min_episodes {
        return Ok(BTreeSet::new());
    }

    let (current, past): (Vec<_>, Vec<_>) = voiceprints(conn, post_ids)?
        .into_iter()
        .partition(|v| v.post_id == request.post_id);
    let mut matched = BTreeSet::new();
    let mut conflicting = BTreeSet::new();
    for voice in &current {
        let mut ad_episodes = BTreeSet::new();
        for other in &past {
            let Some(in_ads) = heard_in_ads.get(&(other.post_id, other.label.as_str())) else {
                continue;
            };
            if other.space != voice.space
                || other.vector.len() != voice.vector.len()
                || cosine(&voice.vector, &other.vector) < request.ad_voice_min_similarity
            {
                continue;
            }
            if *in_ads {
                ad_episodes.insert(other.post_id);
            } else {
                conflicting.insert(voice.label.clone());
            }
        }
        if ad_episodes.len() >= request.ad_voice_min_episodes {
            matched.insert(voice.label.clone());
        }
    }
    Ok(matched.difference(&conflicting).cloned().collect())
}
