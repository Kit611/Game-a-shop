from django.db import models

class Stage(models.TextChoices):
    KIOSK = "kiosk", "Ларёк"
    SHOP = "shop", "Магазин"
    CHAIN = "chain", "Сеть"


class OpType(models.TextChoices):
    SALE = "sale", "Продажа"
    PURCHASE = "purchase", "Закупка (поставка)"
    AUTO_ORDER = "auto_order", "Автозаказ"
    WITHDRAW = "withdraw", "Изъятие игроком"
    STAGE_UNLOCK = "stage_unlock", "Переход на этап"


class GameState(models.Model):
    day = models.PositiveIntegerField(default=1)
    stage = models.CharField(max_length=10, choices=Stage.choices, default=Stage.KIOSK)
    seed = models.PositiveIntegerField(default=42)
    start_cash = models.PositiveIntegerField(default=10_000)


class Store(models.Model):
    name = models.CharField(max_length=60)
    stage = models.CharField(max_length=10, choices=Stage.choices, default=Stage.KIOSK)
    cash = models.IntegerField(default=0)          # деньги магазина
    opened_day = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)


class Product(models.Model):
    name = models.CharField(max_length=60, unique=True)
    buy_price = models.PositiveIntegerField()       # закупка
    base_sell_price = models.PositiveIntegerField() # розница по умолчанию
    base_demand = models.PositiveIntegerField()     # покупателей/день до адаптации
    unlock_stage = models.CharField(max_length=10, choices=Stage.choices, default=Stage.KIOSK)


class StockItem(models.Model):
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="stock")
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    qty = models.PositiveIntegerField(default=0)
    sell_price = models.PositiveIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "product"], name="uniq_store_product")]


class AutomationRule(models.Model):
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    min_qty = models.PositiveIntegerField()         # порог
    order_qty = models.PositiveIntegerField()       # сколько заказать
    enabled = models.BooleanField(default=True)


class Operation(models.Model):
    game_day = models.PositiveIntegerField(db_index=True)
    type = models.CharField(max_length=15, choices=OpType.choices, db_index=True)
    store = models.ForeignKey(Store, on_delete=models.PROTECT)
    product = models.ForeignKey(Product, null=True, blank=True, on_delete=models.PROTECT)
    qty = models.IntegerField(default=0)             # + приход, − расход товара
    unit_price = models.PositiveIntegerField(default=0)  # цена операции
    unit_cost = models.PositiveIntegerField(default=0)   # себестоимость (для sale)
    cash_delta = models.IntegerField(default=0)      # изменение денег магазина (+/−)
    cash_after = models.IntegerField()               # деньги магазина после
    stock_after = models.IntegerField(null=True)     # остаток товара после
    rule = models.ForeignKey(AutomationRule, null=True, blank=True, on_delete=models.SET_NULL)
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["store", "game_day"]),
            models.Index(fields=["store", "product", "type"]),
        ]
        ordering = ["id"]


class PlayerWallet(models.Model):
    balance = models.PositiveIntegerField(default=0)  # деньги игрока, отдельно от магазинов


class AutomationEvent(models.Model):
    class Status(models.TextChoices):
        DONE = "done", "Выполнено"
        NO_MONEY = "no_money", "Не хватило денег"
        SKIPPED = "skipped", "Пропущено"

    rule = models.ForeignKey(AutomationRule, on_delete=models.CASCADE)
    game_day = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices)
    stock_before = models.IntegerField()
    ordered_qty = models.PositiveIntegerField(default=0)
    operation = models.ForeignKey(Operation, null=True, blank=True, on_delete=models.SET_NULL)
    reason = models.CharField(max_length=200, blank=True)


class DailyStat(models.Model):
    game_day = models.PositiveIntegerField()
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    demand = models.PositiveIntegerField()           # сколько хотели купить
    sold = models.PositiveIntegerField()             # сколько продано
    lost = models.PositiveIntegerField()             # упущенный спрос (нет остатка)
    revenue = models.PositiveIntegerField()
    cogs = models.PositiveIntegerField()             # себестоимость проданного

    class Meta:
        constraints = [models.UniqueConstraint(fields=["game_day", "store", "product"], name="uniq_daily")]


class AdaptationParam(models.Model):
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    demand_coef = models.FloatField(default=1.0)     # начальное значение 1.0
    updated_day = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "product"], name="uniq_adapt")]


class AdaptationLog(models.Model):
    game_day = models.PositiveIntegerField()
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    old_coef = models.FloatField()
    new_coef = models.FloatField()
    sold_7d = models.PositiveIntegerField()
    expected_7d = models.FloatField()
    lost_share = models.FloatField()
    reason = models.CharField(max_length=250)