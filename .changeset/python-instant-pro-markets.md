---
sdk-python: minor
---

Add Turbo Instant Pro market support: `O2Api.get_markets(instant_pro=True)`
lists only Instant Pro markets (`GET /v1/markets?instant_pro=true`),
`Market.instant_pro` flags them, `MarketsResponse.margin_pools` lists every
margin pool (`MarginPool`), and `O2Client(instant_pro_markets=True)` resolves
every market lookup, session, and order against the Instant Pro catalog.
`paper=` / `paper_markets=` / `Market.paper` are accepted as deprecated aliases.
An Instant Pro client validates every market, symbol or `Market` object, against
the catalog and the Instant Pro pool rule before signing a session or action.
