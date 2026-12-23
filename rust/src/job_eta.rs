//! Read-only counterpart to app.job_eta for the short-lived jobs renderer.
use chrono::{DateTime, Duration, NaiveDateTime, Utc};
use rusqlite::{types::ValueRef, Connection};
use serde_json::{json, Value};
use std::collections::HashMap;

const DEFAULT_LLM: &[f64] = &[15.0, 90.0, 45.0, 30.0, 15.0];
const DEFAULT_CHAPTER: &[f64] = &[15.0, 3.0, 2.0, 20.0];
const DEFAULT_INSERT: &[f64] = &[15.0, 10.0, 30.0, 20.0];

type Rates = HashMap<String, HashMap<i64, f64>>;

#[derive(Clone)]
struct Job {
    id: String,
    status: String,
    step: i64,
    total_steps: i64,
    history: Value,
    created: Option<NaiveDateTime>,
    started: Option<NaiveDateTime>,
    duration: Option<f64>,
    strategy: String,
}

fn parse_time(raw: &str) -> Option<NaiveDateTime> {
    let normalized = raw.replace(' ', "T");
    DateTime::parse_from_rfc3339(&normalized)
        .map(|dt| dt.with_timezone(&Utc).naive_utc())
        .ok()
        .or_else(|| NaiveDateTime::parse_from_str(&normalized, "%Y-%m-%dT%H:%M:%S%.f").ok())
}
fn value_time(value: &Value) -> Option<NaiveDateTime> {
    value.as_str().and_then(parse_time)
}
fn history(value: &Value) -> &[Value] {
    value.as_array().map(Vec::as_slice).unwrap_or(&[])
}
fn step_name(entry: &Value) -> String {
    entry["step_name"]
        .as_str()
        .unwrap_or("")
        .trim()
        .to_lowercase()
}
fn pipeline(strategy: &str, entries: &Value) -> &'static str {
    for entry in history(entries) {
        let name = step_name(entry);
        if [
            "resolving chapters",
            "chapters resolved",
            "writing chapters",
            "chapter generation",
        ]
        .iter()
        .any(|hint| name.contains(hint))
        {
            return "chapter_insert";
        }
        if ["reading chapters", "chapters filtered"]
            .iter()
            .any(|hint| name.contains(hint))
        {
            return "chapter";
        }
        if [
            "transcribing audio",
            "identifying ads",
            "generating chapters",
        ]
        .iter()
        .any(|hint| name.contains(hint))
        {
            return "llm";
        }
    }
    match strategy {
        "chapter" => "chapter",
        "chapter_insert" => "chapter_insert",
        _ => "llm",
    }
}
fn defaults(pipe: &str) -> &'static [f64] {
    match pipe {
        "chapter" => DEFAULT_CHAPTER,
        "chapter_insert" => DEFAULT_INSERT,
        _ => DEFAULT_LLM,
    }
}
fn duration_ref(value: ValueRef<'_>) -> Option<f64> {
    match value {
        ValueRef::Integer(v) => Some(v as f64),
        ValueRef::Real(v) => Some(v),
        _ => None,
    }
}
fn post_meta(
    conn: &Connection,
    guid: &str,
    feed_title: Option<&str>,
) -> rusqlite::Result<(Option<f64>, String)> {
    let mut stmt = conn.prepare(
        "SELECT post.original_duration_seconds, post.duration, feed.ad_detection_strategy, feed.title \
         FROM post LEFT JOIN feed ON post.feed_id = feed.id WHERE post.guid = ?1 \
         ORDER BY post.whitelisted DESC, post.id ASC")?;
    let candidates = stmt
        .query_map([guid], |row| {
            let orig = duration_ref(row.get_ref(0)?).filter(|v| *v > 0.0);
            let dur = duration_ref(row.get_ref(1)?).filter(|v| *v > 0.0);
            Ok((
                orig.or(dur),
                row.get::<_, Option<String>>(2)?
                    .unwrap_or_else(|| "llm".into()),
                row.get::<_, Option<String>>(3)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let selected = feed_title
        .and_then(|title| {
            candidates
                .iter()
                .find(|(_, _, name)| name.as_deref() == Some(title))
        })
        .or_else(|| candidates.first());
    Ok(selected
        .map(|(dur, strategy, _)| (*dur, strategy.clone()))
        .unwrap_or((None, "llm".into())))
}
fn stage_durations(entries: &Value, done: Option<NaiveDateTime>) -> HashMap<i64, (f64, String)> {
    let mut out = HashMap::new();
    let values = history(entries);
    for (idx, entry) in values.iter().enumerate() {
        let Some(step) = entry["step"].as_i64().filter(|step| *step >= 1) else {
            continue;
        };
        let name = step_name(entry);
        let Some(start) = value_time(&entry["started_at"]) else {
            continue;
        };
        let end = if idx + 1 < values.len() {
            value_time(&values[idx + 1]["started_at"])
        } else if name.starts_with("processing complete") {
            None
        } else {
            done
        };
        if let Some(seconds) = end
            .and_then(|end| {
                (end - start)
                    .num_microseconds()
                    .map(|us| us as f64 / 1_000_000.0)
            })
            .filter(|sec| *sec > 0.0)
        {
            let prev = out
                .get(&step)
                .map(|(sec, _): &(f64, String)| *sec)
                .unwrap_or(0.0);
            out.insert(step, (prev + seconds, name));
        }
    }
    out
}
fn stage_rates(conn: &Connection) -> rusqlite::Result<Rates> {
    let mut stmt = conn.prepare(
        "SELECT post_guid, stage_history, completed_at FROM processing_job \
         WHERE status = 'completed' AND completed_at IS NOT NULL AND stage_history IS NOT NULL \
         ORDER BY completed_at DESC LIMIT 250",
    )?;
    let samples = stmt
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut buckets: HashMap<String, HashMap<i64, Vec<f64>>> = HashMap::new();
    for (guid, raw, done) in samples {
        let entries = serde_json::from_str::<Value>(&raw).unwrap_or(Value::Null);
        let (duration, strategy) = post_meta(conn, &guid, None)?;
        let Some(audio_min) = duration.filter(|d| *d > 0.0).map(|d| d / 60.0) else {
            continue;
        };
        let pipe = pipeline(&strategy, &entries);
        for (step, (seconds, name)) in stage_durations(&entries, parse_time(&done)) {
            if seconds < 0.5 {
                continue;
            }
            let rate = seconds / audio_min;
            if ((pipe == "llm" && step == 2) || name.contains("transcrib"))
                && (seconds < 2.0 || rate < 0.15)
            {
                continue;
            }
            let values = buckets
                .entry(pipe.into())
                .or_default()
                .entry(step)
                .or_default();
            if values.len() < 50 {
                values.push(rate);
            }
        }
    }
    Ok(buckets
        .into_iter()
        .map(|(pipe, stages)| {
            (
                pipe,
                stages
                    .into_iter()
                    .map(|(step, mut values)| {
                        values.sort_by(f64::total_cmp);
                        let mid = values.len() / 2;
                        let median = if values.len() % 2 == 1 {
                            values[mid]
                        } else {
                            (values[mid - 1] + values[mid]) / 2.0
                        };
                        (step, median)
                    })
                    .collect(),
            )
        })
        .collect())
}
fn round1(value: f64) -> f64 {
    (value * 10.0).round_ties_even() / 10.0
}
fn estimate(job: &Job, rates: &Rates, now: NaiveDateTime) -> (f64, f64, &'static str, bool) {
    let pipe = pipeline(&job.strategy, &job.history);
    let stage_rates = rates.get(pipe);
    let base = defaults(pipe);
    let llm_max = if pipe == "llm" {
        stage_rates
            .and_then(|s| s.keys().max().copied())
            .unwrap_or(0)
            .max(base.len() as i64)
    } else {
        0
    };
    let steps = job.total_steps.max(job.step).max(llm_max).max(1);
    let audio_min = job.duration.filter(|d| *d > 0.0).map(|d| d / 60.0);
    let mut estimates = Vec::new();
    let mut historical = Vec::new();
    for step in 1..=steps {
        let rate = audio_min
            .and_then(|_| stage_rates.and_then(|r| r.get(&step)))
            .copied();
        historical.push(rate.is_some());
        estimates.push(
            rate.map(|r| (r * audio_min.unwrap()).max(1.0))
                .unwrap_or_else(|| base.get((step - 1) as usize).copied().unwrap_or(20.0)),
        );
    }
    let total: f64 = estimates.iter().sum();
    if job.status != "running" {
        let hist: f64 = estimates
            .iter()
            .zip(&historical)
            .filter(|(_, ok)| **ok)
            .map(|(sec, _)| sec)
            .sum();
        return (
            round1(total),
            round1(total),
            if hist > total / 2.0 {
                "history"
            } else {
                "fallback"
            },
            false,
        );
    }
    let mut missing_start = false;
    let (start, current, future_start) = if job.step <= 0 {
        (job.started, total, steps + 1)
    } else {
        let stage_start = history(&job.history)
            .iter()
            .rev()
            .find(|entry| entry["step"].as_i64() == Some(job.step))
            .and_then(|entry| value_time(&entry["started_at"]));
        if stage_start.is_none() {
            missing_start = true;
        }
        (
            stage_start.or(if job.step == 1 { job.started } else { None }),
            estimates[(job.step - 1) as usize],
            job.step + 1,
        )
    };
    let elapsed = start
        .and_then(|t| {
            (now - t)
                .num_microseconds()
                .map(|us| (us as f64 / 1_000_000.0).max(0.0))
        })
        .unwrap_or(0.0);
    let raw = current - elapsed;
    let overrun = start.is_some() && raw < 0.0;
    let current_remaining = raw.max(5.0);
    let remaining = current_remaining
        + (future_start..=steps)
            .map(|s| estimates[(s - 1) as usize])
            .sum::<f64>();
    let hist_rem = if job.step <= 0 {
        estimates
            .iter()
            .zip(&historical)
            .filter(|(_, ok)| **ok)
            .map(|(sec, _)| sec)
            .sum::<f64>()
    } else {
        (if historical[(job.step - 1) as usize] {
            current_remaining
        } else {
            0.0
        }) + (future_start..=steps)
            .filter(|s| historical[(s - 1) as usize])
            .map(|s| estimates[(s - 1) as usize])
            .sum::<f64>()
    };
    (
        round1(total),
        round1(remaining),
        if !missing_start && hist_rem > remaining / 2.0 {
            "history"
        } else {
            "fallback"
        },
        overrun,
    )
}

pub(crate) fn enrich(
    conn: &Connection,
    jobs: &mut [Value],
    fixed_now: Option<&str>,
) -> anyhow::Result<()> {
    let now = fixed_now
        .and_then(parse_time)
        .unwrap_or_else(|| Utc::now().naive_utc());
    let mut stmt = conn.prepare("SELECT id, post_guid, status, current_step, total_steps, stage_history, created_at, started_at FROM processing_job WHERE status IN ('pending', 'running')")?;
    let rows = stmt
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, Option<i64>>(3)?,
                row.get::<_, Option<i64>>(4)?,
                row.get::<_, Option<String>>(5)?,
                row.get::<_, Option<String>>(6)?,
                row.get::<_, Option<String>>(7)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let feed_by_id: HashMap<String, String> = jobs
        .iter()
        .filter_map(|job| {
            Some((
                job["job_id"].as_str()?.into(),
                job["feed_title"].as_str()?.into(),
            ))
        })
        .collect();
    let mut active = Vec::new();
    for (id, guid, status, step, total_steps, raw, created, started) in rows {
        let (duration, strategy) = post_meta(conn, &guid, feed_by_id.get(&id).map(String::as_str))?;
        active.push(Job {
            id,
            status,
            step: step.unwrap_or(0),
            total_steps: total_steps.filter(|n| *n != 0).unwrap_or(4),
            history: raw
                .and_then(|raw| serde_json::from_str(&raw).ok())
                .unwrap_or(Value::Null),
            created: created.as_deref().and_then(parse_time),
            started: started.as_deref().and_then(parse_time),
            duration,
            strategy,
        });
    }
    let rates = stage_rates(conn)?;
    active.sort_by(|a, b| {
        if a.status == "running" && b.status != "running" {
            std::cmp::Ordering::Less
        } else if b.status == "running" && a.status != "running" {
            std::cmp::Ordering::Greater
        } else if a.status == "running" {
            std::cmp::Ordering::Equal
        } else {
            a.created.cmp(&b.created).then_with(|| a.id.cmp(&b.id))
        }
    });
    let mut results = HashMap::new();
    let mut offset: f64 = 0.0;
    for job in active {
        let (total, remaining, basis, overrun) = estimate(&job, &rates, now);
        let eta_offset = if job.status == "running" {
            offset = offset.max(remaining);
            remaining
        } else {
            offset += total;
            offset
        };
        let eta = now + Duration::seconds(eta_offset.round_ties_even() as i64);
        results.insert(
            job.id,
            json!({
                "estimated_total_seconds": total, "estimated_remaining_seconds": remaining,
                "eta_at": format!("{}Z", eta.format("%Y-%m-%dT%H:%M:%S")),
                "estimate_basis": basis, "is_overrun": overrun,
            }),
        );
    }
    for job in jobs {
        let estimate = job["job_id"].as_str().and_then(|id| results.get(id));
        if let Some(obj) = job.as_object_mut() {
            let fields = estimate.cloned().unwrap_or_else(|| {
                json!({
                    "estimated_total_seconds": null, "estimated_remaining_seconds": null,
                    "eta_at": null, "estimate_basis": null, "is_overrun": null,
                })
            });
            obj.extend(fields.as_object().unwrap().clone());
        }
    }
    Ok(())
}
