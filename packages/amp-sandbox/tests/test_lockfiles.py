"""What AMP takes from untrusted lockfiles (T1): the right package for the box, from one registry
per language, with a strong hash; anything else is refused by name."""

import json
from pathlib import Path
from typing import Any

import pytest
from amp_sandbox.lockfiles import LockedPackage, LockfileError, locked_packages

TOOLCHAINS = {"python": "3.13.18", "node": "22.24.0", "rust": "1.97.0"}
SHA256 = "ab" * 32
#: base64 of 64 zero bytes.
SHA512 = "A" * 86 + "=="
FILES = "https://files.pythonhosted.org/packages/aa"
NPM = "https://registry.npmjs.org"


def read(name: str, content: str) -> tuple[LockedPackage, ...]:
    return locked_packages({name: content.encode()}, TOOLCHAINS)


def refusal(name: str, content: str) -> str:
    with pytest.raises(LockfileError) as refused:
        read(name, content)
    message = str(refused.value)
    assert message.startswith(name)
    assert message.isprintable()
    return message


def uv_lock(*packages: str, dependencies: str = '{ name = "thing" }') -> str:
    own = (
        '[[package]]\nname = "own"\nversion = "0.1.0"\nsource = { virtual = "." }\n'
        f"dependencies = [{dependencies}]\n"
    )
    return 'version = 1\nrequires-python = ">=3.13"\n' + "\n".join([own, *packages])


def python_package(
    *files: str,
    name: str = "thing",
    version: str = "1.0",
    source: str = '{ registry = "https://pypi.org/simple" }',
    more: str = "",
) -> str:
    wheels = [f for f in files if f.endswith(".whl")]
    sdists = [f for f in files if not f.endswith(".whl")]
    entry = f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {source}\n{more}\n'
    for file in sdists:
        entry += f'sdist = {{ url = "{FILES}/{file}", hash = "sha256:{SHA256}" }}\n'
    listed = ", ".join(f'{{ url = "{FILES}/{f}", hash = "sha256:{SHA256}" }}' for f in wheels)
    return f"{entry}wheels = [{listed}]\n"


def node_lock(**entry: Any) -> str:
    package = {
        "version": "1.0.0",
        "resolved": f"{NPM}/thing/-/thing-1.0.0.tgz",
        "integrity": f"sha512-{SHA512}",
        **entry,
    }
    package = {key: value for key, value in package.items() if value is not None}
    return json.dumps(
        {"lockfileVersion": 3, "packages": {"": {"name": "own"}, "node_modules/thing": package}}
    )


def cargo_lock(
    name: str = "thing",
    version: str = "1.0.0",
    source: str = "registry+https://github.com/rust-lang/crates.io-index",
    checksum: str | None = SHA256,
) -> str:
    line = "" if checksum is None else f'checksum = "{checksum}"\n'
    return (
        'version = 4\n[[package]]\nname = "own"\nversion = "0.1.0"\n'
        f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = "{source}"\n{line}'
    )


# --- Python -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("files", "chosen"),
    [
        (["thing-1.0-py3-none-any.whl", "thing-1.0.tar.gz"], "thing-1.0-py3-none-any.whl"),
        (
            [
                "thing-1.0-cp313-cp313-win_amd64.whl",
                "thing-1.0-cp313-cp313-musllinux_1_2_x86_64.whl",
                "thing-1.0-cp313-cp313-manylinux_2_17_aarch64.whl",
                "thing-1.0-cp312-cp312-manylinux_2_17_x86_64.whl",
                "thing-1.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
                "thing-1.0-py3-none-any.whl",
            ],
            "thing-1.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        ),
        (["thing-1.0-cp39-abi3-manylinux_2_28_x86_64.whl"],) * 2,
        # Newer than the box's C library: the source it is.
        (["thing-1.0-cp313-cp313-manylinux_2_99_x86_64.whl", "thing-1.0.tar.gz"],
         "thing-1.0.tar.gz"),
    ],
)  # fmt: skip
def test_the_file_that_fits_the_box_is_chosen(files: list[str], chosen: str | list[str]) -> None:
    [package] = read("uv.lock", uv_lock(python_package(*files)))

    assert package.file_name == (chosen if isinstance(chosen, str) else chosen[0])
    assert package.digest == SHA256
    assert (package.name, package.version) == ("thing", "1.0")


def test_a_python_package_that_the_box_does_not_need_is_left_out() -> None:
    lock = uv_lock(
        python_package("thing-1.0-py3-none-any.whl", more='dependencies = [{ name = "deep" }]'),
        python_package("deep-1.0-py3-none-any.whl", name="deep"),
        python_package("only_windows-1.0-cp313-cp313-win_amd64.whl", name="only-windows"),
        dependencies='{ name = "thing" },'
        ' { name = "only-windows", marker = "sys_platform == \'win32\'" }',
    )

    assert [package.name for package in read("uv.lock", lock)] == ["deep", "thing"]


def test_extras_and_groups_of_the_repository_are_there_and_a_packages_when_asked_for() -> None:
    thing = python_package(
        "thing-1.0-py3-none-any.whl",
        more='[package.optional-dependencies]\nfast = [{ name = "a" }]\nslow = [{ name = "b" }]\n'
        "[[package]]",
    )
    # The tables of an extra come last in an entry.
    head, _, tail = thing.partition("[package.optional-dependencies]")
    extras, _, wheels = tail.partition("[[package]]")
    thing = f"{head}{wheels}[package.optional-dependencies]{extras}"
    own = (
        '[package.optional-dependencies]\ntest = [{ name = "c" }]\n'
        '[package.dev-dependencies]\ndev = [{ name = "d" }]\n'
    )
    lock = uv_lock(
        own,
        thing,
        *(python_package(f"{name}-1.0-py3-none-any.whl", name=name) for name in "abcd"),
        dependencies='{ name = "thing", extra = ["fast"] }',
    )

    assert [package.name for package in read("uv.lock", lock)] == ["a", "c", "d", "thing"]


def test_two_versions_of_a_package_for_one_box_are_refused() -> None:
    lock = uv_lock(
        python_package("thing-1.0-py3-none-any.whl"),
        python_package("thing-2.0-py3-none-any.whl", version="2.0"),
        dependencies='{ name = "thing", version = "1.0" }, { name = "thing", version = "2.0" }',
    )

    assert "thing in two versions" in refusal("uv.lock", lock)


WHEEL = "thing-1.0-py3-none-any.whl"


@pytest.mark.parametrize(
    ("marker", "refused"),
    [
        # What uv writes for extras and groups that conflict: which are meant, AMP cannot say.
        ("extra == 'extra-3-app-a'", True),
        ("extra != 'extra-3-app-a'", True),
        ("sys_platform == 'linux' and extra == 'group-3-app-dev'", True),
        ("'extra-3-app-a' == extra", True),
        ("platform_release >= '6.1'", True),
        ("'Debian' in platform_version", True),
        # The rest of the condition decides already.
        ("sys_platform == 'win32' and extra == 'extra-3-app-a'", False),
        ("sys_platform == 'darwin' and platform_release >= '20.0'", False),
        ("sys_platform == 'linux' or extra == 'extra-3-app-a'", False),
        # No key of a condition, only its text.
        ("sys_platform != 'extra'", False),
    ],
)
def test_a_dependency_whose_condition_cannot_be_decided_is_refused_and_never_left_out(
    marker: str, refused: bool
) -> None:
    lock = uv_lock(
        python_package(WHEEL, more=f'dependencies = [{{ name = "deep", marker = "{marker}" }}]'),
        python_package("deep-1.0-py3-none-any.whl", name="deep"),
    )

    if refused:
        assert "whether deep is needed" in refusal("uv.lock", lock)
    else:
        needed = "'linux' or" in marker or "!=" in marker
        names = [package.name for package in read("uv.lock", lock)]
        assert names == (["deep", "thing"] if needed else ["thing"])


@pytest.mark.parametrize("marker", ["'x' in extras", "'x' in dependency_groups"])
def test_a_condition_that_only_another_file_may_have_is_refused(marker: str) -> None:
    refusal("uv.lock", uv_lock(dependencies=f'{{ name = "thing", marker = "{marker}" }}'))


def test_the_dependency_groups_of_a_workspace_without_a_project_are_there() -> None:
    """uv keeps them at the top of the file, because no package has them."""
    lock = "\n".join(
        [
            "version = 1",
            "[manifest]",
            'members = ["own"]',
            "[manifest.dependency-groups]",
            'dev = [{ name = "own", virtual = "." }, { name = "thing", extras = ["fast"],'
            ' specifier = ">=1" }, { name = "wins", marker = "os_name == \'nt\'" }]',
            'lint = [{ name = "forked", specifier = ">=1" }]',
            '[[package]]\nname = "own"\nversion = "0.1.0"\nsource = { virtual = "." }',
            python_package(WHEEL),
            '[package.optional-dependencies]\nfast = [{ name = "deep" }]',
            python_package("deep-1.0-py3-none-any.whl", name="deep"),
            python_package(
                "forked-1.0-py3-none-any.whl",
                name="forked",
                more="resolution-markers = [\"python_full_version < '3.13'\"]",
            ),
            python_package(
                "forked-2.0-py3-none-any.whl",
                name="forked",
                version="2.0",
                more="resolution-markers = [\"python_full_version >= '3.13'\"]",
            ),
        ]
    )

    assert [str(package) for package in read("uv.lock", lock)] == [
        "deep 1.0",
        "forked 2.0",
        "thing 1.0",
    ]


@pytest.mark.parametrize(
    ("header", "said"),
    [
        ('requires-python = ">=3.14"', "needs Python >=3.14, and `toolchains.python` is 3.13.18"),
        ("supported-markers = [\"sys_platform == 'darwin'\"]", "not for Linux x86_64"),
    ],
)
def test_a_uv_lock_for_another_environment_is_refused(header: str, said: str) -> None:
    """uv leaves out what its environments do not need, so packages could be missing."""
    lock = uv_lock(python_package(WHEEL)).replace('requires-python = ">=3.13"', header)

    assert said in refusal("uv.lock", lock)


@pytest.mark.parametrize("version", ["3", "3.13", "latest"])
def test_a_python_version_that_is_not_exact_is_named(version: str) -> None:
    with pytest.raises(LockfileError, match=f'`toolchains.python` is "{version}"'):
        locked_packages({"uv.lock": uv_lock(python_package(WHEEL)).encode()}, {"python": version})


@pytest.mark.parametrize(
    ("package", "said"),
    [
        (python_package(WHEEL, source='{ registry = "https://pypi.evil.example/simple" }'),
         "thing 1.0 comes from registry https://pypi.evil.example/simple"),
        (python_package(WHEEL, source='{ git = "https://github.com/a/b?rev=c#d" }'),
         "thing 1.0 comes from git https://github.com/a/b"),
        (python_package(WHEEL, source='{ url = "https://example.com/x.whl" }'),
         "thing 1.0 comes from url"),
        (python_package(WHEEL).replace(FILES, "https://example.com"),
         "thing 1.0 comes from https://example.com/"),
        (python_package(WHEEL).replace(FILES, "http://files.pythonhosted.org"),
         "thing 1.0 comes from http://"),
        (python_package(WHEEL).replace(FILES, "https://files.pythonhosted.org@10.0.0.1"),
         "thing 1.0 comes from https://files.pythonhosted.org@10.0.0.1"),
        (python_package(WHEEL).replace(FILES, "https://files.pythonhosted.org:8443"),
         "thing 1.0 comes from https://files.pythonhosted.org:8443"),
        (python_package(WHEEL).replace(FILES, f"{FILES}/%2e%2e"), "thing 1.0 comes from"),
        (python_package(WHEEL).replace(f"sha256:{SHA256}", ""), "thing 1.0 has no hash"),
        (python_package(WHEEL).replace("sha256:", "md5:"), "thing 1.0 has only a md5 hash"),
        (python_package(WHEEL).replace(SHA256, "abcd"), "thing 1.0 has a malformed hash"),
        (python_package("other-1.0-py3-none-any.whl"), "thing 1.0 has a wheel of another"),
        (python_package("other-1.0.tar.gz"), "thing 1.0 has the source of another"),
        (python_package("thing-1.0-cp313-cp313-win_amd64.whl"), "no file for Linux"),
        (python_package("..%2f..%2fthing-1.0.tar.gz"), "unusual name"),
        ("", "does not say which thing"),
    ],
)  # fmt: skip
def test_a_python_package_that_cannot_be_honoured_is_refused_by_name(
    package: str, said: str
) -> None:
    assert said in refusal("uv.lock", uv_lock(package))


# --- Node -------------------------------------------------------------------------------------


def test_a_node_package_is_read_with_its_strongest_hash() -> None:
    [package] = read("web/package-lock.json", node_lock(integrity=f"sha1-AAAA sha512-{SHA512}"))

    assert (package.toolchain, package.name, package.version) == ("node", "thing", "1.0.0")
    assert package.stored_name == f"sha512-{'00' * 64}"


@pytest.mark.parametrize(
    "entry",
    [
        {"os": ["darwin", "win32"]},
        {"os": ["!linux"]},
        {"cpu": ["arm64"]},
        {"libc": ["musl"]},
        {"link": True, "resolved": "packages/thing"},
        {"inBundle": True, "resolved": None, "integrity": None},
        {"resolved": "file:vendor/thing.tgz"},
    ],
)
def test_what_needs_no_download_is_left_out(entry: dict[str, Any]) -> None:
    assert read("package-lock.json", node_lock(**entry)) == ()


@pytest.mark.parametrize(
    ("entry", "said"),
    [
        ({"resolved": "https://npm.evil.example/thing.tgz"}, "thing 1.0.0 comes from https://npm."),
        ({"resolved": "git+ssh://git@github.com/a/b.git#c"}, "thing 1.0.0 comes from git+ssh:"),
        ({"resolved": f"{NPM}.evil.example/thing.tgz"}, "thing 1.0.0 comes from"),
        ({"resolved": f"{NPM}/../thing.tgz"}, "thing 1.0.0 comes from"),
        ({"resolved": f"{NPM}/a?b=c"}, "thing 1.0.0 comes from"),
        ({"resolved": f"{NPM}/a b\r\nHost: x"}, "thing 1.0.0 comes from"),
        ({"resolved": None}, "no `resolved` address"),
        ({"integrity": None}, "thing 1.0.0 has no hash"),
        ({"integrity": "sha1-2jmj7l5rSw0yVb/vlWAYkK/YBwk="}, "has only a sha1 hash"),
        ({"integrity": "sha512-AAAA"}, "malformed hash"),
        ({"integrity": "sha512-!!"}, "unreadable hash"),
    ],
)  # fmt: skip
def test_a_node_package_that_cannot_be_honoured_is_refused_by_name(
    entry: dict[str, Any], said: str
) -> None:
    assert said in refusal("package-lock.json", node_lock(**entry))


def test_a_message_stays_on_one_line() -> None:
    assert "thing 1?2 has no hash" in refusal(
        "package-lock.json", node_lock(version="1\n2", integrity=None)
    )


def test_an_old_package_lock_is_refused() -> None:
    assert "lockfileVersion" in refusal("package-lock.json", '{"lockfileVersion": 1}')


# --- Rust -------------------------------------------------------------------------------------


def test_a_crate_comes_from_crates_io() -> None:
    [package] = read("Cargo.lock", cargo_lock(version="1.0.0+build"))

    assert package.url == "https://static.crates.io/crates/thing/thing-1.0.0%2Bbuild.crate"
    assert package.file_name == "thing-1.0.0+build.crate"


@pytest.mark.parametrize(
    ("lock", "said"),
    [
        (cargo_lock(source="git+https://github.com/a/b#c"), "thing 1.0.0 comes from git+"),
        (cargo_lock(source="registry+https://evil.example/index"), "thing 1.0.0 comes from"),
        (cargo_lock(checksum=None), "thing 1.0.0 has no hash"),
        (cargo_lock(name="../../thing"), "no crate's name"),
        (cargo_lock(version="1/../../x"), "no crate's name"),
    ],
)
def test_a_crate_that_cannot_be_honoured_is_refused_by_name(lock: str, said: str) -> None:
    assert said in refusal("Cargo.lock", lock)


# --- any --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("uv.lock", "[[package"),
        ("uv.lock", "package = 1"),
        ("uv.lock", "[[package]]\nname = 1"),
        ("uv.lock", uv_lock(dependencies='{ name = "x", marker = "((((" }')),
        ("uv.lock", "a = " + "[" * 100_000),
        ("Cargo.lock", "package = [1]"),
        ("package-lock.json", "[" * 100_000),
        ("package-lock.json", "[]"),
        ("package-lock.json", '{"lockfileVersion": 3, "packages": {"node_modules/a": 1}}'),
    ],
)
def test_a_malformed_lockfile_is_refused(name: str, content: str) -> None:
    refusal(name, content)


def test_a_lockfile_that_is_not_text_is_refused() -> None:
    with pytest.raises(LockfileError, match="cannot be read"):
        locked_packages({"Cargo.lock": b"\xff\xfe"}, TOOLCHAINS)


def test_amps_own_lockfiles_can_be_read() -> None:
    """Three real ones, each with hundreds of packages."""
    root = Path(__file__).resolve().parents[3]
    lockfiles = ("uv.lock", "Cargo.lock", "workers/sandbox/package-lock.json")

    packages = locked_packages({path: (root / path).read_bytes() for path in lockfiles}, TOOLCHAINS)

    by_toolchain = [package.toolchain for package in packages]
    assert by_toolchain.count("python") > 80
    assert by_toolchain.count("rust") > 80
    assert by_toolchain.count("node") > 20
    names = {package.name for package in packages}
    assert {"pytest", "serde", "wrangler"} <= names
    # Only the groups of the workspace's root have them.
    assert {"ruff", "pyright", "pip-audit"} <= names
    # What only another system needs is in the lockfiles, and not here.
    assert "colorama" not in names
    assert not any(name.startswith("@esbuild/win32") for name in names)
