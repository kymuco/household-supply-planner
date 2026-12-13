# Recommendation-scoped Globus observation reuse

## Baseline and motivation

At approved base `b9d9b6120483c2462fadbf008b87de5e34e4b065`,
`recommend_recipes` calls `planner.plan` for each of up to six shortlisted
recipes with verified shortages. The demand-scoped service creates a new
provider selection per recipe. A Globus provider normally fetches each exact
configured listing on every acquisition. Repeated ingredients therefore cause
repeated HTTP requests within a single `POST /recipes/recommend`.

An earlier **synthetic offline probe** reported equal recommendation payloads
with 12 transport calls reduced to 2. That is a hypothesis about opportunity,
not production cache safety or evidence that this implementation was tested.

## Deliberately narrow implementation

Only the combination of `DemandScopedPlanApplicationService` and
`GlobusCatalogProviderFactory` receives a private provider factory for one
invocation of `recommend_recipes`. All other planners keep their existing
behavior. A new recommendation call, a standalone quote/confirmation, and
normal planner usage acquire fresh data.

- The original catalog factory still chooses listings by exact bound Item IDs
  **for each recipe's own missing demands**. No union of recipe demands is
  handed to a single recipe planner.
- Only complete successful provider acquisitions publish new entries into the
  request-local cache. HTTP errors, redirects, parsing errors, and incomplete
  multi-listing acquisitions do not publish partial entries.
- A hit reuses the **original immutable `MarketObservation`**, including
  observed timestamp, ID, price, availability and source reference. It does not
  invent a later observation time. A new `MarketAcquisitionBatch` records
  when that particular subset of observations was assembled.
- The cache key is the exact configured listing URL, seller ID and external
  product ID. The factory continues to enforce explicit catalog bindings.
- Reuse is bounded to at most **30 seconds** from `observed_at`, and further
  restricted by `MarketCompilationPolicy.max_observation_age` if configured.
  Cache hits are checked both at selection and at **batch assembly**. A hit
  that expired while another product was fetched is refreshed once through
  the original adapter. At most one extra GET is allowed per reused listing.
  If the bounded refresh still leaves a reused observation expired, the
  acquisition fails closed; no partial cache entries are published.
- Recommendation results are also checked at the **application capture time**.
  If any observation in a cache-enabled quote exceeds the reuse age, the
  exact same recipe is retried **once** using the original uncached planner.
  If that retry fails, the recommendation reports `market_unavailable`,
  never an invented affordable quote. There is no unbounded retry loop.
- The default `MarketCompilationPolicy.max_observation_age` is **None**:
  the ordinary compiler does **not** independently impose a 30-second limit.
  The new capture-time guard protects cache-enabled recommendation quotes;
  the uncached fallback retains the baseline market policy. Consequently
  this is not a universal promise that every retailer observation is under
  30 seconds old. Clock regression and invalid timestamps still fail closed.
- No process-wide cache, background refresh, persistent state, new ranking,
  checkout, household writes or altered budget calculation is introduced.

This is **bounded within-request evidence reuse**, not a general-purpose
retailer cache or a claim of current inventory availability.

## Offline regression coverage

`tests/test_recommendation_market_reuse.py` adds controlled transport tests
for six recipes with two overlapping products; equal recommendation payloads
against a deliberately uncached planner; exact per-recipe demand scope;
observation ID/time/source preservation; cache isolation between requests;
30-second and stricter-policy expiry; batch-assembly and capture-time expiry
counterexamples; bounded revalidation and uncached fallback; HTTP and parse
failures without failure/partial-result caching; and no acquisition for
unverified or already-covered recipes. Existing household-conflict, budget, provider
boundary, lifecycle and mobile tests remain unchanged.

## Unverified limits

No target-code execution is available in the development environment.
GitHub CI results, when available, are the only executable regression evidence
for this draft. No live retailer requests or production timing tests were
performed. Within the bounded reuse window, a retailer may change price or
availability; the observation remains explicitly dated rather than being
presented as newly fetched. Provider clock and application capture clock may
differ; the recommendation capture-time guard explicitly checks observation
age even when the default compiler policy does not. Real-world
latency, rate-limit effects, concurrency, long-running requests and retailer
changes remain unmeasured. A passing CI suite cannot establish production
freshness or retailer contract stability.

## Independent follow-up evidence and correction

The operator supplied an independent differential witness for PR #24 head
`4b207a12e22bb2c1a89c9a79b30eb5c82b75f87a` (Codexia CI
`49086727831`): 12 GETs became 2 with identical payloads, request
isolation and failed-batch retry passed. It also reproduced an uncovered
freshness boundary: product A observed at t=0 was accepted from cache at
t=29, but fetching B advanced the clock to t=34 before assembly. The
cached A was then 34 seconds old. This is **operator-supplied evidence**,
not an independently rerun test of the corrected candidate.

The correction adds a single bounded refresh for A at batch assembly and
a separate capture-time guard with at most one uncached retry per recipe.
The latter avoids changing global market policy or the original planner's
fallback semantics. The original observation is never retimestamped.

No local target execution, live retailer call, or production freshness
measurement was performed for this follow-up. CI must be evaluated against
the **new** head, not inferred from the original passing PR #24 head.
