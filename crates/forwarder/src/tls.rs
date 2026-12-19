//! The TLS side the runtime talks to. agent-microbox's host-service entry has the runtime
//! intercept TLS on the forwarder's port and verify the forwarder's certificate for
//! `host.microsandbox.internal` against a CA scoped to that upstream (its ADR-0012), so the
//! forwarder serves TLS with a certificate for that name.

use std::sync::Arc;

use rustls::ServerConfig;
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use tokio_rustls::TlsAcceptor;

use crate::config::Tls;

/// Why the certificate or key cannot be used. Never carries the key's content.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TlsError {
    CertificateUnreadable,
    NoCertificate,
    KeyUnreadable,
    /// The key is not one rustls can sign with, or it does not match the certificate.
    KeyRejected,
}

impl TlsError {
    pub fn reason(self) -> &'static str {
        match self {
            Self::CertificateUnreadable => "certificate_unreadable",
            Self::NoCertificate => "no_certificate",
            Self::KeyUnreadable => "key_unreadable",
            Self::KeyRejected => "key_rejected",
        }
    }
}

/// The acceptor for `tls`: TLS 1.2 or 1.3 and HTTP/1.1 only, the way the key proxy talks
/// to its upstream.
pub fn acceptor(tls: &Tls) -> Result<TlsAcceptor, TlsError> {
    let certificates = CertificateDer::pem_file_iter(&tls.certificate)
        .map_err(|_| TlsError::CertificateUnreadable)?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| TlsError::CertificateUnreadable)?;
    if certificates.is_empty() {
        return Err(TlsError::NoCertificate);
    }
    let key = PrivateKeyDer::from_pem_file(&tls.key).map_err(|_| TlsError::KeyUnreadable)?;
    let mut config = ServerConfig::builder_with_provider(Arc::new(
        rustls::crypto::aws_lc_rs::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .map_err(|_| TlsError::KeyRejected)?
    .with_no_client_auth()
    .with_single_cert(certificates, key)
    .map_err(|_| TlsError::KeyRejected)?;
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(TlsAcceptor::from(Arc::new(config)))
}
