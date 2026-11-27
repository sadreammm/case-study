"""Money tools: finance estimate, ownership estimate and currency conversion."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from cars.config import CURRENCY_RATES, FINANCE_DEFAULTS, OWNERSHIP
from cars.tools.base import ToolContext, register


class FinanceInput(BaseModel):
    price_aed: int = Field(ge=1, le=1_000_000_000)
    down_payment_pct: float = Field(default=FINANCE_DEFAULTS["down_payment_pct"], ge=0, le=100)
    annual_rate_pct: float = Field(default=FINANCE_DEFAULTS["annual_rate_pct"], ge=0, le=40)
    months: int = Field(default=FINANCE_DEFAULTS["months"], ge=6, le=120)


class FinanceOutput(BaseModel):
    estimate: bool = True
    price_aed: int
    down_payment_aed: int
    financed_aed: int
    annual_rate_pct: float
    months: int
    monthly_payment_aed: int
    total_paid_aed: int
    total_interest_aed: int
    note: str


@register(
    "finance_calculator",
    "Estimate a monthly car-loan payment from an asking price, down-payment percentage, annual rate and term. "
    "Every output is an estimate, not an offer. Use it for 'what would the monthly payment be on #12?' after "
    "reading the listing price. If no price is stated, ask the buyer or use an explicit price. Defaults: 20% "
    "down, 4.9% annual, 60 months. Example: finance_calculator(price_aed=35000, down_payment_pct=20, months=60).",
    FinanceInput, FinanceOutput,
)
def finance_calculator(args: FinanceInput, ctx: ToolContext):
    down = args.price_aed * args.down_payment_pct / 100
    financed = args.price_aed - down
    monthly_rate = args.annual_rate_pct / 100 / 12
    if monthly_rate:
        payment = financed * monthly_rate / (1 - (1 + monthly_rate) ** -args.months)
    else:
        payment = financed / args.months
    total = payment * args.months
    return {
        "estimate": True, "price_aed": args.price_aed, "down_payment_aed": round(down),
        "financed_aed": round(financed), "annual_rate_pct": args.annual_rate_pct, "months": args.months,
        "monthly_payment_aed": round(payment), "total_paid_aed": round(total + down),
        "total_interest_aed": round(total - financed),
        "note": ("Estimate only. Banks apply their own rate, fees and approval rules; check the current UAE "
                 "Central Bank car-loan limits before relying on it."),
    }


class OwnershipInput(BaseModel):
    listing_id: int | None = None
    price_aed: int | None = Field(default=None, ge=1, le=1_000_000_000)
    years: int = Field(default=OWNERSHIP["default_years"], ge=1, le=10)
    km_per_year: int = Field(default=OWNERSHIP["default_km_per_year"], ge=1_000, le=100_000)


class OwnershipOutput(BaseModel):
    estimate: bool = True
    listing_id: int | None = None
    years: int
    km_per_year: int
    annual: dict
    total: dict
    assumptions: dict
    note: str


@register(
    "cost_of_ownership",
    "Estimate the cost of owning a car over several years: fuel, insurance range, registration, maintenance band "
    "and depreciation band. Use a listing ID to read its body type and price, or pass a price. Every figure is "
    "an estimate with stated assumptions. Example: cost_of_ownership(listing_id=12, years=3, km_per_year=30000).",
    OwnershipInput, OwnershipOutput,
)
def cost_of_ownership(args: OwnershipInput, ctx: ToolContext):
    row = ctx.listing(args.listing_id) if args.listing_id is not None else None
    price = row["asking_price_aed"] if row is not None else args.price_aed
    if price is None:
        from cars.tools.base import ToolError
        raise ToolError("That listing does not state a price. Give a price in AED or choose a priced listing.")
    body = (row or {}).get("body_type") or "sedan"
    fuel = (row or {}).get("fuel") or "petrol"
    consumption = OWNERSHIP["fuel_consumption_l_per_100km"].get(body, 9.0)
    if fuel in {"electric"}:
        annual_fuel = 1_200
    elif fuel in {"hybrid"}:
        annual_fuel = round(args.km_per_year / 100 * consumption * OWNERSHIP["fuel_price_aed_per_litre"] * 0.55)
    else:
        annual_fuel = round(args.km_per_year / 100 * consumption * OWNERSHIP["fuel_price_aed_per_litre"])
    insurance_low = round(price * OWNERSHIP["insurance_pct_low"] / 100)
    insurance_high = round(price * OWNERSHIP["insurance_pct_high"] / 100)
    maintenance = OWNERSHIP["maintenance_aed_per_year"]
    depreciation = OWNERSHIP["depreciation_pct_per_year"]
    depreciation_low = round(price * min(60, depreciation["low"] * args.years) / 100)
    depreciation_high = round(price * min(75, depreciation["high"] * args.years) / 100)
    annual = {
        "fuel_aed": annual_fuel,
        "insurance_aed": [insurance_low, insurance_high],
        "registration_aed": OWNERSHIP["registration_aed_per_year"],
        "maintenance_aed": [maintenance["low"], maintenance["high"]],
        "depreciation_aed": [round(depreciation_low / args.years), round(depreciation_high / args.years)],
    }
    running_low = annual_fuel + insurance_low + OWNERSHIP["registration_aed_per_year"] + maintenance["low"]
    running_high = annual_fuel + insurance_high + OWNERSHIP["registration_aed_per_year"] + maintenance["high"]
    return {
        "estimate": True, "listing_id": args.listing_id, "years": args.years, "km_per_year": args.km_per_year,
        "annual": annual,
        "total": {"running_low_aed": running_low * args.years, "running_high_aed": running_high * args.years,
                  "with_depreciation_low_aed": (running_low * args.years) + depreciation_low,
                  "with_depreciation_high_aed": (running_high * args.years) + depreciation_high},
        "assumptions": {"fuel_price_aed_per_litre": OWNERSHIP["fuel_price_aed_per_litre"],
                        "fuel_consumption_l_per_100km": consumption, "body_type": body,
                        "insurance_pct_of_price": [OWNERSHIP["insurance_pct_low"], OWNERSHIP["insurance_pct_high"]],
                        "depreciation_pct_per_year": [depreciation["low"], depreciation["high"]]},
        "note": "Estimate only; actual costs depend on driving, insurance quotes, servicing and resale.",
    }


class CurrencyInput(BaseModel):
    amount: float = Field(gt=0, le=1_000_000_000)
    currency: Literal["USD", "EUR", "GBP", "SAR", "AED"]


class CurrencyOutput(BaseModel):
    amount: float
    currency: str
    aed: int
    rate: float
    as_of: str
    source: str
    note: str


@register(
    "convert_currency",
    "Convert a foreign amount to AED. USD uses the fixed 3.6725 peg; other currencies use a dated demo rate table. "
    "Use it whenever the buyer states a budget in another currency, then confirm the AED figure. Example: "
    "convert_currency(amount=20000, currency='USD').",
    CurrencyInput, CurrencyOutput,
)
def convert_currency(args: CurrencyInput, ctx: ToolContext):
    rate = CURRENCY_RATES[args.currency]
    aed = round(args.amount * rate["aed"])
    return {"amount": args.amount, "currency": args.currency, "aed": aed, "rate": rate["aed"],
            "as_of": rate["as_of"], "source": rate["source"],
            "note": f"Converted at {rate['aed']} AED per {args.currency} ({rate['as_of']})."}
