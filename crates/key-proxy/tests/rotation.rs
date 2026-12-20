//! A token refresher rotates the credential file; the key proxy picks it up without a
//! restart, and a broken rotation never leaves it without a credential.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use std::os::unix::fs::symlink;

use support::{
    ASK, DUMMY_SECRET, KeyProxy, MESSAGES, Upstream, caller_headers, config, request, send,
};

async fn credential_seen(proxy: &KeyProxy, upstream: &Upstream) -> String {
    let answer = send(request(
        "POST",
        &proxy.url(MESSAGES),
        &caller_headers(),
        ASK,
    ))
    .await;
    assert_eq!(answer.status, 200);
    let last = upstream.received().pop().unwrap();
    last.headers["x-api-key"].to_str().unwrap().to_owned()
}

#[tokio::test]
async fn a_rotated_credential_file_is_picked_up_without_restart() {
    let upstream = Upstream::replying().await;
    let proxy = KeyProxy::start("rotation", &upstream.url, DUMMY_SECRET);
    let file = proxy.dir.join("credential");
    assert_eq!(credential_seen(&proxy, &upstream).await, DUMMY_SECRET);

    // Rewritten in place.
    std::fs::write(&file, "dummy-secret-0001\n").unwrap();
    assert_eq!(
        credential_seen(&proxy, &upstream).await,
        "dummy-secret-0001"
    );

    // Replaced by rename, as an atomic writer does.
    let next = proxy.dir.join("credential.next");
    std::fs::write(&next, "dummy-secret-0002").unwrap();
    std::fs::rename(&next, &file).unwrap();
    assert_eq!(
        credential_seen(&proxy, &upstream).await,
        "dummy-secret-0002"
    );

    let reloads = proxy.events("credential_reloaded", 2).await;
    assert_eq!(reloads.len(), 2);
}

#[tokio::test]
async fn a_rotated_kubernetes_secret_volume_is_picked_up_without_restart() {
    // A Secret volume: `credential -> ..data/credential`, `..data -> <timestamped dir>`;
    // the kubelet rotates by swapping the `..data` symlink.
    let upstream = Upstream::replying().await;
    let proxy = KeyProxy::start_with("rotation-kubernetes", DUMMY_SECRET, |dir| {
        let mount = dir.join("mount");
        std::fs::create_dir_all(mount.join("v1")).unwrap();
        std::fs::write(mount.join("v1/credential"), DUMMY_SECRET).unwrap();
        symlink("v1", mount.join("..data")).unwrap();
        symlink("..data/credential", mount.join("credential")).unwrap();
        config(dir, &upstream.url, "x-api-key", true).replace(
            &dir.join("credential").display().to_string(),
            &mount.join("credential").display().to_string(),
        )
    });
    assert_eq!(credential_seen(&proxy, &upstream).await, DUMMY_SECRET);

    let mount = proxy.dir.join("mount");
    std::fs::create_dir_all(mount.join("v2")).unwrap();
    std::fs::write(mount.join("v2/credential"), "dummy-secret-0001").unwrap();
    symlink("v2", mount.join("..data_tmp")).unwrap();
    std::fs::rename(mount.join("..data_tmp"), mount.join("..data")).unwrap();
    std::fs::remove_dir_all(mount.join("v1")).unwrap();

    assert_eq!(
        credential_seen(&proxy, &upstream).await,
        "dummy-secret-0001"
    );
}

#[tokio::test]
async fn a_broken_rotation_keeps_the_last_good_credential() {
    let upstream = Upstream::replying().await;
    let proxy = KeyProxy::start("rotation-broken", &upstream.url, DUMMY_SECRET);
    let file = proxy.dir.join("credential");

    std::fs::write(&file, "").unwrap();
    assert_eq!(credential_seen(&proxy, &upstream).await, DUMMY_SECRET);
    std::fs::remove_file(&file).unwrap();
    assert_eq!(credential_seen(&proxy, &upstream).await, DUMMY_SECRET);

    let failures = proxy.events("credential_reload_failed", 2).await;
    assert_eq!(failures[0]["reason"], "empty");
    assert_eq!(failures[1]["reason"], "unreadable");

    std::fs::write(&file, "dummy-secret-0001").unwrap();
    assert_eq!(
        credential_seen(&proxy, &upstream).await,
        "dummy-secret-0001"
    );
}
