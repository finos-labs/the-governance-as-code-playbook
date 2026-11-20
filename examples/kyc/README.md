<!-- SPDX-License-Identifier: CC-BY-4.0 -->

# Runnable KYC Reference Bundle (`examples/kyc/`)

This directory contains the self-contained, executable artefacts for the **Agentic KYC Document Review Assistant** worked example traced across Chapters 9–12 of *The Governance-as-Code Playbook* (see #9).

It allows readers and CI pipelines to execute the core build-gate pipeline—from use-case taxonomy properties and shortlisted risks through CALM architecture boundary validation and exhaustive DMN decision-table invariants—with zero external dependencies beyond Python 3.

> Related extensions are tracked separately under parent issue #4: control-state and evidence-lifecycle vocabulary aligned with AIGF (#6), executable Step 2 derivation rules (#7), and orchestration layer capability requirements (#8).

## Artefact Map

| Pipeline Step | Playbook Chapter | Artefact Path | Purpose |
| :--- | :--- | :--- | :--- |
| **Step 1 — Classify Use Case** | Chapter 9 (`9.2`) | [`use-case/kyc-use-case.yaml`](./use-case/kyc-use-case.yaml) | Machine-readable taxonomy classification (`autonomy_level`, `tool_authority`, `human_oversight`, `data_sensitivity`, `regulatory_criticality`, `permitted_tools`, `prohibited_actions`). |
| **Step 2 Output — Risk Shortlist** | Chapter 9 (`9.2`) & Chapter 12 | [`risk-shortlist.json`](./risk-shortlist.json) | MRM-approved shortlist (`RI-KYC-07`, `RI-KYC-12`, `RI-KYC-15`, `RI-KYC-19`) linking each risk to its AIGF mitigation and CALM control ID. |
| **Step 4 — CALM Specification** | Chapter 10 (`10.2`–`10.6`) | [`calm/kyc-agentic-subprocess.calm.json`](./calm/kyc-agentic-subprocess.calm.json) | Complete CALM architecture specification covering business nodes, reference orchestration nodes (`fluxnova-engine`, `fluxnova-dmn-service`), external dependencies (`llm-provider`), relationships, and controls. |
| **Step 5 — Deterministic Gate Table** | Chapter 11 (`11.5`) | [`workflow/kyc-risk-confidence-dmn.json`](./workflow/kyc-risk-confidence-dmn.json) | Deterministic decision table (`FIRST` hit policy) enforcing `no-sanctions-override` and `mandatory-human-review` (`>= 0.95` confidence floor), mapped to the Fluxnova DMN reference engine. |
| **Step 6 — CI/CD Build Gate** | Chapter 12 (`12.2`–`12.4`) | [`ci/validate_governance.py`](./ci/validate_governance.py) | Deterministic 3-gate validator and adversarial failure-path self-test suite (`--self-test`). |

## Running the Build Gate Locally

Validate the runnable KYC governance bundle:

```bash
python3 examples/kyc/ci/validate_governance.py
```

Run the built-in self-test suite (happy path plus 8 failure-path mutation tests covering missing controls, direct agent bypass edges, undeclared/prohibited tool calls, configuration drift, broken `control-config-url` paths, rejected MRM approval, sanctions auto-clear bypass, and weakened DMN confidence floors):

```bash
python3 examples/kyc/ci/validate_governance.py --self-test
```
