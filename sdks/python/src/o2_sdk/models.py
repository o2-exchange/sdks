"""Data models for the O2 Exchange SDK.

All API request/response types as dataclasses with JSON parsing helpers.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .nonce import ParallelNonceManager


@dataclass(frozen=True)
class ChainInt:
    """Explicit raw chain integer value (already scaled)."""

    value: int

    def __post_init__(self) -> None:
        if self.value < 0:
            raise ValueError("ChainInt value must be non-negative")


# Numeric inputs accepted by high-level helpers.
# - Decimal/str/float/int: human-readable value that will be scaled
# - ChainInt: already-scaled raw chain integer (validated, then pass-through)
NumericInput = str | int | float | Decimal | ChainInt


def _parse_human_numeric(value: NumericInput, field: str) -> Decimal:
    """Parse a human numeric input into a non-negative finite Decimal."""
    try:
        if isinstance(value, Decimal):
            parsed = value
        elif isinstance(value, int):
            parsed = Decimal(value)
        elif isinstance(value, float):
            # Use string form to avoid binary floating point artifacts.
            parsed = Decimal(str(value))
        elif isinstance(value, str):
            parsed = Decimal(value.strip())
        else:
            raise ValueError(f"Unsupported {field} type: {type(value).__name__}")
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"Invalid {field}: {value!r}") from e

    if not parsed.is_finite():
        raise ValueError(f"{field} must be finite")
    if parsed < 0:
        raise ValueError(f"{field} must be non-negative")
    return parsed


# ---------------------------------------------------------------------------
# Enums for order parameters
# ---------------------------------------------------------------------------


class OrderSide(Enum):
    """Side of an order."""

    BUY = "Buy"
    SELL = "Sell"


class OrderType(Enum):
    """Simple order types (no associated data required).

    For order types that require additional parameters, use the dedicated
    dataclasses instead:

    - :class:`LimitOrder` for limit orders (requires price + timestamp).
    - :class:`BoundedMarketOrder` for bounded market orders (requires
      max_price + min_price).

    The Turbo shared labels may appear in order responses. To place a
    shared PostOnly order, use ``create_shared_order()``.
    """

    SPOT = "Spot"
    MARKET = "Market"
    FILL_OR_KILL = "FillOrKill"
    POST_ONLY = "PostOnly"
    TURBO_SHARED_SPOT = "TurboSharedSpot"
    TURBO_SHARED_POST_ONLY = "TurboSharedPostOnly"


@dataclass
class LimitOrder:
    """Limit order with expiry.

    In ``create_order``: *price* is human-readable (auto-scaled).
    In ``CreateOrderAction``: *price* should be the pre-scaled chain integer.
    """

    price: NumericInput
    timestamp: int | None = None  # unix timestamp; None = current time


@dataclass
class BoundedMarketOrder:
    """Bounded market order with price bounds.

    In ``create_order``: prices are human-readable (auto-scaled).
    In ``CreateOrderAction``: prices should be pre-scaled chain integers.
    """

    max_price: NumericInput
    min_price: NumericInput


# ---------------------------------------------------------------------------
# Scalar wrappers
# ---------------------------------------------------------------------------

_ZERO_ID = "0" * 64
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


class Id(str):
    """Identifier that always displays with a ``0x`` prefix.

    The API returns hex identifiers inconsistently — sometimes with the
    ``0x`` prefix and sometimes without.  ``Id`` normalises the value on
    construction so that ``str(id)`` always starts with ``0x``.

    Raises :class:`ValueError` if the value contains non-hex characters
    or is empty.

    >>> Id("97edbbf5")
    Id('0x97edbbf5')
    >>> Id("0x97edbbf5")
    Id('0x97edbbf5')
    """

    def __new__(cls, value: str) -> Id:
        raw = value[2:] if value.lower().startswith("0x") else value
        if not raw or not _HEX_CHARS.issuperset(raw):
            raise ValueError(f"Id requires a non-empty hex string, got {value!r}")
        return super().__new__(cls, f"0x{raw}".lower())

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            normalized = other if other.lower().startswith("0x") else f"0x{other}"
            return super().__eq__(normalized.lower())
        return NotImplemented

    # This will return True on case-insensitive comparison, that is by design.
    # Id("abc") == "0xABC"
    # This is to account for EIP-55 encoded addresses.
    def __hash__(self) -> int:
        return super().__hash__()

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return f"Id({super().__repr__()})"


def _parse_id(raw: str | None) -> Id | None:
    """Convert an optional raw string to an :class:`Id`, or ``None``."""
    return Id(raw) if raw is not None else None


# ---------------------------------------------------------------------------
# Market models
# ---------------------------------------------------------------------------


@dataclass
class MarketAsset:
    symbol: str
    asset: str
    decimals: int
    max_precision: int

    @classmethod
    def from_dict(cls, d: dict) -> MarketAsset:
        return cls(
            symbol=d["symbol"],
            asset=d["asset"],
            decimals=int(d["decimals"]),
            max_precision=int(d["max_precision"]),
        )


@dataclass
class Market:
    contract_id: Id
    market_id: Id
    maker_fee: str
    taker_fee: str
    min_order: str
    dust: str
    price_window: int
    base: MarketAsset
    quote: MarketAsset
    # A Turbo Instant Pro book, listed only by ``get_markets(instant_pro=True)``.
    # Keyword-only so subclasses can still declare required fields.
    instant_pro: bool = field(default=False, kw_only=True)

    @classmethod
    def from_dict(cls, d: dict) -> Market:
        if cls is Market and d.get("turbo") is True:
            return TurboMarket.from_dict(d)
        return cls(**cls._parse_market_fields(d))

    @staticmethod
    def _parse_market_fields(d: dict) -> dict[str, Any]:
        return {
            "contract_id": Id(d["contract_id"]),
            "market_id": Id(d["market_id"]),
            "maker_fee": d.get("maker_fee", "0"),
            "taker_fee": d.get("taker_fee", "0"),
            "min_order": d.get("min_order", "0"),
            "dust": d.get("dust", "0"),
            "price_window": int(d.get("price_window", 0)),
            "base": MarketAsset.from_dict(d["base"]),
            "quote": MarketAsset.from_dict(d["quote"]),
            "instant_pro": d.get("instant_pro") is True,
        }

    @property
    def paper(self) -> bool:
        """Deprecated alias for :attr:`instant_pro`."""
        return self.instant_pro

    @property
    def pair(self) -> str:
        return f"{self.base.symbol}/{self.quote.symbol}"

    def format_price(self, chain_value: int) -> float:
        """Convert chain integer price to human-readable float."""
        return float(chain_value / (10**self.quote.decimals))

    def scale_price(self, human_value: NumericInput) -> int:
        """Convert human-readable price to chain integer, truncated to max_precision."""
        if isinstance(human_value, ChainInt):
            self._validate_raw_price_precision(human_value.value)
            return human_value.value
        parsed = _parse_human_numeric(human_value, "price")
        scale_factor = Decimal(10) ** self.quote.decimals
        scaled = int((parsed * scale_factor).to_integral_value(rounding=ROUND_DOWN))
        truncate_factor = 10 ** (self.quote.decimals - self.quote.max_precision)
        return int((scaled // truncate_factor) * truncate_factor)

    def format_quantity(self, chain_value: int) -> float:
        """Convert chain integer quantity to human-readable float."""
        return float(chain_value / (10**self.base.decimals))

    def scale_quantity(self, human_value: NumericInput) -> int:
        """Convert quantity to a chain integer.

        Human-readable inputs are scaled to atomic base units.
        ``ChainInt`` inputs are treated as already-scaled base units and pass
        through unchanged.
        """
        if isinstance(human_value, ChainInt):
            return human_value.value
        parsed = _parse_human_numeric(human_value, "quantity")
        scale_factor = Decimal(10) ** self.base.decimals
        return int((parsed * scale_factor).to_integral_value(rounding=ROUND_DOWN))

    def _validate_raw_price_precision(self, value: int) -> None:
        truncate_factor = 10 ** (self.quote.decimals - self.quote.max_precision)
        if value % truncate_factor != 0:
            raise ValueError(
                f"Invalid raw price precision: {value} must be a multiple of {truncate_factor}"
            )

    def validate_order(self, price: int, quantity: int) -> None:
        """Validate price/quantity against on-chain constraints.

        Raises ValueError if constraints are violated.
        """
        base_decimals = self.base.decimals
        min_order = int(self.min_order)

        # PricePrecision: price must be a multiple of truncate_factor
        price_trunc = 10 ** (self.quote.decimals - self.quote.max_precision)
        if price % price_trunc != 0:
            raise ValueError(f"PricePrecision: price {price} must be a multiple of {price_trunc}")

        # FractionalPrice: (price * quantity) % 10^base_decimals must equal 0
        quote_value = price * quantity
        if quote_value % (10**base_decimals) != 0:
            raise ValueError(
                f"FractionalPrice: (price * quantity) = {quote_value} "
                f"must be divisible by 10^{base_decimals}"
            )

        # min_order: (price * quantity) / 10^base_decimals >= min_order
        forwarded = quote_value // (10**base_decimals)
        if forwarded < min_order:
            raise ValueError(f"min_order: forwarded amount {forwarded} < min_order {min_order}")

    def adjust_quantity(self, price: int, quantity: int) -> int:
        """Adjust quantity to satisfy FractionalPrice constraint.

        Returns the largest quantity <= the input that satisfies
        (price * quantity) % 10^base_decimals == 0.
        """
        base_factor = 10**self.base.decimals
        quantum = base_factor // math.gcd(price, base_factor)
        return int(quantity - (quantity % quantum))


@dataclass
class TurboMarket(Market):
    """A Turbo sidecar with the same logical market ID as the canonical book."""

    canonical_contract_id: Id
    connected: bool | None = None
    paused: bool | None = None
    turbo: Literal[True] = field(default=True, init=False)

    @classmethod
    def from_dict(cls, d: dict) -> TurboMarket:
        return cls(
            **cls._parse_market_fields(d),
            canonical_contract_id=Id(d["canonical_contract_id"]),
            connected=d.get("connected"),
            paused=d.get("paused"),
        )


@dataclass
class MarginPool:
    """A margin pool listed in ``GET /v1/markets`` ``margin_pools``.

    The primary pool backs Turbo margin accounts. A non-primary pool (Turbo
    Instant Pro) has its own accounts registry and oracle and is collateralized
    in a paper asset (``ipUSDC`` on testnet); match ``collateral_asset_id``
    against a market's quote asset rather than relying on the symbol.
    """

    pool_id: Id
    accounts_registry_id: Id
    margin_oracle_id: Id
    price_feed_id: Id
    collateral_asset_id: Id
    collateral_decimals: int
    primary: bool

    @classmethod
    def from_dict(cls, d: dict) -> MarginPool:
        # Lenient like ``MarketsResponse``: a pool-shape change must not break
        # the market catalog every client depends on.
        return cls(
            pool_id=Id(d.get("pool_id") or _ZERO_ID),
            accounts_registry_id=Id(d.get("accounts_registry_id") or _ZERO_ID),
            margin_oracle_id=Id(d.get("margin_oracle_id") or _ZERO_ID),
            price_feed_id=Id(d.get("price_feed_id") or _ZERO_ID),
            collateral_asset_id=Id(d.get("collateral_asset_id") or _ZERO_ID),
            collateral_decimals=int(d.get("collateral_decimals") or 0),
            primary=d.get("primary") is True,
        )


@dataclass
class MarketsResponse:
    books_registry_id: Id
    accounts_registry_id: Id
    trade_account_oracle_id: Id
    chain_id: str
    base_asset_id: Id
    markets: list[Market]
    # Every margin pool (primary and Instant Pro); empty when the API lists none.
    margin_pools: list[MarginPool] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict) -> MarketsResponse:
        return cls(
            books_registry_id=Id(d.get("books_registry_id") or _ZERO_ID),
            accounts_registry_id=Id(d.get("accounts_registry_id") or _ZERO_ID),
            trade_account_oracle_id=Id(d.get("trade_account_oracle_id") or _ZERO_ID),
            chain_id=d.get("chain_id", "0x0000000000000000"),
            base_asset_id=Id(d.get("base_asset_id") or _ZERO_ID),
            markets=[Market.from_dict(m) for m in d.get("markets", [])],
            margin_pools=[MarginPool.from_dict(p) for p in d.get("margin_pools") or []],
        )

    @property
    def chain_id_int(self) -> int:
        if self.chain_id.lower().startswith("0x"):
            return int(self.chain_id, 16)
        return int(self.chain_id)


# ---------------------------------------------------------------------------
# Account models
# ---------------------------------------------------------------------------


@dataclass
class Identity:
    """Base identity type. Use AddressIdentity or ContractIdentity to construct."""

    value: str  # 0x-prefixed hex

    @classmethod
    def from_dict(cls, d: dict) -> Identity:
        if "Address" in d:
            return AddressIdentity(value=d["Address"])
        elif "ContractId" in d:
            return ContractIdentity(value=d["ContractId"])
        raise ValueError(f"Unknown identity format: {d}")

    @property
    def address_bytes(self) -> bytes:
        return bytes.fromhex(self.value[2:])

    def to_dict(self) -> dict:
        raise NotImplementedError  # subclasses override

    @property
    def discriminant(self) -> int:
        raise NotImplementedError  # subclasses override


@dataclass
class AddressIdentity(Identity):
    """Identity for a Fuel Address."""

    def to_dict(self) -> dict:
        return {"Address": self.value}

    @property
    def discriminant(self) -> int:
        return 0

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return f"AddressIdentity({self.value})"


@dataclass
class ContractIdentity(Identity):
    """Identity for a Fuel ContractId."""

    def to_dict(self) -> dict:
        return {"ContractId": self.value}

    @property
    def discriminant(self) -> int:
        return 1

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return f"ContractIdentity({self.value})"


@dataclass
class TradeAccount:
    last_modification: int
    nonce: str
    owner: Identity
    synced_with_network: bool | None = None
    # Raw API sync_state: "None" or externally-tagged {"V1"|"V2"|"V3": {...}}.
    sync_state: dict | str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> TradeAccount:
        return cls(
            last_modification=int(d.get("last_modification", 0)),
            nonce=str(d.get("nonce", "0")),
            owner=Identity.from_dict(d["owner"]),
            synced_with_network=d.get("synced_with_network"),
            sync_state=d.get("sync_state"),
        )

    @property
    def sync_generation(self) -> int:
        """The indexer's sync generation for this account, parsed from
        ``sync_state`` (absent -> 0, ``{"V1": ...}`` -> 1, and so on).

        **This is not the deployed implementation version, and it must never be
        used to decide whether an account supports parallel nonces.** It tracks
        the shape of the record the INDEXER holds, not the target the account's
        proxy points at: on mainnet (observed 2026-07-09) every synced account
        reports V3, including legacy accounts that were never upgraded and whose
        parallel entry points revert on every call. The only working detector is
        a live probe (see :meth:`o2_sdk.client.O2Client.probe_parallel_support`).
        """
        ss = self.sync_state
        if isinstance(ss, dict):
            for key in ss:
                if len(key) >= 2 and key[0] == "V" and key[1:].isdigit():
                    return int(key[1:])
        return 0


@dataclass
class AccountInfo:
    trade_account_id: Id | None
    trade_account: TradeAccount | None
    session: dict | None = None

    @classmethod
    def from_dict(cls, d: dict) -> AccountInfo:
        ta = d.get("trade_account")
        return cls(
            trade_account_id=_parse_id(d.get("trade_account_id")),
            trade_account=TradeAccount.from_dict(ta) if ta else None,
            session=d.get("session"),
        )

    @property
    def exists(self) -> bool:
        return self.trade_account_id is not None

    @property
    def nonce(self) -> int:
        if self.trade_account is None:
            return 0
        return int(self.trade_account.nonce)

    @property
    def sync_generation(self) -> int:
        """Indexer sync generation, 0 if no account. See
        :attr:`TradeAccount.sync_generation` — **not** a parallel-nonce
        capability signal."""
        return self.trade_account.sync_generation if self.trade_account else 0


@dataclass
class AccountCreateResponse:
    trade_account_id: Id
    nonce: str

    @classmethod
    def from_dict(cls, d: dict) -> AccountCreateResponse:
        return cls(
            trade_account_id=Id(d["trade_account_id"]),
            nonce=d.get("nonce", "0x0"),
        )


# ---------------------------------------------------------------------------
# Session models
# ---------------------------------------------------------------------------


@dataclass
class SessionInfo:
    session_id: Identity
    trade_account_id: Id
    contract_ids: list[Id]
    session_expiry: str
    session_private_key: bytes | None = None
    owner_address: str | None = None
    nonce: int = 0
    # Parallel-track nonce source when the session was created with
    # nonce_strategy="parallel"; None => sequential track.
    nonce_manager: ParallelNonceManager | None = None

    @classmethod
    def from_response(cls, d: dict, **kwargs: Any) -> SessionInfo:
        return cls(
            session_id=Identity.from_dict(d["session_id"]),
            trade_account_id=Id(d["trade_account_id"]),
            contract_ids=[Id(c) for c in d.get("contract_ids", [])],
            session_expiry=d.get("session_expiry", ""),
            **kwargs,
        )


@dataclass
class SessionResponse:
    tx_id: Id
    trade_account_id: Id
    contract_ids: list[Id]
    session_id: Identity
    session_expiry: str

    @classmethod
    def from_dict(cls, d: dict) -> SessionResponse:
        return cls(
            tx_id=Id(d["tx_id"]),
            trade_account_id=Id(d["trade_account_id"]),
            contract_ids=[Id(c) for c in d.get("contract_ids", [])],
            session_id=Identity.from_dict(d["session_id"]),
            session_expiry=d.get("session_expiry", ""),
        )


# ---------------------------------------------------------------------------
# Order models
# ---------------------------------------------------------------------------


@dataclass
class Order:
    order_id: Id
    side: str
    order_type: Any
    quantity: str
    quantity_fill: str
    price: str
    price_fill: str
    timestamp: str
    close: bool
    partially_filled: bool
    cancel: bool
    account: Identity | None = None
    desired_quantity: str | None = None
    fill: dict | None = None
    order_tx_history: list | None = None
    base_decimals: int | None = None
    market_id: Id | None = None
    owner: Identity | None = None
    history: list | None = None
    fills: list | None = None

    @classmethod
    def from_dict(cls, d: dict) -> Order:
        account = None
        if d.get("account"):
            account = Identity.from_dict(d["account"])
        owner = None
        if d.get("owner"):
            owner = Identity.from_dict(d["owner"])
        return cls(
            order_id=Id(d["order_id"]),
            side=d.get("side", ""),
            order_type=d.get("order_type", ""),
            quantity=str(d.get("quantity", "0")),
            quantity_fill=str(d.get("quantity_fill", "0")),
            price=str(d.get("price", "0")),
            price_fill=str(d.get("price_fill", "0")),
            timestamp=str(d.get("timestamp", "0")),
            close=d.get("close", False),
            partially_filled=d.get("partially_filled", False),
            cancel=d.get("cancel", False),
            account=account,
            desired_quantity=d.get("desired_quantity"),
            fill=d.get("fill"),
            order_tx_history=d.get("order_tx_history"),
            base_decimals=d.get("base_decimals"),
            market_id=_parse_id(d.get("market_id")),
            owner=owner,
            history=d.get("history"),
            fills=d.get("fills"),
        )

    @property
    def is_open(self) -> bool:
        return not self.close


@dataclass
class OrdersResponse:
    identity: Identity | None
    market_id: Id
    orders: list[Order]

    @classmethod
    def from_dict(cls, d: dict) -> OrdersResponse:
        identity = None
        if d.get("identity"):
            identity = Identity.from_dict(d["identity"])
        return cls(
            identity=identity,
            market_id=Id(d.get("market_id", "")),
            orders=[Order.from_dict(o) for o in d.get("orders", [])],
        )


# ---------------------------------------------------------------------------
# Trade models
# ---------------------------------------------------------------------------


@dataclass
class Trade:
    """A single trade execution.

    Attributes:
        side: The **maker's** order side (``"buy"`` or ``"sell"``).
            This is an objective property of the trade — both maker and taker
            see the same value.  To determine your own direction when you may
            be either maker or taker, combine ``side`` with ``trader_side``.
        trader_side: The querying account's role: ``"maker"``, ``"taker"``,
            or ``"both"`` (self-trade).  Only present on trades returned by
            account-scoped endpoints (e.g. ``get_trades(account=...)``).
        timestamp: Trade execution timestamp (milliseconds since epoch).
    """

    trade_id: str
    side: str
    total: str
    quantity: str
    price: str
    timestamp: int
    trader_side: str | None = None
    maker: Identity | None = None
    taker: Identity | None = None
    market_id: Id | None = None

    @classmethod
    def from_dict(cls, d: dict) -> Trade:
        maker = Identity.from_dict(d["maker"]) if d.get("maker") else None
        taker = Identity.from_dict(d["taker"]) if d.get("taker") else None
        return cls(
            trade_id=str(d.get("trade_id", "")),
            side=d.get("side", ""),
            total=str(d.get("total", "0")),
            quantity=str(d.get("quantity", "0")),
            price=str(d.get("price", "0")),
            timestamp=int(d.get("timestamp", 0)),
            trader_side=d.get("trader_side"),
            maker=maker,
            taker=taker,
            market_id=_parse_id(d.get("market_id")),
        )


# ---------------------------------------------------------------------------
# Balance models
# ---------------------------------------------------------------------------


@dataclass
class OrderBookBalance:
    locked: str
    unlocked: str

    @classmethod
    def from_dict(cls, d: dict) -> OrderBookBalance:
        return cls(locked=d.get("locked", "0"), unlocked=d.get("unlocked", "0"))


@dataclass
class Balance:
    """Balance information for a trading account on a specific asset.

    The balance model tracks funds across three locations:

    - **trading_account_balance**: Funds sitting directly in the trading account
      contract, ready to be allocated to any market.
    - **total_unlocked**: The *total* available balance, i.e.
      ``trading_account_balance`` **plus** unlocked amounts sitting in individual
      order-book contracts (e.g. proceeds from filled orders not yet settled).
      This is the correct value to use when computing how much you can trade.
    - **total_locked**: Funds locked as collateral for currently open orders
      across all order-book contracts.

    .. warning::
       ``total_unlocked`` already *includes* ``trading_account_balance``.
       Do **not** add them together — that double-counts your funds.

    Quick reference::

        available_for_new_orders = total_unlocked   # correct
        locked_in_open_orders   = total_locked
        grand_total             = total_unlocked + total_locked
    """

    order_books: dict[str, OrderBookBalance]
    total_locked: str
    total_unlocked: str
    trading_account_balance: str

    @classmethod
    def from_dict(cls, d: dict) -> Balance:
        obs = {}
        for k, v in d.get("order_books", {}).items():
            obs[k] = OrderBookBalance.from_dict(v)
        return cls(
            order_books=obs,
            total_locked=d.get("total_locked", "0"),
            total_unlocked=d.get("total_unlocked", "0"),
            trading_account_balance=d.get("trading_account_balance", "0"),
        )

    @property
    def available(self) -> int:
        """Total balance available for placing new orders.

        This equals ``total_unlocked``, which is the sum of:
        - ``trading_account_balance`` (funds in the trading account), and
        - unlocked amounts in each order-book contract (e.g. unsettled fills).

        .. warning::
           Do **not** manually add ``trading_account_balance + total_unlocked``;
           that double-counts the trading account portion.
        """
        return int(self.total_unlocked)

    @property
    def locked(self) -> int:
        """Total balance locked as collateral for open orders."""
        return int(self.total_locked)

    @property
    def total(self) -> int:
        """Grand total balance (available + locked in orders)."""
        return int(self.total_unlocked) + int(self.total_locked)


# ---------------------------------------------------------------------------
# Depth models
# ---------------------------------------------------------------------------


@dataclass
class DepthLevel:
    """One resting depth level.

    ``quantity`` is the ABSOLUTE size at ``price`` (always positive).
    Compare :class:`DepthChange`, whose quantity is a signed adjustment.
    """

    price: str
    quantity: str

    @classmethod
    def from_dict(cls, d: dict) -> DepthLevel:
        return cls(price=d["price"], quantity=d["quantity"])


@dataclass
class DepthChange:
    """One signed change to a depth level from the incremental stream.

    ``quantity`` is a RELATIVE adjustment to the level's resting size,
    not a new absolute size: positive when liquidity is added, negative
    when a cancel or a fill removes some. Add it to the current
    quantity; the level is empty when the running sum reaches zero. A
    partial fill arrives as a negative change smaller than the level,
    and the level survives it. :class:`DepthBook` applies these
    semantics for you.
    """

    price: str
    quantity: str

    @classmethod
    def from_dict(cls, d: dict) -> DepthChange:
        return cls(price=d["price"], quantity=d["quantity"])


@dataclass
class DepthChanges:
    """Both sides of one incremental depth update."""

    bids: list[DepthChange]
    asks: list[DepthChange]


@dataclass
class DepthSnapshot:
    """Order book depth snapshot.

    Attributes:
        bids: Buy (bid) side levels, sorted by price descending.
        asks: Sell (ask) side levels, sorted by price ascending.
    """

    bids: list[DepthLevel]
    asks: list[DepthLevel]
    market_id: Id | None = None

    @classmethod
    def from_dict(cls, d: dict) -> DepthSnapshot:
        view = d.get("orders", d.get("view", d))
        return cls(
            bids=[DepthLevel.from_dict(x) for x in view.get("buys", [])],
            asks=[DepthLevel.from_dict(x) for x in view.get("sells", [])],
            market_id=_parse_id(d.get("market_id")),
        )

    @property
    def best_bid(self) -> DepthLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> DepthLevel | None:
        return self.asks[0] if self.asks else None


@dataclass
class DepthUpdate:
    """One message from the depth stream.

    A snapshot (``is_snapshot=True``, the subscription ack and every
    reconnect replay) carries a :class:`DepthSnapshot` with ABSOLUTE
    level quantities and replaces the whole book. Every other message
    carries :class:`DepthChanges` with SIGNED RELATIVE adjustments; add
    each one to the level's current quantity and drop the level when the
    sum reaches zero. :class:`DepthBook` maintains a book with these
    semantics.
    """

    changes: DepthSnapshot | DepthChanges
    market_id: Id
    onchain_timestamp: str | None = None
    seen_timestamp: str | None = None
    is_snapshot: bool = False

    @classmethod
    def from_dict(cls, d: dict) -> DepthUpdate:
        action = d.get("action", "")
        is_snapshot = action == "subscribe_depth"
        changes: DepthSnapshot | DepthChanges
        if is_snapshot:
            changes = DepthSnapshot.from_dict(d)
        else:
            changes_data = d.get("changes", {})
            changes = DepthChanges(
                bids=[DepthChange.from_dict(x) for x in changes_data.get("buys", [])],
                asks=[DepthChange.from_dict(x) for x in changes_data.get("sells", [])],
            )
        return cls(
            changes=changes,
            market_id=Id(d.get("market_id", "")),
            onchain_timestamp=d.get("onchain_timestamp"),
            seen_timestamp=d.get("seen_timestamp"),
            is_snapshot=is_snapshot,
        )


class DepthBook:
    """A local order book maintained from a depth stream.

    Feed every :class:`DepthUpdate` to :meth:`apply`. A snapshot
    replaces the book with its absolute quantities; an incremental
    update adds each signed change to the level it names and removes
    the level when its quantity reaches zero.

    ``bids`` and ``asks`` map the 1e9-scaled integer price of each
    non-empty level to its integer quantity.
    """

    def __init__(self) -> None:
        self.bids: dict[int, int] = {}
        self.asks: dict[int, int] = {}

    def apply(self, update: DepthUpdate) -> None:
        # Parse every entry before mutating anything: a malformed entry
        # raises with the book untouched. Under relative semantics a
        # partially applied update would silently corrupt the book, so
        # apply is atomic per update.
        parsed = [
            (int(level.price), int(level.quantity), book) for level, book in self._paired(update)
        ]
        if update.is_snapshot:
            self.bids.clear()
            self.asks.clear()
            for price, quantity, book in parsed:
                if quantity > 0:
                    book[price] = quantity
            return
        for price, quantity, book in parsed:
            new_quantity = book.get(price, 0) + quantity
            if new_quantity > 0:
                book[price] = new_quantity
            else:
                book.pop(price, None)

    def _paired(self, update: DepthUpdate) -> list[tuple[DepthLevel | DepthChange, dict[int, int]]]:
        return [
            *((level, self.bids) for level in update.changes.bids),
            *((level, self.asks) for level in update.changes.asks),
        ]

    @property
    def best_bid(self) -> int | None:
        """Highest non-empty bid price, or None on an empty side."""
        return max(self.bids) if self.bids else None

    @property
    def best_ask(self) -> int | None:
        """Lowest non-empty ask price, or None on an empty side."""
        return min(self.asks) if self.asks else None


# ---------------------------------------------------------------------------
# Bar / Candle models
# ---------------------------------------------------------------------------


@dataclass
class Bar:
    time: int
    open: str
    high: str
    low: str
    close: str
    volume: str

    @classmethod
    def from_dict(cls, d: dict) -> Bar:
        return cls(
            time=int(d.get("time", 0)),
            open=str(d.get("open", "0")),
            high=str(d.get("high", "0")),
            low=str(d.get("low", "0")),
            close=str(d.get("close", "0")),
            volume=str(d.get("volume", "0")),
        )


# ---------------------------------------------------------------------------
# Action request models
# ---------------------------------------------------------------------------


@dataclass
class ActionsResponse:
    tx_id: Id | None = None
    orders: list[Order] | None = None
    message: str | None = None
    reason: str | None = None
    receipts: list | None = None
    code: int | None = None

    @classmethod
    def from_dict(cls, d: dict) -> ActionsResponse:
        orders = None
        if d.get("orders"):
            orders = [Order.from_dict(o) for o in d["orders"]]
        return cls(
            tx_id=_parse_id(d.get("tx_id")),
            orders=orders,
            message=d.get("message"),
            reason=d.get("reason"),
            receipts=d.get("receipts"),
            code=d.get("code"),
        )

    @property
    def success(self) -> bool:
        return self.tx_id is not None


# ---------------------------------------------------------------------------
# Action models (typed inputs for batch_actions)
# ---------------------------------------------------------------------------


@dataclass
class CreateOrderAction:
    """Create a new order (pre-scaled values for batch_actions)."""

    side: OrderSide
    price: str  # pre-scaled chain integer as string
    quantity: str  # pre-scaled chain integer as string
    order_type: OrderType | LimitOrder | BoundedMarketOrder = OrderType.SPOT

    def to_dict(self) -> dict:
        if self.order_type in (OrderType.TURBO_SHARED_SPOT, OrderType.TURBO_SHARED_POST_ONLY):
            raise ValueError("Use create_shared_order() for Turbo shared orders")
        ot: Any
        if isinstance(self.order_type, LimitOrder):
            lo = self.order_type
            ts = lo.timestamp if lo.timestamp is not None else int(time.time())
            limit_price = lo.price.value if isinstance(lo.price, ChainInt) else int(lo.price)
            ot = {"Limit": [str(limit_price), str(ts)]}
        elif isinstance(self.order_type, BoundedMarketOrder):
            bm = self.order_type
            max_price = (
                bm.max_price.value if isinstance(bm.max_price, ChainInt) else int(bm.max_price)
            )
            min_price = (
                bm.min_price.value if isinstance(bm.min_price, ChainInt) else int(bm.min_price)
            )
            ot = {
                "BoundedMarket": {
                    "max_price": str(max_price),
                    "min_price": str(min_price),
                }
            }
        else:
            ot = self.order_type.value
        return {
            "CreateOrder": {
                "side": self.side.value,
                "price": self.price,
                "quantity": self.quantity,
                "order_type": ot,
            }
        }


@dataclass
class CreateSharedOrderAction:
    """Place a shared Spot or PostOnly order."""

    side: OrderSide
    price: str
    quantity: str
    order_type: OrderType = OrderType.POST_ONLY

    def to_dict(self) -> dict:
        if self.order_type not in (OrderType.SPOT, OrderType.POST_ONLY):
            raise ValueError("shared order type must be Spot or PostOnly")
        data = {
            "side": self.side.value,
            "price": self.price,
            "quantity": self.quantity,
        }
        if self.order_type is OrderType.SPOT:
            data["order_type"] = self.order_type.value
        return {"CreateSharedOrder": data}


@dataclass
class ExecuteTurboOrdersAction:
    """Execute a resting order against available Turbo orders."""

    source_order_id: Id
    max_base_quantity: str
    max_fills: int

    def to_dict(self) -> dict:
        order_id = Id(str(self.source_order_id))
        if len(order_id) != 66:
            raise ValueError("source_order_id must be a 32-byte hex ID")
        quantity = int(self.max_base_quantity)
        if (
            not 0 < quantity < 2**64
            or not isinstance(self.max_fills, int)
            or isinstance(self.max_fills, bool)
            or not 0 < self.max_fills < 2**64
        ):
            raise ValueError("max_base_quantity and max_fills must be positive u64 values")
        return {
            "ExecuteTurboOrders": {
                "source_order_id": str(order_id),
                "max_base_quantity": str(quantity),
                "max_fills": str(self.max_fills),
            }
        }


@dataclass
class CancelOrderAction:
    """Cancel an existing order."""

    order_id: Id

    def to_dict(self) -> dict:
        return {"CancelOrder": {"order_id": self.order_id}}


@dataclass
class SettleBalanceAction:
    """Settle balance to an identity.

    Accepts an ``Identity`` (``AddressIdentity`` / ``ContractIdentity``)
    or an ``Id`` which is auto-wrapped as ``ContractIdentity``.
    """

    to: Identity | Id

    def to_dict(self) -> dict:
        if isinstance(self.to, Identity):
            return {"SettleBalance": {"to": self.to.to_dict()}}
        return {"SettleBalance": {"to": {"ContractId": str(self.to)}}}


@dataclass
class RegisterRefererAction:
    """Register a referer.

    Accepts an ``Identity`` (``AddressIdentity`` / ``ContractIdentity``)
    or an ``Id`` which is auto-wrapped as ``ContractIdentity``.
    """

    to: Identity | Id

    def to_dict(self) -> dict:
        if isinstance(self.to, Identity):
            return {"RegisterReferer": {"to": self.to.to_dict()}}
        return {"RegisterReferer": {"to": {"ContractId": str(self.to)}}}


Action = (
    CreateOrderAction
    | CreateSharedOrderAction
    | ExecuteTurboOrdersAction
    | CancelOrderAction
    | SettleBalanceAction
    | RegisterRefererAction
)


@dataclass
class CreateOrderRequestAction:
    """High-level create-order action (human values or ChainInt raw values)."""

    side: OrderSide
    price: NumericInput
    quantity: NumericInput
    order_type: OrderType | LimitOrder | BoundedMarketOrder = OrderType.SPOT


@dataclass
class CreateSharedOrderRequestAction:
    """High-level shared order (human values or ChainInt raw values)."""

    side: OrderSide
    price: NumericInput
    quantity: NumericInput
    order_type: OrderType = OrderType.POST_ONLY


@dataclass
class ExecuteTurboOrdersRequestAction:
    """Execute a resting order with a human or raw base-quantity bound."""

    source_order_id: Id | str
    max_base_quantity: NumericInput
    max_fills: int = 1


@dataclass
class CancelOrderRequestAction:
    """High-level cancel-order action."""

    order_id: Id | str


@dataclass
class SettleBalanceRequestAction:
    """High-level settle-balance action (target inferred from active session)."""

    pass


UserAction = (
    CreateOrderRequestAction
    | CreateSharedOrderRequestAction
    | ExecuteTurboOrdersRequestAction
    | CancelOrderRequestAction
    | SettleBalanceRequestAction
)


@dataclass
class MarketActionGroup:
    """High-level action group addressed by market symbol/id/model."""

    market: str | Market
    actions: list[UserAction]


@dataclass
class MarketActions:
    """Group of actions for a specific market."""

    market_id: str
    actions: list[Action]

    def to_dict(self) -> dict:
        return {
            "market_id": self.market_id,
            "actions": [a.to_dict() for a in self.actions],
        }


# ---------------------------------------------------------------------------
# Aggregated models
# ---------------------------------------------------------------------------


@dataclass
class AggregatedAsset:
    id: Id
    symbol: str
    name: str

    @classmethod
    def from_dict(cls, d: dict) -> AggregatedAsset:
        return cls(
            id=Id(d.get("id", "")),
            symbol=d.get("symbol", ""),
            name=d.get("name", ""),
        )


@dataclass
class MarketSummary:
    market_id: Id
    data: dict

    @classmethod
    def from_dict(cls, d: dict) -> MarketSummary:
        return cls(market_id=Id(d.get("market_id", "")), data=d)


@dataclass
class MarketTicker:
    market_id: Id
    data: dict

    @classmethod
    def from_dict(cls, d: dict) -> MarketTicker:
        return cls(market_id=Id(d.get("market_id", "")), data=d)


# ---------------------------------------------------------------------------
# WebSocket subscription models
# ---------------------------------------------------------------------------


@dataclass
class OrderUpdate:
    orders: list[Order]
    onchain_timestamp: str | None = None
    seen_timestamp: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> OrderUpdate:
        return cls(
            orders=[Order.from_dict(o) for o in d.get("orders", [])],
            onchain_timestamp=d.get("onchain_timestamp"),
            seen_timestamp=d.get("seen_timestamp"),
        )


@dataclass
class TradeUpdate:
    trades: list[Trade]
    market_id: Id
    onchain_timestamp: str | None = None
    seen_timestamp: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> TradeUpdate:
        return cls(
            trades=[Trade.from_dict(t) for t in d.get("trades", [])],
            market_id=Id(d.get("market_id", "")),
            onchain_timestamp=d.get("onchain_timestamp"),
            seen_timestamp=d.get("seen_timestamp"),
        )


@dataclass
class BalanceUpdate:
    balance: list[dict]
    onchain_timestamp: str | None = None
    seen_timestamp: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> BalanceUpdate:
        return cls(
            balance=d.get("balance", []),
            onchain_timestamp=d.get("onchain_timestamp"),
            seen_timestamp=d.get("seen_timestamp"),
        )


@dataclass
class NonceUpdate:
    contract_id: Id
    nonce: str
    onchain_timestamp: str | None = None
    seen_timestamp: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> NonceUpdate:
        return cls(
            contract_id=Id(d.get("contract_id", "")),
            nonce=d.get("nonce", "0"),
            onchain_timestamp=d.get("onchain_timestamp"),
            seen_timestamp=d.get("seen_timestamp"),
        )


# ---------------------------------------------------------------------------
# Withdraw models
# ---------------------------------------------------------------------------


@dataclass
class WithdrawResponse:
    tx_id: Id | None = None
    message: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> WithdrawResponse:
        return cls(tx_id=_parse_id(d.get("tx_id")), message=d.get("message"))

    @property
    def success(self) -> bool:
        return self.tx_id is not None


# ---------------------------------------------------------------------------
# Whitelist models
# ---------------------------------------------------------------------------


@dataclass
class WhitelistResponse:
    success: bool
    trade_account: str
    already_whitelisted: bool = False

    @classmethod
    def from_dict(cls, d: dict) -> WhitelistResponse:
        return cls(
            success=d.get("success", False),
            trade_account=d.get("tradeAccount", ""),
            already_whitelisted=d.get("alreadyWhitelisted", False),
        )


@dataclass
class ReferralInfo:
    valid: bool
    owner_address: str | None = None
    is_active: bool | None = None

    @classmethod
    def from_dict(cls, d: dict) -> ReferralInfo:
        return cls(
            valid=d.get("valid", False),
            owner_address=d.get("ownerAddress"),
            is_active=d.get("isActive"),
        )


@dataclass
class FaucetResponse:
    message: str | None = None
    error: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> FaucetResponse:
        return cls(message=d.get("message"), error=d.get("error"))

    @property
    def success(self) -> bool:
        return self.error is None and self.message is not None
