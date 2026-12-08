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
/// Longest `source` kept per event: a profile name can approach the protocol's message limit, and
/// 10,000 such events would otherwise be held in memory and rewritten to the file on every event.
pub const MAX_SOURCE_CHARS: usize = 120;
/// Last second of year 9999, the latest instant Python's `datetime` (which formats these for
/// `agent status`) can hold. A timestamp past it in the file is corrupt, and is dropped on load.
const MAX_TIMESTAMP: u64 = 253_402_300_799;
/// Prompts listed in the summary, newest first, with who asked.
const RECENT_PROMPTS: usize = 5;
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
    /// The agent went away while a prompt was open, so nobody knows how it ended. Only ever
    /// recorded when a later agent finds the file of one that died mid-prompt.
    Interrupted,
    /// A client sent a lock, which ended the device's grant (and, for a profile lock, dropped that
    /// profile's cached secret). Not a prompt: it is what makes the next request prompt.
    Locked,
}

const ALL_EVENTS: [PresenceEvent; 8] = [
    PresenceEvent::Fresh,
    PresenceEvent::Reused,
    PresenceEvent::Shared,
    PresenceEvent::Denied,
    PresenceEvent::TimedOut,
    PresenceEvent::Busy,
    PresenceEvent::Interrupted,
    PresenceEvent::Locked,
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
            PresenceEvent::Interrupted => "interrupted",
            PresenceEvent::Locked => "locked",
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
    /// Which process asked, when the prompt was opened for a client the OS could describe
    /// (issue #902); `None` for an event with no prompt behind it, or an older file.
    client: Option<String>,
    /// Why the grant was missing when a prompt opened (the agent's own account of it, for example
    /// `after lock:all from python3.14 (4211), 41s earlier`); `None` for an event that is not a
    /// prompt, or an older file.
    why: Option<String>,
}

/// A prompt that is open right now.
struct Open {
    at: u64,
    source: String,
    client: Option<String>,
    why: Option<String>,
}

struct State {
    totals: [u64; ALL_EVENTS.len()],
    records: VecDeque<Record>,
    /// When the first event this file knows of happened; `None` until one does.
    since: Option<u64>,
    /// When the newest prompt the user was shown happened (passed, denied or timed out). Kept
    /// apart from `records`, so evicting old records never loses it.
    last_prompt: Option<u64>,
    /// When the newest record that was evicted to stay within `MAX_EVENTS` happened. A window that
    /// reaches back to it is missing events, and the summary says so.
    evicted_through: Option<u64>,
    /// Bumped by every change that is written out; orders the snapshots.
    version: u64,
    /// A prompt that is open right now: when it opened and who asked. Written to the file as soon
    /// as the prompt opens, so an agent that dies during it leaves the evidence behind.
    open: Option<Open>,
}

impl State {
    fn empty() -> Self {
        Self {
            totals: [0; ALL_EVENTS.len()],
            records: VecDeque::new(),
            since: None,
            last_prompt: None,
            evicted_through: None,
            version: 0,
            open: None,
        }
    }
}

impl PresenceEvent {
    /// Whether the user was shown a prompt: it counts the same whether they passed it, declined
    /// it or let it time out. A busy or shared request showed nobody anything.
    fn shows_a_prompt(self) -> bool {
        matches!(
            self,
            PresenceEvent::Fresh
                | PresenceEvent::Denied
                | PresenceEvent::TimedOut
                | PresenceEvent::Interrupted
        )
    }
}

/// The counters. Cheap to share: every method takes `&self`.
pub struct PresenceStats {
    path: Option<PathBuf>,
    state: Mutex<State>,
    /// The version of the newest snapshot written to the file. Writes happen outside `state`, so
    /// the file I/O never holds up a request, and a snapshot that lost the race to a newer one is
    /// skipped instead of overwriting it.
    written: Mutex<u64>,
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
            written: Mutex::new(0),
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
        let stats = Self {
            path: Some(path),
            state: Mutex::new(state),
            written: Mutex::new(0),
        };
        stats.settle_a_prompt_left_open();
        stats
    }

    /// A file that still has an open prompt belongs to an agent that died while it was showing:
    /// count it as shown, with an unknown ending, at the time it opened.
    fn settle_a_prompt_left_open(&self) {
        self.prompt_abandoned();
    }

    /// Counts the open prompt, if there is one, as shown but never answered: the agent died
    /// during it, or the check that opened it panicked.
    pub fn prompt_abandoned(&self) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if let Some(open) = state.open.take() {
            let slot = &mut state.totals[PresenceEvent::Interrupted.index()];
            *slot = slot.saturating_add(1);
            Self::push(
                &mut state,
                open.at,
                PresenceEvent::Interrupted,
                &open.source,
                open.client,
                open.why,
            );
            let pending = self.snapshot(&mut state);
            drop(state);
            self.persist(pending);
        }
    }

    /// Notes that a prompt just opened for `source`. The file is written now, not when the prompt
    /// ends, so `status` shows the open prompt and a restart during it does not lose it.
    pub fn prompt_started(&self, source: &str, why: Option<&str>) {
        self.prompt_started_at(now_secs(), source, why);
    }

    fn prompt_started_at(&self, at: u64, source: &str, why: Option<&str>) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        state.since = Some(state.since.map_or(at, |first| first.min(at)));
        state.open = Some(Open {
            at,
            source: cap_source(source),
            // The client of the request this thread is serving, which is the one that opens the
            // prompt.
            client: crate::peer::current().map(|client| cap_client(&client)),
            why: why.map(cap_why),
        });
        let pending = self.snapshot(&mut state);
        drop(state);
        self.persist(pending);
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
        let slot = &mut state.totals[event.index()];
        *slot = slot.saturating_add(1);
        state.since = Some(state.since.map_or(at, |first| first.min(at)));
        if event == PresenceEvent::Reused {
            return;
        }
        // A prompt is dated by when it opened, not by when the user answered it.
        let (at, client, why) = match (event.shows_a_prompt(), state.open.take()) {
            (true, Some(open)) => (open.at, open.client, open.why),
            (_, open) => {
                state.open = open;
                // A lock is attributed to the request that sent it, which is the one being
                // served on this thread.
                let client = (event == PresenceEvent::Locked)
                    .then(crate::peer::current)
                    .flatten()
                    .map(|client| cap_client(&client));
                (at, client, None)
            }
        };
        Self::push(&mut state, at, event, source, client, why);
        let pending = self.snapshot(&mut state);
        drop(state);
        self.persist(pending);
    }

    /// The file's next content, taken under the `state` lock; `None` for counters that are only
    /// kept in memory.
    fn snapshot(&self, state: &mut State) -> Option<(String, u64)> {
        self.path.as_ref()?;
        state.version += 1;
        Some((render(state), state.version))
    }

    /// Writes a snapshot, outside the `state` lock. Best effort: a failed write loses a
    /// diagnostic, never the request being served.
    fn persist(&self, pending: Option<(String, u64)>) {
        let (Some(path), Some((text, version))) = (&self.path, pending) else {
            return;
        };
        let mut written = self
            .written
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if version > *written && write_private(path, &text).is_ok() {
            *written = version;
        }
    }

    /// Keeps one record (bounded in count and in size) and what is derived from it.
    fn push(
        state: &mut State,
        at: u64,
        event: PresenceEvent,
        source: &str,
        client: Option<String>,
        why: Option<String>,
    ) {
        if event.shows_a_prompt() {
            // The newest, not the latest to arrive: a check that sampled its time and then paused
            // must not set an older moment over a newer prompt's.
            state.last_prompt = state.last_prompt.max(Some(at));
        }
        state.records.push_back(Record {
            at,
            event,
            source: cap_source(source),
            client,
            why,
        });
        while state.records.len() > MAX_EVENTS {
            if let Some(dropped) = state.records.pop_front() {
                state.evicted_through = state.evicted_through.max(Some(dropped.at));
            }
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
            let mut counts = [0u64; ALL_EVENTS.len()];
            for record in state.records.iter().filter(|r| within(now, r.at, span)) {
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
            .filter(|r| r.event.shows_a_prompt() && within(now, r.at, DAY_SECS))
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
        // The newest prompts the user was shown, newest first, with who asked.
        let recent: Vec<Value> = state
            .records
            .iter()
            .rev()
            .filter(|r| r.event.shows_a_prompt())
            .take(RECENT_PROMPTS)
            .map(|r| {
                json!({
                    "at": r.at,
                    "event": r.event.as_str(),
                    "source": r.source,
                    "client": r.client,
                    "why": r.why,
                })
            })
            .collect();
        // The newest locks, newest first, with who sent them: what ends a grant and so makes the
        // next request prompt.
        let locks: Vec<Value> = state
            .records
            .iter()
            .rev()
            .filter(|r| r.event == PresenceEvent::Locked)
            .take(RECENT_PROMPTS)
            .map(|r| json!({"at": r.at, "source": r.source, "client": r.client}))
            .collect();
        json!({
            "totals": Value::Object(totals),
            "last_24h": window(DAY_SECS),
            "last_7d": window(WEEK_SECS),
            "prompts_per_hour_24h": (shown_day as f64) / 24.0,
            "last_prompt_at": state.last_prompt,
            "truncated_24h": truncated(DAY_SECS),
            "truncated_7d": truncated(WEEK_SECS),
            "prompt_open_since": state.open.as_ref().map(|open| open.at),
            "prompt_open_client": state.open.as_ref().and_then(|open| open.client.clone()),
            "prompt_open_why": state.open.as_ref().and_then(|open| open.why.clone()),
            "recent_prompts": recent,
            "recent_locks": locks,
            "since": state.since,
        })
    }
}

/// Whether a record dated `at` falls in the trailing `span` seconds ending at `now`. A record
/// dated after `now` (a clock that moved back, or a stored timestamp from the future) is in no
/// window: counting it would inflate the counts and the rate.
fn within(now: u64, at: u64, span: u64) -> bool {
    at <= now && now - at <= span
}

fn parse_state(value: &Value) -> State {
    let mut totals = [0u64; ALL_EVENTS.len()];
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
            let at = item.get("at").and_then(timestamp);
            let event = item
                .get("event")
                .and_then(Value::as_str)
                .and_then(PresenceEvent::parse);
            let source = item.get("source").and_then(Value::as_str);
            let client = item.get("client").and_then(Value::as_str).map(cap_client);
            let why = item.get("why").and_then(Value::as_str).map(cap_why);
            if let (Some(at), Some(event), Some(source)) = (at, event, source) {
                records.push_back(Record {
                    at,
                    event,
                    source: cap_source(source),
                    client,
                    why,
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
        since: value.get("since").and_then(timestamp),
        last_prompt: value.get("last_prompt").and_then(timestamp),
        evicted_through: value.get("evicted_through").and_then(timestamp),
        version: 0,
        open: value.get("open").and_then(|open| {
            let at = open.get("at").and_then(timestamp)?;
            let source = open.get("source").and_then(Value::as_str)?;
            Some(Open {
                at,
                source: cap_source(source),
                client: open.get("client").and_then(Value::as_str).map(cap_client),
                why: open.get("why").and_then(Value::as_str).map(cap_why),
            })
        }),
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
        .map(|r| {
            json!({
                "at": r.at,
                "event": r.event.as_str(),
                "source": r.source,
                "client": r.client,
                "why": r.why,
            })
        })
        .collect();
    json!({
        "since": state.since,
        "last_prompt": state.last_prompt,
        "evicted_through": state.evicted_through,
        "open": state.open.as_ref().map(|open| {
            json!({"at": open.at, "source": open.source, "client": open.client, "why": open.why})
        }),
        "totals": Value::Object(totals),
        "events": events,
    })
    .to_string()
}

/// A timestamp from the file, or `None` for one that is not a number or is past `MAX_TIMESTAMP`.
fn timestamp(value: &Value) -> Option<u64> {
    value.as_u64().filter(|at| *at <= MAX_TIMESTAMP)
}

fn cap_source(source: &str) -> String {
    source.chars().take(MAX_SOURCE_CHARS).collect()
}

/// Longest `why` kept. It embeds a lock's source and client label (up to `MAX_SOURCE_CHARS` and
/// `peer::MAX_CLIENT_CHARS`) in a sentence, so it needs room for both and the words around them.
pub const MAX_WHY_CHARS: usize = 512;

/// A client label from the file or the OS, bounded and free of control characters: it ends up in a
/// terminal through `agent status`.
fn cap_client(client: &str) -> String {
    clean_and_cap(client, crate::peer::MAX_CLIENT_CHARS)
}

/// The agent's account of why a prompt was needed, from the agent or the file: bounded and free of
/// control characters like a client label, with room for the label it embeds.
fn cap_why(why: &str) -> String {
    clean_and_cap(why, MAX_WHY_CHARS)
}

fn clean_and_cap(text: &str, limit: usize) -> String {
    text.chars()
        .take(limit)
        .map(|c| if c.is_control() { '?' } else { c })
        .collect()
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
    // No fsync: these are diagnostics, the rename keeps a reader from seeing half a file, and an
    // fsync here would hold up every request that waits on the check being counted.
    fs::rename(&tmp, path)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(name: &str) -> PathBuf {
        // `paths.rs` tests change TMPDIR: read it under the same lock they use.
        let base = {
            let _env = crate::paths::tests::lock_env();
            std::env::temp_dir()
        };
        let dir = base.join(format!(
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

    #[test]
    fn a_huge_source_is_capped_when_recorded_not_only_when_loaded() {
        let path = scratch("source-cap");
        let stats = PresenceStats::persisted_at(path.clone());
        let huge = "x".repeat(1_000_000);
        stats.record_at(1, PresenceEvent::Fresh, &huge);
        stats.prompt_started_at(2, &huge, None);
        let kept = stats.state.lock().unwrap();
        assert_eq!(kept.records[0].source.chars().count(), MAX_SOURCE_CHARS);
        assert_eq!(
            kept.open.as_ref().unwrap().source.chars().count(),
            MAX_SOURCE_CHARS
        );
        drop(kept);
        assert!(fs::metadata(&path).unwrap().len() < 4_096);
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn an_open_prompt_is_visible_and_the_outcome_is_dated_by_when_it_opened() {
        let stats = PresenceStats::in_memory();
        stats.prompt_started_at(1_000, "unlock:work", None);
        assert_eq!(stats.summary_at(1_005)["prompt_open_since"], 1_000);
        // Answered 90 seconds later: the prompt still belongs to the moment it opened.
        stats.record_at(1_090, PresenceEvent::Fresh, "unlock:work");
        let summary = stats.summary_at(1_100);
        assert_eq!(summary["last_prompt_at"], 1_000);
        assert!(summary["prompt_open_since"].is_null());
        assert_eq!(summary["totals"]["fresh"], 1);
    }

    #[test]
    fn a_restart_during_a_prompt_counts_it_as_interrupted() {
        let path = scratch("interrupted");
        let first = PresenceStats::persisted_at(path.clone());
        first.prompt_started_at(700, "unlock:commons", None);
        // The agent dies here: nothing records an outcome.
        drop(first);
        let second = PresenceStats::persisted_at(path.clone());
        let summary = second.summary_at(800);
        assert_eq!(summary["totals"]["interrupted"], 1);
        assert_eq!(summary["last_prompt_at"], 700);
        assert_eq!(summary["last_24h"]["interrupted"], 1);
        assert!(summary["prompt_open_since"].is_null());
        // Settled once: a third agent does not count it again.
        drop(second);
        let third = PresenceStats::persisted_at(path.clone());
        assert_eq!(third.summary_at(900)["totals"]["interrupted"], 1);
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn an_abandoned_prompt_is_counted_once_and_no_longer_open() {
        let stats = PresenceStats::in_memory();
        stats.prompt_started_at(1_000, "unlock:work", None);
        stats.prompt_abandoned();
        stats.prompt_abandoned();
        let summary = stats.summary_at(1_010);
        assert_eq!(summary["totals"]["interrupted"], 1);
        assert_eq!(summary["last_prompt_at"], 1_000);
        assert!(summary["prompt_open_since"].is_null());
    }

    #[test]
    fn an_older_event_arriving_late_does_not_move_the_last_prompt_back() {
        let stats = PresenceStats::in_memory();
        stats.record_at(200, PresenceEvent::Fresh, "keychain");
        // A check that sampled its time earlier and paused before recording.
        stats.record_at(100, PresenceEvent::Fresh, "keychain");
        let summary = stats.summary_at(300);
        assert_eq!(summary["last_prompt_at"], 200);
        assert_eq!(summary["since"], 100);
    }

    #[test]
    fn a_snapshot_that_lost_the_race_does_not_overwrite_a_newer_one() {
        let path = scratch("ordering");
        let stats = PresenceStats::persisted_at(path.clone());
        let (old_text, old_version, new_text, new_version) = {
            let mut state = stats.state.lock().unwrap();
            state.totals[PresenceEvent::Fresh.index()] = 1;
            let old = stats.snapshot(&mut state).unwrap();
            state.totals[PresenceEvent::Fresh.index()] = 2;
            let new = stats.snapshot(&mut state).unwrap();
            (old.0, old.1, new.0, new.1)
        };
        // The newer snapshot is written first; the older one arrives late and must be skipped.
        stats.persist(Some((new_text, new_version)));
        stats.persist(Some((old_text, old_version)));
        let reread = PresenceStats::persisted_at(path.clone());
        assert_eq!(reread.summary_at(10)["totals"]["fresh"], 2);
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn a_timestamp_past_year_9999_in_the_file_is_dropped_on_load() {
        let path = scratch("far-future");
        fs::write(
            &path,
            r#"{"since": 253402300800, "last_prompt": 253402300800,
               "open": {"at": 253402300800, "source": "keychain"},
               "evicted_through": 253402300800,
               "totals": {"fresh": 3},
               "events": [{"at": 253402300800, "event": "fresh", "source": "keychain"},
                          {"at": 1000, "event": "fresh", "source": "keychain"}]}"#,
        )
        .unwrap();

        let stats = PresenceStats::persisted_at(path.clone());
        let summary = stats.summary_at(2_000);

        assert!(summary["since"].is_null());
        assert!(summary["last_prompt_at"].is_null());
        assert!(summary["prompt_open_since"].is_null());
        assert_eq!(summary["totals"]["fresh"], 3);
        // Only the record with a sane time survives.
        assert_eq!(summary["last_24h"]["fresh"], 1);
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn a_record_dated_after_now_is_in_no_window() {
        let stats = PresenceStats::in_memory();
        stats.record_at(5_000, PresenceEvent::Fresh, "unlock:work");
        stats.record_at(1_000, PresenceEvent::Fresh, "unlock:work");
        let summary = stats.summary_at(2_000);
        assert_eq!(summary["last_24h"]["fresh"], 1);
        assert_eq!(summary["last_7d"]["fresh"], 1);
        assert_eq!(summary["prompts_per_hour_24h"], 1.0 / 24.0);
    }

    #[test]
    fn a_restored_counter_at_the_maximum_does_not_overflow() {
        let stats = PresenceStats::in_memory();
        stats.state.lock().unwrap().totals[PresenceEvent::Fresh.index()] = u64::MAX;
        stats.record_at(1_000, PresenceEvent::Fresh, "unlock:work");
        assert_eq!(stats.summary_at(1_010)["totals"]["fresh"], u64::MAX);
        stats.state.lock().unwrap().totals[PresenceEvent::Interrupted.index()] = u64::MAX;
        stats.prompt_started_at(1_020, "unlock:work", None);
        stats.prompt_abandoned();
        assert_eq!(stats.summary_at(1_030)["totals"]["interrupted"], u64::MAX);
    }

    #[test]
    fn a_prompt_records_who_asked_and_a_request_with_no_prompt_records_nobody() {
        let stats = PresenceStats::in_memory();
        {
            let _client = crate::peer::enter(Some("python3.14 (7) < claude (3)".to_string()));
            stats.prompt_started_at(1_000, "unlock:work", None);
            assert_eq!(
                stats.summary_at(1_001)["prompt_open_client"],
                "python3.14 (7) < claude (3)"
            );
            stats.record_at(1_004, PresenceEvent::Fresh, "unlock:work");
        }
        stats.record_at(1_010, PresenceEvent::Busy, "keychain");
        let summary = stats.summary_at(1_020);
        let recent = summary["recent_prompts"].as_array().unwrap();
        assert_eq!(recent.len(), 1, "a busy refusal is not a prompt");
        assert_eq!(recent[0]["at"], 1_000);
        assert_eq!(recent[0]["event"], "fresh");
        assert_eq!(recent[0]["client"], "python3.14 (7) < claude (3)");
        assert!(summary["prompt_open_client"].is_null());
    }

    #[test]
    fn recent_prompts_list_the_newest_five_first() {
        let stats = PresenceStats::in_memory();
        for at in 1..=7u64 {
            stats.record_at(at * 100, PresenceEvent::Denied, "keychain");
        }
        let summary = stats.summary_at(1_000);
        let times: Vec<u64> = summary["recent_prompts"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| r["at"].as_u64().unwrap())
            .collect();
        assert_eq!(times, vec![700, 600, 500, 400, 300]);
    }

    #[test]
    fn the_client_survives_a_restart_and_an_open_prompt_keeps_it_when_interrupted() {
        let path = scratch("client-restart");
        let first = PresenceStats::persisted_at(path.clone());
        {
            let _client = crate::peer::enter(Some("blumkin (9) < zsh (2)".to_string()));
            first.prompt_started_at(700, "unlock:commons", None);
        }
        drop(first);
        let second = PresenceStats::persisted_at(path.clone());
        let summary = second.summary_at(800);
        let recent = summary["recent_prompts"].as_array().unwrap();
        assert_eq!(recent[0]["event"], "interrupted");
        assert_eq!(recent[0]["client"], "blumkin (9) < zsh (2)");
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn a_file_without_clients_loads_and_a_hostile_client_is_bounded_and_cleaned() {
        let path = scratch("client-hostile");
        let evil = format!("ev\u{1b}[31mil{}", "x".repeat(5_000));
        fs::write(
            &path,
            json!({
                "totals": {"fresh": 2},
                "events": [
                    {"at": 100, "event": "fresh", "source": "keychain"},
                    {"at": 200, "event": "fresh", "source": "keychain", "client": evil},
                ],
            })
            .to_string(),
        )
        .unwrap();
        let stats = PresenceStats::persisted_at(path.clone());
        let summary = stats.summary_at(300);
        let recent = summary["recent_prompts"].as_array().unwrap();
        assert!(
            recent[1]["client"].is_null(),
            "an older record has no client"
        );
        let client = recent[0]["client"].as_str().unwrap();
        assert!(client.chars().count() <= crate::peer::MAX_CLIENT_CHARS);
        assert!(!client.chars().any(char::is_control));
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn locks_are_listed_newest_first_with_their_client_and_are_not_prompts() {
        let stats = PresenceStats::in_memory();
        for (at, who) in [(100u64, "a (1)"), (200, "b (2)"), (300, "c (3)")] {
            let _client = crate::peer::enter(Some(who.to_string()));
            stats.record_at(at, PresenceEvent::Locked, "lock:all");
        }
        stats.record_at(400, PresenceEvent::Fresh, "keychain");
        let summary = stats.summary_at(500);
        let locks = summary["recent_locks"].as_array().unwrap();
        let clients: Vec<&str> = locks
            .iter()
            .map(|l| l["client"].as_str().unwrap())
            .collect();
        assert_eq!(clients, vec!["c (3)", "b (2)", "a (1)"]);
        assert_eq!(summary["totals"]["locked"], 3);
        assert_eq!(summary["last_24h"]["locked"], 3);
        // Only the real prompt counts toward the rate.
        assert_eq!(summary["prompts_per_hour_24h"], 1.0 / 24.0);
    }

    #[test]
    fn the_why_and_the_locks_survive_a_restart() {
        let path = scratch("why-restart");
        let first = PresenceStats::persisted_at(path.clone());
        {
            let _client = crate::peer::enter(Some("blumkin (9) < zsh (2)".to_string()));
            first.record_at(500, PresenceEvent::Locked, "lock:work");
            first.prompt_started_at(
                600,
                "keychain",
                Some("after lock:work from blumkin (9), 5s earlier"),
            );
            first.record_at(603, PresenceEvent::Fresh, "keychain");
        }
        drop(first);
        let second = PresenceStats::persisted_at(path.clone());
        let summary = second.summary_at(700);
        assert_eq!(
            summary["recent_prompts"][0]["why"],
            "after lock:work from blumkin (9), 5s earlier"
        );
        assert_eq!(summary["recent_locks"][0]["source"], "lock:work");
        assert_eq!(
            summary["recent_locks"][0]["client"],
            "blumkin (9) < zsh (2)"
        );
        let _ = fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn an_open_prompt_shows_why_and_a_hostile_why_is_cleaned() {
        let stats = PresenceStats::in_memory();
        stats.prompt_started_at(1_000, "keychain", Some("after \u{1b}[31mlock"));
        let summary = stats.summary_at(1_001);
        let why = summary["prompt_open_why"].as_str().unwrap();
        assert_eq!(why, "after ?[31mlock");
    }
}
