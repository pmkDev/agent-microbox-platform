//! When the next exchange is due.

use std::time::{Duration, Instant, SystemTime};

/// Exchange again this long before the token expires (Anthropic's SDKs do, too).
const MARGIN: Duration = Duration::from_secs(120);
/// The longest lifetime a federation rule can give a token.
const MAX_LIFETIME: Duration = Duration::from_secs(24 * 60 * 60);
/// The longest single wait. A sleeping machine stops the clock that waits are measured
/// with, so the wall clock is looked at again at least this often.
pub const TICK: Duration = Duration::from_secs(5);

/// The time now, on both clocks.
pub fn clocks() -> (SystemTime, Instant) {
    (SystemTime::now(), Instant::now())
}

/// A point in time on two clocks. The wall clock goes on while the machine sleeps, as the
/// token's lifetime does; the monotonic one does not, but nobody can set it back.
pub struct Due {
    wall: SystemTime,
    monotonic: Instant,
}

impl Due {
    /// For a token requested at `wall` and `monotonic` that lives for `lifetime`: before it
    /// expires, or at half its lifetime when it is short.
    pub fn for_token(lifetime: Duration, wall: SystemTime, monotonic: Instant) -> Self {
        let lifetime = lifetime.min(MAX_LIFETIME);
        let wait = lifetime - MARGIN.min(lifetime / 2);
        Self {
            wall: wall + wait,
            monotonic: monotonic + wait,
        }
    }

    /// Waits until it is due.
    pub async fn passed(&self) {
        self.passed_on(clocks).await;
    }

    async fn passed_on(&self, mut clocks: impl FnMut() -> (SystemTime, Instant)) {
        loop {
            let (wall, monotonic) = clocks();
            let Some(wait) = self.wait(wall, monotonic) else {
                return;
            };
            tokio::time::sleep(wait).await;
        }
    }

    /// How long to wait before looking again; None when it is due on either clock.
    fn wait(&self, wall: SystemTime, monotonic: Instant) -> Option<Duration> {
        let left = self
            .wall
            .duration_since(wall)
            .ok()?
            .min(self.monotonic.checked_duration_since(monotonic)?);
        (!left.is_zero()).then(|| left.min(TICK))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const MINUTE: Duration = Duration::from_secs(60);

    fn token(lifetime: Duration) -> (Due, SystemTime, Instant) {
        let (wall, monotonic) = (SystemTime::now(), Instant::now());
        (Due::for_token(lifetime, wall, monotonic), wall, monotonic)
    }

    #[test]
    fn a_token_is_replaced_two_minutes_before_it_expires() {
        let (due, wall, monotonic) = token(15 * MINUTE);
        let at = |minutes: u32| due.wait(wall + minutes * MINUTE, monotonic + minutes * MINUTE);
        assert!(at(12).is_some());
        assert_eq!(at(13), None);
    }

    #[test]
    fn a_short_token_is_replaced_at_half_its_lifetime() {
        let (due, wall, monotonic) = token(MINUTE);
        let half = MINUTE / 2;
        let before = half - Duration::from_secs(1);
        assert!(due.wait(wall + before, monotonic + before).is_some());
        assert_eq!(due.wait(wall + half, monotonic + half), None);
    }

    #[test]
    fn a_machine_that_slept_exchanges_as_soon_as_it_wakes() {
        // 20 minutes asleep: the wall clock went on, the monotonic clock stood still.
        let (due, wall, monotonic) = token(15 * MINUTE);
        let awake = Duration::from_secs(3);
        assert_eq!(
            due.wait(wall + 20 * MINUTE + awake, monotonic + awake),
            None
        );
    }

    #[test]
    fn it_looks_at_the_clock_again_within_seconds() {
        // A wait begun before the machine sleeps ends at most this long after it wakes.
        let (due, wall, monotonic) = token(15 * MINUTE);
        assert_eq!(due.wait(wall, monotonic), Some(TICK));
    }

    /// A machine that sleeps during the first wait: the clocks as they are before, and as
    /// they are when that wait ends.
    #[tokio::test(start_paused = true)]
    async fn the_wait_ends_with_the_first_look_at_the_clock_after_waking() {
        let (due, wall, monotonic) = token(15 * MINUTE);
        let mut looks = 0;
        let clocks = || {
            looks += 1;
            let slept = if looks == 1 {
                Duration::ZERO
            } else {
                20 * MINUTE
            };
            (wall + slept, monotonic)
        };
        let started = tokio::time::Instant::now();

        due.passed_on(clocks).await;

        assert_eq!(looks, 2);
        assert_eq!(started.elapsed(), TICK);
    }

    #[test]
    fn the_clocks_it_runs_on_go_on() {
        let before = clocks();
        std::thread::sleep(Duration::from_millis(5));
        let after = clocks();
        assert!(after.0 > before.0 && after.1 > before.1);
    }

    #[test]
    fn an_absurd_lifetime_counts_as_a_day() {
        let (due, wall, monotonic) = token(Duration::MAX);
        let day = 24 * 60 * MINUTE;
        assert_eq!(due.wait(wall + day, monotonic + day), None);
    }

    #[test]
    fn a_clock_set_back_does_not_delay_it() {
        let (due, wall, monotonic) = token(15 * MINUTE);
        let late = 13 * MINUTE;
        assert_eq!(due.wait(wall - 60 * MINUTE, monotonic + late), None);
    }
}
