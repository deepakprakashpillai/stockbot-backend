"""One fail-closed engineering gate; never start capture or accept counted trades."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "contracts/paper-trial/scenario-matrix-v1.json"
ISOLATED_DATABASE_ENV = "STOCKBOT_PHASE10_ISOLATED_DATABASE_URL"


def validate_isolated_database(value: str) -> None:
    """Accept only an explicitly created empty loopback verification database."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    url = make_url(value)
    if (
        url.drivername != "postgresql+psycopg"
        or url.host not in {"127.0.0.1", "localhost", "::1"}
        or not re.fullmatch(r"stockbot_verify_[0-9a-f]{32}", url.database or "")
        or url.query
    ):
        raise ValueError("Database override must name an isolated loopback verification database")
    engine = create_engine(url, connect_args={"connect_timeout": 3})
    try:
        with engine.connect() as connection:
            objects = connection.scalar(
                text("""SELECT count(*) FROM pg_class c
              JOIN pg_namespace n ON n.oid=c.relnamespace
              WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','S')""")
            )
            if objects:
                raise ValueError("Verification database must be empty before migrations")
    finally:
        engine.dispose()


def safe_diagnostics(output: str, environment: dict[str, str]) -> str:
    """Keep bounded actionable errors while removing credentials and connection URLs."""
    for name, value in environment.items():
        if len(value) >= 6 and re.search(r"password|secret|token|access_key|api_key", name, re.I):
            output = output.replace(value, "[REDACTED]")
    output = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s<>\"']+", "[REDACTED_URL]", output)
    output = re.sub(r"(?i)\bBearer\s+[^\s\"']+", "Bearer [REDACTED]", output)
    output = re.sub(
        r"(?im)^(\s*(?:set-cookie|cookie|authorization)\s*:).*", r"\1 [REDACTED]", output
    )
    output = re.sub(
        r"(?im)(\b[\w.-]*(?:password|passwd|secret|token|access[_-]?key|api[_-]?key|authorization|cookie)[\w.-]*[\"']?\s*[:=]\s*).*$",
        r"\1[REDACTED]",
        output,
    )
    return "\n".join(output.splitlines()[-80:])[-8192:]


def junit_summary(path: Path) -> dict[str, Any]:
    modules: dict[str, dict[str, int]] = {}
    examples: list[dict[str, str]] = []
    seen: set[str] = set()
    for case in ET.parse(path).getroot().iter("testcase"):
        module = case.attrib.get("classname", "")
        row = modules.setdefault(module, {"passed": 0, "failed": 0, "skipped": 0})
        outcome = (
            "failed"
            if case.find("failure") is not None or case.find("error") is not None
            else "skipped"
            if case.find("skipped") is not None
            else "passed"
        )
        row[outcome] += 1
        if outcome == "failed":
            failure = case.find("failure")
            if failure is None:
                failure = case.find("error")
            assert failure is not None
            raw_message = failure.attrib.get("message", "")
            message = safe_diagnostics(
                raw_message.splitlines()[0] if raw_message else "Test failed", dict(os.environ)
            )[:2000]
            signature = re.sub(
                r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b", "[UUID]", message
            )
            signature = module + ":" + signature
            if signature not in seen and len(examples) < 100:
                seen.add(signature)
                examples.append(
                    {
                        "test": module + "::" + case.attrib.get("name", ""),
                        "message": message,
                        "details": safe_diagnostics(failure.text or raw_message, dict(os.environ)),
                    }
                )
    return {
        "modules": modules,
        **{
            key: sum(row[key] for row in modules.values())
            for key in ("passed", "failed", "skipped")
        },
        **({"failure_examples": examples} if examples else {}),
    }


def load_junit(path: Path) -> dict[str, Any]:
    try:
        return {**junit_summary(path), "report_status": "AVAILABLE"}
    except (OSError, ET.ParseError):
        return {
            "modules": {},
            "passed": 0,
            "failed": 0,
            "skipped": 0,
            "report_status": "INVALID" if path.exists() else "NOT_CREATED",
        }


def covered(modules: dict[str, Any], files: list[str]) -> bool:
    for file in files:
        name = file.removesuffix(".py").replace("/", ".")
        selected = [
            row for key, row in modules.items() if key == name or key.startswith(name + ".")
        ]
        if (
            not selected
            or not sum(row["passed"] for row in selected)
            or any(row["failed"] or row["skipped"] for row in selected)
        ):
            return False
    return True


def frozen_evidence(root: Path) -> dict[str, Any]:
    directory = root / "contracts/paper-trial"
    freeze = json.loads((directory / "specification-v1-draft1.json").read_text())
    digest = hashlib.sha256(
        json.dumps(
            freeze["specification"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    if digest != freeze["specification_sha256"]:
        raise ValueError("Frozen specification changed")
    sources = freeze["specification"]["sources"]
    for row in sources:
        if (
            hashlib.sha256((root.parent / row["workspace_path"]).read_bytes()).hexdigest()
            != row["sha256"]
        ):
            raise ValueError("Source fingerprint changed")
    baseline = json.loads((directory / "legacy-baseline-2026-11-24.json").read_text())
    for name, expected in baseline["files"].items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise ValueError("Historical/public fingerprint changed")
    return {
        "specification_sha256": digest,
        "source_hashes_verified": len(sources),
        "historical_public_hashes_verified": len(baseline["files"]),
    }


def code_identity(root: Path) -> str:
    fingerprints = {}
    for directory in ("app", "tests", "scripts", "migrations", "contracts"):
        for path in sorted((root / directory).rglob("*")):
            if path.is_file() and path.suffix in {".py", ".json", ".sh", ".sha256"}:
                fingerprints[str(path.relative_to(root))] = hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
    for name in ("pyproject.toml", "uv.lock"):
        fingerprints[name] = hashlib.sha256((root / name).read_bytes()).hexdigest()
    return hashlib.sha256(
        json.dumps(fingerprints, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def execute(argv: list[str], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    started = time.monotonic()
    try:
        completed = subprocess.run(
            argv,
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=1200,
            check=False,
        )
        code = completed.returncode
        output = completed.stdout.decode("utf-8", errors="replace")
    except OSError as exc:
        code = -1
        output = f"Process could not start: {exc.strerror}"
    except subprocess.TimeoutExpired as exc:
        code = -1
        captured = exc.stdout or b""
        output = "Process timed out\n" + (
            captured.decode("utf-8", errors="replace") if isinstance(captured, bytes) else captured
        )
    result = {
        "exit_code": code,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "status": "PASSED" if code == 0 else "FAILED",
    }
    if code != 0:
        markers = re.findall(r"^STOCKBOT_POSTGRES_STAGE=([a-z_]+)$", output, re.M)
        result["stage"] = markers[-1] if markers else "process"
        result["diagnostics"] = safe_diagnostics(
            output, env if env is not None else dict(os.environ)
        )
    return result


def verify(*, local_only: bool) -> dict[str, Any]:
    report: dict[str, Any] = {
        "version": "stockbot.expanded-verification.v1",
        "at": datetime.now(UTC).isoformat(),
        "engineering_verified": False,
        "counted_live_trial_assessed": False,
        "real_orders": False,
        "deployment_performed": False,
        "steps": {},
        "external_acceptance": [
            "ACTUAL_AUTHORIZED_SOURCE_FEED_BSE",
            "SUSTAINED_FULL_RUNTIME_LOAD",
            "RETENTION_AND_AUTHORIZED_NOTIFICATION_OPERATION",
            "FRONTEND_JOURNEY",
            "PARTNER_D01_D06_AND_MEASUREMENT_POLICY",
            "TWELVE_COMPLETED_TRADES_PER_MODEL_INDEX",
        ],
    }
    try:
        report["frozen_evidence"] = frozen_evidence(ROOT)
        matrix = json.loads(MATRIX.read_text())
        required = [file for row in matrix["scenarios"] for file in row["local"] + row["database"]]
        if any(not (ROOT / file).is_file() for file in required):
            raise ValueError("Scenario source missing")
    except (OSError, KeyError, ValueError):
        report["status"] = "FAILED_FROZEN_OR_SCENARIO_EVIDENCE"
        return report
    before = code_identity(ROOT)
    report["code_state_sha256"] = before
    files = sorted(
        {
            str(path.relative_to(ROOT))
            for pattern in (
                "app/api/option*.py",
                "app/api/v1/option_trials.py",
                "app/api/schemas/option_trials.py",
                "app/application/live/option*.py",
                "app/infrastructure/live/option*.py",
                "app/domain/live/option*.py",
                "tests/live/test_option*.py",
                "tests/contracts/test_option_openapi.py",
                "scripts/export_option_openapi.py",
                "scripts/verify_expanded_paper.py",
                "tests/live/test_expanded_verifier.py",
            )
            for path in ROOT.glob(pattern)
        }
    )
    python = str(ROOT / ".venv/bin/python")
    report["steps"]["ruff"] = execute([python, "-m", "ruff", "check", *files])
    report["steps"]["format"] = execute([python, "-m", "ruff", "format", "--check", *files])
    report["steps"]["mypy"] = execute(
        [
            python,
            "-m",
            "mypy",
            "app/api/v1/option_trials.py",
            "app/api/schemas/option_trials.py",
            "app/application/live/option_assessment.py",
            "app/application/live/option_measurement.py",
            "app/infrastructure/live/option_diagnostics.py",
            "scripts/verify_expanded_paper.py",
        ]
    )
    with tempfile.TemporaryDirectory(prefix="stockbot-phase10-") as temporary:
        junit = Path(temporary) / "local.xml"
        report["steps"]["local_regression"] = execute(
            [python, "-m", "pytest", "--tb=short", f"--junitxml={junit}"]
        )
        summary = load_junit(junit)
        report["local_tests"] = {key: value for key, value in summary.items() if key != "modules"}
        report["scenarios"] = [
            {
                "name": row["name"],
                "local_verified": covered(summary["modules"], row["local"]),
                "database_verified": False,
            }
            for row in matrix["scenarios"]
        ]
        isolated = bool(os.environ.get(ISOLATED_DATABASE_ENV))
        available = not local_only and (isolated or execute(["docker", "info"])["exit_code"] == 0)
        if available:
            db_junit = Path(temporary) / "database.xml"
            env = os.environ.copy()
            env["PYTEST_ADDOPTS"] = env.get("PYTEST_ADDOPTS", "") + f" --junitxml={db_junit}"
            report["steps"]["postgres"] = execute(
                ["bash", "scripts/check_model2_postgres.sh"], env=env
            )
            report["steps"]["postgres"]["backend"] = (
                "ISOLATED_LOOPBACK_POSTGRES" if isolated else "DOCKER_DISPOSABLE_POSTGRES"
            )
            db_summary = load_junit(db_junit)
            report["database_tests"] = {
                key: value for key, value in db_summary.items() if key != "modules"
            }
            for result, row in zip(report["scenarios"], matrix["scenarios"], strict=True):
                result["database_verified"] = covered(db_summary["modules"], row["database"])
        else:
            report["steps"]["postgres"] = {
                "status": "BLOCKED",
                "reason": "NOT_REQUESTED" if local_only else "DOCKER_UNAVAILABLE",
            }
    stable = code_identity(ROOT) == before
    report["code_unchanged_during_verification"] = stable
    local_ok = (
        stable
        and all(
            row["status"] == "PASSED" for name, row in report["steps"].items() if name != "postgres"
        )
        and all(row["local_verified"] for row in report["scenarios"])
    )
    report["local_engineering_verified"] = local_ok
    report["engineering_verified"] = (
        local_ok
        and report["steps"]["postgres"]["status"] == "PASSED"
        and all(row["database_verified"] for row in report["scenarios"])
    )
    report["status"] = (
        "ENGINEERING_VERIFIED"
        if report["engineering_verified"]
        else "DATABASE_ACCEPTANCE_BLOCKED"
        if local_ok and not available
        else "FAILED"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Run local checks; keep database acceptance blocked",
    )
    parser.add_argument(
        "--output", type=Path, default=ROOT / "docs/paper-trial/phase-10/verification.json"
    )
    args = parser.parse_args()
    result = verify(local_only=args.local_only)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(
        json.dumps(
            {
                key: result.get(key)
                for key in (
                    "status",
                    "local_tests",
                    "engineering_verified",
                    "counted_live_trial_assessed",
                )
            }
        )
    )
    for name, step in result.get("steps", {}).items():
        if step["status"] == "FAILED":
            print(
                f"\n{name} failed at {step.get('stage', 'process')} (exit {step.get('exit_code')}):",
                file=sys.stderr,
            )
            print(step.get("diagnostics", "No process diagnostics were captured."), file=sys.stderr)
    for suite in ("local_tests", "database_tests"):
        for example in result.get(suite, {}).get("failure_examples", [])[:3]:
            print(
                f"\n{suite} exception: {example['test']}\n{example['message']}\n{example['details']}",
                file=sys.stderr,
            )
    return (
        0
        if result["engineering_verified"]
        else 2
        if result["status"] == "DATABASE_ACCEPTANCE_BLOCKED"
        else 1
    )


if __name__ == "__main__":
    sys.exit(main())
