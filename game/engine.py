"""Ядро игры: вся логика денег, остатков, этапов и автоматизации.
Не зависит от веб-слоя: вызывается из API, из консоли Django и из тестов."""
import random
import time
from dataclasses import dataclass

from django.core.management import call_command
from django.db import connection, transaction
from django.db.models import F, Sum

from . import rules
from .models import (
    AdaptationLog, AdaptationParam, AutomationEvent, AutomationRule, DailyStat, Debt,
    GameState, OpType, Operation, PlayerWallet, Product, Stage, Store, StockItem,
    stage_index,
)


# ---------- Ошибки (API превращает их в ответ с понятным текстом) ----------

class GameError(Exception):
    code = "game_error"
    status = 400

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class InvalidQuantity(GameError):
    code = "invalid_quantity"


class OutOfStock(GameError):
    code = "out_of_stock"


class NotEnoughMoney(GameError):
    code = "not_enough_money"


class WithdrawTooLarge(GameError):
    code = "withdraw_too_large"


class ProductLocked(GameError):
    code = "product_locked"


class FeatureLocked(GameError):
    code = "feature_locked"


class DuplicateRule(GameError):
    code = "duplicate_rule"


class RuleLimit(GameError):
    code = "rule_limit"


class MaxStores(GameError):
    code = "max_stores"


class DebtError(GameError):
    code = "debt_error"


class WalletInsufficient(GameError):
    """У игрока не хватает денег на открытие точки: можно предложить заём у головного магазина."""
    code = "wallet_insufficient"
    status = 409


# ---------- Результат операции: запись журнала + блок «было → стало» ----------

@dataclass
class OperationResult:
    operation: Operation
    changes: dict


def _changes(cash_before, cash_after, stock_before=None, stock_after=None):
    result = {"cash": {"before": cash_before, "after": cash_after}, "stock": None}
    if stock_before is not None:
        result["stock"] = {"before": stock_before, "after": stock_after}
    return result


def fmt(n):
    """12 345 → '12 345' (обычный пробел, для текстов журнала)."""
    return f"{n:,}".replace(",", " ")


# ---------- Вспомогательные функции ----------

def _check_positive(value, what="Количество"):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidQuantity(f"{what}: нужно целое число больше нуля.")


def _game_state(lock=False):
    qs = GameState.objects.select_for_update() if lock else GameState.objects
    state = qs.first()
    if state is None:
        raise GameError("Игра не создана. Выполните: python manage.py seed_game")
    return state


def _wallet(lock=False):
    qs = PlayerWallet.objects.select_for_update() if lock else PlayerWallet.objects
    return qs.first() or PlayerWallet.objects.create(balance=0)


def _locked_store(store):
    return Store.objects.select_for_update().get(pk=store.pk)


def head_store(lock=False):
    qs = Store.objects.filter(is_active=True).order_by("id")
    if lock:
        qs = qs.select_for_update()
    store = qs.first()
    if store is None:
        raise GameError("Нет ни одной точки. Выполните: python manage.py seed_game")
    return store


def _ensure_stock(store, product):
    """Остаток товара в точке (создаётся пустым, если товар доступен, а полки ещё нет)."""
    stock, created = StockItem.objects.select_for_update().get_or_create(
        store=store, product=product,
        defaults={"qty": 0, "sell_price": product.base_sell_price},
    )
    if created:
        AdaptationParam.objects.get_or_create(store=store, product=product)
    return stock


def _add_products_for_stage(stage, stores=None):
    """Пустые полки и коэффициенты адаптации 1.0 для товаров, доступных на этапе."""
    idx = stage_index(stage)
    stores = stores if stores is not None else Store.objects.filter(is_active=True)
    added = []
    for product in Product.objects.order_by("id"):
        if stage_index(product.unlock_stage) > idx:
            continue
        for store in stores:
            stock, created = StockItem.objects.get_or_create(
                store=store, product=product, defaults={"qty": 0, "sell_price": product.base_sell_price})
            AdaptationParam.objects.get_or_create(store=store, product=product)
            if created:
                added.append(product.name)
    return sorted(set(added))


# ---------- Основные операции ----------

def sell(store, product, qty, *, note=""):
    """Продажа: склад −qty, деньги магазина +qty×цена."""
    _check_positive(qty)
    with transaction.atomic():
        day = _game_state().day
        store = _locked_store(store)
        stock = StockItem.objects.select_for_update().filter(store=store, product=product).first()
        if stock is None:
            raise OutOfStock(f"«{product.name}» не продаётся в точке «{store.name}»: товар ещё не открыт.")
        if stock.qty < qty:
            raise OutOfStock(
                f"Нельзя продать {qty} шт. «{product.name}»: на складе только {stock.qty} шт.")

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


def _not_enough_text(product, qty, cost, cash):
    return (f"Не хватает {fmt(cost - cash)} ₽: заказ {qty} шт. «{product.name}» "
            f"стоит {fmt(cost)} ₽, а в кассе {fmt(cash)} ₽.")


def receive_delivery(store, product, qty, *, op_type=OpType.PURCHASE, rule=None, note=""):
    """Поставка: склад +qty, деньги магазина −qty×закупочная цена.
    Если денег не хватает, закупка полностью отклоняется."""
    _check_positive(qty)
    with transaction.atomic():
        state = _game_state()
        if stage_index(product.unlock_stage) > stage_index(state.stage):
            raise ProductLocked(
                f"«{product.name}» станет доступен на этапе «{rules.STAGE_NAMES[product.unlock_stage]}». "
                f"Сейчас этап «{rules.STAGE_NAMES[state.stage]}».")
        store = _locked_store(store)
        stock = _ensure_stock(store, product)

        cost = qty * product.buy_price
        if store.cash < cost:
            raise NotEnoughMoney(_not_enough_text(product, qty, cost, store.cash))

        cash_before, stock_before = store.cash, stock.qty
        stock.qty += qty
        store.cash -= cost
        stock.save(update_fields=["qty"])
        store.save(update_fields=["cash"])

        op = Operation.objects.create(
            game_day=state.day, type=op_type, store=store, product=product,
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
                f"Нельзя забрать {fmt(amount)} ₽: в кассе «{store.name}» только {fmt(store.cash)} ₽.")

        wallet = _wallet(lock=True)
        cash_before, wallet_before = store.cash, wallet.balance
        store.cash -= amount
        wallet.balance += amount
        store.save(update_fields=["cash"])
        wallet.save(update_fields=["balance"])

        op = Operation.objects.create(
            game_day=day, type=OpType.WITHDRAW, store=store, product=None,
            cash_delta=-amount, wallet_delta=amount, cash_after=store.cash,
            note=note or f"Игрок забрал {fmt(amount)} ₽",
        )
        changes = _changes(cash_before, store.cash)
        changes["wallet"] = {"before": wallet_before, "after": wallet.balance}
        return OperationResult(op, changes)


# ---------- Отчёт ----------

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
    manual_purchases_qs = ops.filter(type=OpType.PURCHASE)
    auto_orders_qs = ops.filter(type=OpType.AUTO_ORDER)
    revenue = total(sales, "cash_delta")
    cogs = -total(sales, F("qty") * F("unit_cost"))          # qty у продаж отрицательный
    manual_purchases = -total(manual_purchases_qs, "cash_delta")
    auto_orders = -total(auto_orders_qs, "cash_delta")
    purchases = manual_purchases + auto_orders
    withdrawn = -total(ops.filter(type=OpType.WITHDRAW), "cash_delta")
    invested = -total(ops.filter(type=OpType.INVEST), "wallet_delta")

    return {
        "revenue": revenue,                    # выручка от продаж
        "cogs": cogs,                          # признанный расход: себестоимость проданного
        "profit": revenue - cogs,              # валовая прибыль, без постоянных расходов
        "manual_purchases": manual_purchases,  # денежный отток на обычные закупки
        "auto_orders": auto_orders,            # денежный отток на автозаказы
        "purchases": purchases,                # общий денежный отток на закупки/автозаказы
        "withdrawn": withdrawn,                # изъято игроком (не расход магазина)
        "invested": invested,                  # вложено игроком (не выручка магазина)
        "sales_operations": sales.count(),
        "purchase_operations": manual_purchases_qs.count(),
        "auto_order_operations": auto_orders_qs.count(),
        "sold_items": -total(sales, "qty"),
        "operations": ops.count(),
    }


# ---------- Этапы развития ----------

GOAL_LABELS = {"revenue": "Выручка", "profit": "Валовая прибыль", "sales": "Продаж"}
MONEY_GOALS = {"revenue", "profit"}


def _totals():
    r = report()
    return {"revenue": r["revenue"], "profit": r["profit"],
            "sales": Operation.objects.filter(type=OpType.SALE).count()}


def stage_progress():
    """Прогресс до следующего этапа: что нужно, сколько уже есть, что откроется."""
    state = _game_state()
    order = [s.value for s in Stage]
    idx = order.index(state.stage)
    if idx + 1 >= len(order):
        return {"stage": state.stage, "next": None}
    key = order[idx + 1]
    totals = _totals()
    goals = []
    for goal_key, target in rules.STAGE_RULES[key].items():
        current = totals[goal_key]
        goals.append({
            "key": goal_key, "label": GOAL_LABELS[goal_key], "target": target,
            "current": current, "money": goal_key in MONEY_GOALS, "done": current >= target,
        })
    goals.sort(key=lambda g: not g["money"])  # деньги сверху
    return {
        "stage": state.stage,
        "next": {
            "key": key, "name": rules.STAGE_INFO[key]["name"], "goals": goals,
            "ready": all(g["done"] for g in goals), "unlock": rules.STAGE_INFO[key]["unlock"],
        },
    }


def _unlock_stage(key):
    """Переход на этап: один раз, с записью в журнал. Повторный вызов ничего не делает."""
    with transaction.atomic():
        state = _game_state(lock=True)
        if stage_index(state.stage) >= stage_index(key):
            return None
        totals = _totals()
        conditions = ", ".join(
            f"{GOAL_LABELS[k].lower()} {fmt(totals[k])} ≥ {fmt(v)}"
            for k, v in rules.STAGE_RULES[key].items())

        state.stage = key
        state.save(update_fields=["stage"])
        Store.objects.filter(is_active=True).update(stage=key)
        head = head_store(lock=True)
        if key == Stage.SHOP:
            head.name = rules.SHOP_NAME
            head.save(update_fields=["name"])
        added = _add_products_for_stage(key)

        stage_name = rules.STAGE_NAMES[key]
        note = f"Этап «{stage_name}»: {conditions}."
        if added:
            note += f" Новые товары: {', '.join(added)}."
        op = Operation.objects.create(
            game_day=state.day, type=OpType.STAGE_UNLOCK, store=head,
            cash_delta=0, cash_after=head.cash, note=note[:250])
        return {"stage": key, "name": stage_name, "day": state.day, "new_products": added,
                "unlock": rules.STAGE_INFO[key]["unlock"], "operation_id": op.id}


def check_stage():
    """Проверка условий перехода. Вызывается после каждого дня и после ручных продаж."""
    unlocked = []
    while True:
        nxt = stage_progress()["next"]
        if not nxt or not nxt["ready"]:
            break
        result = _unlock_stage(nxt["key"])
        if result is None:
            break
        unlocked.append(result)
    return unlocked


# ---------- Сеть: новые точки, заём, долги ----------

def open_store(*, name=None, allow_loan=False):
    """Новая точка. Стартовые деньги вносит игрок из своего кошелька.
    Если их не хватает, можно взять недостающее из кассы головного магазина (долг игрока)."""
    with transaction.atomic():
        state = _game_state(lock=True)
        if state.stage != Stage.CHAIN:
            raise FeatureLocked("Новые точки открываются на этапе «Сеть».")
        if Store.objects.filter(is_active=True).count() >= rules.MAX_STORES:
            raise MaxStores(f"В сети уже {rules.MAX_STORES} точки — это максимум.")

        head = head_store(lock=True)
        wallet = _wallet(lock=True)
        cost = rules.NEW_STORE_COST
        from_wallet = min(wallet.balance, cost)
        loan = cost - from_wallet
        if loan:
            if not allow_loan:
                can_loan = head.cash >= loan
                base = f"Для открытия точки нужно {fmt(cost)} ₽ ваших денег, а в кошельке {fmt(wallet.balance)} ₽. "
                if can_loan:
                    tail = (f"Можно взять недостающие {fmt(loan)} ₽ из кассы «{head.name}» — "
                            f"их потом придётся вернуть.")
                else:
                    tail = (f"Взять недостающие {fmt(loan)} ₽ из кассы «{head.name}» тоже не получится: "
                            f"там {fmt(head.cash)} ₽. Дождитесь выручки или заберите деньги себе.")
                raise WalletInsufficient(
                    base + tail,
                    details={"cost": cost, "wallet": wallet.balance, "loan": loan,
                             "head_name": head.name, "head_cash": head.cash,
                             "can_loan": head.cash >= loan})
            if head.cash < loan:
                raise NotEnoughMoney(
                    f"Не хватает денег: нужно взять {fmt(loan)} ₽ из кассы «{head.name}», "
                    f"а там {fmt(head.cash)} ₽. Заберите деньги себе позже или дождитесь выручки.")

        number = Store.objects.count() + 1
        store = Store.objects.create(
            name=name or rules.NEW_STORE_NAME.format(n=number), stage=Stage.CHAIN,
            cash=0, opened_day=state.day)
        _add_products_for_stage(Stage.CHAIN, [store])

        wallet_before, head_before = wallet.balance, head.cash
        ops = []
        if from_wallet:
            wallet.balance -= from_wallet
            wallet.save(update_fields=["balance"])
            store.cash += from_wallet
            store.save(update_fields=["cash"])
            ops.append(Operation.objects.create(
                game_day=state.day, type=OpType.INVEST, store=store,
                cash_delta=from_wallet, wallet_delta=-from_wallet, cash_after=store.cash,
                note=f"Открыта «{store.name}»: игрок вложил {fmt(from_wallet)} ₽"))
        if loan:
            head.cash -= loan
            head.save(update_fields=["cash"])
            store.cash += loan
            store.save(update_fields=["cash"])
            ops.append(Operation.objects.create(
                game_day=state.day, type=OpType.LOAN_OUT, store=head,
                cash_delta=-loan, cash_after=head.cash,
                note=f"Заём для «{store.name}»: {fmt(loan)} ₽ (долг игрока)"))
            ops.append(Operation.objects.create(
                game_day=state.day, type=OpType.LOAN_IN, store=store,
                cash_delta=loan, cash_after=store.cash,
                note=f"Получено {fmt(loan)} ₽ из кассы «{head.name}»"))
            Debt.objects.create(creditor=head, debtor_store=store, amount=loan, created_day=state.day)

        return {
            "store": store, "operations": ops, "loan": loan, "from_wallet": from_wallet,
            "changes": {
                "wallet": {"before": wallet_before, "after": wallet.balance},
                "new_store_cash": {"before": 0, "after": store.cash},
                "head_cash": {"before": head_before, "after": head.cash},
            },
        }


def debt_total():
    return sum(d.left for d in Debt.objects.all())


def repay_debt(amount):
    """Игрок возвращает заём в кассу головного магазина из своего кошелька (старые долги первыми)."""
    _check_positive(amount, "Сумма")
    with transaction.atomic():
        debts = list(Debt.objects.select_for_update().filter(repaid__lt=F("amount")).order_by("id"))
        owed = sum(d.left for d in debts)
        if owed == 0:
            raise DebtError("Долгов нет.")
        if amount > owed:
            raise DebtError(f"Нельзя вернуть {fmt(amount)} ₽: долг всего {fmt(owed)} ₽.")
        wallet = _wallet(lock=True)
        if amount > wallet.balance:
            raise NotEnoughMoney(
                f"В кошельке игрока {fmt(wallet.balance)} ₽, а нужно {fmt(amount)} ₽. "
                f"Заберите деньги из касс магазинов.")

        day = _game_state().day
        wallet_before = wallet.balance
        left, last_op, head_before, head_after = amount, None, None, None
        for debt in debts:
            if left == 0:
                break
            part = min(left, debt.left)
            creditor = _locked_store(debt.creditor)
            if head_before is None:
                head_before = creditor.cash
            creditor.cash += part
            creditor.save(update_fields=["cash"])
            head_after = creditor.cash
            debt.repaid += part
            debt.save(update_fields=["repaid"])
            wallet.balance -= part
            last_op = Operation.objects.create(
                game_day=day, type=OpType.DEBT_REPAY, store=creditor,
                cash_delta=part, wallet_delta=-part, cash_after=creditor.cash,
                note=f"Игрок вернул {fmt(part)} ₽ долга за «{debt.debtor_store.name}»")
            left -= part
        wallet.save(update_fields=["balance"])
        return OperationResult(last_op, {
            "cash": {"before": head_before, "after": head_after},
            "stock": None,
            "wallet": {"before": wallet_before, "after": wallet.balance},
            "debt": {"before": owed, "after": owed - amount},
        })


# ---------- Автоматизация ----------

def rule_limit():
    return rules.RULE_LIMITS[_game_state().stage]


def _limit_error(state, need, free, limit):
    """Сообщение о лимите правил с подсказкой, на каком этапе их станет больше."""
    nxt = stage_progress()["next"]
    hint = f" Больше правил откроется на этапе «{nxt['name']}»." if nxt else ""
    stage_name = rules.STAGE_NAMES[state.stage]
    if need == 1:
        return RuleLimit(f"На этапе «{stage_name}» можно настроить до {limit} правил.{hint}")
    return RuleLimit(
        f"Нужно {need} правил (по одному на точку), а в лимите свободно {free} из {limit} "
        f"на этапе «{stage_name}». Ни одно правило не создано.{hint}")


def create_rule(store, product, min_qty, order_qty):
    """Правило для одной пары «точка + товар»."""
    _check_positive(min_qty, "Порог остатка")
    _check_positive(order_qty, "Размер заказа")
    with transaction.atomic():
        state = _game_state()
        limit = rules.RULE_LIMITS[state.stage]
        if limit == 0:
            raise FeatureLocked("Автоматизация пока закрыта: она откроется на следующем этапе.")
        if not StockItem.objects.filter(store=store, product=product).exists():
            raise GameError(f"«{product.name}» не продаётся в точке «{store.name}»: товар ещё не открыт.")
        if AutomationRule.objects.filter(store=store, product=product).exists():
            raise DuplicateRule(
                f"Правило для «{product.name}» в точке «{store.name}» уже есть. "
                f"Измените его кнопкой «Изменить» или удалите, а не создавайте второе.")
        if AutomationRule.objects.count() >= limit:
            raise _limit_error(state, 1, 0, limit)
        return AutomationRule.objects.create(
            store=store, product=product, min_qty=min_qty, order_qty=order_qty)


def create_rules_all_stores(product, min_qty, order_qty):
    """Одинаковое правило для товара во всех точках, где он продаётся.
    Всё или ничего: если не хватает места в лимите, не создаётся ни одно правило.
    Точки, где правило для товара уже есть, пропускаются и не меняются."""
    _check_positive(min_qty, "Порог остатка")
    _check_positive(order_qty, "Размер заказа")
    with transaction.atomic():
        state = _game_state()
        limit = rules.RULE_LIMITS[state.stage]
        if limit == 0:
            raise FeatureLocked("Автоматизация пока закрыта: она откроется на следующем этапе.")
        stores = [s for s in Store.objects.filter(is_active=True).order_by("id")
                  if StockItem.objects.filter(store=s, product=product).exists()]
        if not stores:
            raise GameError(f"«{product.name}» пока не продаётся ни в одной точке: товар ещё не открыт.")
        have = set(AutomationRule.objects.filter(product=product).values_list("store_id", flat=True))
        todo = [s for s in stores if s.id not in have]
        skipped = [s for s in stores if s.id in have]
        if not todo:
            raise DuplicateRule(
                f"Во всех точках, где продаётся «{product.name}», правило уже есть. "
                f"Измените существующие кнопкой «Изменить».")
        free = limit - AutomationRule.objects.count()
        if len(todo) > free:
            raise _limit_error(state, len(todo), max(free, 0), limit)
        created = [AutomationRule.objects.create(store=s, product=product, min_qty=min_qty, order_qty=order_qty)
                   for s in todo]
        return {"created": created, "skipped": skipped}


def update_rule(rule_id, *, min_qty=None, order_qty=None, enabled=None):
    """Изменить порог, размер заказа и/или включить-выключить правило.
    Товар и точку менять нельзя: для другой пары создайте новое правило.
    Новые значения действуют со следующей проверки; прошлые срабатывания не меняются."""
    rule = AutomationRule.objects.select_related("store", "product").filter(pk=rule_id).first()
    if rule is None:
        raise GameError("Правило не найдено.")
    if min_qty is None and order_qty is None and enabled is None:
        raise GameError("Нечего менять: укажите порог, размер заказа или включение.")
    fields = []
    if min_qty is not None:
        _check_positive(min_qty, "Порог остатка")
        rule.min_qty = min_qty
        fields.append("min_qty")
    if order_qty is not None:
        _check_positive(order_qty, "Размер заказа")
        rule.order_qty = order_qty
        fields.append("order_qty")
    if enabled is not None:
        rule.enabled = bool(enabled)
        fields.append("enabled")
    rule.save(update_fields=fields)
    return rule


def set_rule_enabled(rule_id, enabled):
    return update_rule(rule_id, enabled=enabled)


def delete_rule(rule_id):
    rule = AutomationRule.objects.filter(pk=rule_id).first()
    if rule is None:
        raise GameError("Правило не найдено.")
    rule.delete()          # лента срабатываний остаётся: у событий rule станет пустым


def _event(rule, status, stock_before, ordered=0, operation=None, reason=""):
    return AutomationEvent.objects.create(
        rule=rule, store=rule.store, product=rule.product, game_day=_game_state().day,
        status=status, stock_before=stock_before, ordered_qty=ordered,
        operation=operation, reason=reason[:250])


def run_automation():
    """Проверка всех включённых правил. Выполняется в начале дня, до покупателей.
    Событие пишется только когда правило сработало или не смогло сработать."""
    counts = {"done": 0, "no_money": 0, "skipped": 0}
    qs = (AutomationRule.objects.filter(enabled=True, store__is_active=True)
          .select_related("store", "product").order_by("id"))
    for rule in qs:
        stock = StockItem.objects.filter(store=rule.store, product=rule.product).first()
        if stock is None:
            _event(rule, AutomationEvent.Status.SKIPPED, 0, reason="Товар не продаётся в этой точке.")
            counts["skipped"] += 1
            continue
        if stock.qty >= rule.min_qty:
            continue
        cost = rule.order_qty * rule.product.buy_price
        try:
            res = receive_delivery(
                rule.store, rule.product, rule.order_qty, op_type=OpType.AUTO_ORDER, rule=rule,
                note=f"Автозаказ: остаток {stock.qty} < {rule.min_qty}")
        except NotEnoughMoney as e:
            _event(rule, AutomationEvent.Status.NO_MONEY, stock.qty,
                   reason=f"Остаток {stock.qty} < {rule.min_qty}, заказ не проведён. {e.message}")
            counts["no_money"] += 1
        else:
            c = res.changes
            _event(rule, AutomationEvent.Status.DONE, stock.qty, rule.order_qty, res.operation,
                   f"Остаток {stock.qty} < {rule.min_qty}: заказано {rule.order_qty} шт. за {fmt(cost)} ₽. "
                   f"Касса {fmt(c['cash']['before'])} → {fmt(c['cash']['after'])} ₽, "
                   f"остаток {c['stock']['before']} → {c['stock']['after']} шт.")
            counts["done"] += 1
    return counts


# ---------- Адаптация спроса (блок 8) ----------

def _adapt_decision(coef, days, demand, sold):
    """Общее правило для обоих путей расчёта. Возвращает (новый коэф., причина, доля продаж) или None."""
    if days < rules.ADAPT_MIN_DAYS or demand <= 0:
        return None
    fill = sold / demand
    if fill >= rules.ADAPT_UP_FILL:
        target = coef * (1 + rules.ADAPT_STEP)
        why = "товар почти всегда был в наличии, покупатели возвращаются — спрос растёт"
    elif fill <= rules.ADAPT_DOWN_FILL:
        target = coef * (1 - rules.ADAPT_STEP)
        why = "часто не хватало товара, покупатели уходят — спрос падает"
    else:
        return None
    new = round(min(rules.ADAPT_COEF_MAX, max(rules.ADAPT_COEF_MIN, target)), 2)
    if new == round(coef, 2):
        return None                      # упёрлись в границу диапазона
    reason = (f"За {days} дн. покупатели хотели {demand} шт., продано {sold} ({round(fill * 100)}%): "
              f"{why} {coef:.2f} → {new:.2f}.")
    return new, reason[:250], fill


def _adapt_log(day, store, product, old, new, demand, sold, reason):
    return AdaptationLog(
        game_day=day, store=store, product=product, old_coef=old, new_coef=new, sold_7d=sold,
        expected_7d=float(demand), lost_share=round((demand - sold) / demand, 4) if demand else 0.0,
        reason=reason)


def _adapt_after_day(day):
    """Одиночный день (путь next_day): читает статистику из БД. Возвращает число изменений."""
    params = list(AdaptationParam.objects.filter(store__is_active=True)
                  .select_related("store", "product").order_by("store_id", "product_id"))
    groups = {}
    for st, pr, gd, dem, sold in DailyStat.objects.filter(
            game_day__gt=day - rules.ADAPT_WINDOW_DAYS, game_day__lte=day,
            store__is_active=True).values_list("store_id", "product_id", "game_day", "demand", "sold"):
        groups.setdefault((st, pr), []).append((gd, dem, sold))
    changed = 0
    for p in params:
        rows = [r for r in groups.get((p.store_id, p.product_id), []) if r[0] > p.updated_day]
        res = _adapt_decision(p.demand_coef, len(rows), sum(r[1] for r in rows), sum(r[2] for r in rows))
        if res is None:
            continue
        new, reason, _ = res
        AdaptationLog.objects.bulk_create([_adapt_log(
            day, p.store, p.product, p.demand_coef, new,
            sum(r[1] for r in rows), sum(r[2] for r in rows), reason)])
        p.demand_coef, p.updated_day = new, day
        p.save(update_fields=["demand_coef", "updated_day"])
        changed += 1
    return changed


def adaptation_overview(*, store_id=None, product_id=None, limit=40):
    """Таблица коэффициентов и журнал причин."""
    params = (AdaptationParam.objects.filter(store__is_active=True)
              .select_related("store", "product").order_by("store_id", "product_id"))
    if store_id:
        params = params.filter(store_id=store_id)
    last = {}
    for lg in AdaptationLog.objects.order_by("-id")[:500]:
        last.setdefault((lg.store_id, lg.product_id), lg)
    items = []
    for p in params:
        lg = last.get((p.store_id, p.product_id))
        items.append({
            "store_id": p.store_id, "store_name": p.store.name,
            "product_id": p.product_id, "product_name": p.product.name,
            "base_demand": p.product.base_demand, "coef": round(p.demand_coef, 2),
            "demand_per_day": round(p.product.base_demand * p.demand_coef, 1),
            "trend": "up" if p.demand_coef > 1.0 else "down" if p.demand_coef < 1.0 else "flat",
            "since_day": p.updated_day,
            "last_reason": lg.reason if lg else "", "last_day": lg.game_day if lg else None,
        })
    log = AdaptationLog.objects.select_related("store", "product").order_by("-id")
    if store_id:
        log = log.filter(store_id=store_id)
    if product_id:
        log = log.filter(product_id=product_id)
    total = log.count()
    entries = [{
        "id": lg.id, "game_day": lg.game_day, "store_name": lg.store.name,
        "product_name": lg.product.name, "old_coef": round(lg.old_coef, 2),
        "new_coef": round(lg.new_coef, 2), "sold": lg.sold_7d, "wanted": round(lg.expected_7d),
        "lost_share": lg.lost_share, "reason": lg.reason,
    } for lg in log[:limit]]
    return {
        "items": items, "log": entries, "log_total": total,
        "settings": {
            "window_days": rules.ADAPT_WINDOW_DAYS, "min_days": rules.ADAPT_MIN_DAYS,
            "up_fill": rules.ADAPT_UP_FILL, "down_fill": rules.ADAPT_DOWN_FILL,
            "step": rules.ADAPT_STEP, "coef_min": rules.ADAPT_COEF_MIN, "coef_max": rules.ADAPT_COEF_MAX,
        },
    }


def reset_adaptation():
    """Сброс: все коэффициенты → 1.00, набор данных начинается заново.
    Прошлые дни, операции и статистика не пересчитываются: сброс влияет только на будущие дни."""
    with transaction.atomic():
        day = _game_state(lock=True).day
        params = list(AdaptationParam.objects.filter(store__is_active=True)
                      .select_related("store", "product").order_by("store_id", "product_id"))
        logs, changed = [], 0
        for p in params:
            if round(p.demand_coef, 2) != 1.0:
                logs.append(_adapt_log(
                    day, p.store, p.product, p.demand_coef, 1.0, 0, 0,
                    f"Сброс игроком: коэффициент {p.demand_coef:.2f} → 1.00. "
                    f"Прошлые дни не пересчитываются, новые данные копятся с нуля."))
                changed += 1
            p.demand_coef, p.updated_day = 1.0, day - 1
        AdaptationParam.objects.bulk_update(params, ["demand_coef", "updated_day"])
        AdaptationLog.objects.bulk_create(logs)
        return {"day": day, "reset": changed, "total": len(params)}


# ---------- Следующий день ----------

def next_day():
    """Порядок дня: 1) автоматизация, 2) покупатели, 3) проверка этапа, 4) номер дня +1.
    Спрос = базовый × коэффициент адаптации × шум (детерминированный от seed и дня)."""
    with transaction.atomic():
        state = _game_state(lock=True)
        day = state.day
        rng = random.Random(f"{state.seed}-{day}")

        auto = run_automation()

        coefs = {(p.store_id, p.product_id): p.demand_coef for p in AdaptationParam.objects.all()}
        items = (StockItem.objects.select_related("store", "product")
                 .filter(store__is_active=True).order_by("store_id", "product_id"))

        summary = {"day": day, "revenue": 0, "sold_items": 0, "lost_items": 0, "operations": 0}
        for item in items:
            coef = coefs.get((item.store_id, item.product_id), 1.0)
            noise = rng.uniform(rules.NOISE_MIN, rules.NOISE_MAX)  # шум берём всегда: поток случайных чисел не зависит от остатков
            demand = round(item.product.base_demand * coef * noise)
            sold = min(demand, item.qty)
            revenue = cogs = 0
            if sold > 0:
                res = sell(item.store, item.product, sold, note=f"Покупатели за день {day}")
                revenue = res.operation.cash_delta
                cogs = sold * res.operation.unit_cost
                summary["operations"] += 1
            DailyStat.objects.create(
                game_day=day, store=item.store, product=item.product,
                demand=demand, sold=sold, lost=demand - sold, revenue=revenue, cogs=cogs)
            summary["revenue"] += revenue
            summary["sold_items"] += sold
            summary["lost_items"] += demand - sold

        summary["automation"] = auto
        summary["adapted"] = _adapt_after_day(day)
        summary["unlocked"] = check_stage()
        state.day += 1
        state.save(update_fields=["day"])
        summary["new_day"] = state.day
        summary["stage"] = GameState.objects.get().stage
        return summary


# ---------- Пакетная симуляция (блок 11) ----------

class _Sim:
    """Расчёт дней в памяти: те же правила, что в run_automation()/next_day(),
    но операции, события и статистика пишутся в БД пачками (flush), а не по одной."""

    def __init__(self):
        self.out = {"operations_sales": 0, "auto_orders": 0, "auto_order_cost": 0, "revenue": 0,
                    "cogs": 0, "sold_items": 0, "lost_items": 0, "adapt_up": 0, "adapt_down": 0,
                    "automation": {"done": 0, "no_money": 0, "skipped": 0}}
        self._reset_buffers()
        self.reload()

    def _reset_buffers(self):
        self.ops, self.events, self.stats, self.alogs = [], [], [], []
        self.dirty_params = set()
        self.delta = {"revenue": 0, "profit": 0, "sales": 0}

    def reload(self):
        state = _game_state()
        self.day, self.seed, self.stage = state.day, state.seed, state.stage
        self.stores = {s.id: s for s in Store.objects.filter(is_active=True)}
        self.stock = {}
        for it in (StockItem.objects.select_related("product").filter(store__is_active=True)
                   .order_by("store_id", "product_id")):
            self.stock[(it.store_id, it.product_id)] = it
        self.params = {(p.store_id, p.product_id): p
                       for p in AdaptationParam.objects.filter(store__is_active=True)}
        self.hist = {}
        for st, pr, gd, dem, sold in DailyStat.objects.filter(
                game_day__gt=self.day - rules.ADAPT_WINDOW_DAYS, store__is_active=True
        ).order_by("game_day").values_list("store_id", "product_id", "game_day", "demand", "sold"):
            self.hist.setdefault((st, pr), []).append((gd, dem, sold))
        self.rules = list(AutomationRule.objects.filter(enabled=True, store__is_active=True)
                          .select_related("store", "product").order_by("id"))
        self.base = _totals()
        self.dirty_stores, self.dirty_stock = set(), set()

    # --- автоматизация (в начале дня) ---
    def run_automation(self):
        S = AutomationEvent.Status
        for rule in self.rules:
            item = self.stock.get((rule.store_id, rule.product_id))
            if item is None:
                self._event(rule, S.SKIPPED, 0, reason="Товар не продаётся в этой точке.")
                self.out["automation"]["skipped"] += 1
                continue
            if item.qty >= rule.min_qty:
                continue
            store, product = self.stores[rule.store_id], rule.product
            cost = rule.order_qty * product.buy_price
            if store.cash < cost:
                self._event(rule, S.NO_MONEY, item.qty,
                            reason=f"Остаток {item.qty} < {rule.min_qty}, заказ не проведён. "
                                   + _not_enough_text(product, rule.order_qty, cost, store.cash))
                self.out["automation"]["no_money"] += 1
                continue
            cash_before, stock_before = store.cash, item.qty
            store.cash -= cost
            item.qty += rule.order_qty
            self._mark(store, item)
            op = Operation(
                game_day=self.day, type=OpType.AUTO_ORDER, store=store, product=product,
                qty=rule.order_qty, unit_price=product.buy_price, cash_delta=-cost,
                cash_after=store.cash, stock_after=item.qty, rule=rule,
                note=f"Автозаказ: остаток {stock_before} < {rule.min_qty}")
            self.ops.append(op)
            self._event(rule, S.DONE, stock_before, rule.order_qty, op,
                        f"Остаток {stock_before} < {rule.min_qty}: заказано {rule.order_qty} шт. за {fmt(cost)} ₽. "
                        f"Касса {fmt(cash_before)} → {fmt(store.cash)} ₽, "
                        f"остаток {stock_before} → {item.qty} шт.")
            self.out["automation"]["done"] += 1
            self.out["auto_orders"] += 1
            self.out["auto_order_cost"] += cost

    def _event(self, rule, status, stock_before, ordered=0, op=None, reason=""):
        self.events.append((AutomationEvent(
            rule=rule, store=rule.store, product=rule.product, game_day=self.day, status=status,
            stock_before=stock_before, ordered_qty=ordered, reason=reason[:250]), op))

    def _mark(self, store, item):
        self.dirty_stores.add(store.id)
        self.dirty_stock.add((item.store_id, item.product_id))

    # --- покупатели ---
    def sell_day(self):
        rng = random.Random(f"{self.seed}-{self.day}")
        for key, item in self.stock.items():
            product, store = item.product, self.stores[item.store_id]
            param = self.params.get(key)
            coef = param.demand_coef if param else 1.0
            noise = rng.uniform(rules.NOISE_MIN, rules.NOISE_MAX)   # шум берём всегда, как в next_day()
            demand = round(product.base_demand * coef * noise)
            sold = min(demand, item.qty)
            revenue = cogs = 0
            if sold > 0:
                revenue, cogs = sold * item.sell_price, sold * product.buy_price
                item.qty -= sold
                store.cash += revenue
                self._mark(store, item)
                self.ops.append(Operation(
                    game_day=self.day, type=OpType.SALE, store=store, product=product, qty=-sold,
                    unit_price=item.sell_price, unit_cost=product.buy_price, cash_delta=revenue,
                    cash_after=store.cash, stock_after=item.qty, note=f"Покупатели за день {self.day}"))
                self.out["operations_sales"] += 1
                self.delta["sales"] += 1
            self.stats.append(DailyStat(
                game_day=self.day, store=store, product=product, demand=demand, sold=sold,
                lost=demand - sold, revenue=revenue, cogs=cogs))
            self.hist.setdefault(key, []).append((self.day, demand, sold))
            self.delta["revenue"] += revenue
            self.delta["profit"] += revenue - cogs
            self.out["revenue"] += revenue
            self.out["cogs"] += cogs
            self.out["sold_items"] += sold
            self.out["lost_items"] += demand - sold

    def adapt_day(self):
        """Адаптация после покупателей: те же правила, что в _adapt_after_day()."""
        for key, item in self.stock.items():
            p = self.params.get(key)
            if p is None:
                continue
            rows = [r for r in self.hist.get(key, [])
                    if r[0] > self.day - rules.ADAPT_WINDOW_DAYS]
            self.hist[key] = rows
            rows = [r for r in rows if r[0] > p.updated_day]
            demand, sold = sum(r[1] for r in rows), sum(r[2] for r in rows)
            res = _adapt_decision(p.demand_coef, len(rows), demand, sold)
            if res is None:
                continue
            new, reason, _ = res
            self.alogs.append(_adapt_log(self.day, self.stores[item.store_id], item.product,
                                         p.demand_coef, new, demand, sold, reason))
            self.out["adapt_up" if new > p.demand_coef else "adapt_down"] += 1
            p.demand_coef, p.updated_day = new, self.day
            self.dirty_params.add(key)

    def stage_ready(self):
        order = [s.value for s in Stage]
        idx = order.index(self.stage)
        if idx + 1 >= len(order):
            return False
        goals = rules.STAGE_RULES[order[idx + 1]]
        return all(self.base[k] + self.delta[k] >= v for k, v in goals.items())

    # --- запись в БД ---
    def flush(self):
        if self.ops:
            if connection.features.can_return_rows_from_bulk_insert:
                Operation.objects.bulk_create(self.ops, batch_size=500)
            else:
                for op in self.ops:
                    op.save()
        for ev, op in self.events:
            ev.operation_id = op.id if op is not None else None
        AutomationEvent.objects.bulk_create([e for e, _ in self.events], batch_size=500)
        DailyStat.objects.bulk_create(self.stats, batch_size=500)
        Store.objects.bulk_update([self.stores[i] for i in self.dirty_stores], ["cash"])
        StockItem.objects.bulk_update([self.stock[k] for k in self.dirty_stock], ["qty"])
        AdaptationParam.objects.bulk_update([self.params[k] for k in self.dirty_params],
                                            ["demand_coef", "updated_day"])
        AdaptationLog.objects.bulk_create(self.alogs, batch_size=500)
        GameState.objects.update(day=self.day)
        self._reset_buffers()
        self.dirty_stores, self.dirty_stock = set(), set()

    # --- простой ---
    def idle_reason(self):
        """None, если день имеет смысл. Иначе (код, текст): продавать нечего и автозаказ не сработает."""
        if any(it.qty > 0 for it in self.stock.values()):
            return None
        for rule in self.rules:
            item = self.stock.get((rule.store_id, rule.product_id))
            if item is not None and item.qty < rule.min_qty and \
                    self.stores[rule.store_id].cash >= rule.order_qty * rule.product.buy_price:
                return None
        cheapest = min((it.product.buy_price for it in self.stock.values()), default=0)
        if self.stores and max(s.cash for s in self.stores.values()) < cheapest:
            return ("deadlock", "Склады пусты, а денег в кассах не хватает даже на одну единицу самого "
                                "дешёвого товара. Дальше игра не пойдёт: нажмите «Сброс игры».")
        return ("idle", "Склады пусты и ни одно правило автозаказа не сработает: продавать нечего. "
                        "Закупите товар вручную или включите правила автоматизации.")


def simulate_days(days, *, stop_when_idle=True):
    """Пакетная симуляция: N дней в одной транзакции (ошибка откатывает всё).
    Порядок дня тот же, что в next_day(). Останавливается раньше, если продавать нечего."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= rules.MAX_SIM_DAYS:
        raise InvalidQuantity(f"Количество дней: нужно целое число от 1 до {rules.MAX_SIM_DAYS}.")
    started = time.perf_counter()
    with transaction.atomic():
        state = _game_state(lock=True)
        ops_before = Operation.objects.count()
        sim = _Sim()
        from_day, stage_before = sim.day, sim.stage
        cash_before = sum(s.cash for s in sim.stores.values())
        unlocked, stopped, done = [], None, 0
        for _ in range(days):
            if stop_when_idle:
                reason = sim.idle_reason()
                if reason:
                    stopped = {"code": reason[0], "message": reason[1], "day": sim.day}
                    break
            sim.run_automation()
            sim.sell_day()
            sim.adapt_day()
            if sim.stage_ready():
                sim.flush()
                unlocked += check_stage()
                sim.reload()
            sim.day += 1
            done += 1
        sim.flush()
        o = sim.out
        return {
            "days_requested": days, "days_done": done, "from_day": from_day,
            "to_day": sim.day - 1 if done else None, "new_day": sim.day,
            "operations": Operation.objects.count() - ops_before,
            "sales_operations": o["operations_sales"], "auto_orders": o["auto_orders"],
            "auto_order_cost": o["auto_order_cost"], "revenue": o["revenue"], "cogs": o["cogs"],
            "profit": o["revenue"] - o["cogs"], "sold_items": o["sold_items"],
            "lost_items": o["lost_items"], "automation": o["automation"], "unlocked": unlocked,
            "stage_before": stage_before, "stage": GameState.objects.get().stage,
            "cash_before": cash_before,
            "cash_after": Store.objects.filter(is_active=True).aggregate(s=Sum("cash"))["s"] or 0,
            "adaptation": {"up": o["adapt_up"], "down": o["adapt_down"]},
            "stopped": stopped, "elapsed_ms": round((time.perf_counter() - started) * 1000),
        }


# ---------- Сверка ----------

def reconcile():
    """Сверка с журналом: касса, остатки, деньги игрока, долг."""
    checks = []
    state = _game_state()
    head = Store.objects.order_by("id").first()

    for store in Store.objects.order_by("id"):
        delta = Operation.objects.filter(store=store).aggregate(s=Sum("cash_delta"))["s"] or 0
        expected = (state.start_cash if store.id == head.id else 0) + delta
        checks.append({"name": f"Касса «{store.name}»", "actual": store.cash,
                       "expected": expected, "ok": store.cash == expected})

    for item in StockItem.objects.select_related("store", "product").order_by("store_id", "product_id"):
        expected = Operation.objects.filter(
            store=item.store, product=item.product).aggregate(s=Sum("qty"))["s"] or 0
        checks.append({"name": f"Остаток «{item.product.name}» ({item.store.name})",
                       "actual": item.qty, "expected": expected, "ok": item.qty == expected})

    wallet = PlayerWallet.objects.first()
    expected_wallet = Operation.objects.aggregate(s=Sum("wallet_delta"))["s"] or 0
    actual_wallet = wallet.balance if wallet else 0
    checks.append({"name": "Деньги игрока", "actual": actual_wallet,
                   "expected": expected_wallet, "ok": actual_wallet == expected_wallet})

    lent = -(Operation.objects.filter(type=OpType.LOAN_OUT).aggregate(s=Sum("cash_delta"))["s"] or 0)
    repaid = Operation.objects.filter(type=OpType.DEBT_REPAY).aggregate(s=Sum("cash_delta"))["s"] or 0
    checks.append({"name": "Долг игрока", "actual": debt_total(),
                   "expected": lent - repaid, "ok": debt_total() == lent - repaid})

    return {"ok": all(c["ok"] for c in checks), "checks": checks}


# ---------- Сброс игры ----------

def reset_game():
    with transaction.atomic():
        for model in (AutomationEvent, Operation, DailyStat, AdaptationLog, AdaptationParam,
                      AutomationRule, Debt, StockItem, Store, PlayerWallet, GameState):
            model.objects.all().delete()
    call_command("seed_game")
