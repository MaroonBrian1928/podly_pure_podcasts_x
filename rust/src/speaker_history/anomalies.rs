use anyhow::{anyhow, Result};
use rusqlite::Connection;
use serde_json::Value;

pub(crate) fn run(_conn: &Connection, _request: &Value) -> Result<Value> {
    Err(anyhow!("not implemented"))
}
