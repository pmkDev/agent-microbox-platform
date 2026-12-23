//! The loop that keeps the credential file holding a current token.

use std::path::PathBuf;
use std::time::{Instant, SystemTime};

use amp_hop::log;
use amp_secret::Secret;

use crate::config::Config;
use crate::due::{Due, TICK};
use crate::exchange::{Exchange, Failure};
use crate::files;

/// Why a try gave no token.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Problem {
    /// Anthropic has already judged the identity token in the file; the kubelet has not
    /// replaced it yet.
    Spent,
    NoIdentity,
    Exchange(Failure),
    CannotWrite,
}

pub struct Refresher {
    identity_token_file: PathBuf,
    credential_file: PathBuf,
    exchange: Exchange,
    /// The last identity token Anthropic judged. It accepts each one once.
    spent: Option<Secret<String>>,
}

impl Refresher {
    pub fn new(config: Config) -> std::io::Result<Self> {
        Ok(Self {
            identity_token_file: config.identity_token_file,
            credential_file: config.credential_file,
            exchange: Exchange::new(config.exchange)?,
            spent: None,
        })
    }

    /// Runs until it is dropped. No failure ends it: started again, it would present the
    /// same identity token, which Anthropic refuses, and the key proxy goes on with the
    /// token it has.
    pub async fn run(mut self) {
        let mut reported = None;
        loop {
            match self.refresh().await {
                Ok(due) => {
                    reported = None;
                    while let Some(wait) = due.wait(SystemTime::now(), Instant::now()) {
                        tokio::time::sleep(wait).await;
                    }
                }
                Err(problem) => {
                    // Said once, not at every try.
                    if reported.as_ref() != Some(&problem) {
                        report(&problem);
                        reported = Some(problem);
                    }
                    tokio::time::sleep(TICK).await;
                }
            }
        }
    }

    async fn refresh(&mut self) -> Result<Due, Problem> {
        let identity =
            files::read_identity(&self.identity_token_file).ok_or(Problem::NoIdentity)?;
        if self
            .spent
            .as_ref()
            .is_some_and(|spent| spent.expose() == identity.expose())
        {
            return Err(Problem::Spent);
        }
        // The lifetime counts from the request, not from the answer.
        let (wall, monotonic) = (SystemTime::now(), Instant::now());
        let answer = self.exchange.token(&identity).await;
        if answer.as_ref().err().is_none_or(Failure::is_verdict) {
            self.spent = Some(identity);
        }
        let token = answer.map_err(Problem::Exchange)?;
        files::write_credential(&self.credential_file, &token.value)
            .map_err(|_| Problem::CannotWrite)?;
        log::event(
            "token_refreshed",
            [("expires_in", token.lifetime.as_secs().into())],
        );
        Ok(Due::for_token(token.lifetime, wall, monotonic))
    }
}

/// `refresh_failed` always has the same three fields: deploy/upstream.sh reads them.
fn report(problem: &Problem) {
    let failed = |step: &str, status: Option<u16>, error: Option<&str>| {
        log::event(
            "refresh_failed",
            [
                ("step", step.into()),
                ("status", status.into()),
                ("error", error.into()),
            ],
        );
    };
    match problem {
        Problem::Spent => log::event("waiting_for_identity_token", []),
        Problem::NoIdentity => failed("identity_token", None, Some("unreadable")),
        Problem::Exchange(failure) => failed("exchange", failure.status, failure.kind.as_deref()),
        Problem::CannotWrite => failed("credential", None, Some("unwritable")),
    }
}
