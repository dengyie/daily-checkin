"""Offline consumer contract; mirrored JSON, no slidex or cross-repo imports.

The slidex suite verifies base_plan + expected_plan_patch against build_plan.
Here those golden wire outputs exercise the runner's independent trust boundary.
"""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from checkin_runner import config
from checkin_runner.cf_mint_plan import validate_plan


VECTORS = json.loads(
    (Path(__file__).parent / "fixtures" / "slidex_mint_plan_vectors.json").read_text(encoding="utf-8")
)
CASES = {case["id"]: case for case in VECTORS["cases"]}


def _merge(base, patch):
    result = deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def _wire_plan(case):
    return _merge(VECTORS["base_plan"], case["expected_plan_patch"])


def _clean_plan(case):
    clean = _merge(_wire_plan(case), {"source": "remote"})
    clean = _merge(clean, case["expected_clean_patch"])
    for key in case.get("expected_clean_absent", []):
        clean.pop(key, None)
    return clean


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda case: case["id"])
def test_station_golden_output_accepted(case, monkeypatch):
    assert VECTORS["schema_version"] == 1
    monkeypatch.setattr(config, "CF_SELF_MINT_ALLOW_RAW_HTML", case.get("allow_raw_html", False))
    wire = _wire_plan(case)
    before = deepcopy(wire)
    inputs = case["station"]
    clean = validate_plan(wire, inputs["url"], inputs["kind"])
    assert clean == _clean_plan(case)
    assert wire == before, "validation must not modify the received plan"


@pytest.mark.parametrize("vector", VECTORS["runner_mutations"], ids=lambda vector: vector["id"])
def test_runner_accept_reject_vectors(vector, monkeypatch):
    case = CASES[vector["case"]]
    monkeypatch.setattr(config, "CF_SELF_MINT_ALLOW_RAW_HTML", case.get("allow_raw_html", False))
    wire = _merge(_wire_plan(case), vector["patch"])
    before = deepcopy(wire)
    inputs = case["station"]
    clean = validate_plan(wire, inputs["url"], inputs["kind"])
    if vector["accepted"]:
        assert clean == _merge(_clean_plan(case), vector["expected_clean_patch"])
    else:
        assert clean is None
    assert wire == before, "validation must not modify the received plan"
