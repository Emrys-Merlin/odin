"""The host script `deploy/systemd/odin-signal-snapshot`, run with stub `podman` and `systemctl`.

The stubs live in a temporary directory put first on PATH; nothing touches the network, a real
podman or a real systemd.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "deploy" / "systemd" / "odin-signal-snapshot"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

# Like podman 5.4.2: the export ends up 644 whatever the umask. With --output it creates the file
# 644; to stdout it makes the file behind its stdout 644, the worst case for the script.
PODMAN = """#!/usr/bin/env bash
echo "podman $*" >>"$STUB_LOG"
case "$1 $2" in
"auto-update --dry-run") echo "signal-api ${STUB_PENDING:-pending}" ;;
"container inspect") printf 'image=docker.io/example/signal-api:latest\\nimage_id=abc\\n' ;;
"volume export")
    [[ -n "${STUB_EXPORT_FAIL:-}" ]] && { echo partial; exit 1; }
    if [[ "$4" == --output ]]; then
        echo volume-data >"$5"
        chmod 644 "$5"
    else
        echo volume-data
        out="$(readlink -f "/proc/$$/fd/1")"
        if [[ -f "$out" ]]; then chmod 644 "$out"; fi
    fi
    ;;
esac
"""

SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $*" >>"$STUB_LOG"
"""


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def host(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {"podman": PODMAN, "systemctl": SYSTEMCTL}.items():
        stub = bin_dir / name
        stub.write_text(body)
        stub.chmod(0o755)
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "ODIN_SNAPSHOT_DIR": str(tmp_path / "snapshots"),
        "STUB_LOG": str(tmp_path / "stub.log"),
    }


def run(env: dict[str, str], **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env={**env, **extra},
        capture_output=True,
        text=True,
        check=False,
    )


def tarballs(env: dict[str, str]) -> list[Path]:
    return sorted(Path(env["ODIN_SNAPSHOT_DIR"]).glob("odin-signal-*.tar"))


def test_tarball_is_mode_600_even_when_podman_writes_it_644(host: dict[str, str]) -> None:
    result = run(host)

    assert result.returncode == 0, result.stderr
    [tar] = tarballs(host)
    assert tar.read_text() == "volume-data\n"
    assert mode(tar) == 0o600
    assert mode(tar.with_suffix(".txt")) == 0o600
    assert mode(Path(host["ODIN_SNAPSHOT_DIR"])) == 0o700


def test_snapshots_of_earlier_runs_are_set_to_600(host: dict[str, str]) -> None:
    snapshots = Path(host["ODIN_SNAPSHOT_DIR"])
    snapshots.mkdir()
    old = snapshots / "odin-signal-20261129-211941.tar"
    old.write_text("old")
    old.chmod(0o644)

    # Even a run that takes no snapshot fixes them.
    result = run(host, STUB_PENDING="false")

    assert result.returncode == 0, result.stderr
    assert "no update pending" in result.stdout
    assert tarballs(host) == [old]
    assert mode(old) == 0o600


def test_failed_export_fails_and_restarts_signal_api(host: dict[str, str]) -> None:
    result = run(host, STUB_EXPORT_FAIL="1")

    assert result.returncode != 0
    assert tarballs(host) == []
    assert list(Path(host["ODIN_SNAPSHOT_DIR"]).glob("*.part")) == []
    calls = Path(host["STUB_LOG"]).read_text().splitlines()
    assert calls[-1] == "systemctl --user start signal-api.service"
