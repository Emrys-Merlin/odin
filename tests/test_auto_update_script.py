"""The host wrapper `deploy/systemd/odin-auto-update-status`, run with a stub `podman` on PATH.

The stub prints canned `podman auto-update` output; nothing touches the network or a real
podman. Only the format of `last_run` is checked, never its value.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "deploy" / "systemd" / "odin-auto-update-status"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [k for k, _ in pairs]
    assert len(keys) == len(set(keys)), f"duplicate keys: {keys}"
    return dict(pairs)


def run_wrapper(tmp_path: Path, output: str, exit_status: int = 0) -> tuple[int, dict]:
    """Run `odin-auto-update-status run` against a podman that prints `output`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "args").write_text("")
    podman = bin_dir / "podman"
    podman.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" > "{bin_dir}/args"\n'
        f"printf '%s' {shell_quote(output)}\n"
        f"exit {exit_status}\n"
    )
    podman.chmod(0o755)
    status_dir = tmp_path / "host-status"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "ODIN_HOST_STATUS_DIR": str(status_dir),
        "INVOCATION_ID": "0123abcd",
    }
    done = subprocess.run(
        ["bash", str(SCRIPT), "run"], env=env, capture_output=True, text=True, check=False
    )
    args = (bin_dir / "args").read_text().splitlines()
    assert args == ["auto-update", "--format", "{{.ContainerName}} {{.Updated}}"]
    text = (status_dir / "auto-update.json").read_text()
    return done.returncode, json.loads(text, object_pairs_hook=no_duplicates)


def shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def test_keys_units_by_container(tmp_path: Path) -> None:
    code, doc = run_wrapper(tmp_path, "odin false\nsignal-api true\n")

    assert code == 0
    assert doc["version"] == 1
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", doc["last_run"])
    assert doc["result"] == "ok"
    assert doc["units"] == {"odin": "false", "signal-api": "true"}
    assert list(doc["units"]) == ["odin", "signal-api"]
    assert doc["invocation"] == "0123abcd"
    assert doc["exit_status"] == 0


def test_rolled_back_container(tmp_path: Path) -> None:
    code, doc = run_wrapper(tmp_path, "odin rolled back\nsignal-api false\n", exit_status=125)

    assert code == 125
    assert doc["result"] == "rolled_back"
    assert doc["units"] == {"odin": "rolled back", "signal-api": "false"}


@pytest.mark.parametrize(
    ("output", "kept", "result"),
    [
        # Two containers of one pod, as `{{.Unit}}` printed them: the same name twice.
        ("odin-pod.service false\nodin-pod.service false\n", "false", "ok"),
        ("odin-pod.service false\nodin-pod.service true\n", "true", "ok"),
        ("odin-pod.service rolled back\nodin-pod.service true\n", "rolled back", "rolled_back"),
        ("odin-pod.service failed\nodin-pod.service rolled back\n", "failed", "failed"),
    ],
)
def test_repeated_name_keeps_the_worst_value(
    tmp_path: Path, output: str, kept: str, result: str
) -> None:
    _, doc = run_wrapper(tmp_path, output)

    assert doc["units"] == {"odin-pod.service": kept}
    assert doc["result"] == result


def test_no_output_has_no_units(tmp_path: Path) -> None:
    code, doc = run_wrapper(tmp_path, "", exit_status=125)

    assert code == 125
    assert doc["result"] == "failed"
    assert doc["units"] == {}
