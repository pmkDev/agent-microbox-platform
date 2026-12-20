//! The kill switch: a file the key proxy watches, like its credential. While it says
//! `active`, the proxy refuses every call and forwards nothing.
//!
//! - No file: released. A ConfigMap volume without the key has no file, so a platform
//!   whose switch was never pulled forwards.
//! - `active` (surrounding whitespace ignored): active.
//! - `released`: released.
//! - Anything else, or a file that cannot be read: active, so a broken switch fails
//!   closed.
//!
//! The file is looked at on every call and read again only when it changed, so pulling
//! or releasing the switch takes effect on the next call, without a restart.

use std::io::Read;
use std::path::PathBuf;
use std::sync::Mutex;

use amp_hop::log;
use amp_hop::watch::Stamp;

/// The longest content read; `released` and `active` are far shorter.
const MAX_CONTENT: u64 = 64;

/// What the file says.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum State {
    Released,
    Active,
    /// Cannot be read or understood, with the reason a log line names; counts as active.
    Unreadable(&'static str),
}

impl State {
    fn refuses(self) -> bool {
        self != Self::Released
    }

    fn log(self) {
        match self {
            Self::Released => log::event("kill_switch_released", []),
            Self::Active => log::event("kill_switch_active", []),
            Self::Unreadable(reason) => {
                log::event("kill_switch_unreadable", [("reason", reason.into())]);
            }
        }
    }
}

/// Why the kill switch cannot be watched.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum KillSwitchError {
    /// The directory the file lives in is missing: the switch could never be pulled.
    #[error("no_directory")]
    NoDirectory,
}

struct Seen {
    /// `None`: there was no file.
    stamp: Option<Stamp>,
    state: State,
}

pub struct KillSwitch {
    path: PathBuf,
    seen: Mutex<Seen>,
}

impl KillSwitch {
    /// Watches the kill switch at `path`. Fails if its directory is missing (a volume
    /// that is not mounted); logs the switch's state at start unless it is released.
    pub fn open(path: PathBuf) -> Result<Self, KillSwitchError> {
        let directory = path.parent().ok_or(KillSwitchError::NoDirectory)?;
        if !std::fs::metadata(directory).is_ok_and(|m| m.is_dir()) {
            return Err(KillSwitchError::NoDirectory);
        }
        let (stamp, state) = read(&path);
        if state.refuses() {
            state.log();
        }
        Ok(Self {
            path,
            seen: Mutex::new(Seen { stamp, state }),
        })
    }

    /// Whether calls are refused now. Reads the file again if it changed, or if it could
    /// not be read the last time.
    pub fn active(&self) -> bool {
        // A poisoned lock only means another call panicked mid-check; the stored state is
        // still a complete value.
        let mut seen = self
            .seen
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let stamp = match std::fs::metadata(&self.path) {
            Ok(metadata) => Some(Some(Stamp::of(&metadata))),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Some(None),
            Err(_) => None,
        };
        let unchanged = stamp == Some(seen.stamp) && !matches!(seen.state, State::Unreadable(_));
        if !unchanged {
            let (stamp, state) = read(&self.path);
            if state != seen.state {
                state.log();
            }
            *seen = Seen { stamp, state };
        }
        seen.state.refuses()
    }
}

fn read(path: &PathBuf) -> (Option<Stamp>, State) {
    let file = match std::fs::File::open(path) {
        Ok(file) => file,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return (None, State::Released);
        }
        Err(_) => return (None, State::Unreadable("unreadable")),
    };
    let Ok(metadata) = file.metadata() else {
        return (None, State::Unreadable("unreadable"));
    };
    let stamp = Some(Stamp::of(&metadata));
    if !metadata.is_file() {
        return (stamp, State::Unreadable("not_a_file"));
    }
    let mut content = Vec::new();
    if file.take(MAX_CONTENT).read_to_end(&mut content).is_err() {
        return (stamp, State::Unreadable("unreadable"));
    }
    let state = match content.trim_ascii() {
        b"active" => State::Active,
        b"released" => State::Released,
        _ => State::Unreadable("unknown_state"),
    };
    (stamp, state)
}
