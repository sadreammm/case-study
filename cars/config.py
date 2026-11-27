"""Single source of truth for money and ownership assumptions.

These are demo defaults for the sample inventory, not financial advice.
Maintainers changing the finance defaults should check the current UAE
Central Bank rules for car loans (currently a maximum loan-to-value of 80%
for new cars and 75% for used cars, with a maximum term of 60 months) before
adjusting ``FINANCE_DEFAULTS``.
"""

FINANCE_DEFAULTS = {
    "down_payment_pct": 20.0,
    "annual_rate_pct": 4.9,
    "months": 60,
    "min_down_payment_pct": 20.0,
    "max_months": 60,
}

OWNERSHIP = {
    "default_years": 3,
    "default_km_per_year": 20_000,
    "fuel_price_aed_per_litre": 3.0,
    # Litres per 100 km by body type; a conservative demo band.
    "fuel_consumption_l_per_100km": {"suv": 12.0, "sedan": 8.5, "hatchback": 7.0, "convertible": 11.0},
    "insurance_pct_low": 1.2,
    "insurance_pct_high": 2.5,
    "registration_aed_per_year": 420,
    "maintenance_aed_per_year": {"low": 1_500, "high": 4_500},
    "depreciation_pct_per_year": {"low": 8.0, "high": 15.0},
    "labelled": "estimate",
}

# USD is pegged; other rates are illustrative dated demo values.
CURRENCY_RATES = {
    "USD": {"aed": 3.6725, "as_of": "2026-11-01", "source": "UAE dirham peg"},
    "EUR": {"aed": 3.97, "as_of": "2026-11-01", "source": "demo dated rate"},
    "GBP": {"aed": 4.63, "as_of": "2026-11-01", "source": "demo dated rate"},
    "SAR": {"aed": 0.9793, "as_of": "2026-11-01", "source": "demo dated rate"},
    "AED": {"aed": 1.0, "as_of": "2026-11-01", "source": "base currency"},
}
