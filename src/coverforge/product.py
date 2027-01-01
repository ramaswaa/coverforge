"""A product is data: fields, rules, rating and the risk signals the AI may raise.

Mistakes that would break a quote (unknown field, uncovered choice, gap in bands) are rejected at publish time.
"""

from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Slug = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
Scalar = bool | int | float | str


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FieldSpec(Strict):
    type: Literal["integer", "number", "boolean", "choice"]
    min: float | None = None
    max: float | None = None
    choices: list[str] = []

    @model_validator(mode="after")
    def _shape(self) -> "FieldSpec":
        if (self.type == "choice") != bool(self.choices):
            raise ValueError("choices are required for type 'choice' and not allowed otherwise")
        if self.type in ("integer", "number") and (self.min is None or self.max is None or self.min > self.max):
            raise ValueError("numeric fields need min <= max")
        return self

    def problem(self, value: Any) -> str | None:
        if self.type == "boolean":
            return None if isinstance(value, bool) else "must be true or false"
        if self.type == "choice":
            return None if value in self.choices else f"must be one of {self.choices}"
        ok = isinstance(value, int) or (self.type == "number" and isinstance(value, float))
        if isinstance(value, bool) or not ok:
            return f"must be a {self.type}"
        return None if self.min <= value <= self.max else f"must be between {self.min:g} and {self.max:g}"


class Condition(Strict):
    field: str
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte"]
    value: Scalar

    def holds(self, risk: dict[str, Any]) -> bool:
        left, right = risk[self.field], self.value
        match self.op:
            case "eq":
                return left == right
            case "ne":
                return left != right
            case "gt":
                return left > right
            case "gte":
                return left >= right
            case "lt":
                return left < right
            case "lte":
                return left <= right


class Rule(Strict):
    id: Slug
    when_all: list[Condition] = Field(min_length=1)
    action: Literal["refer", "decline"]
    reason: str


class Band(Strict):
    up_to: Decimal | None
    factor: Decimal = Field(gt=0)


class Factor(Strict):
    field: str
    table: dict[str, Decimal] | None = None
    bands: list[Band] | None = None

    def value(self, risk: dict[str, Any]) -> Decimal:
        raw = risk[self.field]
        if self.table is not None:
            return self.table[str(raw).lower() if isinstance(raw, bool) else raw]
        number = Decimal(str(raw))
        return next(b.factor for b in self.bands if b.up_to is None or number <= b.up_to)


class Rating(Strict):
    base: Decimal = Field(gt=0)
    minimum_premium: Decimal = Field(ge=0)
    factors: list[Factor]


class Signal(Strict):
    code: Slug
    description: str


class ProductDefinition(Strict):
    product_id: Slug
    name: str
    currency: Literal["EUR", "GBP"]
    fields: dict[Slug, FieldSpec] = Field(min_length=1)
    rules: list[Rule]
    rating: Rating
    signals: list[Signal]
    auto_quote_limit: Decimal = Field(gt=0)

    @model_validator(mode="after")
    def _consistent(self) -> "ProductDefinition":
        for label, ids in (("rule", [r.id for r in self.rules]), ("signal", [s.code for s in self.signals])):
            if len(ids) != len(set(ids)):
                raise ValueError(f"duplicate {label} ids")
        for rule in self.rules:
            for c in rule.when_all:
                spec = self._spec(c.field, f"rule {rule.id}")
                if spec.type in ("choice", "boolean") and c.op not in ("eq", "ne"):
                    raise ValueError(f"rule {rule.id}: {c.op} does not apply to {spec.type} field {c.field}")
                numeric = isinstance(c.value, int | float) and not isinstance(c.value, bool)
                fits = numeric if spec.type in ("integer", "number") else spec.problem(c.value) is None
                if not fits:
                    raise ValueError(f"rule {rule.id}: {c.value!r} is not a possible value of {c.field}")
        for f in self.rating.factors:
            self._check_factor(f, self._spec(f.field, "rating"))
        return self

    def _spec(self, name: str, where: str) -> FieldSpec:
        if name not in self.fields:
            raise ValueError(f"{where}: unknown field {name}")
        return self.fields[name]

    @staticmethod
    def _check_factor(f: Factor, spec: FieldSpec) -> None:
        if (f.table is None) == (f.bands is None):
            raise ValueError(f"factor {f.field}: give either table or bands")
        if spec.type in ("choice", "boolean"):
            expected = set(spec.choices) if spec.type == "choice" else {"true", "false"}
            if f.table is None or set(f.table) != expected or min(f.table.values()) <= 0:
                raise ValueError(f"factor {f.field}: table must give a positive factor for exactly {sorted(expected)}")
            return
        if not f.bands or f.bands[-1].up_to is not None:
            raise ValueError(f"factor {f.field}: needs bands, and the last must be open (up_to: null)")
        edges = [b.up_to for b in f.bands[:-1]]
        if None in edges or edges != sorted(set(edges)):
            raise ValueError(f"factor {f.field}: bands must be strictly ascending")

    def problems(self, risk: dict[str, Any]) -> list[str]:
        found = [f"{n}: unknown field" for n in risk if n not in self.fields]
        for name, spec in self.fields.items():
            problem = spec.problem(risk[name]) if name in risk else "is required"
            if problem:
                found.append(f"{name}: {problem}")
        return found

    def evaluate(self, risk: dict[str, Any]) -> dict[str, Any]:
        """Rules and price. Deterministic: same version and risk, same answer."""
        hits = [r for r in self.rules if all(c.holds(risk) for c in r.when_all)]
        premium, breakdown = self.rating.base, []
        for f in self.rating.factors:
            factor = f.value(risk)
            premium *= factor
            breakdown.append({"field": f.field, "factor": str(factor)})
        premium = max(premium, self.rating.minimum_premium).quantize(Decimal("0.01"), ROUND_HALF_UP)
        return {
            "premium": str(premium),
            "breakdown": breakdown,
            "declines": [{"source": "rule", "code": r.id, "detail": r.reason} for r in hits if r.action == "decline"],
            "referrals": [{"source": "rule", "code": r.id, "detail": r.reason} for r in hits if r.action == "refer"],
        }
