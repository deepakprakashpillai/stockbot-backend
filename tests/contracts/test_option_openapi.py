import json
from hashlib import sha256
from pathlib import Path

from scripts.export_option_openapi import expanded_contract


def test_expanded_contract_matches_runtime_and_preserves_frozen_public_document():
    root = Path(__file__).resolve().parents[2]
    contract = root / "contracts/paper-trial/expanded-api-v1.json"
    content = contract.read_bytes()
    assert json.loads(content) == expanded_contract()
    assert (
        contract.with_suffix(".sha256").read_text()
        == f"{sha256(content).hexdigest()}  {contract.name}\n"
    )
    baseline = json.loads(
        (root / "contracts/paper-trial/legacy-baseline-2026-11-24.json").read_text()
    )
    assert (
        sha256((root / "contracts/openapi.json").read_bytes()).hexdigest()
        == baseline["files"]["contracts/openapi.json"]
    )
    schema = json.loads(content)
    assert schema["security"] == [{"LocalSessionCookie": []}]
    assert len(schema["paths"]) == 20
    for path in schema["paths"]:
        assert path.startswith("/api/v1/option-trials")
    assert not any("start" in path.lower() or "order" in path.lower() for path in schema["paths"])
