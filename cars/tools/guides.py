"""General buying-guide search over short curated Markdown articles."""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, Field

from cars.search import tokens
from cars.tools.base import register

KNOWLEDGE = Path(__file__).resolve().parent.parent.parent / "knowledge"


def articles():
    items = []
    for path in sorted(KNOWLEDGE.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        title = next((line.removeprefix("# ").strip() for line in text.splitlines() if line.startswith("# ")), path.stem)
        items.append({"slug": path.stem, "title": title, "text": text, "terms": tokens(title + " " + text)})
    return items


class GuideInput(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=2, ge=1, le=4)


class GuideArticle(BaseModel):
    title: str
    slug: str
    excerpt: str


class GuideOutput(BaseModel):
    guidance: bool = True
    articles: list[GuideArticle]
    note: str


@register(
    "search_buying_guide",
    "Search 10 short general-guidance articles about the UAE buying process, ownership transfer, insurance, GCC "
    "vs imported specs, financing, viewings, warranty vs service contract, documentation and negotiation. Use it "
    "for general car-buying questions; label the answer as general guidance, not a claim about a listing. Example: "
    "search_buying_guide(query='what does GCC spec mean').",
    GuideInput, GuideOutput,
)
def search_buying_guide(args: GuideInput, ctx):
    query = tokens(args.query)
    ranked = []
    for item in articles():
        score = len(query & item["terms"])
        ranked.append((score, -len(item["text"]), item))
    ranked.sort(reverse=True, key=lambda entry: (entry[0], entry[1]))
    chosen = [item for score, _, item in ranked if score][:args.limit] or [item for _, _, item in ranked[:args.limit]]
    output = []
    for item in chosen:
        body = re.sub(r"^# .+$", "", item["text"], flags=re.M).strip()
        output.append({"title": item["title"], "slug": item["slug"], "excerpt": body[:900]})
    return {"guidance": True, "articles": output,
            "note": "General guidance for the UAE market, not a statement about a specific listing."}
