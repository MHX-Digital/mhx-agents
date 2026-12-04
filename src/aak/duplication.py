"""Read-only duplication matching and baseline-to-candidate evidence."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

MAX_INPUT_BYTES = 2 * 1024 * 1024


def read_json(path: Path) -> tuple[object, str]:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("JSON input must be a regular file")
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("JSON input must be a regular file")
        raw = source.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("JSON input exceeds the size limit")
    try:
        return json.loads(raw), hashlib.sha256(raw).hexdigest()
    except RecursionError as exc:
        raise ValueError("JSON input nesting exceeds the limit") from exc


def parse_policy(data: object) -> tuple[list, int]:
    if isinstance(data, list):
        incidents, minimum = data, 1
    elif isinstance(data, dict) and data.get("schemaVersion") == "1.0":
        incidents, minimum = data.get("incidents"), data.get("minimumComponentMatches", 1)
    else:
        raise ValueError("invalid duplication policy")
    return validate_policy(incidents, minimum)


def validate_policy(incidents: object, minimum: object) -> tuple[list, int]:
    if not isinstance(incidents, list) or type(minimum) is not int or not 1 <= minimum <= 10:
        raise ValueError("invalid incidents or component-match threshold")
    for incident in incidents:
        if not isinstance(incident, dict):
            raise ValueError("expected an incident object")
        for field in ("businessTerms", "acceptedAliases"):
            terms = incident.get(field, [])
            if not isinstance(terms, list) or any(not isinstance(term, str) or not term.strip() for term in terms):
                raise ValueError("incident terms must be nonempty strings")
    return incidents, minimum


def duplication_candidates(description: str, components: list, policy: tuple[list, int]) -> dict:
    incidents, minimum = policy
    lowered = description.lower()
    incident = next((
        item for item in incidents
        if any(term.lower() in lowered for term in item.get("businessTerms", []) + item.get("acceptedAliases", []))
    ), None)
    words = {word for word in lowered.split() if len(word) > 3}
    candidates = []
    if len(words) >= minimum:
        for component in components:
            haystack = (component["path"] + " " + " ".join(component.get("exports", []))).lower()
            if sum(word in haystack for word in words) >= minimum:
                candidates.append(component)
                if len(candidates) == 10:
                    break
    return {"matchedIncident": incident, "candidateComponents": candidates}


def _grade(case: dict, components: list, policy: tuple[list, int]) -> tuple[bool, bool]:
    result = duplication_candidates(case["description"], components, policy)
    target = (result["matchedIncident"] or {}).get("canonicalTarget")
    found = [component["path"] for component in result["candidateComponents"]]
    return target == case["canonicalTarget"], found == case["candidatePaths"]


def evaluate_feedback(baseline: Path, candidate: Path, architecture: Path, held_out: Path) -> dict:
    texts = {}
    digests = {}
    for label, path in (
        ("baseline", baseline), ("candidate", candidate), ("map", architecture), ("heldOut", held_out),
    ):
        texts[label], digests[label] = read_json(path)
    old = parse_policy(texts["baseline"])
    new = parse_policy(texts["candidate"])
    index = texts["map"]
    cases = texts["heldOut"]
    if not isinstance(index, dict) or not isinstance(index.get("components"), list):
        raise ValueError("expected a map with components")
    components = index["components"]
    if len(components) > 5000 or any(
        not isinstance(component, dict) or not isinstance(component.get("path"), str)
        or not isinstance(component.get("exports", []), list)
        or any(not isinstance(symbol, str) for symbol in component.get("exports", []))
        for component in components
    ):
        raise ValueError("invalid or oversized map components")
    if not isinstance(cases, list) or not 1 <= len(cases) <= 100:
        raise ValueError("expected between 1 and 100 held-out cases")
    before = 0
    after = 0
    improved = []
    regressions = []
    seen = set()
    for case in cases:
        if (
            not isinstance(case, dict) or not isinstance(case.get("id"), str)
            or not 0 < len(case["id"]) <= 96 or case["id"] in seen
            or not isinstance(case.get("description"), str) or not 0 < len(case["description"]) <= 1000
            or "canonicalTarget" not in case
            or (case["canonicalTarget"] is not None and not isinstance(case["canonicalTarget"], dict))
            or not isinstance(case.get("candidatePaths"), list)
            or len(case["candidatePaths"]) > 10
            or any(not isinstance(path, str) for path in case["candidatePaths"])
        ):
            raise ValueError("invalid or duplicate held-out case")
        case_id = case["id"]
        seen.add(case_id)
        was_correct = _grade(case, components, old)
        is_correct = _grade(case, components, new)
        before += all(was_correct)
        after += all(is_correct)
        if any(was and not now for was, now in zip(was_correct, is_correct)):
            regressions.append(case_id)
        elif any(not was and now for was, now in zip(was_correct, is_correct)):
            improved.append(case_id)
    return {
        "schemaVersion": "1.0", "sha256": digests,
        "before": {"cases": len(cases), "passed": before},
        "after": {"cases": len(cases), "passed": after},
        "improved": sorted(improved), "regressions": sorted(regressions),
    }
