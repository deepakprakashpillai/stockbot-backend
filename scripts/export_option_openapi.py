"""Publish the expanded API separately; never overwrite the frozen legacy contract."""

import json
from hashlib import sha256
from pathlib import Path
from typing import Any

from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]


def expanded_contract() -> dict[str, Any]:
    schema = create_app().openapi()
    paths = {
        path: value
        for path, value in schema["paths"].items()
        if path.startswith("/api/v1/option-trials")
    }
    components: dict[str, dict[str, Any]] = {
        "securitySchemes": schema["components"]["securitySchemes"]
    }
    seen: set[str] = set()

    def references(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                references(item)
        elif isinstance(value, dict):
            ref = value.get("$ref", "")
            if ref.startswith("#/components/") and ref not in seen:
                seen.add(ref)
                _, _, section, name = ref.split("/")
                component = schema["components"][section][name]
                components.setdefault(section, {})[name] = component
                references(component)
            for item in value.values():
                references(item)

    references(paths)
    return {
        "openapi": schema["openapi"],
        "info": {
            "title": "StockBOT expanded paper inspection and controls",
            "version": "1.2.0",
            "description": "Saved expanded sessions only. Queued commands are not fills. "
            "Includes scoped feed observations and reconciled current paper accounts. "
            "Creation produces approved-policy drafts only. START is queued and revalidated against the committed capture. Per-trial date/ISO-week/expiry reports and bounded daily CSV are available. Selected-session primary/shadow and Model 6/hedge summaries are descriptive only; Journal measurement and exact-scope execution assessment accept declared aligned baselines without conferring counted live-trial acceptance. 1.1.0 adds typed report rows, preflight readiness and approved-policy discovery, a reason/decision catalogue, session provenance and committed index candles; all additions are backward compatible. 1.2.0 marks partner decisions D01–D06 resolved (resolved_on, record), adds partner-rule reason codes and optional entry-acceptance margin fields; backward compatible.",
        },
        "security": schema["security"],
        "paths": paths,
        "components": components,
    }


def main() -> None:
    destination = ROOT / "contracts/paper-trial/expanded-api-v1.json"
    data = (json.dumps(expanded_contract(), indent=2, sort_keys=True) + "\n").encode()
    destination.write_bytes(data)
    destination.with_suffix(".sha256").write_text(
        f"{sha256(data).hexdigest()}  {destination.name}\n"
    )


if __name__ == "__main__":
    main()
