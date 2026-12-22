//! Read-only voiceprint matcher. Persistence remains in the writer service.
use anyhow::{Context, Result};
use clap::Args;
use rusqlite::{types::ValueRef, Connection, OpenFlags};
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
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
    #[arg(long, default_value_t = 0.85)]
    same_post_duplicate_threshold: f64,
}

#[derive(Args)]
pub struct GroupArgs {
    #[arg(long)]
    db: PathBuf,
    #[arg(long, default_value_t = 0.80)]
    threshold: f64,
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
                v.match_score, v.match_status, i.name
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
        })
    })?;
    rows.collect::<rusqlite::Result<Vec<_>>>()
        .map_err(Into::into)
}

fn cosine(a: &[f64], b: &[f64]) -> f64 {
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
        let identities: HashSet<i64> = local.iter().filter_map(|d| d.identity_id).collect();
        for identity in identities {
            // (verified, stored, score). Stored claims (verified, or an earlier
            // auto match outside this update) are never demoted here, so they
            // outrank new candidates regardless of score.
            let mut per_label: BTreeMap<&str, (bool, bool, f64)> = BTreeMap::new();
            for (label, verified, score) in claims.get(&(post_id, identity)).into_iter().flatten() {
                let claim = per_label.entry(label).or_insert((*verified, true, *score));
                if *verified || (!claim.0 && *score > claim.2) {
                    *claim = (*verified, true, *score);
                }
            }
            for (candidate, decision) in candidates.iter().zip(&local) {
                if decision.identity_id == Some(identity) {
                    let score = decision.match_score.unwrap_or(0.0);
                    let claim = per_label
                        .entry(&candidate.label)
                        .or_insert((false, false, score));
                    if !claim.0 && score > claim.2 {
                        claim.2 = score;
                    }
                }
            }
            if per_label.len() <= 1 {
                continue;
            }
            let (winner, (verified, _, score)) = per_label
                .iter()
                .min_by(|a, b| {
                    (!a.1 .0)
                        .cmp(&(!b.1 .0))
                        .then((!a.1 .1).cmp(&(!b.1 .1)))
                        .then(b.1 .2.total_cmp(&a.1 .2))
                        .then(a.0.cmp(b.0))
                })
                .unwrap();
            let winner_allows_dup = *verified || *score >= args.same_post_duplicate_threshold;
            for (candidate, decision) in candidates.iter().zip(&mut local) {
                if decision.identity_id == Some(identity)
                    && candidate.label != *winner
                    && !(winner_allows_dup
                        && decision
                            .match_score
                            .is_some_and(|s| s >= args.same_post_duplicate_threshold))
                {
                    decision.identity_id = None;
                    decision.match_status = "unknown";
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
            value["identity_name"] = json!(decision.identity_id.and_then(|id| names.get(&id)));
            value
        })
        .collect();
    Ok(json!({"decisions": decisions, "counts": counts, "engine": "rust"}))
}

fn decode_embedding(dim: i64, raw: &[u8]) -> Vec<f64> {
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

/// Groups unknown voiceprints into connected components at cosine >= threshold,
/// comparing only within the same (space, dim). Mirrors
/// `voiceprints.group_unknown_voiceprints` over the rows the Voices routes load.
pub fn run_group(args: GroupArgs) -> Result<Value> {
    let conn = Connection::open_with_flags(&args.db, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .with_context(|| format!("open voiceprint database {}", args.db.display()))?;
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
    Ok(json!({"groups": group_nodes(&nodes, args.threshold), "engine": "rust"}))
}

fn group_nodes(nodes: &[(i64, i64, String, usize, Vec<f64>)], threshold: f64) -> Vec<UnknownGroup> {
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
    let mut by_space: BTreeMap<(&str, usize), Vec<usize>> = BTreeMap::new();
    for (idx, node) in nodes.iter().enumerate() {
        by_space
            .entry((node.2.as_str(), node.3))
            .or_default()
            .push(idx);
    }
    for indices in by_space.values() {
        for (pos, &a) in indices.iter().enumerate() {
            for &b in &indices[pos + 1..] {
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
                    let (ra, rb) = (find(&mut parent, a), find(&mut parent, b));
                    if ra != rb {
                        parent[ra.max(rb)] = ra.min(rb);
                    }
                }
            }
        }
    }
    let mut components: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
    for idx in 0..nodes.len() {
        let root = find(&mut parent, idx);
        components.entry(root).or_default().push(idx);
    }
    let mut groups: Vec<UnknownGroup> = components
        .into_values()
        .map(|members| {
            let voiceprint_ids: Vec<i64> = members.iter().map(|&i| nodes[i].0).collect();
            let post_ids: Vec<i64> = members
                .iter()
                .map(|&i| nodes[i].1)
                .collect::<std::collections::BTreeSet<_>>()
                .into_iter()
                .collect();
            UnknownGroup {
                group_number: voiceprint_ids[0],
                space: nodes[members[0]].2.clone(),
                voiceprint_ids,
                post_ids,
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
    fn group_nodes_links_similar_voices_within_one_space() {
        let nodes = vec![
            (2, 2, "s".to_string(), 2, vec![0.99, 0.05]),
            (3, 3, "other".to_string(), 2, vec![1.0, 0.0]),
            (5, 1, "s".to_string(), 2, vec![1.0, 0.0]),
            (7, 3, "s".to_string(), 2, vec![0.0, 1.0]),
        ];
        let summary: Vec<(i64, Vec<i64>, Vec<i64>)> = group_nodes(&nodes, 0.8)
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
