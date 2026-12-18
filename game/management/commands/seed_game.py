from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from game import engine, rules
from game.models import (
    AdaptationParam, GameState, PlayerWallet, Product, Stage, Store, StockItem,
)


class Command(BaseCommand):
    help = (
        "Создаёт начальное состояние игры: товары, ларёк, стартовую закупку. "
        "Повторный запуск ничего не дублирует (для полного сброса: POST /api/reset/)."
    )

    @transaction.atomic
    def handle(self, *args, **options):
        # 1. Справочник товаров обновляется всегда (можно править rules.py и запускать снова)
        products = []
        for p in rules.PRODUCTS:
            obj, _ = Product.objects.update_or_create(
                name=p["name"],
                defaults={
                    "buy_price": p["buy"],
                    "base_sell_price": p["sell"],
                    "base_demand": p["demand"],
                    "unlock_stage": p["stage"],
                },
            )
            products.append(obj)

        # 2. Если игра уже создана, на этом всё
        if GameState.objects.exists():
            self.stdout.write(self.style.WARNING(
                "Игра уже создана, состояние не тронуто. Для сброса: POST /api/reset/"
            ))
            return

        # 3. Состояние игры и кошелёк игрока
        GameState.objects.create(
            day=1, stage=Stage.KIOSK,
            seed=getattr(settings, "GAME_SEED", 42),
            start_cash=rules.START_CASH,
        )
        PlayerWallet.objects.create(balance=0)

        # 4. Ларёк со стартовыми деньгами
        store = Store.objects.create(
            name=rules.START_STORE_NAME, stage=Stage.KIOSK,
            cash=rules.START_CASH, opened_day=1,
        )

        # 5. Ассортимент ларька: пустые полки и коэффициенты адаптации 1.0
        kiosk_products = [p for p in products if p.unlock_stage == Stage.KIOSK]
        for product in kiosk_products:
            StockItem.objects.create(
                store=store, product=product, qty=0, sell_price=product.base_sell_price,
            )
            AdaptationParam.objects.create(store=store, product=product, demand_coef=1.0)

        # 6. Стартовая закупка проводится обычной поставкой, поэтому она есть в журнале
        #    и сверка остатков и денег сходится с первой секунды
        for product in kiosk_products:
            engine.receive_delivery(
                store, product, rules.START_STOCK_QTY, note="Стартовая закупка",
            )

        store.refresh_from_db()
        self.stdout.write(self.style.SUCCESS(
            f"Готово: товаров {len(products)}, в ларьке {len(kiosk_products)}, "
            f"касса {store.cash} ₽ после стартовой закупки."
        ))
