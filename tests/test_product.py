import copy

import pytest
import yaml
from conftest import CYBER, ROOT
from pydantic import ValidationError

from coverforge.product import ProductDefinition

GOOD = yaml.safe_load((ROOT / "products/harbour-mutual/sme-cyber.yaml").read_text())


def test_price_is_exact():
    r = ProductDefinition.model_validate(GOOD).evaluate(
        CYBER | {"annual_turnover": 1_000_001, "sector": "manufacturing", "prior_incidents": 2})
    assert r["premium"] == "2974.32"
    assert [b["factor"] for b in r["breakdown"]] == ["2.4", "1.2", "0.85", "1.35"]


def test_minimum_premium():
    d = copy.deepcopy(GOOD)
    d["rating"]["minimum_premium"] = 5000
    assert ProductDefinition.model_validate(d).evaluate(CYBER)["premium"] == "5000.00"


@pytest.mark.parametrize("break_it", [
    lambda d: d["rules"][0]["when_all"][0].update(field="nope"),
    lambda d: d["rules"][0]["when_all"][0].update(value="four"),
    lambda d: d["rules"][1]["when_all"][0].update(value="mining"),
    lambda d: d["rules"][1]["when_all"][0].update(op="gt"),
    lambda d: d["rating"]["factors"][1]["table"].pop("retail"),
    lambda d: d["rating"]["factors"][0]["bands"].pop(),
    lambda d: d["rating"]["factors"][0]["bands"].reverse(),
    lambda d: d["rating"]["factors"][2]["table"].update({"true": 0}),
    lambda d: d["rules"].append(d["rules"][0]),
    lambda d: d.update(surprise=1),
])
def test_broken_products_cannot_be_published(break_it):
    d = copy.deepcopy(GOOD)
    break_it(d)
    with pytest.raises(ValidationError):
        ProductDefinition.model_validate(d)
