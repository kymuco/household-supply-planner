"""Bounded, read-only recipe recommendations using exact household and market facts.

Unlike the per-recipe confirmation lifecycle, discovery never allocates a
preview token, persists a plan, or authorizes a household purchase.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable

from household_supply.application.recipe_assessment import (
    RecipeAssessment, assess_recipe, recipe_missing_request,
)
from household_supply.application.recipe_catalog import CuratedRecipe
from household_supply.application.scoped_service import DemandScopedPlanApplicationService
from household_supply.application.service import ApplicationMarketError, ApplicationPlanner
from household_supply.domain import Money
from household_supply.household import HouseholdLearningService
from household_supply.market.providers.globus_catalog import GlobusCatalogProviderFactory


MAX_RECOMMENDATION_QUOTES = 6


class RecipeRecommendationConflict(RuntimeError):
    """Household observations changed while recommendation prices were acquired."""


@dataclass(frozen=True, slots=True)
class RecipeRecommendations:
    recommendations: tuple[dict, ...]
    category: str
    categories: tuple[str, ...]
    budget: Money
    available_count: int


def recommend_recipes(
    *,
    recipes: tuple[CuratedRecipe, ...],
    household: HouseholdLearningService,
    planner: ApplicationPlanner,
    budget: Money,
    category: str,
    limit: int,
    clock: Callable[[], datetime],
) -> RecipeRecommendations:
    """Rank at most six matching recipes with bounded current market quotes.

    A recipe with unverified pantry ingredients is never quoted. A failed
    market acquisition cannot become an invented zero cost or a feasible
    purchase. The household history is checked after every external quote
    so stale stock cannot be marketed as current.
    """
    if not 1 <= limit <= MAX_RECOMMENDATION_QUOTES:
        raise ValueError("recommendation limit must be 1-6")
    if budget.amount < 0:
        raise ValueError("recommendation budget cannot be negative")
    categories = tuple(sorted({entry.category for entry in recipes}))
    if category != "all" and category not in categories:
        raise ValueError("unknown recipe category")
    subset = [entry for entry in recipes if category == "all" or entry.category == category]
    at = clock()
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("recommendation clock must be timezone-aware")
    history = household.history()
    state = household.state(as_of=at)
    if household.history() != history:
        raise RecipeRecommendationConflict("household changed during recipe assessment")

    inspected = [assess_recipe(entry, household=state) for entry in subset]
    # Decide which items to quote *before* contacting the market. This protects
    # the live provider from an unbounded scan of the entire recipe catalog.
    priority = {"covered": 0, "short": 1, "unverified": 2}
    inspected.sort(
        key=lambda a: (
            priority[a.status],
            a.missing_count,
            a.recipe.recipe.name,
            a.recipe.recipe.id,
        )
    )
    shortlisted = inspected[:limit]
    quote_planner = planner
    quote_reuse_age: timedelta | None = None
    if (
        any(assessment.status == "short" for assessment in shortlisted)
        and isinstance(planner, DemandScopedPlanApplicationService)
        and isinstance(planner.provider_factory, GlobusCatalogProviderFactory)
    ):
        # Only the supported demand-scoped Globus path opts in. The factory
        # and cache are private to this invocation; other planner calls,
        # recommendation requests and recipe confirmation remain fresh.
        quote_reuse_age = timedelta(seconds=30)
        if planner.market_policy.max_observation_age is not None:
            quote_reuse_age = min(
                quote_reuse_age, planner.market_policy.max_observation_age,
            )
        quote_planner = replace(
            planner,
            provider_factory=planner.provider_factory.for_recommendation_request(
                max_observation_age=planner.market_policy.max_observation_age,
            ),
        )
    output: list[dict] = []
    for assessment in shortlisted:
        recipe = assessment.recipe
        status = assessment.status
        estimated: dict | None = None
        if status == "covered":
            verdict = "on_hand"
            estimated = {"amount": "0", "currency": budget.currency}
        elif status == "unverified":
            verdict = "inventory_unverified"
        else:
            request = recipe_missing_request(assessment, budget=budget)
            assert request is not None
            try:
                result = quote_planner.plan(request)
                if quote_reuse_age is not None:
                    captured_at = result.market_compilation.snapshot.captured_at
                    if any(
                        captured_at - observation.observed_at > quote_reuse_age
                        for batch in result.market_compilation.batches
                        for observation in batch.observations
                    ):
                        # A cache hit can age after provider assembly but before
                        # the application captures its snapshot. The default
                        # compiler has no maximum-age policy. Retry this exact
                        # recipe once through the original uncached planner,
                        # rather than rank a quote based on expired evidence.
                        result = planner.plan(request)
            except ApplicationMarketError:
                verdict = "market_unavailable"
            else:
                if result.plan.status.value == "feasible":
                    cost = result.plan.total_cost
                    if cost.currency != budget.currency or cost.amount > budget.amount:
                        raise ValueError("planner returned price outside hard budget")
                    verdict = "within_budget"
                    estimated = {
                        "amount": format(cost.amount.normalize(), "f"),
                        "currency": cost.currency,
                    }
                else:
                    # No claim that this is *solely* a budget issue. Offers
                    # could be missing, unavailable or incompatible.
                    verdict = "not_feasible"
        if household.history() != history:
            raise RecipeRecommendationConflict("household changed during market quote")
        output.append({
            "recipe_id": recipe.recipe.id,
            "name": recipe.recipe.name,
            "category": recipe.category,
            "cuisine": recipe.cuisine,
            "servings": str(recipe.recipe.servings),
            "pantry_status": status,
            "verdict": verdict,
            "missing_count": assessment.missing_count,
            "unverified_count": sum(
                ingredient.status == "unverified" for ingredient in assessment.ingredients
            ),
            "estimated_purchase_cost": estimated,
            "ingredients": [
                {
                    "item_id": ingredient.item_id,
                    "required": {
                        "amount": str(ingredient.required.amount),
                        "unit": ingredient.required.unit,
                    },
                    "recorded_on_hand": (
                        None if ingredient.recorded_on_hand is None
                        else {
                            "amount": str(ingredient.recorded_on_hand.amount),
                            "unit": ingredient.recorded_on_hand.unit,
                        }
                    ),
                    "missing": (
                        None if ingredient.missing is None
                        else {
                            "amount": str(ingredient.missing.amount),
                            "unit": ingredient.missing.unit,
                        }
                    ),
                    "status": ingredient.status,
                }
                for ingredient in assessment.ingredients
            ],
            "checkout_confirmed": False,
            "plan_saved": False,
        })
    rank = {
        "on_hand": 0,
        "within_budget": 1,
        "not_feasible": 2,
        "market_unavailable": 3,
        "inventory_unverified": 4,
    }
    output.sort(
        key=lambda item: (
            rank[item["verdict"]],
            item["missing_count"],
            item["unverified_count"],
            Decimal(item["estimated_purchase_cost"]["amount"]) if item["estimated_purchase_cost"] else Decimal(0),
            item["name"],
            item["recipe_id"],
        )
    )
    return RecipeRecommendations(
        tuple(output), category, categories, budget, len(subset),
    )
