#!/usr/bin/env bash
# Populate Frog's *configured* authoritative model via its CLI.
# Idempotent for pre-existing slugs. No direct writes to AGENTS.db.
set -euo pipefail

command -v frog >/dev/null || { echo "frog CLI not installed or absent from PATH" >&2; exit 2; }
CAD_REPO="${CAD_REPO:-cad}"
FORGE_REPO="${FORGE_REPO:-artifacts}"
FUTURES_REPO="${FUTURES_REPO:-ragbaz-futures}"

add() {
  local slug="$1" repo="$2" priority="$3" title="$4" what="$5"
  if frog task info "$slug" >/dev/null 2>&1; then
    echo "already exists: $slug"
    return
  fi
  frog task create --slug "$slug" --repo "$repo" --title "$title" \
      --why "CAD/Forge/precision-DAQ engineering handoff (2026-12-02)" \
      --what "$what" --priority "$priority" --workflow-status todo
}
dep() {
  echo "dependency: $1 requires $2"
  frog task dependency "$1" "$2"
}

frog doctor --no-fix

add forge-cad-mirror-qualify "$FORGE_REPO" p0 "Qualify live CAD Forge mirror" "Observe exact GitHub/mirror SHA and real Forge CI, retaining unavailable vs failed."
add forge-cad-evidence-output "$FORGE_REPO" p0 "Bind CAD CI outputs to Forge manifest" "Verify source SHA, RustFS outputs, hashes, SBOM, and negative tests."
add forge-cad-frog-ci-gate "$FORGE_REPO" p0 "Enable Frog server CI gate for CAD" "Allowlist forge_ci verify on exact revision; retain model-owned verification receipts."
add cad-forge-live-qualification "$CAD_REPO" p0 "Qualify CAD workflow on Forge" "Check actual akka execution, safe triggers, job outputs, runner trust and source SHA."
add cad-forge-evidence-hardening "$CAD_REPO" p0 "Reconcile CAD Forge evidence contracts" "Use portable manifest, verify hashes; separate unsigned inventories from signed attestations."
add cad-edi-query-model "$CAD_REPO" p0 "Extend read-only engineering design index" "Refactor Rust and add source-bound component/pin/document identities."
add cad-readonly-mcp "$CAD_REPO" p0 "Expose bounded read-only CAD MCP" "Implement project, net, component, datasheet and validation queries without write authority."
add cad-adc-requirements "$CAD_REPO" p0 "Define ADS131M08 ESP32-S3 electrical design" "Review analog frontends, clock, reference, power, pin map, limits and BOM with manufacturer sources."
add cad-adc-kicad-prototype "$CAD_REPO" p0 "Create precision DAQ KiCad prototype" "Schematic, PCB, reviewed manufacturing files and real ERC/DRC evidence."
add cad-kicad-executor-qualification "$CAD_REPO" p1 "Qualify real pinned KiCad execution" "Run CLI/IPC integration matrix in isolated executor; report unavailable honestly."
add cad-nostoi-outbox-recovery "$CAD_REPO" p1 "Implement crash-safe CAD coordinator journal" "Replay intent/conflict scenarios; no false committed revisions."
add cad-weftmark-release-gate "$CAD_REPO" p1 "Bind authenticated engineering review" "WeftMark Change Sets, stale evidence and identity-backed approval gates."
add cad-daq-measurement-schema "$CAD_REPO" p1 "Specify acquired data and calibration storage" "SQLite metadata, immutable raw frames, Parquet and uncertainty records."
add cad-adc-firmware-test "$CAD_REPO" p1 "Implement and validate ADC firmware" "ESP-IDF driver, DRDY timing, eight-channel known-signal measurements."
add forge-kicad-runner "$FORGE_REPO" p1 "Qualify isolated KiCad-enabled runner" "Pin KiCad toolchain and resource/security profile; no unreviewed PRs."
add forge-cad-release-graph "$FORGE_REPO" p2 "Portable CAD release provenance graph" "Source/schematic/export/test links, verifiable offline and no forged approvals."
add futures-cad-eda-evaluation "$FUTURES_REPO" p1 "Evaluate AI-assisted EDA retrieval" "Measure grounded component/datasheet search and proposal accuracy on real prototype."

dep forge-cad-evidence-output forge-cad-mirror-qualify
dep forge-cad-frog-ci-gate forge-cad-evidence-output
dep cad-forge-live-qualification forge-cad-mirror-qualify
dep cad-forge-evidence-hardening cad-forge-live-qualification
dep cad-readonly-mcp cad-edi-query-model
dep cad-adc-kicad-prototype cad-adc-requirements
dep cad-kicad-executor-qualification forge-cad-mirror-qualify
dep cad-weftmark-release-gate cad-nostoi-outbox-recovery
dep cad-daq-measurement-schema cad-adc-requirements
dep cad-adc-firmware-test cad-adc-requirements
dep forge-kicad-runner forge-cad-mirror-qualify
dep forge-cad-release-graph forge-cad-evidence-output
dep futures-cad-eda-evaluation cad-readonly-mcp

frog task list --repo "$CAD_REPO" --not-done
echo "Frog CAD/Forge/DAQ task seeding finished; verify the authoritative coordinator state."
