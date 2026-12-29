"""Real broker data from the accepted T2 (28 Dec) and T3 (29 Dec) reconciliations
(operator-run GET-only scripts; copied verbatim from their output). Used only
to check that the orchestrator's verifier reproduces the accepted results.
"""
T2_ORDERS = [
    {"id": "e41b3083-5f8b-4e4f-ad00-8c2fa0ee38ae", "client_order_id": "fd73d1ca-a619-4baf-8f7c-71f5f9ea3941",
     "side": "sell", "type": "stop", "order_class": "bracket", "status": "canceled", "qty": "1", "filled_qty": "0",
     "filled_avg_price": None, "stop_price": "46.26", "submitted_at": "2026-12-28T15:30:20.432006Z",
     "filled_at": None, "canceled_at": "2026-12-28T16:30:32.370882Z", "replaced_at": None},
    {"id": "a032c9d0-7dcc-437f-baff-e4a57dc7a8e7", "client_order_id": "sTEST-VZ-t11", "side": "buy",
     "type": "market", "order_class": "bracket", "status": "filled", "qty": "1", "filled_qty": "1",
     "filled_avg_price": "51.4", "submitted_at": "2026-12-28T15:30:20.441728Z",
     "filled_at": "2026-12-28T15:30:21.977054Z", "canceled_at": None},
    {"id": "823b42b8-5fbb-42e8-918e-5741961b58b1", "client_order_id": "bd9b5c8b-2122-4e27-8397-3d025f07ad2c",
     "side": "sell", "type": "limit", "order_class": "bracket", "status": "canceled", "qty": "1", "filled_qty": "0",
     "limit_price": "61.68", "submitted_at": "2026-12-28T15:30:22.009331Z", "filled_at": None,
     "canceled_at": "2026-12-28T16:30:32.374382Z"},
    {"id": "ba2c3d85-ad75-48fe-bd75-694550fd1a84", "client_order_id": "sX-VZ-a032c9d07dcc-1", "side": "sell",
     "type": "market", "order_class": "", "status": "filled", "qty": "1", "filled_qty": "1",
     "filled_avg_price": "51.47", "submitted_at": "2026-12-28T16:30:39.053185932Z",
     "filled_at": "2026-12-28T16:30:39.542891462Z", "canceled_at": None},
]

T3_ORDERS = [
    {"id": "b3ec5ec4-235d-4d87-854c-f886e5bf19d0", "client_order_id": "a38e66b6-6560-4e32-8154-5f30a6c5c680",
     "side": "sell", "type": "stop", "order_class": "bracket", "status": "canceled", "qty": "1", "filled_qty": "0",
     "stop_price": "46.29", "created_at": "2026-12-29T15:30:12.811596Z", "submitted_at": "2026-12-29T15:30:12.811596Z",
     "filled_at": None, "canceled_at": "2026-12-29T16:30:15.501943Z", "replaced_at": None},
    {"id": "12de2e39-feb8-4e60-ad0f-292506689b68", "client_order_id": "sTEST-VZ-t12", "side": "buy",
     "type": "market", "order_class": "bracket", "status": "filled", "qty": "1", "filled_qty": "1",
     "filled_avg_price": "51.42", "submitted_at": "2026-12-29T15:30:12.819186Z",
     "filled_at": "2026-12-29T15:30:14.119521Z"},
    {"id": "d2b04c21-87b0-4fda-97cf-0c1203e76c0f", "client_order_id": "7c0d10dd-b95e-4174-8cfd-f10ab8976105",
     "side": "sell", "type": "limit", "order_class": "bracket", "status": "canceled", "qty": "1", "filled_qty": "0",
     "limit_price": "61.72", "submitted_at": "2026-12-29T15:30:14.13313Z", "canceled_at": "2026-12-29T16:30:15.504946Z"},
    {"id": "86f18a37-64ef-4402-98d6-edb9236083f4", "client_order_id": "1fc66840-dbbf-4c68-a50d-4d3740464608",
     "side": "sell", "type": "stop", "order_class": "oco", "status": "canceled", "qty": "1", "filled_qty": "0",
     "stop_price": "46.28", "created_at": "2026-12-29T16:30:22.831752Z", "submitted_at": "2026-12-29T16:30:22.831752Z",
     "canceled_at": "2026-12-29T16:30:29.618491Z"},
    {"id": "e7bc4586-6685-4cb3-b55f-c9c43cb29bfe", "client_order_id": "sP-VZ-12de2e39feb8-1", "side": "sell",
     "type": "limit", "order_class": "oco", "status": "replaced", "qty": "1", "filled_qty": "0",
     "limit_price": "77.13", "submitted_at": "2026-12-29T16:30:22.840717Z", "replaced_at": "2026-12-29T16:30:28.510277Z",
     "replaced_by": "c8bb87d6-1518-4720-9bce-7ad48fa12ea3"},
    {"id": "c8bb87d6-1518-4720-9bce-7ad48fa12ea3", "client_order_id": "sR-VZ-12de2e39feb8-1", "side": "sell",
     "type": "limit", "order_class": "oco", "status": "filled", "qty": "1", "filled_qty": "1",
     "filled_avg_price": "51.32", "limit_price": "51.26", "submitted_at": "2026-12-29T16:30:28.510278Z",
     "filled_at": "2026-12-29T16:30:29.617233Z", "replaces": "e7bc4586-6685-4cb3-b55f-c9c43cb29bfe"},
]

T3_LEDGER = {
    "trades": [{"action": "buy", "qty": "1", "price": "51.42", "ledger_key": "buy:12de2e39-feb8-4e60-ad0f-292506689b68"},
               {"action": "sell", "qty": "1", "price": "51.32", "ledger_key": "sell:c8bb87d6-1518-4720-9bce-7ad48fa12ea3"}],
    "closed": [{"entry_order_id": "12de2e39-feb8-4e60-ad0f-292506689b68",
                "exit_order_ids": ["c8bb87d6-1518-4720-9bce-7ad48fa12ea3"], "pnl": "-0.10", "ledger_version": "b1"}],
    "allocations": [{"entry_order_id": "12de2e39-feb8-4e60-ad0f-292506689b68",
                     "exit_order_id": "c8bb87d6-1518-4720-9bce-7ad48fa12ea3"}],
    "dup_keys": 0, "dup_entries": 0, "outstanding": 0,
}
