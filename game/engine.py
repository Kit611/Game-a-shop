"""Ядро игры: вся логика денег и остатков. Не зависит от веб-слоя."""
import random
from dataclasses import dataclass

from django.core.management import call_command
from django.db import transaction
from django.db.models import F, Sum
from .rules import NOISE_MIN, NOISE_MAX

from .models import (
    AdaptationLog, AdaptationParam, AutomationEvent, AutomationRule,
    DailyStat, GameState, OpType, Operation, PlayerWallet,
    Product, Store, StockItem,
)


# ---------- Ошибки (API превращает их в ответ 400 с понятным текстом) ----------

class GameError(Exception):
    code = "game_error"

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class InvalidQuantity(GameError):
    code = "invalid_quantity"


class OutOfStock(GameError):
    code = "out_of_stock"


class NotEnoughMoney(GameError):
    code = "not_enough_money"


class WithdrawTooLarge(GameError):
    code = "withdraw_too_large"


# ---------- Результат операции: сама запись журнала + блок «было → стало» ----------

@dataclass
class OperationResult:
    operation: Operation
    changes: dict


def _changes(cash_before, cash_after, stock_before=None, stock_after=None):
    result = {"cash": {"before": cash_before, "after": cash_after}, "stock": None}
    if stock_before is not None:
        result["stock"] = {"before": stock_before, "after": stock_after}
    return result


# ---------- Вспомогательные функции ----------

def _check_positive(value, what="Количество"):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidQuantity(f"{what} должно быть целым числом больше нуля.")


def _game_state(lock=False):
    qs = GameState.objects.select_for_update() if lock else GameState.objects
    state = qs.first()
    if state is None:
        raise GameError("Игра не создана. Выполните: python manage.py seed_game")
    return state


def _locked_store(store):
    return Store.objects.select_for_update().get(pk=store.pk)


def _locked_stock(store, product):
    stock, _ = StockItem.objects.select_for_update().get_or_create(
        store=store, product=product,
        defaults={"qty": 0, "sell_price": product.base_sell_price},
    )
    return stock


# ---------- Основные операции ----------

def sell(store, product, qty, *, note=""):
    """Продажа: склад −qty, деньги магазина +qty×цена."""
    _check_positive(qty)
    with transaction.atomic():
        day = _game_state().day
        store = _locked_store(store)
        stock = _locked_stock(store, product)

        if stock.qty < qty:
            raise OutOfStock(
                f"Нельзя продать {qty} шт. «{product.name}»: на складе только {stock.qty} шт."
            )

        revenue = qty * stock.sell_price
        cash_before, stock_before = store.cash, stock.qty
        stock.qty -= qty
        store.cash += revenue
        stock.save(update_fields=["qty"])
        store.save(update_fields=["cash"])

        op = Operation.objects.create(
            game_day=day, type=OpType.SALE, store=store, product=product,
            qty=-qty, unit_price=stock.sell_price, unit_cost=product.buy_price,
            cash_delta=revenue, cash_after=store.cash, stock_after=stock.qty,
            note=note or f"Продажа {qty} шт. × {stock.sell_price} ₽",
        )
        return OperationResult(op, _changes(cash_before, store.cash, stock_before, stock.qty))


def receive_delivery(store, product, qty, *, op_type=OpType.PURCHASE, rule=None, note=""):
    """Поставка: склад +qty, деньги магазина −qty×закупочная цена.
    Если денег не хватает, закупка полностью отклоняется."""
    _check_positive(qty)
    with transaction.atomic():
        day = _game_state().day
        store = _locked_store(store)
        stock = _locked_stock(store, product)

        cost = qty * product.buy_price
        if store.cash < cost:
            raise NotEnoughMoney(
                f"Не хватает {cost - store.cash} ₽: заказ {qty} шт. «{product.name}» "
                f"стоит {cost} ₽, а в кассе {store.cash} ₽."
            )

        cash_before, stock_before = store.cash, stock.qty
        stock.qty += qty
        store.cash -= cost
        stock.save(update_fields=["qty"])
        store.save(update_fields=["cash"])

        op = Operation.objects.create(
            game_day=day, type=op_type, store=store, product=product,
            qty=qty, unit_price=product.buy_price,
            cash_delta=-cost, cash_after=store.cash, stock_after=stock.qty,
            rule=rule, note=note or f"Поставка {qty} шт. × {product.buy_price} ₽",
        )
        return OperationResult(op, _changes(cash_before, store.cash, stock_before, stock.qty))


def withdraw(store, amount, *, note=""):
    """Изъятие игроком: касса магазина −amount, кошелёк игрока +amount.
    Это не расход магазина, в отчёте показывается отдельной строкой."""
    _check_positive(amount, "Сумма")
    with transaction.atomic():
        day = _game_state().day
        store = _locked_store(store)

        if amount > store.cash:
            raise WithdrawTooLarge(
                f"Нельзя забрать {amount} ₽: в кассе «{store.name}» только {store.cash} ₽."
            )

        wallet = PlayerWallet.objects.select_for_update().first() or PlayerWallet.objects.create()
        cash_before = store.cash
        store.cash -= amount
        wallet.balance += amount
        store.save(update_fields=["cash"])
        wallet.save(update_fields=["balance"])

        op = Operation.objects.create(
            game_day=day, type=OpType.WITHDRAW, store=store, product=None,
            qty=0, unit_price=0, cash_delta=-amount, cash_after=store.cash,
            note=note or f"Игрок забрал {amount} ₽",
        )
        changes = _changes(cash_before, store.cash)
        changes["wallet"] = {"before": wallet.balance - amount, "after": wallet.balance}
        return OperationResult(op, changes)


# ---------- Следующий день (упрощённая версия, дополняется в блоках 5–8) ----------

def next_day():
    """Спрос = базовый × коэффициент адаптации × шум (детерминированный от seed и дня).
    Покупатели берут, сколько есть; остальное записывается как упущенный спрос."""
    with transaction.atomic():
        state = _game_state(lock=True)
        rng = random.Random(f"{state.seed}-{state.day}")

        coefs = {
            (p.store_id, p.product_id): p.demand_coef
            for p in AdaptationParam.objects.all()
        }
        items = (StockItem.objects.select_related("store", "product")
                 .filter(store__is_active=True).order_by("store_id", "product_id"))

        summary = {"day": state.day, "revenue": 0, "sold_items": 0, "lost_items": 0, "operations": 0}
        for item in items:
            coef = coefs.get((item.store_id, item.product_id), 1.0)
            noise = rng.uniform(NOISE_MIN, NOISE_MAX)  # шум берём всегда, чтобы поток случайных чисел не зависел от остатков
            demand = round(item.product.base_demand * coef * noise)
            sold = min(demand, item.qty)
            revenue = cogs = 0
            if sold > 0:
                res = sell(item.store, item.product, sold, note=f"Покупатели за день {state.day}")
                revenue = res.operation.cash_delta
                cogs = sold * res.operation.unit_cost
                summary["operations"] += 1
            DailyStat.objects.create(
                game_day=state.day, store=item.store, product=item.product,
                demand=demand, sold=sold, lost=demand - sold, revenue=revenue, cogs=cogs,
            )
            summary["revenue"] += revenue
            summary["sold_items"] += sold
            summary["lost_items"] += demand - sold

        state.day += 1
        state.save(update_fields=["day"])
        summary["new_day"] = state.day
        return summary


# ---------- Отчёт и сверка ----------

def report(store=None, day_from=None, day_to=None):
    ops = Operation.objects.all()
    if store:
        ops = ops.filter(store=store)
    if day_from:
        ops = ops.filter(game_day__gte=day_from)
    if day_to:
        ops = ops.filter(game_day__lte=day_to)

    def total(qs, expr):
        return qs.aggregate(s=Sum(expr))["s"] or 0

    sales = ops.filter(type=OpType.SALE)
    revenue = total(sales, "cash_delta")
    cogs = -total(sales, F("qty") * F("unit_cost"))          # qty у продаж отрицательный
    purchases = -total(ops.filter(type__in=[OpType.PURCHASE, OpType.AUTO_ORDER]), "cash_delta")
    withdrawn = -total(ops.filter(type=OpType.WITHDRAW), "cash_delta")

    return {
        "revenue": revenue,                 # выручка
        "cogs": cogs,                       # себестоимость проданного
        "profit": revenue - cogs,           # прибыль (пока без аренды и зарплат)
        "purchases": purchases,             # потрачено на закупки (движение денег)
        "withdrawn": withdrawn,             # изъято игроком (не расход магазина)
        "operations": ops.count(),
    }


def reconcile():
    """Сверка с журналом: касса, остатки, кошелёк игрока."""
    checks = []

    for store in Store.objects.all():
        last = Operation.objects.filter(store=store).order_by("-id").first()
        if last:
            checks.append({
                "name": f"Касса «{store.name}»", "actual": store.cash,
                "expected": last.cash_after, "ok": store.cash == last.cash_after,
            })

    for item in StockItem.objects.select_related("store", "product"):
        expected = Operation.objects.filter(
            store=item.store, product=item.product
        ).aggregate(s=Sum("qty"))["s"] or 0
        checks.append({
            "name": f"Остаток «{item.product.name}» ({item.store.name})",
            "actual": item.qty, "expected": expected, "ok": item.qty == expected,
        })

    wallet = PlayerWallet.objects.first()
    expected_wallet = -(Operation.objects.filter(type=OpType.WITHDRAW)
                        .aggregate(s=Sum("cash_delta"))["s"] or 0)
    actual_wallet = wallet.balance if wallet else 0
    checks.append({
        "name": "Деньги игрока", "actual": actual_wallet,
        "expected": expected_wallet, "ok": actual_wallet == expected_wallet,
    })

    return {"ok": all(c["ok"] for c in checks), "checks": checks}


# ---------- Сброс игры ----------

def reset_game():
    with transaction.atomic():
        for model in (AutomationEvent, Operation, DailyStat, AdaptationLog, AdaptationParam,
                      AutomationRule, StockItem, Store, PlayerWallet, GameState):
            model.objects.all().delete()
    call_command("seed_game")