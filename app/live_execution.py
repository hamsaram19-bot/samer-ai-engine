"""Toobit futures order intent validation and live-release implementation state."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import re
from typing import Any, Mapping


class LiveExecutionBlocked(RuntimeError):
    """Raised when an execution capability is not available."""


class InvalidOrderIntent(ValueError):
    """Raised when an order intent is malformed or violates exchange filters."""


@dataclass(frozen=True)
class ContractFilters:
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal = Decimal("0")
    # Toobit USDT-M quantity rules: LOT_SIZE values are underlying-asset units,
    # while order quantity is contracts. Keep legacy fields for local-only callers.
    contract_multiplier: Decimal = Decimal("1")
    min_qty_underlying: Decimal | None = None
    max_qty_underlying: Decimal | None = None
    step_size_underlying: Decimal | None = None
    quantity_precision: Decimal | None = None
    can_open: bool = True

    @classmethod
    def from_toobit_spec(cls, spec: Mapping[str, Any]) -> "ContractFilters":
        """Build exact filters from /api/market/contracts/{symbol} output."""
        try:
            if spec.get("quantity_unit") != "contracts" or spec.get("lot_size_unit") != "underlying_asset":
                raise ValueError("unexpected_quantity_units")
            if spec.get("inverse") is not False or spec.get("can_open") is not True:
                raise ValueError("contract_not_openable_or_not_linear")
            return cls(
                tick_size=Decimal(str(spec["tick_size_price"])),
                step_size=Decimal(str(spec["step_size_underlying"])),
                min_qty=Decimal(str(spec["min_qty_underlying"])),
                max_qty=Decimal(str(spec["max_qty_underlying"])),
                min_notional=Decimal(str(spec.get("min_notional_usdt", "0"))),
                contract_multiplier=Decimal(str(spec["contract_multiplier"])),
                min_qty_underlying=Decimal(str(spec["min_qty_underlying"])),
                max_qty_underlying=Decimal(str(spec["max_qty_underlying"])),
                step_size_underlying=Decimal(str(spec["step_size_underlying"])),
                quantity_precision=Decimal(str(spec["quantity_precision_step"])),
                can_open=True,
            )
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise InvalidOrderIntent("invalid_toobit_contract_spec") from None


@dataclass(frozen=True)
class PreparedOrder:
    symbol: str
    side: str
    order_type: str
    quantity: str
    price: str | None
    client_order_id: str


# The live route enforces fresh account reads, Toobit contract filters,
# minimum-compliant quantity, a manual emergency kill switch, and an
# immutable client-order ledger. Leverage and position protection are manual.
# The strategy loop remains separately opt-in through SAMER_LIVE_TRADING_ENABLED.
LIVE_SUBMISSION_IMPLEMENTED = True
# The pure risk evaluator is not yet wired to fresh live portfolio and daily-PnL
# snapshots at the final order boundary. Keep this false until that integration
# and its fault tests are complete.
LIVE_RISK_CONTROLS_ENFORCED = False


def live_release_gates_satisfied() -> bool:
    """Require both the order path and enforceable live risk controls."""
    return LIVE_SUBMISSION_IMPLEMENTED and LIVE_RISK_CONTROLS_ENFORCED


def live_trading_environment_enabled() -> bool:
    """Require the explicit operator-controlled production release flag."""
    import os

    return os.getenv("SAMER_LIVE_TRADING_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise InvalidOrderIntent(f"invalid_{field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise InvalidOrderIntent(f"invalid_{field}") from None
    if not result.is_finite() or result <= 0:
        raise InvalidOrderIntent(f"invalid_{field}")
    return result


def normalize_futures_symbol(symbol: str) -> str:
    value = str(symbol or "").strip().upper()
    if value.startswith("TBV_"):
        value = value[4:]
    if re.fullmatch(r"[A-Z0-9]+USDT", value):
        value = f"{value[:-4]}-SWAP-USDT"
    if not re.fullmatch(r"[A-Z0-9]+-SWAP-USDT", value):
        raise InvalidOrderIntent("invalid_futures_symbol")
    return value


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0 or not step.is_finite():
        raise InvalidOrderIntent("invalid_exchange_step")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def prepare_order_intent(
    *,
    symbol: str,
    side: str,
    order_type: str,
    quantity: Any,
    client_order_id: str,
    filters: ContractFilters,
    price: Any | None = None,
    market_reference_price: Any | None = None,
) -> PreparedOrder:
    """Validate and normalize an order locally; this function never contacts Toobit."""
    normalized_symbol = normalize_futures_symbol(symbol)
    normalized_side = str(side or "").strip().upper()
    normalized_type = str(order_type or "").strip().upper()
    if normalized_side not in {"BUY", "SELL"}:
        raise InvalidOrderIntent("invalid_side")
    if normalized_type not in {"MARKET", "LIMIT"}:
        raise InvalidOrderIntent("invalid_order_type")
    if filters.quantity_precision is not None and not filters.can_open:
        raise InvalidOrderIntent("contract_opening_not_allowed")

    cid = str(client_order_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", cid):
        raise InvalidOrderIntent("invalid_client_order_id")

    qty = _decimal(quantity, "quantity")
    if filters.quantity_precision is not None:
        precision_step = _decimal(filters.quantity_precision, "quantity_precision")
        qty = _floor_step(qty, precision_step)
        multiplier = _decimal(filters.contract_multiplier, "contract_multiplier")
        underlying_qty = qty * multiplier
        min_underlying = _decimal(filters.min_qty_underlying, "min_qty_underlying")
        max_underlying = _decimal(filters.max_qty_underlying, "max_qty_underlying")
        underlying_step = _decimal(filters.step_size_underlying, "step_size_underlying")
        if (
            qty <= 0
            or underlying_qty < min_underlying
            or underlying_qty > max_underlying
            or underlying_qty / underlying_step != (underlying_qty / underlying_step).to_integral_value()
        ):
            raise InvalidOrderIntent("quantity_outside_exchange_filters")
    else:
        # Legacy local-only filter mode. Live Toobit preparation must use the
        # complete exchangeInfo-backed rules above.
        qty = _floor_step(qty, filters.step_size)
        if qty < filters.min_qty or qty > filters.max_qty:
            raise InvalidOrderIntent("quantity_outside_exchange_filters")

    normalized_price: Decimal | None = None
    if normalized_type == "LIMIT":
        normalized_price = _decimal(price, "price")
        normalized_price = _floor_step(normalized_price, filters.tick_size)
        if normalized_price <= 0:
            raise InvalidOrderIntent("price_below_tick_size")
    elif price is not None:
        raise InvalidOrderIntent("market_order_must_not_include_limit_price")

    # For quantity-based MARKET orders Toobit does not require a client-side
    # reference price. Risk sizing must use a separate fresh mark/price snapshot.
    # MIN_NOTIONAL applies to valueQuantity orders, not this contract-quantity path.

    return PreparedOrder(
        symbol=normalized_symbol,
        side=normalized_side,
        order_type=normalized_type,
        quantity=format(qty.normalize(), "f"),
        price=format(normalized_price.normalize(), "f") if normalized_price is not None else None,
        client_order_id=cid,
    )


class ToobitExecutionAdapter:
    """Intentionally inert adapter: all exchange mutations fail closed."""

    def __init__(self) -> None:
        self.blockers = ("LIVE_SUBMISSION_NOT_IMPLEMENTED",)

    def prepare(self, **intent: Any) -> PreparedOrder:
        return prepare_order_intent(**intent)

    async def submit(self, order: PreparedOrder) -> None:
        # Keep this unconditional. Do not add a credential/env bypass here.
        raise LiveExecutionBlocked(",".join(self.blockers))

    async def cancel(self, symbol: str, client_order_id: str) -> None:
        raise LiveExecutionBlocked(",".join(self.blockers))


# Local reconciliation model only. It has no persistence or exchange transport.
from enum import Enum


class OrderState(str, Enum):
    SUBMITTING = "SUBMITTING"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


@dataclass
class OrderRecord:
    intent: PreparedOrder
    original_quantity: Decimal
    executed_quantity: Decimal = Decimal("0")
    state: OrderState = OrderState.SUBMITTING
    exchange_order_id: str | None = None
    cancel_requested: bool = False


class OrderLifecycleError(ValueError):
    """Raised when an exchange update is inconsistent or out of sequence."""


class LocalOrderReconciliationBook:
    """Deterministic in-memory model for tests; not a production order ledger.

    Repeated registration with the same client ID and same immutable intent
    returns the existing record and never creates a second record. A conflicting
    intent under the same ID is rejected.
    """

    _TERMINAL = {OrderState.FILLED, OrderState.CANCELED, OrderState.REJECTED}

    def __init__(self) -> None:
        self._orders: dict[str, OrderRecord] = {}

    def register_submission(self, intent: PreparedOrder) -> OrderRecord:
        quantity = _decimal(intent.quantity, "quantity")
        existing = self._orders.get(intent.client_order_id)
        if existing is not None:
            if existing.intent != intent:
                raise OrderLifecycleError("client_order_id_conflict")
            return existing
        record = OrderRecord(intent=intent, original_quantity=quantity)
        self._orders[intent.client_order_id] = record
        return record

    def restore_record(self, record: OrderRecord) -> OrderRecord:
        """Restore one persisted record without exposing the internal order map."""
        if not isinstance(record, OrderRecord):
            raise OrderLifecycleError("invalid_order_record")
        client_order_id = record.intent.client_order_id
        existing = self._orders.get(client_order_id)
        if existing is not None and existing != record:
            raise OrderLifecycleError("client_order_id_conflict")
        self._orders[client_order_id] = record
        return record

    def get(self, client_order_id: str) -> OrderRecord:
        try:
            return self._orders[client_order_id]
        except KeyError:
            raise OrderLifecycleError("unknown_client_order_id") from None

    def mark_unknown(self, client_order_id: str) -> OrderRecord:
        record = self.get(client_order_id)
        if record.state in self._TERMINAL:
            raise OrderLifecycleError("terminal_order_cannot_become_unknown")
        record.state = OrderState.UNKNOWN
        return record

    def acknowledge(self, client_order_id: str, exchange_order_id: str) -> OrderRecord:
        record = self.get(client_order_id)
        exchange_id = str(exchange_order_id or "").strip()
        if not exchange_id:
            raise OrderLifecycleError("missing_exchange_order_id")
        if record.state in self._TERMINAL:
            raise OrderLifecycleError("terminal_order_cannot_be_acknowledged")
        if record.exchange_order_id and record.exchange_order_id != exchange_id:
            raise OrderLifecycleError("exchange_order_id_conflict")
        record.exchange_order_id = exchange_id
        if record.cancel_requested:
            record.state = OrderState.CANCEL_PENDING
        elif record.executed_quantity > 0:
            # An acknowledgement can arrive after an UNKNOWN transition. The
            # cumulative executed quantity is authoritative: do not regress a
            # partially filled order to ACKNOWLEDGED.
            record.state = OrderState.PARTIALLY_FILLED
        else:
            record.state = OrderState.ACKNOWLEDGED
        return record

    def request_cancel(self, client_order_id: str) -> OrderRecord:
        record = self.get(client_order_id)
        if record.state not in {OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED}:
            raise OrderLifecycleError("cancel_not_allowed_in_current_state")
        record.cancel_requested = True
        record.state = OrderState.CANCEL_PENDING
        return record

    def apply_exchange_update(
        self, client_order_id: str, *, status: str, executed_quantity: Any
    ) -> OrderRecord:
        record = self.get(client_order_id)
        normalized = str(status or "").strip().upper()
        allowed = {"NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED"}
        if normalized not in allowed:
            raise OrderLifecycleError("unsupported_exchange_order_status")
        try:
            executed = Decimal("0") if executed_quantity is None else Decimal(str(executed_quantity))
        except (InvalidOperation, ValueError, TypeError):
            raise OrderLifecycleError("invalid_executed_quantity") from None
        if not executed.is_finite() or executed < 0:
            raise OrderLifecycleError("invalid_executed_quantity")
        if executed < record.executed_quantity:
            raise OrderLifecycleError("executed_quantity_regressed")
        if executed > record.original_quantity:
            raise OrderLifecycleError("executed_quantity_exceeds_original")

        if record.state in self._TERMINAL:
            if normalized != record.state.value or executed != record.executed_quantity:
                raise OrderLifecycleError("terminal_order_update_conflict")
            return record

        if normalized == "NEW":
            if executed != 0:
                raise OrderLifecycleError("new_order_has_execution")
            record.state = (
                OrderState.CANCEL_PENDING
                if record.cancel_requested
                else OrderState.ACKNOWLEDGED
            )
        elif normalized == "PARTIALLY_FILLED":
            if not (Decimal("0") < executed < record.original_quantity):
                raise OrderLifecycleError("invalid_partial_fill_quantity")
            # A fill can race with an outstanding cancel request. Preserve the
            # pending-cancel state until the exchange confirms CANCELED or FILLED.
            record.state = (
                OrderState.CANCEL_PENDING
                if record.cancel_requested
                else OrderState.PARTIALLY_FILLED
            )
        elif normalized == "FILLED":
            if executed != record.original_quantity:
                raise OrderLifecycleError("filled_quantity_mismatch")
            record.state = OrderState.FILLED
        elif normalized == "CANCELED":
            record.state = OrderState.CANCELED
        elif normalized == "REJECTED":
            if executed != 0:
                raise OrderLifecycleError("rejected_order_has_execution")
            record.state = OrderState.REJECTED

        record.executed_quantity = executed
        return record
