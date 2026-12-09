"""Workstream B1: the shared order/fill resolver and side normalisation."""
from decimal import Decimal
from enum import Enum
from types import SimpleNamespace

import pytest

from bot.trading import order_resolver as r
from bot.trading.alpaca_client import AlpacaBroker, BrokerSnapshot


class OrderSide(str, Enum):          # the alpaca-py shape
    BUY = "buy"
    SELL = "sell"


def test_side_normalisation_handles_enums_and_their_str_forms():
    assert str(OrderSide.SELL) in ("OrderSide.SELL", "sell")
    for v in (OrderSide.SELL, "OrderSide.SELL", "SELL", "sell", " Sell "):
        assert r.norm_side(v) == "sell"
    assert r.norm_side(None) == ""


def test_last_fill_side_filter_matches_alpaca_enum_sides():
    """L23: the exact production bug - side filter never matched an enum side."""
    b = AlpacaBroker.__new__(AlpacaBroker)
    sell = SimpleNamespace(id="s1", side=OrderSide.SELL, filled_avg_price="48.53", filled_qty="1",
                           filled_at="2026-12-04T16:30:21Z")
    buy = SimpleNamespace(id="b1", side=OrderSide.BUY, filled_avg_price="49.16", filled_qty="1", filled_at="")
    b._trading = SimpleNamespace(get_orders=lambda req: [sell, buy])
    b._retry = lambda fn, what: fn()
    f = b.last_fill("VZ", side="sell")
    assert f is not None and f.order_id == "s1" and f.filled_avg_price == 48.53 and f.side == "sell"
    assert b.last_fill("VZ", side="buy").order_id == "b1"


def test_decimal_parsing_is_exact():
    assert r.dec("48.53") == Decimal("48.53")
    assert r.dec(48.53) == Decimal("48.53")
    assert r.dec("0.000123456789") == Decimal("0.000123456789")
    assert r.dec(None) is None and r.dec("") is None and r.dec("x") is None
    pnl = (r.dec("48.53") - r.dec("49.16")) * r.dec("1")
    assert pnl == Decimal("-0.63") and str(pnl) == "-0.63"          # vs float -0.6299999999999955


def O(**k):
    base = {"id": "o1", "client_order_id": "c1", "symbol": "VZ", "side": "sell", "type": "limit",
            "status": "new", "qty": "10", "filled_qty": "0", "filled_avg_price": None}
    base.update(k)
    return base


@pytest.mark.parametrize("o,state,terminal", [
    (O(), "unfilled", False),
    (O(status="partially_filled", filled_qty="3", filled_avg_price="10.01"), "partial", False),
    (O(status="filled", filled_qty="10", filled_avg_price="10.015"), "filled", True),
    (O(status="canceled", filled_qty="4", filled_avg_price="10.2"), "cancelled", True),
    (O(status="canceled"), "cancelled", True),
    (O(status="expired"), "cancelled", True),
    (O(status="rejected"), "rejected", True),
    (O(status="replaced", replaced_by="o2"), "replaced", True),
    (O(status="done_for_day", filled_qty="2", filled_avg_price="9"), "partial", False),
    (O(status="OrderStatus.FILLED", filled_qty="10", filled_avg_price="10"), "filled", True),
])
def test_states(o, state, terminal):
    f = r.from_order(o)
    assert (f.state, f.terminal) == (state, terminal)


@pytest.mark.parametrize("o", [
    O(status="filled", filled_qty="0"),                                  # filled, nothing executed
    O(status="partially_filled", filled_qty="3"),                         # executions without a price
    O(status="filled", filled_qty="11", filled_avg_price="1"),           # more filled than ordered
    O(status="rejected", filled_qty="1", filled_avg_price="1"),          # rejected with executions
    O(status="weird"),
])
def test_contradictions_are_unknown(o):
    assert r.from_order(o).state == "unknown"


def test_resolve_unreadable_or_mismatched_is_unknown():
    b = SimpleNamespace(order_snapshot=lambda oid: BrokerSnapshot(False, None, "timeout"))
    assert r.resolve_order(b, "o1").state == "unknown"
    b = SimpleNamespace(order_snapshot=lambda oid: BrokerSnapshot(True, O(id="other"), ""))
    assert r.resolve_order(b, "o1").state == "unknown"
    assert r.resolve_order(SimpleNamespace(), "o1").state == "unknown"
    assert r.resolve_order(b, "").state == "unknown"


def test_leg_roles():
    assert r.leg_role(O(side="buy")) == "entry"
    assert r.leg_role(O(type="stop", group_role="stop_loss")) == "stop"
    assert r.leg_role(O(type="limit", group_role="take_profit")) == "take_profit"
    assert r.leg_role(O(type="limit", parent_id="p")) == "take_profit"
    assert r.leg_role(O(type="market")) == "bot_sell"
    assert r.leg_role(O(type="limit", client_order_id="sR-VZ-x-1"), "s") == "exit_manager"
    assert r.leg_role(O(type="market", client_order_id="sX-VZ-x-1"), "s") == "exit_manager"
    assert r.leg_role(O(type="stop", client_order_id="sP-VZ-x-1"), "s") == "stop"


def test_bracket_legs_are_resolved_with_their_parent():
    entry = O(id="e1", side="buy", type="market", status="filled", filled_qty="1", filled_avg_price="49.16",
              legs=[O(id="tp", type="limit", status="replaced", replaced_by="r1"),
                    O(id="sl", type="stop", status="canceled")])
    f = r.from_order(entry)
    assert f.leg_role == "entry" and [(l.order_id, l.leg_role, l.parent_id) for l in f.legs] == [
        ("tp", "take_profit", "e1"), ("sl", "stop", "e1")]


def test_vwap():
    assert r.vwap([(Decimal(40), Decimal("52.10")), (Decimal(60), Decimal("48.95"))]) == Decimal("50.21")
    assert r.vwap([]) is None
