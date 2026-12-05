# Expanded paper-trial requirements identity

`specification-v1-draft1.json` freezes the requirements extracted on 24 November 2026 from the five workspace PDFs and the existing Model 2 sources. It is a requirements contract, **not an executable policy, runtime registration, approval record or replacement for Model 2 v1.4-r1**. Application admission does not load this file.

Identity: `index-options-paper-v1-draft1`.

The wrapper contains `specification` and `specification_sha256`. The `.sha256` file contains the digest of the canonical UTF-8 specification body: JSON keys sorted, separators `(',', ':')`, `ensure_ascii=False`. It is not the hash of the pretty-printed wrapper file. Sources are pinned by raw-file SHA-256 and workspace-relative paths. Sections in `source_refs` refer to the source document's numbered sections unless explicitly named otherwise.

Explicit owner decisions from the 23 November shared trial override older conflicting rules only in the expanded paper scope. Other model rules remain relevant; uncertain inheritance and within-document conflicts are recorded, not silently resolved. Open settings are null or refer to a decision ID. Do not treat null as zero, disabled or approved.

Changes require a new requirements identity and checksum; do not overwrite this frozen draft to imply an earlier decision existed. A later executable policy must cite the requirements identity, resolutions and its own policy hash. Counted-trial approval is a separate record after feed measurement. Existing sessions keep their original identity and rules.

`legacy-baseline-2026-11-24.json` records public file fingerprints and the historical specification identity before expanded runtime implementation. Runtime fingerprints are a comparison baseline for future reviewed refactors; historical contract/source files and saved-result fixtures remain unchanged. It contains no credentials or saved trading data.

See [Phase 1 record](../../docs/paper-trial/phase-1/README.md), [partner questions](../../docs/paper-trial/phase-1/partner-decisions.md) and [verification evidence](../../docs/paper-trial/phase-1/baseline-verification.md).
