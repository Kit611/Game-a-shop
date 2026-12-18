from django.db import models


class Stage(models.TextChoices):
    KIOSK = "kiosk", "Ларёк"
    SHOP = "shop", "Магазин"
    CHAIN = "chain", "Сеть"


STAGE_ORDER = [Stage.KIOSK, Stage.SHOP, Stage.CHAIN]


def stage_index(stage):
    return [s.value for s in STAGE_ORDER].index(stage)


class OpType(models.TextChoices):
    SALE = "sale", "Продажа"
    PURCHASE = "purchase", "Закупка"
    AUTO_ORDER = "auto_order", "Автозаказ"
    WITHDRAW = "withdraw", "Изъятие"
    STAGE_UNLOCK = "stage_unlock", "Переход на этап"
    INVEST = "invest", "Вложение игрока"
    LOAN_OUT = "loan_out", "Заём выдан"
    LOAN_IN = "loan_in", "Заём получен"
    DEBT_REPAY = "debt_repay", "Возврат долга"


class GameState(models.Model):
    day = models.PositiveIntegerField(default=1)
    stage = models.CharField(max_length=10, choices=Stage.choices, default=Stage.KIOSK)
    seed = models.PositiveIntegerField(default=42)
    start_cash = models.PositiveIntegerField(default=10_000)


class Store(models.Model):
    name = models.CharField(max_length=60)
    stage = models.CharField(max_length=10, choices=Stage.choices, default=Stage.KIOSK)
    cash = models.IntegerField(default=0)
    opened_day = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Product(models.Model):
    name = models.CharField(max_length=60, unique=True)
    buy_price = models.PositiveIntegerField()
    base_sell_price = models.PositiveIntegerField()
    base_demand = models.PositiveIntegerField()
    unlock_stage = models.CharField(max_length=10, choices=Stage.choices, default=Stage.KIOSK)

    def __str__(self):
        return self.name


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
    min_qty = models.PositiveIntegerField()
    order_qty = models.PositiveIntegerField()
    enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "product"], name="uniq_rule_store_product")]


class Operation(models.Model):
    game_day = models.PositiveIntegerField(db_index=True)
    type = models.CharField(max_length=15, choices=OpType.choices, db_index=True)
    store = models.ForeignKey(Store, on_delete=models.PROTECT)
    product = models.ForeignKey(Product, null=True, blank=True, on_delete=models.PROTECT)
    qty = models.IntegerField(default=0)
    unit_price = models.PositiveIntegerField(default=0)
    unit_cost = models.PositiveIntegerField(default=0)
    cash_delta = models.IntegerField(default=0)        # изменение денег магазина
    wallet_delta = models.IntegerField(default=0)      # изменение денег игрока
    cash_after = models.IntegerField()
    stock_after = models.IntegerField(null=True)
    rule = models.ForeignKey(AutomationRule, null=True, blank=True, on_delete=models.SET_NULL)
    note = models.CharField(max_length=250, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["store", "game_day"]),
            models.Index(fields=["store", "product", "type"]),
        ]
        ordering = ["id"]


class PlayerWallet(models.Model):
    balance = models.PositiveIntegerField(default=0)


class Debt(models.Model):
    """Долг игрока головному магазину: взят на открытие новой точки."""
    creditor = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="debts_owed")
    debtor_store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="debts_taken")
    amount = models.PositiveIntegerField()
    repaid = models.PositiveIntegerField(default=0)
    created_day = models.PositiveIntegerField(default=1)

    @property
    def left(self):
        return self.amount - self.repaid


class AutomationEvent(models.Model):
    class Status(models.TextChoices):
        DONE = "done", "Выполнено"
        NO_MONEY = "no_money", "Не хватило денег"
        SKIPPED = "skipped", "Пропущено"

    rule = models.ForeignKey(AutomationRule, null=True, blank=True, on_delete=models.SET_NULL)
    store = models.ForeignKey(Store, null=True, on_delete=models.CASCADE)
    product = models.ForeignKey(Product, null=True, on_delete=models.CASCADE)
    game_day = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices)
    stock_before = models.IntegerField()
    ordered_qty = models.PositiveIntegerField(default=0)
    operation = models.ForeignKey(Operation, null=True, blank=True, on_delete=models.SET_NULL)
    reason = models.CharField(max_length=250, blank=True)

    class Meta:
        ordering = ["-id"]


class DailyStat(models.Model):
    game_day = models.PositiveIntegerField()
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    demand = models.PositiveIntegerField()
    sold = models.PositiveIntegerField()
    lost = models.PositiveIntegerField()
    revenue = models.PositiveIntegerField()
    cogs = models.PositiveIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["game_day", "store", "product"], name="uniq_daily")]


class AdaptationParam(models.Model):
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    demand_coef = models.FloatField(default=1.0)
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
