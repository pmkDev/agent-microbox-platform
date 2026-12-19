//! The forwarder speaks TLS only, with its configured certificate for
//! `host.microsandbox.internal`, which the runtime verifies against a CA scoped to that
//! upstream.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use support::{
    ASK, Forwarder, HOST_SERVICE_NAME, MESSAGES, PiiService, agent_headers, make_certificates,
    request, tls_connect,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

#[tokio::test]
async fn the_certificate_is_verified_for_the_host_service_name_against_its_ca() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("tls-verified", &pii.url);
    // Another CA that signed a certificate for the same name.
    make_certificates(&forwarder.dir, "other-", HOST_SERVICE_NAME);

    let trusted = tls_connect(
        forwarder.addr,
        &forwarder.dir.join("ca.pem"),
        HOST_SERVICE_NAME,
    )
    .await
    .expect("the scoped CA verifies the forwarder for the host-service name");
    assert_eq!(
        trusted.get_ref().1.alpn_protocol(),
        None,
        "a client that offers no ALPN still gets HTTP/1.1"
    );
    let other_ca = tls_connect(
        forwarder.addr,
        &forwarder.dir.join("other-ca.pem"),
        HOST_SERVICE_NAME,
    )
    .await;
    assert!(
        other_ca.is_err(),
        "another CA must not verify the forwarder"
    );
    let other_name = tls_connect(
        forwarder.addr,
        &forwarder.dir.join("ca.pem"),
        "pii.amp.internal",
    )
    .await;
    assert!(
        other_name.is_err(),
        "the certificate is for the host-service name only"
    );

    let answer = forwarder
        .send(request("POST", MESSAGES, &agent_headers(), ASK))
        .await;
    assert_eq!(answer.status, 200);
}

#[tokio::test]
async fn plain_http_is_not_served() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("tls-only", &pii.url);

    let mut plain = tokio::net::TcpStream::connect(forwarder.addr)
        .await
        .unwrap();
    plain
        .write_all(
            format!(
                "POST {MESSAGES} HTTP/1.1\r\nhost: {HOST_SERVICE_NAME}\r\ncontent-type: application/json\r\ncontent-length: {}\r\n\r\n{ASK}",
                ASK.len()
            )
            .as_bytes(),
        )
        .await
        .unwrap();
    let mut answer = Vec::new();
    let _ = tokio::time::timeout(
        std::time::Duration::from_secs(5),
        plain.read_to_end(&mut answer),
    )
    .await
    .expect("the forwarder closes a plain connection");

    assert!(
        !String::from_utf8_lossy(&answer).starts_with("HTTP/"),
        "a plain HTTP request got an HTTP answer"
    );
    assert!(pii.received().is_empty());
    forwarder.events("tls_handshake_failed", 1).await;
}
