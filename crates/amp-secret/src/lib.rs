//! Secret values for AMP's credential-path components (key proxy, forwarder).
//!
//! A [`Secret`] never prints its value and wipes it from memory when it is
//! dropped. The value is reachable only through [`Secret::expose`], so every
//! place that reads a secret is visible in the code.

use std::fmt;

use zeroize::Zeroize;

/// A secret value that never prints and is zeroized on drop.
///
/// `Secret` implements neither `Display` nor `Clone`, so it cannot end up in
/// a log line or be copied by accident:
///
/// ```compile_fail
/// let secret = amp_secret::Secret::new(String::from("dummy-secret-0000"));
/// println!("{secret}");
/// ```
///
/// ```compile_fail
/// let secret = amp_secret::Secret::new(String::from("dummy-secret-0000"));
/// let copy = secret.clone();
/// ```
pub struct Secret<T: Zeroize>(T);

impl<T: Zeroize> Secret<T> {
    /// Wraps `value`. From here on it is only reachable through [`Secret::expose`].
    pub fn new(value: T) -> Self {
        Self(value)
    }

    /// Returns the secret value. Call this only where the value is used,
    /// for example when writing an upstream request header.
    pub fn expose(&self) -> &T {
        &self.0
    }
}

impl<T: Zeroize> Drop for Secret<T> {
    fn drop(&mut self) {
        self.0.zeroize();
    }
}

impl<T: Zeroize> fmt::Debug for Secret<T> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("Secret([REDACTED])")
    }
}
