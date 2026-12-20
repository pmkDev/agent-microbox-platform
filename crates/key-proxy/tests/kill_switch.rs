//! The kill switch (`amp kill`): while it is active the key proxy refuses every call with
//! `503` and forwards nothing; once it is released, calls are forwarded again, without a
//! restart. The switch is a file the proxy watches, like its credential: a mounted
//! ConfigMap in the cluster. A switch it cannot read counts as active.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};

use support::{
    ASK, COUNT_TOKENS, DUMMY_SECRET, KeyProxy, MESSAGES, Upstream, caller_headers, config, request,
    run_to_exit, send, test_dir,
};

const EXIT_INVALID: i32 = 2;

/// The kill switch's directory, as the ConfigMap volume is mounted.
fn switch_dir(dir: &Path) -> PathBuf {
    dir.join("kill-switch")
}

fn switch_file(dir: &Path) -> PathBuf {
    switch_dir(dir).join("state")
}

fn config_with_switch(dir: &Path, upstream_url: &str) -> String {
    format!(
        "{}\n[kill_switch]\nfile = \"{}\"\n",
        config(dir, upstream_url, "x-api-key", true),
        switch_file(dir).display()
    )
}

/// A key proxy with a kill switch whose file holds `state` (none: no file yet).
fn start(name: &str, upstream: &Upstream, state: Option<&str>) -> KeyProxy {
    KeyProxy::start_with(name, DUMMY_SECRET, |dir| {
        std::fs::create_dir_all(switch_dir(dir)).unwrap();
        if let Some(state) = state {
            std::fs::write(switch_file(dir), state).unwrap();
        }
        config_with_switch(dir, &upstream.url)
    })
}

async fn ask(proxy: &KeyProxy) -> support::Answer {
    send(request(
        "POST",
        &proxy.url(MESSAGES),
        &caller_headers(),
        ASK,
    ))
    .await
}

fn assert_refused_by_kill_switch(answer: &support::Answer) {
    assert_eq!(answer.status, 503, "{}", answer.everything());
    let body: serde_json::Value = serde_json::from_slice(&answer.body).unwrap();
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "api_error");
    let message = body["error"]["message"].as_str().unwrap();
    assert!(message.contains("kill switch"), "{message}");
}

#[tokio::test]
async fn while_the_kill_switch_is_active_every_call_is_refused_with_503() {
    let upstream = Upstream::replying().await;
    let proxy = start("kill-active", &upstream, Some("active\n"));

    let answer = ask(&proxy).await;

    assert_refused_by_kill_switch(&answer);
    assert!(upstream.received().is_empty());
    let line = proxy.events("request", 1).await.pop().unwrap();
    assert_eq!(line["status"], 503);
    assert!(line["upstream"].is_null(), "{line}");
}

#[tokio::test]
async fn while_the_kill_switch_is_active_nothing_reaches_the_upstream() {
    let upstream = Upstream::replying().await;
    let proxy = start("kill-nothing-forwarded", &upstream, Some("active"));
    let streaming = r#"{"model":"m","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}"#;

    for (method, path, body) in [
        ("POST", MESSAGES, ASK),
        ("POST", MESSAGES, streaming),
        ("POST", &*format!("{MESSAGES}?beta=true"), ASK),
        ("POST", COUNT_TOKENS, ASK),
        ("GET", MESSAGES, ""),
        ("POST", "/v1/complete", ASK),
    ] {
        let answer = send(request(method, &proxy.url(path), &caller_headers(), body)).await;
        assert_refused_by_kill_switch(&answer);
    }

    assert!(upstream.received().is_empty());
}

#[tokio::test]
async fn the_kill_switch_takes_effect_and_is_released_without_a_restart() {
    let upstream = Upstream::replying().await;
    // A fresh ConfigMap has no key yet: no file means the switch was never pulled.
    let proxy = start("kill-toggle", &upstream, None);
    let file = switch_file(&proxy.dir);
    assert_eq!(ask(&proxy).await.status, 200);

    std::fs::write(&file, "active\n").unwrap();
    assert_refused_by_kill_switch(&ask(&proxy).await);
    assert_eq!(upstream.received().len(), 1);

    std::fs::write(&file, "released\n").unwrap();
    assert_eq!(ask(&proxy).await.status, 200);
    assert_eq!(upstream.received().len(), 2);

    assert_eq!(proxy.events("kill_switch_active", 1).await.len(), 1);
    assert_eq!(proxy.events("kill_switch_released", 1).await.len(), 1);
}

#[tokio::test]
async fn a_kubernetes_configmap_volume_swap_pulls_and_releases_the_switch() {
    // A ConfigMap volume: `state -> ..data/state`, `..data -> <timestamped dir>`; the
    // kubelet updates it by swapping the `..data` symlink.
    let upstream = Upstream::replying().await;
    let proxy = KeyProxy::start_with("kill-configmap", DUMMY_SECRET, |dir| {
        let mount = switch_dir(dir);
        std::fs::create_dir_all(mount.join("..2026_01_01_00_00_00.1")).unwrap();
        std::fs::write(mount.join("..2026_01_01_00_00_00.1/state"), "released").unwrap();
        symlink("..2026_01_01_00_00_00.1", mount.join("..data")).unwrap();
        symlink("..data/state", mount.join("state")).unwrap();
        config_with_switch(dir, &upstream.url)
    });
    assert_eq!(ask(&proxy).await.status, 200);

    let mount = switch_dir(&proxy.dir);
    std::fs::create_dir_all(mount.join("..2026_01_01_00_00_01.2")).unwrap();
    std::fs::write(mount.join("..2026_01_01_00_00_01.2/state"), "active").unwrap();
    symlink("..2026_01_01_00_00_01.2", mount.join("..data_tmp")).unwrap();
    std::fs::rename(mount.join("..data_tmp"), mount.join("..data")).unwrap();

    assert_refused_by_kill_switch(&ask(&proxy).await);
    assert_eq!(upstream.received().len(), 1);
}

#[tokio::test]
async fn a_kill_switch_it_cannot_understand_counts_as_active() {
    let upstream = Upstream::replying().await;
    let proxy = start("kill-unknown", &upstream, Some("released"));
    let file = switch_file(&proxy.dir);
    assert_eq!(ask(&proxy).await.status, 200);

    for unknown in ["", "on", "released please", "ACTIVE"] {
        std::fs::write(&file, unknown).unwrap();
        assert_refused_by_kill_switch(&ask(&proxy).await);
    }
    // A directory where the file should be cannot be read.
    std::fs::remove_file(&file).unwrap();
    std::fs::create_dir(&file).unwrap();
    assert_refused_by_kill_switch(&ask(&proxy).await);

    assert_eq!(upstream.received().len(), 1);
    let unreadable = proxy.events("kill_switch_unreadable", 1).await;
    assert!(unreadable[0]["reason"].is_string(), "{unreadable:?}");
}

#[tokio::test]
async fn a_key_proxy_that_starts_killed_refuses_from_its_first_call() {
    let upstream = Upstream::replying().await;
    let proxy = start("kill-at-start", &upstream, Some("active"));

    assert_eq!(proxy.events("kill_switch_active", 1).await.len(), 1);
    assert_refused_by_kill_switch(&ask(&proxy).await);
    assert!(upstream.received().is_empty());
}

#[test]
fn a_kill_switch_whose_directory_is_missing_fails_closed_at_start() {
    // The mount is missing: the switch could never be pulled, so the proxy does not start.
    let dir = test_dir("kill-no-mount");
    std::fs::write(dir.join("credential"), DUMMY_SECRET).unwrap();

    let (status, output) = run_to_exit(&dir, &config_with_switch(&dir, "http://127.0.0.1:9"));

    assert_eq!(status.code(), Some(EXIT_INVALID), "{output}");
    assert!(
        output.contains(r#""event":"invalid_kill_switch""#),
        "{output}"
    );
}
