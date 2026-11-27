"""Small helpers shared by the keyless demo path and the UI."""

import re

from cars.inventory import public_text


SELLER_FOOTER = re.compile(
    r"\b(?:for more details|contact (?:us|for)|call (?:us|to view)|whats\s*app|bank auto finance|service we provide)\b", re.I,
)


def seller_notes(row):
    return public_text(SELLER_FOOTER.split(row["description"], maxsplit=1)[0]).strip()[:1600]


def identity(row):
    return f'{row["year"]} {row["make"].title()} {row["model"].title()}'
