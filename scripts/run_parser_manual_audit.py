"""Compare two committed notebook parsers on the frozen annotated audit cases."""

import argparse
import ast
import hashlib
import io
import json
from collections import Counter
from contextlib import redirect_stdout
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import pandas as pd

from run_parser_typo_pilot import NOTEBOOK, ROOT, git, load_parser, write_json


FIXTURE = "documents/sisarasa_v4_audit_parser.json"
HOLDOUT = "documents/sisarasa_v4_audit_parser_holdout.json"
RUNNER = "scripts/run_parser_manual_audit.py"
ANCHOR = "pisang"
DEFINITIONS = {
    "e22a85dc": {"_identity_token_func", "BaseRetriever", "SetOverlapRetriever"},
    "b60a76c9": {"_retrieve_filtered", "search_sisarasa"},
}


def load_demo(notebook, parser):
    namespace = {
        "PARSER": parser, "pd": pd, "Dict": Dict, "List": List,
        "IndonesianIngredientParser": type(parser),
        "Optional": Optional, "Tuple": Tuple,
    }
    for cell in notebook["cells"]:
        if cell["id"] not in DEFINITIONS:
            continue
        tree = ast.parse("".join(cell["source"]))
        nodes = [
            node for node in tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
            or getattr(node, "name", None) in DEFINITIONS[cell["id"]]
        ]
        exec(compile(ast.Module(nodes, []), cell["id"], "exec"), namespace)
    return namespace


def evaluate_case(case, parser, demo):
    raw = [ANCHOR, case["line"]]
    fields = parser.extract_ingredients_from_recipe(raw)
    groups = sorted(sorted(group) for group in parser.recipe_core_requirements(
        raw, fields["ingredients_core_set"],
    ))
    row = {**fields, "doc_id": case["id"], "title_clean": "Resep audit",
           "main_category": "other", "ingredients_raw_list": raw, "steps_raw_list": []}
    corpus = pd.DataFrame([row])
    model = demo["SetOverlapRetriever"](parser)
    model.index(corpus)
    demo["df_all"] = corpus
    for name in ("setoverlap", "tfidf", "bm25", "hybrid"):
        demo[f"model_{name}"] = model

    typo = case.get("typo")
    stock = set(case["stock"]) | {ANCHOR}
    query = ", ".join([ANCHOR, *([typo] if typo else case["stock"])])
    before = parser.parse_query(query)
    offered = next((item["candidates"] for item in before["suggestions"]
                    if item["original"] == typo), [])
    target = case["stock"][0] if typo else None
    rank = offered.index(target) + 1 if target in offered else None
    choices = {typo: target} if rank is not None and rank <= 3 else None
    with redirect_stdout(io.StringIO()):
        result = demo["search_sisarasa"](query, top_k=1, model_name="setoverlap",
                                         ingredient_choices=choices)
    actual = result.iloc[0]
    actual_missing = [] if actual["Missing Core"] == "-" else actual["Missing Core"].split(", ")
    actual_coverage = float(actual["Match%"])
    expected_groups = sorted([[ANCHOR], *[sorted(group) for group in case["required"]]])
    expected_missing = sorted(" atau ".join(group) for group in expected_groups if not stock.intersection(group))
    expected_coverage = round(100 * (len(expected_groups) - len(expected_missing)) / len(expected_groups), 1)
    names = sorted(fields["ingredients_all_set"])
    checks = {
        "names_exact": names == sorted(set(case["names"]) | {ANCHOR}),
        "required_groups_exact": groups == expected_groups,
        "shopping_list_exact": actual_missing == expected_missing,
        "match_pct_exact": actual_coverage == expected_coverage,
    }
    if typo:
        checks.update(
            target_in_top3=choices is not None,
            query_unchanged_before_selection=before["resolved_query"] == query,
        )
    elif case["kind"] == "valid":
        checks["no_spurious_suggestion"] = not before["suggestions"]
    return {
        **case,
        "expected": {"required_groups": expected_groups, "missing": expected_missing,
                     "match_pct": expected_coverage},
        "actual": {"names": names, "required_groups": groups, "missing": actual_missing,
                   "match_pct": actual_coverage, "suggestions": before["suggestions"],
                   "target_rank": rank, "resolved_before": before["resolved_query"],
                   "resolved_after": result.attrs["resolved_query"]},
        "checks": checks,
    }


def evaluate(commit, cases):
    notebook = json.loads(git("show", f"{commit}:{NOTEBOOK}"))
    parser, source_hash = load_parser(notebook)
    parser.set_known_ingredients({ANCHOR} | {name for case in cases for name in case["names"]})
    demo = load_demo(notebook, parser)
    results = [evaluate_case(case, parser, demo) for case in cases]
    summary = {}
    for kind in sorted({case["kind"] for case in cases}):
        rows = [row for row in results if row["kind"] == kind]
        summary[kind] = {
            "cases": len(rows),
            "passed": {key: sum(row["checks"][key] for row in rows) for key in rows[0]["checks"]},
        }
    return {
        "input_commit": commit, "parser_source_sha256": source_hash,
        "normalization_version": parser.NORMALIZATION_VERSION,
        "query_processing_version": parser.QUERY_PROCESSING_VERSION,
    }, results, summary


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--holdout", action="store_true", help="Use the new prelabelled inputs.")
    fixture_path = HOLDOUT if cli.parse_args().holdout else FIXTURE
    git("diff", "--quiet", "HEAD", "--", NOTEBOOK, fixture_path, RUNNER)
    commit = git("rev-parse", "HEAD").decode("ascii").strip()
    fixture_bytes = git("show", f"{commit}:{fixture_path}")
    fixture = json.loads(fixture_bytes)
    cases = fixture["cases"]
    assert len({case["id"] for case in cases}) == len(cases)
    assert Counter(case["kind"] for case in cases) == dict.fromkeys(
        ("optional", "alternative", "valid", "typo"), 5,
    )
    baseline = git("rev-parse", fixture["baseline_commit"]).decode("ascii").strip()
    old_meta, old_cases, old_summary = evaluate(baseline, cases)
    new_meta, new_cases, new_summary = evaluate(commit, cases)
    now = datetime.now(timezone.utc)
    run_id = f"parser-manual-audit-{now:%Y%m%dT%H%M%S%fZ}-{commit[:8]}"
    destination = ROOT / "artifacts" / "evaluation_runs" / run_id
    destination.mkdir(exist_ok=False)
    write_json(destination / "metadata.json", {
        "run_id": run_id, "created_utc": now.isoformat(), "input_commit": commit,
        "fixture": fixture_path, "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
        "status": fixture["status"], "scope": fixture["scope"],
        "baseline": old_meta, "current": new_meta,
    })
    write_json(destination / "cases.json", {"baseline": old_cases, "current": new_cases})
    write_json(destination / "summary.json", {"baseline": old_summary, "current": new_summary})
    (destination / "_SUCCESS").touch(exist_ok=False)
    print(run_id)
    print(json.dumps({"baseline": old_summary, "current": new_summary}, indent=2))


if __name__ == "__main__":
    main()
