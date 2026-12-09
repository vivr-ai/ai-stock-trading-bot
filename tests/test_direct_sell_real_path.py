"""Decision AM §5 / added check 1: the direct test sell exercised through the
REAL Strategy._do_sell -> AlpacaBroker.close_position code (only the HTTP
primitives are faked): isolation from the exit manager, lease/order guard,
order ownership, failed-close recovery and the protection hold-off, which
depends on broker evidence and is capped at 2 minutes."""
import time
from types import SimpleNamespace

import pytest

from bot.trading.alpaca_client import AlpacaBroker, BrokerSnapshot, OrderRejected
from tests.test_exit_manager_strategy import SENT, make


class Real(AlpacaBroker):
    def __init__(self):                       # no network: primitives below replace HTTP
        self.allow_submit, self.mode, self.env_tag = True, "paper", "s"
        self.orders, self.cancelled, self.lease_ok, self.reject = [], [], True, False
        self.order_guard = lambda kind: (self.lease_ok, "lease not held")
        self.last_order_problem = None

    def cancel_orders_for(self, symbol):
        self.cancelled.append(symbol)

    def positions_snapshot(self):
        return BrokerSnapshot(True, {"VZ": {"qty": 1.0}}, "")

    def last_fill(self, symbol, side=None):
        return SimpleNamespace(order_id="44684d13-aaaa")

    def symbol_orders_snapshot(self, symbol, after_iso=None):
        return BrokerSnapshot(True, list(self.orders), "")

    def submit_order_once(self, body, kind, what):
        self._guard(kind, what)
        if self.reject:
            raise OrderRejected("rejected: test")
        o = dict(id=f"o{len(self.orders) + 1}", status="new", side="sell", symbol=body["symbol"],
                 qty=float(body["qty"]), filled_qty=0.0, client_order_id=body["client_order_id"])
        self.orders.append(o)
        return o


def strat():
    s = make()
    s.exit_manager = SimpleNamespace(exits={}, request=lambda *a: (_ for _ in ()).throw(AssertionError("xm")))
    s.broker = Real()
    s.sweeps = []
    s.protection = SimpleNamespace(sweep=lambda: s.sweeps.append(1))
    s.trade_logger = SimpleNamespace(log=lambda *a, **k: None)
    s.closed_trade_logger = None
    s.state = SimpleNamespace(pop_open=lambda sym: None, peek_open=lambda sym: None)
    s.ledger = None
    return s


def test_accepted_direct_sell_owns_protection_only_with_broker_evidence_and_max_2_min():
    s = strat()
    assert s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True) is True
    x = s.broker.orders[-1]
    assert x["client_order_id"].startswith("sX-VZ-") and s.broker.cancelled == ["VZ"]   # legs cancelled first
    assert s.direct_sell_in_progress("VZ", {"qty": 1}, s.broker.orders) is True
    assert s.direct_sell_in_progress("VZ", {"qty": 1}, None) is False                   # no evidence, no hold
    x["status"] = "canceled"
    assert s.direct_sell_in_progress("VZ", {"qty": 1}, s.broker.orders) is False        # sell gone -> protect
    x["status"] = "new"
    s._direct_sells["VZ"] -= 121                                                         # 2-minute cap
    assert s.direct_sell_in_progress("VZ", {"qty": 1}, s.broker.orders) is False


def test_second_direct_sell_is_not_stacked_on_a_working_one():
    s = strat()
    s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True)
    s._direct_sells.clear()
    assert s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True) is False
    assert len(s.broker.orders) == 1                                                     # order ownership


@pytest.mark.parametrize("why", ["lease", "rejected"])
def test_failed_close_releases_the_hold_and_runs_protection_recovery(why):
    s = strat()
    if why == "lease":
        s.broker.lease_ok = False
    else:
        s.broker.reject = True
    assert s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True) is False
    assert s.broker.orders == [] and s.sweeps == [1]                                     # protection re-checked
    assert not s.direct_sell_marked("VZ")
    assert s.direct_sell_in_progress("VZ", {"qty": 1}, s.broker.orders) is False


def test_after_restart_no_in_memory_hold_survives():
    s = strat()
    s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True)
    s2 = strat()
    s2.broker = s.broker                                    # same broker state, fresh process
    assert s2.direct_sell_in_progress("VZ", {"qty": 1}, s.broker.orders) is False


def test_direct_sell_never_runs_alongside_the_exit_manager():
    s = strat()
    s.exit_manager.exits = {"VZ": object()}
    assert s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True) is False
    assert s.broker.orders == [] and s.broker.cancelled == []


def test_an3_hold_off_only_while_the_sell_covers_the_remaining_position():
    s = strat()
    s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True)
    x = s.broker.orders[-1]
    assert s.direct_sell_in_progress("VZ", {"qty": 1}, s.broker.orders) is True
    assert s.direct_sell_in_progress("VZ", {"qty": 3}, s.broker.orders) is False    # remainder uncovered
    x["qty"], x["filled_qty"], x["status"] = 4.0, 2.0, "partially_filled"
    assert s.direct_sell_in_progress("VZ", {"qty": 2}, s.broker.orders) is True
    assert s.direct_sell_in_progress("VZ", {"qty": 3}, s.broker.orders) is False
    assert s.direct_sell_in_progress("VZ", None, s.broker.orders) is False          # no position evidence
