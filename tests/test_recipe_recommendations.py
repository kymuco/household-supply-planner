"""Issue #28: grounded recipe suggestions, safe budget/cost and handoff semantics."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

from examples.m11_local_web import build_demo_app
from household_supply.application.service import ApplicationMarketError
from household_supply.application.recipe_catalog import CuratedRecipe
from household_supply.application.recipe_recommendations import recommend_recipes
from household_supply.domain import Money, PlanStatus, Quantity, Recipe, RecipeIngredient


def _stock(api, item, amount, unit, number):
    response = api.handle("POST", "/household/stocktakes", {
        "event_id": f"recommend-stock-{number}",
        "item_id": item,
        "quantity": {"amount": amount, "unit": unit},
        "reason": "checked at home",
    })
    assert response.status == 201, response.body


def _recommend(api, amount="120", category="завтрак", limit=6):
    return api.handle("POST", "/recipes/recommend", {
        "budget": {"amount": amount, "currency": "KGS"},
        "category": category, "limit": limit,
    })


def test_unknown_stock_is_not_assumed_zero_or_quoted(tmp_path):
    app = build_demo_app(tmp_path)
    before = app.api.handle("GET", "/household/history").body
    response = _recommend(app.api)
    assert response.status == 200, response.body
    result = response.body
    assert result["estimate_only"] is True
    assert result["inventory_updated"] is False
    assert result["plan_saved"] is False
    assert result["checkout_confirmed"] is False
    assert result["available_count"] == 1
    assert result["returned_count"] == 1
    assert result["categories"] == ["завтрак"]
    candidate = result["recommendations"][0]
    assert candidate["recipe_id"] == "milk-rice"
    assert candidate["verdict"] == "inventory_unverified"
    assert candidate["unverified_count"] == 2
    assert candidate["estimated_purchase_cost"] is None
    assert app.api.handle("GET", "/household/history").body == before
    assert app.api.handle("GET", "/plans?limit=10").body["plans"] == []
    assert app.api.recipe_api.confirmation.pending == {}


def test_recommendations_cover_zero_cost_budgeted_and_unavailable_cases(tmp_path):
    app = build_demo_app(tmp_path)
    api = app.api
    _stock(api, "rice", "1", "kg", 1)
    _stock(api, "milk", "100", "ml", 2)
    before = api.handle("GET", "/household/history").body
    affordable = _recommend(api, "120")
    assert affordable.status == 200, affordable.body
    candidate = affordable.body["recommendations"][0]
    assert candidate["verdict"] == "within_budget"
    assert candidate["estimated_purchase_cost"] == {"amount": "120", "currency": "KGS"}
    assert candidate["missing_count"] == 1
    assert {x["item_id"] for x in candidate["ingredients"] if x["status"] == "short"} == {"milk"}
    assert api.handle("GET", "/household/history").body == before
    assert api.handle("GET", "/plans?limit=10").body["plans"] == []
    assert api.recipe_api.confirmation.pending == {}

    insufficient = _recommend(api, "100")
    assert insufficient.status == 200, insufficient.body
    candidate = insufficient.body["recommendations"][0]
    assert candidate["verdict"] == "not_feasible"
    assert candidate["estimated_purchase_cost"] is None

    _stock(api, "milk", "1", "l", 3)
    covered = _recommend(api, "0")
    assert covered.status == 200, covered.body
    candidate = covered.body["recommendations"][0]
    assert candidate["verdict"] == "on_hand"
    assert candidate["estimated_purchase_cost"] == {"amount": "0", "currency": "KGS"}


def test_recommendation_only_filters_exact_category_and_limits_bound(tmp_path):
    app = build_demo_app(tmp_path)
    api = app.api
    assert _recommend(api, category="all", limit=1).status == 200
    assert _recommend(api, category="обед").status == 422
    assert api.handle("GET", "/recipes/recommend").status == 405
    assert api.handle("POST", "/recipes/recommend?bad=1", {}).status == 400
    for payload in (
        None, {}, {"budget": {"amount": "-1", "currency": "KGS"}},
        {"budget": {"amount": "100", "currency": "KGS"}, "limit": True},
        {"budget": {"amount": "100", "currency": "KGS"}, "limit": 7},
        {"budget": {"amount": "100", "currency": "KGS"}, "category": "unsupported"},
        {"budget": {"amount": "100", "currency": "KGS"}, "extra": "fake_cost"},
    ):
        bad = api.handle("POST", "/recipes/recommend", payload)
        assert bad.status == 422, (payload, bad.body)


def test_failed_market_quote_is_unknown_price_not_false_affordable(tmp_path):
    app = build_demo_app(tmp_path)
    _stock(app.api, "rice", "1", "kg", 1)
    _stock(app.api, "milk", "100", "ml", 2)

    class Unavailable:
        catalog = app.api.catalog

        def plan(self, request):
            raise ApplicationMarketError("seller did not return verified offers")

    api = replace(
        app.api,
        recipe_api=replace(app.api.recipe_api, planner=Unavailable()),
    )
    response = _recommend(api)
    assert response.status == 200, response.body
    candidate = response.body["recommendations"][0]
    assert candidate["verdict"] == "market_unavailable"
    assert candidate["estimated_purchase_cost"] is None
    assert api.handle("GET", "/plans?limit=10").body["plans"] == []


def test_household_mutation_during_quote_fails_closed(tmp_path):
    app = build_demo_app(tmp_path)
    _stock(app.api, "rice", "1", "kg", 1)
    _stock(app.api, "milk", "100", "ml", 2)
    original = app.api.recipe_api.planner

    class Changing:
        catalog = app.api.catalog

        def plan(self, request):
            _stock(app.api, "milk", "200", "ml", 3)
            return original.plan(request)

    api = replace(
        app.api,
        recipe_api=replace(app.api.recipe_api, planner=Changing()),
    )
    response = _recommend(api)
    assert response.status == 409, response.body
    assert response.body["error"] == "stale_recipe_recommendation"
    assert api.handle("GET", "/plans?limit=10").body["plans"] == []


def test_multiple_categories_and_bounded_live_quote_attempts():
    """Full Globus catalog fixture proves 6 is a hard cap on market calls."""
    from datetime import timedelta
    from household_supply.domain import Money, Quantity
    from household_supply.household import (
        HouseholdEventId, InventoryCorrection, HouseholdLearningService,
        InMemoryHouseholdEventRepository,
    )
    from household_supply.market.catalogs.globus_demo_staples import (
        build_globus_demo_staples_catalog,
    )
    from household_supply.web.recipe_api import RecipeWebApi
    from household_supply.application.recipe_catalog import available_recipe_pack

    catalog, _ = build_globus_demo_staples_catalog()
    pack = available_recipe_pack(catalog)
    assert len(pack) >= 9
    assert len({entry.category for entry in pack}) >= 3
    clock = datetime(2026, 10, 11, 12, tzinfo=timezone.utc)
    household = HouseholdLearningService(InMemoryHouseholdEventRepository())
    unique_items = {}
    for sku in catalog.skus:
        unique_items.setdefault(sku.item.id, sku)
    for index, sku in enumerate(unique_items.values()):
        household.record(InventoryCorrection(
            event_id=HouseholdEventId(f"recommend-fixture-{index}"),
            item=sku.item,
            quantity_on_hand=Quantity("0", sku.package_quantity.unit),
            occurred_at=clock,
            recorded_at=clock,
            reason="test fixture: measured empty",
        ))

    class BoundedMarket:
        def __init__(self):
            self.catalog = catalog
            self.calls = 0

        def plan(self, request):
            self.calls += 1
            raise ApplicationMarketError("controlled test market unavailable")

    market = BoundedMarket()
    api = RecipeWebApi(
        household=household, planner=market,
        clock=lambda: clock + timedelta(minutes=1),
    )
    all_rows = api.handle("POST", "/recipes/recommend", {
        "budget": {"amount": "1000", "currency": "KGS"},
        "category": "all", "limit": 6,
    })
    assert all_rows.status == 200, all_rows.body
    assert all_rows.body["available_count"] >= 9
    assert all_rows.body["returned_count"] == 6
    assert market.calls <= 6
    assert all(row["estimated_purchase_cost"] is None for row in all_rows.body["recommendations"])
    assert all(row["verdict"] == "market_unavailable" for row in all_rows.body["recommendations"])
    assert len(household.history().events) == len(unique_items)

    selected = next(category for category in all_rows.body["categories"] if category != "завтрак")
    by_category = api.handle("POST", "/recipes/recommend", {
        "budget": {"amount": "1000", "currency": "KGS"},
        "category": selected, "limit": 2,
    })
    assert by_category.status == 200, by_category.body
    assert by_category.body["returned_count"] <= 2
    assert all(row["category"] == selected for row in by_category.body["recommendations"])
    assert market.calls <= 8


def _synthetic_candidate(item, recipe_id, name, amount, unit):
    """Exact single-ingredient recipe for deterministic shortlist experiments."""
    return CuratedRecipe(
        Recipe(
            recipe_id, name, 2,
            (RecipeIngredient(item, Quantity(amount, unit)),),
        ),
        "завтрак", "fixture", ("Приготовить.",),
    )


class _SequenceMarket:
    """Offline planner stub: the Nth quote alone can be feasible."""

    def __init__(self, catalog, *, feasible_at=None):
        self.catalog = catalog
        self.feasible_at = feasible_at
        self.calls = []

    def plan(self, request):
        self.calls.append(request)
        if len(self.calls) == self.feasible_at:
            return SimpleNamespace(plan=SimpleNamespace(
                status=PlanStatus.FEASIBLE,
                total_cost=Money("80", "KGS"),
            ))
        return SimpleNamespace(plan=SimpleNamespace(status=PlanStatus.INFEASIBLE))


def _rank_fixture(app, recipes, market, *, limit):
    return recommend_recipes(
        recipes=recipes,
        household=app.api.recipe_api.household,
        planner=market,
        budget=Money("100", "KGS"),
        category="all",
        limit=limit,
        clock=app.api.recipe_api.clock,
    )


def test_covered_display_slot_does_not_hide_sixth_affordable_quote(tmp_path):
    app = build_demo_app(tmp_path)
    _stock(app.api, "rice", "0", "kg", 1)
    _stock(app.api, "milk", "1", "l", 2)
    items = {sku.item.id: sku.item for sku in app.api.catalog.skus}
    covered = _synthetic_candidate(items["milk"], "covered", "Covered", "100", "ml")
    shorts = tuple(
        _synthetic_candidate(items["rice"], f"short-{i}", f"Short {i:02d}", "100", "g")
        for i in range(6)
    )
    before = app.api.handle("GET", "/household/history").body
    market = _SequenceMarket(app.api.catalog, feasible_at=6)
    result = _rank_fixture(app, (covered, *shorts), market, limit=6)

    assert result.available_count == 7
    assert len(result.recommendations) == 6
    assert [row["recipe_id"] for row in result.recommendations[:2]] == [
        "covered", "short-5",
    ]
    assert [row["verdict"] for row in result.recommendations[:2]] == [
        "on_hand", "within_budget",
    ]
    assert result.recommendations[1]["estimated_purchase_cost"] == {
        "amount": "80", "currency": "KGS",
    }
    assert sum(row["verdict"] == "not_feasible" for row in result.recommendations) == 4
    assert len(market.calls) == 6
    assert all(request.budget == Money("100", "KGS") for request in market.calls)
    assert all(
        tuple(demand.item_id for demand in request.demands) == ("rice",)
        for request in market.calls
    )
    assert app.api.handle("GET", "/household/history").body == before
    assert app.api.handle("GET", "/plans?limit=10").body["plans"] == []
    assert app.api.recipe_api.confirmation.pending == {}

    # A fully covered result must not trigger market acquisition at all.
    unused = _SequenceMarket(app.api.catalog, feasible_at=1)
    one = _rank_fixture(app, (covered, *shorts), unused, limit=1)
    assert one.recommendations[0]["recipe_id"] == "covered"
    assert unused.calls == []


def test_small_display_limit_checks_past_failed_candidate(tmp_path):
    app = build_demo_app(tmp_path)
    _stock(app.api, "rice", "0", "kg", 1)
    rice = next(sku.item for sku in app.api.catalog.skus if sku.item.id == "rice")
    recipes = tuple(
        _synthetic_candidate(rice, f"short-{i}", f"Short {i:02d}", "100", "g")
        for i in range(3)
    )
    market = _SequenceMarket(app.api.catalog, feasible_at=2)
    result = _rank_fixture(app, recipes, market, limit=1)

    assert result.available_count == 3
    assert len(result.recommendations) == 1
    assert result.recommendations[0]["recipe_id"] == "short-1"
    assert result.recommendations[0]["verdict"] == "within_budget"
    assert len(market.calls) == 2


def test_failed_shortlist_stops_at_six_quotes_and_is_repeatable(tmp_path):
    app = build_demo_app(tmp_path)
    _stock(app.api, "rice", "0", "kg", 1)
    rice = next(sku.item for sku in app.api.catalog.skus if sku.item.id == "rice")
    recipes = tuple(
        _synthetic_candidate(rice, f"short-{i}", f"Short {i:02d}", "100", "g")
        for i in range(8)
    )
    before = app.api.handle("GET", "/household/history").body
    first_market = _SequenceMarket(app.api.catalog)
    second_market = _SequenceMarket(app.api.catalog)
    first = _rank_fixture(app, recipes, first_market, limit=1)
    second = _rank_fixture(app, tuple(reversed(recipes)), second_market, limit=1)

    assert first.available_count == second.available_count == 8
    assert first.recommendations == second.recommendations
    assert first.recommendations[0]["recipe_id"] == "short-0"
    assert first.recommendations[0]["verdict"] == "not_feasible"
    assert len(first_market.calls) == len(second_market.calls) == 6
    assert app.api.handle("GET", "/household/history").body == before
    assert app.api.handle("GET", "/plans?limit=10").body["plans"] == []
