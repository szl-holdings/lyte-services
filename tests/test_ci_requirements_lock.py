"""Hash-locked dependency closures used by CI and the container image.

requirements.txt and requirements-test.txt carry the top-level pins (they mirror
pyproject.toml, which tools/verify_release_scaffolding.py checks). CI and the
Dockerfile install from requirements/ci/{runtime,test,granite-adapter}.txt
instead: complete closures compiled by ``uv pip compile --universal
--generate-hashes`` and installed with ``pip install --require-hashes``. This
contract fails when a lock drifts from the top-level pins (for example after a
Dependabot bump of requirements.txt), when a lock entry is unpinned or unhashed,
or when CI or the image installs anything outside the hashed closures.
Standard library and pytest only; executes no repository code.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_LOCK = "requirements/ci/runtime.txt"
TEST_LOCK = "requirements/ci/test.txt"
GRANITE_ADAPTER_LOCK = "requirements/ci/granite-adapter.txt"
_TOP_LEVEL = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;]+)$")
_LOCKED = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)\s*(?:;\s*([^\\]+?))?\s*\\?$")
_HASH = re.compile(r"^\s+--hash=sha256:[0-9a-f]{64}(?:\s*\\)?$")
_PIP_INSTALL = re.compile(r"python -m pip install\b([^\n&;|]*)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def top_level_pins(text: str) -> dict[str, str]:
    """{normalized name: version} for one top-level requirements file."""
    pins: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("-r "):
            continue
        match = _TOP_LEVEL.fullmatch(line)
        if match is None:
            raise ValueError(f"top-level requirement is not an exact pin: {line!r}")
        pins[_norm(match.group(1))] = match.group(2)
    return pins


def locked_entries(text: str) -> dict[str, tuple[str, str, int]]:
    """{normalized name: (version, marker, hash count)}; every entry must be hashed."""
    entries: dict[str, tuple[str, str, int]] = {}
    current: str | None = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if _HASH.fullmatch(raw):
            if current is None:
                raise ValueError("hash line without a requirement")
            version, marker, count = entries[current]
            entries[current] = (version, marker, count + 1)
            continue
        match = _LOCKED.fullmatch(raw.rstrip())
        if match is None:
            raise ValueError(f"lock line is not an exact hashed pin: {raw!r}")
        current = _norm(match.group(1))
        if current in entries:
            raise ValueError(f"duplicate lock entry: {current}")
        entries[current] = (match.group(2), (match.group(3) or "").strip(), 0)
    unhashed = sorted(name for name, (_, _, count) in entries.items() if count == 0)
    if unhashed:
        raise ValueError(f"lock entries without hashes: {unhashed}")
    return entries


def drift(pins: dict[str, str], lock: dict[str, tuple[str, str, int]]) -> list[str]:
    problems = []
    for name, version in sorted(pins.items()):
        if name not in lock:
            problems.append(f"{name}=={version} is missing from the lock")
        elif lock[name][0] != version:
            problems.append(f"{name}=={version} is locked at {lock[name][0]}")
    return problems


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_runtime_lock_matches_requirements_txt() -> None:
    pins = top_level_pins(_read("requirements.txt"))
    assert drift(pins, locked_entries(_read(RUNTIME_LOCK))) == []


def test_test_lock_matches_runtime_and_test_requirements() -> None:
    pins = {**top_level_pins(_read("requirements.txt")),
            **top_level_pins(_read("requirements-test.txt"))}
    assert drift(pins, locked_entries(_read(TEST_LOCK))) == []


def test_granite_adapter_lock_adds_the_granite_pandas_pin() -> None:
    # The granite-adapter job needs pandas only; tsfm_public and torch are doubles.
    project = tomllib.loads(_read("pyproject.toml"))["project"]
    granite = top_level_pins("\n".join(project["optional-dependencies"]["granite"]))
    pins = {**top_level_pins(_read("requirements.txt")),
            **top_level_pins(_read("requirements-test.txt")),
            "pandas": granite["pandas"]}
    lock = locked_entries(_read(GRANITE_ADAPTER_LOCK))
    assert drift(pins, lock) == []
    assert "torch" not in lock and "granite-tsfm" not in lock


@pytest.mark.parametrize(("inner", "outer"), [
    (RUNTIME_LOCK, TEST_LOCK),
    (TEST_LOCK, GRANITE_ADAPTER_LOCK),
])
def test_smaller_closures_are_identical_inside_larger_ones(inner: str, outer: str) -> None:
    # One closure: the image, the test jobs and the granite lane must resolve
    # shared packages to the same versions. Markers may widen in a larger
    # closure (python-dateutil needs tzdata everywhere; psycopg only on win32).
    small = locked_entries(_read(inner))
    large = locked_entries(_read(outer))
    assert set(small) <= set(large)
    assert {name: entry[0] for name, entry in small.items()} == {
        name: large[name][0] for name in small
    }


def test_ci_installs_only_hashed_closures_and_the_package_without_deps() -> None:
    workflow = _read(".github/workflows/compiler.yml")
    installs = [args.split() for args in _PIP_INSTALL.findall(workflow)]
    assert installs, "compiler.yml installs nothing"
    allowed = (
        ["--require-hashes", "--only-binary=:all:", "--requirement", TEST_LOCK],
        ["--require-hashes", "--only-binary=:all:", "--requirement", RUNTIME_LOCK],
        ["--require-hashes", "--only-binary=:all:", "--requirement", GRANITE_ADAPTER_LOCK],
        ["--no-deps", "--editable", "."],
    )
    assert [args for args in installs if args not in allowed] == []
    assert workflow.count("--no-deps --editable .") == workflow.count("--require-hashes")
    assert "requirements-test.txt --editable" not in workflow
    assert "--requirement requirements.txt" not in workflow


def test_container_installs_the_hashed_runtime_closure() -> None:
    dockerfile = _read("Dockerfile")
    assert f"COPY {RUNTIME_LOCK} " in dockerfile
    assert "--require-hashes" in dockerfile and "--only-binary=:all:" in dockerfile
    assert "--requirement requirements.txt" not in dockerfile


def test_dependabot_keeps_the_hashed_closures_current() -> None:
    dependabot = _read(".github/dependabot.yml")
    # Single cross-directory Python update prevents split/contradictory bot PRs.
    # Lockfile closure tests above still fail closed if the generated closure
    # does not match the proposed top-level metadata.
    assert dependabot.count('package-ecosystem: "pip"') == 1
    assert re.search(
        r'package-ecosystem:\s*"pip"\s+directories:\s*'
        r'-\s*"/"\s+-\s*"/requirements/ci"',
        dependabot,
    )
    assert re.search(r'group-by:\s*dependency-name', dependabot)


def test_negative_control_drift_and_unhashed_entries_fail() -> None:
    lock = locked_entries(
        "fastapi==0.162.0 \\\n"
        "    --hash=sha256:" + "a" * 64 + "\n"
        "uvloop==0.23.0 ; sys_platform != 'win32' \\\n"
        "    --hash=sha256:" + "b" * 64 + " \\\n"
        "    --hash=sha256:" + "c" * 64 + "\n"
    )
    assert lock == {
        "fastapi": ("0.162.0", "", 1),
        "uvloop": ("0.23.0", "sys_platform != 'win32'", 2),
    }
    assert drift({"fastapi": "0.163.0"}, lock) == ["fastapi==0.163.0 is locked at 0.162.0"]
    assert drift({"httpx": "0.28.1"}, lock) == ["httpx==0.28.1 is missing from the lock"]
    with pytest.raises(ValueError, match="without hashes"):
        locked_entries("fastapi==0.162.0\n")
    with pytest.raises(ValueError, match="not an exact hashed pin"):
        locked_entries("fastapi>=0.162 \\\n    --hash=sha256:" + "a" * 64 + "\n")
    with pytest.raises(ValueError, match="not an exact pin"):
        top_level_pins("fastapi>=0.162\n")
    assert top_level_pins("-r requirements.txt\nPyJWT[crypto]==2.15.1\n") == {"pyjwt": "2.15.1"}


@pytest.mark.parametrize("path", [RUNTIME_LOCK, TEST_LOCK, GRANITE_ADAPTER_LOCK])
def test_packaging_pin_is_shared_and_rejects_stale_or_unhashed_lock(path: str) -> None:
    pin = top_level_pins(_read("requirements-test.txt"))["packaging"]
    entry = locked_entries(_read(path))["packaging"]
    assert entry[0] == pin and entry[1] == "" and entry[2] > 0
    stale = locked_entries("packaging==0.0.0 " + chr(92) + "\n    --hash=sha256:" + "a" * 64 + "\n")
    assert drift({"packaging": pin}, stale)
    with pytest.raises(ValueError, match="without hashes"):
        locked_entries(f"packaging=={pin}\n")


def _httpx_binding(text: str) -> tuple[str, frozenset[str]]:
    version, marker, count = locked_entries(text)["httpx"]
    assert not marker, "httpx must be available across the supported matrix"
    lines = iter(text.splitlines())
    next(line for line in lines if line.startswith("httpx=="))
    hashes = set()
    for line in lines:
        if not _HASH.fullmatch(line):
            break
        hashes.add(re.search(r"sha256:([0-9a-f]{64})", line).group(1))
    assert len(hashes) == count, "duplicate or missing httpx hashes"
    return version, frozenset(hashes)


def _assert_httpx_binding(pin: str, locks: list[str]) -> None:
    bindings = [_httpx_binding(text) for text in locks]
    assert all(version == pin for version, _ in bindings), "httpx pin drift"
    assert all(binding == bindings[0] for binding in bindings), "httpx hash drift"


def test_httpx_binding_agrees_in_all_three_closures() -> None:
    _assert_httpx_binding(
        top_level_pins(_read("requirements.txt"))["httpx"],
        [_read(path) for path in (RUNTIME_LOCK, TEST_LOCK, GRANITE_ADAPTER_LOCK)],
    )


def test_httpx_binding_negative_controls() -> None:
    def fixture(version: str, digest: str) -> str:
        return f"httpx=={version} \\\n    --hash=sha256:{digest * 64}\n"

    valid = fixture("0.29.0", "a")
    _assert_httpx_binding("0.29.0", [valid, valid, valid])
    with pytest.raises(AssertionError, match="pin drift"):
        _assert_httpx_binding("0.29.0", [valid, fixture("0.28.1", "a"), valid])
    with pytest.raises(AssertionError, match="hash drift"):
        _assert_httpx_binding("0.29.0", [valid, valid, fixture("0.29.0", "b")])
    with pytest.raises(ValueError, match="without hashes"):
        _assert_httpx_binding("0.29.0", [valid, "httpx==0.29.0\n", valid])


@pytest.mark.parametrize("path", [RUNTIME_LOCK, TEST_LOCK, GRANITE_ADAPTER_LOCK])
def test_fastapi_pin_rejects_stale_and_unhashed_closures(path: str) -> None:
    pin = top_level_pins(_read("requirements.txt"))["fastapi"]
    lock = locked_entries(_read(path))
    assert lock["fastapi"][0] == pin and lock["fastapi"][2] > 0
    old = locked_entries("fastapi==0.165.0 " + chr(92) + "\n    --hash=sha256:" + "a" * 64 + "\n")
    assert drift({"fastapi": "0.165.1"}, old)
    good = locked_entries("fastapi==0.165.1 " + chr(92) + "\n    --hash=sha256:" + "b" * 64 + "\n")
    assert drift({"fastapi": "0.165.1"}, good) == []
    with pytest.raises(ValueError, match="without hashes"):
        locked_entries("fastapi==0.165.1\n")
def _telemetry_binding(text: str, pins: dict[str, str]) -> dict[str, tuple[str, frozenset[str]]]:
    stable = pins["opentelemetry-api"]
    beta = pins["opentelemetry-instrumentation-fastapi"]
    assert pins["opentelemetry-sdk"] == stable, "telemetry API/SDK pin drift"
    expected = {
        "opentelemetry-api": stable,
        "opentelemetry-sdk": stable,
        "opentelemetry-instrumentation": beta,
        "opentelemetry-instrumentation-asgi": beta,
        "opentelemetry-instrumentation-fastapi": beta,
        "opentelemetry-semantic-conventions": beta,
        "opentelemetry-util-http": beta,
    }
    entries = locked_entries(text)
    assert not drift(expected, entries), "telemetry release family drift"
    bindings = {}
    for name, version in expected.items():
        _, marker, count = entries[name]
        assert not marker, f"{name} must be available across the supported matrix"
        lines = iter(text.splitlines())
        next(line for line in lines if line.startswith(f"{name}=="))
        hashes = set()
        for line in lines:
            if not _HASH.fullmatch(line):
                break
            hashes.add(re.search(r"sha256:([0-9a-f]{64})", line).group(1))
        assert len(hashes) == count, f"{name} duplicate or missing hashes"
        bindings[name] = (version, frozenset(hashes))
    return bindings


def _assert_telemetry_closure(pins: dict[str, str], locks: list[str]) -> None:
    bindings = [_telemetry_binding(text, pins) for text in locks]
    assert all(binding == bindings[0] for binding in bindings), "telemetry hash drift"


def test_telemetry_release_family_is_bound_across_all_closures() -> None:
    _assert_telemetry_closure(
        top_level_pins(_read("requirements.txt")),
        [_read(path) for path in (RUNTIME_LOCK, TEST_LOCK, GRANITE_ADAPTER_LOCK)],
    )


def test_telemetry_release_family_negative_controls() -> None:
    pins = {
        "opentelemetry-api": "1.2.3",
        "opentelemetry-sdk": "1.2.3",
        "opentelemetry-instrumentation-fastapi": "0.4b3",
    }
    names = ["api", "sdk", "instrumentation", "instrumentation-asgi",
             "instrumentation-fastapi", "semantic-conventions", "util-http"]
    valid = "".join(
        f"opentelemetry-{name}=={('1.2.3' if name in ('api', 'sdk') else '0.4b3')} "
        + chr(92) + "\n    --hash=sha256:" + "a" * 64 + "\n"
        for name in names
    )
    _assert_telemetry_closure(pins, [valid, valid, valid])
    with pytest.raises(AssertionError, match="release family drift"):
        _assert_telemetry_closure(
            pins,
            [valid, valid.replace("semantic-conventions==0.4b3", "semantic-conventions==0.4b2")],
        )
    with pytest.raises(AssertionError, match="hash drift"):
        _assert_telemetry_closure(pins, [valid, valid.replace("a" * 64, "b" * 64)])
    with pytest.raises(ValueError, match="without hashes"):
        _assert_telemetry_closure(
            pins, [valid, valid.replace("    --hash=sha256:" + "a" * 64 + "\n", "", 1)]
        )
