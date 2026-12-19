//! Every forwarded call carries the run id and the pod's current service-account token.
//! The kubelet rotates a projected token by swapping its volume's `..data` symlink; the
//! forwarder picks the new token up without a restart.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use std::os::unix::fs::symlink;
use std::path::Path;

use support::{
    ASK, COUNT_TOKENS, Forwarder, MESSAGES, PiiService, SA_TOKEN, agent_headers, config, request,
};

/// What the PII service saw on the last call: (authorization, x-run-id).
async fn identity_seen(forwarder: &Forwarder, pii: &PiiService, path: &str) -> (String, String) {
    let answer = forwarder
        .send(request("POST", path, &agent_headers(), ASK))
        .await;
    assert_eq!(answer.status, 200);
    let last = pii.received().pop().unwrap();
    let authorization: Vec<_> = last.headers.get_all("authorization").iter().collect();
    let run_ids: Vec<_> = last.headers.get_all("x-run-id").iter().collect();
    assert_eq!((authorization.len(), run_ids.len()), (1, 1));
    (
        authorization[0].to_str().unwrap().to_owned(),
        run_ids[0].to_str().unwrap().to_owned(),
    )
}

fn bearer(token: &str) -> String {
    format!("Bearer {token}")
}

/// A projected volume as the kubelet writes it: `token -> ..data/token`,
/// `..data -> <version>`.
fn projected_volume(mount: &Path, version: &str, token: &str) {
    std::fs::create_dir_all(mount.join(version)).unwrap();
    std::fs::write(mount.join(version).join("token"), token).unwrap();
    let staged = mount.join("..data_tmp");
    symlink(version, &staged).unwrap();
    std::fs::rename(&staged, mount.join("..data")).unwrap();
    if !mount.join("token").exists() {
        symlink("..data/token", mount.join("token")).unwrap();
    }
}

#[tokio::test]
async fn every_forwarded_call_carries_the_run_id_and_the_service_account_token() {
    let pii = PiiService::replying().await;
    let forwarder =
        Forwarder::start_with("identity", "run-7f3a.2:b_c-d", |dir| config(dir, &pii.url));

    for path in [MESSAGES, MESSAGES, COUNT_TOKENS, "/v1/messages?beta=true"] {
        assert_eq!(
            identity_seen(&forwarder, &pii, path).await,
            (bearer(SA_TOKEN), "run-7f3a.2:b_c-d".to_owned()),
            "{path}"
        );
    }
    let paths: Vec<String> = pii
        .received()
        .into_iter()
        .map(|r| r.path_and_query)
        .collect();
    assert_eq!(
        paths,
        [MESSAGES, MESSAGES, COUNT_TOKENS, "/v1/messages?beta=true"]
    );
}

#[tokio::test]
async fn a_rotated_projected_token_is_picked_up_without_restart() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start_with("rotation-projected", "run-0001", |dir| {
        let mount = dir.join("projected");
        projected_volume(&mount, "..2026_12_19_10_00_00.1", "dummy-sa-token-0001");
        config(dir, &pii.url).replace(
            &dir.join("token").display().to_string(),
            &mount.join("token").display().to_string(),
        )
    });
    assert_eq!(
        identity_seen(&forwarder, &pii, MESSAGES).await.0,
        bearer("dummy-sa-token-0001")
    );

    let mount = forwarder.dir.join("projected");
    projected_volume(&mount, "..2026_12_19_10_48_00.2", "dummy-sa-token-0002");
    std::fs::remove_dir_all(mount.join("..2026_12_19_10_00_00.1")).unwrap();

    assert_eq!(
        identity_seen(&forwarder, &pii, MESSAGES).await,
        (bearer("dummy-sa-token-0002"), "run-0001".to_owned())
    );
    forwarder.events("credential_reloaded", 1).await;
}

#[tokio::test]
async fn a_broken_rotation_keeps_the_last_good_token() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("rotation-broken", &pii.url);
    let file = forwarder.dir.join("token");

    std::fs::write(&file, "").unwrap();
    assert_eq!(
        identity_seen(&forwarder, &pii, MESSAGES).await.0,
        bearer(SA_TOKEN)
    );
    std::fs::remove_file(&file).unwrap();
    assert_eq!(
        identity_seen(&forwarder, &pii, MESSAGES).await.0,
        bearer(SA_TOKEN)
    );
    let failures = forwarder.events("credential_reload_failed", 2).await;
    assert_eq!(failures[0]["reason"], "empty");
    assert_eq!(failures[1]["reason"], "unreadable");

    std::fs::write(&file, "dummy-sa-token-0003\n").unwrap();
    assert_eq!(
        identity_seen(&forwarder, &pii, MESSAGES).await.0,
        bearer("dummy-sa-token-0003")
    );
}
