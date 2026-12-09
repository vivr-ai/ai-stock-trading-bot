"""Stage 6b: strategy routes decided exits to the exit manager only when it is
enabled, and books the ledger from the actual fill."""
from types import SimpleNamespace

from bot.reliability import exit_manager as em
from bot.trading.strategy import SentimentStrategy

SENT = SimpleNamespace(score=-6.0, label="negative", article_count=4, rationale="r",
                       positive_count=0, negative_count=3)


class Rec:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name, k))


def make(state=None):
    s = SentimentStrategy.__new__(SentimentStrategy)
    s.cfg = SimpleNamespace(risk=SimpleNamespace(dry_run=False))
    s.recorder = Rec()
    s.broker = SimpleNamespace(env_tag="s", close_position=lambda sym: (_ for _ in ()).throw(
        AssertionError("close_position must not run when the exit manager is on")))
    s.exit_manager = None if state is None else SimpleNamespace(request=lambda sym, reason: state)
    s._protected_this_cycle = set()
    return s


def test_exit_manager_off_uses_close_position():
    s = make()
    s.broker.close_position = lambda sym: None
    s.broker.last_order_problem = "x"
    s.protection = None
    assert s._do_sell("AAPL", SENT, "sentiment") is False      # today's path ran


def test_underway_states_count_as_sold_others_do_not():
    for state, expected in [(em.REPRICING, True), (em.EXIT_WORKING, True), (em.RECONCILED, True),
                            (em.EXIT_REQUESTED, False), (em.ESCALATED, False), (em.UNCERTAIN, False)]:
        s = make(state)
        assert s._do_sell("AAPL", SENT, "sentiment") is expected, state
        assert any(n == "record_decision" and k["decision"] == "sell_requested" for n, k in s.recorder.calls)


def test_managed_exit_ledger_uses_fill_price_and_skips_fills_that_are_not_ours():
    s = make(em.REPRICING)
    logged = []
    s.closed_trade_logger = SimpleNamespace(log=lambda *a, **k: logged.append(a) or -5.0)
    s.state = SimpleNamespace(pop_open=lambda sym: {"qty": 10, "entry_price": 100.0, "entry_time": 1.0})
    s._record_managed_exit("AAPL", "sentiment", {"client_order_id": "alpaca-stop-leg",
                                                 "filled_avg_price": 90.0, "filled_qty": 10})
    assert logged == [] and not s.recorder.calls                # stop filled: auto-exit path logs it
    s._record_managed_exit("AAPL", "sentiment", {"client_order_id": "sR-AAPL-abc-1", "id": "o9",
                                                 "filled_avg_price": 99.5, "filled_qty": 10})
    assert logged[0][3] == 99.5
    closed = [k for n, k in s.recorder.calls if n == "record_closed_trade"][0]
    assert closed["exit_price"] == 99.5 and closed["exit_reason"] == "sentiment"


def test_test_hook_bypass_uses_the_bots_own_sell_even_with_the_exit_manager_on():
    s = make(em.REPRICING)
    s.exit_manager = SimpleNamespace(request=lambda sym, reason: (_ for _ in ()).throw(
        AssertionError("exit manager must not be used by the direct test hook")))
    called = []
    s.broker.close_position = lambda sym: called.append(sym)        # returns None -> failure branch
    s.broker.last_order_problem = "x"
    s.protection = None
    assert s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True) is False
    assert called == ["VZ"]


class Ledger:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name, a, k))


def _with_ledger(s):
    s.ledger = Ledger()
    s.state = SimpleNamespace(pop_open=lambda sym: None, peek_open=lambda sym: None)
    s.trade_logger = SimpleNamespace(log=lambda *a, **k: None)
    boom = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no market/last_fill price in B paths"))  # noqa: E731
    s.broker.latest_price = boom
    s.broker.last_fill = boom
    return s


def test_b_bot_sell_path_records_provisional_and_never_prices_from_market():
    s = _with_ledger(make())
    s.broker.close_position = lambda sym: SimpleNamespace(order_id="S1", qty=1, status="accepted",
                                                         filled_avg_price=None)
    s.protection = None
    assert s._do_sell("VZ", SENT, "sentiment -6") is True
    name, a, k = s.ledger.calls[0]
    assert name == "sell_submitted" and a[:2] == ("VZ", "S1") and a[3] is None
    assert not [c for c in s.recorder.calls if c[0] in ("record_trade", "record_closed_trade")]


def test_b_managed_and_auto_exit_paths_go_through_the_ledger():
    s = _with_ledger(make(em.REPRICING))
    s._record_managed_exit("VZ", "TEST exit t09", {"client_order_id": "sR-VZ-x-1", "id": "R1",
                                                   "filled_avg_price": 48.53, "filled_qty": 1})
    s._log_auto_exit("VZ")
    assert [c[0] for c in s.ledger.calls] == ["on_exit", "broker_side_exit"]
    assert s.ledger.calls[0][1] == ("VZ", ["R1"])
    assert not [c for c in s.recorder.calls if c[0] in ("record_trade", "record_closed_trade")]


# ---- Decision AL §6: the direct test sell is exclusive with the exit manager ----
def test_direct_sell_refused_while_the_exit_manager_owns_the_exit():
    s = make(em.REPRICING)
    s.exit_manager.exits = {"VZ": object()}
    s.broker.close_position = lambda sym: (_ for _ in ()).throw(AssertionError("must not sell"))
    assert s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True) is False


def test_exit_manager_not_engaged_while_a_direct_sell_is_in_flight_and_protection_holds_off():
    s = make(em.REPRICING)
    s.exit_manager.exits = {}
    s.broker.close_position = lambda sym: None          # sell outcome pending/failed: marker set first
    s.broker.last_order_problem = "x"
    s.protection = None
    s._do_sell("VZ", SENT, "TEST exit t20", entry_path="TEST", bypass_exit_manager=True)
    assert s.direct_sell_in_progress("VZ")
    asked = []
    s.exit_manager.request = lambda sym, reason: asked.append(sym)
    assert s._do_sell("VZ", SENT, "sentiment -6") is False and asked == []
    s._direct_sells["VZ"] -= s.DIRECT_SELL_HOLD_S + 1   # bounded: expires
    assert not s.direct_sell_in_progress("VZ")
