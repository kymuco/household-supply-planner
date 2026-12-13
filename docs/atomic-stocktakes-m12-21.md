# Atomic quick stocktake — bounded household batch

## User problem

The quick pantry screen previously submitted each selected stocktake as an
independent POST. A network failure after the first of several requests could
leave only a prefix recorded, forcing a user to reconstruct which groceries
were saved. The browser now submits one explicitly selected group.

## Contract

- POST /household/stocktakes/batch takes exactly batch_id and stocktakes
  (1–32 ordinary stocktake payloads).
- Each member has a unique event ID and unique canonical item ID. The server
  validates catalog identity, compatible quantity dimensions, timestamps,
  combined household projection and depletion derivation before publishing.
- The existing household repository atomic append_batch stores all events
  as one SQLite transaction. Single-item stocktake and purchase endpoints
  retain their previous behavior.
- The same batch ID and same semantic observations can be retried (including
  reordered members and equivalent compatible quantities) without new events.
  Reusing a batch or event ID for a different fact is a conflict.
- The browser keeps its batch/event IDs after an uncertain response, disables
  editing that pending group, and offers an explicit retry or discard/refresh.
  It clears pending entries only after verifying the server response identities.
- A successful stocktake changes only selected absolute on-hand quantities;
  it does not create a purchase, quote a retailer, or save a plan.

Example JSON request:

    {
      "batch_id": "stockbatch-example",
      "stocktakes": [
        {"event_id": "stocktake-milk", "item_id": "milk",
         "quantity": {"amount": "1", "unit": "l"}, "reason": "browser rapid stock update"},
        {"event_id": "stocktake-oil", "item_id": "oil",
         "quantity": {"amount": "500", "unit": "ml"}, "reason": "browser rapid stock update"}
      ]
    }

## Evidence and limits

The CI tests cover malformed groups, conflicting identities, combined
validation, durable restart/replay, injected append failure, the existing
ASGI path, a mobile browser check that two selected products issue one
batch POST, and a browser fault-injection case where the server commits but
the first response is lost: the exact same batch is retried without duplicate
facts. A green CI run is not proof of power-loss durability or a live
household session.

SQLite provides atomic publication of the new group, not a global
transaction across concurrent legacy events, plan files, other processes
bypassing the repository lock, or an unreliable filesystem. The application
preflights against a household snapshot before the batch writer lock; a
concurrent different household mutation can still invalidate assumptions
between those steps. A lost browser response requires an explicit retry;
refreshing or closing the tab is not automatic recovery. No live retailer
access, purchase or checkout is involved.
