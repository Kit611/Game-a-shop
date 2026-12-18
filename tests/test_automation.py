import pytest
from game import engine, rules
from game.models import AutomationEvent, AutomationRule, Operation, OpType, Store
from .helpers import force_stage, head, prod, stock_qty


def _drain(store, name, leave):
    qty = stock_qty(store, name)
    if qty > leave:
        engine.sell(store, prod(name), qty - leave)


def test_rule_orders_when_stock_low(game):
    store = head()
    engine.create_rule(store, prod("Хлеб"), min_qty=10, order_qty=30)
    _drain(store, "Хлеб", 4)
    cash_before = Store.objects.get(pk=store.pk).cash
    counts = engine.run_automation()
    assert counts == {"done": 1, "no_money": 0, "skipped": 0}
    assert stock_qty(store, "Хлеб") == 34
    assert Store.objects.get(pk=store.pk).cash == cash_before - 30 * 25
    op = Operation.objects.get(type=OpType.AUTO_ORDER)
    assert op.qty == 30 and op.cash_delta == -750 and op.rule_id
    ev = AutomationEvent.objects.get()
    assert ev.status == "done" and ev.stock_before == 4 and ev.ordered_qty == 30 and ev.operation_id == op.id
    assert "4 < 10" in ev.reason and "30 шт." in ev.reason
    assert engine.reconcile()["ok"]


def test_rule_does_nothing_above_threshold(game):
    engine.create_rule(head(), prod("Хлеб"), 10, 30)     # на складе 20
    assert engine.run_automation() == {"done": 0, "no_money": 0, "skipped": 0}
    assert AutomationEvent.objects.count() == 0 and not Operation.objects.filter(type=OpType.AUTO_ORDER).exists()


def test_rule_no_money_is_logged_with_reason(game):
    store = head()
    engine.create_rule(store, prod("Молоко"), 10, 500)   # 500 × 55 = 27 500 ₽ — больше кассы
    _drain(store, "Молоко", 2)
    counts = engine.run_automation()
    assert counts["no_money"] == 1 and counts["done"] == 0
    ev = AutomationEvent.objects.get()
    assert ev.status == "no_money" and "Не хватает" in ev.reason and ev.operation_id is None
    assert stock_qty(store, "Молоко") == 2 and not Operation.objects.filter(type=OpType.AUTO_ORDER).exists()
    assert engine.reconcile()["ok"]


def test_disabled_rule_is_ignored(game):
    store = head()
    rule = engine.create_rule(store, prod("Хлеб"), 10, 30)
    _drain(store, "Хлеб", 1)
    engine.set_rule_enabled(rule.id, False)
    assert engine.run_automation()["done"] == 0
    engine.set_rule_enabled(rule.id, True)
    assert engine.run_automation()["done"] == 1


def test_no_duplicate_rules(game):
    engine.create_rule(head(), prod("Хлеб"), 10, 30)
    with pytest.raises(engine.DuplicateRule):
        engine.create_rule(head(), prod("Хлеб"), 5, 10)


def test_rule_validation(game):
    for bad in (0, -3):
        with pytest.raises(engine.InvalidQuantity):
            engine.create_rule(head(), prod("Хлеб"), bad, 10)
        with pytest.raises(engine.InvalidQuantity):
            engine.create_rule(head(), prod("Хлеб"), 10, bad)
    with pytest.raises(engine.GameError):                  # товар магазина в ларьке не открыт
        engine.create_rule(head(), prod("Сыр 200 г"), 5, 10)


def test_rule_limit_grows_with_stage(game):
    store = head()
    engine.create_rule(store, prod("Хлеб"), 10, 30)
    engine.create_rule(store, prod("Молоко"), 10, 30)
    with pytest.raises(engine.RuleLimit) as e:
        engine.create_rule(store, prod("Вода 0,5 л"), 10, 30)
    assert "Магазин" in e.value.message
    force_stage("shop")
    engine.create_rule(store, prod("Вода 0,5 л"), 10, 30)  # лимит вырос


def test_locked_when_limit_is_zero(game, monkeypatch):
    monkeypatch.setitem(rules.RULE_LIMITS, "kiosk", 0)
    with pytest.raises(engine.FeatureLocked):
        engine.create_rule(head(), prod("Хлеб"), 10, 30)


def test_delete_rule_keeps_feed(game):
    store = head()
    rule = engine.create_rule(store, prod("Хлеб"), 10, 30)
    _drain(store, "Хлеб", 1)
    engine.run_automation()
    engine.delete_rule(rule.id)
    assert not AutomationRule.objects.exists()
    ev = AutomationEvent.objects.get()
    assert ev.rule_id is None and ev.product.name == "Хлеб"      # история сохранилась
    assert Operation.objects.filter(type=OpType.AUTO_ORDER).count() == 1


def test_automation_runs_inside_next_day_before_customers(game):
    store = head()
    engine.create_rule(store, prod("Вода 0,5 л"), min_qty=15, order_qty=40)
    _drain(store, "Вода 0,5 л", 5)
    s = engine.next_day()
    assert s["automation"]["done"] == 1
    types = list(Operation.objects.order_by("id").values_list("type", flat=True))
    assert types.index("auto_order") < len(types) - 1 and "sale" in types[types.index("auto_order"):]
    assert engine.reconcile()["ok"]


def test_long_run_with_rules_reconciles(game):
    store = head()
    for name in ("Хлеб", "Молоко"):
        engine.create_rule(store, prod(name), 10, 30)
    for _ in range(60):
        for name in ("Вода 0,5 л", "Чипсы"):
            try:
                engine.receive_delivery(store, prod(name), 15)
            except engine.GameError:
                pass
        engine.next_day()
    assert Operation.objects.filter(type=OpType.AUTO_ORDER).count() > 0
    assert engine.reconcile()["ok"]


# ---------- редактирование правил ----------

def test_update_rule_changes_thresholds(game):
    store = head()
    rule = engine.create_rule(store, prod("Хлеб"), 10, 30)
    r = engine.update_rule(rule.id, min_qty=25, order_qty=50)
    assert (r.min_qty, r.order_qty, r.enabled) == (25, 50, True)
    rule.refresh_from_db()
    assert (rule.min_qty, rule.order_qty) == (25, 50)


def test_update_rule_partial_keeps_other_fields(game):
    rule = engine.create_rule(head(), prod("Хлеб"), 10, 30)
    engine.update_rule(rule.id, min_qty=12)
    rule.refresh_from_db()
    assert (rule.min_qty, rule.order_qty) == (12, 30)
    engine.update_rule(rule.id, enabled=False)
    rule.refresh_from_db()
    assert rule.min_qty == 12 and rule.enabled is False


def test_updated_rule_applies_on_next_run_only(game):
    store = head()
    rule = engine.create_rule(store, prod("Хлеб"), 10, 30)     # на складе 20: не срабатывает
    assert engine.run_automation()["done"] == 0
    engine.update_rule(rule.id, min_qty=25, order_qty=5)       # теперь 20 < 25
    assert engine.run_automation()["done"] == 1
    assert stock_qty(store, "Хлеб") == 25
    op = Operation.objects.get(type=OpType.AUTO_ORDER)
    assert op.qty == 5 and op.cash_delta == -125


def test_update_rule_does_not_touch_past_events(game):
    store = head()
    rule = engine.create_rule(store, prod("Хлеб"), 25, 30)
    engine.run_automation()
    ev_before = AutomationEvent.objects.values("id", "reason", "ordered_qty").get()
    engine.update_rule(rule.id, min_qty=5, order_qty=1)
    assert AutomationEvent.objects.values("id", "reason", "ordered_qty").get() == ev_before
    assert Operation.objects.get(type=OpType.AUTO_ORDER).qty == 30


def test_update_rule_validation(game):
    rule = engine.create_rule(head(), prod("Хлеб"), 10, 30)
    for kwargs in ({"min_qty": 0}, {"min_qty": -1}, {"order_qty": 0}, {"order_qty": -5}):
        with pytest.raises(engine.InvalidQuantity):
            engine.update_rule(rule.id, **kwargs)
    with pytest.raises(engine.GameError):
        engine.update_rule(rule.id)                            # ничего не передали
    with pytest.raises(engine.GameError):
        engine.update_rule(99999, min_qty=5)                   # нет такого правила
    rule.refresh_from_db()
    assert (rule.min_qty, rule.order_qty) == (10, 30)          # после отказов без изменений


def test_invalid_update_changes_nothing_even_if_other_field_valid(game):
    rule = engine.create_rule(head(), prod("Хлеб"), 10, 30)
    with pytest.raises(engine.InvalidQuantity):
        engine.update_rule(rule.id, min_qty=15, order_qty=0)
    rule.refresh_from_db()
    assert rule.min_qty == 10                                  # частичное применение недопустимо


# ---------- правила для всех точек ----------

def _chain_with_two_stores():
    from .helpers import add_capital
    force_stage("chain")
    add_capital(20_000)
    return engine.open_store(allow_loan=True)["store"]


def test_all_stores_creates_rule_in_every_store(game):
    second = _chain_with_two_stores()
    res = engine.create_rules_all_stores(prod("Хлеб"), 12, 40)
    stores = {r.store_id for r in res["created"]}
    assert stores == {head().id, second.id} and res["skipped"] == []
    assert AutomationRule.objects.filter(product=prod("Хлеб"), min_qty=12, order_qty=40).count() == 2


def test_all_stores_skips_existing_and_keeps_their_values(game):
    second = _chain_with_two_stores()
    existing = engine.create_rule(head(), prod("Хлеб"), 5, 7)
    res = engine.create_rules_all_stores(prod("Хлеб"), 12, 40)
    assert [r.store_id for r in res["created"]] == [second.id]
    assert [s.id for s in res["skipped"]] == [head().id]
    existing.refresh_from_db()
    assert (existing.min_qty, existing.order_qty) == (5, 7)          # старое правило не тронуто


def test_all_stores_duplicate_everywhere_is_error(game):
    _chain_with_two_stores()
    engine.create_rules_all_stores(prod("Хлеб"), 12, 40)
    with pytest.raises(engine.DuplicateRule):
        engine.create_rules_all_stores(prod("Хлеб"), 1, 1)
    assert AutomationRule.objects.count() == 2


def test_all_stores_is_atomic_when_limit_is_short(game, monkeypatch):
    _chain_with_two_stores()
    monkeypatch.setitem(rules.RULE_LIMITS, "chain", 1)               # мест 1, а нужно 2
    with pytest.raises(engine.RuleLimit) as e:
        engine.create_rules_all_stores(prod("Хлеб"), 12, 40)
    assert "Нужно 2" in e.value.message and "Ни одно" in e.value.message
    assert AutomationRule.objects.count() == 0                       # ничего не создано


def test_all_stores_counts_limit_against_free_slots(game, monkeypatch):
    _chain_with_two_stores()
    monkeypatch.setitem(rules.RULE_LIMITS, "chain", 3)
    engine.create_rule(head(), prod("Молоко"), 5, 5)
    engine.create_rules_all_stores(prod("Хлеб"), 12, 40)             # занято 1 + 2 = 3 из 3
    with pytest.raises(engine.RuleLimit):
        engine.create_rules_all_stores(prod("Вода 0,5 л"), 12, 40)


def test_all_stores_only_where_product_is_sold(game):
    force_stage("shop")                                              # одна точка, товары магазина открыты
    res = engine.create_rules_all_stores(prod("Сыр 200 г"), 3, 10)
    assert len(res["created"]) == 1
    with pytest.raises(engine.GameError):
        engine.create_rules_all_stores(prod("Кофе молотый"), 3, 10)  # товар сети ещё не открыт


def test_all_stores_validation_and_lock(game, monkeypatch):
    for bad in (0, -1):
        with pytest.raises(engine.InvalidQuantity):
            engine.create_rules_all_stores(prod("Хлеб"), bad, 10)
        with pytest.raises(engine.InvalidQuantity):
            engine.create_rules_all_stores(prod("Хлеб"), 10, bad)
    monkeypatch.setitem(rules.RULE_LIMITS, "kiosk", 0)
    with pytest.raises(engine.FeatureLocked):
        engine.create_rules_all_stores(prod("Хлеб"), 10, 10)


def test_each_store_rule_orders_from_its_own_cash(game):
    second = _chain_with_two_stores()
    engine.create_rules_all_stores(prod("Хлеб"), 5, 10)
    engine.receive_delivery(second, prod("Хлеб"), 2)                 # в точке 2 остаток 2 < 5
    head_cash = Store.objects.get(pk=head().pk).cash
    second_cash = Store.objects.get(pk=second.pk).cash
    engine.run_automation()
    ops = Operation.objects.filter(type=OpType.AUTO_ORDER)
    assert ops.count() == 1 and ops.get().store_id == second.id        # у головного магазина остаток выше порога
    assert Store.objects.get(pk=head().pk).cash == head_cash
    assert Store.objects.get(pk=second.pk).cash == second_cash - 10 * 25
    assert engine.reconcile()["ok"]
