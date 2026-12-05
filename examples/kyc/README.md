<!-- SPDX-License-Identifier: CC-BY-4.0 -->

# Runnable KYC Reference Bundle (`examples/kyc/`)

This directory contains the self-contained, executable artefacts for the **Agentic KYC Document Review Assistant** worked example traced across Chapters 9–12 of *The Governance-as-Code Playbook* (see #9).

It lets readers and CI pipelines validate the build gate—from use-case taxonomy properties and shortlisted risks through CALM 1.0 schema and reachability checks to exact DMN interval-continuity invariants—using Python 3's standard library (zero third-party Python dependencies) plus `@finos/calm-cli`.

> Related extensions are tracked separately under parent issue #4: control-state and evidence-lifecycle vocabulary aligned with AIGF (#6), executable Step 2 derivation rules (#7), and orchestration layer capability requirements (#8).

## Artefact Map

| Pipeline Step | Playbook Chapter | Artefact Path | Purpose |
| :--- | :--- | :--- | :--- |
| **Step 1 — Classify Use Case** | Chapter 9 (`9.2`) | [`use-case/kyc-use-case.json`](./use-case/kyc-use-case.json) | Machine-readable taxonomy classification (`autonomy_level`, `tool_authority`, `human_oversight`, `data_sensitivity`, `regulatory_criticality`, `permitted_tools`, `prohibited_actions`). |
| **Step 2 Output — Risk Shortlist** | Chapter 9 (`9.2`) & Chapter 12 | [`risk-shortlist.json`](./risk-shortlist.json) | MRM-approved shortlist (`RI-KYC-07`, `RI-KYC-12`, `RI-KYC-15`, `RI-KYC-19`) linking each risk to its AIGF mitigation and CALM control ID. |
| **Step 4 — CALM 1.0 Specification** | Chapter 10 (`10.2`–`10.6`) | [`calm/kyc-agentic-subprocess.calm.json`](./calm/kyc-agentic-subprocess.calm.json) | Complete CALM 1.0 specification covering business nodes, connected Fluxnova orchestration/DMN nodes, LLM provider, relationships, and controls (`requirement-url` + `config-url` / inline `config`). |
| **Step 4 — Local Control Schemas** | Chapter 10 (`10.3`) | [`controls/`](./controls/) | Local JSON Schemas validated offline by `calm validate` (`dmn-gate-requirement.schema.json` for active DMN-enforced controls and `planned-control-requirement.schema.json` for controls marked `not-yet-implemented`). |
| **Step 5 — Deterministic Gate Table** | Chapter 11 (`11.5`) | [`workflow/kyc-risk-confidence-dmn.json`](./workflow/kyc-risk-confidence-dmn.json) | Deterministic decision table (`FIRST` hit policy) with contiguous half-open/closed confidence intervals (`[0.0, 0.95)` / `[0.95, 1.0]`) and an explicit catch-all fallback rule (`DMN-R7`) escalating any unmatched or out-of-domain input. |
| **Step 6 — CI/CD Build Gate** | Chapter 12 (`12.2`–`12.4`) | [`ci/validate_governance.py`](./ci/validate_governance.py) | Deterministic 3-gate validator (graph reachability, non-empty MRM shortlist & CALM 1.0 checks, interval-continuity & invariant proof) and 16-scenario `-O`-safe failure-path self-test suite, wired into [`.github/workflows/kyc-governance-gate.yml`](../../.github/workflows/kyc-governance-gate.yml). |

## Running the Build Gate Locally

Validate the runnable KYC governance bundle:

```bash
python3 examples/kyc/ci/validate_governance.py
```

Run the built-in self-test suite (works identically under `python3 -O`):

```bash
python3 -O examples/kyc/ci/validate_governance.py --self-test
```

Validate the CALM 1.0 architecture and its control requirement schemas with the CALM CLI:

```bash
npx --yes @finos/calm-cli validate -a examples/kyc/calm/kyc-agentic-subprocess.calm.json
```
