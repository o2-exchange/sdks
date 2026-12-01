---
sdk-python: patch
---

Deliver the terminal `CLOSED` lifecycle event to consumers that are busy when the connection closes.

`stream_lifecycle()` stopped as soon as the client shut down, so a consumer that
was still handling the previous event (for example re-syncing from REST after
`RECONNECTED`) never received `CLOSED`, whether from `disconnect()` or from
exhausted reconnect attempts. The stream now yields the events that are already
queued before it ends, matching the TypeScript SDK.
