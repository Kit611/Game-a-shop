from game import engine
from game.models import GameState, Product, StockItem, Store


def head():
    return engine.head_store()


def prod(name):
    return Product.objects.get(name=name)


def stock_qty(store, name):
    return StockItem.objects.get(store=store, product__name=name).qty


def force_stage(key):
    """Перевести игру на этап в обход условий (для тестов других механик)."""
    for k in ("shop", "chain"):
        engine._unlock_stage(k)
        if k == key:
            break


def add_capital(amount):
    """Увеличить стартовый капитал головного магазина (сверка остаётся согласованной)."""
    store = head()
    Store.objects.filter(pk=store.pk).update(cash=store.cash + amount)
    gs = GameState.objects.get()
    gs.start_cash += amount
    gs.save(update_fields=["start_cash"])


def fund_wallet(amount):
    """Деньги игроку: добавляем капитал и забираем его настоящим изъятием."""
    add_capital(amount)
    engine.withdraw(head(), amount)
