//! Per-device counters for presence checks (issue #897).
//!
//! The agent asks the device owner for Touch ID or the device password through
//! [`crate::presence`]. How often that happens is the number to tune the presence window by, so
//! this module counts it: fresh prompts, requests served by a live grant, requests that waited on
//! another request's prompt, and the ways a prompt can fail. The counts and the timestamps of the
//! events that prompted or failed are kept in a small file next to the agent's socket, so an agent
//! restart does not hide how often it prompted. The file holds counts, times and the source of
//! each event (`unlock:<profile>` or `keychain`), never a secret.
//!
//! A reused grant is only counted, never written as its own record: those can arrive as fast as
//! requests do, and the file is rewritten on every recorded event. The counter for them is
//! flushed with the next recorded event, so a restart can lose the reuse count since then.

use std::collections::VecDeque;
use std::fs;
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

/// Most event records kept (and written). A prompt a minute for a day is 1440, so this holds
/// more than a week of any plausible rate.
const MAX_EVENTS: usize = 10_000;
const DAY_SECS: u64 = 24 * 60 * 60;
const WEEK_SECS: u64 = 7 * DAY_SECS;

/// What happened to one request that needed device-owner presence.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PresenceEvent {
    /// The user was shown a prompt and passed it.
    Fresh,
    /// A live grant served the request; nobody was asked.
    Reused,
    /// The request waited on a prompt another request had already opened and took its result.
    Shared,
    /// The user declined, canceled or failed the prompt.
    Denied,
    /// Nobody answered the prompt in time.
    TimedOut,
    /// Another check was still running (from before a lock) or had panicked, and this request
    /// was turned away.
    Busy,
}

const ALL_EVENTS: [PresenceEvent; 6] = [
    PresenceEvent::Fresh,
    PresenceEvent::Reused,
    PresenceEvent::Shared,
    PresenceEvent::Denied,
    PresenceEvent::TimedOut,
    PresenceEvent::Busy,
];

impl PresenceEvent {
    pub fn as_str(self) -> &'static str {
        match self {
            PresenceEvent::Fresh => "fresh",
            PresenceEvent::Reused => "reused",
            PresenceEvent::Shared => "shared",
            PresenceEvent::Denied => "denied",
            PresenceEvent::TimedOut => "timed_out",
            PresenceEvent::Busy => "busy",
        }
    }

    fn parse(name: &str) -> Option<Self> {
        ALL_EVENTS.into_iter().find(|event| event.as_str() == name)
    }

    fn index(self) -> usize {
        ALL_EVENTS
            .iter()
            .position(|event| *event == self)
            .expect("every event is listed in ALL_EVENTS")
    }
}

struct Record {
    at: u64,
    event: PresenceEvent,
    source: String,
}

struct State {
    totals: [u64; 6],
    records: VecDeque<Record>,
    /// When the first event this file knows of happened; `None` until one does.
    since: Option<u64>,
    /// When the newest prompt the user was shown happened (passed, denied or timed out). Kept
    /// apart from `records`, so evicting old records never loses it.
    last_prompt: Option<u64>,
    /// When the newest record that was evicted to stay within `MAX_EVENTS` happened. A window that
    /// reaches back to it is missing events, and the summary says so.
    evicted_through: Option<u64>,
}

impl State {
    fn empty() -> Self {
        Self {
            totals: [0; 6],
            records: VecDeque::new(),
            since: None,
            last_prompt: None,
            evicted_through: None,
        }
    }
}

impl PresenceEvent {
    /// Whether the user was shown a prompt: it counts the same whether they passed it, declined
    /// it or let it time out. A busy or shared request showed nobody anything.
    fn shows_a_prompt(self) -> bool {
        matches!(
            self,
            PresenceEvent::Fresh | PresenceEvent::Denied | PresenceEvent::TimedOut
        )
    }
}

/// The counters. Cheap to share: every method takes `&self`.
pub struct PresenceStats {
    path: Option<PathBuf>,
    state: Mutex<State>,
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs())
        .unwrap_or(0)
}

impl PresenceStats {
    /// Counters that live only in memory (tests, and an agent whose directory is unusable).
    pub fn in_memory() -> Self {
        Self {
            path: None,
            state: Mutex::new(State::empty()),
        }
    }

    /// Counters kept in `path`, starting from what an earlier agent wrote there. A missing,
    /// unreadable or corrupt file starts empty: counters are a diagnostic, never a reason to
    /// stop the agent.
    pub fn persisted_at(path: PathBuf) -> Self {
        let state = fs::read_to_string(&path)
            .ok()
            .and_then(|text| serde_json::from_str::<Value>(&text).ok())
            .map(|value| parse_state(&value))
            .unwrap_or_else(State::empty);
        Self {
            path: Some(path),
            state: Mutex::new(state),
        }
    }

    /// Counts one event. `source` says who asked (`unlock:<profile>` or `keychain`).
    pub fn record(&self, event: PresenceEvent, source: &str) {
        self.record_at(now_secs(), event, source);
    }

    fn record_at(&self, at: u64, event: PresenceEvent, source: &str) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        state.totals[event.index()] += 1;
        state.since.get_or_insert(at);
        if event.shows_a_prompt() {
            state.last_prompt = Some(at);
        }
        if event == PresenceEvent::Reused {
            return;
        }
        state.records.push_back(Record {
            at,
            event,
            source: source.to_string(),
        });
        while state.records.len() > MAX_EVENTS {
            if let Some(dropped) = state.records.pop_front() {
                state.evicted_through = state.evicted_through.max(Some(dropped.at));
            }
        }
        if let Some(path) = &self.path {
            // Best effort: a failed write loses a diagnostic, never the request being served.
            let _ = write_private(path, &render(&state));
        }
    }

    /// What `blumkin agent status` shows.
    pub fn summary(&self) -> Value {
        self.summary_at(now_secs())
    }

    fn summary_at(&self, now: u64) -> Value {
        let state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let window = |span: u64| -> Value {
            let mut counts = [0u64; 6];
            for record in state
                .records
                .iter()
                .filter(|r| now.saturating_sub(r.at) <= span)
            {
                counts[record.event.index()] += 1;
            }
            let mut object = serde_json::Map::new();
            for event in ALL_EVENTS {
                // A reused grant leaves no record, so only the totals can say how many there were.
                if event != PresenceEvent::Reused {
                    object.insert(event.as_str().to_string(), json!(counts[event.index()]));
                }
            }
            Value::Object(object)
        };
        let shown_day = state
            .records
            .iter()
            .filter(|r| r.event.shows_a_prompt() && now.saturating_sub(r.at) <= DAY_SECS)
            .count();
        // A window that reaches back to an evicted record is missing events: say so instead of
        // presenting the shorter history as the whole one.
        let truncated = |span: u64| {
            state
                .evicted_through
                .is_some_and(|at| now.saturating_sub(at) <= span)
        };
        let mut totals = serde_json::Map::new();
        for event in ALL_EVENTS {
            totals.insert(
                event.as_str().to_string(),
                json!(state.totals[event.index()]),
            );
        }
        json!({
            "totals": Value::Object(totals),
            "last_24h": window(DAY_SECS),
            "last_7d": window(WEEK_SECS),
            "prompts_per_hour_24h": (shown_day as f64) / 24.0,
            "last_prompt_at": state.last_prompt,
            "truncated_24h": truncated(DAY_SECS),
            "truncated_7d": truncated(WEEK_SECS),
            "since": state.since,
        })
    }
}

fn parse_state(value: &Value) -> State {
    let mut totals = [0u64; 6];
    if let Some(object) = value.get("totals").and_then(Value::as_object) {
        for event in ALL_EVENTS {
            totals[event.index()] = object
                .get(event.as_str())
                .and_then(Value::as_u64)
                .unwrap_or(0);
        }
    }
    let mut records = VecDeque::new();
    if let Some(list) = value.get("events").and_then(Value::as_array) {
        for item in list {
            let at = item.get("at").and_then(Value::as_u64);
            let event = item
                .get("event")
                .and_then(Value::as_str)
                .and_then(PresenceEvent::parse);
            let source = item.get("source").and_then(Value::as_str);
            if let (Some(at), Some(event), Some(source)) = (at, event, source) {
                records.push_back(Record {
                    at,
                    event,
                    source: source.chars().take(120).collect(),
                });
            }
        }
    }
    while records.len() > MAX_EVENTS {
        records.pop_front();
    }
    State {
        totals,
        records,
        since: value.get("since").and_then(Value::as_u64),
        last_prompt: value.get("last_prompt").and_then(Value::as_u64),
        evicted_through: value.get("evicted_through").and_then(Value::as_u64),
    }
}

fn render(state: &State) -> String {
    let mut totals = serde_json::Map::new();
    for event in ALL_EVENTS {
        totals.insert(
            event.as_str().to_string(),
            json!(state.totals[event.index()]),
        );
    }
    let events: Vec<Value> = state
        .records
        .iter()
        .map(|r| json!({"at": r.at, "event": r.event.as_str(), "source": r.source}))
        .collect();
    json!({
        "since": state.since,
        "last_prompt": state.last_prompt,
        "evicted_through": state.evicted_through,
        "totals": Value::Object(totals),
        "events": events,
    })
    .to_string()
}

/// Writes `text` to `path` through a private temporary file, so a reader never sees half a file.
fn write_private(path: &std::path::Path, text: &str) -> std::io::Result<()> {
    let tmp = path.with_extension("json.tmp");
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&tmp)?;
    file.write_all(text.as_bytes())?;
    file.sync_all()?;
    fs::rename(&tmp, path)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "blumkin-presence-stats-{}-{name}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir.join("presence-stats.json")
    }

    #[test]
    fn totals_count_every_kind_including_reused() {
        let stats = PresenceStats::in_memory();
        stats.record_at(1_000, PresenceEvent::Fresh, "unlock:work");
        stats.record_at(1_001, PresenceEvent::Reused, "unlock:commons");
        stats.record_at(1_002, PresenceEvent::Reused, "keychain");
        stats.record_at(1_003, PresenceEvent::Shared, "unlock:personal");
        let summary = stats.summary_at(1_010);
        assert_eq!(summary["totals"]["fresh"], 1);
        assert_eq!(summary["totals"]["reused"], 2);
        assert_eq!(summary["totals"]["shared"], 1);
        assert_eq!(summary["since"], 1_000);
        assert_eq!(summary["last_prompt_at"], 1_000);
    }

    #[test]
    fn windows_only_count_events_inside_them() {
        let stats = PresenceStats::in_memory();
        let now = 10 * WEEK_SECS;
        stats.record_at(now - 2 * WEEK_SECS, PresenceEvent::Fresh, "keychain");
        stats.record_at(now - 3 * DAY_SECS, PresenceEvent::Fresh, "keychain");
        stats.record_at(now - 60, PresenceEvent::Fresh, "keychain");
        stats.record_at(now - 30, PresenceEvent::Denied, "keychain");
        let summary = stats.summary_at(now);
        assert_eq!(summary["last_24h"]["fresh"], 1);
        assert_eq!(summary["last_24h"]["denied"], 1);
        assert_eq!(summary["last_7d"]["fresh"], 2);
        assert_eq!(summary["totals"]["fresh"], 3);
        // A denied prompt was shown too, so it counts toward the rate.
        assert_eq!(summary["prompts_per_hour_24h"], 2.0 / 24.0);
        assert!(summary["last_24h"].get("reused").is_none());
    }

    #[test]
    fn counters_survive_a_restart() {
        let path = scratch("restart");
        let first = PresenceStats::persisted_at(path.clone());
        first.record_at(500, PresenceEvent::Fresh, "unlock:work");
        first.record_at(501, PresenceEvent::Reused, "unlock:commons");
        first.record_at(502, PresenceEvent::TimedOut, "unlock:work");
        drop(first);
        let second = PresenceStats::persisted_at(path.clone());
        let summary = second.summary_at(600);
        assert_eq!(summary["totals"]["fresh"], 1);
        assert_eq!(summary["totals"]["reused"], 1);
        assert_eq!(summary["totals"]["timed_out"], 1);
        assert_eq!(summary["last_24h"]["timed_out"], 1);
        assert_eq!(summary["since"], 500);
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn the_file_is_private_and_holds_no_secret_material() {
        use std::os::unix::fs::PermissionsExt;
        let path = scratch("private");
        let stats = PresenceStats::persisted_at(path.clone());
        stats.record_at(1, PresenceEvent::Fresh, "unlock:work");
        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
        let text = fs::read_to_string(&path).unwrap();
        assert!(text.contains("unlock:work") && text.contains("fresh"));
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn a_corrupt_file_starts_empty_instead_of_failing() {
        let path = scratch("corrupt");
        fs::write(&path, "{not json").unwrap();
        let stats = PresenceStats::persisted_at(path.clone());
        assert_eq!(stats.summary_at(10)["totals"]["fresh"], 0);
        stats.record_at(10, PresenceEvent::Fresh, "keychain");
        assert_eq!(stats.summary_at(11)["totals"]["fresh"], 1);
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn the_record_list_is_bounded() {
        let stats = PresenceStats::in_memory();
        for at in 0..(MAX_EVENTS as u64 + 50) {
            stats.record_at(at, PresenceEvent::Fresh, "keychain");
        }
        let kept = stats.state.lock().unwrap().records.len();
        assert_eq!(kept, MAX_EVENTS);
        assert_eq!(
            stats.summary_at(MAX_EVENTS as u64 + 50)["totals"]["fresh"],
            MAX_EVENTS as u64 + 50
        );
    }

    #[test]
    fn a_denied_prompt_is_a_shown_prompt_and_the_last_one() {
        let stats = PresenceStats::in_memory();
        stats.record_at(100, PresenceEvent::Fresh, "keychain");
        stats.record_at(200, PresenceEvent::Denied, "keychain");
        stats.record_at(300, PresenceEvent::TimedOut, "keychain");
        stats.record_at(400, PresenceEvent::Busy, "keychain");
        stats.record_at(500, PresenceEvent::Shared, "keychain");
        let summary = stats.summary_at(600);
        assert_eq!(summary["last_prompt_at"], 300);
        assert_eq!(summary["prompts_per_hour_24h"], 3.0 / 24.0);
    }

    #[test]
    fn eviction_is_reported_and_never_loses_the_last_prompt() {
        let stats = PresenceStats::in_memory();
        stats.record_at(1_000, PresenceEvent::Fresh, "unlock:work");
        // Enough denied checks to push the one successful prompt out of the kept records.
        for offset in 0..(MAX_EVENTS as u64 + 5) {
            stats.record_at(2_000 + offset, PresenceEvent::Denied, "keychain");
        }
        let now = 2_000 + MAX_EVENTS as u64 + 10;
        let summary = stats.summary_at(now);
        assert_eq!(summary["truncated_24h"], true);
        assert_eq!(summary["truncated_7d"], true);
        assert_eq!(summary["totals"]["fresh"], 1);
        assert_eq!(summary["last_prompt_at"], 2_000 + MAX_EVENTS as u64 + 4);
        // Long after the eviction, a window that no longer reaches it is complete again.
        let later = stats.summary_at(2_000 + MAX_EVENTS as u64 + 4 + 2 * WEEK_SECS);
        assert_eq!(later["truncated_7d"], false);
    }

    #[test]
    fn the_last_prompt_and_the_eviction_mark_survive_a_restart() {
        let path = scratch("marks");
        let first = PresenceStats::persisted_at(path.clone());
        first.record_at(100, PresenceEvent::Denied, "keychain");
        {
            let mut state = first.state.lock().unwrap();
            state.evicted_through = Some(50);
        }
        first.record_at(101, PresenceEvent::TimedOut, "keychain");
        drop(first);
        let second = PresenceStats::persisted_at(path.clone());
        let summary = second.summary_at(120);
        assert_eq!(summary["last_prompt_at"], 101);
        assert_eq!(summary["truncated_24h"], true);
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }
}
