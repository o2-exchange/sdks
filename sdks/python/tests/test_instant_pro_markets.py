"""Tests for the Turbo Instant Pro market catalog (``?instant_pro=true``)."""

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
PAIR = "FUEL/USDC"
IPRO_QUERY = {"instant_pro": "true"}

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


async def _catalog_request(method, path, *, params=None):
    assert (method, path) == ("GET", "/v1/markets")
    return IPRO if params == IPRO_QUERY else CANONICAL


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
    assert ipro.paper is True  # deprecated alias
    assert asdict(ipro)["instant_pro"] is True

    # The pre-#2921 ``paper`` row flag is not Instant Pro.
    assert Market.from_dict(_row(MARKET_ID, CANONICAL_BOOK, paper=True)).instant_pro is False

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


@pytest.mark.parametrize("kwargs", [{"instant_pro": True}, {"paper": True}])
async def test_instant_pro_catalog_sends_instant_pro_query(api, kwargs):
    resp = await api.get_markets(**kwargs)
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


async def test_instant_pro_catalog_rejects_legacy_paper_rows(api):
    # Rows flagged only with the pre-#2921 ``paper`` key are not accepted.
    api._request.side_effect = None
    api._request.return_value = {
        "chain_id": "0x0",
        "markets": [_row(IPRO_MARKET_ID, IPRO_BOOK, paper=True)],
    }
    with pytest.raises(O2Error, match="Instant Pro market catalog"):
        await api.get_markets(instant_pro=True)


async def test_instant_pro_catalog_accepts_empty_list(api):
    api._request.side_effect = None
    api._request.return_value = {"chain_id": "0x0", "markets": []}
    assert (await api.get_markets(instant_pro=True)).markets == []


@pytest.mark.parametrize("kwargs", [{"instant_pro": True}, {"paper": True}])
async def test_instant_pro_and_turbo_are_mutually_exclusive(api, kwargs):
    with pytest.raises(ValueError, match="not both"):
        await api.get_markets(turbo=True, **kwargs)
    api._request.assert_not_awaited()


@pytest.fixture(params=["instant_pro_markets", "paper_markets"])
async def ipro_client(monkeypatch, request):
    async with O2Client(**{request.param: True}) as client:
        monkeypatch.setattr(client.api, "_request", AsyncMock(side_effect=_catalog_request))
        yield client


async def test_instant_pro_client_resolves_markets_from_instant_pro_catalog(ipro_client):
    client = ipro_client
    market = await client.get_market(PAIR)
    assert (market.market_id, market.contract_id, market.instant_pro) == (
        IPRO_MARKET_ID,
        IPRO_BOOK,
        True,
    )
    assert [m.contract_id for m in await client.get_markets()] == [IPRO_BOOK]
    assert (await client._resolve_trading_market(market)).contract_id == IPRO_BOOK
    assert (await client._resolve_trading_market(PAIR)).contract_id == IPRO_BOOK
    client.api._request.assert_awaited_once_with("GET", "/v1/markets", params=IPRO_QUERY)


async def test_instant_pro_client_rejects_canonical_market_objects(ipro_client):
    canonical = Market.from_dict(_row(MARKET_ID, CANONICAL_BOOK))
    with pytest.raises(O2Error, match="Trading market unavailable"):
        await ipro_client._resolve_trading_market(canonical)


async def test_instant_pro_client_has_no_turbo_catalog(ipro_client):
    with pytest.raises(ValueError, match="no Turbo sidecar"):
        await ipro_client.get_markets(turbo=True)
    with pytest.raises(ValueError, match="no Turbo sidecar"):
        await ipro_client.get_market(PAIR, turbo=True)
    ipro_client.api._request.assert_not_awaited()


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


@pytest.mark.parametrize("as_object", [False, True], ids=["symbol", "market_object"])
async def test_pro_session_accepts_pro_market_symbol_or_object(ipro_client, monkeypatch, as_object):
    mocks = _session_client(ipro_client, monkeypatch)
    market = await ipro_client.get_market(PAIR) if as_object else PAIR
    session = await ipro_client.create_session(ipro_client.generate_wallet(), [market])
    assert session.contract_ids == [IPRO_BOOK]
    (_, request), _ = mocks["create_session"].await_args
    assert request["contract_ids"] == [IPRO_BOOK]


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

    async def request(method, path, *, params=None):
        assert (method, path, params) == ("GET", "/v1/markets", IPRO_QUERY)
        return catalog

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
@pytest.mark.parametrize("bad", ["regular", "primary_quoted"])
async def test_pro_trading_methods_reject_non_pro_market_objects(
    ipro_client_with_primary_quoted, monkeypatch, call, bad
):
    client = ipro_client_with_primary_quoted
    mocks = _session_client(client, monkeypatch)
    market = REGULAR if bad == "regular" else await client.get_market("ipBTC/USDC")
    with pytest.raises(O2Error):
        await call(client, market, _session())
    _assert_no_side_effects(mocks)
