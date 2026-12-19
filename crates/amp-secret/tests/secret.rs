//! Behaviour of `Secret` at its public interface.

use std::cell::RefCell;
use std::rc::Rc;

use amp_secret::Secret;
use zeroize::Zeroize;

const DUMMY: &str = "dummy-secret-0000";

#[test]
fn debug_output_never_contains_the_secret_value() {
    let secret = Secret::new(String::from(DUMMY));

    let debug = format!("{secret:?}");
    let pretty = format!("{secret:#?}");

    assert!(
        !debug.contains(DUMMY),
        "debug output leaked the secret: {debug}"
    );
    assert!(
        !pretty.contains(DUMMY),
        "pretty debug output leaked the secret: {pretty}"
    );
    assert_eq!(debug, "Secret([REDACTED])");
}

#[test]
fn expose_returns_the_wrapped_value() {
    let secret = Secret::new(String::from(DUMMY));

    assert_eq!(secret.expose(), DUMMY);
}

/// A secret value that reports into a shared cell what it held when it was wiped.
struct Recorder {
    value: String,
    wiped: Rc<RefCell<Option<String>>>,
}

impl Zeroize for Recorder {
    fn zeroize(&mut self) {
        self.value.zeroize();
        *self.wiped.borrow_mut() = Some(self.value.clone());
    }
}

#[test]
fn dropping_a_secret_zeroizes_its_value() {
    let wiped = Rc::new(RefCell::new(None));
    let secret = Secret::new(Recorder {
        value: String::from(DUMMY),
        wiped: Rc::clone(&wiped),
    });
    assert_eq!(*wiped.borrow(), None, "zeroized before drop");

    drop(secret);

    assert_eq!(
        wiped.borrow().as_deref(),
        Some(""),
        "value was not wiped on drop"
    );
}
