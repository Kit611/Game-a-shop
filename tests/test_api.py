from game import engine, rules
from game.models import Product
from .helpers import add_capital, force_stage, fund_wallet, head, prod


def pid(name):
    return Product.objects.get(name=name).id


def test_state_has_progress_and_stage_info(game, client):
    d = client.get("/api/state/").json()
    assert d["stage"] == "kiosk" and d["stage_name"] == "Ларёк"
    assert d["progress"]["next"]["key"] == "shop"
    assert d["automation"] == {"limit": rules.RULE_LIMITS["kiosk"], "used": 0}
    assert d["network"]["can_open"] is False
    s = d["stores"][0]
    assert s["cash"] == 6900 and "report" in s and len(s["stock"]) == 4


def test_error_format_has_code_message_details(game, client):
    r = client.post("/api/sell/", {"product_id": pid("Хлеб"), "qty": 999}, format="json")
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False and body["error"]["code"] == "out_of_stock"
    assert "только 20 шт." in body["error"]["message"] and "details" in body["error"]


def test_automation_crud(game, client):
    r = client.post("/api/automation/", {"product_id": pid("Хлеб"), "min_qty": 10, "order_qty": 30}, format="json")
    assert r.status_code == 201
    rid = r.json()["rule"]["id"]
    dup = client.post("/api/automation/", {"product_id": pid("Хлеб"), "min_qty": 5, "order_qty": 5}, format="json")
    assert dup.status_code == 400 and dup.json()["error"]["code"] == "duplicate_rule"
    lst = client.get("/api/automation/").json()
    assert lst["used"] == 1 and lst["rules"][0]["product_name"] == "Хлеб" and lst["rules"][0]["stock_now"] == 20
    assert client.patch(f"/api/automation/{rid}/", {"enabled": False}, format="json").json()["rule"]["enabled"] is False
    assert client.delete(f"/api/automation/{rid}/").status_code == 200
    assert client.get("/api/automation/").json()["rules"] == []


def test_automation_feed_after_trigger(game, client):
    engine.create_rule(head(), prod("Хлеб"), 25, 30)       # на складе 20 < 25
    r = client.post("/api/next-day/").json()
    assert r["summary"]["automation"]["done"] == 1
    feed = client.get("/api/automation/").json()["events"]
    assert feed[0]["status"] == "done" and feed[0]["product_name"] == "Хлеб" and "заказано 30" in feed[0]["reason"]


def test_open_store_api_flow(game, client):
    r = client.post("/api/stores/open/", {}, format="json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "feature_locked"
    force_stage("chain")
    add_capital(20_000)
    r = client.post("/api/stores/open/", {}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "wallet_insufficient"
    assert r.json()["error"]["details"]["loan"] == rules.NEW_STORE_COST
    r = client.post("/api/stores/open/", {"allow_loan": True}, format="json")
    assert r.status_code == 200 and r.json()["loan"] == rules.NEW_STORE_COST
    st = client.get("/api/state/").json()
    assert st["debt_total"] == rules.NEW_STORE_COST and len(st["stores"]) == 2 and st["network"]["count"] == 2
    fund_wallet(1_000)
    r = client.post("/api/debts/repay/", {"amount": 1_000}, format="json").json()
    assert r["ok"] and r["changes"]["debt"]["after"] == rules.NEW_STORE_COST - 1_000


def test_manual_sale_can_trigger_stage(game, client, monkeypatch):
    monkeypatch.setitem(rules.STAGE_RULES, "shop", {"revenue": 1, "sales": 1})
    r = client.post("/api/sell/", {"product_id": pid("Хлеб"), "qty": 1}, format="json").json()
    assert r["ok"] and r["unlocked"][0]["stage"] == "shop"


def test_report_and_reconcile_after_reset(game, client):
    client.post("/api/next-day/")
    assert client.get("/api/report/").json()["reconciliation"]["ok"]
    assert client.post("/api/reset/").json()["ok"]
    st = client.get("/api/state/").json()
    assert st["day"] == 1 and st["stage"] == "kiosk" and st["stores"][0]["cash"] == 6900
    assert client.get("/api/report/").json()["reconciliation"]["ok"]


def test_period_report_separates_profit_from_cash_outflows(game, client):
    store = head()
    engine.sell(store, prod("Хлеб"), 2)
    engine.withdraw(store, 100)

    response = client.get("/api/report/?day_from=1&day_to=1").json()["report"]
    assert response["revenue"] == 80
    assert response["cogs"] == 50
    assert response["profit"] == 30
    assert response["manual_purchases"] == 3100
    assert response["auto_orders"] == 0
    assert response["purchases"] == 3100
    assert response["withdrawn"] == 100
    assert response["sold_items"] == 2
    assert response["sales_operations"] == 1
    assert response["operations"] == 6


def test_period_report_validates_day_range(game, client):
    bad = client.get("/api/report/?day_from=3&day_to=2")
    assert bad.status_code == 400
    bad_number = client.get("/api/report/?day_from=abc")
    assert bad_number.status_code == 400
    future = client.get("/api/report/?day_to=999")
    assert future.status_code == 400


def test_reset_clears_network_and_debts(game, client):
    force_stage("chain")
    add_capital(20_000)
    engine.open_store(allow_loan=True)
    client.post("/api/reset/")
    st = client.get("/api/state/").json()
    assert len(st["stores"]) == 1 and st["debt_total"] == 0 and st["player_wallet"] == 0


def test_patch_rule_edit_and_errors(game, client):
    rid = client.post("/api/automation/", {"product_id": pid("Хлеб"), "min_qty": 10, "order_qty": 30},
                      format="json").json()["rule"]["id"]
    r = client.patch(f"/api/automation/{rid}/", {"min_qty": 15, "order_qty": 40}, format="json")
    assert r.status_code == 200
    assert r.json()["rule"] == {"id": rid, "min_qty": 15, "order_qty": 40, "enabled": True}
    lst = client.get("/api/automation/").json()["rules"][0]
    assert (lst["min_qty"], lst["order_qty"]) == (15, 40)
    # только включение не трогает числа
    assert client.patch(f"/api/automation/{rid}/", {"enabled": False}, format="json").json()["rule"] == \
        {"id": rid, "min_qty": 15, "order_qty": 40, "enabled": False}
    bad = client.patch(f"/api/automation/{rid}/", {"min_qty": 0}, format="json")
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_quantity"
    assert "Порог остатка" in bad.json()["error"]["message"]
    assert client.patch(f"/api/automation/{rid}/", {}, format="json").status_code == 400
    assert client.patch("/api/automation/9999/", {"min_qty": 5}, format="json").status_code == 400
    assert client.patch(f"/api/automation/{rid}/", {"min_qty": "abc"}, format="json").status_code == 400


def test_api_rule_for_all_stores(game, client):
    from game.models import Store
    force_stage("chain")
    add_capital(20_000)
    second = engine.open_store(allow_loan=True)["store"]
    engine.create_rule(head(), prod("Хлеб"), 5, 7)
    r = client.post("/api/automation/", {"product_id": pid("Хлеб"), "min_qty": 12, "order_qty": 40,
                                         "all_stores": True}, format="json")
    assert r.status_code == 201
    body = r.json()
    assert body["all_stores"] is True and [c["store_name"] for c in body["created"]] == [second.name]
    assert body["skipped"] == [head().name]
    assert client.get("/api/automation/").json()["used"] == 2
    again = client.post("/api/automation/", {"product_id": pid("Хлеб"), "min_qty": 1, "order_qty": 1,
                                             "all_stores": True}, format="json")
    assert again.status_code == 400 and again.json()["error"]["code"] == "duplicate_rule"
    # одна точка: ответ тоже содержит created
    one = client.post("/api/automation/", {"product_id": pid("Молоко"), "min_qty": 9, "order_qty": 9,
                                           "store_id": second.id}, format="json").json()
    assert one["created"][0]["store_name"] == second.name and one["all_stores"] is False
