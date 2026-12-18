import pytest
from game import engine, rules
from game.models import GameState, Operation, OpType, StockItem
from .helpers import force_stage, head, prod


def test_seed_is_consistent(game):
    assert head().cash == 6900
    assert engine.reconcile()["ok"]
    assert engine.stage_progress()["next"]["key"] == "shop"


def test_progress_shows_goals(game):
    nxt = engine.stage_progress()["next"]
    assert [g["key"] for g in nxt["goals"]] == ["revenue", "sales"]
    assert all(g["current"] == 0 and not g["done"] for g in nxt["goals"])
    assert not nxt["ready"]


def test_unlock_shop_once(game, monkeypatch):
    monkeypatch.setitem(rules.STAGE_RULES, "shop", {"revenue": 100, "sales": 2})
    store = head()
    engine.sell(store, prod("Хлеб"), 5)          # выручка 200, продаж 1
    assert engine.check_stage() == []
    engine.sell(store, prod("Хлеб"), 1)          # продаж 2
    unlocked = engine.check_stage()
    assert len(unlocked) == 1 and unlocked[0]["stage"] == "shop"
    # повторно не срабатывает
    assert engine.check_stage() == []
    assert Operation.objects.filter(type=OpType.STAGE_UNLOCK).count() == 1
    assert GameState.objects.get().stage == "shop"
    store.refresh_from_db()
    assert store.name == rules.SHOP_NAME and store.stage == "shop"
    # появились товары магазина на полках (пустые)
    assert StockItem.objects.get(store=store, product__name="Сыр 200 г").qty == 0
    assert not StockItem.objects.filter(store=store, product__name="Кофе молотый").exists()
    assert engine.reconcile()["ok"]


def test_unlock_note_lists_conditions_and_products(game, monkeypatch):
    monkeypatch.setitem(rules.STAGE_RULES, "shop", {"revenue": 10, "sales": 1})
    engine.sell(head(), prod("Хлеб"), 1)
    engine.check_stage()
    op = Operation.objects.get(type=OpType.STAGE_UNLOCK)
    assert "выручка" in op.note and "Сыр 200 г" in op.note and op.cash_delta == 0


def test_locked_product_cannot_be_ordered(game):
    with pytest.raises(engine.ProductLocked) as e:
        engine.receive_delivery(head(), prod("Сыр 200 г"), 1)
    assert "Магазин" in e.value.message
    force_stage("shop")
    engine.receive_delivery(head(), prod("Сыр 200 г"), 1)          # теперь можно
    with pytest.raises(engine.ProductLocked):
        engine.receive_delivery(head(), prod("Кофе молотый"), 1)  # сеть ещё закрыта


def test_cannot_sell_unopened_product(game):
    with pytest.raises(engine.OutOfStock):
        engine.sell(head(), prod("Сыр 200 г"), 1)


def test_next_day_unlocks_and_reports(game, monkeypatch):
    monkeypatch.setitem(rules.STAGE_RULES, "shop", {"revenue": 1, "sales": 1})
    s = engine.next_day()                  # на полках стартовый запас, продажи пройдут
    assert s["unlocked"] and s["unlocked"][0]["stage"] == "shop" and s["stage"] == "shop"
    assert engine.next_day()["unlocked"] == []


def test_stage_jump_unlocks_every_reached_stage(game, monkeypatch):
    monkeypatch.setitem(rules.STAGE_RULES, "shop", {"revenue": 1, "sales": 1})
    monkeypatch.setitem(rules.STAGE_RULES, "chain", {"profit": 1, "sales": 1})
    engine.sell(head(), prod("Хлеб"), 2)
    assert [u["stage"] for u in engine.check_stage()] == ["shop", "chain"]
    assert engine.stage_progress()["next"] is None
