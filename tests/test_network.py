import pytest
from game import engine, rules
from game.models import Debt, Operation, OpType, PlayerWallet, Store, StockItem
from .helpers import add_capital, force_stage, fund_wallet, head, prod

COST = rules.NEW_STORE_COST


def wallet():
    return PlayerWallet.objects.get().balance


def test_stores_locked_before_chain(game):
    with pytest.raises(engine.FeatureLocked):
        engine.open_store()
    force_stage("shop")
    with pytest.raises(engine.FeatureLocked):
        engine.open_store()


def test_open_store_from_wallet(game):
    force_stage("chain")
    fund_wallet(COST + 500)
    res = engine.open_store()
    store = res["store"]
    assert store.cash == COST and res["loan"] == 0 and res["from_wallet"] == COST
    assert wallet() == 500
    assert not Debt.objects.exists()
    assert store.stage == "chain" and store.name == "Точка №2"
    # у новой точки все товары до «Сети» включительно, полки пустые
    assert StockItem.objects.filter(store=store).count() == len(rules.PRODUCTS)
    assert not StockItem.objects.filter(store=store, qty__gt=0).exists()
    op = Operation.objects.get(type=OpType.INVEST)
    assert op.store_id == store.id and op.cash_delta == COST and op.wallet_delta == -COST
    assert engine.reconcile()["ok"]


def test_wallet_short_offers_loan(game):
    force_stage("chain")
    fund_wallet(3_000)
    add_capital(20_000)                       # в головной кассе есть деньги
    with pytest.raises(engine.WalletInsufficient) as e:
        engine.open_store()
    d = e.value.details
    assert e.value.status == 409
    assert d["cost"] == COST and d["wallet"] == 3_000 and d["loan"] == COST - 3_000 and d["can_loan"]
    assert "вернуть" in e.value.message
    # ничего не создано и не списано
    assert Store.objects.count() == 1 and wallet() == 3_000 and not Debt.objects.exists()


def test_open_store_with_loan_creates_debt(game):
    force_stage("chain")
    fund_wallet(3_000)
    add_capital(20_000)
    head_cash = Store.objects.get(pk=head().pk).cash
    res = engine.open_store(allow_loan=True)
    loan = COST - 3_000
    store = res["store"]
    assert res["loan"] == loan and res["from_wallet"] == 3_000
    assert store.cash == COST and wallet() == 0
    assert Store.objects.get(pk=head().pk).cash == head_cash - loan
    debt = Debt.objects.get()
    assert debt.amount == loan and debt.left == loan and debt.debtor_store_id == store.id
    types = sorted(Operation.objects.filter(type__in=["invest", "loan_out", "loan_in"]).values_list("type", flat=True))
    assert types == ["invest", "loan_in", "loan_out"]
    assert engine.debt_total() == loan
    assert engine.reconcile()["ok"]


def test_empty_wallet_takes_whole_amount_as_loan(game):
    force_stage("chain")
    add_capital(20_000)
    res = engine.open_store(allow_loan=True)
    assert res["from_wallet"] == 0 and res["loan"] == COST
    assert not Operation.objects.filter(type=OpType.INVEST).exists()
    assert engine.reconcile()["ok"]


def test_loan_refused_when_head_has_no_money(game):
    force_stage("chain")
    head_obj = head()
    Store.objects.filter(pk=head_obj.pk).update(cash=100)
    with pytest.raises(engine.WalletInsufficient) as e:
        engine.open_store()
    assert e.value.details["can_loan"] is False
    assert "тоже не получится" in e.value.message and "вернуть" not in e.value.message
    with pytest.raises(engine.NotEnoughMoney):
        engine.open_store(allow_loan=True)
    assert Store.objects.count() == 1


def test_repay_debt_partial_and_full(game):
    force_stage("chain")
    add_capital(20_000)
    engine.open_store(allow_loan=True)               # долг 10 000
    fund_wallet(4_000)
    res = engine.repay_debt(1_500)
    assert res.changes["debt"] == {"before": COST, "after": COST - 1_500}
    assert res.changes["wallet"] == {"before": 4_000, "after": 2_500}
    assert engine.debt_total() == COST - 1_500
    assert engine.reconcile()["ok"]
    engine.repay_debt(2_500)
    assert wallet() == 0 and engine.debt_total() == COST - 4_000
    assert engine.reconcile()["ok"]


def test_repay_errors(game):
    force_stage("chain")
    with pytest.raises(engine.DebtError):
        engine.repay_debt(100)                       # долгов нет
    add_capital(20_000)
    engine.open_store(allow_loan=True)
    with pytest.raises(engine.NotEnoughMoney):
        engine.repay_debt(100)                       # кошелёк пуст
    fund_wallet(100)
    with pytest.raises(engine.DebtError):
        engine.repay_debt(COST + 1)                  # больше долга
    with pytest.raises(engine.InvalidQuantity):
        engine.repay_debt(0)


def test_repay_returns_money_to_head_store(game):
    force_stage("chain")
    add_capital(20_000)
    engine.open_store(allow_loan=True)
    fund_wallet(COST)
    before = Store.objects.get(pk=head().pk).cash
    engine.repay_debt(COST)
    assert Store.objects.get(pk=head().pk).cash == before + COST
    assert engine.debt_total() == 0 and wallet() == 0
    assert engine.reconcile()["ok"]


def test_store_limit(game):
    force_stage("chain")
    add_capital(10 * COST)
    for _ in range(rules.MAX_STORES - 1):
        engine.open_store(allow_loan=True)
    with pytest.raises(engine.MaxStores):
        engine.open_store(allow_loan=True)


def test_new_store_sells_and_reconciles(game):
    force_stage("chain")
    add_capital(20_000)
    store = engine.open_store(allow_loan=True)["store"]
    engine.receive_delivery(store, prod("Кофе молотый"), 5)     # товар сети доступен
    for _ in range(10):
        engine.next_day()
    assert Operation.objects.filter(store=store, type=OpType.SALE).exists()
    assert engine.report(store)["revenue"] > 0
    assert engine.reconcile()["ok"]


def test_loan_and_invest_are_not_revenue_or_expense(game):
    force_stage("chain")
    add_capital(20_000)
    before = engine.report()
    engine.open_store(allow_loan=True)
    after = engine.report()
    for key in ("revenue", "cogs", "profit", "purchases", "withdrawn"):
        assert after[key] == before[key]
