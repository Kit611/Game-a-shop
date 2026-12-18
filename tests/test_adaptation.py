"""Блок 8: адаптация спроса, журнал причин, сброс, заметный эффект."""
from game import engine, rules
from game.models import AdaptationLog, AdaptationParam, DailyStat, Operation, StockItem
from .helpers import head, prod


def coef(name, store=None):
    return AdaptationParam.objects.get(store=store or head(), product__name=name).demand_coef


def test_decision_rule_directions_and_limits():
    d = engine._adapt_decision
    assert d(1.0, 3, 100, 100)[0] == 1.1                       # всегда в наличии → рост
    assert d(1.0, 3, 100, 60)[0] == 0.9                        # частые нехватки → падение
    assert d(1.0, 3, 100, 90) is None                          # серединка: без изменений
    assert d(1.0, 2, 100, 100) is None                         # мало дней данных
    assert d(1.0, 5, 0, 0) is None                             # спроса не было
    assert d(2.0, 3, 100, 100) is None                         # верхняя граница
    assert d(0.5, 3, 100, 0) is None                           # нижняя граница
    assert d(1.95, 3, 100, 100)[0] == 2.0                      # упирается в максимум
    text = d(1.0, 4, 50, 50)[1]
    assert "4 дн." in text and "хотели 50" in text and "продано 50 (100%)" in text and "1.00 → 1.10" in text


def test_starved_product_loses_demand_and_logs_reason(game):
    StockItem.objects.update(qty=0)
    for _ in range(3):
        engine.next_day()
    assert coef("Хлеб") == 0.9
    lg = AdaptationLog.objects.filter(product__name="Хлеб").get()
    assert (lg.old_coef, lg.new_coef, lg.sold_7d, lg.lost_share) == (1.0, 0.9, 0, 1.0)
    assert lg.game_day == 3 and "спрос падает" in lg.reason and "1.00 → 0.90" in lg.reason


def test_no_change_before_min_days(game):
    StockItem.objects.update(qty=0)
    engine.simulate_days(2, stop_when_idle=False)
    assert coef("Хлеб") == 1.0 and not AdaptationLog.objects.exists()


def test_adaptation_only_affects_future_days(game):
    """Коэффициент влияет на спрос следующих дней, а не на уже записанные."""
    engine.create_rule(head(), prod("Хлеб"), 25, 40)
    engine.simulate_days(10)
    stats_before = list(DailyStat.objects.order_by("id").values_list("id", "demand", "sold", "revenue"))
    ops_before = Operation.objects.count()
    engine.reset_adaptation()
    assert list(DailyStat.objects.order_by("id").values_list("id", "demand", "sold", "revenue"))[:len(stats_before)] == stats_before
    assert Operation.objects.count() == ops_before


def test_reset_returns_to_one_logs_and_restarts_window(game):
    StockItem.objects.update(qty=0)
    engine.simulate_days(6, stop_when_idle=False)
    assert coef("Хлеб") < 1.0
    n_log = AdaptationLog.objects.count()
    r = engine.reset_adaptation()
    assert r["reset"] >= 1 and all(p.demand_coef == 1.0 for p in AdaptationParam.objects.all())
    reset_logs = AdaptationLog.objects.order_by("-id")[:r["reset"]]
    assert all("Сброс игроком" in l.reason and l.new_coef == 1.0 for l in reset_logs)
    assert AdaptationLog.objects.count() == n_log + r["reset"]
    # старые дни не считаются: после сброса снова нужно ≥ 3 новых дней
    engine.next_day(); engine.next_day()
    assert coef("Хлеб") == 1.0
    engine.next_day()
    assert coef("Хлеб") == 0.9
    # повторный сброс, когда всё уже 1.00, ничего не пишет в журнал
    engine.reset_adaptation()
    count = AdaptationLog.objects.count()
    assert engine.reset_adaptation()["reset"] == 0 and AdaptationLog.objects.count() == count


def test_visible_effect_stocked_grows_unstocked_shrinks(game):
    """Сценарий: автозаказ держит хлеб на полке — спрос на него растёт, а на чипсы без запаса падает."""
    engine.create_rule(head(), prod("Хлеб"), 25, 40)
    engine.simulate_days(7)
    first = sum(DailyStat.objects.filter(product__name="Хлеб", game_day__lte=7).values_list("demand", flat=True))
    engine.simulate_days(33)
    last = sum(DailyStat.objects.filter(product__name="Хлеб", game_day__gt=33).values_list("demand", flat=True))
    assert coef("Хлеб") >= 1.5 and coef("Чипсы") <= 0.7
    assert last >= first * 1.3                                 # спрос за неделю вырос минимум на 30%
    assert engine.reconcile()["ok"]


def test_overview_and_reset_api(game, client):
    StockItem.objects.update(qty=0)
    engine.simulate_days(4, stop_when_idle=False)
    d = client.get("/api/adaptation/").json()
    item = next(i for i in d["items"] if i["product_name"] == "Хлеб")
    assert item["coef"] == 0.9 and item["trend"] == "down" and item["demand_per_day"] == round(14 * 0.9, 1)
    assert d["log_total"] >= 1 and d["log"][0]["reason"] and d["settings"]["step"] == rules.ADAPT_STEP
    assert client.get("/api/adaptation/?limit=1").json()["log"].__len__() == 1
    r = client.post("/api/adaptation/reset/").json()
    assert r["ok"] and r["result"]["reset"] >= 1
    assert all(i["coef"] == 1.0 for i in client.get("/api/adaptation/").json()["items"])


def test_new_store_gets_its_own_coefficients(game):
    from .helpers import force_stage, fund_wallet
    force_stage("chain")
    fund_wallet(20_000)
    new = engine.open_store()
    store = new["store"] if isinstance(new, dict) else new
    items = engine.adaptation_overview()["items"]
    assert len({i["store_id"] for i in items}) == 2
