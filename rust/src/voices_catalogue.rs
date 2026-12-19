//! Read-only Voices catalogue (`GET /api/voices`). Output must match
//! `voices_routes._voices_catalogue_python` exactly.
use crate::speaker_history::{format_date, json_f64, request_f64_or, round3, value_ref_f64};
use crate::voiceprint_match::unknown_group_count;
use anyhow::{anyhow, Context, Result};
use clap::Args;
use rusqlite::{types::ValueRef, Connection, OpenFlags};
use serde_json::{json, Map, Value};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::PathBuf;

const SQL_IN_CHUNK_SIZE: usize = 500;

#[derive(Args)]
pub struct CatalogueArgs {
    #[arg(long)]
    db: PathBuf,
    #[arg(long = "request-json")]
    request_json: String,
}

struct VoiceRow {
    id: i64,
    post_id: i64,
    label: String,
    identity_id: Option<i64>,
    match_score: Option<f64>,
    match_status: String,
    source: String,
    model: String,
    space: String,
    clean_seconds: Option<f64>,
    guid: String,
    title: String,
    release_date: Option<String>,
    feed_id: i64,
    feed_title: String,
}

struct Appearance {
    feed_id: i64,
    talk_seconds: f64,
    value: Value,
}

fn int(row: &rusqlite::Row<'_>, idx: usize) -> rusqlite::Result<i64> {
    Ok(value_ref_f64(row.get_ref(idx)?).unwrap_or(0.0) as i64)
}

fn opt_int(row: &rusqlite::Row<'_>, idx: usize) -> rusqlite::Result<Option<i64>> {
    Ok(match row.get_ref(idx)? {
        ValueRef::Null => None,
        value => value_ref_f64(value).map(|v| v as i64),
    })
}

/// Python `round(x, 1)`: exact decimal rounding, ties to even.
fn round1(value: f64) -> f64 {
    if !value.is_finite() {
        return value;
    }
    format!("{value:.1}").parse::<f64>().unwrap_or(value)
}

fn optional_filter(request: &Value, key: &str) -> Result<Option<i64>> {
    match request.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v
            .as_i64()
            .map(Some)
            .ok_or_else(|| anyhow!("{key} must be an integer")),
    }
}

fn load_rows(conn: &Connection) -> Result<Vec<VoiceRow>> {
    let mut stmt = conn.prepare(
        "SELECT sv.id, sv.post_id, sv.speaker_label, sv.identity_id, sv.match_score,
                sv.match_status, sv.source, sv.model, sv.space, sv.clean_seconds,
                p.guid, p.title, p.release_date, f.id, f.title
         FROM speaker_voiceprint sv
         JOIN post p ON sv.post_id = p.id
         JOIN feed f ON p.feed_id = f.id
         LEFT JOIN speaker_identity si ON sv.identity_id = si.id
         WHERE sv.match_status IN ('verified', 'auto')
         ORDER BY p.release_date DESC, sv.post_id DESC, sv.id ASC",
    )?;
    let rows = stmt.query_map([], |r| {
        Ok(VoiceRow {
            id: int(r, 0)?,
            post_id: int(r, 1)?,
            label: r.get::<_, String>(2)?.trim().to_string(),
            identity_id: opt_int(r, 3)?,
            match_score: value_ref_f64(r.get_ref(4)?),
            match_status: r.get(5)?,
            source: r.get(6)?,
            model: r.get(7)?,
            space: r.get(8)?,
            clean_seconds: value_ref_f64(r.get_ref(9)?),
            guid: r.get(10)?,
            title: r.get(11)?,
            release_date: format_date(r.get::<_, Option<String>>(12)?.as_deref()),
            feed_id: int(r, 13)?,
            feed_title: r.get(14)?,
        })
    })?;
    rows.collect::<rusqlite::Result<Vec<_>>>()
        .map_err(Into::into)
}

/// One named voiceprint per post and speaker label: verified before auto, scored
/// before unscored, higher score, then lower id.
fn appearance_ids(rows: &[VoiceRow], identities: &HashSet<i64>) -> HashSet<i64> {
    type Rank = (u8, u8, f64, i64);
    let mut best: HashMap<(i64, &str), (Rank, i64)> = HashMap::new();
    for vp in rows {
        let status_rank = match vp.match_status.as_str() {
            "verified" => 0,
            "auto" => 1,
            _ => continue,
        };
        if !vp.identity_id.is_some_and(|id| identities.contains(&id)) {
            continue;
        }
        let rank: Rank = (
            status_rank,
            u8::from(vp.match_score.is_none()),
            vp.match_score.map_or(0.0, |s| -s),
            -vp.id,
        );
        let better = best
            .get(&(vp.post_id, vp.label.as_str()))
            .is_none_or(|(cur, _)| {
                rank.0
                    .cmp(&cur.0)
                    .then(rank.1.cmp(&cur.1))
                    .then(rank.2.total_cmp(&cur.2))
                    .then(rank.3.cmp(&cur.3))
                    .is_lt()
            });
        if better {
            best.insert((vp.post_id, vp.label.as_str()), (rank, vp.id));
        }
    }
    best.into_values().map(|(_, id)| id).collect()
}

fn talk_seconds(
    conn: &Connection,
    post_ids: &BTreeSet<i64>,
) -> Result<HashMap<(i64, String), f64>> {
    let mut totals = HashMap::new();
    let ids: Vec<i64> = post_ids.iter().copied().collect();
    for batch in ids.chunks(SQL_IN_CHUNK_SIZE) {
        let sql = format!(
            "SELECT post_id, speaker_label, SUM(end_time - start_time)
             FROM transcript_segment
             WHERE post_id IN ({}) AND speaker_label IS NOT NULL AND end_time > start_time
             GROUP BY post_id, speaker_label",
            vec!["?"; batch.len()].join(",")
        );
        let mut stmt = conn.prepare(&sql)?;
        let mut rows = stmt.query(rusqlite::params_from_iter(batch.iter()))?;
        while let Some(r) = rows.next()? {
            let label: Option<String> = r.get(1)?;
            let seconds = value_ref_f64(r.get_ref(2)?);
            if let (Some(label), Some(seconds)) = (label, seconds) {
                let label = label.trim();
                if !label.is_empty() {
                    totals.insert((int(r, 0)?, label.to_string()), round1(seconds));
                }
            }
        }
    }
    Ok(totals)
}

fn status_count(conn: &Connection, status: &str) -> Result<i64> {
    Ok(conn.query_row(
        "SELECT COUNT(*) FROM speaker_voiceprint sv
         JOIN post p ON sv.post_id = p.id JOIN feed f ON p.feed_id = f.id
         WHERE sv.match_status = ?1",
        [status],
        |r| r.get(0),
    )?)
}

fn unknown_voiceprint_count(conn: &Connection) -> Result<i64> {
    Ok(conn.query_row(
        "SELECT COUNT(*) FROM speaker_voiceprint sv
         JOIN post p ON sv.post_id = p.id JOIN feed f ON p.feed_id = f.id
         WHERE sv.match_status = 'unknown' OR sv.match_status IS NULL",
        [],
        |r| r.get(0),
    )?)
}

pub fn run(args: CatalogueArgs) -> Result<Value> {
    let request: Value =
        serde_json::from_str(&args.request_json).with_context(|| "invalid --request-json")?;
    let feed_filter = optional_filter(&request, "feed_id")?;
    let identity_filter = optional_filter(&request, "identity_id")?;
    let threshold = request_f64_or(&request, "threshold", 0.80)?;
    let centroid_floor = request_f64_or(&request, "centroid_floor", 0.75)?;
    let conn = Connection::open_with_flags(&args.db, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .with_context(|| format!("open database {}", args.db.display()))?;

    let identities: Vec<(i64, String, Option<String>)> = {
        let mut stmt =
            conn.prepare("SELECT id, name, created_at FROM speaker_identity ORDER BY name ASC")?;
        let rows = stmt.query_map([], |r| {
            Ok((
                int(r, 0)?,
                r.get::<_, String>(1)?,
                format_date(r.get::<_, Option<String>>(2)?.as_deref()),
            ))
        })?;
        rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    let identity_ids: HashSet<i64> = identities.iter().map(|i| i.0).collect();

    let rows = load_rows(&conn)?;
    let kept = appearance_ids(&rows, &identity_ids);
    let selected = |vp: &VoiceRow| {
        kept.contains(&vp.id)
            && feed_filter.is_none_or(|f| f == vp.feed_id)
            && identity_filter.is_none_or(|i| Some(i) == vp.identity_id)
    };
    let post_ids: BTreeSet<i64> = rows
        .iter()
        .filter(|vp| selected(vp))
        .map(|vp| vp.post_id)
        .collect();
    let talk = talk_seconds(&conn, &post_ids)?;

    let mut by_identity: HashMap<i64, Vec<Appearance>> = HashMap::new();
    // feed id -> (title, voice ids, appearance count), in first-seen order.
    let mut feed_order: Vec<i64> = Vec::new();
    let mut feed_stats: HashMap<i64, (String, HashSet<i64>, i64)> = HashMap::new();
    for vp in rows.iter().filter(|vp| selected(vp)) {
        let Some(identity_id) = vp.identity_id else {
            continue;
        };
        let seconds = talk
            .get(&(vp.post_id, vp.label.clone()))
            .copied()
            .or_else(|| vp.clean_seconds.map(round1))
            .unwrap_or(0.0);
        let value = json!({
            "voiceprint_id": vp.id,
            "post_id": vp.post_id,
            "post_guid": vp.guid,
            "post_title": vp.title,
            "release_date": vp.release_date,
            "feed_id": vp.feed_id,
            "feed_title": vp.feed_title,
            "speaker_label": vp.label,
            "talk_seconds": json_f64(seconds),
            "match_score": vp.match_score.map(|s| json_f64(round3(s))),
            "match_status": vp.match_status,
            "source": vp.source,
            "model": vp.model,
            "space": vp.space,
        });
        by_identity
            .entry(identity_id)
            .or_default()
            .push(Appearance {
                feed_id: vp.feed_id,
                talk_seconds: seconds,
                value,
            });
        let entry = feed_stats.entry(vp.feed_id).or_insert_with(|| {
            feed_order.push(vp.feed_id);
            (vp.feed_title.clone(), HashSet::new(), 0)
        });
        entry.1.insert(identity_id);
        entry.2 += 1;
    }

    let mut identities_payload = Vec::new();
    for (id, name, created_at) in &identities {
        if identity_filter.is_some_and(|f| f != *id) {
            continue;
        }
        let apps = by_identity.remove(id).unwrap_or_default();
        if feed_filter.is_some() && apps.is_empty() {
            continue;
        }
        let feed_count = apps.iter().map(|a| a.feed_id).collect::<HashSet<_>>().len();
        let total = apps.iter().fold(0.0, |acc, a| acc + a.talk_seconds);
        identities_payload.push(json!({
            "id": id,
            "name": name,
            "created_at": created_at,
            "appearance_count": apps.len(),
            "feed_count": feed_count,
            "total_talk_seconds": json_f64(round1(total)),
            "appearances": apps.into_iter().map(|a| a.value).collect::<Vec<_>>(),
        }));
    }

    // Stable sort over first-seen order, like Python's `sorted(..., key=title.lower())`.
    feed_order.sort_by_key(|id| feed_stats[id].0.to_lowercase());
    let feeds_payload: Vec<Value> = feed_order
        .iter()
        .map(|id| {
            let (title, voices, count) = &feed_stats[id];
            json!({
                "id": id,
                "title": title,
                "voice_count": voices.len(),
                "appearance_count": count,
            })
        })
        .collect();

    let mut summary = Map::new();
    summary.insert("identity_count".into(), json!(identities.len()));
    summary.insert("review_count".into(), json!(status_count(&conn, "review")?));
    summary.insert("held_count".into(), json!(status_count(&conn, "held")?));
    summary.insert(
        "unknown_group_count".into(),
        json!(unknown_group_count(&conn, threshold, centroid_floor)?),
    );
    summary.insert(
        "unknown_voiceprint_count".into(),
        json!(unknown_voiceprint_count(&conn)?),
    );
    Ok(json!({
        "identities": identities_payload,
        "feeds": feeds_payload,
        "summary": Value::Object(summary),
        "engine": "rust",
    }))
}
