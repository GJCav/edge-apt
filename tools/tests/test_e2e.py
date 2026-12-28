from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from edgeapt.e2e import build_e2e_test_cases
from edgeapt.e2e import clear_e2e_apt_cache
from edgeapt.e2e import docker_e2e_command_args
from edgeapt.e2e import docker_install_args
from edgeapt.e2e import docker_remove_args
from edgeapt.e2e import E2ETestCase
from edgeapt.e2e import E2ECommandContext
from edgeapt.e2e import group_e2e_test_cases
from edgeapt.e2e import run_e2e
from edgeapt.e2e import validate_e2e_repository
from edgeapt.e2e import validate_e2e_scope
from edgeapt.e2e import _run_checked  # pyright: ignore[reportPrivateUsage]
from edgeapt.errors import CommandError
from edgeapt.errors import ValidationError
from edgeapt.package_manifest import PACKAGE_MANIFEST_SCHEMA
from edgeapt.util import write_json
from tests.factories import make_artifact
from tests.factories import make_deb_key
from tests.factories import make_lock
from tests.factories import make_publication


def test_e2e_matrix_groups_by_suite_then_arch_then_source() -> None:
    doggo = make_deb_key(package="doggo", deb_version="1.1.7-1")
    hello = make_deb_key(package="edgeapt-hello", deb_version="0.1.0-1")
    lock = make_lock(
        artifacts=(make_artifact(deb_key=doggo), make_artifact(deb_key=hello)),
        publications=(
            make_publication(deb_key=doggo, suite="resolute", source_id="doggo"),
            make_publication(deb_key=doggo, suite="focal", source_id="doggo"),
            make_publication(
                deb_key=hello,
                suite="jammy",
                source_id="hello",
                commands=(("edgeapt-hello",),),
            ),
        ),
    )

    groups = group_e2e_test_cases(build_e2e_test_cases(lock))

    assert [(group.suite, group.arch) for group in groups] == [
        ("focal", "amd64"),
        ("jammy", "amd64"),
        ("resolute", "amd64"),
    ]
    assert groups[0].cases[0].source_id == "doggo"
    assert groups[1].cases[0].source_id == "hello"


def test_e2e_matrix_filters_by_suite_source_and_package() -> None:
    doggo = make_deb_key(package="doggo", deb_version="1.1.7-1")
    hello = make_deb_key(package="edgeapt-hello", deb_version="0.1.0-1")
    lock = make_lock(
        artifacts=(make_artifact(deb_key=doggo), make_artifact(deb_key=hello)),
        publications=(
            make_publication(deb_key=doggo, suite="focal", source_id="doggo"),
            make_publication(deb_key=doggo, suite="noble", source_id="doggo"),
            make_publication(deb_key=hello, suite="noble", source_id="hello"),
        ),
    )

    cases = build_e2e_test_cases(
        lock,
        suite_filter="noble",
        source_filters=("doggo",),
        package_filter="doggo",
    )

    assert [(case.suite, case.source_id, case.package) for case in cases] == [
        ("noble", "doggo", "doggo")
    ]


def test_e2e_install_uses_package_version_pin() -> None:
    case = _case()

    assert docker_install_args("container-id", case) == (
        "docker",
        "exec",
        "container-id",
        "env",
        "DEBIAN_FRONTEND=noninteractive",
        "apt-get",
        "install",
        "-y",
        "doggo=1.1.7-1",
    )


def test_e2e_command_uses_argv() -> None:
    case = _case()

    assert docker_e2e_command_args("container-id", case) == (
        "docker",
        "exec",
        "container-id",
        "doggo",
        "--version",
    )


def test_e2e_removes_package_after_validation() -> None:
    case = _case()

    assert docker_remove_args("container-id", case) == (
        "docker",
        "exec",
        "container-id",
        "env",
        "DEBIAN_FRONTEND=noninteractive",
        "apt-get",
        "remove",
        "-y",
        "doggo",
    )


def test_e2e_rejects_unknown_suite_filter() -> None:
    with pytest.raises(ValidationError, match="unsupported e2e suite"):
        build_e2e_test_cases(make_lock(), suite_filter="unknown")


def test_e2e_keeps_multiple_commands_in_one_install_case() -> None:
    key = make_deb_key(package="foo")
    lock = make_lock(
        artifacts=(make_artifact(deb_key=key),),
        publications=(
            make_publication(
                deb_key=key,
                commands=(("foo", "--version"), ("foo", "--help")),
            ),
        ),
    )

    cases = build_e2e_test_cases(lock)

    assert len(cases) == 1
    assert cases[0].commands == (("foo", "--help"), ("foo", "--version"))


def test_e2e_source_filter_keeps_only_matching_claim_commands() -> None:
    key = make_deb_key(package="foo")
    lock = make_lock(
        artifacts=(make_artifact(deb_key=key),),
        publications=(
            make_publication(
                deb_key=key,
                source_commands=(
                    ("foo-old", (("foo", "--version"),)),
                    (
                        "foo-new",
                        (("foo", "--version"), ("foo-extra", "--version")),
                    ),
                ),
            ),
        ),
    )

    cases = build_e2e_test_cases(lock, source_filters=("foo-old",))

    assert len(cases) == 1
    assert cases[0].source_ids == ("foo-old",)
    assert cases[0].commands == (("foo", "--version"),)


def test_e2e_runs_arch_all_package_on_amd64() -> None:
    key = make_deb_key(package="example-font", arch="all")
    lock = make_lock(
        artifacts=(make_artifact(deb_key=key),),
        publications=(make_publication(deb_key=key),),
    )

    cases = build_e2e_test_cases(lock)

    assert len(cases) == 1
    assert cases[0].arch == "amd64"


def test_e2e_rejects_invalid_jobs_before_starting_docker() -> None:
    with pytest.raises(ValidationError, match="jobs must be a positive integer"):
        run_e2e(jobs=0)


def test_e2e_rejects_clear_cache_when_cache_is_disabled() -> None:
    with pytest.raises(ValidationError, match="clear_apt_cache"):
        run_e2e(apt_cache=False, clear_apt_cache=True)


def test_e2e_rejects_unsupported_architecture_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = subprocess.CompletedProcess(
        args=["apt-get", "update"],
        returncode=0,
        stdout="",
        stderr=(
            "N: Skipping acquire of configured file 'main/binary-all/Packages' "
            "as repository 'https://example.test jammy InRelease' doesn't support "
            "architecture 'all'\n"
        ),
    )

    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return result

    monkeypatch.setattr("edgeapt.e2e.subprocess.run", run)

    with pytest.raises(CommandError, match="doesn't support architecture"):
        _run_checked(
            ("apt-get", "update"),
            E2ECommandContext(stage="setup", suite="jammy", arch="all"),
        )


def test_clear_e2e_apt_cache_removes_archives(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("edgeapt.e2e.E2E_APT_CACHE_DIR", tmp_path)
    archive = tmp_path / "noble-amd64" / "archives" / "package.deb"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"package")

    clear_e2e_apt_cache("noble", "amd64")

    assert not archive.exists()
    assert archive.parent.exists()


def test_e2e_rejects_stale_generated_repository(tmp_path: Path) -> None:
    lock = make_lock()
    manifest = tmp_path / "packages.json"
    write_json(
        manifest,
        {
            "schema": PACKAGE_MANIFEST_SCHEMA,
            "profile": "test",
            "generated_at": "2026-07-04T00:00:00Z",
            "packages": [],
        },
    )

    with pytest.raises(ValidationError, match="test repository is stale"):
        validate_e2e_repository(lock, manifest)


def test_e2e_accepts_repository_generated_from_current_lock(tmp_path: Path) -> None:
    lock = make_lock()
    manifest = tmp_path / "packages.json"
    write_json(
        manifest,
        {
            "schema": PACKAGE_MANIFEST_SCHEMA,
            "profile": "test",
            "generated_at": lock.generated_at,
            "packages": [],
        },
    )

    assert validate_e2e_repository(lock, manifest) is None


def test_e2e_reads_scoped_repository_manifest(tmp_path: Path) -> None:
    lock = make_lock()
    manifest = tmp_path / "packages.json"
    write_json(
        manifest,
        {
            "schema": PACKAGE_MANIFEST_SCHEMA,
            "profile": "test",
            "generated_at": lock.generated_at,
            "scope": {"sources": ["bar", "foo"]},
            "packages": [],
        },
    )

    assert validate_e2e_repository(lock, manifest) == ("bar", "foo")


def test_e2e_scoped_repository_requires_matching_source_filter() -> None:
    with pytest.raises(ValidationError, match="requires at least one --source"):
        validate_e2e_scope(("foo",), ())
    with pytest.raises(ValidationError, match="outside the generated"):
        validate_e2e_scope(("foo",), ("bar",))

    validate_e2e_scope(("bar", "foo"), ("foo",))


def _case() -> E2ETestCase:
    return E2ETestCase(
        suite="noble",
        arch="amd64",
        source_ids=("doggo",),
        package="doggo",
        version="1.1.7-1",
        commands=(("doggo", "--version"),),
    )


@pytest.mark.parametrize(
    ("automatic", "version", "blocked"),
    [
        (False, "", False),
        (True, "0.10.0-1", False),
        (True, "0.11.0-1", False),
        (True, "0.11.0-1", True),
    ],
)
def test_e2e_pinned_case_after_dependency(
    monkeypatch: pytest.MonkeyPatch, automatic: bool, version: str, blocked: bool
) -> None:
    from edgeapt.e2e import E2EGroup, _run_group  # pyright: ignore[reportPrivateUsage]

    cases = tuple(
        E2ETestCase(
            suite="noble",
            arch="amd64",
            source_ids=(name,),
            package=name,
            version=pin,
            commands=((name, "--version"),),
        )
        for name, pin in (("yazi", "26.5.6-1"), ("zoxide", "0.10.0-1"))
    )
    calls: list[list[str]] = []

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        out = ""
        if args[:2] == ["docker", "run"]:
            out = "cid"
        elif args[3:] == ["apt-mark", "showauto", "zoxide"]:
            out = "zoxide\n" if automatic else ""
        elif args[3:] == ["dpkg-query", "-W", "-f=${Version}", "zoxide"]:
            out = version
        elif args[3:] == ["dpkg", "--remove", "zoxide"] and blocked:
            return subprocess.CompletedProcess(args, 1, "", "dependency problems")
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr("edgeapt.e2e.subprocess.run", run)
    group = E2EGroup(suite="noble", arch="amd64", image="ubuntu:24.04", cases=cases)

    def exercise() -> None:
        _run_group(
            group=group, port=12345, test_keyring="/test.gpg", apt_cache=False, on_event=None
        )

    install = list(docker_install_args("cid", cases[1]))
    remove = ["docker", "exec", "cid", "dpkg", "--remove", "zoxide"]
    if blocked:
        with pytest.raises(CommandError, match="dependency problems"):
            exercise()
        assert install not in calls
        assert calls[-1] == ["docker", "rm", "-f", "cid"]
        return

    exercise()
    query = ["docker", "exec", "cid", "dpkg-query", "-W", "-f=${Version}", "zoxide"]
    assert (query in calls) == automatic
    assert (remove in calls) == (automatic and version != cases[1].version)
    if remove in calls:
        assert calls.index(list(docker_remove_args("cid", cases[0]))) < calls.index(remove)
        assert calls.index(remove) < calls.index(install)
    assert calls.index(install) < calls.index(["docker", "exec", "cid", "zoxide", "--version"])
