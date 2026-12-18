"""Демо-сценарий блока 8: наглядно показывает, как адаптация меняет спрос.

Запуск:  python manage.py demo_adaptation
ВНИМАНИЕ: игра сбрасывается и начинается заново.
Автозаказ держит на полке хлеб и воду, остальные товары никто не пополняет.
Через 60 дней у «своих» товаров спрос вырос, у остальных упал."""
from django.core.management.base import BaseCommand

from game import engine
from game.models import Product


class Command(BaseCommand):
    help = "Сбрасывает игру и показывает эффект адаптации спроса за 60 дней"

    def handle(self, *args, **opts):
        engine.reset_game()
        head = engine.head_store()
        for name, low, order in (("Хлеб", 25, 40), ("Вода 0,5 л", 30, 50)):
            engine.create_rule(head, Product.objects.get(name=name), low, order)
        self.stdout.write("Правила: Хлеб (<25 → 40 шт.), Вода (<30 → 50 шт.). Остальное не пополняется.\n")
        for _ in range(6):
            s = engine.simulate_days(10, stop_when_idle=False)
            items = engine.adaptation_overview()["items"]
            line = ", ".join(f"{i['product_name'].split()[0]} {i['coef']:.2f}" for i in items)
            self.stdout.write(f"День {s['new_day'] - 1:>3}: выручка за 10 дн. {s['revenue']:>6} ₽ | {line}")
        self.stdout.write("\nПоследние записи журнала адаптации:")
        for e in engine.adaptation_overview(limit=5)["log"]:
            self.stdout.write(f"  день {e['game_day']}: {e['product_name']} {e['old_coef']:.2f} → {e['new_coef']:.2f}. {e['reason']}")
