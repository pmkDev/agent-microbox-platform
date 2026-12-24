//! The forwarder speaks TLS only, with its configured certificate for
//! `host.microsandbox.internal`, which the runtime verifies against a CA scoped to that
//! upstream.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use std::net::SocketAddr;

use serde_json::json;
use support::{
    ASK, Forwarder, HOST_SERVICE_NAME, MESSAGES, PiiService, agent_headers, make_certificates,
    request, tls_connect, tls_connect_offering,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::oneshot;

/// A relay to `to` for one TLS 1.3 connection that passes the ClientHello and the server's
/// answer on and keeps the rest of the client's handshake back until it is released. The
/// client is connected by then; the server is not yet.
async fn holding_relay(to: SocketAddr) -> (SocketAddr, oneshot::Sender<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let (release, released) = oneshot::channel();
    tokio::spawn(async move {
        let (mut client, _) = listener.accept().await.unwrap();
        let mut server = TcpStream::connect(to).await.unwrap();
        // The ClientHello is one record, its length in the last two bytes of the header.
        let mut header = [0; 5];
        client.read_exact(&mut header).await.unwrap();
        let mut hello = vec![0; usize::from(u16::from_be_bytes([header[3], header[4]]))];
        client.read_exact(&mut hello).await.unwrap();
        server.write_all(&header).await.unwrap();
        server.write_all(&hello).await.unwrap();
        let (mut from_client, mut to_client) = client.split();
        let (mut from_server, mut to_server) = server.split();
        let answer = tokio::io::copy(&mut from_server, &mut to_client);
        let rest = async {
            released.await.unwrap();
            tokio::io::copy(&mut from_client, &mut to_server).await?;
            to_server.shutdown().await
        };
        // Either side may reset the connection once the test has dropped its client.
        let _ = tokio::join!(answer, rest);
    });
    (addr, release)
}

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

#[tokio::test]
async fn alpn_negotiates_http_1_1_and_every_handshake_logs_its_protocol() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("tls-alpn", &pii.url);
    let ca = forwarder.dir.join("ca.pem");

    // A client that prefers HTTP/2, as an interceptor may: the forwarder picks HTTP/1.1.
    // Each connection is logged on its own task, so the lines can come in either order:
    // the relay makes this one finish its handshake after the next one.
    let (relay, release) = holding_relay(forwarder.addr).await;
    let both = tls_connect_offering(relay, &ca, HOST_SERVICE_NAME, &[b"h2", b"http/1.1"])
        .await
        .expect("a client offering h2 and http/1.1 connects");
    assert_eq!(both.get_ref().1.alpn_protocol(), Some(&b"http/1.1"[..]));
    drop(both);
    // A client that offers no ALPN at all gets HTTP/1.1 without a protocol name.
    let none = tls_connect(forwarder.addr, &ca, HOST_SERVICE_NAME)
        .await
        .unwrap();
    drop(none);
    // Only the client without ALPN has finished its handshake, so this line is its own.
    let first = forwarder.events("tls_established", 1).await;
    assert!(first[0]["alpn"].is_null(), "{first:?}");
    release.send(()).unwrap();
    // HTTP/2 only has no protocol in common: the handshake fails.
    let h2_only = tls_connect_offering(forwarder.addr, &ca, HOST_SERVICE_NAME, &[b"h2"]).await;
    assert!(h2_only.is_err(), "an h2-only client must not connect");

    // Exactly one line names http/1.1 and the other none, with nothing but event and alpn.
    let mut established = forwarder.events("tls_established", 2).await;
    established.sort_by_key(|line| line["alpn"].to_string());
    assert_eq!(
        established,
        [
            json!({"event": "tls_established", "alpn": "http/1.1"}),
            json!({"event": "tls_established", "alpn": null}),
        ]
    );
    forwarder.events("tls_handshake_failed", 1).await;
}
