"""Tests for the Turbo Instant Pro market catalogs.

``?instant_pro=true`` lists the Instant Pro books; ``?instant_pro=true&turbo=true``
lists their Turbo sidecars (fuel-o2#2947). As with regular Turbo, market makers
post shared quotes on the canonical book and Instant Pro users trade on the sidecar.
"""

from __future__ import annotations

from dataclasses import asdict
from unittest.mock import AsyncMock

import pytest

from o2_sdk import (
    AddressIdentity,
    Id,
    MarginPool,
    Market,
    MarketActions,
    MarketsResponse,
    O2Client,
    O2Error,
    OrderSide,
    SessionInfo,
    TurboMarket,
)
from o2_sdk.api import O2Api
from o2_sdk.config import Network, get_config

MARKET_ID = Id("01" * 32)
CANONICAL_BOOK = Id("02" * 32)
IPRO_MARKET_ID = Id("0c" * 32)
IPRO_BOOK = Id("0d" * 32)
IPRO_SIDECAR = Id("1d" * 32)
PAIR = "FUEL/USDC"
IPRO_QUERY = {"instant_pro": "true"}
IPRO_TURBO_QUERY = {"instant_pro": "true", "turbo": "true"}

# Shape of ``margin_pools`` as served by o2-api (fuel-o2#2921).
PRIMARY_POOL = {
    "pool_id": "0x" + "a1" * 32,
    "accounts_registry_id": "0x" + "a2" * 32,
    "margin_oracle_id": "0x" + "a3" * 32,
    "price_feed_id": "0x" + "a4" * 32,
    "collateral_asset_id": "0x" + "a5" * 32,
    "collateral_decimals": 9,
    "primary": True,
}
IPRO_POOL = {
    "pool_id": "0x" + "b1" * 32,
    "accounts_registry_id": "0x" + "b2" * 32,
    "margin_oracle_id": "0x" + "b3" * 32,
    "price_feed_id": "0x" + "a4" * 32,
    "collateral_asset_id": "0x" + "08" * 32,
    "collateral_decimals": 9,
    "primary": False,
}


def _row(market_id: str, contract_id: str, **extra: object) -> dict:
    return {
        "market_id": market_id,
        "contract_id": contract_id,
        "min_order": "1000",
        "base": {"symbol": "FUEL", "asset": Id("07" * 32), "decimals": 6, "max_precision": 6},
        "quote": {"symbol": "USDC", "asset": Id("08" * 32), "decimals": 6, "max_precision": 6},
        **extra,
    }


POOLS = [PRIMARY_POOL, IPRO_POOL]
CANONICAL = {"chain_id": "0x0", "markets": [_row(MARKET_ID, CANONICAL_BOOK)], "margin_pools": POOLS}
IPRO = {
    "chain_id": "0x0",
    "markets": [_row(IPRO_MARKET_ID, IPRO_BOOK, instant_pro=True)],
    "margin_pools": POOLS,
}


def _sidecar_row(row: dict, sidecar: str) -> dict:
    """The ``?instant_pro=true&turbo=true`` row for an Instant Pro book."""
    return {
        **row,
        "contract_id": sidecar,
        "canonical_contract_id": row["contract_id"],
        "turbo": True,
    }


def _sidecar_catalog(catalog: dict, sidecars: dict[str, str]) -> dict:
    return {
        **catalog,
        "markets": [_sidecar_row(m, sidecars[m["contract_id"]]) for m in catalog["markets"]],
    }


IPRO_TURBO = _sidecar_catalog(IPRO, {IPRO_BOOK: IPRO_SIDECAR})


async def _catalog_request(method, path, *, params=None):
    assert (method, path) == ("GET", "/v1/markets")
    return {None: CANONICAL, str(IPRO_QUERY): IPRO, str(IPRO_TURBO_QUERY): IPRO_TURBO}[
        None if params is None else str(params)
    ]


@pytest.fixture
async def api(monkeypatch):
    api = O2Api(get_config(Network.TESTNET))
    monkeypatch.setattr(api, "_request", AsyncMock(side_effect=_catalog_request))
    yield api
    await api.close()


def test_market_instant_pro_flag_defaults_false_and_parses_true():
    canonical = Market.from_dict(_row(MARKET_ID, CANONICAL_BOOK))
    assert canonical.instant_pro is False
    assert Market.from_dict(_row(MARKET_ID, CANONICAL_BOOK, instant_pro=False)).instant_pro is False
    ipro = Market.from_dict(_row(IPRO_MARKET_ID, IPRO_BOOK, instant_pro=True))
    assert type(ipro) is Market
    assert ipro.instant_pro is True
    assert asdict(ipro)["instant_pro"] is True

    sidecar = Market.from_dict(
        _row(MARKET_ID, Id("03" * 32), turbo=True, canonical_contract_id=CANONICAL_BOOK)
    )
    assert isinstance(sidecar, TurboMarket)
    assert sidecar.instant_pro is False


def test_markets_response_parses_margin_pools():
    resp = MarketsResponse.from_dict(IPRO)
    assert resp.margin_pools == [
        MarginPool(
            pool_id=Id(PRIMARY_POOL["pool_id"]),
            accounts_registry_id=Id(PRIMARY_POOL["accounts_registry_id"]),
            margin_oracle_id=Id(PRIMARY_POOL["margin_oracle_id"]),
            price_feed_id=Id(PRIMARY_POOL["price_feed_id"]),
            collateral_asset_id=Id(PRIMARY_POOL["collateral_asset_id"]),
            collateral_decimals=9,
            primary=True,
        ),
        MarginPool(
            pool_id=Id(IPRO_POOL["pool_id"]),
            accounts_registry_id=Id(IPRO_POOL["accounts_registry_id"]),
            margin_oracle_id=Id(IPRO_POOL["margin_oracle_id"]),
            price_feed_id=Id(IPRO_POOL["price_feed_id"]),
            collateral_asset_id=Id(IPRO_POOL["collateral_asset_id"]),
            collateral_decimals=9,
            primary=False,
        ),
    ]
    # The Instant Pro pool's collateral is the book's quote asset.
    (ipro_pool,) = [p for p in resp.margin_pools if not p.primary]
    assert ipro_pool.collateral_asset_id == resp.markets[0].quote.asset


def test_margin_pool_tolerates_missing_fields():
    pool = MarginPool.from_dict({"pool_id": IPRO_POOL["pool_id"]})
    assert pool.pool_id == Id(IPRO_POOL["pool_id"])
    assert pool.price_feed_id == Id("00" * 32)
    assert (pool.collateral_decimals, pool.primary) == (0, False)


@pytest.mark.parametrize("pools", [None, []])
def test_markets_response_without_margin_pools(pools):
    payload = {"chain_id": "0x0", "markets": []}
    if pools is not None:
        payload["margin_pools"] = pools
    assert MarketsResponse.from_dict(payload).margin_pools == []


async def test_default_catalog_request_is_unchanged(api):
    resp = await api.get_markets()
    api._request.assert_awaited_once_with("GET", "/v1/markets")
    assert [m.instant_pro for m in resp.markets] == [False]


async def test_instant_pro_catalog_sends_instant_pro_query(api):
    resp = await api.get_markets(instant_pro=True)
    api._request.assert_awaited_once_with("GET", "/v1/markets", params=IPRO_QUERY)
    assert [(m.contract_id, m.instant_pro) for m in resp.markets] == [(IPRO_BOOK, True)]
    assert [p.primary for p in resp.margin_pools] == [True, False]


async def test_instant_pro_catalog_rejects_api_without_instant_pro_support(api):
    # An o2-api without Instant Pro support ignores ?instant_pro=true and
    # returns the canonical list; trading it from an Instant Pro caller must
    # fail, not proceed.
    api._request.side_effect = None
    api._request.return_value = CANONICAL
    with pytest.raises(O2Error, match="Instant Pro market catalog"):
        await api.get_markets(instant_pro=True)


async def test_instant_pro_catalog_accepts_empty_list(api):
    api._request.side_effect = None
    api._request.return_value = {"chain_id": "0x0", "markets": []}
    assert (await api.get_markets(instant_pro=True)).markets == []


async def test_instant_pro_sidecar_catalog_sends_both_flags(api):
    resp = await api.get_markets(instant_pro=True, turbo=True)
    api._request.assert_awaited_once_with("GET", "/v1/markets", params=IPRO_TURBO_QUERY)
    (market,) = resp.markets
    assert isinstance(market, TurboMarket)
    assert (market.contract_id, market.canonical_contract_id, market.instant_pro) == (
        IPRO_SIDECAR,
        IPRO_BOOK,
        True,
    )
    assert [p.primary for p in resp.margin_pools] == [True, False]


@pytest.mark.parametrize("catalog", [IPRO, CANONICAL], ids=["canonical_ipro_rows", "regular_rows"])
async def test_instant_pro_sidecar_catalog_rejects_non_sidecar_rows(api, catalog):
    api._request.side_effect = None
    api._request.return_value = catalog
    with pytest.raises(O2Error, match="Instant Pro sidecar market catalog"):
        await api.get_markets(instant_pro=True, turbo=True)


@pytest.fixture
async def ipro_client(monkeypatch):
    async with O2Client(instant_pro_markets=True) as client:
        monkeypatch.setattr(client.api, "_request", AsyncMock(side_effect=_catalog_request))
        yield client


async def test_instant_pro_client_lists_books_and_sidecars(ipro_client):
    client = ipro_client
    market = await client.get_market(PAIR)
    assert (market.market_id, market.contract_id, market.instant_pro) == (
        IPRO_MARKET_ID,
        IPRO_BOOK,
        True,
    )
    assert [m.contract_id for m in await client.get_markets()] == [IPRO_BOOK]
    sidecar = await client.get_market(PAIR, turbo=True)
    assert isinstance(sidecar, TurboMarket)
    assert (sidecar.contract_id, sidecar.canonical_contract_id) == (IPRO_SIDECAR, IPRO_BOOK)
    assert [m.contract_id for m in await client.get_markets(turbo=True)] == [IPRO_SIDECAR]


@pytest.mark.parametrize("market", ["symbol", "book_object", "market_id"])
async def test_instant_pro_client_trades_the_canonical_book(ipro_client, market):
    # Market makers post shared quotes on the canonical Instant Pro book.
    client = ipro_client
    target = {
        "symbol": PAIR,
        "book_object": await client.get_market(PAIR),
        "market_id": IPRO_MARKET_ID,
    }[market]
    selected = await client._resolve_trading_market(target)
    assert not isinstance(selected, TurboMarket)
    assert selected.contract_id == IPRO_BOOK


async def test_instant_pro_client_trades_the_sidecar(ipro_client):
    # Instant Pro users trade on the sidecar.
    sidecar = await ipro_client.get_market(PAIR, turbo=True)
    selected = await ipro_client._resolve_trading_market(sidecar)
    assert isinstance(selected, TurboMarket)
    assert selected.contract_id == IPRO_SIDECAR
    ipro_client.api._request.assert_any_await("GET", "/v1/markets", params=IPRO_TURBO_QUERY)


async def test_instant_pro_client_rejects_canonical_market_objects(ipro_client):
    canonical = Market.from_dict(_row(MARKET_ID, CANONICAL_BOOK))
    with pytest.raises(O2Error, match="Trading market unavailable"):
        await ipro_client._resolve_trading_market(canonical)


async def test_instant_pro_client_rejects_regular_turbo_sidecar(ipro_client):
    regular = TurboMarket.from_dict(
        {**_row(MARKET_ID, Id("2d" * 32)), "canonical_contract_id": CANONICAL_BOOK, "turbo": True}
    )
    with pytest.raises(O2Error, match="Trading market unavailable"):
        await ipro_client._resolve_trading_market(regular)


async def test_default_client_never_requests_instant_pro_catalog(monkeypatch):
    async with O2Client() as client:
        monkeypatch.setattr(client.api, "_request", AsyncMock(side_effect=_catalog_request))
        assert (await client.get_market(PAIR)).contract_id == CANONICAL_BOOK
        client.api._request.assert_awaited_once_with("GET", "/v1/markets")


# ---------------------------------------------------------------------------
# A Pro client validates every market it is about to sign for: symbols and
# ``Market`` objects alike, before any network side effect.
# ---------------------------------------------------------------------------

TRADE_ACCOUNT = "0x" + "11" * 32
REGULAR = Market.from_dict(_row(MARKET_ID, CANONICAL_BOOK))
# Flagged instant_pro, listed in the Pro catalog, but quoted in the primary
# pool's collateral: the MM's pool rule rejects it, so the SDK must too.
PRIMARY_QUOTED_ID = Id("0e" * 32)
PRIMARY_QUOTED_BOOK = Id("0f" * 32)
PRIMARY_QUOTED_SIDECAR = Id("1f" * 32)


def _primary_quoted_row() -> dict:
    row = _row(PRIMARY_QUOTED_ID, PRIMARY_QUOTED_BOOK, instant_pro=True)
    row["base"] = {**row["base"], "symbol": "ipBTC", "asset": Id("09" * 32)}
    row["quote"] = {**row["quote"], "asset": Id(PRIMARY_POOL["collateral_asset_id"])}
    return row


def _session_client(client: O2Client, monkeypatch) -> dict[str, AsyncMock]:
    account = type("Account", (), {"exists": True, "trade_account_id": TRADE_ACCOUNT, "nonce": 5})()

    async def fake_create_session(_owner: str, request: dict):
        return type(
            "SessionResp",
            (),
            {
                "session_id": AddressIdentity("0x" + "aa" * 32),
                "trade_account_id": TRADE_ACCOUNT,
                "contract_ids": request["contract_ids"],
                "session_expiry": "9999999999",
            },
        )()

    mocks = {
        "get_account": AsyncMock(return_value=account),
        "create_session": AsyncMock(side_effect=fake_create_session),
        "get_orders": AsyncMock(),
        "submit_actions": AsyncMock(),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(client.api, name, mock)
    return mocks


def _assert_no_side_effects(mocks: dict[str, AsyncMock]) -> None:
    for name, mock in mocks.items():
        assert not mock.await_count, f"{name} was called on a rejected market"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("symbol", IPRO_BOOK), ("book_object", IPRO_BOOK), ("sidecar_object", IPRO_SIDECAR)],
)
async def test_pro_session_accepts_pro_book_or_sidecar(ipro_client, monkeypatch, kind, expected):
    mocks = _session_client(ipro_client, monkeypatch)
    market = {
        "symbol": PAIR,
        "book_object": await ipro_client.get_market(PAIR),
        "sidecar_object": await ipro_client.get_market(PAIR, turbo=True),
    }[kind]
    session = await ipro_client.create_session(ipro_client.generate_wallet(), [market])
    assert session.contract_ids == [expected]
    (_, request), _ = mocks["create_session"].await_args
    assert request["contract_ids"] == [expected]


@pytest.mark.parametrize(
    "market",
    [REGULAR, MARKET_ID, CANONICAL_BOOK],
    ids=["regular_market_object", "regular_market_id", "regular_contract_id"],
)
async def test_pro_session_rejects_regular_market_without_side_effects(
    ipro_client, monkeypatch, market
):
    mocks = _session_client(ipro_client, monkeypatch)
    with pytest.raises(O2Error):
        await ipro_client.create_session(ipro_client.generate_wallet(), [PAIR, market])
    _assert_no_side_effects(mocks)


async def test_pro_session_rejects_regular_symbol(ipro_client, monkeypatch):
    # The Pro catalog has no fUNI/fUSDC row, so the regular symbol is unknown.
    mocks = _session_client(ipro_client, monkeypatch)
    with pytest.raises(O2Error, match="Market not found: fUNI/fUSDC"):
        await ipro_client.create_session(ipro_client.generate_wallet(), ["fUNI/fUSDC"])
    _assert_no_side_effects(mocks)


async def test_pro_session_rejects_forged_instant_pro_flag(ipro_client, monkeypatch):
    # Setting instant_pro on a regular market object does not get it past the
    # catalog: the book is not listed there.
    mocks = _session_client(ipro_client, monkeypatch)
    forged = Market.from_dict(_row(MARKET_ID, CANONICAL_BOOK, instant_pro=True))
    with pytest.raises(O2Error, match="Trading market unavailable"):
        await ipro_client.create_session(ipro_client.generate_wallet(), [forged])
    _assert_no_side_effects(mocks)


@pytest.fixture
async def ipro_client_with_primary_quoted(monkeypatch):
    catalog = {**IPRO, "markets": [*IPRO["markets"], _primary_quoted_row()]}
    sidecars = _sidecar_catalog(
        catalog, {IPRO_BOOK: IPRO_SIDECAR, PRIMARY_QUOTED_BOOK: PRIMARY_QUOTED_SIDECAR}
    )

    async def request(method, path, *, params=None):
        assert (method, path) == ("GET", "/v1/markets")
        assert params in (IPRO_QUERY, IPRO_TURBO_QUERY)
        return sidecars if params == IPRO_TURBO_QUERY else catalog

    async with O2Client(instant_pro_markets=True) as client:
        monkeypatch.setattr(client.api, "_request", AsyncMock(side_effect=request))
        yield client


@pytest.mark.parametrize("as_object", [False, True], ids=["symbol", "market_object"])
async def test_pro_session_rejects_book_quoted_in_primary_pool(
    ipro_client_with_primary_quoted, monkeypatch, as_object
):
    client = ipro_client_with_primary_quoted
    mocks = _session_client(client, monkeypatch)
    market = await client.get_market("ipBTC/USDC") if as_object else "ipBTC/USDC"
    with pytest.raises(O2Error, match="not a Turbo Instant Pro market"):
        await client.create_session(client.generate_wallet(), [market])
    _assert_no_side_effects(mocks)


async def test_pro_session_rejects_when_no_instant_pro_pool_is_listed(monkeypatch):
    catalog = {**IPRO, "margin_pools": [PRIMARY_POOL]}

    async def request(method, path, *, params=None):
        return catalog

    async with O2Client(instant_pro_markets=True) as client:
        monkeypatch.setattr(client.api, "_request", AsyncMock(side_effect=request))
        mocks = _session_client(client, monkeypatch)
        with pytest.raises(O2Error, match="not a Turbo Instant Pro market"):
            await client.create_session(client.generate_wallet(), [PAIR])
        _assert_no_side_effects(mocks)


async def test_default_client_rejects_pro_market_object(monkeypatch):
    pro = Market.from_dict(_row(IPRO_MARKET_ID, IPRO_BOOK, instant_pro=True))
    async with O2Client() as client:
        monkeypatch.setattr(client.api, "_request", AsyncMock(side_effect=_catalog_request))
        mocks = _session_client(client, monkeypatch)
        with pytest.raises(O2Error, match="Trading market unavailable"):
            await client.create_session(client.generate_wallet(), [pro])
        _assert_no_side_effects(mocks)


def _session() -> SessionInfo:
    return SessionInfo(
        session_id=AddressIdentity("0x" + "aa" * 32),
        trade_account_id=TRADE_ACCOUNT,
        contract_ids=[IPRO_BOOK],
        session_expiry="9999999999",
        session_private_key=bytes.fromhex("01" * 32),
        owner_address="0x" + "22" * 32,
        nonce=1,
    )


@pytest.mark.parametrize(
    "call",
    [
        lambda c, m, s: c.create_order(m, OrderSide.BUY, "1", "1", session=s),
        lambda c, m, s: c.cancel_order("0x" + "33" * 32, market=m, session=s),
        lambda c, m, s: c.cancel_order("0x" + "33" * 32, market_id=m.market_id, session=s),
        lambda c, m, s: c.cancel_all_orders(m, session=s),
        lambda c, m, s: c.settle_balance(m, session=s),
        lambda c, m, s: c.batch_actions([c.actions_for(m).settle_balance().build()], session=s),
        lambda c, m, s: c.batch_actions(
            [MarketActions(market_id=m.market_id, actions=[])], session=s
        ),
    ],
    ids=[
        "create_order",
        "cancel_order",
        "cancel_order_by_id",
        "cancel_all_orders",
        "settle_balance",
        "batch_actions_group",
        "batch_actions_raw",
    ],
)
@pytest.mark.parametrize("bad", ["regular", "primary_quoted", "primary_quoted_sidecar"])
async def test_pro_trading_methods_reject_non_pro_market_objects(
    ipro_client_with_primary_quoted, monkeypatch, call, bad
):
    client = ipro_client_with_primary_quoted
    mocks = _session_client(client, monkeypatch)
    market = {
        "regular": REGULAR,
        "primary_quoted": await client.get_market("ipBTC/USDC"),
        "primary_quoted_sidecar": await client.get_market("ipBTC/USDC", turbo=True),
    }[bad]
    # cancel_order(market_id=...) refuses a TurboMarket with ValueError.
    with pytest.raises((O2Error, ValueError)):
        await call(client, market, _session())
    _assert_no_side_effects(mocks)
