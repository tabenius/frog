# CAD / Forge / Precision DAQ — Frog task handoff

Date: 2026-12-02. **Status:** CLI task commands committed, not yet executed against the local Frog model.

This handoff coordinates:
- [CAD implementation handoff](https://github.com/tabenius/cad/blob/main/docs/CAD-FORGE-DAQ-HANDOFF.md)
- [Forge integration plan](https://github.com/tabenius/artifacts/blob/main/Forge/docs/CAD-FORGE-HANDOFF.md)
- [ADS131M08 + ESP32-S3 specification](https://github.com/tabenius/ragbaz-futures/blob/main/plans/engineering-design-index/HANDOFF-ADS131M08-ESP32S3-EDA-v0.1.md)

## Local execution

Run these commands where `frog` can access the authoritative coordinator. **Do not edit AGENTS.db directly.**

```bash
frog doctor --no-fix
bash scripts/seed-cad-forge-tasks.sh
frog task list --repo cad --not-done
frog task list --repo artifacts --not-done
frog task next --repo cad --limit 5
```

The script calls `frog task create` and `frog task dependency`. It checks for existing task slugs before creating them, and supports `CAD_REPO`, `FORGE_REPO`, and `FUTURES_REPO` environment overrides if locally discovered repo references differ. Tasks start as `todo`; it claims no locks, changes no source files and issues no completion receipts.

## Task DAG

| Task slug | Repo | Priority | Depends on | Completion proof |
|---|---|---|---|---|
| forge-cad-mirror-qualify | artifacts | P0 | — | Same authoritative/mirror SHA, actual local run observed |
| forge-cad-evidence-output | artifacts | P0 | forge-cad-mirror-qualify | Exact CID/output manifest, source binding, tests |
| forge-cad-frog-ci-gate | artifacts | P0 | forge-cad-evidence-output | Frog server verification on exact commit |
| cad-forge-live-qualification | cad | P0 | forge-cad-mirror-qualify | Trust-checked local workflow and artifact |
| cad-forge-evidence-hardening | cad | P0 | cad-forge-live-qualification | Negative tests, explicit nonattestation |
| cad-edi-query-model | cad | P0 | — | Source-bound component/pin/document index |
| cad-readonly-mcp | cad | P0 | cad-edi-query-model | Bounded read-only engineering MCP tools |
| cad-adc-requirements | cad | P0 | — | ADC datasheet-grounded pin/power/clock/input requirements |
| cad-adc-kicad-prototype | cad | P0 | cad-adc-requirements | Native KiCad schematic/layout, independent review |
| cad-kicad-executor-qualification | cad | P1 | forge-cad-mirror-qualify | Pinned real KiCad CLI/IPC tests |
| cad-nostoi-outbox-recovery | cad | P1 | — | Durable replay/refusal and concurrency tests |
| cad-weftmark-release-gate | cad | P1 | cad-nostoi-outbox-recovery | Authenticated review, stale evidence denial |
| cad-daq-measurement-schema | cad | P1 | cad-adc-requirements | Raw frame, calibration, SQLite/Parquet contracts |
| cad-adc-firmware-test | cad | P1 | cad-adc-requirements | ESP-IDF acquisition and real bench evidence |
| forge-kicad-runner | artifacts | P1 | forge-cad-mirror-qualify | Isolated pinned KiCad worker |
| forge-cad-release-graph | artifacts | P2 | forge-cad-evidence-output | Portable design/fab/test provenance, offline validation |
| futures-cad-eda-evaluation | ragbaz-futures | P1 | cad-readonly-mcp | Measured AI-assisted EDA retrieval pilot |

### Boundaries

Frog owns task/lease coordination and server-issued verification receipts. Forge runs trusted code and publishes observable build outputs. KiCad is source authority. CAD indexes derived engineering state. Nostoi records tamper-evident events; WeftMark owns human review decisions. No CI success, digest or AI judgment authorizes fabrication or deployment.

GitHub is presently authoritative for CAD; Forgejo mirroring and the first actual CAD run remain operator-verification gates. The ADS131M08 PCB and firmware have not been built by these documentation tasks.
