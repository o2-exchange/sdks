<p align="center">
  <img src="https://docs.o2.app/logo.svg" width="80" alt="O2 Exchange">
</p>

<h1 align="center">O2 SDK for Python</h1>

<p align="center">
  <a href="https://github.com/o2-exchange/sdks/actions/workflows/ci.yml"><img src="https://github.com/o2-exchange/sdks/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://python.org"><img src="https://img.shields.io/badge/python-3.10+-blue.svg" alt="Python 3.10+"></a>
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="License: Apache 2.0"></a>
</p>

<p align="center">
  Official Python SDK for the <a href="https://o2.app">O2 Exchange</a> — a fully on-chain order book DEX on the Fuel Network.
</p>

---

## Installation

```bash
pip install o2-sdk
```

Or install from source:

```bash
pip install -e sdks/python
```

Requires **Python 3.10+**.

For the asynchronous CCXT-compatible public alpha, install the optional extra:

```bash
pip install "o2-sdk[ccxt]"
```

```python
from o2_sdk.ccxt import O2CCXT

exchange = O2CCXT({"network": "testnet", "privateKey": private_key})
await exchange.setup_account()
await exchange.create_session(["fFUEL/fUSDC"])
markets = await exchange.load_markets()
```

The adapter extends the official asynchronous CCXT `Exchange` class but is
maintained by O2 and is not registered as `ccxt.o2`. See the
[CCXT-compatible API guide](docs/guides/ccxt_compatibility.rst).

## Quick Start

Recommended first integration path on testnet:

1. Create/load owner wallet
2. Call `setup_account()` (idempotent setup + faucet mint attempt on testnet/devnet)
3. (Optional) Call `top_up_from_faucet()` for an explicit testnet/devnet top-up
4. Create session
5. Place orders
6. Read balances/orders
7. Settle balances back to your trading account after fills; order funds are moved into the market contract during execution and should be swept after fills or cancellations

```python
import asyncio
from o2_sdk import Network, O2Client, OrderSide


async def main():
    client = O2Client(network=Network.TESTNET)
    owner = client.generate_wallet()

    account = await client.setup_account(owner)
    await client.top_up_from_faucet(owner)
    await client.create_session(owner=owner, markets=["fFUEL/fUSDC"])

    order = await client.create_order("fFUEL/fUSDC", OrderSide.BUY, "0.02", "50")
    print(f"order tx={order.tx_id}")

    balances = await client.get_balances(account.trade_account_id)
    fusdc = balances.get("fUSDC")
    print(f"fUSDC balance={fusdc.trading_account_balance if fusdc else 0}")

    settle = await client.settle_balance("fFUEL/fUSDC")
    print(f"settle tx={settle.tx_id}")

    await client.close()


asyncio.run(main())
```

`get_balances(trade_account_id)` is an aggregated view across trading account
and market contracts, so `settle_balance(...)` does not necessarily change aggregate totals.

## Shared orders

Eligible accounts can place Spot or PostOnly orders that may also be available
in Turbo markets. PostOnly remains the default:

```python
group = (
    client.actions_for("fETH/fUSDC")
    .settle_balance()
    .create_shared_order(OrderSide.BUY, "2000", "0.1")
    .build()
)
await client.batch_actions([group], collect_orders=True)
```

Pass `OrderType.SPOT` to allow immediate matching before any remainder rests:

```python
group = client.actions_for("fETH/fUSDC").create_shared_order(
    OrderSide.BUY, "2000", "0.1", OrderType.SPOT
).build()
await client.batch_actions([group], collect_orders=True)
```

Use `create_shared_order` only when the market and account are enabled for
sharing. Otherwise the request may be rejected or placed as an ordinary
order of the selected type. Existing `create_order` calls continue to place
ordinary orders.

To execute against available Turbo orders using an existing resting order,
provide its order ID and execution limits:

```python
group = client.actions_for("fETH/fUSDC").execute_turbo_orders(
    source_order_id, "0.1", max_fills=2
).build()
await client.batch_actions([group], collect_orders=True)
```

This is an explicit action; placing a shared order does not execute it
automatically. Availability depends on the market, order, and account.

## Direct Turbo sidecar trading

Discover the sidecar and include its contract when creating a trading session.
Pass the returned market to order, batch, market-data, and streaming methods.

```python
sidecar = await client.get_market("fETH/fUSDC", turbo=True)
session = await client.create_session(owner, [sidecar])
depth = await client.get_depth(sidecar)
order = await client.create_order(
    sidecar, OrderSide.BUY, "2000", "0.01", OrderType.POST_ONLY, session=session
)
```

To use both venues in a session, authorize the canonical and Turbo markets
together. Pass each selected market to `actions_for(market)` to build mixed
batches. Use the sidecar market for individual cancels, bulk cancellation,
and settlement. Use `stream_orders(account, turbo=True)` for Turbo order
updates. When a Turbo trades stream raises `StreamResyncRequired`, refresh
trade data and start a new stream.

Pair strings and bare market IDs select the canonical venue. Orders supplied
with a `Market` now use catalog precision and order limits. Refresh any
stored `Market` whose contract ID no longer matches the catalog before
submitting another order.

## Turbo Instant Pro markets

Turbo Instant Pro markets are books quoted in a secondary margin pool's
collateral (`ipETH/ipUSDC` on testnet). Like regular Turbo, Instant Pro users
trade on each book's Turbo sidecar, while market makers post shared quotes on
the canonical book. `GET /v1/markets?instant_pro=true` lists the books and
`GET /v1/markets?instant_pro=true&turbo=true` lists their sidecars; the default
and Turbo catalogs never include either. Build the client with
`instant_pro_markets=True`:

```python
client = O2Client(network=Network.TESTNET, instant_pro_markets=True)
book = await client.get_market("ipETH/ipUSDC")  # canonical book (market makers)
sidecar = await client.get_market("ipETH/ipUSDC", turbo=True)  # Instant Pro users
session = await client.create_session(owner, [sidecar])
```

Every trading call (`create_session`, orders, cancels, settles,
`batch_actions`) validates its markets before signing, whether you pass a
symbol, an ID, or a `Market` object. As with regular Turbo, a symbol, ID or
plain `Market` resolves to the canonical Instant Pro book and a `TurboMarket`
to its sidecar. A market must be flagged `instant_pro` and quoted in a
non-primary margin pool's collateral, or the call raises `O2Error` before
anything reaches the network. Passing a regular market object (e.g.
`fUNI/fUSDC`) to an Instant Pro client fails.

`O2Api.get_markets(instant_pro=True)` fetches the books and
`O2Api.get_markets(instant_pro=True, turbo=True)` the sidecars; each raises
`O2Error` if the API returns a row that is not an Instant Pro book or sidecar.

Every `MarketsResponse` carries `margin_pools` (`MarginPool`: `pool_id`,
`accounts_registry_id`, `margin_oracle_id`, `price_feed_id`,
`collateral_asset_id`, `collateral_decimals`, `primary`). The Instant Pro pool
is the non-primary entry; identify its collateral by `collateral_asset_id`, not
by symbol.

## Network Configuration

Default network configs:

| Endpoint | `Network.MAINNET` | `Network.TESTNET` | `Network.DEVNET` |
|----------|---------|---------|--------|
| REST API | `https://api.o2.app` | `https://api.testnet.o2.app` | `https://api.devnet.o2.app` |
| WebSocket | `wss://api.o2.app/v1/ws` | `wss://api.testnet.o2.app/v1/ws` | `wss://api.devnet.o2.app/v1/ws` |
| Fuel RPC | `https://mainnet.fuel.network/v1/graphql` | `https://testnet.fuel.network/v1/graphql` | `https://devnet.fuel.network/v1/graphql` |
| Faucet | none | `https://fuel-o2-faucet.vercel.app/api/testnet/mint-v2` | `https://fuel-o2-faucet.vercel.app/api/devnet/mint-v2` |
| Fast Bridge API ([info](#fast-bridge)) | `https://bridge.o2.app` | `https://bridge.testnet.o2.app` | not available |

> [!WARNING]
> Devnet will be deprecated soon. Use Testnet for new development and testing.

API rate limits: <https://docs.o2.app/api-endpoints-reference.html#rate-limits>.

Use a custom deployment config:

```python
from o2_sdk import NetworkConfig, O2Client

client = O2Client(
    custom_config=NetworkConfig(
        api_base="https://my-gateway.example.com",
        ws_url="wss://my-gateway.example.com/v1/ws",
        fuel_rpc="https://mainnet.fuel.network/v1/graphql",
        faucet_url=None,
    )
)
```

> [!IMPORTANT]
> Mainnet note: there is no faucet; account setup requires an owner wallet that already has funds deposited for trading. See [Fast Bridge](#fast-bridge) for cross-chain transfers.

## Fast Bridge

Use `FastBridgeClient` for EVM-to-Fuel deposits and Fuel-to-EVM withdrawals.
It is separate from `O2Client.withdraw()` and does not use trading sessions.

Default network configs:

| Setting | `Network.MAINNET` | `Network.TESTNET` |
|---------|-------------------|-------------------|
| Proxy URL | `https://bridge.o2.app` | `https://bridge.testnet.o2.app` |
| Request timeout (`timeout_seconds`) | `30` seconds | `30` seconds |

Pass the bridge-specific URL explicitly:

```python
from o2_sdk import FAST_BRIDGE_TESTNET_URL, FastBridgeClient, evm_sign_digest

async with FastBridgeClient(FAST_BRIDGE_TESTNET_URL) as bridge:
    info = await bridge.get_info()

# After inspecting a prepared EVM deposit transaction:
signature = evm_sign_digest(evm_wallet.private_key, inspection.signing_digest)
```

For a custom deployment, pass its proxy root URL without `/v1` instead.

See the [Fast Bridge example](examples/fast_bridge.py) for all endpoints,
native ETH/ERC-20 requests, permit fields, proof decoding, transaction
inspection, signing, submission, status, and error handling.

## Wallet Security

- `generate_wallet()` / `generate_evm_wallet()` use cryptographically secure randomness and are suitable for mainnet key generation.
- For production custody, use external signers (KMS/HSM/hardware wallets) instead of long-lived in-process private keys.
- See `docs/guides/external_signers.rst` for production signer integration.

## Wallet Types and Identifiers

Why choose each wallet type:

- **Fuel-native wallet** — best for interoperability with other apps in the Fuel ecosystem.
- **EVM wallet** — best if you want to reuse existing EVM accounts across chains and simplify bridging from EVM chains.

O2 owner identity model:

- O2 `owner_id` is always a Fuel B256 (`0x` + 64 hex chars).
- Fuel-native wallets already expose that directly as `b256_address`.
- EVM wallets expose both:
  - `evm_address` (`0x` + 40 hex chars)
  - `b256_address` (`0x` + 64 hex chars)
- For EVM wallets, `b256_address` is the EVM address zero-left-padded to 32 bytes:
  - `owner_b256 = 0x000000000000000000000000 + evm_address[2:]`

Identifier usage:

| Context | Identifier |
|---------|------------|
| Owner/account/session APIs | `owner_id` = wallet `b256_address` |
| Trading account state | `trade_account_id` (contract ID) |
| Human-visible EVM identity | `evm_address` |
| Markets | pair (`"fFUEL/fUSDC"`) or `market_id` |

`owner_id` vs `trade_account_id`:

- `owner_id` is wallet identity (`b256_address`) used for ownership/auth and session setup.
- `trade_account_id` is the trading account contract ID used for balances/orders/account state.
- `setup_account(wallet)` links these by creating/fetching the trading account for that owner.

## Features

- **Trading** — Place, cancel, and manage orders with automatic price/quantity scaling
- **Dual-Mode Numeric Inputs** — Pass human values (`"0.02"`, `100.0`) or explicit raw chain integers (`ChainInt(...)`)
- **Strongly Typed** — Enums for order sides/types, dataclasses for actions and order parameters
- **Market Data** — Fetch order book depth, recent trades, OHLCV candles, and ticker data
- **WebSocket Streams** — Real-time depth, order, trade, balance, and nonce updates via `async for`
- **Wallet Support** — Fuel-native and EVM wallets with session-based signing
- **Batch Actions** — Submit up to 5 typed actions per request (cancel + settle + create in one call)
- **Error Handling** — Typed exceptions (`O2Error`, `InvalidSignature`, `RateLimitExceeded`, etc.)

## API Overview

| Method | Description |
|--------|-------------|
| `generate_wallet()` / `load_wallet(pk)` | Create or load a Fuel wallet |
| `generate_evm_wallet()` / `load_evm_wallet(pk)` | Create or load an EVM wallet |
| `setup_account(wallet)` | Idempotent account setup (create + fund + whitelist) |
| `top_up_from_faucet(owner)` | Explicit faucet top-up to the owner's trading account (testnet/devnet) |
| `create_session(owner, markets)` | Create a trading session |
| `create_order(market, side, price, qty)` | Place an order (`price/qty` accept human or `ChainInt`) |
| `cancel_order(order_id, market)` | Cancel a specific order |
| `cancel_all_orders(market)` | Cancel all open orders |
| `settle_balance(market)` | Settle filled order proceeds |
| `actions_for(market)` | Build typed market actions with fluent helpers |
| `batch_actions(actions)` | Submit typed action batch (`MarketActions` or `MarketActionGroup`) |
| `get_markets()` / `get_market(pair)` | Fetch market info |
| `get_depth(market)` / `get_trades(market)` | Order book and trade data |
| `get_balances(account)` / `get_orders(market, account)` | Account data |
| `stream_depth(market)` | Real-time order book stream |
| `stream_orders(account)` / `stream_trades(market)` | Real-time updates |
| `withdraw(owner, asset, amount, to=None, *, nonce=None)` | Withdraw funds with automatic or explicit sequential/parallel nonce selection |

See [AGENTS.md](AGENTS.md) for the complete API reference with all parameters and types.

## Guides

- [`docs/guides/ccxt_compatibility.rst`](docs/guides/ccxt_compatibility.rst)
- [`docs/guides/identifiers.rst`](docs/guides/identifiers.rst)
- [`docs/guides/trading.rst`](docs/guides/trading.rst)
- [`docs/guides/market_data.rst`](docs/guides/market_data.rst)
- [`docs/guides/websocket_streams.rst`](docs/guides/websocket_streams.rst)
- [`docs/guides/error_handling.rst`](docs/guides/error_handling.rst)
- [`docs/guides/external_signers.rst`](docs/guides/external_signers.rst)

## Examples

| Example | Description |
|---------|-------------|
| [`quickstart.py`](examples/quickstart.py) | Connect, create a wallet, place your first order |
| [`fast_bridge.py`](examples/fast_bridge.py) | Cross-chain discovery, inspection, signing, submission, and status |
| [`market_maker.py`](examples/market_maker.py) | Two-sided quoting loop with cancel/replace |
| [`taker_bot.py`](examples/taker_bot.py) | Monitor depth and take liquidity |
| [`portfolio.py`](examples/portfolio.py) | Multi-market balance tracking and management |

Run an example:

```bash
python examples/quickstart.py
```

## Testing

Unit tests (no network required):

```bash
pytest tests/ -m "not integration" -v
```

Integration tests (requires `O2_PRIVATE_KEY` env var):

```bash
O2_PRIVATE_KEY=0x... pytest tests/test_integration.py -m integration -v --timeout=120
```

Integration tests reuse cached wallets in `sdks/python/.integration-wallets.json` (gitignored)
and only faucet when balances are below a conservative threshold, which improves repeat-run speed.

The CCXT adapter lifecycle tests also reuse the TypeScript integration wallets
when a Python-local wallet file is not present:

```bash
O2_INTEGRATION=1 pytest tests/ccxt/test_integration.py -m integration -v --timeout=600
```

## AI Agent Integration

See [AGENTS.md](AGENTS.md) for an LLM-optimized reference covering all methods, types, error codes, and common patterns.
