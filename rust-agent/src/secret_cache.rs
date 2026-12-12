//! In-memory, TTL-gated, presence-verified secret cache (issue #328/#339).
//!
//! This is the core `server.rs`'s `unlock`/`get_secret` protocol commands
//! are wired to (via [`SecretCache::unlock`] and [`SecretCache::get`]); a
//! later layer (PR3) has `secret_store.py`/`auth.py` call those commands
//! instead of reading the keychain/file backend directly. Nothing in
//! *this* layer talks to protocol messages or the real keychain itself -
//! callers already have the plaintext secret bytes in hand (from wherever
//! a later layer fetched them) and are only asking this cache to gate and
//! time-box holding them in memory.
//!
//! Two properties, both required by issue #328's design:
//! - **Presence-gated**: [`SecretCache::unlock`] never caches anything
//!   without first getting an affirmative [`PresenceVerifier`] result (a
//!   real Touch ID/password prompt in production).
//! - **TTL-gated, on the agent's own clock**: [`SecretCache::get`] treats
//!   an entry older than `ttl` as gone - wiping it - rather than trusting
//!   Apple's own ~10 minute Touch-ID reuse window, which this daemon does
//!   not rely on at all (every re-verify after TTL expiry re-runs the full
//!   presence check).
//!
//! Secrets are held only as [`LockedSecret`] - `mlock(2)`ed best-effort and
//! zeroed on drop - per the "softer mitigations" v1 scope in issue #328
//! (code-signing/hardened-runtime, which would close the residual
//! same-UID-ptrace risk entirely, is an explicit v2 non-goal).

use std::collections::HashMap;
use std::ffi::c_void;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use crate::keychain::{KeychainBackend, SystemKeychain};
use crate::presence::{PresenceError, PresenceVerifier, SystemPresenceVerifier};
use crate::presence_stats::{PresenceEvent, PresenceStats};

/// How long one successful presence check lets an `unlock` go through without a new prompt
/// (issue #897). One check proves the device owner is at the device, whichever profile asked, so
/// a profile unlocked inside this window, another one or the same one again, does not ask again.
/// It is never longer than the unlocking profile's own re-verify time (`token_reverify_after`),
/// and it only governs new unlocks: an already cached secret keeps its own TTL, and a keychain
/// request keeps its window.
pub const DEFAULT_PRESENCE_WINDOW: Duration = Duration::from_secs(15 * 60);

/// Secret bytes held only for as long as they are cached, `mlock(2)`ed
/// best-effort for that duration, and always zeroed before the underlying
/// allocation is freed.
struct LockedSecret {
    bytes: Vec<u8>,
    mlocked: bool,
}

impl LockedSecret {
    fn new(bytes: Vec<u8>) -> Self {
        // Locking zero bytes is a no-op everywhere and some `mlock(2)`
        // implementations reject a zero-length range outright - treat an
        // empty secret as trivially "locked" rather than logging a bogus
        // failure for it.
        let mlocked = bytes.is_empty() || {
            // SAFETY: `bytes.as_ptr()` is valid for `bytes.len()` bytes for
            // the lifetime of this call, which is all `mlock(2)` requires.
            let result = unsafe { libc::mlock(bytes.as_ptr() as *const c_void, bytes.len()) };
            if result != 0 {
                // `mlock(2)` commonly fails once a process's `RLIMIT_MEMLOCK`
                // is exhausted. This is a best-effort hardening layer, not a
                // correctness requirement (see module docs) - degrade to an
                // unlocked-but-still-zeroed-on-drop buffer rather than
                // failing the whole unlock over it.
                eprintln!(
                    "blumkin-agent: mlock failed ({}); continuing without it (best-effort only)",
                    std::io::Error::last_os_error()
                );
            }
            result == 0
        };
        Self { bytes, mlocked }
    }

    fn as_slice(&self) -> &[u8] {
        &self.bytes
    }
}

impl Drop for LockedSecret {
    fn drop(&mut self) {
        secure_zero(&mut self.bytes);
        if self.mlocked && !self.bytes.is_empty() {
            // SAFETY: this is the same pointer/length that was
            // successfully `mlock`ed in `new`, only ever unlocked here.
            unsafe {
                libc::munlock(self.bytes.as_ptr() as *const c_void, self.bytes.len());
            }
        }
    }
}

/// A short-lived handle to a secret returned by [`SecretCache::get`] -
/// itself `mlock(2)`ed best-effort and zeroed on drop, exactly like the
/// copy resident in the cache, so a caller reading a secret out of the
/// cache cannot leave a second, unwiped plaintext copy on the heap once
/// this handle is dropped (see PR #340 review).
pub struct SecretHandle(LockedSecret);

impl std::ops::Deref for SecretHandle {
    type Target = [u8];

    fn deref(&self) -> &[u8] {
        self.0.as_slice()
    }
}

/// Overwrites `buf` with zeroes in a way the compiler cannot optimize away
/// as a dead store (unlike a plain `buf.fill(0)` on a buffer about to be
/// dropped, which an optimizer is free to elide entirely since nothing
/// reads it afterwards).
fn secure_zero(buf: &mut [u8]) {
    for byte in buf.iter_mut() {
        // SAFETY: `byte` is a valid, aligned reference for the duration of
        // this write.
        unsafe { std::ptr::write_volatile(byte, 0) };
    }
    std::sync::atomic::compiler_fence(std::sync::atomic::Ordering::SeqCst);
}

struct CachedEntry {
    secret: LockedSecret,
    ttl: Duration,
    verified_at: Instant,
}

/// Per-profile generation bookkeeping guarding against a slow `unlock`
/// committing after it has been superseded.
///
/// `unlock`'s presence check can block for up to
/// [`crate::presence::PRESENCE_TIMEOUT`] (120s); `SecretCache` is `Send +
/// Sync` and meant to be shared across concurrent request handlers, so a
/// second `unlock`/`lock`/`lock_all` can start and finish for the same
/// profile while an earlier `unlock`'s presence check is still pending.
/// Without this bookkeeping, that earlier call would commit its
/// (now-stale) secret afterward, silently overwriting or resurrecting
/// whatever the newer, already-completed operation left behind (see PR
/// #340 review).
struct CacheGenerations {
    next: u64,
    by_profile: HashMap<String, u64>,
}

impl CacheGenerations {
    fn new() -> Self {
        Self {
            next: 0,
            by_profile: HashMap::new(),
        }
    }

    /// Records a fresh generation as the most recent operation to *start*
    /// for `profile`, returning it so the caller can later confirm via
    /// [`Self::is_current`] that no newer operation has started since.
    fn begin(&mut self, profile: &str) -> u64 {
        self.next += 1;
        self.by_profile.insert(profile.to_string(), self.next);
        self.next
    }

    /// Whether `generation` (from an earlier [`Self::begin`] call) is
    /// still the most recent operation recorded for `profile` - `false`
    /// means a newer `unlock`/`lock`/`lock_all` has started since.
    fn is_current(&self, profile: &str, generation: u64) -> bool {
        self.by_profile.get(profile) == Some(&generation)
    }

    /// Bumps every profile with any recorded generation - used by
    /// `lock_all` so no in-flight `unlock`, for any profile, can commit
    /// after it. A profile with a currently in-flight `unlock` is always
    /// already present here: `begin` runs synchronously, under this same
    /// lock, before that `unlock`'s (possibly long) presence check even
    /// starts.
    fn invalidate_all(&mut self) {
        let profiles: Vec<String> = self.by_profile.keys().cloned().collect();
        for profile in profiles {
            self.begin(&profile);
        }
    }
}

/// How a shared check ended, and, when the leader really showed a prompt for it, when that prompt
/// finished: a leader that found the grant already live, or was turned away, settles it without
/// one (`None`). A request that joined a prompt that succeeded takes that moment as its own
/// check, so a lock that lands mid-prompt cannot make it start a second one.
type CheckOutcome = (Result<(), PresenceError>, Option<Instant>);

/// What last ended the device's grant, kept so the next prompt can say why it had to be shown
/// (issue #902).
struct GrantEnd {
    at: Instant,
    /// `lock:<profile>` or `lock:all`.
    source: String,
    /// The process that sent the lock, when the OS could say.
    client: Option<String>,
}

/// The device's presence check, shared by every request (an `unlock` for any profile, or a
/// keychain request) concurrent with the one actually running it - see
/// [`SecretCache::verify_presence_once`].
struct PresenceCheckShare {
    result: Mutex<Option<CheckOutcome>>,
    done: Condvar,
    // How many requests have joined this check and are waiting on its result. Tests wait on it
    // instead of sleeping, so they know a request really joined before the check is released.
    followers: AtomicUsize,
}

/// Finalizes a leader's presence check exactly once - on a normal return
/// *or* on an unwind - so a `verifier.verify` panic can never leave
/// followers parked on [`PresenceCheckShare::done`] forever, nor its
/// device-wide `presence_inflight` entry orphaned (see PR review on #343's
/// fix: without this, a single panicking check would wedge every future
/// request for the device's grant). `result` is set just before this drops on
/// the success path; if it is still `None` when dropped (the panic case),
/// followers are woken with [`PresenceError::Busy`] instead - accurate
/// enough (something *did* go wrong) without over-claiming a specific
/// cause for a check that never got to finish.
struct LeaderCleanup<'a> {
    inflight: &'a Mutex<HashMap<(String, u64), Arc<PresenceCheckShare>>>,
    key: (String, u64),
    share: Arc<PresenceCheckShare>,
    result: Option<CheckOutcome>,
}

impl Drop for LeaderCleanup<'_> {
    fn drop(&mut self) {
        // No result means the check unwound mid-prompt: the prompt was shown, and it failed.
        let result = self
            .result
            .take()
            .unwrap_or((Err(PresenceError::Busy), Some(Instant::now())));
        *self.share.result.lock().unwrap() = Some(result);
        self.share.done.notify_all();
        self.inflight.lock().unwrap().remove(&self.key);
    }
}

/// The key under which the device's presence check is shared, so concurrent requests - an
/// `unlock` for any profile or a keychain request - make one prompt (issue #897). It cannot
/// collide with a profile name: the server refuses a NUL in any string field of a request
/// (`non_empty_str_field`).
const KEYCHAIN_PRESENCE_KEY: &str = "\0keychain";

/// A presence-gated, TTL-bounded, per-profile secret cache. Presence itself is per device: one
/// check covers every profile (issue #897).
pub struct SecretCache {
    default_ttl: Duration,
    // How long one check serves any profile's `unlock` (see `DEFAULT_PRESENCE_WINDOW`).
    presence_window: Duration,
    // What the agent counts about presence checks, for `status` (issue #897).
    stats: Arc<PresenceStats>,
    verifier: Box<dyn PresenceVerifier>,
    entries: Mutex<HashMap<String, CachedEntry>>,
    generations: Mutex<CacheGenerations>,
    // Presence checks currently running, keyed by the device-level grant (`KEYCHAIN_PRESENCE_KEY`)
    // and the lock epoch - lets a second, concurrent request, for any profile or the keychain,
    // share the one prompt already in flight (do it once, confirm, move on) instead of starting
    // a redundant `evaluatePolicy` of its own, which macOS would cancel the first prompt for
    // (issue #343). The entry is removed as soon as its one real check finishes.
    presence_inflight: Mutex<HashMap<(String, u64), Arc<PresenceCheckShare>>>,
    // Held (via `try_lock`, never a blocking `lock`) for the duration of the *one* leader's real
    // `verify` call. Since every request shares one in-flight check per lock epoch, a second
    // leader can only appear when a lock started a new epoch while the old check was still
    // running; it fails fast with `PresenceError::Busy` rather than queuing, so it never starts a
    // second `evaluatePolicy` that would cancel the first.
    presence_lock: Mutex<()>,
    // When a presence check last succeeded, for any reason. A keychain request is allowed
    // without a new prompt while this is within its window (issue #773).
    last_presence: Mutex<Option<Instant>>,
    // What ended the grant last, until a new check stamps one; only to explain the next prompt.
    grant_ended: Mutex<Option<GrantEnd>>,
    // Bumped by every lock. A presence check that started before a lock must not record itself
    // afterwards, or it would restore the prompt-free access the lock just ended.
    presence_epoch: Arc<AtomicU64>,
    // The agent's own access to the keychain. Only `server.rs` decides what may be asked of it.
    keychain: Box<dyn KeychainBackend>,
}

impl SecretCache {
    /// Builds a cache backed by the real OS presence check.
    pub fn new(ttl: Duration) -> Self {
        Self::with_verifier(ttl, Box::new(SystemPresenceVerifier))
    }

    pub fn with_verifier(ttl: Duration, verifier: Box<dyn PresenceVerifier>) -> Self {
        Self {
            default_ttl: ttl,
            presence_window: DEFAULT_PRESENCE_WINDOW,
            stats: Arc::new(PresenceStats::in_memory()),
            verifier,
            entries: Mutex::new(HashMap::new()),
            generations: Mutex::new(CacheGenerations::new()),
            presence_inflight: Mutex::new(HashMap::new()),
            presence_lock: Mutex::new(()),
            last_presence: Mutex::new(None),
            grant_ended: Mutex::new(None),
            presence_epoch: Arc::new(AtomicU64::new(0)),
            keychain: Box::new(SystemKeychain),
        }
    }

    /// Replaces the keychain this cache hands out (tests use an in-memory one).
    #[cfg(test)]
    pub fn with_keychain(mut self, keychain: Box<dyn KeychainBackend>) -> Self {
        self.keychain = keychain;
        self
    }

    /// Counts presence events into `stats` (the agent passes one that survives restarts).
    pub fn with_stats(mut self, stats: Arc<PresenceStats>) -> Self {
        self.stats = stats;
        self
    }

    /// Uses `window` instead of `DEFAULT_PRESENCE_WINDOW` for `unlock`.
    #[cfg(test)]
    pub fn with_presence_window(mut self, window: Duration) -> Self {
        self.presence_window = window;
        self
    }

    /// How many requests are waiting on a presence check another request opened (tests only).
    #[cfg(test)]
    fn waiting_on_inflight_check(&self) -> usize {
        self.presence_inflight
            .lock()
            .unwrap()
            .values()
            .map(|share| share.followers.load(Ordering::SeqCst))
            .sum()
    }

    /// The presence counters `status` reports.
    pub fn stats(&self) -> &PresenceStats {
        &self.stats
    }

    /// How long a successful presence check keeps a keychain request prompt-free by default.
    pub fn default_window(&self) -> Duration {
        self.default_ttl
    }

    /// The agent's keychain access.
    pub fn keychain(&self) -> &dyn KeychainBackend {
        self.keychain.as_ref()
    }

    /// Lets a keychain request through when a presence check succeeded within `window`, and
    /// otherwise runs one (the OS prompt shows `reason`). Concurrent callers share one prompt.
    pub fn ensure_recent_presence(
        &self,
        reason: &str,
        window: Duration,
    ) -> Result<(), PresenceError> {
        self.ensure_presence("keychain", reason, window).map(|_| ())
    }

    /// The one device-level presence grant (issue #897): every caller, whichever profile or
    /// request it serves, shares `last_presence` and the single check in flight. `source` only
    /// labels the counters.
    fn ensure_presence(
        &self,
        source: &str,
        reason: &str,
        window: Duration,
    ) -> Result<Instant, PresenceError> {
        self.ensure_presence_from(
            self.presence_epoch.load(Ordering::SeqCst),
            source,
            reason,
            window,
        )
    }

    /// [`Self::ensure_presence`] for an operation that began in lock epoch `epoch`. A lock starts a
    /// new epoch, and an operation that began before it is over: it must not go on to open a new
    /// check in the new epoch, or a stale request would restore the grant the lock just ended for
    /// every other request.
    fn ensure_presence_from(
        &self,
        epoch: u64,
        source: &str,
        reason: &str,
        window: Duration,
    ) -> Result<Instant, PresenceError> {
        // A request is only let through on a check it ran itself, or on a grant that is live for
        // its own window: one that joined a check settled from an older grant than its own
        // (shorter) window asks again against that window. A few rounds are always enough, since
        // a round that prompts stamps the grant; if contention still leaves the request without
        // either, it fails closed with `Busy` rather than passing on a grant that is too old.
        //
        // The `Instant` returned is when the check that let the request through happened: a
        // secret cached on the strength of it is aged from that moment, not from the unlock, so
        // reusing a grant never stretches a profile's re-verification deadline.
        for _ in 0..3 {
            if self.presence_epoch.load(Ordering::SeqCst) != epoch {
                return Err(self.refused(PresenceError::Busy, source));
            }
            if let Some(at) = self.grant_time(window) {
                self.stats.record(PresenceEvent::Reused, source);
                return Ok(at);
            }
            let settled = self
                .verify_presence_once(epoch, KEYCHAIN_PRESENCE_KEY, source, reason, window)
                .map_err(|error| self.refused(error, source))?;
            match settled {
                // A prompt (this request's own, or one it joined) just succeeded: that is the
                // check, whatever a lock did to the grant meanwhile.
                Some(checked_at) => return Ok(checked_at),
                None => {
                    // Settled without a prompt of its own: served by the grant, but only if the
                    // grant is live for *this* request's window. Counted here, once accepted, so a
                    // request that has to ask again is never counted as both served and prompted.
                    if let Some(at) = self.grant_time(window) {
                        self.stats.record(PresenceEvent::Reused, source);
                        return Ok(at);
                    }
                }
            }
        }
        Err(self.refused(PresenceError::Busy, source))
    }

    /// Counts a refused request, once, where it leaves `ensure_presence_from`: every `Busy` the
    /// request can end in (a lock overtook it, contention, retries used up, or a check that
    /// refused) passes through here and nowhere else, so none is missed or counted twice.
    fn refused(&self, error: PresenceError, source: &str) -> PresenceError {
        if matches!(error, PresenceError::Busy) {
            self.stats.record(PresenceEvent::Busy, source);
        }
        error
    }

    /// When the last successful presence check happened, if that was within `window`.
    fn grant_time(&self, window: Duration) -> Option<Instant> {
        (*self.last_presence.lock().unwrap()).filter(|at| at.elapsed() <= window)
    }

    /// Forgets that presence was ever verified, so the next keychain request prompts again.
    /// `source` (`lock:<profile>` or `lock:all`) and the client that sent the lock are recorded:
    /// a lock is what makes the next request prompt, and without it nobody can say why one did.
    /// `None` is the agent's own wipe as it exits: it ends the grant like a lock, but no client
    /// sent it, so nothing is recorded.
    fn forget_presence(&self, source: Option<&str>) {
        self.presence_epoch.fetch_add(1, Ordering::SeqCst);
        // Both are written under the `last_presence` guard, which `prompt_cause` also holds while
        // it reads them: a prompt never sees the grant gone without the lock that ended it.
        let mut last = self.last_presence.lock().unwrap();
        *last = None;
        let Some(source) = source else {
            return;
        };
        *self.grant_ended.lock().unwrap() = Some(GrantEnd {
            at: Instant::now(),
            source: source.to_string(),
            client: crate::peer::current(),
        });
        drop(last);
        self.stats.record(PresenceEvent::Locked, source);
    }

    /// Wipes every cached secret and ends the grant; `lock` is what to record it as, if anything.
    fn wipe_all(&self, lock: Option<&str>) {
        let mut generations = self.generations.lock().unwrap();
        generations.invalidate_all();
        self.entries.lock().unwrap().clear();
        self.forget_presence(lock);
    }

    /// The agent's account of why a prompt has to be shown now, for the counters: no check yet,
    /// the last one too old for this request's window, or a lock that ended it.
    fn prompt_cause(&self, window: Duration) -> String {
        let last = self.last_presence.lock().unwrap();
        if let Some(at) = *last {
            return format!(
                "the last check was {}s ago, older than this request's {}s window",
                at.elapsed().as_secs(),
                window.as_secs()
            );
        }
        match self.grant_ended.lock().unwrap().as_ref() {
            Some(end) => format!(
                "after {} from {}, {}s earlier",
                // A profile name can be long; the sentence must stay inside the cap on `why`.
                end.source
                    .chars()
                    .take(crate::presence_stats::MAX_SOURCE_CHARS)
                    .collect::<String>(),
                end.client.as_deref().unwrap_or("an unknown client"),
                end.at.elapsed().as_secs()
            ),
            None => "no successful check since the agent started".to_string(),
        }
    }

    /// Runs the presence check (`reason` is shown to the user) and, only on
    /// success, caches `secret` for `profile` - replacing any prior entry
    /// and (re)starting its TTL clock from now. On failure, nothing is
    /// cached and any prior entry for `profile` is left exactly as it was.
    ///
    /// Presence is per device, not per profile (issue #897): the check goes through
    /// [`Self::ensure_presence`], so an `unlock` for any profile inside `presence_window` of the
    /// last successful check starts no prompt, and concurrent requests for any profile or the
    /// keychain wait on the one check in flight instead of starting a second.
    ///
    /// If a newer `unlock`/`lock`/`lock_all` call starts (and, for
    /// `unlock`, finishes) for this same `profile` while this call's
    /// presence check is still pending, this call's result is discarded
    /// once its (now-stale) presence check completes - it neither commits
    /// its secret nor reports an error, since the presence check itself
    /// may well have succeeded; it was simply superseded (see PR #340
    /// review, and [`CacheGenerations`]'s docs for why this can happen at
    /// all).
    pub fn unlock(
        &self,
        profile: &str,
        reason: &str,
        secret: Vec<u8>,
        ttl: Option<Duration>,
    ) -> Result<(), PresenceError> {
        // Wrap `secret` before verifying, not after: `LockedSecret::new`
        // takes ownership immediately, so on a `verify` failure (denial,
        // timeout, or an unsupported platform) the early return below
        // drops `locked_secret` - zeroing it via `Drop` - instead of
        // returning early on the bare `Vec<u8>`, whose bytes would
        // otherwise be freed unzeroed straight out of `unlock`'s caller
        // (see PR #340 review).
        let locked_secret = LockedSecret::new(secret);
        // The lock epoch this unlock began in, taken before anything else: a lock after this point
        // ends the operation (see `ensure_presence_from`).
        let began_in = self.presence_epoch.load(Ordering::SeqCst);
        let generation = self.generations.lock().unwrap().begin(profile);
        let ttl = ttl.unwrap_or(self.default_ttl);
        // A profile that asks to be re-verified sooner than the device window (`token_reverify_after`
        // of 5 minutes, say) is never let through on an older check than that: its own re-check
        // interval is the stricter limit.
        let window = self.presence_window.min(ttl);
        // The secret is aged from the check that let this unlock through, which may be older than
        // this call when a live grant was reused.
        let checked_at =
            self.ensure_presence_from(began_in, &format!("unlock:{profile}"), reason, window)?;
        // `generations` is held across *both* the `is_current` check and
        // the `entries` insert below, not just the check - `lock`/
        // `lock_all` take this same lock before touching `entries`
        // themselves, so holding it here too closes the window where a
        // `lock`/`lock_all` that starts and finishes strictly between
        // "checked current" and "inserted" would otherwise let this
        // now-stale `unlock` re-cache a secret an operator was just told
        // was wiped (see PR #341 review).
        let generations = self.generations.lock().unwrap();
        if !generations.is_current(profile, generation) {
            // Superseded while `verify` was pending - `locked_secret` is
            // dropped (and zeroed) here without ever being committed.
            return Ok(());
        }
        self.entries.lock().unwrap().insert(
            profile.to_string(),
            CachedEntry {
                secret: locked_secret,
                ttl,
                verified_at: checked_at,
            },
        );
        Ok(())
    }

    /// Returns a handle to the cached secret for `profile` if it exists
    /// and is still within `ttl`. An entry older than `ttl` is wiped
    /// (zeroed + `munlock`ed via `LockedSecret`'s `Drop`) and reported as
    /// absent - this cache never serves a secret past its own TTL,
    /// regardless of how recently the OS itself would still honor a cached
    /// Touch ID result. The returned [`SecretHandle`] is itself
    /// `mlock`ed/zeroed-on-drop, so the copy handed to the caller is wiped
    /// exactly like the one still resident in the cache, rather than
    /// leaking an unprotected second copy on the heap (see PR #340
    /// review).
    /// Lists every profile with a still-live (non-expired) cached secret -
    /// backs `status`'s `cached_profiles` field. Expired entries are wiped
    /// as a side effect of checking them here, same as [`Self::get`],
    /// rather than reported as live and then silently expiring the moment
    /// a caller actually tries to [`Self::get`] them.
    pub fn cached_profiles(&self) -> Vec<String> {
        let mut entries = self.entries.lock().unwrap();
        let expired: Vec<String> = entries
            .iter()
            .filter(|(_, entry)| entry.verified_at.elapsed() > entry.ttl)
            .map(|(profile, _)| profile.clone())
            .collect();
        for profile in &expired {
            entries.remove(profile);
        }
        let mut profiles: Vec<String> = entries.keys().cloned().collect();
        profiles.sort();
        profiles
    }

    pub fn get(&self, profile: &str) -> Option<SecretHandle> {
        let mut entries = self.entries.lock().unwrap();
        let is_expired = entries
            .get(profile)
            .map(|entry| entry.verified_at.elapsed() > entry.ttl)?;
        if is_expired {
            entries.remove(profile);
            return None;
        }
        entries
            .get(profile)
            .map(|entry| SecretHandle(LockedSecret::new(entry.secret.as_slice().to_vec())))
    }

    /// Swaps the secret of a profile's live entry for `secret`, only if the entry still holds
    /// `expected`, and without a presence check.
    ///
    /// For a caller that has just written new bytes to the keychain (a silent token refresh) and
    /// would otherwise leave the cache serving the old ones. It is a compare-and-swap, so it can
    /// only *update what the caller saw*: with no live entry, or one whose bytes differ from
    /// `expected` (another writer got in first, or a logout and a new sign-in replaced the entry),
    /// it does nothing and says so, and the caller re-reads. It cannot put a secret in the cache
    /// without the presence check `unlock` does. The entry keeps its original `verified_at` and
    /// `ttl`, so a replace never renews the presence window or the secret's lifetime. A newer
    /// generation is recorded under the same lock, so an `unlock` still waiting on its own
    /// presence check cannot commit its older bytes over this one.
    ///
    /// Returns whether the entry was replaced.
    pub fn replace(&self, profile: &str, expected: &[u8], secret: Vec<u8>) -> bool {
        let locked_secret = LockedSecret::new(secret);
        let mut generations = self.generations.lock().unwrap();
        let mut entries = self.entries.lock().unwrap();
        let Some(entry) = entries.get_mut(profile) else {
            return false;
        };
        if entry.verified_at.elapsed() > entry.ttl || entry.secret.as_slice() != expected {
            return false;
        }
        generations.begin(profile);
        entry.secret = locked_secret;
        true
    }

    /// Wipes exactly one profile's cached secret, if any. Also bumps its
    /// generation *before* removing it - and holds `generations` locked
    /// across both steps - so a still-pending `unlock` for the same
    /// profile can never commit either before or after this call (see
    /// [`CacheGenerations`]'s docs and the race this closes in
    /// [`Self::unlock`]'s own docs).
    pub fn lock(&self, profile: &str) {
        let mut generations = self.generations.lock().unwrap();
        generations.begin(profile);
        self.entries.lock().unwrap().remove(profile);
        // An explicit lock also ends prompt-free keychain access.
        self.forget_presence(Some(&format!("lock:{profile}")));
    }

    /// Wipes every cached secret - backs the daemon-wide `lock` command.
    /// Also bumps every profile's generation (see
    /// [`CacheGenerations::invalidate_all`]) while `generations` stays
    /// locked across both steps, so no `unlock` in flight for any profile
    /// can commit either before or after this call.
    pub fn lock_all(&self) {
        self.wipe_all(Some("lock:all"));
    }

    /// The agent's own wipe as it exits. Same effect as [`Self::lock_all`], but not a lock a
    /// client sent, so it is not recorded as one.
    pub fn wipe_for_exit(&self) {
        self.wipe_all(None);
    }

    /// Whether `profile` currently has *any* cached entry, expired or not -
    /// for tests only; production callers must go through [`Self::get`] so
    /// TTL expiry is always honored.
    #[cfg(test)]
    fn is_cached(&self, profile: &str) -> bool {
        self.entries.lock().unwrap().contains_key(profile)
    }

    /// Runs the device's presence check exactly once even if several requests arrive
    /// concurrently: the first caller in becomes the "leader" and actually runs
    /// `verifier.verify`; every other concurrent caller in the same lock epoch is a "follower"
    /// that blocks on the leader's own result and reuses it verbatim, rather than starting a
    /// second, redundant prompt (issue #343). There is never more than one real `evaluatePolicy`
    /// in flight, and a follower never waits any longer than the one real check takes (bounded by
    /// [`crate::presence::PRESENCE_TIMEOUT`], which the client's `unlock` timeout covers).
    ///
    /// `key` is what checks are shared by (every caller passes `KEYCHAIN_PRESENCE_KEY`, so the
    /// grant is device-wide) and `source` only labels the counters. A leader that finds another
    /// leader running (possible only after a lock started a new epoch mid-check) never queues:
    /// `presence_lock` is only ever `try_lock`ed, so it fails fast with [`PresenceError::Busy`]
    /// instead of waiting an unbounded amount of time (see PR review on #343's fix).
    fn verify_presence_once(
        &self,
        epoch: u64,
        profile: &str,
        source: &str,
        reason: &str,
        window: Duration,
    ) -> Result<Option<Instant>, PresenceError> {
        // A check is shared only within one epoch: a request that starts after a lock must not
        // ride on a check that began before it, or it would inherit access the lock ended.
        // `epoch` is the one the operation began in, handed down from `unlock`/`ensure_presence`
        // and never read again here: reading it here would let an operation a lock overtook pick
        // up the new epoch, prompt, and restore the grant the lock just ended.
        if self.presence_epoch.load(Ordering::SeqCst) != epoch {
            return Err(PresenceError::Busy);
        }
        let key = (profile.to_string(), epoch);
        let share = {
            let mut inflight = self.presence_inflight.lock().unwrap();
            if let Some(existing) = inflight.get(&key) {
                (Arc::clone(existing), false)
            } else {
                let share = Arc::new(PresenceCheckShare {
                    result: Mutex::new(None),
                    done: Condvar::new(),
                    followers: AtomicUsize::new(0),
                });
                inflight.insert(key.clone(), Arc::clone(&share));
                (share, true)
            }
        };
        let (share, is_leader) = share;

        if !is_leader {
            share.followers.fetch_add(1, Ordering::SeqCst);
            let mut result = share.result.lock().unwrap();
            while result.is_none() {
                result = share.done.wait(result).unwrap();
            }
            // Nobody was asked on this request's behalf. If the leader really showed a prompt, this
            // request took its result, whatever that was (the leader counts the outcome itself).
            // If the leader only found the grant live, `ensure_presence` decides whether that
            // serves this request.
            let (outcome, prompted_at) = result.clone().unwrap();
            // A result that has gone stale for this request's own window by the time it wakes (a
            // suspend, or a very short window) does not serve it: it falls through to the grant
            // check and, finding none live, asks again.
            let prompted_at = prompted_at.filter(|at| outcome.is_err() || at.elapsed() <= window);
            if prompted_at.is_some() {
                self.stats.record(PresenceEvent::Shared, source);
            }
            return outcome.map(|()| prompted_at);
        }

        // `cleanup` finalizes `share` (and removes the device's
        // `presence_inflight` entry) exactly once, whether `verify` below
        // returns normally or panics - see [`LeaderCleanup`]'s docs.
        let mut cleanup = LeaderCleanup {
            inflight: &self.presence_inflight,
            key,
            share: Arc::clone(&share),
            result: None,
        };

        // The caller looked at the grant before it became leader, and another request may have
        // finished its check and left the in-flight map in between. A new leader therefore looks
        // again, now that it holds the leader seat: a grant stamped by that finished check is
        // always visible here, because a check stamps `last_presence` before it leaves the map.
        if self.grant_time(window).is_some() {
            cleanup.result = Some((Ok(()), None));
            return Ok(None);
        }

        // A lock may have landed while this request was becoming leader: it is then over, and must
        // not show a prompt on behalf of an epoch that has ended. (A prompt already open is
        // different: it cannot be taken back, but it stamps the grant only if its epoch is still
        // current, below.)
        if self.presence_epoch.load(Ordering::SeqCst) != epoch {
            cleanup.result = Some((Err(PresenceError::Busy), None));
            return Err(PresenceError::Busy);
        }

        // Only the leader ever calls the real verifier - and only if no
        // leader from an earlier lock epoch is still running one; see this
        // method's docs for why this is `try_lock`, not `lock`.
        let why = self.prompt_cause(window);
        let (result, prompted_at) = match self.presence_lock.try_lock() {
            Ok(_guard) => {
                let (result, at) = self.run_prompt(source, reason, &why);
                (result, Some(at))
            }
            Err(std::sync::TryLockError::WouldBlock) => (Err(PresenceError::Busy), None),
            Err(std::sync::TryLockError::Poisoned(poisoned)) => {
                // A prior presence check panicked while holding this
                // lock - `std::sync::Mutex` poisoning is otherwise
                // permanent, which would wedge *every future* `unlock`
                // behind `Busy` forever (see PR review on #343's fix).
                // That panic says nothing about whether *this* check can
                // succeed, so reclaim the guard (keeping it held for the
                // duration of `verify`, same as the non-poisoned path) and
                // proceed normally instead of treating poisoning as a
                // lasting condition.
                let _guard = poisoned.into_inner();
                let (result, at) = self.run_prompt(source, reason, &why);
                (result, Some(at))
            }
        };
        // The time of the check itself, taken by the one caller that ran it as its verifier
        // returned (a caller that shared the result would otherwise stamp a later moment).
        if let (Ok(()), Some(checked_at)) = (&result, prompted_at) {
            let mut last = self.last_presence.lock().unwrap();
            // Under the same lock `forget_presence` clears it with, so a lock cannot slip in
            // between this check and the write.
            if self.presence_epoch.load(Ordering::SeqCst) == epoch {
                *last = Some(checked_at);
                // A grant exists again: whatever ended the last one is no longer why.
                *self.grant_ended.lock().unwrap() = None;
            }
        }
        cleanup.result = Some((result.clone(), prompted_at));
        // `Some`: this very call ran the prompt, so it needs no further look at the grant.
        result.map(|()| prompted_at)
    }

    /// Shows the real prompt, with the counters told when it opens and, should the verifier
    /// panic, that it was cut short (so `status` never shows a prompt open that is not).
    fn run_prompt(
        &self,
        source: &str,
        reason: &str,
        why: &str,
    ) -> (Result<(), PresenceError>, Instant) {
        self.stats.prompt_started(source, Some(why));
        let mut open = OpenPrompt {
            stats: &self.stats,
            armed: true,
        };
        let result = self.verifier.verify(reason);
        // Taken as the verifier returns, before the outcome is written: a slow stats write must
        // not age the check.
        let checked_at = Instant::now();
        open.armed = false;
        // Counted here, while the caller still holds `presence_lock`: once it is released a lock
        // can start a new epoch and a new prompt, and this outcome must not consume that prompt's
        // open marker.
        self.stats.record(
            match &result {
                Ok(()) => PresenceEvent::Fresh,
                Err(PresenceError::TimedOut) => PresenceEvent::TimedOut,
                Err(_) => PresenceEvent::Denied,
            },
            source,
        );
        (result, checked_at)
    }
}

/// Closes the counters' open prompt if the check that opened it unwinds instead of answering.
struct OpenPrompt<'a> {
    stats: &'a PresenceStats,
    armed: bool,
}

impl Drop for OpenPrompt<'_> {
    fn drop(&mut self) {
        if self.armed {
            self.stats.prompt_abandoned();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::presence::tests::FakePresenceVerifier;
    use std::thread;

    #[test]
    fn concurrent_unlocks_for_the_same_profile_share_one_presence_check() {
        use crate::presence::tests::GatedPresenceVerifier;
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::Arc;

        /// Wraps `GatedPresenceVerifier` (whose first call blocks until
        /// released) to also count how many times `verify` is actually
        /// entered - proving a concurrent, same-profile `unlock` never
        /// triggers its own redundant presence check (issue #343).
        struct CountingVerifier {
            inner: GatedPresenceVerifier,
            calls: Arc<AtomicUsize>,
        }

        impl PresenceVerifier for CountingVerifier {
            fn verify(&self, reason: &str) -> Result<(), PresenceError> {
                self.calls.fetch_add(1, Ordering::SeqCst);
                self.inner.verify(reason)
            }
        }

        let calls = Arc::new(AtomicUsize::new(0));
        let (gated, release) = GatedPresenceVerifier::new();
        let verifier = CountingVerifier {
            inner: gated,
            calls: Arc::clone(&calls),
        };
        let cache = Arc::new(SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(verifier),
        ));

        let leader_cache = Arc::clone(&cache);
        let leader =
            thread::spawn(move || leader_cache.unlock("work", "unlock", b"secret".to_vec(), None));

        // Best-effort: give the leader time to enter `verify` (and block on
        // the gate) before the follower starts - see the sibling tests
        // above for why this is only best-effort, not a strict guarantee.
        thread::sleep(Duration::from_millis(50));

        let follower_cache = Arc::clone(&cache);
        let follower = thread::spawn(move || {
            follower_cache.unlock("work", "unlock", b"secret".to_vec(), None)
        });

        thread::sleep(Duration::from_millis(50));
        release.send(()).unwrap();

        leader.join().unwrap().unwrap();
        follower.join().unwrap().unwrap();

        assert_eq!(
            calls.load(Ordering::SeqCst),
            1,
            "a concurrent unlock for the same profile must not start its own presence check"
        );
        assert_eq!(cache.get("work").as_deref(), Some(b"secret".as_slice()));
    }

    #[test]
    fn concurrent_unlocks_for_the_same_profile_share_a_denied_presence_result() {
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::sync::mpsc;
        use std::sync::Arc;

        /// Like `GatedPresenceVerifier`, but the first call returns a
        /// caller-supplied `Err` once released, instead of always
        /// `Ok(())` - proves a follower reuses the leader's *failure*,
        /// not just its success (see PR review on #343's fix: a follower
        /// that ignored the shared result and returned `Ok(())`
        /// unconditionally would still pass a success-only assertion).
        struct GatedDenyingVerifier {
            release: Mutex<Option<mpsc::Receiver<()>>>,
            first_call_started: AtomicBool,
        }

        impl GatedDenyingVerifier {
            fn new() -> (Self, mpsc::Sender<()>) {
                let (sender, receiver) = mpsc::channel();
                (
                    Self {
                        release: Mutex::new(Some(receiver)),
                        first_call_started: AtomicBool::new(false),
                    },
                    sender,
                )
            }
        }

        impl PresenceVerifier for GatedDenyingVerifier {
            fn verify(&self, _reason: &str) -> Result<(), PresenceError> {
                let is_first_call = !self.first_call_started.swap(true, Ordering::SeqCst);
                if is_first_call {
                    if let Some(receiver) = self.release.lock().unwrap().take() {
                        let _ = receiver.recv();
                    }
                }
                Err(PresenceError::Denied("wrong password".to_string()))
            }
        }

        let (verifier, release) = GatedDenyingVerifier::new();
        let cache = Arc::new(SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(verifier),
        ));

        let leader_cache = Arc::clone(&cache);
        let leader =
            thread::spawn(move || leader_cache.unlock("work", "unlock", b"secret".to_vec(), None));

        thread::sleep(Duration::from_millis(50));

        let follower_cache = Arc::clone(&cache);
        let follower = thread::spawn(move || {
            follower_cache.unlock("work", "unlock", b"secret".to_vec(), None)
        });

        thread::sleep(Duration::from_millis(50));
        release.send(()).unwrap();

        let expected = Err(PresenceError::Denied("wrong password".to_string()));
        assert_eq!(leader.join().unwrap(), expected);
        assert_eq!(follower.join().unwrap(), expected);
        assert!(cache.get("work").is_none());
    }

    #[test]
    fn a_different_profiles_unlock_shares_the_check_already_in_flight() {
        use crate::presence::tests::GatedPresenceVerifier;
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::sync::mpsc;
        use std::sync::Arc;

        /// Wraps `GatedPresenceVerifier` to also signal, via `entered`,
        /// the exact moment `verify` is actually entered (and
        /// `presence_lock` is therefore held) - a deterministic
        /// happens-before instead of a fixed sleep, so "work" is
        /// guaranteed to have already become leader before "home" tries
        /// to unlock (see PR #345 review: a losing race would otherwise
        /// make *this test* the one blocked on `GatedPresenceVerifier`'s
        /// gate).
        struct SignalingVerifier {
            inner: GatedPresenceVerifier,
            entered: Arc<AtomicBool>,
            prompts: Arc<std::sync::atomic::AtomicUsize>,
        }

        impl PresenceVerifier for SignalingVerifier {
            fn verify(&self, reason: &str) -> Result<(), PresenceError> {
                self.prompts.fetch_add(1, Ordering::SeqCst);
                self.entered.store(true, Ordering::SeqCst);
                self.inner.verify(reason)
            }
        }

        let entered = Arc::new(AtomicBool::new(false));
        let prompts = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let (gated, release) = GatedPresenceVerifier::new();
        let verifier = SignalingVerifier {
            inner: gated,
            entered: Arc::clone(&entered),
            prompts: Arc::clone(&prompts),
        };
        let cache = Arc::new(SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(verifier),
        ));

        let work_cache = Arc::clone(&cache);
        let work_unlock = thread::spawn(move || {
            work_cache.unlock("work", "unlock", b"work-secret".to_vec(), None)
        });

        let deadline = Instant::now() + Duration::from_secs(5);
        while !entered.load(Ordering::SeqCst) {
            assert!(
                Instant::now() < deadline,
                "work's presence check never started"
            );
            thread::sleep(Duration::from_millis(1));
        }

        // A concurrent unlock for a *different* profile does not start a second prompt and is not
        // turned away: the device-level grant (issue #897) makes it wait on the check already
        // open and take its result. It runs on its own thread so a regression that blocks it
        // forever shows up as a clean assertion failure, not a hung test.
        let home_cache = Arc::clone(&cache);
        let (home_tx, home_rx) = mpsc::channel();
        thread::spawn(move || {
            let _ =
                home_tx.send(home_cache.unlock("home", "unlock", b"home-secret".to_vec(), None));
        });
        // Release the prompt only once "home" has really joined it, so this proves the join and
        // does not depend on thread timing.
        let joined_by = Instant::now() + Duration::from_secs(5);
        while cache.waiting_on_inflight_check() == 0 {
            assert!(
                Instant::now() < joined_by,
                "home's unlock never joined the check in flight"
            );
            thread::sleep(Duration::from_millis(1));
        }
        assert!(
            home_rx.try_recv().is_err(),
            "home must still be waiting on the prompt"
        );
        // The prompt is open right now, and status says so before anyone has answered it.
        assert!(cache.stats().summary()["prompt_open_since"].is_number());

        release.send(()).unwrap();
        work_unlock.join().unwrap().unwrap();
        let home_result = home_rx
            .recv_timeout(Duration::from_secs(5))
            .expect("a different profile's unlock must finish once the shared check does");
        assert_eq!(home_result, Ok(()));

        assert_eq!(
            cache.get("work").as_deref(),
            Some(b"work-secret".as_slice())
        );
        assert_eq!(
            cache.get("home").as_deref(),
            Some(b"home-secret".as_slice())
        );
        assert_eq!(prompts.load(Ordering::SeqCst), 1);
        // The waiting request is counted as having shared the prompt, and only one was shown.
        let summary = cache.stats().summary();
        assert_eq!(summary["totals"]["shared"], 1);
        assert_eq!(summary["totals"]["fresh"], 1);
    }

    #[test]
    fn a_second_profile_unlocked_inside_the_window_does_not_prompt_again() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));

        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        cache
            .unlock("commons", "unlock", b"c".to_vec(), None)
            .unwrap();
        cache
            .unlock("personal", "unlock", b"p".to_vec(), None)
            .unwrap();

        assert_eq!(verifier.reasons_seen().len(), 1);
        assert_eq!(cache.get("commons").as_deref(), Some(b"c".as_slice()));
        let summary = cache.stats().summary();
        assert_eq!(summary["totals"]["fresh"], 1);
        assert_eq!(summary["totals"]["reused"], 2);
    }

    #[test]
    fn a_profile_that_reverifies_sooner_than_the_window_is_never_let_through_on_an_older_check() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        let short = Some(Duration::from_millis(50));

        // The device window is 15 minutes, but this profile asks to be re-verified every 50 ms.
        cache
            .unlock("work", "unlock", b"a".to_vec(), short)
            .unwrap();
        thread::sleep(Duration::from_millis(120));
        cache
            .unlock("work", "unlock", b"b".to_vec(), short)
            .unwrap();

        assert_eq!(verifier.reasons_seen().len(), 2);
    }

    #[test]
    fn the_same_profile_unlocking_again_inside_the_window_does_not_prompt() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));

        cache.unlock("work", "unlock", b"a".to_vec(), None).unwrap();
        cache.unlock("work", "unlock", b"b".to_vec(), None).unwrap();

        assert_eq!(verifier.reasons_seen().len(), 1);
        assert_eq!(cache.get("work").as_deref(), Some(b"b".as_slice()));
    }

    #[test]
    fn a_leader_that_finds_the_grant_already_live_does_not_prompt_again() {
        // The interleaving Copilot described on #899: a request read an expired grant, was
        // descheduled, and became leader only after another request had finished its check and
        // left the in-flight map. Calling the leader path directly is that moment.
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        assert_eq!(verifier.reasons_seen().len(), 1);

        let result = cache.verify_presence_once(
            cache.presence_epoch.load(Ordering::SeqCst),
            KEYCHAIN_PRESENCE_KEY,
            "unlock:commons",
            "unlock",
            Duration::from_secs(60),
        );

        // `None`: this call did not run the prompt itself, it found the grant already live.
        assert_eq!(result, Ok(None));
        assert_eq!(verifier.reasons_seen().len(), 1, "no second prompt");
        // Counting it as served by the grant is `ensure_presence`'s job, once it has checked the
        // grant against the request's own window.
        let summary = cache.stats().summary();
        assert_eq!(summary["totals"]["fresh"], 1);
        assert_eq!(summary["totals"]["reused"], 0);
    }

    #[test]
    fn a_leader_does_not_extend_the_grant_when_it_only_found_it_live() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        let stamped = cache.last_presence.lock().unwrap().unwrap();

        thread::sleep(Duration::from_millis(5));
        cache
            .verify_presence_once(
                cache.presence_epoch.load(Ordering::SeqCst),
                KEYCHAIN_PRESENCE_KEY,
                "keychain",
                "r",
                Duration::from_secs(60),
            )
            .unwrap();

        assert_eq!(cache.last_presence.lock().unwrap().unwrap(), stamped);
    }

    #[test]
    fn a_request_with_a_stricter_window_than_the_grants_age_prompts_again() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        thread::sleep(Duration::from_millis(30));

        // The grant is 30 ms old: live for a 15-minute window, too old for a 5 ms one.
        cache
            .ensure_presence("keychain", "read", Duration::from_millis(5))
            .unwrap();

        assert_eq!(verifier.reasons_seen().len(), 2);
    }

    #[test]
    fn a_reused_grant_does_not_stretch_the_secrets_ttl() {
        // A profile that re-verifies every 3 s: a second unlock reuses the grant (it is live for
        // the profile's own window), so the secret is aged from the check, not the unlock. The
        // margins are wide on purpose: sleeps only ever overshoot, and the one that could break
        // the test (the first, which must stay under 3 s) has 1.5 s to spare.
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        let ttl = Some(Duration::from_secs(3));
        cache.unlock("work", "unlock", b"a".to_vec(), ttl).unwrap();
        thread::sleep(Duration::from_millis(1500));
        cache.unlock("work", "unlock", b"b".to_vec(), ttl).unwrap();
        assert_eq!(verifier.reasons_seen().len(), 1, "the grant was reused");
        thread::sleep(Duration::from_millis(2000));

        // 3.5 s after the one real check: past the profile's 3 s, although only 2 s after the
        // second unlock.
        assert!(cache.get("work").is_none());
    }

    #[test]
    fn a_request_that_joined_a_leader_who_found_the_grant_live_is_not_counted_as_shared() {
        use std::sync::atomic::AtomicUsize;
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        // A leader that settled from a live grant, without a prompt, with a follower already
        // waiting on it.
        let share = Arc::new(PresenceCheckShare {
            result: Mutex::new(Some((Ok(()), None))),
            done: Condvar::new(),
            followers: AtomicUsize::new(0),
        });
        let epoch = cache.presence_epoch.load(Ordering::SeqCst);
        cache
            .presence_inflight
            .lock()
            .unwrap()
            .insert((KEYCHAIN_PRESENCE_KEY.to_string(), epoch), share);

        let joined = cache.verify_presence_once(
            cache.presence_epoch.load(Ordering::SeqCst),
            KEYCHAIN_PRESENCE_KEY,
            "unlock:commons",
            "unlock",
            Duration::from_secs(60),
        );

        assert_eq!(joined, Ok(None));
        let summary = cache.stats().summary();
        assert_eq!(summary["totals"]["shared"], 0, "no prompt was waited on");
        assert_eq!(verifier.reasons_seen().len(), 0);
    }

    #[test]
    fn a_prompts_outcome_is_counted_before_the_prompt_lock_is_released() {
        // `run_prompt` is what runs under `presence_lock`; its outcome must already be counted
        // and the open marker cleared when it returns, so nothing can slip in between.
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));

        cache.run_prompt("unlock:work", "unlock", "test").0.unwrap();

        let summary = cache.stats().summary();
        assert_eq!(summary["totals"]["fresh"], 1);
        assert!(summary["prompt_open_since"].is_null());
    }

    #[test]
    fn a_request_is_not_counted_as_served_by_a_grant_that_is_too_old_for_its_window() {
        use std::sync::atomic::AtomicUsize;
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        thread::sleep(Duration::from_millis(30));
        // A leader settled from the grant without a prompt, and stays in the map: every round of
        // the request below joins it. The grant is 30 ms old, too old for the request's 5 ms.
        let epoch = cache.presence_epoch.load(Ordering::SeqCst);
        cache.presence_inflight.lock().unwrap().insert(
            (KEYCHAIN_PRESENCE_KEY.to_string(), epoch),
            Arc::new(PresenceCheckShare {
                result: Mutex::new(Some((Ok(()), None))),
                done: Condvar::new(),
                followers: AtomicUsize::new(0),
            }),
        );

        let result = cache.ensure_presence("keychain", "read", Duration::from_millis(5));

        // It fails closed instead of passing on a grant that is too old, and it is not counted as
        // served by that grant.
        assert_eq!(result, Err(PresenceError::Busy));
        let summary = cache.stats().summary();
        assert_eq!(summary["totals"]["reused"], 0);
        assert_eq!(summary["totals"]["shared"], 0);
    }

    #[test]
    fn a_request_that_joined_a_prompt_which_succeeded_does_not_start_a_second_after_a_lock() {
        use std::sync::atomic::AtomicUsize;
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        // A prompt that succeeded, which a request had joined, and then a lock cleared the grant
        // (nothing stamped `last_presence`) before the follower woke.
        let epoch = cache.presence_epoch.load(Ordering::SeqCst);
        cache.presence_inflight.lock().unwrap().insert(
            (KEYCHAIN_PRESENCE_KEY.to_string(), epoch),
            Arc::new(PresenceCheckShare {
                result: Mutex::new(Some((Ok(()), Some(Instant::now())))),
                done: Condvar::new(),
                followers: AtomicUsize::new(0),
            }),
        );
        assert!(cache.last_presence.lock().unwrap().is_none());

        let result = cache.ensure_presence("unlock:work", "unlock", Duration::from_secs(60));

        assert!(result.is_ok());
        assert_eq!(
            verifier.reasons_seen().len(),
            0,
            "no second prompt after the lock"
        );
        assert_eq!(cache.stats().summary()["totals"]["shared"], 1);
    }

    #[test]
    fn an_operation_a_lock_overtook_does_not_open_a_new_check_in_the_new_epoch() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        // An operation that began, then a lock ended the epoch it began in.
        let began_in = cache.presence_epoch.load(Ordering::SeqCst);
        cache.lock_all();

        let result =
            cache.ensure_presence_from(began_in, "unlock:work", "unlock", Duration::from_secs(60));

        assert_eq!(result, Err(PresenceError::Busy));
        assert!(
            verifier.reasons_seen().is_empty(),
            "no prompt for a stale operation"
        );
        assert!(
            cache.last_presence.lock().unwrap().is_none(),
            "the grant was not restored"
        );
    }

    #[test]
    fn a_lock_between_the_epoch_check_and_the_leader_seat_does_not_let_a_stale_operation_prompt() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        // The operation read its epoch, then a lock landed before it reached the check itself:
        // the exact gap between `ensure_presence_from`'s epoch test and `verify_presence_once`.
        let began_in = cache.presence_epoch.load(Ordering::SeqCst);
        cache.lock_all();

        let result = cache.verify_presence_once(
            began_in,
            KEYCHAIN_PRESENCE_KEY,
            "unlock:work",
            "unlock",
            Duration::from_secs(60),
        );

        assert_eq!(result, Err(PresenceError::Busy));
        assert!(
            verifier.reasons_seen().is_empty(),
            "no prompt for a stale operation"
        );
        assert!(
            cache.last_presence.lock().unwrap().is_none(),
            "the grant was not restored"
        );
        assert!(cache.presence_inflight.lock().unwrap().is_empty());
    }

    #[test]
    fn an_unlock_after_the_window_prompts_again() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()))
            .with_presence_window(Duration::from_millis(50));

        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        thread::sleep(Duration::from_millis(120));
        cache
            .unlock("commons", "unlock", b"c".to_vec(), None)
            .unwrap();

        assert_eq!(verifier.reasons_seen().len(), 2);
        assert_eq!(cache.stats().summary()["totals"]["fresh"], 2);
    }

    #[test]
    fn a_lock_ends_the_device_grant_for_every_profile() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));

        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        cache.lock("work");
        cache
            .unlock("commons", "unlock", b"c".to_vec(), None)
            .unwrap();

        assert_eq!(verifier.reasons_seen().len(), 2);
    }

    #[test]
    fn a_denied_check_is_counted_and_opens_no_grant() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Err(
            PresenceError::Denied("no".to_string()),
        )));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));

        assert!(cache.unlock("work", "unlock", b"w".to_vec(), None).is_err());
        assert!(cache
            .unlock("commons", "unlock", b"c".to_vec(), None)
            .is_err());

        assert_eq!(verifier.reasons_seen().len(), 2);
        let summary = cache.stats().summary();
        assert_eq!(summary["totals"]["denied"], 2);
        assert_eq!(summary["totals"]["fresh"], 0);
    }

    #[test]
    fn a_presence_check_panic_does_not_permanently_wedge_the_cache() {
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::sync::Arc;

        /// Panics on its first call (as a leader's real `verify` might,
        /// e.g. an FFI failure), then behaves normally - proving neither
        /// the panic-poisoned `presence_lock` nor an orphaned
        /// `presence_inflight` entry wedges *later* unlocks, for this or
        /// any other profile (see PR #345 review).
        struct PanicOnceVerifier {
            panicked: AtomicBool,
        }

        impl PresenceVerifier for PanicOnceVerifier {
            fn verify(&self, _reason: &str) -> Result<(), PresenceError> {
                if !self.panicked.swap(true, Ordering::SeqCst) {
                    panic!("simulated presence-check failure");
                }
                Ok(())
            }
        }

        let cache = Arc::new(SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(PanicOnceVerifier {
                panicked: AtomicBool::new(false),
            }),
        ));

        let panicking_cache = Arc::clone(&cache);
        let leader = thread::spawn(move || {
            panicking_cache.unlock("work", "unlock", b"first".to_vec(), None)
        });
        assert!(
            leader.join().is_err(),
            "the leader's own panic should propagate to its own caller"
        );

        // A later unlock, for the *same* profile the panic happened on,
        // must neither hang (an orphaned `presence_inflight` entry would
        // leave a same-profile follower waiting forever) nor be
        // permanently denied (a poisoned `presence_lock` would otherwise
        // fail every future unlock, for every profile, with `Busy`).
        // The prompt the panic cut short is not left showing as open, and it is counted.
        let after_panic = cache.stats().summary();
        assert!(after_panic["prompt_open_since"].is_null());
        assert_eq!(after_panic["totals"]["interrupted"], 1);

        let result = cache.unlock("work", "unlock", b"second".to_vec(), None);
        assert_eq!(result, Ok(()));
        assert_eq!(cache.get("work").as_deref(), Some(b"second".as_slice()));
    }

    fn cache_with(result: Result<(), PresenceError>, ttl: Duration) -> SecretCache {
        SecretCache::with_verifier(ttl, Box::new(FakePresenceVerifier::always(result)))
    }

    #[test]
    fn a_slow_unlock_does_not_overwrite_a_secret_committed_by_a_newer_unlock() {
        use crate::presence::tests::GatedPresenceVerifier;
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::sync::Arc;

        /// Wraps `GatedPresenceVerifier` to signal, via `entered`, the
        /// exact moment `verify` is entered - which only happens after
        /// `unlock` has already recorded its generation (see
        /// `SecretCache::unlock`). A fixed sleep here previously let
        /// `fresh_unlock` start (and possibly record its generation)
        /// before `slow_unlock` did, defeating the very ordering this
        /// test exists to check (see PR #345 review).
        struct SignalingVerifier {
            inner: GatedPresenceVerifier,
            entered: Arc<AtomicBool>,
        }

        impl PresenceVerifier for SignalingVerifier {
            fn verify(&self, reason: &str) -> Result<(), PresenceError> {
                self.entered.store(true, Ordering::SeqCst);
                self.inner.verify(reason)
            }
        }

        let entered = Arc::new(AtomicBool::new(false));
        let (gated, release) = GatedPresenceVerifier::new();
        let verifier = SignalingVerifier {
            inner: gated,
            entered: Arc::clone(&entered),
        };
        let cache = Arc::new(SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(verifier),
        ));

        let slow_cache = Arc::clone(&cache);
        let slow_unlock =
            thread::spawn(move || slow_cache.unlock("work", "unlock", b"stale".to_vec(), None));

        let deadline = Instant::now() + Duration::from_secs(5);
        while !entered.load(Ordering::SeqCst) {
            assert!(
                Instant::now() < deadline,
                "the slow unlock's presence check never started"
            );
            thread::sleep(Duration::from_millis(1));
        }

        // Also on its own thread, not the main one: a concurrent unlock
        // for the *same* profile now shares the one presence check already
        // in flight (see `SecretCache::verify_presence_once`) rather than
        // running its own, so it blocks until `release` fires too - only
        // the *order the two calls began* (captured by `generations`
        // before either one blocks on the shared check), not which one
        // happens to finish first, decides which secret ultimately wins.
        let fresh_cache = Arc::clone(&cache);
        let fresh_unlock =
            thread::spawn(move || fresh_cache.unlock("work", "unlock", b"fresh".to_vec(), None));

        thread::sleep(Duration::from_millis(50));
        release.send(()).unwrap();

        slow_unlock.join().unwrap().unwrap();
        fresh_unlock.join().unwrap().unwrap();

        // The stale unlock's presence check succeeded too (shared with the
        // fresh one, coalesced into a single real check), but it began
        // before the fresh unlock did - the stale value must not overwrite
        // the fresher one that began after it.
        assert_eq!(cache.get("work").as_deref(), Some(b"fresh".as_slice()));
    }

    #[test]
    fn a_slow_unlock_does_not_resurrect_a_profile_a_concurrent_lock_already_wiped() {
        use crate::presence::tests::GatedPresenceVerifier;
        use std::sync::Arc;

        let (verifier, release) = GatedPresenceVerifier::new();
        let cache = Arc::new(SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(verifier),
        ));

        let slow_cache = Arc::clone(&cache);
        let slow_unlock =
            thread::spawn(move || slow_cache.unlock("work", "unlock", b"stale".to_vec(), None));

        // Best-effort: give the spawned unlock time to enter `verify` and
        // block on the gate before racing `lock` in ahead of it - there is
        // no observable "now blocked" signal short of a short sleep.
        thread::sleep(Duration::from_millis(50));
        cache.lock("work");

        release.send(()).unwrap();
        slow_unlock.join().unwrap().unwrap();

        // The slow unlock's presence check did succeed, but by the time it
        // went to commit, `lock` had already superseded it - its secret
        // must not resurrect the profile `lock` just wiped (see PR #340
        // review).
        assert_eq!(cache.get("work").as_deref(), None);
    }

    #[test]
    fn cached_profiles_lists_only_still_live_profiles_sorted() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));
        cache
            .unlock("work", "unlock", b"work-secret".to_vec(), None)
            .unwrap();
        cache
            .unlock("aaa", "unlock", b"aaa-secret".to_vec(), None)
            .unwrap();

        assert_eq!(cache.cached_profiles(), vec!["aaa", "work"]);
    }

    #[test]
    fn cached_profiles_omits_and_wipes_an_expired_entry() {
        let cache = cache_with(Ok(()), Duration::from_millis(50));
        cache
            .unlock("work", "unlock", b"work-secret".to_vec(), None)
            .unwrap();
        thread::sleep(Duration::from_millis(120));

        let profiles = cache.cached_profiles();

        assert!(profiles.is_empty());
        assert!(!cache.is_cached("work"));
    }

    #[test]
    fn get_wipes_and_returns_none_once_the_ttl_has_elapsed() {
        let cache = cache_with(Ok(()), Duration::from_millis(20));
        cache
            .unlock("work", "unlock", b"s3cr3t".to_vec(), None)
            .unwrap();
        assert!(cache.is_cached("work"));

        thread::sleep(Duration::from_millis(60));

        assert_eq!(cache.get("work").as_deref(), None);
        // The expired entry must be actually removed (and thus wiped via
        // `Drop`), not merely reported as absent while still resident.
        assert!(!cache.is_cached("work"));
    }

    #[test]
    fn get_uses_a_per_unlock_ttl_override_when_one_is_supplied() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));
        cache
            .unlock(
                "work",
                "unlock",
                b"s3cr3t".to_vec(),
                Some(Duration::from_millis(50)),
            )
            .unwrap();

        thread::sleep(Duration::from_millis(120));

        assert_eq!(cache.get("work").as_deref(), None);
        assert!(!cache.is_cached("work"));
    }

    #[test]
    fn lock_all_wipes_every_profile() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));
        cache
            .unlock("work", "unlock", b"work-secret".to_vec(), None)
            .unwrap();
        cache
            .unlock("home", "unlock", b"home-secret".to_vec(), None)
            .unwrap();

        cache.lock_all();

        assert!(!cache.is_cached("work"));
        assert!(!cache.is_cached("home"));
    }

    #[test]
    fn replace_swaps_a_live_entry_without_a_presence_check() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        cache
            .unlock("work", "unlock", b"old".to_vec(), None)
            .unwrap();
        let checks = verifier.reasons_seen().len();

        assert!(cache.replace("work", b"old", b"new".to_vec()));

        assert_eq!(cache.get("work").as_deref(), Some(b"new".as_slice()));
        assert_eq!(
            verifier.reasons_seen().len(),
            checks,
            "no presence check ran"
        );
    }

    #[test]
    fn replace_never_creates_an_entry() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));

        assert!(!cache.replace("work", b"old", b"new".to_vec()));

        assert!(!cache.is_cached("work"));
    }

    #[test]
    fn replace_leaves_an_expired_entry_unrevived() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));
        cache
            .unlock(
                "work",
                "unlock",
                b"old".to_vec(),
                Some(Duration::from_millis(1)),
            )
            .unwrap();
        std::thread::sleep(Duration::from_millis(20));

        assert!(!cache.replace("work", b"old", b"new".to_vec()));

        assert_eq!(cache.get("work").as_deref(), None);
    }

    #[test]
    fn replace_keeps_the_original_ttl_so_it_does_not_extend_the_entry() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));
        cache
            .unlock(
                "work",
                "unlock",
                b"old".to_vec(),
                Some(Duration::from_millis(400)),
            )
            .unwrap();
        std::thread::sleep(Duration::from_millis(150));
        assert!(cache.replace("work", b"old", b"new".to_vec()));
        // Past the original deadline (400 ms from the unlock), well short of a renewed one.
        std::thread::sleep(Duration::from_millis(350));

        assert_eq!(
            cache.get("work").as_deref(),
            None,
            "the replace did not renew the lifetime"
        );
    }

    #[test]
    fn a_replace_is_not_overwritten_by_an_unlock_still_waiting_on_its_presence_check() {
        use crate::presence::tests::GatedPresenceVerifier;
        use std::sync::atomic::{AtomicBool, AtomicUsize};
        use std::sync::Arc;

        /// The first check passes at once (so the entry exists); the second is the gated one.
        struct SecondCheckGated {
            calls: AtomicUsize,
            entered: Arc<AtomicBool>,
            gated: GatedPresenceVerifier,
        }

        impl PresenceVerifier for SecondCheckGated {
            fn verify(&self, reason: &str) -> Result<(), PresenceError> {
                if self.calls.fetch_add(1, Ordering::SeqCst) == 0 {
                    return Ok(());
                }
                self.entered.store(true, Ordering::SeqCst);
                self.gated.verify(reason)
            }
        }

        let entered = Arc::new(AtomicBool::new(false));
        let (gated, release) = GatedPresenceVerifier::new();
        let cache = Arc::new(
            SecretCache::with_verifier(
                Duration::from_secs(60),
                Box::new(SecondCheckGated {
                    calls: AtomicUsize::new(0),
                    entered: Arc::clone(&entered),
                    gated,
                }),
            )
            // A window too short to cover the second unlock, so it really waits on a check.
            .with_presence_window(Duration::from_millis(1)),
        );
        cache
            .unlock("work", "unlock", b"first".to_vec(), None)
            .unwrap();
        thread::sleep(Duration::from_millis(10));

        let slow_cache = Arc::clone(&cache);
        let slow_unlock =
            thread::spawn(move || slow_cache.unlock("work", "unlock", b"stale".to_vec(), None));
        let deadline = Instant::now() + Duration::from_secs(5);
        while !entered.load(Ordering::SeqCst) {
            assert!(
                Instant::now() < deadline,
                "the slow unlock's check never started"
            );
            thread::sleep(Duration::from_millis(1));
        }

        assert!(cache.replace("work", b"first", b"refreshed".to_vec()));
        release.send(()).unwrap();
        slow_unlock.join().unwrap().unwrap();

        assert_eq!(
            cache.get("work").as_deref(),
            Some(b"refreshed".as_slice()),
            "the older unlock must not commit over the replaced bytes"
        );
    }

    #[test]
    fn replace_is_refused_when_the_entry_no_longer_holds_what_the_caller_saw() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));
        cache.unlock("work", "unlock", b"a".to_vec(), None).unwrap();
        // A logout and a new sign-in, or another writer: the entry is no longer what was read.
        cache.lock("work");
        cache.unlock("work", "unlock", b"b".to_vec(), None).unwrap();

        assert!(!cache.replace("work", b"a", b"stale-refresh".to_vec()));

        assert_eq!(cache.get("work").as_deref(), Some(b"b".as_slice()));
    }

    #[test]
    fn replace_only_touches_the_named_profile() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        cache.unlock("home", "unlock", b"h".to_vec(), None).unwrap();

        assert!(cache.replace("work", b"w", b"w2".to_vec()));

        assert_eq!(cache.get("home").as_deref(), Some(b"h".as_slice()));
    }

    #[test]
    fn lock_wipes_only_the_named_profile() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));
        cache
            .unlock("work", "unlock", b"work-secret".to_vec(), None)
            .unwrap();
        cache
            .unlock("home", "unlock", b"home-secret".to_vec(), None)
            .unwrap();

        cache.lock("work");

        assert!(!cache.is_cached("work"));
        assert_eq!(
            cache.get("home").as_deref(),
            Some(b"home-secret".as_slice())
        );
    }

    #[test]
    fn unlock_does_not_cache_anything_when_presence_is_denied() {
        let cache = cache_with(
            Err(PresenceError::Denied("wrong password".to_string())),
            Duration::from_secs(60),
        );

        let result = cache.unlock(
            "work",
            "unlock the work profile cache",
            b"s3cr3t".to_vec(),
            None,
        );

        assert!(result.is_err());
        assert_eq!(cache.get("work").as_deref(), None);
        assert!(!cache.is_cached("work"));
    }

    #[test]
    fn unlock_failure_leaves_a_prior_entry_for_the_same_profile_untouched() {
        // A denial after an already-successful unlock must not clear the
        // existing, still-live cached secret - only a fresh success may
        // replace it (see PR #340 review).
        let verifier = FakePresenceVerifier::sequence(vec![
            Ok(()),
            Err(PresenceError::Denied("wrong password".to_string())),
        ]);
        // A window too short to cover the second unlock, so it really prompts (and is denied).
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier))
            .with_presence_window(Duration::from_millis(1));
        cache
            .unlock("work", "unlock", b"first".to_vec(), None)
            .unwrap();
        thread::sleep(Duration::from_millis(10));

        let result = cache.unlock("work", "unlock", b"second".to_vec(), None);

        assert!(result.is_err());
        assert_eq!(cache.get("work").as_deref(), Some(b"first".as_slice()));
    }

    #[test]
    fn unlock_passes_the_reason_through_to_the_presence_check_unchanged() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));

        cache
            .unlock("work", "unlock the work profile cache", b"x".to_vec(), None)
            .unwrap();

        assert_eq!(
            verifier.reasons_seen(),
            vec!["unlock the work profile cache".to_string()]
        );
    }

    #[test]
    fn unlock_replaces_a_prior_entry_and_resets_its_ttl_clock() {
        // Both the TTL and the margin between "did reset" and "did not
        // reset" are wide (2s TTL, 1.4s sleeps, so a bug that skips the
        // reset would only be caught after 2.8s total elapsed, well past
        // the 2s TTL) so this only fails if the clock genuinely was not
        // reset, never merely because a loaded CI runner overshot a tight
        // sleep window (see PR #340 review: the original 200ms TTL / 120ms
        // sleeps left only an ~80ms margin).
        // The device window (0.5s) is shorter than the gap, so the second unlock really runs a
        // new check: the TTL clock follows the check (issue #897), and a reused grant would not
        // reset it (see `a_reused_grant_does_not_stretch_the_secrets_ttl`).
        let cache = cache_with(Ok(()), Duration::from_secs(2))
            .with_presence_window(Duration::from_millis(500));
        cache
            .unlock("work", "unlock", b"first".to_vec(), None)
            .unwrap();
        thread::sleep(Duration::from_millis(1400));

        // Re-unlocking after a fresh check must reset the TTL clock, not just replace the
        // bytes - otherwise a profile re-verified just before its old TTL
        // would expire could still be wiped by the *original* deadline.
        cache
            .unlock("work", "unlock", b"second".to_vec(), None)
            .unwrap();
        thread::sleep(Duration::from_millis(1400));

        assert_eq!(cache.get("work").as_deref(), Some(b"second".as_slice()));
    }

    #[test]
    fn unlock_then_get_roundtrips_the_secret() {
        let cache = cache_with(Ok(()), Duration::from_secs(60));

        cache
            .unlock(
                "work",
                "unlock the work profile cache",
                b"s3cr3t".to_vec(),
                None,
            )
            .unwrap();

        assert_eq!(cache.get("work").as_deref(), Some(b"s3cr3t".as_slice()));
    }

    #[test]
    fn a_presence_check_that_a_lock_overtook_does_not_restore_prompt_free_access() {
        use crate::presence::PresenceVerifier;

        // A verifier that bumps the epoch (as a `lock` does) while its check is still running.
        struct LockedDuringCheck(Arc<AtomicU64>);
        impl PresenceVerifier for LockedDuringCheck {
            fn verify(&self, _reason: &str) -> Result<(), PresenceError> {
                self.0.fetch_add(1, Ordering::SeqCst);
                Ok(())
            }
        }
        let cache = SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(FakePresenceVerifier::always(Ok(()))),
        );
        let epoch = Arc::clone(&cache.presence_epoch);
        let cache = SecretCache {
            verifier: Box::new(LockedDuringCheck(epoch)),
            ..cache
        };

        cache
            .ensure_recent_presence("read", Duration::from_secs(60))
            .unwrap();

        assert!(
            cache.last_presence.lock().unwrap().is_none(),
            "a check overtaken by a lock must not record itself"
        );
    }

    #[test]
    fn a_request_after_a_lock_does_not_join_a_check_that_began_before_it() {
        use crate::presence::tests::GatedPresenceVerifier;
        use std::sync::Arc;

        let (verifier, release) = GatedPresenceVerifier::new();
        let cache = Arc::new(SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(verifier),
        ));

        // A starts a keychain presence check and waits on the prompt.
        let a = {
            let cache = Arc::clone(&cache);
            thread::spawn(move || cache.ensure_recent_presence("read", Duration::from_secs(60)))
        };
        // Wait until A's prompt is open (its verifier has been entered), not merely until A is
        // the in-flight leader: a lock before that point would make A refuse with `Busy`, and B
        // would then be the gated verifier's first caller. Bounded, so a regression fails.
        let deadline = Instant::now() + Duration::from_secs(10);
        while cache.stats.summary()["prompt_open_since"].is_null() {
            assert!(Instant::now() < deadline, "A's prompt never opened");
            thread::sleep(Duration::from_millis(5));
        }

        cache.lock_all();

        // B starts after the lock: it must not be handed A's result.
        let b = cache.ensure_recent_presence("read", Duration::from_secs(60));
        release.send(()).unwrap();
        a.join().unwrap().unwrap();

        assert!(
            matches!(b, Err(PresenceError::Busy)),
            "B must run its own check (here refused as busy while A holds the prompt), got {b:?}"
        );
    }

    #[test]
    fn every_refused_request_is_counted_busy_exactly_once() {
        let cache = SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(crate::presence::tests::FakePresenceVerifier::always(Ok(()))),
        );
        let stale = cache.presence_epoch.load(Ordering::SeqCst);
        cache.lock_all();
        let result = cache.ensure_presence_from(stale, "unlock:work", "r", Duration::from_secs(60));
        assert!(matches!(result, Err(PresenceError::Busy)));
        assert_eq!(cache.stats.summary()["totals"]["busy"], 1);
    }

    #[test]
    fn a_joined_result_older_than_the_requests_window_is_not_accepted() {
        let cache = SecretCache::with_verifier(
            Duration::from_secs(60),
            Box::new(crate::presence::tests::FakePresenceVerifier::always(Ok(()))),
        );
        // A follower wakes on a leader's result stamped long before its own (tiny) window.
        let epoch = cache.presence_epoch.load(Ordering::SeqCst);
        let share = Arc::new(PresenceCheckShare {
            result: Mutex::new(Some((Ok(()), Some(Instant::now())))),
            done: Condvar::new(),
            followers: AtomicUsize::new(0),
        });
        cache
            .presence_inflight
            .lock()
            .unwrap()
            .insert((KEYCHAIN_PRESENCE_KEY.to_string(), epoch), share);
        thread::sleep(Duration::from_millis(20));
        let outcome = cache.verify_presence_once(
            epoch,
            KEYCHAIN_PRESENCE_KEY,
            "keychain",
            "r",
            Duration::from_millis(5),
        );
        assert!(matches!(outcome, Ok(None)), "got {outcome:?}");
    }

    #[test]
    fn an_idle_agent_never_prompts_by_itself_and_the_first_request_after_idling_prompts_once() {
        // Issue #902's acceptance case: with nobody asking, time passing past the presence window
        // starts no prompt; the first request afterwards starts exactly one.
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()))
            .with_presence_window(Duration::from_millis(50));
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        assert_eq!(verifier.reasons_seen().len(), 1);

        thread::sleep(Duration::from_millis(200));
        assert_eq!(
            verifier.reasons_seen().len(),
            1,
            "an idle agent must not prompt by itself"
        );
        assert_eq!(cache.stats().summary()["totals"]["fresh"], 1);

        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        assert_eq!(verifier.reasons_seen().len(), 2, "exactly one new prompt");
        assert_eq!(cache.stats().summary()["totals"]["fresh"], 2);
    }

    #[test]
    fn a_prompt_is_attributed_to_the_client_of_the_request_that_opened_it() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()));
        {
            let _client = crate::peer::enter(Some("python3.14 (4211) < claude (3990)".to_string()));
            cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
            // Served by the grant: nobody was asked, so nothing is attributed.
            cache
                .unlock("commons", "unlock", b"c".to_vec(), None)
                .unwrap();
        }
        let summary = cache.stats().summary();
        let recent = summary["recent_prompts"].as_array().unwrap();
        assert_eq!(recent.len(), 1);
        assert_eq!(recent[0]["client"], "python3.14 (4211) < claude (3990)");
        assert_eq!(recent[0]["source"], "unlock:work");
    }

    #[test]
    fn a_lock_is_recorded_with_what_it_locked_and_who_sent_it() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier));
        {
            let _client = crate::peer::enter(Some("blumkin (10) < zsh (2)".to_string()));
            cache.lock("work");
        }
        {
            let _client = crate::peer::enter(Some("python3.14 (11) < claude (3)".to_string()));
            cache.lock_all();
        }
        let summary = cache.stats().summary();
        assert_eq!(summary["totals"]["locked"], 2);
        let locks = summary["recent_locks"].as_array().unwrap();
        assert_eq!(locks.len(), 2);
        assert_eq!(locks[0]["source"], "lock:all");
        assert_eq!(locks[0]["client"], "python3.14 (11) < claude (3)");
        assert_eq!(locks[1]["source"], "lock:work");
        assert_eq!(locks[1]["client"], "blumkin (10) < zsh (2)");
        // A lock is not a prompt.
        assert_eq!(summary["totals"]["fresh"], 0);
        assert!(summary["recent_prompts"].as_array().unwrap().is_empty());
    }

    #[test]
    fn a_prompt_says_why_it_was_needed() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier.clone()))
            .with_presence_window(Duration::from_millis(50));
        let why = |cache: &SecretCache| -> String {
            cache.stats().summary()["recent_prompts"][0]["why"]
                .as_str()
                .unwrap()
                .to_string()
        };

        // Nothing has been checked since the agent started.
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        assert_eq!(why(&cache), "no successful check since the agent started");

        // The grant ran out.
        thread::sleep(Duration::from_millis(120));
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        let expired = why(&cache);
        assert!(
            expired.starts_with("the last check was ") && expired.ends_with("s window"),
            "got {expired:?}"
        );
        assert!(
            expired.contains("older than this request's 0s window"),
            "got {expired:?}"
        );

        // A lock ended it, and the prompt names who sent the lock.
        {
            let _client = crate::peer::enter(Some("blumkin (10) < claude (3)".to_string()));
            cache.lock_all();
        }
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        let after_lock = why(&cache);
        assert!(
            after_lock.starts_with("after lock:all from blumkin (10) < claude (3), "),
            "got {after_lock:?}"
        );

        // A new grant clears the account: a later expiry is about the expiry, not the old lock.
        thread::sleep(Duration::from_millis(120));
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        assert!(why(&cache).starts_with("the last check was "));
        assert_eq!(verifier.reasons_seen().len(), 4);
    }

    #[test]
    fn a_lock_from_a_client_the_os_would_not_describe_is_still_recorded() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier));
        cache.lock("commons");
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        let summary = cache.stats().summary();
        assert!(summary["recent_locks"][0]["client"].is_null());
        assert_eq!(
            summary["recent_prompts"][0]["why"],
            "after lock:commons from an unknown client, 0s earlier"
        );
    }

    #[test]
    fn the_agents_own_wipe_on_exit_ends_the_grant_but_is_not_recorded_as_a_lock() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier));
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        assert!(cache.last_presence.lock().unwrap().is_some());

        cache.wipe_for_exit();

        assert!(cache.last_presence.lock().unwrap().is_none());
        assert!(!cache.is_cached("work"));
        let summary = cache.stats().summary();
        assert_eq!(summary["totals"]["locked"], 0);
        assert!(summary["recent_locks"].as_array().unwrap().is_empty());
    }

    #[test]
    fn a_long_client_label_and_profile_name_do_not_cut_the_end_of_the_why() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::always(Ok(())));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier));
        let long_client = "c".repeat(crate::peer::MAX_CLIENT_CHARS);
        let long_profile = "p".repeat(5_000);
        {
            let _client = crate::peer::enter(Some(long_client));
            cache.lock(&long_profile);
        }
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();
        let summary = cache.stats().summary();
        let why = summary["recent_prompts"][0]["why"].as_str().unwrap();
        assert!(
            why.ends_with("s earlier"),
            "the end of the why was cut: {why}"
        );
        assert!(why.chars().count() <= crate::presence_stats::MAX_WHY_CHARS);
    }

    #[test]
    fn a_prompt_after_a_failed_one_does_not_claim_to_be_the_first_check() {
        let verifier = std::sync::Arc::new(FakePresenceVerifier::sequence(vec![
            Err(PresenceError::Denied("declined".to_string())),
            Err(PresenceError::TimedOut),
            Ok(()),
        ]));
        let cache = SecretCache::with_verifier(Duration::from_secs(60), Box::new(verifier));
        assert!(cache.unlock("work", "unlock", b"w".to_vec(), None).is_err());
        assert!(cache.unlock("work", "unlock", b"w".to_vec(), None).is_err());
        cache.unlock("work", "unlock", b"w".to_vec(), None).unwrap();

        let summary = cache.stats().summary();
        let prompts = summary["recent_prompts"].as_array().unwrap();
        assert_eq!(prompts.len(), 3);
        // Every one of them is the same story: nothing has passed yet. None says "first".
        for prompt in prompts {
            assert_eq!(prompt["why"], "no successful check since the agent started");
        }
    }
}
