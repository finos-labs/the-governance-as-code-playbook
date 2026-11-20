#!/usr/bin/env python3
# SPDX-License-Identifier: CC-BY-4.0
"""
Deterministic Governance-as-Code Build Gate for the KYC Agentic Subprocess
(Chapters 9-12 of The Governance-as-Code Playbook, Issue #9).

Executes three deterministic validation gates across the runnable KYC artefacts:
  1. CALM Structural Integrity & Reachable-Surface Boundary Check (kyc-use-case.yaml + kyc-agentic-subprocess.calm.json)
  2. MRM Shortlist & Risk-to-Control Traceability / Config Resolution (risk-shortlist.json -> CALM controls)
  3. Exhaustive DMN Decision Table Invariant Check (kyc-risk-confidence-dmn.json, 72/72 permutations)

Usage:
  python3 examples/kyc/ci/validate_governance.py
  python3 examples/kyc/ci/validate_governance.py --self-test
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Tuple


def _parse_scalar(val: str) -> Any:
    val = val.strip()
    if val in ("true", "True"):
        return True
    if val in ("false", "False"):
        return False
    if val in ("null", "None", "~"):
        return None
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    try:
        if "." in val:
            return float(val)
        return int(val)
    except ValueError:
        return val


def load_yaml_or_json(path: Path) -> Dict[str, Any]:
    """Load YAML or JSON using PyYAML if installed, or a deterministic stdlib YAML subset parser."""
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    try:
        import yaml  # type: ignore
        return yaml.safe_load(text)
    except ImportError:
        pass

    lines: List[Tuple[int, str]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        lines.append((indent, stripped))

    def parse_block(idx: int, min_indent: int) -> Tuple[Any, int]:
        if idx >= len(lines):
            return {}, idx
        first_indent, first_content = lines[idx]
        if first_indent < min_indent:
            return {}, idx

        if first_content.startswith("- "):
            arr: List[Any] = []
            while idx < len(lines):
                indent, content = lines[idx]
                if indent < first_indent or not content.startswith("- "):
                    break
                if indent > first_indent:
                    break
                item_body = content[2:].strip()
                if ":" in item_body and not (item_body.startswith('"') or item_body.startswith("'")):
                    k, v = item_body.split(":", 1)
                    obj: Dict[str, Any] = {k.strip(): _parse_scalar(v)}
                    idx += 1
                    while idx < len(lines) and lines[idx][0] > first_indent:
                        sub_indent, sub_content = lines[idx]
                        if sub_content.startswith("- "):
                            break
                        sk, sv = sub_content.split(":", 1)
                        sk = sk.strip()
                        sv = sv.strip()
                        if sv == "":
                            nested_val, idx = parse_block(idx + 1, sub_indent + 1)
                            obj[sk] = nested_val
                        else:
                            obj[sk] = _parse_scalar(sv)
                            idx += 1
                    arr.append(obj)
                else:
                    arr.append(_parse_scalar(item_body))
                    idx += 1
            return arr, idx

        mapping: Dict[str, Any] = {}
        while idx < len(lines):
            indent, content = lines[idx]
            if indent < first_indent:
                break
            if indent > first_indent:
                break
            if content.startswith("- "):
                break
            key, val = content.split(":", 1)
            key = key.strip()
            val = val.strip()
            if val == "":
                nested, idx = parse_block(idx + 1, indent + 1)
                mapping[key] = nested
            else:
                mapping[key] = _parse_scalar(val)
                idx += 1
        return mapping, idx

    parsed, _ = parse_block(0, 0)
    return parsed


def validate_bundle(
    use_case: Dict[str, Any],
    risk_shortlist: Dict[str, Any],
    calm_doc: Dict[str, Any],
    dmn_doc: Dict[str, Any],
    calm_dir: Path | None = None,
) -> List[str]:
    """Run all 3 deterministic governance gates and return a list of violation strings (empty if valid)."""
    errors: List[str] = []

    # -------------------------------------------------------------------------
    # Gate 1: CALM Structural Integrity & Reachable-Surface Scope Check
    # -------------------------------------------------------------------------
    nodes_by_id = {n["unique-id"]: n for n in calm_doc.get("nodes", [])}
    for rel in calm_doc.get("relationships", []):
        rel_id = rel.get("unique-id", "<unknown>")
        connects = rel.get("relationship-type", {}).get("connects", {})
        src = connects.get("source", {}).get("node")
        dst = connects.get("destination", {}).get("node")
        if src not in nodes_by_id:
            errors.append(f"[Gate 1: CALM Structure] Relationship '{rel_id}' references unknown source node '{src}'.")
        if dst not in nodes_by_id:
            errors.append(
                f"[Gate 1: CALM Structure] Relationship '{rel_id}' references unknown destination node '{dst}'."
            )
        # Architectural boundary invariant: kyc-agent must route decisions via risk-confidence-gate
        if src == "kyc-agent" and dst in ("case-management-queue", "human-analyst-task"):
            errors.append(
                f"[Gate 1: CALM Boundary] Prohibited direct bypass relationship '{rel_id}' from 'kyc-agent' "
                f"to '{dst}'. All agent routing must traverse 'risk-confidence-gate'."
            )

    agent_node = nodes_by_id.get("kyc-agent", {})
    calm_tools = set(agent_node.get("permitted-tools", []))
    use_case_tools = set(use_case.get("permitted_tools", []))
    prohibited_actions = set(use_case.get("prohibited_actions", []))
    if calm_tools != use_case_tools:
        errors.append(
            f"[Gate 1: CALM Scope] kyc-agent permitted-tools in CALM ({sorted(calm_tools)}) do not match "
            f"kyc-use-case.yaml permitted_tools ({sorted(use_case_tools)})."
        )
    overlap_prohibited = calm_tools.intersection(prohibited_actions)
    if overlap_prohibited:
        errors.append(
            f"[Gate 1: CALM Scope] kyc-agent permitted-tools include prohibited actions: {sorted(overlap_prohibited)}."
        )

    # -------------------------------------------------------------------------
    # Gate 2: MRM Approval & Shortlisted Risk -> CALM Control Coverage
    # -------------------------------------------------------------------------
    if risk_shortlist.get("use_case_id") != use_case.get("use_case_id"):
        errors.append(
            f"[Gate 2: Control Coverage] risk-shortlist.json use_case_id '{risk_shortlist.get('use_case_id')}' "
            f"does not match kyc-use-case.yaml '{use_case.get('use_case_id')}'."
        )

    mrm_review = risk_shortlist.get("mrm_review", {})
    if mrm_review.get("status") != "approved" or not mrm_review.get("approval_id"):
        errors.append(
            f"[Gate 2: MRM Approval] Risk shortlist requires status='approved' and a non-empty approval_id "
            f"(found status='{mrm_review.get('status')}', approval_id='{mrm_review.get('approval_id')}')."
        )

    calm_controls = calm_doc.get("controls", {})
    for risk in risk_shortlist.get("shortlisted_risks", []):
        risk_id = risk["risk_id"]
        ctrl_id = risk["calm_control_id"]
        if ctrl_id not in calm_controls:
            errors.append(
                f"[Gate 2: Control Coverage] Shortlisted risk '{risk_id}' requires CALM control '{ctrl_id}', "
                f"which is missing from kyc-agentic-subprocess.calm.json."
            )
            continue
        ctrl = calm_controls[ctrl_id]
        if ctrl.get("aigf-risk-ref") != risk_id:
            errors.append(
                f"[Gate 2: Control Coverage] CALM control '{ctrl_id}' has aigf-risk-ref '{ctrl.get('aigf-risk-ref')}', "
                f"expected '{risk_id}'."
            )
        if ctrl.get("aigf-mitigation-ref") != risk["required_mitigation_id"]:
            errors.append(
                f"[Gate 2: Control Coverage] CALM control '{ctrl_id}' has aigf-mitigation-ref "
                f"'{ctrl.get('aigf-mitigation-ref')}', expected '{risk['required_mitigation_id']}'."
            )
        reqs = ctrl.get("requirements", [])
        if not reqs:
            errors.append(f"[Gate 2: Control Coverage] CALM control '{ctrl_id}' has no requirements entries.")
        for req in reqs:
            cfg_url = req.get("control-config-url", "")
            if not cfg_url:
                errors.append(f"[Gate 2: Control Coverage] CALM control '{ctrl_id}' has an empty control-config-url.")
            elif calm_dir is not None and not cfg_url.startswith(("http://", "https://")):
                resolved = (calm_dir / cfg_url).resolve()
                if not resolved.exists():
                    errors.append(
                        f"[Gate 2: Control Coverage] CALM control '{ctrl_id}' config file does not exist: {cfg_url}"
                    )

    # -------------------------------------------------------------------------
    # Gate 3: Exhaustive DMN Decision Table Invariant Check (72 Permutations)
    # -------------------------------------------------------------------------
    if dmn_doc.get("hit_policy") != "FIRST":
        errors.append(
            f"[Gate 3: DMN Invariants] Expected DMN hit_policy 'FIRST', found '{dmn_doc.get('hit_policy')}'."
        )

    dmn_rules = dmn_doc.get("rules", [])

    def eval_dmn(sanctions: str, confidence: float, tier: str) -> str | None:
        for r in dmn_rules:
            s_match = r["sanctions_match_status"] in ("*", sanctions)
            c_match = float(r["min_confidence"]) <= confidence <= float(r["max_confidence"])
            t_match = r["customer_risk_tier"] in ("*", tier)
            if s_match and c_match and t_match:
                return r["routing_decision"]
        return None

    sanctions_domain = ["confirmed", "possible", "none"]
    confidence_probes = [0.0, 0.50, 0.85, 0.94, 0.949999, 0.95, 0.99, 1.0]
    tier_domain = ["low", "medium", "high"]

    for s in sanctions_domain:
        for c in confidence_probes:
            for t in tier_domain:
                decision = eval_dmn(s, c, t)
                if decision is None:
                    errors.append(
                        f"[Gate 3: DMN Completeness] Unhandled input combination: sanctions={s}, "
                        f"confidence={c}, tier={t}."
                    )
                    continue
                if s in ("confirmed", "possible") and decision == "auto-clear":
                    errors.append(
                        f"[Gate 3: DMN Invariant 'no-sanctions-override'] Sanctions status '{s}' "
                        f"(confidence={c}, tier={t}) resolved to forbidden 'auto-clear'."
                    )
                if (c < 0.95 or t != "low") and decision == "auto-clear":
                    errors.append(
                        f"[Gate 3: DMN Invariant 'mandatory-human-review'] Case with confidence={c}, "
                        f"tier='{t}' resolved to forbidden 'auto-clear'."
                    )

    return errors


def run_self_test(
    use_case: Dict[str, Any],
    risk_shortlist: Dict[str, Any],
    calm_doc: Dict[str, Any],
    dmn_doc: Dict[str, Any],
    calm_dir: Path,
) -> int:
    print("=== Running KYC Governance-as-Code Failure-Path Self-Test Suite ===")

    # 0. Happy Path
    errs = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_doc, calm_dir)
    if errs:
        print("[FAIL] Happy Path failed unexpectedly:", errs)
        return 1
    print("[PASS] Case 0 (Happy Path): All 3 deterministic gates passed with 0 violations.")

    # 1. Missing CALM Control for Shortlisted Risk RI-KYC-12
    calm_missing_ctrl = copy.deepcopy(calm_doc)
    del calm_missing_ctrl["controls"]["mandatory-human-review"]
    errs = validate_bundle(use_case, risk_shortlist, calm_missing_ctrl, dmn_doc, calm_dir)
    assert any("Gate 2: Control Coverage" in e and "mandatory-human-review" in e for e in errs), errs
    print("[PASS] Case 1 (Missing CALM Control for RI-KYC-12): Blocked by Gate 2.")

    # 2. Direct Agent Bypass Relationship to case-management-queue
    calm_bypass = copy.deepcopy(calm_doc)
    calm_bypass["relationships"].append(
        {
            "unique-id": "agent-direct-queue-bypass",
            "relationship-type": {
                "connects": {
                    "source": {"node": "kyc-agent"},
                    "destination": {"node": "case-management-queue"},
                }
            },
        }
    )
    errs = validate_bundle(use_case, risk_shortlist, calm_bypass, dmn_doc, calm_dir)
    assert any("Gate 1: CALM Boundary" in e and "agent-direct-queue-bypass" in e for e in errs), errs
    print("[PASS] Case 2 (Direct Agent Bypass Edge to Case Queue): Blocked by Gate 1.")

    # 3. Undeclared Tool Call / Configuration Drift in CALM
    calm_drift = copy.deepcopy(calm_doc)
    for node in calm_drift["nodes"]:
        if node["unique-id"] == "kyc-agent":
            node["permitted-tools"].append("undeclared-wire-transfer-tool")
    errs = validate_bundle(use_case, risk_shortlist, calm_drift, dmn_doc, calm_dir)
    assert any("Gate 1: CALM Scope" in e and "do not match" in e for e in errs), errs
    print("[PASS] Case 3 (Undeclared Tool / Configuration Drift): Blocked by Gate 1.")

    # 4. Prohibited Action Escalation in Agent Tool Scope
    calm_bad_tools = copy.deepcopy(calm_doc)
    for node in calm_bad_tools["nodes"]:
        if node["unique-id"] == "kyc-agent":
            node["permitted-tools"].append("override-sanctions-hit")
    errs = validate_bundle(use_case, risk_shortlist, calm_bad_tools, dmn_doc, calm_dir)
    assert any("Gate 1: CALM Scope" in e and "override-sanctions-hit" in e for e in errs), errs
    print("[PASS] Case 4 (Prohibited Action Escalation 'override-sanctions-hit'): Blocked by Gate 1.")

    # 5. Broken control-config-url File Reference in CALM
    calm_broken_url = copy.deepcopy(calm_doc)
    calm_broken_url["controls"]["no-sanctions-override"]["requirements"][0]["control-config-url"] = (
        "../workflow/non-existent-dmn.json"
    )
    errs = validate_bundle(use_case, risk_shortlist, calm_broken_url, dmn_doc, calm_dir)
    assert any("Gate 2: Control Coverage" in e and "config file does not exist" in e for e in errs), errs
    print("[PASS] Case 5 (Broken CALM control-config-url Path): Blocked by Gate 2.")

    # 6. Rejected MRM Approval on Risk Shortlist
    shortlist_rejected = copy.deepcopy(risk_shortlist)
    shortlist_rejected["mrm_review"]["status"] = "rejected"
    errs = validate_bundle(use_case, shortlist_rejected, calm_doc, dmn_doc, calm_dir)
    assert any("Gate 2: MRM Approval" in e and "status='rejected'" in e for e in errs), errs
    print("[PASS] Case 6 (Rejected MRM Approval): Blocked by Gate 2.")

    # 7. Weakened DMN Confidence Threshold (0.85 instead of 0.95)
    dmn_weak = copy.deepcopy(dmn_doc)
    for r in dmn_weak["rules"]:
        if r["rule_id"] == "DMN-R3":
            r["max_confidence"] = 0.849999
        elif r["rule_id"] == "DMN-R6":
            r["min_confidence"] = 0.85
    errs = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_weak, calm_dir)
    assert any("Gate 3: DMN Invariant 'mandatory-human-review'" in e for e in errs), errs
    print("[PASS] Case 7 (Weakened DMN Confidence Floor 0.85): Blocked by Gate 3.")

    # 8. Sanctions Match Auto-Clear Bypass in DMN
    dmn_sanctions_bypass = copy.deepcopy(dmn_doc)
    dmn_sanctions_bypass["rules"][1]["routing_decision"] = "auto-clear"
    errs = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_sanctions_bypass, calm_dir)
    assert any("Gate 3: DMN Invariant 'no-sanctions-override'" in e for e in errs), errs
    print("[PASS] Case 8 (Sanctions Match Auto-Clear Bypass): Blocked by Gate 3.")

    print("=== All 9/9 KYC Governance-as-Code Self-Test Scenarios Passed ===")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate runnable KYC Governance-as-Code artefacts.")
    base_dir = Path(__file__).resolve().parent.parent
    parser.add_argument("--use-case", type=Path, default=base_dir / "use-case" / "kyc-use-case.yaml")
    parser.add_argument("--risk-shortlist", type=Path, default=base_dir / "risk-shortlist.json")
    parser.add_argument("--calm", type=Path, default=base_dir / "calm" / "kyc-agentic-subprocess.calm.json")
    parser.add_argument("--dmn", type=Path, default=base_dir / "workflow" / "kyc-risk-confidence-dmn.json")
    parser.add_argument("--self-test", action="store_true", help="Run happy-path and 8 failure-path mutation tests.")
    args = parser.parse_args()

    use_case = load_yaml_or_json(args.use_case)
    risk_shortlist = load_yaml_or_json(args.risk_shortlist)
    calm_doc = load_yaml_or_json(args.calm)
    dmn_doc = load_yaml_or_json(args.dmn)
    calm_dir = args.calm.resolve().parent

    if args.self_test:
        return run_self_test(use_case, risk_shortlist, calm_doc, dmn_doc, calm_dir)

    errors = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_doc, calm_dir)
    if errors:
        print(f"Governance build gate FAILED with {len(errors)} violation(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print("Governance build gate PASSED:")
    print(f"  - Use Case:       {use_case['use_case_id']} ({use_case['name']})")
    print(f"  - Risk Shortlist: {len(risk_shortlist['shortlisted_risks'])} risks verified (MRM {risk_shortlist['mrm_review']['approval_id']})")
    print(f"  - CALM Spec:      {calm_doc['unique-id']} ({len(calm_doc['nodes'])} nodes, {len(calm_doc['controls'])} controls)")
    print(f"  - DMN Gate Table: {dmn_doc['decision_table_id']} ({len(dmn_doc['rules'])} rules, 72/72 permutations verified)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
