# Provider catalog evidence and lifecycle (YANTRA 5.3, 5.5-5.6)

`yantra.providers.catalog.ModelCatalog` caches discovery results from
registered adapters. This document records the implemented lifecycle, the
identity binding behind cached records and the pricing provenance rules. It
does not claim live provider, account or price verification: every check below
uses mocked adapters, and provider-observed evidence remains unknown until it
is separately recorded.

## Catalog records

`ModelCatalogEntry` identifies provider, model, capabilities, availability,
observed time (`last_refreshed_at`) and optional limits, modalities, protocol
and pricing. Capabilities stay tri-state (`True`, `False`, `None`); listing a
model never asserts account-level inference access. Pricing, context windows
and output maxima are optional and are never inferred from a model ID or
adapter name. Discovery may return a record with unknown pricing; the cache
preserves that absence rather than synthesizing a zero price.

## Cache identity, TTL and bounds

- Default TTL is 900 seconds (15 minutes), matching the specification. A cached
  record expires on the monotonic clock from the moment discovery completed.
- The cache is bounded by `max_models_per_provider` (default 10,000; a larger
  discovery fails with `ProviderError` before anything is cached) and by
  `max_cached_providers` (default 100, evicting the earliest-expiring entry).
- A cached record is bound to a trusted identity tuple: the registry's
  registration `generation` and the registry `credential_epoch`. The cache
  tracks invalidation of active reads separately. The registry stores opaque
  counters for those identities.
- `explicit refresh` (`refresh=True`) always performs new discovery. Unrelated
  cached providers are not affected.

## Invalidation rules

`ModelCatalog.invalidate(provider_id)` and `invalidate(None)` discard cached
records immediately and cancel any discovery running for the affected
providers. A discovery that completes after invalidation or after an adapter
replacement is discarded and reported as a retryable `ProviderError`; it never
repopulates the cache. The same applies when a provider is unregistered or
re-registered. `ProviderRegistry.register` issues a new registry-wide
generation on each registration, so a reused provider ID cannot match an
earlier record. `ProviderRegistry.advance_credential_epoch(provider_id)` is the
explicit grant/policy invalidation entry point for callers that rotate
credentials or change entitlements; the catalog observes the new epoch on its
next read without comparing credential values.

Availability metadata changes (`set_availability`) deliberately keep the same
generation and epoch: they do not change catalog contents, so cached discovery
stays valid.

`peek` is a non-discovering read. It returns `None` for expired records, for
records whose identity no longer matches the registry, and for unregistered
providers; it never triggers I/O.

## Discovery deadline and concurrency

- Discovery runs in a task owned by the catalog under a per-provider lock, so
  concurrent callers for the same provider share one discovery while callers
  for other providers proceed in parallel. The catalog starts up to
  `max_inflight_discoveries` (default 100) at once, including requests that
  have exceeded their deadlines and are awaiting adapter teardown.
- `discovery_timeout_seconds` (default 30 s) is enforced with
  `asyncio.wait` on the discovery task, so a slow or non-cooperative adapter
  cannot extend the deadline. On expiry the task is cancelled, the catalog
  waits a bounded `discovery_cancel_grace_seconds` (default 1 s) to reap it and
  raises a retryable `ProviderError`.
- Discovery tasks are named `yantra-catalog-discovery:<provider_id>` and are
  retired through a done-callback that consumes any late exception, so
  cancelled or timed-out discoveries do not surface as unretrieved task
  exceptions. A caller cancellation cancels the discovery it owns.
- Results are validated before caching: entries must be `ModelCatalogEntry`
  instances, all must carry the requested provider ID, and the count must stay
  within the configured limit. Violations raise `ProviderError` and cache
  nothing.

## Pricing provenance

`ModelPricing` carries `currency` (ISO-4217 style code, default `USD`),
`version` and `effective_date` alongside the per-million token rates and
`source`. All of these are optional except the currency default; unknown
values stay `None`, and `ModelPricing` is frozen so recorded provenance cannot
be mutated after construction.

- A cached-input price of exactly zero is a valid price and is honoured; it is
  not treated as "missing" and never falls back to the ordinary input rate.
  Only `None` falls back.
- `estimate` and `estimate_maximum` return `None` whenever the input or output
  rate is unknown. They also return `None` when `currency` is known to be
  something other than `USD`, because the rate fields are USD-denominated and
  a foreign-currency amount must not be relabelled as a USD cost. Callers treat
  `None` as unknown cost, not as free.
- Usage remains provider-reported: pricing is never invented from model names,
  and unknown usage/cost stays unknown.

## Known limitations

- The cache is in-process and per-`ModelCatalog` instance; it does not persist
  and is not shared across processes. TTL and identity checks are correctness
  measures, not a billing guarantee.
- An adapter that ignores cancellation can continue in the background.
  The catalog returns after its deadline and cleanup grace and retains the
  discovery slot until the adapter finishes. A new attempt for that provider
  receives a retryable capacity error while the old task is still active.
- Coordination is retained while a caller holds or waits for its provider's
  lock. Idle coordination state is collected.
- No live API, credential or paid transaction was exercised for this document;
  no provider pricing, entitlement or version claim is established here.
