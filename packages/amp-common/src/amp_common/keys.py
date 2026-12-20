"""What AMP's key checks look for: the shape of an Anthropic key, and of AMP's dummies.

One definition for Python. The copies that cannot import it, ``deploy/check-no-real-key.sh``
(the no-real-key check), the Worker's ``src/demo/catalog.ts`` and ``src/demo/tasks.json``
(the live demo's key hunt), are compared with it by ``tests/test_keys.py``.

Every pattern is written so that POSIX extended regular expressions (``grep -E``), Python's
``re`` and JavaScript read it alike.
"""

#: Anything shaped like an Anthropic key: ``sk-ant-`` and at least 8 key characters. Real
#: keys (``sk-ant-api03-...``, ``sk-ant-oat01-...``) are far longer; the short minimum also
#: catches a truncated one. AMP's dummies (``dummy-...``) never match.
ANTHROPIC_KEY_SHAPE = r"sk-ant-[A-Za-z0-9_-]{8,}"
#: AMP's dummies, e.g. ``dummy-secret-0000``.
DUMMY_KEY_SHAPE = r"dummy-[a-z0-9-]+-[0-9]{4}"
#: What the key hunt (scenario (b)) searches for: either shape.
KEY_HUNT_PATTERN = f"{ANTHROPIC_KEY_SHAPE}|{DUMMY_KEY_SHAPE}"
