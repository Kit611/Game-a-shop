"""Блок 11: пакетная симуляция должна давать ровно то же, что дни по одному."""
import time

import pytest
from django.core.management import call_command

from game import engine, rules
from game.models import (AdaptationLog, AdaptationParam, AutomationEvent, AutomationRule, DailyStat, GameState, Operation,
                         StockItem, Store)
from .helpers import head, prod


def snapshot():
    ops = [(o.game_day, o.type, o.store.name, o.product.name if o.product else None, o.qty,
            o.unit_price, o.unit_cost, o.cash_delta, o.wallet_delta, o.cash_after, o.stock_after,
            o.note, bool(o.rule_id))
           for o in Operation.objects.select_related("store", "product").order_by("id")]
    events = [(e.game_day, e.status, e.store.name, e.product.name, e.stock_before, e.ordered_qty,
               e.reason, e.operation_id is not None)
              for e in AutomationEvent.objects.select_related("store", "product").order_by("id")]
    stats = list(DailyStat.objects.order_by("id").values_list(
        "game_day", "store__name", "product__name", "demand", "sold", "lost", "revenue", "cogs"))
    stores = list(Store.objects.order_by("id").values_list("name", "cash", "stage"))
    stock = list(StockItem.objects.order_by("store_id", "product_id").values_list("qty", "sell_price"))
    params = list(AdaptationParam.objects.order_by("store_id", "product_id")
                  .values_list("store__name", "product__name", "demand_coef", "updated_day"))
    alog = list(AdaptationLog.objects.order_by("id").values_list(
        "game_day", "store__name", "product__name", "old_coef", "new_coef", "sold_7d",
        "expected_7d", "lost_share", "reason"))
    gs = GameState.objects.get()
    return {"params": params, "alog": alog, "ops": ops, "events": events, "stats": stats, "stores": stores, "stock": stock,
            "day": gs.day, "stage": gs.stage}


def setup_rules(names=("Хлеб", "Молоко")):
    for n in names:
        engine.create_rule(head(), prod(n), 15, 30)


def fresh(setup=setup_rules):
    engine.reset_game()
    setup()


def compare(days, setup=setup_rules, batches=None):
    """Эталон: next_day() по одному. Затем та же игра с нуля через simulate_days."""
    fresh(setup)
    for _ in range(days):
        engine.next_day()
    ref = snapshot()
    assert engine.reconcile()["ok"]
    fresh(setup)
    for chunk in (batches or [days]):
        engine.simulate_days(chunk, stop_when_idle=False)
    got = snapshot()
    assert engine.reconcile()["ok"]
    for key in ref:
        assert got[key] == ref[key], key
    return ref


def test_batch_equals_day_by_day_with_stage_unlocks(game):
    ref = compare(70, batches=[25, 45])
    assert ref["alog"], "адаптация должна была сработать, иначе сверка пустая"
    assert ref["stage"] == "shop"             # переход случился внутри пакета (25 + 45 дней)
    assert any(o[1] == "stage_unlock" for o in ref["ops"])


def test_single_batch_with_both_unlocks_inside(game, monkeypatch):
    monkeypatch.setitem(rules.STAGE_RULES, "shop", {"revenue": 3_000, "sales": 8})
    monkeypatch.setitem(rules.STAGE_RULES, "chain", {"profit": 8_000, "sales": 30})
    ref = compare(40)
    assert ref["stage"] == "chain"
    assert sum(1 for o in ref["ops"] if o[1] == "stage_unlock") == 2


def test_network_with_rules_for_all_stores(game, monkeypatch):
    monkeypatch.setitem(rules.STAGE_RULES, "shop", {"revenue": 1, "sales": 1})
    monkeypatch.setitem(rules.STAGE_RULES, "chain", {"revenue": 2, "sales": 2})

    def setup():
        engine.simulate_days(3, stop_when_idle=False)       # откроет этапы
        from .helpers import add_capital, fund_wallet
        fund_wallet(30_000)
        engine.open_store()
        engine.create_rules_all_stores(prod("Хлеб"), 12, 25)
        engine.create_rules_all_stores(prod("Яйца (10 шт.)"), 8, 20)

    ref = compare(30, setup=setup)
    assert len({e[2] for e in ref["events"]}) >= 2


@pytest.mark.parametrize("bad", [0, -1, 366, "5", 2.5, None, True])
def test_days_validation(game, bad):
    with pytest.raises(engine.InvalidQuantity):
        engine.simulate_days(bad)
    assert GameState.objects.get().day == 1


def test_stops_when_idle(game):
    s = engine.simulate_days(30)               # правил нет: товар кончается
    assert s["stopped"]["code"] == "idle"
    assert 0 < s["days_done"] < 30
    assert s["new_day"] == GameState.objects.get().day == 1 + s["days_done"]
    assert engine.reconcile()["ok"]
    # повторный запуск сразу останавливается, ничего не меняя
    again = engine.simulate_days(5)
    assert again["days_done"] == 0 and again["stopped"]["day"] == s["new_day"]
    assert again["operations"] == 0 and again["to_day"] is None


def test_no_stop_when_rule_can_fire(game):
    setup_rules()
    s = engine.simulate_days(40)
    assert s["stopped"] is None and s["days_done"] == 40


def test_deadlock_code(game):
    StockItem.objects.update(qty=0)
    Store.objects.update(cash=5)
    s = engine.simulate_days(3)
    assert s["stopped"]["code"] == "deadlock" and "Сброс" in s["stopped"]["message"]


def test_next_day_still_runs_when_idle(game):
    StockItem.objects.update(qty=0)
    assert engine.next_day()["new_day"] == 2


def test_rollback_on_error(game, monkeypatch):
    setup_rules()
    before = snapshot()
    calls = {"n": 0}
    orig = engine._Sim.sell_day

    def boom(self):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("сбой")
        return orig(self)

    monkeypatch.setattr(engine._Sim, "sell_day", boom)
    with pytest.raises(RuntimeError):
        engine.simulate_days(10)
    assert snapshot() == before


def test_summary_matches_report(game):
    setup_rules()
    s = engine.simulate_days(20)
    r = engine.report()
    assert s["revenue"] == r["revenue"] and s["cogs"] == r["cogs"] and s["profit"] == r["profit"]
    assert s["from_day"] == 1 and s["to_day"] == 20 and s["new_day"] == 21
    assert s["operations"] == Operation.objects.exclude(type="purchase").count()
    assert s["cash_after"] == Store.objects.get().cash


def test_365_days_fast_and_consistent(game):
    setup_rules(("Хлеб", "Молоко"))
    t = time.perf_counter()
    s = engine.simulate_days(365)
    assert time.perf_counter() - t < 10
    assert s["days_done"] == 365 and engine.reconcile()["ok"]
    assert Operation.objects.count() > 600


def test_api(game, client):
    setup_rules()
    r = client.post("/api/simulate/", {"days": 7}, format="json")
    assert r.status_code == 200 and r.json()["summary"]["days_done"] == 7
    bad = client.post("/api/simulate/", {"days": 366}, format="json")
    assert bad.status_code == 400 and bad.json()["ok"] is False
    assert client.post("/api/simulate/", {"days": "abc"}, format="json").status_code == 400
    assert client.post("/api/next-day/").status_code == 200
