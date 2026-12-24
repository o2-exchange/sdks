"""Unit tests for model parsing."""

from decimal import Decimal
from typing import ClassVar

import pytest

from o2_sdk.models import (
    AccountInfo,
    ActionsResponse,
    AddressIdentity,
    Balance,
    ChainInt,
    ContractIdentity,
    DepthBook,
    DepthChange,
    DepthChanges,
    DepthSnapshot,
    DepthUpdate,
    FaucetResponse,
    Id,
    Identity,
    Market,
    MarketsResponse,
    Order,
    OrderType,
    Trade,
    WhitelistResponse,
    WithdrawResponse,
)


class TestMarket:
    MARKET_JSON: ClassVar[dict] = {
        "contract_id": "0x9ad52fb8a2be1c4603dfeeb8118a922c8cfafa8f260eeb41d68ade8d442be65b",
        "market_id": "0x09c17f779eb0a7658424e48935b2bef24013766f8b3da757becb2264406f9e96",
        "maker_fee": "0",
        "taker_fee": "100",
        "min_order": "1000000000",
        "dust": "1000",
        "price_window": 0,
        "base": {
            "symbol": "FUEL",
            "asset": "0xa1b2c3d4e5f60000000000000000000000000000000000000000000000000000",
            "decimals": 9,
            "max_precision": 3,
        },
        "quote": {
            "symbol": "USDC",
            "asset": "0xf6e5d4c3b2a10000000000000000000000000000000000000000000000000000",
            "decimals": 9,
            "max_precision": 9,
        },
    }

    def test_from_dict(self):
        m = Market.from_dict(self.MARKET_JSON)
        assert isinstance(m.contract_id, Id)
        assert isinstance(m.market_id, Id)
        assert m.contract_id == self.MARKET_JSON["contract_id"]
        assert m.market_id == self.MARKET_JSON["market_id"]
        assert m.base.symbol == "FUEL"
        assert m.quote.symbol == "USDC"
        assert m.base.decimals == 9
        assert m.quote.max_precision == 9
        assert m.pair == "FUEL/USDC"

    def test_format_price(self):
        m = Market.from_dict(self.MARKET_JSON)
        assert m.format_price(100000000) == 0.1
        assert m.format_price(1000000000) == 1.0

    def test_scale_price(self):
        m = Market.from_dict(self.MARKET_JSON)
        # quote decimals=9, max_precision=9 -> truncate_factor=1
        assert m.scale_price(0.1) == 100000000
        assert m.scale_price(1.0) == 1000000000
        assert m.scale_price("0.1") == 100000000
        assert m.scale_price(Decimal("1.23456789")) == 1234567890

    def test_format_quantity(self):
        m = Market.from_dict(self.MARKET_JSON)
        assert m.format_quantity(5000000000) == 5.0

    def test_scale_quantity(self):
        m = Market.from_dict(self.MARKET_JSON)
        result = m.scale_quantity(5.0)
        assert result == 5000000000
        assert m.scale_quantity("5.0") == 5000000000
        assert m.scale_quantity(Decimal("5.123")) == 5123000000

    def test_scale_quantity_preserves_atomic_precision(self):
        m = Market.from_dict(self.MARKET_JSON)
        result = m.scale_quantity(5.1234567)
        assert result == 5123456700

    def test_scale_rejects_negative_or_invalid(self):
        m = Market.from_dict(self.MARKET_JSON)
        import pytest

        with pytest.raises(ValueError, match="non-negative"):
            m.scale_price("-1")
        with pytest.raises(ValueError, match="Invalid quantity"):
            m.scale_quantity("not-a-number")

    def test_scale_accepts_chain_int(self):
        m = Market.from_dict(self.MARKET_JSON)
        assert m.scale_price(ChainInt(100000000)) == 100000000
        assert m.scale_quantity(ChainInt(5000000000)) == 5000000000

    def test_scale_chain_int_quantity_allows_atomic_units(self):
        m = Market.from_dict(self.MARKET_JSON)
        assert m.scale_quantity(ChainInt(5000000001)) == 5000000001

    def test_validate_order_passes(self):
        m = Market.from_dict(self.MARKET_JSON)
        # price=100000000 (0.1), quantity=10000000000 (10.0)
        # (100000000 * 10000000000) / 10^9 = 1000000000 >= min_order
        # (100000000 * 10000000000) % 10^9 = 0
        m.validate_order(100000000, 10000000000)

    def test_validate_order_quote_overflow(self):
        import pytest

        with pytest.raises(ValueError, match="quote exceeds u64"):
            Market.from_dict(self.MARKET_JSON).validate_order(2_000_000_000, 1 << 63)

    def test_validate_order_min_order_fail(self):
        m = Market.from_dict(self.MARKET_JSON)
        import pytest

        with pytest.raises(ValueError, match="min_order"):
            # Too small
            m.validate_order(100000000, 1000000000)

    def test_adjust_quantity(self):
        m = Market.from_dict(self.MARKET_JSON)
        # If price * quantity is not divisible by 10^base_decimals
        adjusted = m.adjust_quantity(100000000, 10000000000)
        assert adjusted == 10000000000  # already valid

    def test_adjust_quantity_uses_fractional_price_quantum(self):
        market_json = {
            **self.MARKET_JSON,
            "base": {**self.MARKET_JSON["base"], "decimals": 1, "max_precision": 1},
            "quote": {**self.MARKET_JSON["quote"], "decimals": 1, "max_precision": 1},
        }
        m = Market.from_dict(market_json)
        assert m.adjust_quantity(6, 7) == 5


class TestMarketsResponse:
    def test_from_dict(self):
        data = {
            "books_registry_id": "0xabc",
            "accounts_registry_id": "0xdef",
            "trade_account_oracle_id": "0x789",
            "chain_id": "0x0000000000000000",
            "base_asset_id": "0x000",
            "markets": [],
        }
        resp = MarketsResponse.from_dict(data)
        assert resp.chain_id_int == 0
        assert resp.accounts_registry_id == "0xdef"

    def test_chain_id_hex(self):
        data = {
            "chain_id": "0x26A1",
            "markets": [],
        }
        resp = MarketsResponse.from_dict(data)
        assert resp.chain_id_int == 9889

    def test_chain_id_decimal(self):
        """Decimal chain ID strings must not be reinterpreted as hex."""
        data = {
            "chain_id": "9889",
            "markets": [],
        }
        resp = MarketsResponse.from_dict(data)
        assert resp.chain_id_int == 9889


class TestIdentity:
    def test_address(self):
        i = Identity.from_dict({"Address": "0xabc"})
        assert isinstance(i, AddressIdentity)
        assert i.value == "0xabc"
        assert i.discriminant == 0
        assert i.to_dict() == {"Address": "0xabc"}

    def test_contract_id(self):
        i = Identity.from_dict({"ContractId": "0xdef"})
        assert isinstance(i, ContractIdentity)
        assert i.discriminant == 1


class TestAccountInfo:
    def test_exists(self):
        data = {
            "trade_account_id": "0xabc",
            "trade_account": {
                "last_modification": 1734876543,
                "nonce": "5",
                "owner": {"Address": "0xdef"},
            },
        }
        info = AccountInfo.from_dict(data)
        assert info.exists
        assert isinstance(info.trade_account_id, Id)
        assert info.nonce == 5

    def test_not_exists(self):
        data = {
            "trade_account_id": None,
            "trade_account": None,
        }
        info = AccountInfo.from_dict(data)
        assert not info.exists
        assert info.nonce == 0


class TestOrder:
    def test_from_dict(self):
        data = {
            "order_id": "0x1122",
            "side": "Buy",
            "order_type": "Spot",
            "quantity": "5000000000",
            "quantity_fill": "0",
            "price": "100000000",
            "price_fill": "0",
            "timestamp": "1734876543",
            "close": False,
            "partially_filled": False,
            "cancel": False,
        }
        order = Order.from_dict(data)
        assert isinstance(order.order_id, Id)
        assert order.order_id == "0x1122"
        assert order.side == "Buy"
        assert order.is_open

    def test_closed_order(self):
        data = {
            "order_id": "0x3344",
            "side": "Sell",
            "order_type": "Spot",
            "quantity": "1000",
            "quantity_fill": "1000",
            "price": "100",
            "price_fill": "100",
            "timestamp": "0",
            "close": True,
            "partially_filled": False,
            "cancel": False,
        }
        order = Order.from_dict(data)
        assert not order.is_open

    @pytest.mark.parametrize("label", ["TurboSharedSpot", "TurboSharedPostOnly"])
    def test_turbo_shared_label_parses(self, label):
        data = {
            "order_id": "0x5566",
            "side": "Buy",
            "order_type": label,
            "quantity": "1000",
            "quantity_fill": "0",
            "price": "100",
            "price_fill": "0",
            "timestamp": "0",
            "close": False,
            "partially_filled": False,
            "cancel": False,
        }
        order = Order.from_dict(data)
        assert order.order_type == label
        assert OrderType(order.order_type).value == label
        assert order.is_open


class TestOrderType:
    def test_turbo_shared_labels(self):
        assert OrderType.TURBO_SHARED_SPOT.value == "TurboSharedSpot"
        assert OrderType.TURBO_SHARED_POST_ONLY.value == "TurboSharedPostOnly"

    def test_unknown_label_rejected(self):
        with pytest.raises(ValueError):
            OrderType("TurboSharedMarket")


class TestBalance:
    def test_from_dict(self):
        data = {
            "order_books": {
                "0x9ad5": {
                    "locked": "2000000000",
                    "unlocked": "34878720000",
                }
            },
            "total_locked": "2000000000",
            "total_unlocked": "34878720000",
            "trading_account_balance": "25000000000",
        }
        bal = Balance.from_dict(data)
        # available == total_unlocked (NOT just trading_account_balance)
        assert bal.available == 34878720000
        assert bal.locked == 2000000000
        assert bal.total == 34878720000 + 2000000000
        assert "0x9ad5" in bal.order_books
        assert bal.order_books["0x9ad5"].locked == "2000000000"


class TestDepthSnapshot:
    def test_from_dict(self):
        data = {
            "view": {
                "buys": [{"price": "100", "quantity": "500"}],
                "sells": [{"price": "101", "quantity": "200"}],
            },
            "market_id": "0xabc",
        }
        snap = DepthSnapshot.from_dict(data)
        assert snap.best_bid.price == "100"
        assert snap.best_ask.price == "101"

    def test_empty(self):
        data = {"view": {"buys": [], "sells": []}}
        snap = DepthSnapshot.from_dict(data)
        assert snap.best_bid is None
        assert snap.best_ask is None


class TestDepthUpdate:
    def test_snapshot(self):
        data = {
            "action": "subscribe_depth",
            "view": {
                "buys": [{"price": "100", "quantity": "500"}],
                "sells": [],
            },
            "market_id": "0xabc",
        }
        update = DepthUpdate.from_dict(data)
        assert update.is_snapshot
        assert len(update.changes.bids) == 1

    def test_incremental(self):
        data = {
            "action": "subscribe_depth_update",
            "changes": {
                "buys": [{"price": "100", "quantity": "600"}],
                "sells": [{"price": "101", "quantity": "0"}],
            },
            "market_id": "0xabc",
        }
        update = DepthUpdate.from_dict(data)
        assert not update.is_snapshot
        assert isinstance(update.changes, DepthChanges)
        assert isinstance(update.changes.asks[0], DepthChange)
        assert len(update.changes.asks) == 1

    def test_incremental_parses_negative_quantities(self):
        data = {
            "action": "subscribe_depth_update",
            "changes": {
                "buys": [{"price": "100", "quantity": "-25"}],
                "sells": [],
            },
            "market_id": "0xabc",
        }
        update = DepthUpdate.from_dict(data)
        assert update.changes.bids[0].quantity == "-25"


class TestDepthBook:
    SNAPSHOT: ClassVar[dict] = {
        "action": "subscribe_depth",
        "view": {
            "buys": [
                {"price": "100", "quantity": "500"},
                {"price": "99", "quantity": "10"},
            ],
            "sells": [{"price": "101", "quantity": "200"}],
        },
        "market_id": "0xabc",
    }

    @staticmethod
    def _delta(buys=(), sells=()):
        return DepthUpdate.from_dict(
            {
                "action": "subscribe_depth_update",
                "changes": {"buys": list(buys), "sells": list(sells)},
                "market_id": "0xabc",
            }
        )

    def _book(self):
        book = DepthBook()
        book.apply(DepthUpdate.from_dict(self.SNAPSHOT))
        return book

    def test_snapshot_populates_absolute_quantities(self):
        book = self._book()
        assert book.bids == {100: 500, 99: 10}
        assert book.asks == {101: 200}
        assert book.best_bid == 100
        assert book.best_ask == 101

    def test_partial_negative_change_reduces_the_level(self):
        # A fill against part of a level is a negative change smaller
        # than the level: the level must survive with less quantity.
        book = self._book()
        book.apply(self._delta(buys=[{"price": "100", "quantity": "-1"}]))
        assert book.bids[100] == 499
        assert book.best_bid == 100

    def test_change_consuming_the_level_removes_it(self):
        book = self._book()
        book.apply(self._delta(buys=[{"price": "100", "quantity": "-500"}]))
        assert 100 not in book.bids
        assert book.best_bid == 99

    def test_change_reducing_a_level_to_exactly_one_keeps_it(self):
        # The removal boundary is exactly zero: a level whose sum lands
        # on 1 stays on the book.
        book = self._book()
        book.apply(self._delta(buys=[{"price": "100", "quantity": "-499"}]))
        assert book.bids[100] == 1
        assert book.best_bid == 100

    def test_positive_change_accumulates(self):
        book = self._book()
        book.apply(self._delta(sells=[{"price": "101", "quantity": "40"}]))
        assert book.asks[101] == 240

    def test_positive_change_creates_a_new_level(self):
        book = self._book()
        book.apply(self._delta(sells=[{"price": "102", "quantity": "5"}]))
        assert book.asks[102] == 5

    def test_negative_change_on_an_unknown_level_is_ignored(self):
        book = self._book()
        book.apply(self._delta(buys=[{"price": "98", "quantity": "-5"}]))
        assert 98 not in book.bids

    def test_malformed_entry_raises_before_any_mutation(self):
        # Apply is atomic per update: a malformed entry must leave the
        # book exactly as it was, never half-applied. Under relative
        # semantics a partial application silently corrupts the book.
        book = self._book()
        before_bids = dict(book.bids)
        before_asks = dict(book.asks)
        with pytest.raises(ValueError):
            book.apply(
                self._delta(
                    buys=[
                        {"price": "100", "quantity": "-1"},
                        {"price": "99", "quantity": "junk"},
                    ]
                )
            )
        assert book.bids == before_bids
        assert book.asks == before_asks

    def test_new_snapshot_replaces_the_book(self):
        book = self._book()
        book.apply(
            DepthUpdate.from_dict(
                {
                    "action": "subscribe_depth",
                    "view": {
                        "buys": [{"price": "97", "quantity": "1"}],
                        "sells": [],
                    },
                    "market_id": "0xabc",
                }
            )
        )
        assert book.bids == {97: 1}
        assert book.asks == {}
        assert book.best_ask is None


class TestId:
    def test_with_prefix(self):
        i = Id("0xabc123")
        assert str(i) == "0xabc123"
        assert i == "0xabc123"

    def test_without_prefix(self):
        i = Id("97edbbf570b2ea405939441e020df4f63fe51acba7e6083ea5e19ab9494fd5c0")
        assert str(i) == "0x97edbbf570b2ea405939441e020df4f63fe51acba7e6083ea5e19ab9494fd5c0"
        assert i.startswith("0x")

    def test_already_prefixed_no_double(self):
        i = Id("0xdeadbeef")
        assert str(i) == "0xdeadbeef"
        assert not i.startswith("0x0x")

    def test_isinstance_str(self):
        i = Id("abc")
        assert isinstance(i, str)

    def test_fstring(self):
        i = Id("fed")
        assert f"id: {i}" == "id: 0xfed"

    def test_equality_normalized(self):
        assert Id("abc") == Id("0xabc")

    def test_equality_case_insensitive(self):
        """Mixed-case hex IDs must match after Id normalization."""
        assert Id("0xABCD1234") == Id("0xabcd1234")
        assert Id("ABCD1234") == Id("0xabcd1234")

    def test_equality_raw_string_case_insensitive(self):
        """Id.__eq__ normalizes raw strings for case-insensitive comparison."""
        assert Id("0xabcd") == "0xABCD"
        assert Id("0xabcd") == "0xAbCd"
        assert Id("0xabcd") == "0xabcd"
        assert Id("0xabcd") == "abcd"

    def test_equality_non_string(self):
        """Non-string comparisons return NotImplemented."""
        assert Id("0xabc") != 123

    def test_rejects_non_hex_characters(self):
        """Id must reject values with characters outside 0-9, a-f, A-F."""
        import pytest

        with pytest.raises(ValueError, match="non-empty hex string"):
            Id("0xZZZZ")
        with pytest.raises(ValueError, match="non-empty hex string"):
            Id("not_hex_at_all")
        with pytest.raises(ValueError, match="non-empty hex string"):
            Id("0xg")

    def test_rejects_empty_value(self):
        """Id must reject empty hex bodies."""
        import pytest

        with pytest.raises(ValueError, match="non-empty hex string"):
            Id("")
        with pytest.raises(ValueError, match="non-empty hex string"):
            Id("0x")

    def test_accepts_valid_mixed_case_hex(self):
        """Valid hex characters (any case) should be accepted and lowered."""
        i = Id("0xAaBbCcDd0099")
        assert str(i) == "0xaabbccdd0099"

    def test_accepts_all_hex_digits(self):
        """Every valid hex digit should pass validation."""
        i = Id("0123456789abcdef")
        assert str(i) == "0x0123456789abcdef"


class TestActionsResponse:
    def test_success(self):
        data = {
            "tx_id": "0xfed",
            "orders": [
                {
                    "order_id": "0x1122",
                    "side": "Buy",
                    "order_type": "Spot",
                    "quantity": "5000000000",
                    "quantity_fill": "0",
                    "price": "100000000",
                    "price_fill": "0",
                    "timestamp": "0",
                    "close": False,
                    "partially_filled": False,
                    "cancel": False,
                }
            ],
        }
        resp = ActionsResponse.from_dict(data)
        assert resp.success
        assert isinstance(resp.tx_id, Id)
        assert str(resp.tx_id) == "0xfed"
        assert len(resp.orders) == 1

    def test_success_without_prefix(self):
        """tx_id values without a 0x prefix are normalised."""
        data = {
            "tx_id": "97edbbf570b2ea405939441e020df4f63fe51acba7e6083ea5e19ab9494fd5c0",
        }
        resp = ActionsResponse.from_dict(data)
        assert resp.success
        assert str(resp.tx_id).startswith("0x")

    def test_error_with_code(self):
        data = {
            "code": 4000,
            "message": "Signature verification failed",
        }
        resp = ActionsResponse.from_dict(data)
        assert not resp.success
        assert resp.code == 4000

    def test_on_chain_revert(self):
        data = {
            "message": "Revert(18446744073709486080)",
            "reason": "NotEnoughBalance",
            "receipts": [],
        }
        resp = ActionsResponse.from_dict(data)
        assert not resp.success
        assert resp.reason == "NotEnoughBalance"


class TestWithdrawResponse:
    def test_success(self):
        data = {"tx_id": "deadbeef"}
        resp = WithdrawResponse.from_dict(data)
        assert resp.success
        assert isinstance(resp.tx_id, Id)
        assert str(resp.tx_id) == "0xdeadbeef"

    def test_no_tx_id(self):
        data = {"message": "error"}
        resp = WithdrawResponse.from_dict(data)
        assert not resp.success
        assert resp.tx_id is None


class TestTrade:
    def test_from_dict(self):
        data = {
            "trade_id": "12345",
            "side": "Buy",
            "total": "500000000000",
            "quantity": "5000000000",
            "price": "100000000",
            "timestamp": "1734876543",
        }
        trade = Trade.from_dict(data)
        assert isinstance(trade.trade_id, str)
        assert trade.trade_id == "12345"
        assert trade.side == "Buy"
        assert isinstance(trade.timestamp, int)
        assert trade.timestamp == 1734876543
        assert trade.trader_side is None

    def test_from_dict_with_trader_side(self):
        data = {
            "trade_id": "12345",
            "side": "Sell",
            "total": "500000000000",
            "quantity": "5000000000",
            "price": "100000000",
            "timestamp": 1734876543,
            "trader_side": "maker",
        }
        trade = Trade.from_dict(data)
        assert trade.trader_side == "maker"
        assert trade.side == "Sell"

    def test_from_dict_taker_side(self):
        data = {
            "trade_id": "67890",
            "side": "Buy",
            "total": "100000000",
            "quantity": "1000000000",
            "price": "100000000",
            "timestamp": 1734876543,
            "trader_side": "taker",
        }
        trade = Trade.from_dict(data)
        assert trade.trader_side == "taker"


class TestWhitelistResponse:
    def test_new(self):
        data = {"success": True, "tradeAccount": "0xabc"}
        resp = WhitelistResponse.from_dict(data)
        assert resp.success
        assert not resp.already_whitelisted

    def test_already(self):
        data = {"success": True, "tradeAccount": "0xabc", "alreadyWhitelisted": True}
        resp = WhitelistResponse.from_dict(data)
        assert resp.already_whitelisted


class TestFaucetResponse:
    def test_success(self):
        data = {"message": "Tokens minted successfully"}
        resp = FaucetResponse.from_dict(data)
        assert resp.success

    def test_rate_limited(self):
        data = {"error": "You can request faucet funds only once every 60 seconds"}
        resp = FaucetResponse.from_dict(data)
        assert not resp.success


class TestTradeAccountSyncGeneration:
    """sync_state -> sync_generation (shapes captured from the live devnet API).

    Note what these do NOT assert: sync_generation says nothing about parallel
    capability. Mainnet reports V3 for every synced account, including legacy
    accounts whose parallel entry points revert, which is why the SDK gates on a
    probe instead (see test_onchain_revert's selector-mismatch tests).
    """

    def _account(self, sync_state):
        from o2_sdk.models import AccountInfo

        return AccountInfo.from_dict(
            {
                "trade_account_id": "0x18f9d6f5e708d01ddf2249318b906dd2d7d954c3b8b2399c912565ea78f272b1",
                "trade_account": {
                    "nonce": "2",
                    "owner": {
                        "Address": "0x000000000000000000000000dd89c413f054398c0f6903786477a2f26875ad80"
                    },
                    "sync_state": sync_state,
                },
                "session": None,
            }
        )

    def test_v3(self):
        # Exact shape captured from devnet GET /v1/accounts?owner=...
        acct = self._account({"V3": {"completed": 10532378, "started": 10532378}})
        assert acct.sync_generation == 3

    def test_v2(self):
        acct = self._account({"V2": {"completed": 1, "started": 1}})
        assert acct.sync_generation == 2

    def test_none_sync_state(self):
        acct = self._account("None")
        assert acct.sync_generation == 0

    def test_missing_account(self):
        from o2_sdk.models import AccountInfo

        acct = AccountInfo.from_dict({"trade_account_id": None, "trade_account": None})
        assert acct.sync_generation == 0

    def test_no_parallel_capability_attribute(self):
        """The capability property is gone on purpose: it was derived from
        sync_state, which reports V3 for legacy mainnet accounts, so every
        caller that trusted it opened a parallel session that reverted on every
        submission. Keep it gone."""
        acct = self._account({"V3": {"completed": 1, "started": 1}})
        assert not hasattr(acct, "is_parallel_capable")
        assert not hasattr(acct, "version")
