import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TOKEN_MOUNT = "/run/secrets/upstox-token.json"


@pytest.mark.parametrize("compose_path", ["compose.yaml", "deploy/compose.yaml"])
def test_live_runtime_is_opt_in_and_token_isolated(compose_path: str) -> None:
    services = yaml.safe_load((ROOT / compose_path).read_text())["services"]
    runtime = services["live-runtime"]
    assert runtime["profiles"] == ["live-trials"]
    assert runtime["command"] == ["python", "-m", "app.cli.supervise_live_runtime"]
    assert runtime["stop_grace_period"] == "12s"
    assert "ports" not in runtime
    # Local runs stay manual; the VPS restarts after a crash (explicit stops still hold).
    assert runtime.get("restart") == (None if compose_path == "compose.yaml" else "unless-stopped")
    assert runtime["environment"]["UPSTOX_TOKEN_FILE"] == TOKEN_MOUNT
    for flag in ("LIVE_DATA_ENABLED", "LIVE_TRIALS_ENABLED", "LIVE_PAPER_ENABLED"):
        # Local compose hard-codes off; the VPS reads its server-only env file, default off.
        expected = "false" if compose_path == "compose.yaml" else f"${{{flag}:-false}}"
        assert runtime["environment"][flag] == expected
        if compose_path != "compose.yaml":
            assert services["api"]["environment"][flag] == expected
    (token,) = runtime["volumes"]
    assert token["type"] == "bind"
    assert token["target"] == TOKEN_MOUNT
    assert token["read_only"] is True
    assert token["bind"]["create_host_path"] is False

    for name, service in services.items():
        if name != "live-runtime":
            assert "UPSTOX_TOKEN_FILE" not in service.get("environment", {})
            assert "upstox-token.json" not in str(service)
    if compose_path == "compose.yaml":
        for name in ("api", "worker"):
            assert "/app/data/credentials" in services[name]["tmpfs"]
    else:
        assert runtime["image"] == services["api"]["image"] == services["worker"]["image"]
        assert "/opt/stockbot/secrets/" in token["source"]
    assert "data" in (ROOT / ".dockerignore").read_text().splitlines()


@pytest.mark.parametrize(
    ("enable_data", "code", "status"),
    [("false", 0, "DISABLED"), ("true", 1, "PAPER_DISABLED")],
)
def test_supervised_runtime_respects_disabled_paper_flags(
    tmp_path: Path, enable_data: str, code: int, status: str
) -> None:
    process = subprocess.run(
        [sys.executable, "-m", "app.cli.supervise_live_runtime"],
        cwd=tmp_path,
        env={
            "PYTHONPATH": str(ROOT),
            "STOCKBOT_ENV": "development",
            "LIVE_DATA_ENABLED": enable_data,
            "UPSTOX_TOKEN_FILE": str(tmp_path / "absent-token.json"),
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert process.returncode == code, process.stderr
    assert json.loads(process.stdout) == {"status": status}


@pytest.mark.parametrize("runtime_state", ["stopped", "still_running", "stop_failed"])
def test_release_requires_runtime_stopped_before_migration(
    tmp_path: Path, runtime_state: str
) -> None:
    compose_dir = tmp_path / "backend" / "deploy"
    compose_dir.mkdir(parents=True)
    (compose_dir / "compose.yaml").touch()
    (tmp_path / "research.env").write_text("BACKEND_IMAGE=fixture\n")
    release = (ROOT / "deploy/vps-release.sh").read_text().replace("/opt/stockbot", str(tmp_path))
    script = tmp_path / "release.sh"
    script.write_text(release)
    for name in ("flock", "curl"):
        stub = tmp_path / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o700)
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$DOCKER_TRACE"\n'
        'case "$*" in\n'
        '  *"stop -t 12 live-runtime") [ "$RUNTIME_STATE" != stop_failed ] ;;\n'
        '  *"ps -q live-runtime")\n'
        '    if [ "$RUNTIME_STATE" = still_running ]; then echo fixture-container; fi ;;\n'
        "esac\n"
    )
    docker.chmod(0o700)
    trace = tmp_path / "docker.trace"
    process = subprocess.run(
        ["bash", str(script)],
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.defpath}",
            "SSH_ORIGINAL_COMMAND": f"backend {'a' * 40}",
            "DOCKER_TRACE": str(trace),
            "RUNTIME_STATE": runtime_state,
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    calls = trace.read_text().splitlines()
    stop = next(index for index, call in enumerate(calls) if "stop -t 12 live-runtime" in call)
    if runtime_state != "stopped":
        assert process.returncode != 0
        assert not any("alembic upgrade" in call for call in calls)
        return
    assert process.returncode == 0, process.stderr
    confirm = next(index for index, call in enumerate(calls) if "ps -q live-runtime" in call)
    migrate = next(index for index, call in enumerate(calls) if "alembic upgrade head" in call)
    assert stop < confirm < migrate
    assert not any("live-runtime" in call for call in calls[migrate:])
