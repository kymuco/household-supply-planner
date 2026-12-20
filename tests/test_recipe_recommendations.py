"""Issue #28: grounded recipe suggestions, safe budget/cost and handoff semantics."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from examples.m11_local_web import build_demo_app
from household_supply.application.service import ApplicationMarketError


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


def test_requested_servings_recalculate_stock_and_budget(tmp_path):
    from decimal import Decimal
    app = build_demo_app(tmp_path)
    api = app.api
    _stock(api, "rice", "150", "g", 1)
    _stock(api, "milk", "500", "ml", 2)
    before = api.handle("GET", "/household/history").body

    def request(servings, budget):
        response = api.handle("POST", "/recipes/recommend", {
            "budget": {"amount": budget, "currency": "KGS"},
            "category": "завтрак", "servings": servings,
        })
        assert response.status == 200, response.body
        return response.body["recommendations"][0]

    baseline = _recommend(api, "0").body["recommendations"][0]
    assert request(2, "0") == baseline
    assert baseline["verdict"] == "on_hand"
    larger = request(4, "1000")
    assert larger["servings"] == "4"
    assert larger["verdict"] == "within_budget"
    ingredients = {row["item_id"]: row for row in larger["ingredients"]}
    assert Decimal(ingredients["rice"]["required"]["amount"]) == 240
    assert Decimal(ingredients["rice"]["missing"]["amount"]) == 90
    assert Decimal(ingredients["milk"]["required"]["amount"]) == 800
    assert Decimal(ingredients["milk"]["missing"]["amount"]) == 300
    assert Decimal(larger["estimated_purchase_cost"]["amount"]) > 0
    assert request(4, "0")["verdict"] == "not_feasible"
    assert request(1, "0")["verdict"] == "on_hand"
    assert request(20, "0")["servings"] == "20"
    assert api.handle("GET", "/household/history").body == before
    assert api.handle("GET", "/plans?limit=10").body["plans"] == []


def test_requested_servings_reject_invalid_values(tmp_path):
    api = build_demo_app(tmp_path).api
    for value in (None, True, False, 0, -1, 21, 2.0, 1.5, "2", [], {}):
        response = api.handle("POST", "/recipes/recommend", {
            "budget": {"amount": "100", "currency": "KGS"},
            "servings": value,
        })
        assert response.status == 422, (value, response.body)


def test_servings_recommend_quote_confirm_preserves_exact_plan(tmp_path):
    from decimal import Decimal
    from household_supply.application.persistence import PlanId

    api = build_demo_app(tmp_path).api
    _stock(api, "rice", "150", "g", 1)
    _stock(api, "milk", "500", "ml", 2)
    history = api.handle("GET", "/household/history").body
    budget = {"amount": "1000", "currency": "KGS"}
    payload = {"budget": budget, "servings": 4}
    recommendation = api.handle("POST", "/recipes/recommend", payload)
    assert recommendation.status == 200, recommendation.body
    candidate = recommendation.body["recommendations"][0]
    path = "/recipes/" + candidate["recipe_id"]
    default = api.handle("POST", path + "/quote", {"budget": budget})
    assert default.status == 200
    assert default.body["recipe"]["servings"] == "2"
    assert default.body["recipe"]["status"] == "covered"
    assert default.body["preview_id"] is None
    quote = api.handle("POST", path + "/quote", payload)
    assert quote.status == 200, quote.body
    assert quote.body["recipe"]["servings"] == candidate["servings"] == "4"
    assert quote.body["estimated_purchase_cost"] == candidate["estimated_purchase_cost"]
    assert quote.body["plan"]["status"] == "feasible"
    for entry in candidate["ingredients"]:
        actual = next(x for x in quote.body["recipe"]["ingredients"] if x["item_id"] == entry["item_id"])
        for key in ("required", "missing", "recorded_on_hand"):
            assert Decimal(actual[key]["amount"]) == Decimal(entry[key]["amount"])
            assert actual[key]["unit"] == entry[key]["unit"]
    token = quote.body["preview_id"]
    assert token
    assert api.handle("GET", "/plans?limit=10").body["plans"] == []
    assert api.handle("GET", "/household/history").body == history
    service = api.recipe_api.confirmation
    assert api.handle("POST", path + "/confirm", {"preview_id": token, "servings": 2}).status == 422
    confirmed = api.handle("POST", path + "/confirm", {"preview_id": token})
    assert confirmed.status == 201, confirmed.body
    record = service.plans.get(PlanId(token))
    basis = record.request.to_mapping()["decision_basis"]
    assert basis["servings"] == "4"
    assert {x["item_id"]: Decimal(x["quantity"]["amount"]) for x in basis["explicit_needs"]} == {
        "rice": Decimal(90), "milk": Decimal(300),
    }
    assert token not in service.pending
    retry = api.handle("POST", path + "/confirm", {"preview_id": token})
    assert retry.status == 201 and retry.body == confirmed.body
    assert len(api.handle("GET", "/plans?limit=10").body["plans"]) == 1
    assert api.handle("GET", "/household/history").body == history


def test_servings_quote_validation_and_stale_preview(tmp_path):
    api = build_demo_app(tmp_path).api
    _stock(api, "rice", "150", "g", 1)
    _stock(api, "milk", "500", "ml", 2)
    path = "/recipes/milk-rice"
    budget = {"amount": "1000", "currency": "KGS"}
    for value in (None, True, False, 0, 21, 2.0, "4", [], {}):
        bad = api.handle("POST", path + "/quote", {"budget": budget, "servings": value})
        assert bad.status == 422, (value, bad.body)
    quote = api.handle("POST", path + "/quote", {"budget": budget, "servings": 4})
    assert quote.status == 200 and quote.body["preview_id"]
    _stock(api, "milk", "600", "ml", 3)
    history = api.handle("GET", "/household/history").body
    assert api.handle("POST", path + "/confirm", {"preview_id": quote.body["preview_id"]}).status == 409
    assert api.handle("GET", "/plans?limit=10").body["plans"] == []
    assert api.handle("GET", "/household/history").body == history
