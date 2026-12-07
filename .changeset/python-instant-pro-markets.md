---
sdk-python: minor
---

Add Turbo Instant Pro market support: `O2Api.get_markets(instant_pro=True)`
lists only Instant Pro markets (`GET /v1/markets?instant_pro=true`), and
`get_markets(instant_pro=True, turbo=True)` lists their Turbo sidecars.
`Market.instant_pro` flags them, `MarketsResponse.margin_pools` lists every
margin pool (`MarginPool`), and `O2Client(instant_pro_markets=True)` resolves
market lookups against the Instant Pro books and Turbo lookups against their
sidecars. As with regular Turbo, a symbol or `Market` trades the canonical book
and a `TurboMarket` trades its sidecar. An Instant Pro client validates every
market against the catalog and the Instant Pro pool rule before signing a
session or action.
