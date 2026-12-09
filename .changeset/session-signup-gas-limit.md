---
sdk-python: minor
sdk-rust: minor
sdk-typescript: minor
---

Expose an optional exact script gas limit on sponsored session signup. The SDKs
serialize it as the `gas_limit` decimal string and let the API budget gas when
the caller omits it.
