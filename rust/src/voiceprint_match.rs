//! Read-only voiceprint matcher. Persistence remains in the writer service.
use anyhow::{Context, Result};
use clap::Args;
use rusqlite::{types::ValueRef, Connection, OpenFlags};
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::path::PathBuf;

#[derive(Args)]
pub struct MatchArgs {
    #[arg(long)]
    db: PathBuf,
    #[arg(long)]
    post_id: Option<i64>,
    #[arg(long, default_value_t = false)]
    rematch_all: bool,
    #[arg(long, default_value_t = false)]
    only_unassigned: bool,
    #[arg(long, default_value_t = 0.80)]
    auto_threshold: f64,
    #[arg(long, default_value_t = 0.60)]
    review_threshold: f64,
    #[arg(long, default_value_t = 0.10)]
    min_margin: f64,
}

#[derive(Args)]
pub struct GroupArgs {
    #[arg(long)]
    db: PathBuf,
    #[arg(long, default_value_t = 0.80)]
    threshold: f64,
    #[arg(long, default_value_t = 0.75)]
    centroid_floor: f64,
}

#[derive(Serialize)]
struct UnknownGroup {
    group_number: i64,
    space: String,
    voiceprint_ids: Vec<i64>,
    post_ids: Vec<i64>,
}

#[derive(Clone)]
struct Voiceprint {
    id: i64,
    post_id: i64,
    label: String,
    space: String,
    dim: usize,
    vec: Vec<f64>,
    identity_id: Option<i64>,
    identity_name: Option<String>,
    score: Option<f64>,
    status: Option<String>,
    /// As stored; the writer compares it as text.
    created_at: String,
}

#[derive(Clone, Serialize)]
struct Decision {
    id: i64,
    identity_id: Option<i64>,
    match_score: Option<f64>,
    match_status: &'static str,
}

type ExistingClaims = HashMap<(i64, i64), Vec<(String, bool, f64)>>;

fn integer_like(value: ValueRef<'_>) -> Option<i64> {
    match value {
        ValueRef::Integer(v) => Some(v),
        ValueRef::Real(v) if v.is_finite() && v.fract() == 0.0 => Some(v as i64),
        _ => None,
    }
}

fn read_rows(conn: &Connection) -> Result<Vec<Voiceprint>> {
    let mut stmt = conn.prepare(
        "SELECT v.id, v.post_id, v.speaker_label, v.space, v.dim, v.embedding, v.identity_id,
                v.match_score, v.match_status, i.name, CAST(v.created_at AS TEXT)
         FROM speaker_voiceprint v LEFT JOIN speaker_identity i ON i.id = v.identity_id
         ORDER BY v.post_id, v.id",
    )?;
    let rows = stmt.query_map([], |r| {
        let dim = integer_like(r.get_ref(4)?).unwrap_or(0);
        let raw: Vec<u8> = r.get(5)?;
        let vec = if dim > 0 && raw.len() == (dim as usize) * 4 {
            raw.as_chunks::<4>()
                .0
                .iter()
                .map(|bytes| f32::from_le_bytes(*bytes) as f64)
                .collect()
        } else {
            Vec::new()
        };
        let score = match r.get_ref(7)? {
            ValueRef::Real(v) => Some(v),
            ValueRef::Integer(v) => Some(v as f64),
            _ => None,
        };
        Ok(Voiceprint {
            id: integer_like(r.get_ref(0)?).unwrap_or(0),
            post_id: integer_like(r.get_ref(1)?).unwrap_or(0),
            label: r.get(2)?,
            space: r.get(3)?,
            dim: dim.max(0) as usize,
            vec,
            identity_id: match r.get_ref(6)? {
                ValueRef::Null => None,
                value => integer_like(value),
            },
            identity_name: r.get(9)?,
            score,
            status: r.get(8)?,
            created_at: r.get(10)?,
        })
    })?;
    rows.collect::<rusqlite::Result<Vec<_>>>()
        .map_err(Into::into)
}

pub(crate) fn cosine(a: &[f64], b: &[f64]) -> f64 {
    let mut dot = 0.0;
    let mut na = 0.0;
    let mut nb = 0.0;
    for (&x, &y) in a.iter().zip(b) {
        dot += x * y;
        na += x * x;
        nb += y * y;
    }
    let denom = na.sqrt() * nb.sqrt();
    if denom <= 0.0 || !denom.is_finite() {
        -1.0
    } else {
        (dot / denom).clamp(-1.0, 1.0)
    }
}

fn score_identity(query: &[f64], vectors: &[&[f64]]) -> f64 {
    let mut centroid = vec![0.0; query.len()];
    let mut individual = Vec::with_capacity(vectors.len());
    for vector in vectors {
        individual.push(cosine(query, vector));
        for (sum, value) in centroid.iter_mut().zip(*vector) {
            *sum += value;
        }
    }
    let centroid_score = if centroid.iter().map(|x| x * x).sum::<f64>() > 0.0 {
        cosine(query, &centroid)
    } else {
        -1.0
    };
    individual.sort_by(|a, b| b.total_cmp(a));
    let top = individual.len().min(3);
    centroid_score.max(individual[..top].iter().sum::<f64>() / top as f64)
}

fn decide(
    candidate: &Voiceprint,
    gallery: &[Voiceprint],
    rejected: &HashMap<i64, HashSet<i64>>,
    args: &MatchArgs,
) -> Decision {
    let mut by_identity: BTreeMap<i64, Vec<&[f64]>> = BTreeMap::new();
    for item in gallery {
        let Some(identity_id) = item.identity_id else {
            continue;
        };
        if item.id == candidate.id
            || item.space != candidate.space
            || item.dim != candidate.dim
            || rejected
                .get(&candidate.id)
                .is_some_and(|set| set.contains(&identity_id))
        {
            continue;
        }
        by_identity.entry(identity_id).or_default().push(&item.vec);
    }
    let mut scored: Vec<(i64, f64)> = by_identity
        .iter()
        .map(|(&id, vecs)| (id, score_identity(&candidate.vec, vecs)))
        .collect();
    scored.sort_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
    let Some(&(best_id, best_score)) = scored.first() else {
        return Decision {
            id: candidate.id,
            identity_id: None,
            match_score: None,
            match_status: "unknown",
        };
    };
    let second = scored.get(1).map(|pair| pair.1);
    let status = if best_score >= args.auto_threshold
        && second.is_none_or(|score| best_score - score >= args.min_margin)
    {
        "auto"
    } else if best_score >= args.review_threshold {
        "review"
    } else {
        "unknown"
    };
    Decision {
        id: candidate.id,
        identity_id: (status != "unknown").then_some(best_id),
        match_score: Some(best_score),
        match_status: status,
    }
}

pub fn run(args: MatchArgs) -> Result<Value> {
    let conn = Connection::open_with_flags(&args.db, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .with_context(|| format!("open voiceprint database {}", args.db.display()))?;
    let rows = read_rows(&conn)?;
    let mut rejected: HashMap<i64, HashSet<i64>> = HashMap::new();
    let mut stmt =
        conn.prepare("SELECT voiceprint_id, identity_id FROM speaker_voiceprint_rejection")?;
    for pair in stmt.query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?)))? {
        let (vp, identity) = pair?;
        rejected.entry(vp).or_default().insert(identity);
    }
    let target: HashSet<i64> = rows
        .iter()
        .filter(|row| {
            if args.post_id.is_some_and(|post| row.post_id != post) {
                return false;
            }
            if row.status.as_deref() == Some("held") {
                return false;
            }
            if args.rematch_all {
                row.status.as_deref() != Some("verified")
            } else if args.only_unassigned && args.post_id.is_none() {
                row.identity_id.is_none()
            } else {
                !matches!(row.status.as_deref(), Some("verified" | "auto"))
            }
        })
        .map(|row| row.id)
        .collect();
    let seed_auto = !args.rematch_all || args.post_id.is_some();
    let preserved_reviews: HashSet<i64> = if args.post_id.is_none() && !args.rematch_all {
        rows.iter()
            .filter(|row| row.status.as_deref() == Some("review") && row.identity_id.is_some())
            .map(|row| row.id)
            .collect()
    } else {
        HashSet::new()
    };
    let mut gallery = Vec::new();
    let mut by_post: BTreeMap<i64, Vec<Voiceprint>> = BTreeMap::new();
    let mut claims: ExistingClaims = HashMap::new();
    for row in &rows {
        if row.vec.is_empty() {
            continue;
        }
        if target.contains(&row.id) {
            if row.status.as_deref() != Some("verified") {
                by_post.entry(row.post_id).or_default().push(row.clone());
            }
        } else if let Some(identity) = row.identity_id {
            let verified = row.status.as_deref() == Some("verified");
            let auto = row.status.as_deref() == Some("auto");
            if verified || (seed_auto && auto) {
                gallery.push(row.clone());
                claims.entry((row.post_id, identity)).or_default().push((
                    row.label.clone(),
                    verified,
                    if verified {
                        1.0
                    } else {
                        row.score.unwrap_or(0.0)
                    },
                ));
            }
        }
    }
    let mut decisions = Vec::new();
    for (post_id, candidates) in by_post {
        let mut local: Vec<Decision> = candidates
            .iter()
            .map(|c| decide(c, &gallery, &rejected, &args))
            .collect();
        let identities: HashSet<i64> = local
            .iter()
            .filter(|d| d.match_status == "auto")
            .filter_map(|d| d.identity_id)
            .collect();
        for identity in identities {
            let holders = claims
                .get(&(post_id, identity))
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            // A verified or stored auto label of another speaker keeps the
            // identity; otherwise the label of the best-scoring candidate (lower id
            // on ties) does, on every auto row it has.
            let winning_label = candidates
                .iter()
                .zip(&local)
                .filter(|(c, d)| {
                    d.match_status == "auto"
                        && d.identity_id == Some(identity)
                        && !holders.iter().any(|(label, _, _)| *label != c.label)
                })
                .min_by(|a, b| {
                    b.1.match_score
                        .unwrap_or(0.0)
                        .total_cmp(&a.1.match_score.unwrap_or(0.0))
                        .then(a.0.id.cmp(&b.0.id))
                })
                .map(|(c, _)| c.label.as_str());
            for (candidate, decision) in candidates.iter().zip(&mut local) {
                if decision.match_status == "auto"
                    && decision.identity_id == Some(identity)
                    && Some(candidate.label.as_str()) != winning_label
                {
                    decision.match_status = "review";
                }
            }
        }
        for (candidate, decision) in candidates.iter().zip(local) {
            if decision.match_status == "auto" {
                let mut seed = candidate.clone();
                seed.identity_id = decision.identity_id;
                gallery.push(seed);
            }
            if preserved_reviews.contains(&decision.id) && decision.match_status != "auto" {
                continue;
            }
            decisions.push(decision);
        }
    }
    let mut counts = json!({"matched": decisions.len(), "auto": 0, "review": 0, "unknown": 0});
    for decision in &decisions {
        counts[decision.match_status] = json!(counts[decision.match_status].as_u64().unwrap() + 1);
    }
    // The writer skips a decision whose ids no longer name these rows.
    let by_id: HashMap<i64, &Voiceprint> = rows.iter().map(|row| (row.id, row)).collect();
    let names: HashMap<i64, &str> = rows
        .iter()
        .filter_map(|row| Some((row.identity_id?, row.identity_name.as_deref()?)))
        .collect();
    let decisions: Vec<Value> = decisions
        .iter()
        .map(|decision| {
            let row = by_id[&decision.id];
            let mut value = json!(decision);
            value["post_id"] = json!(row.post_id);
            value["speaker_label"] = json!(row.label);
            value["created_at"] = json!(row.created_at);
            value["identity_name"] = json!(decision.identity_id.and_then(|id| names.get(&id)));
            value
        })
        .collect();
    Ok(json!({"decisions": decisions, "counts": counts, "engine": "rust"}))
}

pub(crate) fn decode_embedding(dim: i64, raw: &[u8]) -> Vec<f64> {
    if dim > 0 && raw.len() == (dim as usize) * 4 {
        raw.as_chunks::<4>()
            .0
            .iter()
            .map(|bytes| f32::from_le_bytes(*bytes) as f64)
            .collect()
    } else {
        Vec::new()
    }
}

/// Groups unknown voiceprints strongest pair first, refusing merges that join two
/// labels of one post or whose centroids fall below the floor, comparing only
/// within the same (space, dim). Mirrors
/// `voiceprints.group_unknown_voiceprints` over the rows the Voices routes load.
pub fn run_group(args: GroupArgs) -> Result<Value> {
    let conn = Connection::open_with_flags(&args.db, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .with_context(|| format!("open voiceprint database {}", args.db.display()))?;
    Ok(json!({
        "groups": unknown_groups(&conn, args.threshold, args.centroid_floor)?,
        "engine": "rust",
    }))
}

/// Number of unknown groups the Voices routes would show.
pub(crate) fn unknown_group_count(
    conn: &Connection,
    threshold: f64,
    centroid_floor: f64,
) -> Result<usize> {
    Ok(unknown_groups(conn, threshold, centroid_floor)?.len())
}

fn unknown_groups(
    conn: &Connection,
    threshold: f64,
    centroid_floor: f64,
) -> Result<Vec<UnknownGroup>> {
    let mut stmt = conn.prepare(
        "SELECT sv.id, sv.post_id, sv.space, sv.dim, sv.embedding
         FROM speaker_voiceprint sv
         JOIN post ON post.id = sv.post_id
         JOIN feed ON feed.id = post.feed_id
         WHERE sv.match_status IS NULL OR sv.match_status = 'unknown'
         ORDER BY sv.id",
    )?;
    let mut nodes: Vec<(i64, i64, String, usize, Vec<f64>)> = Vec::new();
    for row in stmt.query_map([], |r| {
        let dim = integer_like(r.get_ref(3)?).unwrap_or(0);
        let raw: Vec<u8> = r.get(4)?;
        Ok((
            integer_like(r.get_ref(0)?).unwrap_or(0),
            integer_like(r.get_ref(1)?).unwrap_or(0),
            r.get::<_, String>(2)?,
            dim.max(0) as usize,
            decode_embedding(dim, &raw),
        ))
    })? {
        let node = row?;
        if !node.4.is_empty() {
            nodes.push(node);
        }
    }
    Ok(group_nodes(&nodes, threshold, centroid_floor))
}

/// Slack covering f32 rounding in the screening dot product.
const SCREEN_MARGIN: f64 = 1e-3;
const PARALLEL_MIN_NODES: usize = 200;

fn approx_dot(a: &[f32], b: &[f32]) -> f64 {
    const LANES: usize = 8;
    let mut acc = [0.0f32; LANES];
    let ((ca, ta), (cb, tb)) = (a.as_chunks::<LANES>(), b.as_chunks::<LANES>());
    let tail: f32 = ta.iter().zip(tb).map(|(x, y)| x * y).sum();
    for (x, y) in ca.iter().zip(cb) {
        for lane in 0..LANES {
            acc[lane] += x[lane] * y[lane];
        }
    }
    f64::from(acc.iter().sum::<f32>() + tail)
}

fn group_nodes(
    nodes: &[(i64, i64, String, usize, Vec<f64>)],
    threshold: f64,
    centroid_floor: f64,
) -> Vec<UnknownGroup> {
    fn find(parent: &mut [usize], mut idx: usize) -> usize {
        while parent[idx] != idx {
            parent[idx] = parent[parent[idx]];
            idx = parent[idx];
        }
        idx
    }
    let mut parent: Vec<usize> = (0..nodes.len()).collect();
    // Norms are summed in the same order as `cosine`, so scores match it exactly.
    let norms: Vec<f64> = nodes
        .iter()
        .map(|node| {
            node.4
                .iter()
                .map(|x| x * x)
                .fold(0.0, |acc, v| acc + v)
                .sqrt()
        })
        .collect();
    let units: Vec<Vec<f64>> = nodes
        .iter()
        .zip(&norms)
        .map(|(node, &norm)| {
            if norm <= 0.0 || !norm.is_finite() {
                vec![0.0; node.4.len()]
            } else {
                node.4.iter().map(|x| x / norm).collect()
            }
        })
        .collect();
    let approx: Vec<Vec<f32>> = units
        .iter()
        .map(|unit| unit.iter().map(|&x| x as f32).collect())
        .collect();
    let mut members: Vec<Vec<usize>> = (0..nodes.len()).map(|i| vec![i]).collect();
    let mut posts: Vec<BTreeSet<i64>> = nodes.iter().map(|n| BTreeSet::from([n.1])).collect();
    let mut sums: Vec<Vec<f64>> = units.clone();
    // Visit order is ascending id so index order is voiceprint id order.
    let mut order: Vec<usize> = (0..nodes.len()).collect();
    order.sort_by_key(|&i| nodes[i].0);
    let mut by_space: BTreeMap<(&str, usize), Vec<usize>> = BTreeMap::new();
    for &idx in &order {
        by_space
            .entry((nodes[idx].2.as_str(), nodes[idx].3))
            .or_default()
            .push(idx);
    }
    for indices in by_space.values() {
        let scan = |range: std::ops::Range<usize>| {
            let mut found: Vec<(f64, usize, usize)> = Vec::new();
            for pos in range {
                let a = indices[pos];
                for &b in &indices[pos + 1..] {
                    // Vectorised f32 screen; only pairs near the threshold pay for
                    // the exact f64 score below, so the result is unchanged.
                    if approx_dot(&approx[a], &approx[b]) < threshold - SCREEN_MARGIN {
                        continue;
                    }
                    let dot = nodes[a]
                        .4
                        .iter()
                        .zip(&nodes[b].4)
                        .fold(0.0, |acc, (x, y)| acc + x * y);
                    let denom = norms[a] * norms[b];
                    let score = if denom <= 0.0 || !denom.is_finite() {
                        -1.0
                    } else {
                        (dot / denom).clamp(-1.0, 1.0)
                    };
                    if score >= threshold {
                        found.push((score, a, b));
                    }
                }
            }
            found
        };
        let workers = std::thread::available_parallelism()
            .map_or(1, |n| n.get())
            .min(8);
        let mut pairs: Vec<(f64, usize, usize)> =
            if indices.len() < PARALLEL_MIN_NODES || workers < 2 {
                scan(0..indices.len())
            } else {
                // Interleaved chunks balance the triangular workload.
                let chunk = indices.len().div_ceil(workers * 4);
                let ranges: Vec<_> = (0..indices.len())
                    .step_by(chunk)
                    .map(|start| start..(start + chunk).min(indices.len()))
                    .collect();
                let next = std::sync::atomic::AtomicUsize::new(0);
                std::thread::scope(|scope| {
                    let handles: Vec<_> = (0..workers)
                        .map(|_| {
                            scope.spawn(|| {
                                let mut out = Vec::new();
                                loop {
                                    let i = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                                    let Some(range) = ranges.get(i) else { break };
                                    out.extend(scan(range.clone()));
                                }
                                out
                            })
                        })
                        .collect();
                    handles
                        .into_iter()
                        .flat_map(|h| h.join().unwrap_or_default())
                        .collect()
                })
            };
        pairs.sort_by(|x, y| {
            y.0.total_cmp(&x.0)
                .then(nodes[x.1].0.cmp(&nodes[y.1].0))
                .then(nodes[x.2].0.cmp(&nodes[y.2].0))
        });
        for (_, a, b) in pairs {
            let (ra, rb) = (find(&mut parent, a), find(&mut parent, b));
            if ra == rb || !posts[ra].is_disjoint(&posts[rb]) {
                continue;
            }
            if cosine(&sums[ra], &sums[rb]) < centroid_floor {
                continue;
            }
            let (keep, drop) = (ra.min(rb), ra.max(rb));
            parent[drop] = keep;
            let moved = std::mem::take(&mut members[drop]);
            members[keep].extend(moved);
            members[keep].sort_by_key(|&i| nodes[i].0);
            let moved_posts = std::mem::take(&mut posts[drop]);
            posts[keep].extend(moved_posts);
            let mut total = vec![0.0; units[keep].len()];
            for &member in &members[keep] {
                for (sum, value) in total.iter_mut().zip(&units[member]) {
                    *sum += value;
                }
            }
            sums[keep] = total;
        }
    }
    let mut groups: Vec<UnknownGroup> = (0..nodes.len())
        .filter(|&root| find(&mut parent, root) == root)
        .map(|root| {
            let voiceprint_ids: Vec<i64> = members[root].iter().map(|&i| nodes[i].0).collect();
            UnknownGroup {
                group_number: voiceprint_ids[0],
                space: nodes[members[root][0]].2.clone(),
                voiceprint_ids,
                post_ids: posts[root].iter().copied().collect(),
            }
        })
        .collect();
    groups.sort_by(|a, b| {
        b.post_ids
            .len()
            .cmp(&a.post_ids.len())
            .then(b.voiceprint_ids.len().cmp(&a.voiceprint_ids.len()))
            .then(a.group_number.cmp(&b.group_number))
    });
    groups
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_auto_row_of_the_winning_label_stays_auto() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("podly.sqlite");
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE TABLE speaker_voiceprint (
                id INTEGER PRIMARY KEY, post_id INTEGER, speaker_label TEXT, space TEXT,
                dim INTEGER, embedding BLOB, identity_id INTEGER, match_score REAL,
                match_status TEXT, created_at TEXT
             );
             CREATE TABLE speaker_identity (id INTEGER PRIMARY KEY, name TEXT);
             CREATE TABLE speaker_voiceprint_rejection (
                voiceprint_id INTEGER, identity_id INTEGER
             );",
        )
        .unwrap();
        // Row 1 is the verified gallery; label A has two model rows in post 2.
        for (id, post, label, cos, identity, status) in [
            (1, 1, "H", 1.0_f32, Some(10), Some("verified")),
            (2, 2, "A", 0.95, None, None),
            (3, 2, "A", 0.90, None, None),
            (4, 2, "B", 0.92, None, None),
        ] {
            let blob: Vec<u8> = [cos, (1.0 - cos * cos).sqrt()]
                .iter()
                .flat_map(|v| v.to_le_bytes())
                .collect();
            conn.execute(
                "INSERT INTO speaker_voiceprint VALUES (?1, ?2, ?3, 's', 2, ?4, ?5, NULL, ?6, 'now')",
                rusqlite::params![id, post, label, blob, identity, status],
            )
            .unwrap();
        }
        drop(conn);

        let result = run(MatchArgs {
            db,
            post_id: None,
            rematch_all: false,
            only_unassigned: false,
            auto_threshold: 0.80,
            review_threshold: 0.60,
            min_margin: 0.10,
        })
        .unwrap();
        let statuses: Vec<(i64, &str)> = result["decisions"]
            .as_array()
            .unwrap()
            .iter()
            .map(|d| {
                (
                    d["id"].as_i64().unwrap(),
                    d["match_status"].as_str().unwrap(),
                )
            })
            .collect();
        assert_eq!(statuses, vec![(2, "auto"), (3, "auto"), (4, "review")]);
    }

    #[test]
    fn group_nodes_links_similar_voices_within_one_space() {
        let nodes = vec![
            (2, 2, "s".to_string(), 2, vec![0.99, 0.05]),
            (3, 3, "other".to_string(), 2, vec![1.0, 0.0]),
            (5, 1, "s".to_string(), 2, vec![1.0, 0.0]),
            (7, 3, "s".to_string(), 2, vec![0.0, 1.0]),
        ];
        let summary: Vec<(i64, Vec<i64>, Vec<i64>)> = group_nodes(&nodes, 0.8, 0.75)
            .into_iter()
            .map(|g| (g.group_number, g.voiceprint_ids, g.post_ids))
            .collect();
        assert_eq!(
            summary,
            vec![
                (2, vec![2, 5], vec![1, 2]),
                (3, vec![3], vec![3]),
                (7, vec![7], vec![3])
            ]
        );
    }
}
