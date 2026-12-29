---
sdk-python: patch
sdk-rust: major
sdk-typescript: patch
---

Validate order amounts before encoding and reject quotes that exceed the supported range.

Rust callers of `encoding::create_order_to_call` must now handle
`Result<CallArg, O2Error>` instead of receiving `CallArg` directly.

The TypeScript adapter accepts both CCXT withdrawal parameter formats and maps
`InsufficientBalance` to CCXT `InsufficientFunds`.
