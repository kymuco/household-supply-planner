"""Offline regression contracts for one-request Globus recommendation evidence reuse."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

import pytest

from household_supply.application.models import ApplicationPlanRequest, RequestedItem
from household_supply.application.recipe_catalog import CuratedRecipe
from household_supply.application.recipe_recommendations import recommend_recipes
from household_supply.application.scoped_service import DemandScopedPlanApplicationService
from household_supply.application.service import ApplicationMarketError
from household_supply.domain import (
    CatalogBinding, CatalogSnapshot, ExternalListingKey, Item, Money,
    Quantity, Recipe, RecipeIngredient, SKU,
)
from household_supply.household import (
    HouseholdEventId, HouseholdLearningService, InMemoryHouseholdEventRepository,
    InventoryCorrection,
)
from household_supply.market import MarketCompilationPolicy
from household_supply.market.providers import (
    GlobusCatalogProviderFactory, GlobusOnlineListing, HttpTextResponse,
)


NOW = datetime(2026, 10, 11, 12, tzinfo=timezone.utc)
MILK_URL = "https://globus-online.kg/ru-kg/good/aaaaaaaaaaaaaaaa"
OIL_URL = "https://globus-online.kg/ru-kg/good/bbbbbbbbbbbbbbbb"


def _page(name: str, price: str) -> str:
    return (
        "<html><body><header>Это демо-каталог</header>"
        f"<h1>{name}</h1><div>{price} сом</div>"
        "<button>В корзину</button></body></html>"
    )


def _response(url: str, name: str, price: str) -> HttpTextResponse:
    return HttpTextResponse(200, url, _page(name, price))


@dataclass
class MutableClock:
    value: datetime = NOW

    def __call__(self) -> datetime:
        return self.value


class CountingTransport:
    def __init__(self):
        self.pages = {
            MILK_URL: [_response(MILK_URL, "Milk", "120")],
            OIL_URL: [_response(OIL_URL, "Oil", "190")],
        }
        self.calls: list[str] = []
        self.on_get = None

    def get(self, url: str, *, timeout_seconds: float) -> HttpTextResponse:
        self.calls.append(url)
        assert timeout_seconds == 10.0
        if self.on_get is not None:
            self.on_get(url)
        versions = self.pages[url]
        return versions.pop(0) if len(versions) > 1 else versions[0]


def _fixture():
    milk, oil = Item("milk", "Milk"), Item("oil", "Oil")
    milk_sku = SKU("milk-1l", milk, "Milk 1L", Quantity(1, "l"))
    oil_sku = SKU("oil-1l", oil, "Oil 1L", Quantity(1, "l"))
    listings = (GlobusOnlineListing(MILK_URL), GlobusOnlineListing(OIL_URL))
    catalog = CatalogSnapshot(
        (milk_sku, oil_sku),
        tuple(
            CatalogBinding(
                ExternalListingKey(
                    "globus-online-demo", listing.seller_id, listing.external_product_id,
                ),
                sku.id,
                listing.url,
            )
            for sku, listing in zip((milk_sku, oil_sku), listings, strict=True)
        ),
    )
    clock = MutableClock()
    transport = CountingTransport()
    factory = GlobusCatalogProviderFactory(
        catalog, listings, transport=transport, clock=clock,
    )
    planner = DemandScopedPlanApplicationService(catalog, factory, clock=clock)
    household = HouseholdLearningService(InMemoryHouseholdEventRepository())
    for index, item in enumerate((milk, oil)):
        household.record(InventoryCorrection(
            event_id=HouseholdEventId(f"empty-{index}"),
            item=item,
            quantity_on_hand=Quantity(0, "l"),
            occurred_at=NOW,
            recorded_at=NOW,
            reason="measured empty",
        ))
    return {"milk": milk, "oil": oil}, household, planner, factory, transport, clock


def _recipe(recipe_id: str, *items: Item) -> CuratedRecipe:
    return CuratedRecipe(
        Recipe(
            recipe_id, recipe_id, 1,
            tuple(RecipeIngredient(item, Quantity(1, "l")) for item in items),
        ),
        "test", "fixture", ("Prepare.",),
    )


def _request(*item_ids: str) -> ApplicationPlanRequest:
    return ApplicationPlanRequest(
        tuple(RequestedItem(item_id, Quantity(1, "l")) for item_id in item_ids),
        Money(1000, "KGS"),
    )


def _recommend(recipes, household, planner, clock):
    return recommend_recipes(
        recipes=recipes, household=household, planner=planner,
        budget=Money(1000, "KGS"), category="all", limit=6, clock=clock,
    )


def test_six_overlapping_recipes_reuse_two_pages_with_identical_payload_and_no_leak():
    items, household, planner, _, transport, clock = _fixture()
    recipes = tuple(_recipe(f"r-{i}", items["milk"], items["oil"]) for i in range(6))
    before = household.history()

    candidate = _recommend(recipes, household, planner, clock)
    assert transport.calls == [MILK_URL, OIL_URL]
    assert len(candidate.recommendations) == 6
    assert all(row["verdict"] == "within_budget" for row in candidate.recommendations)
    assert all(
        row["estimated_purchase_cost"] == {"amount": "310", "currency": "KGS"}
        for row in candidate.recommendations
    )

    class UncachedPlanner:
        catalog = planner.catalog

        def plan(self, request):
            return planner.plan(request)

    baseline = _recommend(recipes, household, UncachedPlanner(), clock)
    assert candidate == baseline
    assert transport.calls[2:] == [MILK_URL, OIL_URL] * 6
    assert household.history() == before

    # Cache is not stored on the planner or factory across HTTP requests.
    assert _recommend(recipes, household, planner, clock) == candidate
    assert transport.calls[-2:] == [MILK_URL, OIL_URL]
    assert len(transport.calls) == 16
    planner.plan(_request("milk"))
    assert transport.calls[-1] == MILK_URL
    assert len(transport.calls) == 17


def test_each_recipe_compiles_only_its_exact_demand_and_keeps_original_evidence():
    _, _, planner, factory, transport, clock = _fixture()
    scoped = replace(
        planner,
        provider_factory=factory.for_recommendation_request(max_observation_age=None),
    )
    first = scoped.plan(_request("milk"))
    second = scoped.plan(_request("milk", "oil"))
    first_observation = first.market_compilation.batches[0].observations[0]
    second_observations = second.market_compilation.batches[0].observations

    assert [obs.external_product_id for obs in first.market_compilation.batches[0].observations] == [
        GlobusOnlineListing(MILK_URL).external_product_id,
    ]
    assert {obs.external_product_id for obs in second_observations} == {
        GlobusOnlineListing(MILK_URL).external_product_id,
        GlobusOnlineListing(OIL_URL).external_product_id,
    }
    reused = next(obs for obs in second_observations if obs.external_product_id == first_observation.external_product_id)
    assert reused == first_observation
    assert reused.id == first_observation.id
    assert reused.observed_at == NOW
    assert reused.source_ref == MILK_URL
    assert second.market_compilation.snapshot.captured_at == clock.value
    assert {offer.sku.item.id for offer in first.market_compilation.snapshot.offers} == {"milk"}
    assert {offer.sku.item.id for offer in second.market_compilation.snapshot.offers} == {"milk", "oil"}
    assert transport.calls == [MILK_URL, OIL_URL]


def test_request_reuse_expires_after_thirty_seconds_without_policy():
    _, _, planner, factory, transport, clock = _fixture()
    scoped = replace(
        planner,
        provider_factory=factory.for_recommendation_request(max_observation_age=None),
    )
    first = scoped.plan(_request("milk"))
    clock.value = NOW + timedelta(seconds=31)
    transport.pages[MILK_URL] = [_response(MILK_URL, "Milk", "90")]
    second = scoped.plan(_request("milk"))

    old = first.market_compilation.batches[0].observations[0]
    fresh = second.market_compilation.batches[0].observations[0]
    assert transport.calls == [MILK_URL, MILK_URL]
    assert old.observed_at == NOW
    assert fresh.observed_at == clock.value
    assert fresh.id != old.id
    assert old.price == Money(120, "KGS")
    assert fresh.price == Money(90, "KGS")


def test_stricter_market_freshness_policy_forces_refetch():
    _, _, planner, factory, transport, clock = _fixture()
    age = timedelta(seconds=5)
    scoped = replace(
        planner,
        market_policy=MarketCompilationPolicy(max_observation_age=age),
        provider_factory=factory.for_recommendation_request(max_observation_age=age),
    )
    scoped.plan(_request("milk"))
    clock.value = NOW + timedelta(seconds=6)
    fresh = scoped.plan(_request("milk"))

    assert transport.calls == [MILK_URL, MILK_URL]
    assert fresh.market_compilation.batches[0].observations[0].observed_at == clock.value
    assert {offer.sku.item.id for offer in fresh.market_compilation.snapshot.offers} == {"milk"}


def test_failed_multi_listing_acquisition_does_not_cache_partial_success():
    _, _, planner, factory, transport, _ = _fixture()
    transport.pages[OIL_URL] = [
        HttpTextResponse(503, OIL_URL, "temporarily unavailable"),
        _response(OIL_URL, "Oil", "190"),
    ]
    scoped = replace(
        planner,
        provider_factory=factory.for_recommendation_request(max_observation_age=None),
    )
    with pytest.raises(ApplicationMarketError):
        scoped.plan(_request("milk", "oil"))
    assert transport.calls == [MILK_URL, OIL_URL]

    # Even the first successful listing was not cached from the failed batch.
    assert scoped.plan(_request("milk")).plan.status.value == "feasible"
    assert transport.calls == [MILK_URL, OIL_URL, MILK_URL]
    assert scoped.plan(_request("milk", "oil")).plan.status.value == "feasible"
    assert transport.calls == [MILK_URL, OIL_URL, MILK_URL, OIL_URL]


def test_parse_failure_is_not_cached_or_converted_to_affordable():
    _, _, planner, factory, transport, _ = _fixture()
    transport.pages[MILK_URL] = [
        HttpTextResponse(200, MILK_URL, "<html><body>invalid</body></html>"),
        _response(MILK_URL, "Milk", "120"),
    ]
    scoped = replace(
        planner,
        provider_factory=factory.for_recommendation_request(max_observation_age=None),
    )
    with pytest.raises(ApplicationMarketError):
        scoped.plan(_request("milk"))
    assert scoped.plan(_request("milk")).plan.status.value == "feasible"
    assert transport.calls == [MILK_URL, MILK_URL]


def test_unverified_or_fully_covered_recipe_does_not_acquire_market():
    items, household, planner, _, transport, clock = _fixture()
    recipe = (_recipe("only-milk", items["milk"]),)
    unknown = HouseholdLearningService(InMemoryHouseholdEventRepository())
    result = _recommend(recipe, unknown, planner, clock)
    assert result.recommendations[0]["verdict"] == "inventory_unverified"

    covered_household = HouseholdLearningService(InMemoryHouseholdEventRepository())
    covered_household.record(InventoryCorrection(
        event_id=HouseholdEventId("covered-milk"),
        item=items["milk"],
        quantity_on_hand=Quantity(2, "l"),
        occurred_at=NOW,
        recorded_at=NOW,
        reason="measured covered",
    ))
    covered = _recommend(recipe, covered_household, planner, clock)
    assert covered.recommendations[0]["verdict"] == "on_hand"
    assert transport.calls == []


def test_cache_hit_expiring_during_second_listing_is_refetched_before_batch_assembly():
    _, _, planner, factory, transport, clock = _fixture()
    scoped = replace(
        planner,
        provider_factory=factory.for_recommendation_request(max_observation_age=None),
    )
    first = scoped.plan(_request("milk"))
    first_observation = first.market_compilation.batches[0].observations[0]
    assert first_observation.observed_at == NOW

    clock.value = NOW + timedelta(seconds=29)
    transport.pages[MILK_URL] = [_response(MILK_URL, "Milk", "90")]

    def delay_second_product(url):
        if url == OIL_URL:
            clock.value += timedelta(seconds=5)

    transport.on_get = delay_second_product
    second = scoped.plan(_request("milk", "oil"))
    observations = {
        obs.external_product_id: obs
        for obs in second.market_compilation.batches[0].observations
    }
    refreshed_milk = observations[GlobusOnlineListing(MILK_URL).external_product_id]
    assert transport.calls == [MILK_URL, OIL_URL, MILK_URL]
    assert first_observation.price == Money(120, "KGS")
    assert refreshed_milk.price == Money(90, "KGS")
    assert refreshed_milk.observed_at == NOW + timedelta(seconds=34)
    assert refreshed_milk.id != first_observation.id
    assert refreshed_milk.source_ref == MILK_URL
    assert second.market_compilation.snapshot.captured_at == clock.value
    assert all(
        second.market_compilation.snapshot.captured_at - obs.observed_at
        <= timedelta(seconds=30)
        for obs in observations.values()
    )


def test_expiring_cache_hit_refresh_failure_does_not_admit_old_quote_or_partial_cache():
    _, _, planner, factory, transport, clock = _fixture()
    scoped = replace(
        planner,
        provider_factory=factory.for_recommendation_request(max_observation_age=None),
    )
    scoped.plan(_request("milk"))
    clock.value = NOW + timedelta(seconds=29)
    transport.pages[MILK_URL] = [
        HttpTextResponse(503, MILK_URL, "temporarily unavailable"),
        _response(MILK_URL, "Milk", "90"),
    ]
    transport.on_get = lambda url: (
        setattr(clock, "value", NOW + timedelta(seconds=34))
        if url == OIL_URL else None
    )
    with pytest.raises(ApplicationMarketError):
        scoped.plan(_request("milk", "oil"))
    assert transport.calls == [MILK_URL, OIL_URL, MILK_URL]

    # The successful oil fetch from the failed batch is not cached.
    transport.on_get = None
    clock.value = NOW + timedelta(seconds=35)
    retry = scoped.plan(_request("milk", "oil"))
    assert transport.calls == [MILK_URL, OIL_URL, MILK_URL, MILK_URL, OIL_URL]
    assert retry.plan.status.value == "feasible"


class _AdvanceOnSecondCapture:
    def __init__(self, clock: MutableClock, *, seconds: int):
        self.clock = clock
        self.seconds = seconds
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.calls == 2:
            self.clock.value = NOW + timedelta(seconds=self.seconds)
        return self.clock.value


def test_expired_after_batch_but_before_capture_retries_uncached_once():
    items, household, planner, _, transport, clock = _fixture()
    planner = replace(planner, clock=_AdvanceOnSecondCapture(clock, seconds=31))
    transport.pages[MILK_URL] = [
        _response(MILK_URL, "Milk", "120"),
        _response(MILK_URL, "Milk", "90"),
    ]
    recipes = (
        _recipe("r-a", items["milk"]),
        _recipe("r-b", items["milk"]),
    )
    result = _recommend(recipes, household, planner, clock)
    by_id = {row["recipe_id"]: row for row in result.recommendations}

    assert transport.calls == [MILK_URL, MILK_URL]
    assert by_id["r-a"]["estimated_purchase_cost"] == {
        "amount": "120", "currency": "KGS",
    }
    assert by_id["r-b"]["estimated_purchase_cost"] == {
        "amount": "90", "currency": "KGS",
    }
    assert all(row["verdict"] == "within_budget" for row in result.recommendations)


def test_uncached_capture_retry_failure_is_not_marked_feasible():
    items, household, planner, _, transport, clock = _fixture()
    planner = replace(planner, clock=_AdvanceOnSecondCapture(clock, seconds=31))
    transport.pages[MILK_URL] = [
        _response(MILK_URL, "Milk", "120"),
        HttpTextResponse(503, MILK_URL, "temporarily unavailable"),
    ]
    result = _recommend(
        (_recipe("r-a", items["milk"]), _recipe("r-b", items["milk"])),
        household, planner, clock,
    )
    by_id = {row["recipe_id"]: row for row in result.recommendations}
    assert transport.calls == [MILK_URL, MILK_URL]
    assert by_id["r-a"]["verdict"] == "within_budget"
    assert by_id["r-b"]["verdict"] == "market_unavailable"
    assert by_id["r-b"]["estimated_purchase_cost"] is None


def test_capture_retry_respects_stricter_market_policy():
    items, household, planner, _, transport, clock = _fixture()
    planner = replace(
        planner,
        market_policy=MarketCompilationPolicy(max_observation_age=timedelta(seconds=5)),
        clock=_AdvanceOnSecondCapture(clock, seconds=6),
    )
    result = _recommend(
        (_recipe("r-a", items["milk"]), _recipe("r-b", items["milk"])),
        household, planner, clock,
    )
    assert transport.calls == [MILK_URL, MILK_URL]
    assert all(row["verdict"] == "within_budget" for row in result.recommendations)


def test_revalidation_is_bounded_when_refresh_itself_expires():
    _, _, planner, factory, transport, clock = _fixture()

    class ClockWithPostRefreshDelay:
        def __init__(self):
            self.remaining = 0

        def __call__(self):
            if self.remaining:
                self.remaining -= 1
                if self.remaining == 0:
                    clock.value += timedelta(seconds=31)
            return clock.value

    controlled = ClockWithPostRefreshDelay()
    factory = replace(factory, clock=controlled)
    scoped = replace(
        planner,
        clock=controlled,
        provider_factory=factory.for_recommendation_request(max_observation_age=None),
    )
    scoped.plan(_request("milk"))
    clock.value = NOW + timedelta(seconds=29)

    def delay(url):
        if url == OIL_URL:
            clock.value = NOW + timedelta(seconds=34)
        elif url == MILK_URL and transport.calls.count(MILK_URL) == 2:
            # The second milk GET is the sole bounded revalidation.
            # Its observed_at and inner acquired_at stay at t=34, but the
            # outer batch clock advances to t=65 before publication.
            controlled.remaining = 3

    transport.on_get = delay
    with pytest.raises(ApplicationMarketError):
        scoped.plan(_request("milk", "oil"))

    assert transport.calls == [MILK_URL, OIL_URL, MILK_URL]
    assert clock.value == NOW + timedelta(seconds=65)
    # No second revalidation loop and no stale batch accepted.
