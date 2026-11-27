"""Typed tool registry used by both model providers."""

from cars.tools.actions import (AvailabilityInput, BookInput, ChangeViewingInput, ContactInput, GetProfileInput,
                                GetShortlistInput, ListViewingsInput, UpdateProfileInput, UpdateShortlistInput,
                                AlertInput)
from cars.tools.base import REGISTRY, Tool, ToolContext, ToolError, claude_tools, execute, gemini_tools
from cars.tools.catalog import (CompareInput, DetailInput, ListingFilters, PresentInput, PricePositionInput,
                                SearchListingsInput, SimilarInput, StatsInput)
from cars.tools.guides import GuideInput
from cars.tools.money import CurrencyInput, FinanceInput, OwnershipInput

TOOLS = list(REGISTRY.values())
TOOL_NAMES = sorted(REGISTRY)

__all__ = ["REGISTRY", "TOOLS", "TOOL_NAMES", "Tool", "ToolContext", "ToolError", "claude_tools", "gemini_tools",
           "execute", "ListingFilters", "SearchListingsInput", "DetailInput", "CompareInput", "StatsInput",
           "SimilarInput", "PricePositionInput", "PresentInput", "FinanceInput", "OwnershipInput", "CurrencyInput",
           "GuideInput", "GetProfileInput", "UpdateProfileInput", "GetShortlistInput", "UpdateShortlistInput",
           "AvailabilityInput", "BookInput", "ListViewingsInput", "ChangeViewingInput", "ContactInput", "AlertInput"]
