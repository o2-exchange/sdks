"""Tests for the Turbo Instant Pro market catalog (``?instant_pro=true``)."""

from __future__ import annotations

from dataclasses import asdict
from unittest.mock import AsyncMock

import pytest

from o2_sdk import Id, MarginPool, Market, MarketsResponse, O2Client, O2Error, TurboMarket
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
