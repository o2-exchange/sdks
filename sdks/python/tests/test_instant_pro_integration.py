"""Read-only smoke test: list live Turbo Instant Pro markets.

Run manually against testnet (no keys, no orders, no funds)::

    pytest tests/test_instant_pro_integration.py -m integration -v -s

``O2_NETWORK`` selects the network (default ``testnet``).
"""

import os

import pytest

from o2_sdk import Network, O2Client

pytestmark = pytest.mark.integration


def _same_id(left: object, right: object) -> bool:
    return str(left).removeprefix("0x").lower() == str(right).removeprefix("0x").lower()


async def test_list_instant_pro_markets():
    network = Network(os.environ.get("O2_NETWORK", Network.TESTNET.value))
    async with O2Client(network=network, instant_pro_markets=True) as client:
        catalog = await client.api.get_markets(instant_pro=True)
        default = await client.api.get_markets()

    ipro_pools = [p for p in catalog.margin_pools if not p.primary]
    print(f"\n{network.value}: {len(catalog.markets)} Instant Pro market(s)")
    for m in catalog.markets:
        print(
            f"  {m.pair} market_id={m.market_id} contract_id={m.contract_id} "
            f"base_decimals={m.base.decimals} quote_decimals={m.quote.decimals} "
            f"quote_asset={m.quote.asset} min_order={m.min_order}"
        )
    for p in catalog.margin_pools:
        print(
            f"  pool primary={p.primary} pool_id={p.pool_id} "
            f"registry={p.accounts_registry_id} oracle={p.margin_oracle_id} "
            f"collateral={p.collateral_asset_id} decimals={p.collateral_decimals}"
        )

    assert catalog.markets, "no Instant Pro markets listed"
    assert all(m.instant_pro for m in catalog.markets)
    ipro_ids = {str(m.market_id).lower() for m in catalog.markets}
    assert not any(str(m.market_id).lower() in ipro_ids for m in default.markets), (
        "Instant Pro markets leaked into the default catalog"
    )
    assert ipro_pools, "no Instant Pro (non-primary) margin pool listed"
    for m in catalog.markets:
        assert any(_same_id(p.collateral_asset_id, m.quote.asset) for p in ipro_pools), (
            f"{m.pair} is not quoted in an Instant Pro pool's collateral"
        )
