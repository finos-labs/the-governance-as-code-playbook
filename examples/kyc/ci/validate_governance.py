#!/usr/bin/env python3
# SPDX-License-Identifier: CC-BY-4.0
"""
Deterministic Governance-as-Code Build Gate for the KYC Agentic Subprocess
(Chapters 9-12 of The Governance-as-Code Playbook, Issue #9).

Executes three deterministic validation gates across the runnable KYC JSON artefacts
with zero external Python dependencies (Python 3 stdlib only):
  1. CALM 1.0 Structural Integrity & Graph-Reachability Boundary Check
     (kyc-use-case.json + kyc-agentic-subprocess.calm.json)
  2. MRM Approval, Non-Empty Risk Shortlist & CALM 1.0 Control Coverage
     (risk-shortlist.json -> CALM controls + local requirement/config resolution)
  3. Exact Interval-Continuity & Invariant Verification on the DMN Gate Table
     (kyc-risk-confidence-dmn.json, including out-of-domain fail-closed catch-all)

Usage:
  python3 examples/kyc/ci/validate_governance.py
  python3 -O examples/kyc/ci/validate_governance.py --self-test
"""

from __future__ import annotations

import argparse
from collections import deque
import copy
import json
import math
from pathlib import Path
import sys
from typing import Any, Dict, List, Set, Tuple

# Minimum regulatory floor enforced even if a PR attempts to relax dmn_doc["invariants"]
MIN_POLICY_AUTOCLEAR_CONFIDENCE = 0.95
REQUIRED_FORBIDDEN_SANCTIONS = ("confirmed", "possible")
REQUIRED_ALLOWED_AUTOCLEAR_TIERS = ("low",)

# Pre-gate nodes the KYC agent is permitted to reach without traversing risk-confidence-gate
APPROVED_PRE_GATE_REACHABLE_NODES = frozenset(
    {
        "kyc-agent",
        "kyc-doc-store",
        "sanctions-pep-service",
        "llm-provider",
        "risk-confidence-gate",
    }
)
PROTECTED_OUTCOME_NODES = frozenset({"case-management-queue", "human-analyst-task"})
DIRECTLY_ENFORCED_CONTROLS = frozenset({"no-sanctions-override", "mandatory-human-review"})


def load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_local_path(ref: str, repo_root: Path | None, calm_dir: Path | None) -> Path | None:
    """Resolve a non-HTTP relative reference the same way calm-cli does (repo root first, then calm_dir)."""
    candidates: List[Path] = []
    if repo_root is not None:
        candidates.append((repo_root / ref).resolve())
    if calm_dir is not None:
        candidates.append((calm_dir / ref).resolve())
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _extract_relationship_edges(rel: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Extract directed (source, destination) node pairs from CALM 1.0 connects/interacts relationships."""
    rel_type = rel.get("relationship-type", {})
    edges: List[Tuple[str, str]] = []
    if "connects" in rel_type:
        connects = rel_type["connects"]
        src = connects.get("source", {}).get("node")
        dst = connects.get("destination", {}).get("node")
        if src is not None or dst is not None:
            edges.append((src, dst))
    if "interacts" in rel_type:
        interacts = rel_type["interacts"]
        actor = interacts.get("actor")
        for target in interacts.get("nodes", []):
            edges.append((actor, target))
    return edges


def _reachable_without_gate(
    adjacency: Dict[str, Set[str]],
    start: str,
    gate_node: str,
) -> Dict[str, List[str]]:
    """
    BFS from `start` treating `gate_node` as a boundary (reachable itself, but not expanded).
    Returns a map of reachable node -> shortest path from `start`.
    """
    paths: Dict[str, List[str]] = {start: [start]}
    queue: deque[str] = deque([start])
    while queue:
        current = queue.popleft()
        if current == gate_node:
            continue
        for nxt in sorted(adjacency.get(current, ())):
            if nxt not in paths:
                paths[nxt] = paths[current] + [nxt]
                queue.append(nxt)
    return paths


def _rule_matches_confidence(rule: Dict[str, Any], confidence: Any) -> bool:
    """Evaluate a rule's confidence bounds, handling inclusive/exclusive endpoints and catch-all wildcards."""
    lo = rule.get("min_confidence")
    hi = rule.get("max_confidence")
    if lo is None and hi is None:
        return True
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool) or math.isnan(confidence):
        return False
    min_inc = rule.get("min_inclusive", True)
    max_inc = rule.get("max_inclusive", True)
    if lo is not None:
        if min_inc and confidence < float(lo):
            return False
        if not min_inc and confidence <= float(lo):
            return False
    if hi is not None:
        if max_inc and confidence > float(hi):
            return False
        if not max_inc and confidence >= float(hi):
            return False
    return True


def _eval_dmn(
    rules: List[Dict[str, Any]],
    sanctions: Any,
    confidence: Any,
    tier: Any,
) -> str | None:
    for rule in rules:
        s_match = rule.get("sanctions_match_status") in ("*", sanctions)
        t_match = rule.get("customer_risk_tier") in ("*", tier)
        c_match = _rule_matches_confidence(rule, confidence)
        if s_match and t_match and c_match:
            return rule.get("routing_decision")
    return None


def _check_interval_continuity(
    rules: List[Dict[str, Any]],
    sanctions: str,
    tier: str,
    domain_lo: float,
    domain_hi: float,
) -> List[str]:
    """
    Mathematically verify that non-catch-all rules matching `(sanctions, tier)` cover
    `[domain_lo, domain_hi]` with zero gaps (including half-open boundary transitions).
    """
    intervals: List[Tuple[float, bool, float, bool]] = []
    for rule in rules:
        if rule.get("catch_all") or (rule.get("min_confidence") is None and rule.get("max_confidence") is None):
            continue
        if rule.get("sanctions_match_status") not in ("*", sanctions):
            continue
        if rule.get("customer_risk_tier") not in ("*", tier):
            continue
        lo = float(rule["min_confidence"])
        hi = float(rule["max_confidence"])
        lo_inc = bool(rule.get("min_inclusive", True))
        hi_inc = bool(rule.get("max_inclusive", True))
        if hi < lo or (hi == lo and not (lo_inc and hi_inc)):
            continue
        intervals.append((lo, lo_inc, hi, hi_inc))

    if not intervals:
        return [
            f"[Gate 3: DMN Completeness] No domain rules cover sanctions='{sanctions}', "
            f"tier='{tier}' over [{domain_lo}, {domain_hi}]."
        ]

    # Sort by lower bound ascending; inclusive lower bound before exclusive at the same value
    intervals.sort(key=lambda iv: (iv[0], 0 if iv[1] else 1))

    first_lo, first_lo_inc, cur_hi, cur_hi_inc = intervals[0]
    if first_lo > domain_lo or (first_lo == domain_lo and not first_lo_inc):
        return [
            f"[Gate 3: DMN Completeness] Gap at lower bound {domain_lo} for sanctions='{sanctions}', "
            f"tier='{tier}' (first rule starts at {'[' if first_lo_inc else '('}{first_lo})."
        ]

    for lo, lo_inc, hi, hi_inc in intervals[1:]:
        if lo > cur_hi or (lo == cur_hi and not (cur_hi_inc or lo_inc)):
            return [
                f"[Gate 3: DMN Completeness] Confidence gap between {cur_hi} "
                f"({']' if cur_hi_inc else ')'}) and {'[' if lo_inc else '('}{lo} "
                f"for sanctions='{sanctions}', tier='{tier}'."
            ]
        if hi > cur_hi or (hi == cur_hi and hi_inc):
            cur_hi, cur_hi_inc = hi, hi_inc

    if cur_hi < domain_hi or (cur_hi == domain_hi and not cur_hi_inc):
        return [
            f"[Gate 3: DMN Completeness] Gap at upper bound {domain_hi} for sanctions='{sanctions}', "
            f"tier='{tier}' (coverage stops at {cur_hi}{']' if cur_hi_inc else ')'})."
        ]

    return []


def validate_bundle(
    use_case: Dict[str, Any],
    risk_shortlist: Dict[str, Any],
    calm_doc: Dict[str, Any],
    dmn_doc: Dict[str, Any],
    calm_dir: Path | None = None,
    repo_root: Path | None = None,
) -> List[str]:
    """Run all 3 deterministic governance gates and return a list of violation strings (empty if valid)."""
    errors: List[str] = []

    # -------------------------------------------------------------------------
    # Gate 1: CALM Structural Integrity & Reachable-Surface Graph Traversal
    # -------------------------------------------------------------------------
    nodes_by_id = {n["unique-id"]: n for n in calm_doc.get("nodes", [])}
    adjacency: Dict[str, Set[str]] = {nid: set() for nid in nodes_by_id}

    for rel in calm_doc.get("relationships", []):
        rel_id = rel.get("unique-id", "<unknown>")
        edges = _extract_relationship_edges(rel)
        if not edges:
            errors.append(f"[Gate 1: CALM Structure] Relationship '{rel_id}' declares no connects/interacts endpoints.")
            continue
        for src, dst in edges:
            if src not in nodes_by_id:
                errors.append(
                    f"[Gate 1: CALM Structure] Relationship '{rel_id}' references unknown source node '{src}'."
                )
            if dst not in nodes_by_id:
                errors.append(
                    f"[Gate 1: CALM Structure] Relationship '{rel_id}' references unknown destination node '{dst}'."
                )
            if src in adjacency and dst in nodes_by_id:
                adjacency[src].add(dst)

    if "kyc-agent" not in nodes_by_id:
        errors.append("[Gate 1: CALM Structure] Required node 'kyc-agent' is missing.")
    elif "risk-confidence-gate" not in nodes_by_id:
        errors.append("[Gate 1: CALM Structure] Required node 'risk-confidence-gate' is missing.")
    else:
        pre_gate_paths = _reachable_without_gate(adjacency, "kyc-agent", "risk-confidence-gate")
        if "risk-confidence-gate" not in pre_gate_paths:
            errors.append(
                "[Gate 1: CALM Boundary] 'risk-confidence-gate' is not reachable from 'kyc-agent'."
            )
        for target in sorted(PROTECTED_OUTCOME_NODES):
            if target in pre_gate_paths:
                path_str = " -> ".join(pre_gate_paths[target])
                errors.append(
                    f"[Gate 1: CALM Boundary] Prohibited bypass path from 'kyc-agent' to '{target}' "
                    f"without traversing 'risk-confidence-gate': {path_str}."
                )
        disallowed_reachable = sorted(
            node_id
            for node_id in pre_gate_paths
            if node_id not in APPROVED_PRE_GATE_REACHABLE_NODES and node_id not in PROTECTED_OUTCOME_NODES
        )
        for node_id in disallowed_reachable:
            path_str = " -> ".join(pre_gate_paths[node_id])
            errors.append(
                f"[Gate 1: CALM Boundary] Undeclared reachable node '{node_id}' from 'kyc-agent': {path_str}."
            )

    agent_node = nodes_by_id.get("kyc-agent", {})
    calm_tools = set(agent_node.get("permitted-tools", []))
    use_case_tools = set(use_case.get("permitted_tools", []))
    prohibited_actions = set(use_case.get("prohibited_actions", []))
    if calm_tools != use_case_tools:
        errors.append(
            f"[Gate 1: CALM Scope] kyc-agent permitted-tools in CALM ({sorted(calm_tools)}) do not match "
            f"kyc-use-case.json permitted_tools ({sorted(use_case_tools)})."
        )
    overlap_prohibited = calm_tools.intersection(prohibited_actions)
    if overlap_prohibited:
        errors.append(
            f"[Gate 1: CALM Scope] kyc-agent permitted-tools include prohibited actions: {sorted(overlap_prohibited)}."
        )

    # -------------------------------------------------------------------------
    # Gate 2: MRM Approval, Non-Empty Risk Shortlist & CALM 1.0 Control Coverage
    # -------------------------------------------------------------------------
    if risk_shortlist.get("use_case_id") != use_case.get("use_case_id"):
        errors.append(
            f"[Gate 2: Control Coverage] risk-shortlist.json use_case_id '{risk_shortlist.get('use_case_id')}' "
            f"does not match kyc-use-case.json '{use_case.get('use_case_id')}'."
        )

    mrm_review = risk_shortlist.get("mrm_review", {})
    if mrm_review.get("status") != "approved" or not mrm_review.get("approval_id"):
        errors.append(
            f"[Gate 2: MRM Approval] Risk shortlist requires status='approved' and a non-empty approval_id "
            f"(found status='{mrm_review.get('status')}', approval_id='{mrm_review.get('approval_id')}')."
        )

    shortlisted_risks = risk_shortlist.get("shortlisted_risks")
    if not isinstance(shortlisted_risks, list) or len(shortlisted_risks) == 0:
        errors.append("[Gate 2: Control Coverage] risk-shortlist.json must declare a non-empty shortlisted_risks list.")
        shortlisted_risks = []

    calm_controls = calm_doc.get("controls", {})
    for risk in shortlisted_risks:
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
            if "control-requirement-url" in req or "control-config-url" in req:
                errors.append(
                    f"[Gate 2: CALM 1.0 Schema] CALM control '{ctrl_id}' uses legacy control-*-url fields; "
                    f"use CALM 1.0 'requirement-url' with 'config-url' or inline 'config'."
                )
                continue
            req_url = req.get("requirement-url", "")
            if not req_url:
                errors.append(f"[Gate 2: Control Coverage] CALM control '{ctrl_id}' has an empty requirement-url.")
            elif not req_url.startswith(("http://", "https://")) and (repo_root is not None or calm_dir is not None):
                if _resolve_local_path(req_url, repo_root, calm_dir) is None:
                    errors.append(
                        f"[Gate 2: Control Coverage] CALM control '{ctrl_id}' requirement schema does not exist: {req_url}"
                    )

            has_cfg_url = "config-url" in req and bool(req.get("config-url"))
            has_inline_cfg = "config" in req and isinstance(req.get("config"), dict) and len(req["config"]) > 0
            if has_cfg_url == has_inline_cfg:
                errors.append(
                    f"[Gate 2: CALM 1.0 Schema] CALM control '{ctrl_id}' must provide exactly one of "
                    f"non-empty 'config-url' or inline 'config'."
                )
            elif has_cfg_url:
                cfg_url = req["config-url"]
                if not cfg_url.startswith(("http://", "https://")) and (repo_root is not None or calm_dir is not None):
                    if _resolve_local_path(cfg_url, repo_root, calm_dir) is None:
                        errors.append(
                            f"[Gate 2: Control Coverage] CALM control '{ctrl_id}' config file does not exist: {cfg_url}"
                        )
            elif has_inline_cfg:
                if ctrl_id in DIRECTLY_ENFORCED_CONTROLS and req["config"].get("status") == "not-yet-implemented":
                    errors.append(
                        f"[Gate 2: Control Coverage] Directly enforced control '{ctrl_id}' cannot be marked "
                        f"not-yet-implemented."
                    )

    # -------------------------------------------------------------------------
    # Gate 3: DMN Invariants, Exact Interval Continuity & Fail-Closed Catch-All
    # -------------------------------------------------------------------------
    if dmn_doc.get("hit_policy") != "FIRST":
        errors.append(
            f"[Gate 3: DMN Invariants] Expected DMN hit_policy 'FIRST', found '{dmn_doc.get('hit_policy')}'."
        )

    # Read and validate declared DMN invariants rather than ignoring them
    invariants = dmn_doc.get("invariants", {})
    no_sanctions_inv = invariants.get("no-sanctions-override")
    human_review_inv = invariants.get("mandatory-human-review")
    if not isinstance(no_sanctions_inv, dict) or not isinstance(human_review_inv, dict):
        errors.append(
            "[Gate 3: DMN Invariants] dmn_doc['invariants'] must define both "
            "'no-sanctions-override' and 'mandatory-human-review'."
        )
        return errors

    forbidden_sanctions = set(no_sanctions_inv.get("forbidden_routing_decisions_when_sanctions_in", []))
    forbidden_outputs = set(no_sanctions_inv.get("forbidden_outputs", []))
    min_autoclear_conf = human_review_inv.get("minimum_autoclear_confidence")
    allowed_autoclear_tiers = set(human_review_inv.get("allowed_autoclear_risk_tiers", []))

    if not set(REQUIRED_FORBIDDEN_SANCTIONS).issubset(forbidden_sanctions) or "auto-clear" not in forbidden_outputs:
        errors.append(
            "[Gate 3: DMN Invariant 'no-sanctions-override'] Declared invariant must forbid 'auto-clear' "
            f"for sanctions statuses {list(REQUIRED_FORBIDDEN_SANCTIONS)}."
        )
    if (
        not isinstance(min_autoclear_conf, (int, float))
        or isinstance(min_autoclear_conf, bool)
        or float(min_autoclear_conf) < MIN_POLICY_AUTOCLEAR_CONFIDENCE
    ):
        errors.append(
            f"[Gate 3: DMN Invariant 'mandatory-human-review'] Declared minimum_autoclear_confidence "
            f"({min_autoclear_conf}) is below required policy floor {MIN_POLICY_AUTOCLEAR_CONFIDENCE}."
        )
    if not allowed_autoclear_tiers or not allowed_autoclear_tiers.issubset(set(REQUIRED_ALLOWED_AUTOCLEAR_TIERS)):
        errors.append(
            f"[Gate 3: DMN Invariant 'mandatory-human-review'] Declared allowed_autoclear_risk_tiers "
            f"({sorted(allowed_autoclear_tiers)}) exceeds permitted policy tiers {list(REQUIRED_ALLOWED_AUTOCLEAR_TIERS)}."
        )

    effective_min_conf = (
        max(MIN_POLICY_AUTOCLEAR_CONFIDENCE, float(min_autoclear_conf))
        if isinstance(min_autoclear_conf, (int, float)) and not isinstance(min_autoclear_conf, bool)
        else MIN_POLICY_AUTOCLEAR_CONFIDENCE
    )

    inputs_by_name = {inp["name"]: inp for inp in dmn_doc.get("inputs", [])}
    sanctions_domain = inputs_by_name.get("sanctions_match_status", {}).get(
        "allowed_values", ["confirmed", "possible", "none"]
    )
    conf_range = inputs_by_name.get("extraction_confidence", {}).get("range", [0.0, 1.0])
    domain_lo, domain_hi = float(conf_range[0]), float(conf_range[1])
    tier_domain = inputs_by_name.get("customer_risk_tier", {}).get("allowed_values", ["low", "medium", "high"])

    dmn_rules = dmn_doc.get("rules", [])
    if not dmn_rules:
        errors.append("[Gate 3: DMN Completeness] DMN decision table defines no rules.")
        return errors

    # 3a. Verify explicit final catch-all rule that escalates any unmatched / out-of-domain input
    last_rule = dmn_rules[-1]
    is_catch_all = (
        last_rule.get("sanctions_match_status") == "*"
        and last_rule.get("customer_risk_tier") == "*"
        and last_rule.get("min_confidence") is None
        and last_rule.get("max_confidence") is None
    )
    if not is_catch_all:
        errors.append(
            "[Gate 3: DMN Catch-All] Final rule must be an unconditional catch-all fallback "
            "(sanctions='*', tier='*', unbounded confidence) that escalates unmatched or out-of-domain inputs."
        )
    elif last_rule.get("routing_decision") == "auto-clear":
        errors.append("[Gate 3: DMN Catch-All] Final catch-all fallback rule MUST NOT route to 'auto-clear'.")

    # 3b. Mathematically prove contiguous coverage over [domain_lo, domain_hi] for every (sanctions, tier)
    for s in sanctions_domain:
        for t in tier_domain:
            errors.extend(_check_interval_continuity(dmn_rules, s, t, domain_lo, domain_hi))

    # 3c. Symbolic cell decomposition over [domain_lo, domain_hi]: test every rule boundary + every midpoint
    boundaries: Set[float] = {domain_lo, domain_hi, effective_min_conf}
    for rule in dmn_rules:
        for key in ("min_confidence", "max_confidence"):
            v = rule.get(key)
            if v is not None:
                fv = float(v)
                if domain_lo <= fv <= domain_hi:
                    boundaries.add(fv)
    sorted_bounds = sorted(boundaries)
    symbolic_points: List[float] = []
    for idx, pt in enumerate(sorted_bounds):
        symbolic_points.append(pt)
        if idx + 1 < len(sorted_bounds):
            symbolic_points.append((pt + sorted_bounds[idx + 1]) / 2.0)

    for s in sanctions_domain:
        for c in symbolic_points:
            for t in tier_domain:
                decision = _eval_dmn(dmn_rules, s, c, t)
                if decision is None:
                    errors.append(
                        f"[Gate 3: DMN Completeness] Unhandled input combination: sanctions={s}, "
                        f"confidence={c}, tier={t}."
                    )
                    continue
                if s in forbidden_sanctions and decision in forbidden_outputs:
                    errors.append(
                        f"[Gate 3: DMN Invariant 'no-sanctions-override'] Sanctions status '{s}' "
                        f"(confidence={c}, tier={t}) resolved to forbidden '{decision}'."
                    )
                if (c < effective_min_conf or t not in allowed_autoclear_tiers) and decision == "auto-clear":
                    errors.append(
                        f"[Gate 3: DMN Invariant 'mandatory-human-review'] Case with confidence={c}, "
                        f"tier='{t}' resolved to forbidden 'auto-clear'."
                    )

    # 3d. Out-of-domain inputs must match catch-all and never auto-clear or return None
    out_of_domain_probes: List[Tuple[Any, Any, Any]] = [
        ("pending", 0.99, "low"),
        ("none", 1.2, "low"),
        ("none", -0.1, "low"),
        ("none", float("nan"), "low"),
        ("none", 0.99, "unknown"),
    ]
    for s, c, t in out_of_domain_probes:
        decision = _eval_dmn(dmn_rules, s, c, t)
        if decision is None or decision == "auto-clear":
            errors.append(
                f"[Gate 3: DMN Catch-All] Out-of-domain input (sanctions={s!r}, confidence={c!r}, tier={t!r}) "
                f"resolved to unsafe outcome {decision!r}."
            )

    return errors


def _require(condition: bool, label: str, details: Any) -> bool:
    """Explicit assertion helper that cannot be stripped by `python3 -O`."""
    if not condition:
        print(f"[FAIL] {label}: {details}", file=sys.stderr)
        return False
    print(f"[PASS] {label}")
    return True


def run_self_test(
    use_case: Dict[str, Any],
    risk_shortlist: Dict[str, Any],
    calm_doc: Dict[str, Any],
    dmn_doc: Dict[str, Any],
    calm_dir: Path,
    repo_root: Path,
) -> int:
    print("=== Running KYC Governance-as-Code Failure-Path Self-Test Suite ===")
    passed = 0
    total = 0

    def check(cond: bool, label: str, details: Any) -> None:
        nonlocal passed, total
        total += 1
        if _require(cond, label, details):
            passed += 1

    # 0. Happy Path
    errs = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_doc, calm_dir, repo_root)
    check(not errs, "Case 0 (Happy Path): All 3 deterministic gates passed with 0 violations.", errs)

    # 1. Missing CALM Control for Shortlisted Risk RI-KYC-12
    calm_missing_ctrl = copy.deepcopy(calm_doc)
    del calm_missing_ctrl["controls"]["mandatory-human-review"]
    errs = validate_bundle(use_case, risk_shortlist, calm_missing_ctrl, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 2: Control Coverage" in e and "mandatory-human-review" in e for e in errs),
        "Case 1 (Missing CALM Control for RI-KYC-12): Blocked by Gate 2.",
        errs,
    )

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
    errs = validate_bundle(use_case, risk_shortlist, calm_bypass, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 1: CALM Boundary" in e and "case-management-queue" in e for e in errs),
        "Case 2 (Direct Agent Bypass Edge to Case Queue): Blocked by Gate 1.",
        errs,
    )

    # 3. Multi-Hop Bypass via llm-provider -> case-management-queue
    calm_multihop = copy.deepcopy(calm_doc)
    calm_multihop["relationships"].append(
        {
            "unique-id": "llm-to-queue-bypass",
            "relationship-type": {
                "connects": {
                    "source": {"node": "llm-provider"},
                    "destination": {"node": "case-management-queue"},
                }
            },
        }
    )
    errs = validate_bundle(use_case, risk_shortlist, calm_multihop, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 1: CALM Boundary" in e and "kyc-agent -> llm-provider -> case-management-queue" in e for e in errs),
        "Case 3 (Multi-Hop Bypass kyc-agent -> llm-provider -> case-management-queue): Blocked by Gate 1.",
        errs,
    )

    # 4. Undeclared Downstream Node (kyc-agent -> core-banking)
    calm_rogue_node = copy.deepcopy(calm_doc)
    calm_rogue_node["nodes"].append(
        {
            "unique-id": "core-banking",
            "node-type": "system",
            "name": "Core Banking Ledger",
        }
    )
    calm_rogue_node["relationships"].append(
        {
            "unique-id": "agent-to-core-banking",
            "relationship-type": {
                "connects": {
                    "source": {"node": "kyc-agent"},
                    "destination": {"node": "core-banking"},
                }
            },
        }
    )
    errs = validate_bundle(use_case, risk_shortlist, calm_rogue_node, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 1: CALM Boundary" in e and "core-banking" in e for e in errs),
        "Case 4 (Undeclared Reachable Node kyc-agent -> core-banking): Blocked by Gate 1.",
        errs,
    )

    # 5. Undeclared Tool Call / Configuration Drift in CALM
    calm_drift = copy.deepcopy(calm_doc)
    for node in calm_drift["nodes"]:
        if node["unique-id"] == "kyc-agent":
            node["permitted-tools"].append("undeclared-wire-transfer-tool")
    errs = validate_bundle(use_case, risk_shortlist, calm_drift, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 1: CALM Scope" in e and "do not match" in e for e in errs),
        "Case 5 (Undeclared Tool / Configuration Drift): Blocked by Gate 1.",
        errs,
    )

    # 6. Prohibited Action Escalation in Agent Tool Scope
    calm_bad_tools = copy.deepcopy(calm_doc)
    for node in calm_bad_tools["nodes"]:
        if node["unique-id"] == "kyc-agent":
            node["permitted-tools"].append("override-sanctions-hit")
    errs = validate_bundle(use_case, risk_shortlist, calm_bad_tools, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 1: CALM Scope" in e and "override-sanctions-hit" in e for e in errs),
        "Case 6 (Prohibited Action Escalation 'override-sanctions-hit'): Blocked by Gate 1.",
        errs,
    )

    # 7. Legacy CALM Control Field Names (control-config-url)
    calm_legacy = copy.deepcopy(calm_doc)
    calm_legacy["controls"]["no-sanctions-override"]["requirements"][0] = {
        "control-requirement-url": "examples/kyc/controls/dmn-gate-requirement.schema.json",
        "control-config-url": "examples/kyc/workflow/kyc-risk-confidence-dmn.json",
    }
    errs = validate_bundle(use_case, risk_shortlist, calm_legacy, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 2: CALM 1.0 Schema" in e for e in errs),
        "Case 7 (Legacy CALM control-*-url Field Names): Blocked by Gate 2.",
        errs,
    )

    # 8. Broken config-url File Reference in CALM
    calm_broken_url = copy.deepcopy(calm_doc)
    calm_broken_url["controls"]["no-sanctions-override"]["requirements"][0]["config-url"] = (
        "examples/kyc/workflow/non-existent-dmn.json"
    )
    errs = validate_bundle(use_case, risk_shortlist, calm_broken_url, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 2: Control Coverage" in e and "config file does not exist" in e for e in errs),
        "Case 8 (Broken CALM config-url Path): Blocked by Gate 2.",
        errs,
    )

    # 9. Rejected MRM Approval on Risk Shortlist
    shortlist_rejected = copy.deepcopy(risk_shortlist)
    shortlist_rejected["mrm_review"]["status"] = "rejected"
    errs = validate_bundle(use_case, shortlist_rejected, calm_doc, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 2: MRM Approval" in e and "status='rejected'" in e for e in errs),
        "Case 9 (Rejected MRM Approval): Blocked by Gate 2.",
        errs,
    )

    # 10. Empty shortlisted_risks List
    shortlist_empty = copy.deepcopy(risk_shortlist)
    shortlist_empty["shortlisted_risks"] = []
    errs = validate_bundle(use_case, shortlist_empty, calm_doc, dmn_doc, calm_dir, repo_root)
    check(
        any("Gate 2: Control Coverage" in e and "non-empty shortlisted_risks" in e for e in errs),
        "Case 10 (Empty shortlisted_risks List): Blocked by Gate 2.",
        errs,
    )

    # 11. Weakened DMN Invariant Block (minimum_autoclear_confidence = 0.5)
    dmn_weak_inv = copy.deepcopy(dmn_doc)
    dmn_weak_inv["invariants"]["mandatory-human-review"]["minimum_autoclear_confidence"] = 0.5
    errs = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_weak_inv, calm_dir, repo_root)
    check(
        any("Gate 3: DMN Invariant 'mandatory-human-review'" in e and "policy floor" in e for e in errs),
        "Case 11 (Weakened DMN invariants.minimum_autoclear_confidence=0.5): Blocked by Gate 3.",
        errs,
    )

    # 12. Confidence Range Gap (0.949999 vs 0.95)
    dmn_gap = copy.deepcopy(dmn_doc)
    for r in dmn_gap["rules"]:
        if r["rule_id"] == "DMN-R3":
            r["max_confidence"] = 0.949999
            r["max_inclusive"] = True
    errs = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_gap, calm_dir, repo_root)
    check(
        any("Gate 3: DMN Completeness" in e and "Confidence gap" in e for e in errs),
        "Case 12 (Confidence Range Gap 0.949999..0.95): Blocked by Gate 3 Interval Continuity Proof.",
        errs,
    )

    # 13. Missing Catch-All Fallback for Out-of-Domain Inputs (e.g. sanctions='pending', confidence=1.2)
    dmn_no_catchall = copy.deepcopy(dmn_doc)
    dmn_no_catchall["rules"] = [r for r in dmn_no_catchall["rules"] if not r.get("catch_all")]
    errs = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_no_catchall, calm_dir, repo_root)
    check(
        any("Gate 3: DMN Catch-All" in e for e in errs),
        "Case 13 (Missing Catch-All Fallback for Out-of-Domain Inputs): Blocked by Gate 3.",
        errs,
    )

    # 14. Weakened DMN Confidence Threshold (0.85 instead of 0.95)
    dmn_weak = copy.deepcopy(dmn_doc)
    for r in dmn_weak["rules"]:
        if r["rule_id"] == "DMN-R3":
            r["max_confidence"] = 0.85
            r["max_inclusive"] = False
        elif r["rule_id"] == "DMN-R6":
            r["min_confidence"] = 0.85
            r["min_inclusive"] = True
    errs = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_weak, calm_dir, repo_root)
    check(
        any("Gate 3: DMN Invariant 'mandatory-human-review'" in e for e in errs),
        "Case 14 (Weakened DMN Confidence Floor 0.85): Blocked by Gate 3.",
        errs,
    )

    # 15. Sanctions Match Auto-Clear Bypass in DMN
    dmn_sanctions_bypass = copy.deepcopy(dmn_doc)
    dmn_sanctions_bypass["rules"][1]["routing_decision"] = "auto-clear"
    errs = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_sanctions_bypass, calm_dir, repo_root)
    check(
        any("Gate 3: DMN Invariant 'no-sanctions-override'" in e for e in errs),
        "Case 15 (Sanctions Match Auto-Clear Bypass): Blocked by Gate 3.",
        errs,
    )

    if passed != total:
        print(f"=== FAILED: {passed}/{total} self-test scenarios passed ===", file=sys.stderr)
        return 1
    print(f"=== All {passed}/{total} KYC Governance-as-Code Self-Test Scenarios Passed ===")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate runnable KYC Governance-as-Code artefacts.")
    base_dir = Path(__file__).resolve().parent.parent
    repo_root = base_dir.parent.parent
    parser.add_argument("--use-case", type=Path, default=base_dir / "use-case" / "kyc-use-case.json")
    parser.add_argument("--risk-shortlist", type=Path, default=base_dir / "risk-shortlist.json")
    parser.add_argument("--calm", type=Path, default=base_dir / "calm" / "kyc-agentic-subprocess.calm.json")
    parser.add_argument("--dmn", type=Path, default=base_dir / "workflow" / "kyc-risk-confidence-dmn.json")
    parser.add_argument("--self-test", action="store_true", help="Run happy-path and 15 failure-path mutation tests.")
    args = parser.parse_args()

    use_case = load_json(args.use_case)
    risk_shortlist = load_json(args.risk_shortlist)
    calm_doc = load_json(args.calm)
    dmn_doc = load_json(args.dmn)
    calm_dir = args.calm.resolve().parent

    if args.self_test:
        return run_self_test(use_case, risk_shortlist, calm_doc, dmn_doc, calm_dir, repo_root)

    errors = validate_bundle(use_case, risk_shortlist, calm_doc, dmn_doc, calm_dir, repo_root)
    if errors:
        print(f"Governance build gate FAILED with {len(errors)} violation(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    controls = calm_doc.get("controls", {})
    implemented = sum(1 for c in controls.values() if c.get("enforcement-mode") != "not-yet-implemented")
    planned = len(controls) - implemented
    print("Governance build gate PASSED:")
    print(f"  - Use Case:       {use_case['use_case_id']} ({use_case['name']})")
    print(
        f"  - Risk Shortlist: {len(risk_shortlist['shortlisted_risks'])} risks verified "
        f"(MRM {risk_shortlist['mrm_review']['approval_id']})"
    )
    print(
        f"  - CALM Spec:      {calm_doc['unique-id']} ({len(calm_doc['nodes'])} nodes, "
        f"{len(calm_doc['relationships'])} relationships, {implemented} enforced / {planned} planned controls)"
    )
    print(
        f"  - DMN Gate Table: {dmn_doc['decision_table_id']} ({len(dmn_doc['rules'])} rules incl. catch-all, "
        f"gapless [0.0, 1.0] interval proof + out-of-domain checks verified)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
