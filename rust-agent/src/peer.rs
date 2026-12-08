//! Which process is on the other end of a connection (issue #902).
//!
//! A presence prompt is the user's own device asking them to prove they are there, so when one
//! appears the useful question is who asked. The agent cannot know what the client meant, but the
//! OS tells it which process holds the other end of the socket, and that process's parents say
//! which program started it (`python3.14 (4211) < claude (3990) < zsh (801)`). Only names and
//! process ids are read: never an argument list or an environment, and no path is looked up. A
//! process can set its own name to any text, a path included, and that is recorded as given
//! (control characters removed, length bounded).
//!
//! The label is diagnostic and best effort. A process that already exited, or one the agent may
//! not inspect, gives a shorter label (the process id alone) or none, never an error.
//!
//! [`enter`] makes the label of the connection being served available to the code that opens a
//! prompt through [`current`], on this thread only. A prompt always opens on the thread that
//! serves the request which needs it, so a thread-local reaches it without adding a parameter to
//! every call between the connection and the prompt for the sake of a counter.

use std::cell::RefCell;
use std::os::unix::net::UnixStream;

// Public definitions, in lexicographic order within each kind, then the private ones.

/// Longest label kept, so a hostile process name cannot grow the stats file.
pub const MAX_CLIENT_CHARS: usize = 200;

/// Restores the previous client when the connection's work is over.
pub struct ClientScope {
    previous: Option<String>,
}

impl Drop for ClientScope {
    fn drop(&mut self) {
        CURRENT.with(|current| *current.borrow_mut() = self.previous.take());
    }
}

/// What the OS says about one process.
pub struct ProcessInfo {
    pub name: String,
    pub parent: i32,
}

/// Builds `name (pid) < parent (parent pid) < ...` for `pid`, asking `lookup` about each process.
/// Stops at `MAX_DEPTH` processes, at the system's first process, at a loop, or where `lookup`
/// knows nothing.
pub fn chain_label(pid: i32, lookup: impl Fn(i32) -> Option<ProcessInfo>) -> String {
    let mut parts: Vec<String> = Vec::new();
    let mut seen: Vec<i32> = Vec::new();
    let mut next = Some(pid);
    while let Some(current) = next.take() {
        if parts.len() >= MAX_DEPTH {
            break;
        }
        seen.push(current);
        match lookup(current) {
            Some(info) => {
                parts.push(format!("{} ({current})", clean(&info.name)));
                // Not the system's first process, and not one already in the label: a parent that
                // leads back into the chain (the OS can reuse an id while a chain is read) ends it.
                if info.parent > 1 && !seen.contains(&info.parent) {
                    next = Some(info.parent);
                }
            }
            None => parts.push(format!("pid {current}")),
        }
    }
    let label = parts.join(" < ");
    label.chars().take(MAX_CLIENT_CHARS).collect()
}

/// The client of the request this thread is serving, if known.
pub fn current() -> Option<String> {
    CURRENT.with(|current| current.borrow().clone())
}

/// The label for whoever holds the other end of `stream`, or `None` when the OS will not say.
pub fn describe(stream: &UnixStream) -> Option<String> {
    let pid = os::peer_pid(stream)?;
    Some(chain_label(pid, os::lookup))
}

/// Makes `label` the client of this thread's work until the returned guard is dropped.
pub fn enter(label: Option<String>) -> ClientScope {
    let previous = CURRENT.with(|current| current.replace(label));
    ClientScope { previous }
}

/// Most processes in a label: the client and its nearest ancestors.
const MAX_DEPTH: usize = 4;

thread_local! {
    static CURRENT: RefCell<Option<String>> = const { RefCell::new(None) };
}

/// A process name without anything that could break a line or a terminal.
fn clean(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .map(|c| if c.is_control() { '?' } else { c })
        .collect();
    if cleaned.is_empty() {
        "?".to_string()
    } else {
        cleaned
    }
}

#[cfg(target_os = "macos")]
mod os {
    use super::ProcessInfo;
    use std::os::fd::AsRawFd;
    use std::os::unix::net::UnixStream;

    pub fn peer_pid(stream: &UnixStream) -> Option<i32> {
        let mut pid: libc::pid_t = 0;
        let mut len = std::mem::size_of::<libc::pid_t>() as libc::socklen_t;
        // SAFETY: `pid` and `len` are live locals of the sizes the call is told; the descriptor is
        // owned by `stream`, which outlives the call.
        let rc = unsafe {
            libc::getsockopt(
                stream.as_raw_fd(),
                libc::SOL_LOCAL,
                libc::LOCAL_PEERPID,
                (&mut pid as *mut libc::pid_t).cast::<libc::c_void>(),
                &mut len,
            )
        };
        (rc == 0 && pid > 0).then_some(pid)
    }

    pub fn lookup(pid: i32) -> Option<ProcessInfo> {
        // SAFETY: an all-zero `proc_bsdinfo` is a valid value (integers and byte arrays only).
        let mut info: libc::proc_bsdinfo = unsafe { std::mem::zeroed() };
        let size = std::mem::size_of::<libc::proc_bsdinfo>() as libc::c_int;
        // SAFETY: `info` is a live local of exactly `size` bytes, which is what the call is told.
        let got = unsafe {
            libc::proc_pidinfo(
                pid,
                libc::PROC_PIDTBSDINFO,
                0,
                (&mut info as *mut libc::proc_bsdinfo).cast::<libc::c_void>(),
                size,
            )
        };
        if got != size {
            return None;
        }
        // `pbi_name` holds the longer name when the process set one, `pbi_comm` the executable's.
        let bytes = |raw: &[libc::c_char]| -> Vec<u8> {
            raw.iter()
                .take_while(|c| **c != 0)
                .map(|c| *c as u8)
                .collect()
        };
        let mut name = bytes(&info.pbi_name);
        if name.is_empty() {
            name = bytes(&info.pbi_comm);
        }
        Some(ProcessInfo {
            name: String::from_utf8_lossy(&name).into_owned(),
            parent: info.pbi_ppid as i32,
        })
    }
}

#[cfg(not(target_os = "macos"))]
mod os {
    use super::ProcessInfo;
    use std::os::unix::net::UnixStream;

    pub fn peer_pid(_stream: &UnixStream) -> Option<i32> {
        None
    }

    pub fn lookup(_pid: i32) -> Option<ProcessInfo> {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn table(rows: &[(i32, &str, i32)]) -> impl Fn(i32) -> Option<ProcessInfo> {
        let map: HashMap<i32, (String, i32)> = rows
            .iter()
            .map(|(pid, name, parent)| (*pid, (name.to_string(), *parent)))
            .collect();
        move |pid| {
            map.get(&pid).map(|(name, parent)| ProcessInfo {
                name: name.clone(),
                parent: *parent,
            })
        }
    }

    #[test]
    fn a_label_names_the_client_and_its_parents() {
        let lookup = table(&[(40, "python3.14", 30), (30, "claude", 20), (20, "zsh", 1)]);
        assert_eq!(
            chain_label(40, lookup),
            "python3.14 (40) < claude (30) < zsh (20)"
        );
    }

    #[test]
    fn a_label_stops_after_the_deepest_ancestor_it_keeps() {
        let lookup = table(&[
            (5, "e", 4),
            (4, "d", 3),
            (3, "c", 2),
            (2, "b", 9),
            (9, "a", 8),
        ]);
        assert_eq!(chain_label(5, lookup), "e (5) < d (4) < c (3) < b (2)");
    }

    #[test]
    fn a_process_the_os_will_not_describe_is_named_by_its_id() {
        assert_eq!(chain_label(77, table(&[])), "pid 77");
        let lookup = table(&[(40, "python3.14", 30)]);
        assert_eq!(chain_label(40, lookup), "python3.14 (40) < pid 30");
    }

    #[test]
    fn a_parent_loop_ends_the_label() {
        let lookup = table(&[(10, "a", 11), (11, "b", 12), (12, "c", 10)]);
        assert_eq!(chain_label(10, lookup), "a (10) < b (11) < c (12)");
        let own = table(&[(10, "a", 10)]);
        assert_eq!(chain_label(10, own), "a (10)");
    }

    #[test]
    fn control_characters_in_a_name_cannot_reach_a_terminal() {
        let lookup = table(&[(10, "ev\u{1b}[31mil\n", 1)]);
        assert_eq!(chain_label(10, lookup), "ev?[31mil? (10)");
        assert_eq!(chain_label(11, table(&[(11, "", 1)])), "? (11)");
    }

    #[test]
    fn a_label_is_bounded() {
        let long = "x".repeat(5_000);
        let lookup = table(&[(10, &long, 1)]);
        assert_eq!(chain_label(10, lookup).chars().count(), MAX_CLIENT_CHARS);
    }

    #[test]
    fn the_scope_sets_the_client_and_restores_the_previous_one() {
        assert_eq!(current(), None);
        {
            let _outer = enter(Some("outer".to_string()));
            {
                let _inner = enter(Some("inner".to_string()));
                assert_eq!(current().as_deref(), Some("inner"));
            }
            assert_eq!(current().as_deref(), Some("outer"));
        }
        assert_eq!(current(), None);
    }

    #[test]
    fn the_scope_is_per_thread() {
        let _here = enter(Some("here".to_string()));
        let elsewhere = std::thread::spawn(current).join().unwrap();
        assert_eq!(elsewhere, None);
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn the_peer_of_a_socket_pair_is_this_process() {
        let (left, _right) = UnixStream::pair().unwrap();
        let label = describe(&left).expect("the OS names the peer of a socket pair");
        assert!(
            label.contains(&format!("({})", std::process::id())),
            "label {label:?} should name this process"
        );
    }
}
