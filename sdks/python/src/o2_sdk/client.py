"""High-level O2 Exchange client.

Orchestrates wallet management, account lifecycle, session management,
trading, market data, and WebSocket streaming.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from typing import TypedDict

from .api import O2Api
from .config import Network, NetworkConfig, get_config
from .crypto import (
    EvmWallet,
    Signer,
    Wallet,
    generate_evm_wallet,
    generate_wallet,
    load_evm_wallet,
    load_wallet,
    raw_sign,
)
from .encoding import (
    action_to_call,
    build_actions_signing_bytes,
    build_parallel_actions_signing_bytes,
    build_session_signing_bytes,
    build_set_proxy_signing_bytes,
    build_withdraw_signing_bytes,
)
from .errors import InvalidRequest, O2Error, SessionExpired
from .models import (
    AccountInfo,
    Action,
    ActionsResponse,
    AddressIdentity,
    Balance,
    BalanceUpdate,
    Bar,
    BoundedMarketOrder,
    CancelOrderAction,
    CancelOrderRequestAction,
    CreateOrderAction,
    CreateOrderRequestAction,
    CreateSharedOrderAction,
    CreateSharedOrderRequestAction,
    DepthSnapshot,
    DepthUpdate,
    ExecuteTurboOrdersAction,
    ExecuteTurboOrdersRequestAction,
    FaucetResponse,
    Id,
    Identity,
    LimitOrder,
    Market,
    MarketActionGroup,
    MarketActions,
    MarketsResponse,
    NonceUpdate,
    NumericInput,
    Order,
    OrderSide,
    OrderType,
    OrderUpdate,
    SessionInfo,
    SettleBalanceAction,
    SettleBalanceRequestAction,
    Trade,
    TradeUpdate,
    TurboMarket,
    WithdrawResponse,
)
from .nonce import (
    MAX_NONCE_SESSION_ID,
    ParallelNonce,
    ParallelNonceManager,
    WindowResponse,
    is_parallel_nonce_already_used,
    is_parallel_nonce_out_of_window,
)
from .onchain_revert import is_no_upgrade_available, is_selector_mismatch_revert
from .typed_data import parallel_withdraw_digest
from .websocket import ConnectionEvent, O2WebSocket

logger = logging.getLogger("o2_sdk.client")

# An account upgrade is an on-chain owner action; confirming it means waiting for
# the owner's sequential nonce to advance (nothing else reports the proxy target).
UPGRADE_POLL_ATTEMPTS = 40
UPGRADE_POLL_INTERVAL_SECS = 3.0
TURBO_MARKETS_CACHE_TTL_SECS = 60.0


class _VenueOptions(TypedDict, total=False):
    turbo: bool


def _venue_options(market: Market) -> _VenueOptions:
    return {"turbo": True} if isinstance(market, TurboMarket) else {}


@dataclass
class _ResolvedMarketActions(MarketActions):
    """Typed actions paired with the catalog entry used to prepare them."""

    market: Market


class MarketActionsBuilder:
    """Fluent builder for high-level market-scoped action batches."""

    def __init__(self, market: str | Market):
        self._market = market
        self._actions: list[
            CreateOrderRequestAction
            | CreateSharedOrderRequestAction
            | ExecuteTurboOrdersRequestAction
            | CancelOrderRequestAction
            | SettleBalanceRequestAction
        ] = []

    def settle_balance(self) -> MarketActionsBuilder:
        self._actions.append(SettleBalanceRequestAction())
        return self

    def cancel_order(self, order_id: str | Id) -> MarketActionsBuilder:
        self._actions.append(CancelOrderRequestAction(order_id=order_id))
        return self

    def create_order(
        self,
        side: OrderSide,
        price: NumericInput,
        quantity: NumericInput,
        order_type: OrderType | LimitOrder | BoundedMarketOrder = OrderType.SPOT,
    ) -> MarketActionsBuilder:
        self._actions.append(
            CreateOrderRequestAction(
                side=side,
                price=price,
                quantity=quantity,
                order_type=order_type,
            )
        )
        return self

    def create_shared_order(
        self,
        side: OrderSide,
        price: NumericInput,
        quantity: NumericInput,
        order_type: OrderType = OrderType.POST_ONLY,
    ) -> MarketActionsBuilder:
        """Place a shared Spot or PostOnly order."""
        if order_type not in (OrderType.SPOT, OrderType.POST_ONLY):
            raise ValueError("shared order type must be Spot or PostOnly")
        self._actions.append(CreateSharedOrderRequestAction(side, price, quantity, order_type))
        return self

    def execute_turbo_orders(
        self,
        source_order_id: str | Id,
        max_base_quantity: NumericInput,
        max_fills: int = 1,
    ) -> MarketActionsBuilder:
        """Execute a resting order against available Turbo orders."""
        self._actions.append(
            ExecuteTurboOrdersRequestAction(source_order_id, max_base_quantity, max_fills)
        )
        return self

    def build(self) -> MarketActionGroup:
        return MarketActionGroup(market=self._market, actions=list(self._actions))


def _validate_depth_precision(precision: int | str) -> None:
    """Raise :class:`InvalidRequest` if *precision* is outside 1--18.

    Shared validator for both REST ``get_depth`` and WebSocket ``stream_depth``.
    Valid range: 1--18.
    """
    try:
        p = int(precision)
    except (TypeError, ValueError) as err:
        raise InvalidRequest(
            message=f"Invalid depth precision {precision!r}. Must be an integer in range 1-18."
        ) from err
    if p < 1 or p > 18:
        raise InvalidRequest(
            message=(
                f"Invalid depth precision {p}. Valid range: 1-18 (powers of 10). "
                "Precision 0 is not supported — use get_depth() via REST for exact prices."
            ),
        )


class O2Client:
    """High-level client for the O2 Exchange.

    Orchestrates wallet management, account lifecycle, session management,
    trading operations, market data retrieval, and WebSocket streaming.

    Args:
        network: Network whose default endpoints to use.
        custom_config: Endpoint overrides for ``network``.
        action_timeout_seconds: HTTP timeout for action submissions.
        instant_pro_markets: Use the Turbo Instant Pro catalogs in place of the
            canonical ones. Market lookups resolve against the Instant Pro
            books (``GET /v1/markets?instant_pro=true``), and Turbo lookups
            against their sidecars (``?instant_pro=true&turbo=true``).
            Instant Pro trades only on the sidecars, so every session
            authorization and order resolves against the sidecar catalog.
    """

    def __init__(
        self,
        network: Network = Network.TESTNET,
        custom_config: NetworkConfig | None = None,
        action_timeout_seconds: float = 30.0,
        *,
        instant_pro_markets: bool = False,
    ):
        if action_timeout_seconds <= 0:
            raise ValueError("action_timeout_seconds must be greater than zero")
        self._config = custom_config or get_config(network)
        self._network = network
        self._action_timeout_seconds = action_timeout_seconds
        self._instant_pro_markets = instant_pro_markets
        self.api = O2Api(
            self._config,
            action_timeout_seconds=action_timeout_seconds,
        )
        self._ws: O2WebSocket | None = None
        self._markets_cache: MarketsResponse | None = None
        self._turbo_markets_cache: MarketsResponse | None = None
        self._turbo_markets_updated_at = 0.0
        self._turbo_markets_refresh: asyncio.Task[MarketsResponse] | None = None
        self._nonce_cache: dict[str, int] = {}
        self._session: SessionInfo | None = None

    async def close(self) -> None:
        """Close all connections."""
        refresh = self._turbo_markets_refresh
        if refresh is not None:
            refresh.cancel()
            with suppress(asyncio.CancelledError):
                _ = await refresh  # Let the refresh release its HTTP request first.
            self._turbo_markets_refresh = None
        self._turbo_markets_cache = None
        await self.api.close()
        if self._ws:
            await self._ws.disconnect()

    async def __aenter__(self) -> O2Client:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def session(self) -> SessionInfo | None:
        """Return the currently active session, if any."""
        return self._session

    def set_session(self, session: SessionInfo) -> None:
        """Set or restore the active session used by trading calls."""
        self._session = session

    def clear_session(self) -> None:
        """Clear the active session."""
        self._session = None

    # -----------------------------------------------------------------------
    # Wallet management
    # -----------------------------------------------------------------------

    @staticmethod
    def generate_wallet() -> Wallet:
        """Generate a new Fuel-native wallet."""
        return generate_wallet()

    @staticmethod
    def generate_evm_wallet() -> EvmWallet:
        """Generate a new EVM-compatible wallet."""
        return generate_evm_wallet()

    @staticmethod
    def load_wallet(private_key_hex: str) -> Wallet:
        """Load a Fuel-native wallet from a private key."""
        return load_wallet(private_key_hex)

    @staticmethod
    def load_evm_wallet(private_key_hex: str) -> EvmWallet:
        """Load an EVM-compatible wallet from a private key."""
        return load_evm_wallet(private_key_hex)

    # -----------------------------------------------------------------------
    # Account lifecycle (idempotent)
    # -----------------------------------------------------------------------

    async def setup_account(self, wallet: Signer) -> AccountInfo:
        """Set up a trading account idempotently.

        1. Check if account exists (GET /v1/accounts)
        2. Create if needed (POST /v1/accounts)
        3. Mint via faucet if testnet/devnet (handle cooldown gracefully)
        4. Attempt to whitelist account (non-fatal after bounded retries)
        5. Return AccountInfo

        Safe to call on every bot startup.
        """
        # Step 1: Check for existing account
        account = await self.api.get_account(owner=wallet.b256_address)

        if not account.exists:
            # Step 2: Create account
            logger.info("Creating trading account for %s", wallet.b256_address)
            result = await self.api.create_account(wallet.b256_address)
            account = await self.api.get_account(trade_account_id=result.trade_account_id)

        trade_account_id = account.trade_account_id

        if trade_account_id is None:
            raise O2Error(message="Account must have a trade_account_id")

        # Step 3: Faucet (non-mainnet only). Skip if balance is already non-zero.
        if self._config.faucet_url:
            has_balance = await self._has_any_balance(trade_account_id)
            if has_balance:
                logger.debug("Skipping faucet mint for %s (non-zero balance)", trade_account_id)
            else:
                minted = await self._retry_mint_to_contract(trade_account_id)
                if not minted:
                    logger.warning("Faucet mint failed after retries (non-fatal)")

        # Step 4: Whitelist when configured. Account creation, funding, and
        # withdrawals remain usable when the testnet whitelist service is down.
        if self._config.whitelist_required:
            whitelisted = await self._retry_whitelist_account(trade_account_id)
            if not whitelisted:
                logger.warning(
                    "Account setup continuing after whitelist retries failed for %s; "
                    "trading may remain unavailable until whitelisting succeeds",
                    trade_account_id,
                )

        return account

    async def upgrade_account(self, owner: Signer, *, wait: bool = True) -> str | None:
        """Point the owner's trade-account proxy at the latest implementation.

        Uses the **non-typed** owner-signature flow (plain Secp256k1 over
        ``calldata(nonce, chain_id, "set_proxy_target_with_signature")``), which
        every proxy understands. The API routes on the signature format: a
        ``TypedSecp256k1`` signature instead reaches the proxy's
        ``typed_set_proxy_target_with_signature``, which exists only on proxies
        deployed after typed signatures, so a typed upgrade against an older
        proxy reverts on the missing selector. The owner key signs via
        ``owner.personal_sign`` (Fuel or EVM framing per the owner address type).

        Deliberately **unconditional**: nothing the API exposes says whether the
        proxy already points at a parallel-capable implementation (see
        :attr:`o2_sdk.models.TradeAccount.sync_generation`), so a gate here would
        either be wrong or refuse to act on exactly the accounts that need it.
        Decide with :meth:`probe_parallel_support`, or let
        :meth:`ensure_parallel_session` do both.

        Idempotent, but not free. The proxy itself rejects an upgrade with
        nothing to do (``require(new_impl != current, "No upgrade available")``),
        which this treats as success and reports by returning ``None`` rather
        than a tx id. The submission still happened, so an unnecessary call
        costs a transaction.

        With ``wait`` (the default) a submitted upgrade returns only once the
        owner's sequential nonce has advanced, which is the sole available
        confirmation that it landed.

        Returns the upgrade tx id, or ``None`` if the account was already
        current.
        """
        account = await self.api.get_account(owner=owner.b256_address)
        if account.trade_account is None or account.trade_account_id is None:
            raise O2Error(message="Account not found. Call setup_account() first.")

        markets_resp = await self._get_markets_cached()
        chain_id = markets_resp.chain_id_int
        nonce = account.nonce  # sequential nonce for the owner action

        signing_bytes = build_set_proxy_signing_bytes(nonce, chain_id)
        signature = owner.personal_sign(signing_bytes)

        request = {
            "trade_account_id": account.trade_account_id,
            "nonce": str(nonce),
            "signature": {"Secp256k1": "0x" + signature.hex()},
        }
        logger.info(
            "Upgrading account %s via non-typed owner signature (nonce=%d)",
            account.trade_account_id,
            nonce,
        )
        try:
            resp = await self.api.upgrade_account(owner.b256_address, request)
        except O2Error as exc:
            if not is_no_upgrade_available(exc):
                raise
            logger.info(
                "Account %s already targets the current implementation; nothing to upgrade",
                account.trade_account_id,
            )
            return None
        tx_id = resp.get("tx_id")
        logger.info("Account upgrade submitted: tx_id=%s", tx_id)
        if wait:
            await self._await_owner_nonce_advance(owner.b256_address, nonce)
        return tx_id

    async def _await_owner_nonce_advance(self, owner_b256: str, from_nonce: int) -> None:
        """Block until the owner's sequential nonce moves past ``from_nonce``.

        The upgrade's only observable effect is on chain, and no read endpoint
        reports the proxy target, so the owner nonce advancing is the one
        confirmation available that the owner action was executed.
        """
        for _ in range(UPGRADE_POLL_ATTEMPTS):
            await asyncio.sleep(UPGRADE_POLL_INTERVAL_SECS)
            try:
                current = await self.api.get_account(owner=owner_b256)
            except O2Error as exc:  # transient read failure; keep polling
                logger.debug("get_account retry while awaiting upgrade: %s", exc)
                continue
            if current.nonce > from_nonce:
                return
        raise O2Error(
            message=(
                f"Account upgrade for {owner_b256} did not land: owner nonce is "
                f"still {from_nonce} after "
                f"{UPGRADE_POLL_ATTEMPTS * UPGRADE_POLL_INTERVAL_SECS:.0f}s"
            )
        )

    async def probe_parallel_support(self, session: SessionInfo, market: str | Market) -> bool:
        """Submit one benign action over ``session`` to find out whether the
        trade account really supports parallel nonces.

        There is no read-only signal for this. ``sync_state`` (exposed as
        :attr:`o2_sdk.models.TradeAccount.sync_generation`) tracks the indexer's
        record shape, not the proxy target: on mainnet every synced account
        reports V3, including legacy accounts whose parallel entry points revert
        on every call. Submitting is the only way to know.

        The probe is a ``settle_balance``, which is the benign choice: a
        documented no-op when there is nothing to sweep, it touches no market,
        places no order and locks no funds, and every real order op already
        carries one.

        Returns ``False`` only for the dispatcher selector-mismatch revert
        (``Revert(123)``), which means the proxy predates parallel nonces. Any
        other failure returns ``True`` and is logged, not raised: it would
        surface identically on a real order, so the probe neither masks it nor
        stands in its way.
        """
        try:
            await self.settle_balance(market, session=session)
        except Exception as exc:
            if is_selector_mismatch_revert(exc):
                return False
            logger.warning(
                "Parallel-support probe failed with a non-selector error "
                "(treating the account as capable; real orders would hit the "
                "same error): %s",
                exc,
            )
        return True

    async def ensure_parallel_session(
        self,
        owner: Signer,
        markets: list[str | Market],
        *,
        expiry_days: int = 30,
        nonce_session_id: int = 0,
        auto_upgrade: bool = True,
    ) -> SessionInfo:
        """Open a parallel-nonce session, proving the account can actually use it.

        The startup path for any client that wants the parallel track:

        1. ``create_session(nonce_strategy="parallel")``
        2. probe it with a ``settle_balance`` (:meth:`probe_parallel_support`)
        3. on a selector mismatch, :meth:`upgrade_account`, re-create the
           session and re-probe
        4. raise if it still reverts

        Step 3 is the part a version check cannot do: the indexer reports a
        legacy account as V3, so the upgrade must be driven by the probe.
        Pass ``auto_upgrade=False`` to raise instead of submitting the upgrade
        transaction (e.g. when the owner key is not authorized to upgrade).
        """
        if not markets:
            raise O2Error(message="ensure_parallel_session needs at least one market to probe")
        session = await self.create_session(
            owner=owner,
            markets=markets,
            expiry_days=expiry_days,
            nonce_strategy="parallel",
            nonce_session_id=nonce_session_id,
        )
        probe_market = markets[0]
        if await self.probe_parallel_support(session, probe_market):
            return session

        if not auto_upgrade:
            raise O2Error(
                message=(
                    "Trade account does not support parallel nonces (parallel "
                    "submissions revert with a selector mismatch) and "
                    "auto_upgrade is disabled. Call upgrade_account() with an "
                    "owner key authorized to upgrade the proxy."
                )
            )

        logger.warning(
            "Parallel entry points missing on the deployed implementation "
            "(Revert(123) selector mismatch); upgrading the account proxy"
        )
        upgrade_tx = await self.upgrade_account(owner)
        session = await self.create_session(
            owner=owner,
            markets=markets,
            expiry_days=expiry_days,
            nonce_strategy="parallel",
            nonce_session_id=nonce_session_id,
        )
        if not await self.probe_parallel_support(session, probe_market):
            # Which of the two this is matters to whoever gets paged: an upgrade
            # that landed and did not help is a different problem from an
            # account that was already current and still cannot go parallel.
            if upgrade_tx is None:
                raise O2Error(
                    message=(
                        "Parallel submissions revert with a selector mismatch, but "
                        "the proxy already targets the current implementation, so "
                        "there is no upgrade to apply. The deployed implementation "
                        "does not have the parallel entry points."
                    )
                )
            raise O2Error(
                message=(
                    "Parallel submissions still revert with a selector mismatch "
                    f"after the account upgrade landed (tx {upgrade_tx})"
                )
            )
        return session

    async def top_up_from_faucet(self, owner: Signer) -> FaucetResponse:
        """Mint test assets to the owner's trading account contract.

        This is useful for explicit testnet/devnet top-ups after account setup.
        """
        account = await self.api.get_account(owner=owner.b256_address)
        if not account.trade_account_id:
            raise O2Error(message="Account not found. Call setup_account() first.")
        return await self.api.mint_to_contract(account.trade_account_id)

    async def _has_any_balance(self, trade_account_id: str) -> bool:
        try:
            markets = await self._get_markets_cached()
            balance = await self.api.get_balance(
                asset_id=markets.base_asset_id,
                contract=trade_account_id,
            )
            return int(balance.trading_account_balance) > 0
        except Exception as e:
            logger.debug("Balance probe failed for %s: %s", trade_account_id, e)
            # If balance check fails, fall back to attempting faucet mint.
            return False

    async def _retry_whitelist_account(self, trade_account_id: str) -> bool:
        delays = [0, 2, 5]
        last_error = ""
        for idx, delay in enumerate(delays):
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                wl = await self.api.whitelist_account(trade_account_id)
                if wl.already_whitelisted:
                    logger.info("Account already whitelisted")
                else:
                    logger.info("Account whitelisted successfully")
                return True
            except Exception as e:
                last_error = str(e)
                if idx < len(delays) - 1:
                    logger.warning(
                        "whitelist attempt %d failed for %s: %s (retrying)",
                        idx + 1,
                        trade_account_id,
                        last_error,
                    )
        logger.error(
            "whitelist failed after %d attempts for %s: %s",
            len(delays),
            trade_account_id,
            last_error,
        )
        return False

    async def _retry_mint_to_contract(self, trade_account_id: str) -> bool:
        attempts = 4
        last_error = ""
        for idx in range(attempts):
            if idx > 0:
                lower = last_error.lower()
                wait_secs = (
                    65
                    if ("cooldown" in lower or "rate limit" in lower or "too many" in lower)
                    else 5
                )
                await asyncio.sleep(wait_secs)
            try:
                resp = await self.api.mint_to_contract(trade_account_id)
                if resp.success:
                    logger.info("Faucet mint successful")
                    return True
                last_error = resp.error or "Unknown faucet error"
            except Exception as e:
                last_error = str(e)
            if idx < attempts - 1:
                logger.warning(
                    "faucet attempt %d failed for %s: %s (retrying)",
                    idx + 1,
                    trade_account_id,
                    last_error,
                )
        logger.error(
            "faucet failed after %d attempts for %s: %s",
            attempts,
            trade_account_id,
            last_error,
        )
        return False

    # -----------------------------------------------------------------------
    # Session management
    # -----------------------------------------------------------------------

    async def create_session(
        self,
        owner: Signer,
        markets: list[str | Market],
        expiry_days: int = 30,
        nonce_strategy: str = "sequential",
        nonce_session_id: int = 0,
    ) -> SessionInfo:
        """Create a trading session.

        Args:
            owner: A signer for the owner account (Wallet, EvmWallet,
                ExternalSigner, ExternalEvmSigner, or any :class:`Signer`)
            markets: List of market pair strings/IDs or Market objects
            expiry_days: Session expiry in days (default 30)
            nonce_strategy: ``"sequential"`` (default) or ``"parallel"``. Parallel
                lets the session submit actions concurrently without nonce
                conflicts, and is transparent to callers thereafter. It requires
                a trade account whose proxy targets a parallel-capable
                implementation, which this call does not verify: prefer
                :meth:`ensure_parallel_session`, which probes for it and
                upgrades the account when needed.
            nonce_session_id: Parallel-nonce lane (0..4) this session owns. Use
                distinct lanes for clients sharing one key (e.g. bot=0, rebalancer=1).
        """
        # Validate before anything reaches the network. Registering a session is
        # destructive: it consumes the owner's sequential nonce and invalidates
        # whatever session the account already had. Raising afterwards, when the
        # nonce manager rejects the lane, would mean a bad argument had already
        # killed a live session.
        if nonce_strategy not in ("sequential", "parallel"):
            raise O2Error(message=f"unknown nonce_strategy: {nonce_strategy}")
        if nonce_strategy == "parallel" and not (0 <= nonce_session_id <= MAX_NONCE_SESSION_ID):
            raise O2Error(
                message=(
                    f"nonce_session_id must be in [0, {MAX_NONCE_SESSION_ID}], "
                    f"got {nonce_session_id}"
                )
            )
        logger.info("Creating session for markets=%s, expiry_days=%d", markets, expiry_days)

        # Resolve markets
        markets_resp = await self._get_trading_catalog()
        contract_ids: list[str] = []
        for m_name in markets:
            # Every entry, symbol or ``Market`` object, resolves against this
            # client's catalog. A ``Market`` object is never trusted as-is: an
            # Instant Pro client must not sign a session for a regular book.
            market = await self._resolve_trading_market(m_name, markets_resp)
            if market.contract_id not in contract_ids:
                contract_ids.append(market.contract_id)

        chain_id = markets_resp.chain_id_int

        # Get account info and nonce
        account = await self.api.get_account(owner=owner.b256_address)
        if not account.exists:
            raise O2Error(message="Account not found. Call setup_account() first.")
        nonce = account.nonce
        logger.debug("Session nonce=%d, chain_id=%d", nonce, chain_id)

        # Generate session wallet
        session_wallet = generate_wallet()

        # Build signing bytes
        contract_id_bytes = [bytes.fromhex(c[2:]) for c in contract_ids]
        expiry = int(time.time()) + (expiry_days * 24 * 60 * 60)

        signing_bytes = build_session_signing_bytes(
            nonce=nonce,
            chain_id=chain_id,
            session_address=session_wallet.address_bytes,
            contract_ids=contract_id_bytes,
            expiry=expiry,
        )

        # Sign with owner (delegates to Signer.personal_sign which handles
        # Fuel vs EVM message framing internally)
        logger.debug(
            "Signing session with owner.personal_sign, payload=%d bytes", len(signing_bytes)
        )
        signature = owner.personal_sign(signing_bytes)

        # Submit session request
        session_request = {
            "contract_id": account.trade_account_id,
            "session_id": {"Address": session_wallet.b256_address},
            "signature": {"Secp256k1": "0x" + signature.hex()},
            "contract_ids": contract_ids,
            "nonce": str(nonce),
            "expiry": str(expiry),
        }

        resp = await self.api.create_session(owner.b256_address, session_request)

        # Cache the nonce (session creation increments it)
        if account.trade_account_id is None:
            raise O2Error(message="Account must have a trade_account_id")
        self._nonce_cache[account.trade_account_id] = nonce + 1

        logger.info(
            "Session created: session_id=%s, account=%s",
            resp.session_id,
            resp.trade_account_id,
        )

        session = SessionInfo(
            session_id=resp.session_id,
            trade_account_id=resp.trade_account_id,
            contract_ids=resp.contract_ids,
            session_expiry=resp.session_expiry,
            session_private_key=session_wallet.private_key,
            owner_address=owner.b256_address,
            nonce=nonce + 1,
        )

        # Parallel track: attach a window-backed nonce manager so subsequent
        # batch_actions can be submitted concurrently without nonce conflicts.
        if nonce_strategy == "parallel":
            ta_id = resp.trade_account_id

            async def _fetch_window() -> WindowResponse:
                return WindowResponse.from_dict(
                    await self.api.get_account_window(ta_id, nonce_session_id)
                )

            manager = ParallelNonceManager(
                window_fetcher=_fetch_window, nonce_session_id=nonce_session_id
            )
            await manager.init()
            session.nonce_manager = manager
            logger.info(
                "Session using parallel nonces (lane %d), cursor=%s",
                nonce_session_id,
                manager.cursor,
            )

        self._session = session
        return session

    # -----------------------------------------------------------------------
    # Trading
    # -----------------------------------------------------------------------
    def actions_for(self, market: str | Market) -> MarketActionsBuilder:
        """Create a fluent builder for high-level market actions."""
        return MarketActionsBuilder(market)

    async def create_order(
        self,
        market: str | Market,
        side: OrderSide,
        price: NumericInput,
        quantity: NumericInput,
        order_type: OrderType | LimitOrder | BoundedMarketOrder = OrderType.SPOT,
        settle_first: bool = True,
        collect_orders: bool = True,
        session: SessionInfo | None = None,
    ) -> ActionsResponse:
        """Place an order with automatic encoding, signing, and nonce management.

        Args:
            market: Market pair, market_id/contract_id, or Market model
            side: OrderSide.BUY or OrderSide.SELL
            price: Human-readable numeric input (auto-scaled)
            quantity: Human-readable numeric input (auto-scaled)
            order_type: OrderType.SPOT, OrderType.MARKET, OrderType.FILL_OR_KILL,
                OrderType.POST_ONLY, LimitOrder(...), or BoundedMarketOrder(...)
            settle_first: If True, prepend SettleBalance action
            collect_orders: If True, return created order details
            session: Optional explicit session override. Uses active client
                session if omitted.

        Returns:
            ActionsResponse with tx_id and optional orders
        """
        if isinstance(order_type, OrderType):
            ot_label = order_type.value
        elif isinstance(order_type, LimitOrder):
            ot_label = "Limit"
        else:
            ot_label = "BoundedMarket"

        logger.info(
            "Creating %s %s order: market=%s price=%s qty=%s",
            side.value,
            ot_label,
            market,
            price,
            quantity,
        )

        session = self._require_session(session)
        market_obj = await self._resolve_trading_market(market)

        # Scale price and quantity
        scaled_price = market_obj.scale_price(price)
        scaled_quantity = market_obj.scale_quantity(quantity)

        # Adjust quantity for FractionalPrice constraint
        scaled_quantity = market_obj.adjust_quantity(scaled_price, scaled_quantity)

        logger.debug(
            "Scaled order: price=%d qty=%d (market_id=%s)",
            scaled_price,
            scaled_quantity,
            market_obj.market_id,
        )

        # Validate
        market_obj.validate_order(scaled_price, scaled_quantity)

        # Build the order type for the action
        action_ot: OrderType | LimitOrder | BoundedMarketOrder
        if isinstance(order_type, LimitOrder):
            action_ot = LimitOrder(
                price=market_obj.scale_price(order_type.price),
                timestamp=order_type.timestamp
                if order_type.timestamp is not None
                else int(time.time()),
            )
        elif isinstance(order_type, BoundedMarketOrder):
            action_ot = BoundedMarketOrder(
                max_price=market_obj.scale_price(order_type.max_price),
                min_price=market_obj.scale_price(order_type.min_price),
            )
        else:
            action_ot = order_type

        # Build actions
        typed_actions: list[Action] = []
        if settle_first:
            typed_actions.append(SettleBalanceAction(to=session.trade_account_id))
        typed_actions.append(
            CreateOrderAction(
                side=side,
                price=str(scaled_price),
                quantity=str(scaled_quantity),
                order_type=action_ot,
            )
        )

        return await self.batch_actions(
            actions=[
                _ResolvedMarketActions(
                    market_id=market_obj.market_id, actions=typed_actions, market=market_obj
                )
            ],
            collect_orders=collect_orders,
            session=session,
        )

    async def cancel_order(
        self,
        order_id: str | Id,
        market: str | Market | None = None,
        market_id: str | None = None,
        session: SessionInfo | None = None,
    ) -> ActionsResponse:
        """Cancel an order."""
        session = self._require_session(session)
        logger.info("Cancelling order %s", order_id)
        cancel_actions: list[Action] = [CancelOrderAction(order_id=Id(str(order_id)))]
        group: MarketActions
        if market_id is not None:
            if isinstance(market, TurboMarket):
                raise ValueError("Pass the Turbo market without market_id")
            group = MarketActions(market_id=market_id, actions=cancel_actions)
        else:
            if market is None:
                raise ValueError("Either market or market_id must be provided")
            market_obj = await self._resolve_trading_market(market)
            group = _ResolvedMarketActions(
                market_id=market_obj.market_id, actions=cancel_actions, market=market_obj
            )
        return await self.batch_actions(actions=[group], session=session)

    async def cancel_all_orders(
        self, market: str | Market, session: SessionInfo | None = None
    ) -> list[ActionsResponse]:
        """Cancel all open orders for a market.

        Fetches up to 200 open orders and cancels them in batches of 5.
        Returns a list of ActionsResponse (one per batch).
        """
        session = self._require_session(session)
        logger.info("Cancelling all open orders for market=%s", market)
        market_obj = await self._resolve_trading_market(market)

        orders_resp = await self.api.get_orders(
            market_id=market_obj.market_id,
            contract=session.trade_account_id,
            direction="desc",
            count=200,
            is_open=True,
            **_venue_options(market_obj),
        )

        if not orders_resp.orders:
            logger.info("No open orders to cancel")
            return []

        results: list[ActionsResponse] = []
        # Cancel in chunks of 5
        for i in range(0, len(orders_resp.orders), 5):
            chunk = orders_resp.orders[i : i + 5]
            cancel_actions: list[Action] = [CancelOrderAction(order_id=o.order_id) for o in chunk]
            actions = [
                _ResolvedMarketActions(
                    market_id=market_obj.market_id, actions=cancel_actions, market=market_obj
                )
            ]
            resp = await self.batch_actions(actions=actions, session=session)
            results.append(resp)

        return results

    async def settle_balance(
        self, market: str | Market, session: SessionInfo | None = None
    ) -> ActionsResponse:
        """Settle balance for a market."""
        session = self._require_session(session)
        market_obj = await self._resolve_trading_market(market)

        actions = [
            _ResolvedMarketActions(
                market_id=market_obj.market_id,
                actions=[SettleBalanceAction(to=session.trade_account_id)],
                market=market_obj,
            )
        ]
        return await self.batch_actions(actions=actions, session=session)

    async def batch_actions(
        self,
        actions: Sequence[MarketActions | MarketActionGroup],
        collect_orders: bool = False,
        session: SessionInfo | None = None,
    ) -> ActionsResponse:
        """Submit a batch of actions with automatic signing and nonce management.

        Args:
            actions: List of MarketActions (market-grouped typed actions)
            collect_orders: If True, return created order details
            session: Optional explicit session override. Uses active client
                session if omitted.
        """
        session = self._require_session(session)
        # Check session expiry before submitting on-chain
        if session.session_expiry:
            try:
                expiry_ts = int(session.session_expiry)
                if time.time() >= expiry_ts:
                    raise SessionExpired(
                        message="Session has expired. Create a new session before submitting actions."
                    )
            except ValueError:
                pass  # Non-numeric expiry format, skip check

        markets_resp = await self._get_trading_catalog()

        # Prepare the wire groups and pin the market used to encode each one.
        resolved_groups = await self._normalize_market_actions(session, actions, markets_resp)

        if session.session_private_key is None:
            raise O2Error(message="Session must have a private key")
        if session.owner_address is None:
            raise O2Error(message="Session must have an owner address")

        # Convert actions to calls (shared by both nonce tracks)
        calls: list[dict] = []
        actions_dicts: list[dict] = []
        for market, market_group in resolved_groups:
            if isinstance(market, TurboMarket):
                market_group["turbo"] = True
            else:
                market_group.pop("turbo", None)
            market_info = {
                "contract_id": market.contract_id,
                "market_id": market.market_id,
                "base": {"asset": market.base.asset, "decimals": market.base.decimals},
                "quote": {"asset": market.quote.asset, "decimals": market.quote.decimals},
                "accounts_registry_id": markets_resp.accounts_registry_id,
            }
            for action in market_group["actions"]:
                calls.append(action_to_call(action, market_info))
            actions_dicts.append(market_group)

        # --- Parallel nonce track -------------------------------------------
        # Each submission draws a fresh window slot, so many can be in flight at
        # once with no rollback. If we burned slots faster than the chain slid
        # ("out of window"), resync the cursor from chain once and retry.
        #
        # Only errors that PROVE the actions did not execute are retried here:
        # these actions are not idempotent, so re-submitting one that already
        # landed would place a second order. See nonce.is_parallel_nonce_*.
        if session.nonce_manager is not None:
            manager = session.nonce_manager
            # Resync at most once per submission: every attempt burns a fresh
            # slot, so retrying past a resync that did not help only burns more.
            resynced = False
            while True:
                # Read before submitting: on failure this says whether the
                # resync we are about to ask for has already been done by a
                # concurrent submission that failed on the same stale window.
                generation = manager.resync_generation
                par_nonce = manager.next_nonce()
                signing_bytes = build_parallel_actions_signing_bytes(par_nonce, calls)
                signature = raw_sign(session.session_private_key, signing_bytes)
                request = {
                    "actions": actions_dicts,
                    "signature": {"Secp256k1": "0x" + signature.hex()},
                    "parallel_nonce": str(par_nonce),
                    "trade_account_id": session.trade_account_id,
                    "session_id": session.session_id.to_dict(),
                    "collect_orders": collect_orders,
                }
                try:
                    result = await self.api.submit_actions(session.owner_address, request)
                    logger.info("Actions submitted (parallel): tx_id=%s", result.tx_id)
                    return result
                except O2Error as e:
                    if is_parallel_nonce_already_used(e):
                        # The slot is consumed, so the cursor is pointing into
                        # territory the chain has already used. Heal it before
                        # giving up: resync jumps past the whole consumed run in
                        # one step, where simply advancing would re-offer the
                        # next consumed slot and burn a round-trip per position.
                        #
                        # Heal but do NOT retry. Whether OUR actions ran is
                        # exactly what this error cannot tell us, so re-sending
                        # them could duplicate an order. The caller decides.
                        try:
                            await manager.resync_from_chain(generation)
                        except Exception:
                            logger.warning("cursor resync after an already-used nonce failed")
                        raise
                    if resynced or not is_parallel_nonce_out_of_window(e):
                        raise
                    logger.warning("parallel nonce out of window; resyncing cursor")
                    resynced = True
                    await manager.resync_from_chain(generation)

        # --- Sequential nonce track (legacy) --------------------------------
        nonce = await self._get_nonce(session.trade_account_id)
        logger.debug("Submitting actions with nonce=%d", nonce)
        signing_bytes = build_actions_signing_bytes(nonce, calls)
        signature = raw_sign(session.session_private_key, signing_bytes)
        request = {
            "actions": actions_dicts,
            "signature": {"Secp256k1": "0x" + signature.hex()},
            "nonce": str(nonce),
            "trade_account_id": session.trade_account_id,
            "session_id": session.session_id.to_dict(),
            "collect_orders": collect_orders,
        }
        try:
            result = await self.api.submit_actions(session.owner_address, request)
            self._nonce_cache[session.trade_account_id] = nonce + 1
            session.nonce = nonce + 1
            logger.info("Actions submitted: tx_id=%s, nonce=%d->%d", result.tx_id, nonce, nonce + 1)
            return result
        except O2Error as e:
            logger.warning("Actions failed (nonce=%d): %s", nonce, e)
            await self.refresh_nonce(session)  # nonce bumps even on revert
            raise

    async def _normalize_market_actions(
        self,
        session: SessionInfo,
        actions: Sequence[MarketActions | MarketActionGroup],
        canonical: MarketsResponse,
    ) -> list[tuple[Market, dict]]:
        normalized: list[tuple[Market, dict]] = []
        for group in actions:
            if isinstance(group, MarketActions):
                wire_actions = group.to_dict()
                if isinstance(group, _ResolvedMarketActions):
                    market = group.market
                else:
                    market = self._get_market_by_id(canonical, wire_actions["market_id"])
                    self._require_catalog_rule(market, canonical)
                normalized.append((market, wire_actions))
                continue

            market = await self._resolve_trading_market(group.market, canonical)
            resolved_actions: list[Action] = []
            for action in group.actions:
                try:
                    if isinstance(action, CreateOrderRequestAction):
                        scaled_price = market.scale_price(action.price)
                        scaled_quantity = market.scale_quantity(action.quantity)
                        scaled_quantity = market.adjust_quantity(scaled_price, scaled_quantity)
                        market.validate_order(scaled_price, scaled_quantity)

                        order_type = action.order_type
                        normalized_ot: OrderType | LimitOrder | BoundedMarketOrder
                        if isinstance(order_type, LimitOrder):
                            normalized_ot = LimitOrder(
                                price=market.scale_price(order_type.price),
                                timestamp=order_type.timestamp,
                            )
                        elif isinstance(order_type, BoundedMarketOrder):
                            normalized_ot = BoundedMarketOrder(
                                max_price=market.scale_price(order_type.max_price),
                                min_price=market.scale_price(order_type.min_price),
                            )
                        else:
                            normalized_ot = order_type

                        resolved_actions.append(
                            CreateOrderAction(
                                side=action.side,
                                price=str(scaled_price),
                                quantity=str(scaled_quantity),
                                order_type=normalized_ot,
                            )
                        )
                    elif isinstance(action, CreateSharedOrderRequestAction):
                        scaled_price = market.scale_price(action.price)
                        scaled_quantity = market.scale_quantity(action.quantity)
                        scaled_quantity = market.adjust_quantity(scaled_price, scaled_quantity)
                        market.validate_order(scaled_price, scaled_quantity)
                        resolved_actions.append(
                            CreateSharedOrderAction(
                                side=action.side,
                                price=str(scaled_price),
                                quantity=str(scaled_quantity),
                                order_type=action.order_type,
                            )
                        )
                    elif isinstance(action, ExecuteTurboOrdersRequestAction):
                        quantity = market.scale_quantity(action.max_base_quantity)
                        resolved_actions.append(
                            ExecuteTurboOrdersAction(
                                source_order_id=Id(str(action.source_order_id)),
                                max_base_quantity=str(quantity),
                                max_fills=action.max_fills,
                            )
                        )
                    elif isinstance(action, CancelOrderRequestAction):
                        resolved_actions.append(
                            CancelOrderAction(order_id=Id(str(action.order_id)))
                        )
                    elif isinstance(action, SettleBalanceRequestAction):
                        resolved_actions.append(SettleBalanceAction(to=session.trade_account_id))
                    else:
                        raise O2Error(message=f"Unsupported action type: {type(action).__name__}")
                except ValueError as e:
                    raise O2Error(message=str(e)) from e

            wire_group = MarketActions(market_id=market.market_id, actions=resolved_actions)
            normalized.append((market, wire_group.to_dict()))
        return normalized

    def _require_session(self, session: SessionInfo | None = None) -> SessionInfo:
        if session is not None:
            return session
        if self._session is None:
            raise O2Error(
                message=(
                    "No active session. Call create_session() first, or pass "
                    "session=... explicitly."
                )
            )
        return self._session

    # -----------------------------------------------------------------------
    # Market data
    # -----------------------------------------------------------------------

    async def get_markets(self, *, turbo: bool = False) -> list[Market]:
        """Get the canonical market catalog or its Turbo sidecars.

        A client built with ``instant_pro_markets=True`` returns the Instant
        Pro catalog.
        """
        resp = await self._get_turbo_markets_cached() if turbo else await self._get_markets_cached()
        return deepcopy(resp.markets)

    async def get_market(self, symbol_pair: str, *, turbo: bool = False) -> Market:
        """Get a market by pair, market ID, or contract ID from the selected venue.

        A client built with ``instant_pro_markets=True`` resolves against the
        Instant Pro catalog.
        """
        resp = await self._get_turbo_markets_cached() if turbo else await self._get_markets_cached()
        return deepcopy(self._resolve_market(resp, symbol_pair))

    async def get_depth(
        self,
        market: str | Market,
        precision: int = 1,
        limit: int | None = None,
    ) -> DepthSnapshot:
        """Get order book depth for a market.

        Args:
            market: Market pair string (e.g. ``"fFUEL/fUSDC"``) or :class:`Market` object.
            precision: Price grouping level, from ``1`` (most precise) to ``18``
                (most grouped). Default ``1``.  At level 1, prices are at or
                near their exact values.  Higher levels round prices into larger
                buckets — useful for a visual depth chart but too coarse for
                trading.  Same scale as :meth:`stream_depth`.
            limit: Maximum number of price levels per side (bids/asks).
                ``None`` (default) returns the full order book.

        Raises:
            InvalidRequest: If *precision* is outside the valid range 1--18.
        """
        _validate_depth_precision(precision)
        precision = 10 ** int(precision)
        market_obj = await self._resolve_market_like_async(market)
        return await self.api.get_depth(
            market_obj.market_id, precision, limit=limit, **_venue_options(market_obj)
        )

    async def get_trades(
        self,
        market: str | Market,
        count: int = 50,
        account: AccountInfo | str | Id | None = None,
        start_timestamp: int | None = None,
        start_trade_id: str | Id | None = None,
    ) -> list[Trade]:
        """Get recent trades for a market.

        Args:
            market: Market pair string or Market object.
            count: Number of trades to return (max 50).
            account: Optional AccountInfo, trade_account_id string, or Id
                to filter trades for a specific account. Strings are
                validated as hex.
            start_timestamp: Cursor for pagination — timestamp of the last
                trade from the previous page. Must be paired with
                ``start_trade_id``.
            start_trade_id: Cursor for pagination — trade ID of the last
                trade from the previous page. Must be paired with
                ``start_timestamp``. Strings are validated as hex.
        """
        market_obj = await self._resolve_market_like_async(market)
        validated_tid = (
            Id(start_trade_id)
            if isinstance(start_trade_id, str) and not isinstance(start_trade_id, Id)
            else start_trade_id
        )
        if account is not None:
            if isinstance(account, str) and not isinstance(account, Id):
                contract = Id(account)
            elif isinstance(account, Id):
                contract = account
            else:
                if account.trade_account_id is None:
                    msg = "AccountInfo has no trade_account_id"
                    raise ValueError(msg)
                contract = account.trade_account_id
            return await self.api.get_trades_by_account(
                market_obj.market_id,
                contract=contract,
                count=count,
                start_timestamp=start_timestamp,
                start_trade_id=validated_tid,
                **_venue_options(market_obj),
            )
        return await self.api.get_trades(
            market_obj.market_id,
            count=count,
            start_timestamp=start_timestamp,
            start_trade_id=validated_tid,
            **_venue_options(market_obj),
        )

    async def get_bars(
        self,
        market: str | Market,
        resolution: str,
        from_ts: int,
        to_ts: int,
    ) -> list[Bar]:
        """Get OHLCV bars for a market.

        Args:
            market: Market pair (e.g. ``"ETH/USDC"``) or :class:`Market` object.
            resolution: Bar resolution (e.g. ``"1m"``, ``"1h"``, ``"1d"``).
            from_ts: Start timestamp in **milliseconds** (not seconds).
            to_ts: End timestamp in **milliseconds** (not seconds).
        """
        market_obj = await self._resolve_market_like_async(market)
        return await self.api.get_bars(
            market_obj.market_id, from_ts, to_ts, resolution, **_venue_options(market_obj)
        )

    async def get_ticker(self, market: str | Market) -> dict:
        """Get real-time ticker for a market."""
        market_obj = await self._resolve_market_like_async(market)
        resp = await self.api.get_market_ticker(market_obj.market_id, **_venue_options(market_obj))
        return resp.data

    # -----------------------------------------------------------------------
    # Account data
    # -----------------------------------------------------------------------

    async def get_balances(self, account: AccountInfo | str | Id) -> dict[str, Balance]:
        """Get balances keyed by asset symbol.

        Args:
            account: AccountInfo, trade_account_id string, or Id.
                Strings are validated as hex.
        """
        if isinstance(account, str) and not isinstance(account, Id):
            trade_account_id = Id(account)
        elif isinstance(account, Id):
            trade_account_id = account
        else:
            if account.trade_account_id is None:
                msg = "AccountInfo has no trade_account_id"
                raise ValueError(msg)
            trade_account_id = account.trade_account_id

        markets_resp = await self._get_markets_cached()
        result: dict[str, Balance] = {}

        seen_assets: set[str] = set()
        for m in markets_resp.markets:
            for asset_info in (m.base, m.quote):
                if asset_info.asset in seen_assets:
                    continue
                seen_assets.add(asset_info.asset)
                try:
                    balance = await self.api.get_balance(
                        asset_id=asset_info.asset,
                        contract=trade_account_id,
                    )
                    result[asset_info.symbol] = balance
                except Exception:
                    pass

        return result

    async def get_orders(
        self,
        market: str | Market,
        account: AccountInfo | str | Id,
        is_open: bool | None = None,
        count: int = 20,
        start_timestamp: int | None = None,
        start_order_id: str | Id | None = None,
    ) -> list[Order]:
        """Get orders for an account on a market.

        Args:
            market: Market pair string or Market object.
            account: AccountInfo, trade_account_id string, or Id.
                Strings are validated as hex.
            is_open: Filter by open/closed status. ``None`` returns all.
            count: Number of orders to return (max 200).
            start_timestamp: Cursor for pagination — timestamp of the last
                order from the previous page. Must be paired with
                ``start_order_id``.
            start_order_id: Cursor for pagination — order ID of the last
                order from the previous page. Must be paired with
                ``start_timestamp``. Strings are validated as hex.
        """
        if isinstance(account, str) and not isinstance(account, Id):
            trade_account_id = Id(account)
        elif isinstance(account, Id):
            trade_account_id = account
        else:
            if account.trade_account_id is None:
                msg = "AccountInfo has no trade_account_id"
                raise ValueError(msg)
            trade_account_id = account.trade_account_id
        validated_oid = (
            Id(start_order_id)
            if isinstance(start_order_id, str) and not isinstance(start_order_id, Id)
            else start_order_id
        )
        market_obj = await self._resolve_market_like_async(market)
        resp = await self.api.get_orders(
            market_id=market_obj.market_id,
            contract=trade_account_id,
            direction="desc",
            count=count,
            is_open=is_open,
            start_timestamp=start_timestamp,
            start_order_id=validated_oid,
            **_venue_options(market_obj),
        )
        return resp.orders

    async def get_order(self, market: str | Market, order_id: str | Id) -> Order:
        """Get a specific order. Strings are validated as hex."""
        if isinstance(order_id, str) and not isinstance(order_id, Id):
            order_id = Id(order_id)
        market_obj = await self._resolve_market_like_async(market)
        return await self.api.get_order(
            market_obj.market_id, order_id, **_venue_options(market_obj)
        )

    # -----------------------------------------------------------------------
    # WebSocket streaming
    # -----------------------------------------------------------------------

    async def _ensure_ws(self) -> O2WebSocket:
        if self._ws is None:
            self._ws = O2WebSocket(self._config)
            await self._ws.connect()
        return self._ws

    async def stream_lifecycle(self) -> AsyncIterator[ConnectionEvent]:
        """Stream WebSocket connection lifecycle events.

        Yields :class:`ConnectionEvent` objects whenever the connection state
        changes (connected, disconnected, reconnecting, reconnected, closed).

        Use this to detect reconnects and re-sync critical state from the
        REST API — messages received during the disconnect window are lost.

        Example::

            async for event in client.stream_lifecycle():
                if event.state == ConnectionState.RECONNECTED:
                    # Re-sync balances, open orders, etc.
                    balances = await client.get_balances(account)
                elif event.state == ConnectionState.CLOSED:
                    break
        """
        ws = await self._ensure_ws()
        async for event in ws.stream_lifecycle():
            yield event

    async def stream_depth(
        self, market: str | Market, precision: int = 1
    ) -> AsyncIterator[DepthUpdate]:
        """Stream order book depth updates.

        The first message (and every reconnect replay) is a snapshot with
        ABSOLUTE level quantities; every later message carries SIGNED
        RELATIVE changes to apply on top of it. Use :class:`DepthBook` to
        maintain a correct local book, or see :class:`DepthUpdate` for
        the semantics if you apply the messages yourself.

        Args:
            market: Market pair (e.g. ``"ETH/USDC"``) or :class:`Market` object.
            precision: Price grouping level, from ``1`` (most precise) to ``18``
                (most grouped). Default ``1``.  At level 1, prices are at or
                near their exact values.  Higher levels round prices into larger
                buckets.  Same scale as :meth:`get_depth`.

        Raises:
            InvalidRequest: If *precision* is outside the valid range 1--18.
        """
        _validate_depth_precision(precision)
        wire_precision = str(10 ** int(precision))
        market_obj = await self._resolve_market_like_async(market)
        ws = await self._ensure_ws()
        async for update in ws.stream_depth(
            market_obj.market_id, wire_precision, **_venue_options(market_obj)
        ):
            yield update

    async def stream_orders(
        self, account: AccountInfo | str, *, turbo: bool = False
    ) -> AsyncIterator[OrderUpdate]:
        """Stream order updates for an account on the selected venue."""
        trade_account_id = account if isinstance(account, str) else account.trade_account_id
        ws = await self._ensure_ws()
        identities = [{"ContractId": trade_account_id}]
        stream = ws.stream_orders(identities, turbo=True) if turbo else ws.stream_orders(identities)
        async for update in stream:
            yield update

    async def stream_trades(self, market: str | Market) -> AsyncIterator[TradeUpdate]:
        """Stream trade updates for a market."""
        market_obj = await self._resolve_market_like_async(market)
        ws = await self._ensure_ws()
        async for update in ws.stream_trades(market_obj.market_id, **_venue_options(market_obj)):
            yield update

    async def stream_balances(self, account: AccountInfo | str) -> AsyncIterator[BalanceUpdate]:
        """Stream balance updates for an account."""
        trade_account_id = account if isinstance(account, str) else account.trade_account_id
        ws = await self._ensure_ws()
        identities = [{"ContractId": trade_account_id}]
        async for update in ws.stream_balances(identities):
            yield update

    async def stream_nonce(self, account: AccountInfo | str) -> AsyncIterator[NonceUpdate]:
        """Stream nonce updates for an account."""
        trade_account_id = account if isinstance(account, str) else account.trade_account_id
        ws = await self._ensure_ws()
        identities = [{"ContractId": trade_account_id}]
        async for update in ws.stream_nonce(identities):
            yield update

    # -----------------------------------------------------------------------
    # Withdrawals
    # -----------------------------------------------------------------------

    async def withdraw(
        self,
        owner: Signer,
        asset: str,
        amount: float,
        to: Identity | str | None = None,
        *,
        nonce: int | ParallelNonce | None = None,
    ) -> WithdrawResponse:
        """Withdraw funds from the trading account.

        Without a nonce override, withdrawals follow the active account's
        action strategy: a matching parallel session supplies a fresh window
        nonce; otherwise the sequential nonce cache is used. A supplied
        :class:`int` is an exact sequential nonce; a supplied
        :class:`ParallelNonce` is an exact parallel nonce.

        Args:
            owner: A signer for the owner account (Wallet, EvmWallet,
                ExternalSigner, ExternalEvmSigner, or any :class:`Signer`)
            asset: Asset symbol (e.g., "USDC") or asset_id
            amount: Human-readable amount to withdraw
            to: Destination identity or address string (defaults to owner address)
            nonce: Exact sequential integer or :class:`ParallelNonce` to use.
                Explicit overrides are never replaced or retried under a
                different nonce.
        """

        logger.info("Withdrawing %s %s", amount, asset)

        ################################################
        # For specified nonces,
        # pick their corresponding withdraw method
        ################################################
        if isinstance(nonce, int):
            return await self.withdraw_sequential(
                owner,
                asset,
                amount,
                to,
                nonce=nonce,
            )
        if isinstance(nonce, ParallelNonce):
            return await self.withdraw_parallel(
                owner,
                asset,
                amount,
                to,
                nonce=nonce,
            )

        ################################################
        # If no nonce was specified,
        # automatically pick a withdraw strategy
        # depending on configuration
        ################################################

        if self._has_parallel_nonce_manager(owner.b256_address):
            return await self.withdraw_parallel(owner, asset, amount, to)
        return await self.withdraw_sequential(owner, asset, amount, to)

    async def withdraw_sequential(
        self,
        owner: Signer,
        asset: str,
        amount: float,
        to: Identity | str | None = None,
        *,
        nonce: int | None = None,
    ) -> WithdrawResponse:
        """Withdraw funds from the trading account.

        Args:
            owner: A signer for the owner account (Wallet, EvmWallet,
                ExternalSigner, ExternalEvmSigner, or any :class:`Signer`)
            asset: Asset symbol (e.g., "USDC") or asset_id
            amount: Human-readable amount to withdraw
            to: Destination identity or address string (defaults to owner address)
        """
        logger.info("Withdrawing %s %s", amount, asset)

        markets_resp = await self._get_markets_cached()
        account = await self.api.get_account(owner=owner.b256_address)
        if not account.exists:
            raise O2Error(message="Account not found")
        if account.trade_account_id is None:
            raise O2Error(message="Account must have a trade_account_id")
        trade_account_id = account.trade_account_id

        if nonce is None:
            nonce = await self._get_nonce(trade_account_id, account)

        destination = (
            AddressIdentity(to)
            if isinstance(to, str)
            else (to or AddressIdentity(owner.b256_address))
        )

        # Resolve asset
        asset_id, decimals = self._resolve_asset(markets_resp, asset)
        scaled_amount = int(amount * (10**decimals))
        logger.debug(
            "Withdraw: asset_id=%s, scaled_amount=%d, nonce=%d", asset_id, scaled_amount, nonce
        )

        # Build withdraw signing bytes using shared encoding function
        signing_bytes = build_withdraw_signing_bytes(
            nonce=nonce,
            chain_id=markets_resp.chain_id_int,
            to_discriminant=destination.discriminant,
            to_address=destination.address_bytes,
            amount=scaled_amount,
            asset_id=bytes.fromhex(asset_id[2:]),
        )

        logger.debug("Signing withdrawal, payload=%d bytes", len(signing_bytes))
        signature = owner.personal_sign(bytes(signing_bytes))

        withdraw_request = {
            "trade_account_id": trade_account_id,
            "signature": {"Secp256k1": "0x" + signature.hex()},
            "nonce": str(nonce),
            "to": destination.to_dict(),
            "asset_id": asset_id,
            "amount": str(scaled_amount),
        }

        try:
            result = await self.api.withdraw(owner.b256_address, withdraw_request)
            if result.success:
                self._nonce_cache[trade_account_id] = nonce + 1
            else:
                raise O2Error(message=result.message or "API response returned success=false")
            return result
        except O2Error as e:
            logger.warning("Withdrawal failed (nonce=%d): %s", nonce, e)
            self._nonce_cache.pop(trade_account_id, None)
            await self._get_nonce(trade_account_id)  # performs a fresh API request
            raise

    async def withdraw_parallel(
        self,
        owner: Signer,
        asset: str,
        amount: float,
        to: Identity | str | None = None,
        *,
        nonce: ParallelNonce | None = None,
    ) -> WithdrawResponse:
        markets_resp = await self._get_markets_cached()
        account = await self.api.get_account(owner=owner.b256_address)
        if not account.exists:
            raise O2Error(message="Account not found")
        if account.trade_account_id is None:
            raise O2Error(message="Account must have a trade_account_id")
        trade_account_id = account.trade_account_id
        destination = (
            AddressIdentity(to)
            if isinstance(to, str)
            else (to or AddressIdentity(owner.b256_address))
        )

        # Resolve asset
        asset_id, decimals = self._resolve_asset(markets_resp, asset)
        scaled_amount = int(amount * (10**decimals))
        asset_id_bytes = bytes.fromhex(asset_id[2:])

        async def submit(selected_nonce: int) -> WithdrawResponse:
            digest = parallel_withdraw_digest(
                owner_b256=owner.address_bytes,
                chain_id=markets_resp.chain_id_int,
                verifying_contract=bytes.fromhex(str(trade_account_id)[2:]),
                nonce=selected_nonce,
                to=destination.address_bytes,
                amount=scaled_amount,
                asset_id=asset_id_bytes,
            )
            signature = owner.sign_digest(digest)
            withdraw_request = {
                "trade_account_id": trade_account_id,
                "signature": {"TypedSecp256k1": "0x" + signature.hex()},
                "parallel_nonce": str(selected_nonce),
                "to": destination.to_dict(),
                "asset_id": asset_id,
                "amount": str(scaled_amount),
            }
            return await self.api.withdraw(owner.b256_address, withdraw_request)

        # Explicit overrides are exact pass-throughs. In particular, do not
        # replace or retry one just because a manager happens to be active.
        if nonce is not None:
            return await submit(nonce.encode())

        session = self._session
        manager = session.nonce_manager if session is not None else None
        if session is None or session.owner_address != owner.b256_address or manager is None:
            raise O2Error(message="No active parallel nonce manager for owner")

        resynced = False
        while True:
            generation = manager.resync_generation
            selected_nonce = manager.next_nonce()
            try:
                return await submit(selected_nonce)
            except O2Error as exc:
                if is_parallel_nonce_already_used(exc):
                    try:
                        await manager.resync_from_chain(generation)
                    except Exception:
                        logger.warning("cursor resync after an already-used nonce failed")
                    raise
                if resynced or not is_parallel_nonce_out_of_window(exc):
                    raise
                logger.warning("parallel withdrawal nonce out of window; resyncing cursor")
                resynced = True
                await manager.resync_from_chain(generation)

    # -----------------------------------------------------------------------
    # Nonce management
    # -----------------------------------------------------------------------

    async def get_nonce(self, trade_account_id: str) -> int:
        """Fetch the currently indexed nonce without regressing optimistic state."""
        account = await self.api.get_account(trade_account_id=trade_account_id)
        nonce = account.nonce
        cached_nonce = self._nonce_cache.get(trade_account_id)
        if cached_nonce is None or nonce > cached_nonce:
            self._nonce_cache[trade_account_id] = nonce
        return nonce

    async def refresh_nonce(self, session: SessionInfo) -> int:
        """Re-fetch nonce from the API (manual resync)."""
        old_nonce = self._nonce_cache.get(session.trade_account_id)
        account = await self.api.get_account(trade_account_id=session.trade_account_id)
        nonce = account.nonce
        self._nonce_cache[session.trade_account_id] = nonce
        session.nonce = nonce
        logger.debug(
            "Nonce refreshed: %s -> %s (account=%s)", old_nonce, nonce, session.trade_account_id
        )
        return nonce

    async def _get_nonce(self, trade_account_id: str, account: AccountInfo | None = None) -> int:
        if trade_account_id in self._nonce_cache:
            return self._nonce_cache[trade_account_id]
        nonce = (
            account.nonce
            if account is not None
            else (await self.api.get_account(trade_account_id=trade_account_id)).nonce
        )
        self._nonce_cache[trade_account_id] = nonce
        return nonce

    # -----------------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------------

    async def _get_markets_cached(self) -> MarketsResponse:
        if self._markets_cache is None:
            if self._instant_pro_markets:
                self._markets_cache = await self.api.get_markets(instant_pro=True)
            else:
                self._markets_cache = await self.api.get_markets()
        return self._markets_cache

    async def _get_trading_catalog(self) -> MarketsResponse:
        """The catalog sessions and orders resolve against.

        Instant Pro trades only on its sidecar books, so an Instant Pro client
        uses ``GET /v1/markets?instant_pro=true&turbo=true``.
        """
        if self._instant_pro_markets:
            return await self._get_turbo_markets_cached()
        return await self._get_markets_cached()

    async def _get_turbo_markets_cached(self) -> MarketsResponse:
        cached = self._turbo_markets_cache
        if (
            cached is not None
            and time.monotonic() - self._turbo_markets_updated_at < TURBO_MARKETS_CACHE_TTL_SECS
        ):
            return cached
        refresh = self._turbo_markets_refresh
        if refresh is None:
            refresh = asyncio.create_task(self._refresh_turbo_markets())
            refresh.add_done_callback(self._log_turbo_refresh_failure)
            self._turbo_markets_refresh = refresh
        if cached is not None:
            return cached
        return await asyncio.shield(refresh)

    async def _refresh_turbo_markets(self) -> MarketsResponse:
        try:
            result = await self.api.get_markets(turbo=True, instant_pro=self._instant_pro_markets)
            self._turbo_markets_cache = result
            self._turbo_markets_updated_at = time.monotonic()
            return result
        finally:
            self._turbo_markets_refresh = None

    @staticmethod
    def _log_turbo_refresh_failure(refresh: asyncio.Task[MarketsResponse]) -> None:
        if not refresh.cancelled() and (error := refresh.exception()) is not None:
            logger.debug("Turbo market catalog refresh failed: %s", error)

    def _resolve_market(self, markets_resp: MarketsResponse, name_or_id: str) -> Market:
        """Resolve a market by pair name or hex ID."""
        for m in markets_resp.markets:
            if m.market_id == name_or_id or m.contract_id == name_or_id:
                return m
            if m.pair == name_or_id:
                return m
        raise O2Error(message=f"Market not found: {name_or_id}")

    async def _resolve_market_async(self, name_or_id: str) -> Market:
        markets_resp = await self._get_markets_cached()
        return self._resolve_market(markets_resp, name_or_id)

    async def _resolve_market_like_async(self, market: str | Market) -> Market:
        if isinstance(market, Market):
            return market
        return await self._resolve_market_async(market)

    async def _resolve_trading_market(
        self, market: str | Market, canonical: MarketsResponse | None = None
    ) -> Market:
        if self._instant_pro_markets or isinstance(market, TurboMarket):
            # Instant Pro trades only on its sidecar books.
            catalog = await self._get_turbo_markets_cached()
        else:
            catalog = canonical or await self._get_markets_cached()
        selected: Market | None
        if isinstance(market, str):
            selected = self._resolve_market(catalog, market)
        else:
            selected = next(
                (
                    m
                    for m in catalog.markets
                    if m.market_id == market.market_id and m.contract_id == market.contract_id
                ),
                None,
            )
            if selected is None:
                raise O2Error(message="Trading market unavailable; refresh before submitting")
        self._require_catalog_rule(selected, catalog)
        return selected

    def _require_catalog_rule(self, market: Market, catalog: MarketsResponse) -> None:
        """Raise unless ``market`` may be traded by this client.

        An Instant Pro client only trades the Turbo sidecar of a book flagged
        ``instant_pro`` whose quote asset is a non-primary margin pool's
        collateral (the same rule the market maker applies when it selects its
        books). Checked before any signing, since a session registration
        consumes the owner's nonce.
        """
        if not self._instant_pro_markets:
            return
        if not isinstance(market, TurboMarket):
            raise O2Error(
                message=(
                    f"Market {market.pair} ({market.contract_id}) is not an Instant Pro "
                    "sidecar: Instant Pro trades only on its Turbo sidecar books"
                )
            )
        if not market.instant_pro or not any(
            not pool.primary and pool.collateral_asset_id == market.quote.asset
            for pool in catalog.margin_pools
        ):
            raise O2Error(
                message=(
                    f"Market {market.pair} ({market.market_id}) is not a Turbo Instant "
                    "Pro market: it must be flagged instant_pro and quoted in an "
                    "Instant Pro margin pool's collateral"
                )
            )

    @staticmethod
    def _get_market_by_id(markets_resp: MarketsResponse, market_id: str) -> Market:
        for market in markets_resp.markets:
            if market.market_id == market_id:
                return market
        raise O2Error(message=f"Market ID not found: {market_id}")

    def _resolve_asset(self, markets_resp: MarketsResponse, symbol_or_id: str) -> tuple[str, int]:
        """Resolve an asset symbol or ID to (asset_id, decimals)."""
        for m in markets_resp.markets:
            if m.base.symbol == symbol_or_id or m.base.asset == symbol_or_id:
                return m.base.asset, m.base.decimals
            if m.quote.symbol == symbol_or_id or m.quote.asset == symbol_or_id:
                return m.quote.asset, m.quote.decimals
        raise O2Error(message=f"Asset not found: {symbol_or_id}")

    def _has_parallel_nonce_manager(self, owner_address: str) -> bool:
        session = self.session
        return (
            session is not None
            and session.owner_address == owner_address
            and session.nonce_manager is not None
        )
