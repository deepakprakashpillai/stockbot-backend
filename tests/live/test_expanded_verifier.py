import json
import sys
from pathlib import Path

import pytest

from scripts import verify_expanded_paper as verifier
from scripts.verify_expanded_paper import (
    ROOT,
    covered,
    execute,
    frozen_evidence,
    junit_summary,
    load_junit,
    safe_diagnostics,
)


def test_junit_gate_never_accepts_skips_failures_or_absent_required_scenarios(tmp_path):
    path = tmp_path / "results.xml"
    path.write_text(
        '<testsuites><testsuite><testcase classname="tests.live.a"/><testcase classname="tests.live.b"><skipped/></testcase><testcase classname="tests.live.c"><failure/></testcase></testsuite></testsuites>'
    )
    result = junit_summary(path)
    assert (result["passed"], result["failed"], result["skipped"]) == (1, 1, 1)
    assert covered(result["modules"], ["tests/live/a.py"])
    assert not covered(result["modules"], ["tests/live/b.py"])
    assert not covered(result["modules"], ["tests/live/c.py"])
    assert not covered(result["modules"], ["tests/live/missing.py"])


def test_scenario_matrix_names_real_tests_and_preserves_source_fingerprints():
    matrix = json.loads((ROOT / "contracts/paper-trial/scenario-matrix-v1.json").read_text())
    assert len(matrix["scenarios"]) == 10
    assert len({row["name"] for row in matrix["scenarios"]}) == 10
    for row in matrix["scenarios"]:
        assert row["local"] and row["database"]
        assert all((ROOT / Path(file)).is_file() for file in row["local"] + row["database"])
    result = frozen_evidence(ROOT)
    assert result["source_hashes_verified"] == 9
    assert result["historical_public_hashes_verified"] == 50


def test_failed_subprocess_preserves_stage_and_actionable_error_without_connection_secret():
    result = execute(
        [
            sys.executable,
            "-c",
            "import sys; print('STOCKBOT_POSTGRES_STAGE=migrations'); print('postgresql+psycopg://user:private-password@localhost/db'); print('UndefinedTable: missing fixture table'); sys.exit(3)",
        ]
    )
    assert result["exit_code"] == 3 and result["status"] == "FAILED"
    assert result["stage"] == "migrations"
    assert "UndefinedTable: missing fixture table" in result["diagnostics"]
    assert (
        "private-password" not in result["diagnostics"]
        and "postgresql+psycopg://" not in result["diagnostics"]
    )


def test_successful_subprocess_does_not_persist_process_output():
    result = execute([sys.executable, "-c", "print('private successful output')"])
    assert result["status"] == "PASSED" and "diagnostics" not in result


def test_diagnostics_redact_multiline_headers_assignments_and_known_environment_secrets():
    raw = 'Authorization: Bearer token123\nCookie: stockbot_session=private-cookie\napi_secret="private phrase with spaces"\nunknown text env-private-value\npsycopg.errors.SyntaxError: bad trigger syntax'
    result = safe_diagnostics(raw, {"SERVICE_TOKEN": "env-private-value"})
    for private in (
        "token123",
        "private-cookie",
        "private phrase",
        "with spaces",
        "env-private-value",
    ):
        assert private not in result
    assert "psycopg.errors.SyntaxError: bad trigger syntax" in result
    assert len(safe_diagnostics("x" * 20000, {})) <= 8192


def test_absent_or_invalid_junit_is_not_reported_as_a_failed_database_test(tmp_path):
    path = tmp_path / "not-created.xml"
    absent = load_junit(path)
    assert absent["report_status"] == "NOT_CREATED"
    assert absent["passed"] == absent["failed"] == absent["skipped"] == 0
    assert not covered(absent["modules"], ["tests/live/test_postgres_lifecycle.py"])
    path.write_text("incomplete XML")
    assert load_junit(path)["report_status"] == "INVALID"


def test_main_prints_failed_stage_and_saves_diagnostics_without_hiding_setup_failure(
    monkeypatch, tmp_path, capsys
):
    report = {
        "status": "FAILED",
        "local_tests": {"passed": 10, "failed": 0, "skipped": 2},
        "engineering_verified": False,
        "counted_live_trial_assessed": False,
        "steps": {
            "postgres": {
                "status": "FAILED",
                "exit_code": 1,
                "stage": "container_start",
                "diagnostics": "Cannot pull disposable image",
            }
        },
    }
    monkeypatch.setattr(verifier, "verify", lambda **kwargs: report)
    path = tmp_path / "verification.json"
    monkeypatch.setattr(sys, "argv", ["verify_expanded_paper", "--output", str(path)])
    assert verifier.main() == 1
    captured = capsys.readouterr()
    assert "postgres failed at container_start" in captured.err
    assert "Cannot pull disposable image" in captured.err
    assert json.loads(path.read_text()) == report


def test_junit_preserves_distinct_exceptions_even_when_process_tail_only_lists_test_names(tmp_path):
    import xml.etree.ElementTree as ET

    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite")
    for n in range(60):
        case = ET.SubElement(
            suite, "testcase", classname="tests.live.shared_setup", name=f"case_{n}"
        )
        failure = ET.SubElement(
            case,
            "failure",
            message="LiveDomainError: Expanded binding must match a new immutable trial definition",
        )
        failure.text = "prepare_instance -> bind_option_strategy\nLiveDomainError: invalid identity"
    case = ET.SubElement(suite, "testcase", classname="tests.live.other", name="another_failure")
    error = ET.SubElement(case, "error", message="UndefinedTable: paper_accounts")
    error.text = (
        "postgresql://user:private-db-password@localhost/db\nUndefinedTable: paper_accounts"
    )
    path = tmp_path / "database.xml"
    ET.ElementTree(root).write(path)
    result = junit_summary(path)
    assert result["failed"] == 61 and len(result["failure_examples"]) == 2
    assert "LiveDomainError" in result["failure_examples"][0]["message"]
    assert "UndefinedTable" in result["failure_examples"][1]["message"]
    assert "private-db-password" not in json.dumps(result)


def test_main_prints_saved_junit_exception_after_long_failure_summary(
    monkeypatch, tmp_path, capsys
):
    report = {
        "status": "FAILED",
        "engineering_verified": False,
        "database_tests": {
            "failure_examples": [
                {
                    "test": "test_case",
                    "message": "CheckViolation: invalid saved mode",
                    "details": "insert failed",
                }
            ]
        },
        "steps": {
            "postgres": {
                "status": "FAILED",
                "exit_code": 1,
                "stage": "regression",
                "diagnostics": "FAILED test_case",
            }
        },
    }
    monkeypatch.setattr(verifier, "verify", lambda **kwargs: report)
    monkeypatch.setattr(
        sys, "argv", ["verify_expanded_paper", "--output", str(tmp_path / "packet.json")]
    )
    assert verifier.main() == 1
    output = capsys.readouterr().err
    assert "database_tests exception: test_case" in output
    assert output.index("CheckViolation") > output.index("FAILED test_case")


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://user:unused@127.0.0.1/application_database",
        "postgresql+psycopg://user:unused@remote.example/stockbot_verify_" + "a" * 32,
        "postgresql+psycopg://user:unused@127.0.0.1/stockbot_verify_not_a_unique_id",
        "mysql://user:unused@127.0.0.1/stockbot_verify_" + "a" * 32,
        "postgresql+psycopg://user:unused@127.0.0.1/stockbot_verify_"
        + "a" * 32
        + "?host=remote.example",
    ],
)
def test_database_override_refuses_application_or_remote_databases_before_connecting(
    monkeypatch, url
):
    import sqlalchemy

    def forbidden(*args, **kwargs):
        pytest.fail("Unsafe database URL reached connection creation")

    monkeypatch.setattr(sqlalchemy, "create_engine", forbidden)
    with pytest.raises(ValueError):
        verifier.validate_isolated_database(url)
