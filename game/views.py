from functools import wraps

from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError

from . import engine, rules
from .models import (
    AutomationEvent, AutomationRule, Debt, GameState, Operation, PlayerWallet, Product, Stage, Store,
)
from .serializers import (
    OpenStoreIn, OperationSerializer, RepayIn, RuleIn, RuleUpdateIn, SimulateIn, TradeIn,
    WithdrawIn,
)


def handle_game_errors(fn):
    """Превращает ошибки игры в единый формат ответа с понятным текстом."""
    @wraps(fn)
    def wrapper(request, *args, **kwargs):
        try:
            return fn(request, *args, **kwargs)
        except engine.GameError as e:
            return Response(
                {"ok": False, "error": {"code": e.code, "message": e.message, "details": e.details}},
                status=e.status)
    return wrapper


def _store(store_id):
    if store_id is None:
        return engine.head_store()
    return get_object_or_404(Store, pk=store_id, is_active=True)


def _result(res):
    return Response({
        "ok": True,
        "operation": OperationSerializer(res.operation).data,
        "changes": res.changes,
    })


def _with_stage_check(response):
    """После ручных действий проверяем условия перехода на следующий этап."""
    unlocked = engine.check_stage()
    if unlocked:
        response.data["unlocked"] = unlocked
    return response


def _rule_dict(rule, stock_by_key):
    qty = stock_by_key.get((rule.store_id, rule.product_id))
    return {
        "id": rule.id, "store": rule.store_id, "store_name": rule.store.name,
        "product": rule.product_id, "product_name": rule.product.name,
        "min_qty": rule.min_qty, "order_qty": rule.order_qty, "enabled": rule.enabled,
        "stock_now": qty,
    }


def _event_dict(e):
    return {
        "id": e.id, "game_day": e.game_day, "status": e.status, "status_label": e.get_status_display(),
        "store_name": e.store.name if e.store else None,
        "product_name": e.product.name if e.product else None,
        "stock_before": e.stock_before, "ordered_qty": e.ordered_qty,
        "operation": e.operation_id, "reason": e.reason,
    }


@api_view(["GET"])
def state(request):
    gs = GameState.objects.first()
    if gs is None:
        return Response({"day": None, "stage": None})
    wallet = PlayerWallet.objects.first()
    stores = []
    for s in Store.objects.filter(is_active=True).order_by("id"):
        stores.append({
            "id": s.id, "name": s.name, "stage": s.stage, "cash": s.cash, "opened_day": s.opened_day,
            "report": engine.report(s),
            "stock": [
                {"product_id": i.product_id, "product": i.product.name, "qty": i.qty,
                 "sell_price": i.sell_price, "buy_price": i.product.buy_price}
                for i in s.stock.select_related("product").order_by("product_id")
            ],
        })
    debts = [{"id": d.id, "store_name": d.debtor_store.name, "creditor_name": d.creditor.name,
              "amount": d.amount, "repaid": d.repaid, "left": d.left, "created_day": d.created_day}
             for d in Debt.objects.select_related("creditor", "debtor_store").order_by("id")]
    return Response({
        "day": gs.day,
        "stage": gs.stage,
        "stage_name": rules.STAGE_NAMES[gs.stage],
        "player_wallet": wallet.balance if wallet else 0,
        "debt_total": sum(d["left"] for d in debts),
        "debts": debts,
        "stores": stores,
        "report": engine.report(),          # по всей сети
        "progress": engine.stage_progress(),
        "automation": {"limit": rules.RULE_LIMITS[gs.stage], "used": AutomationRule.objects.count()},
        "network": {
            "can_open": gs.stage == Stage.CHAIN and len(stores) < rules.MAX_STORES,
            "cost": rules.NEW_STORE_COST, "max_stores": rules.MAX_STORES, "count": len(stores),
        },
    })


@api_view(["POST"])
@handle_game_errors
def sell(request):
    d = TradeIn(data=request.data)
    d.is_valid(raise_exception=True)
    v = d.validated_data
    product = get_object_or_404(Product, pk=v["product_id"])
    return _with_stage_check(_result(engine.sell(_store(v.get("store_id")), product, v["qty"])))


@api_view(["POST"])
@handle_game_errors
def purchase(request):
    d = TradeIn(data=request.data)
    d.is_valid(raise_exception=True)
    v = d.validated_data
    product = get_object_or_404(Product, pk=v["product_id"])
    return _result(engine.receive_delivery(_store(v.get("store_id")), product, v["qty"]))


@api_view(["POST"])
@handle_game_errors
def withdraw(request):
    d = WithdrawIn(data=request.data)
    d.is_valid(raise_exception=True)
    v = d.validated_data
    return _result(engine.withdraw(_store(v.get("store_id")), v["amount"]))


@api_view(["POST"])
@handle_game_errors
def next_day(request):
    return Response({"ok": True, "summary": engine.next_day()})


@api_view(["POST"])
@handle_game_errors
def simulate(request):
    d = SimulateIn(data=request.data)
    d.is_valid(raise_exception=True)
    return Response({"ok": True, "summary": engine.simulate_days(d.validated_data["days"])})


@api_view(["GET"])
@handle_game_errors
def adaptation(request):
    def num(name):
        v = request.query_params.get(name)
        return int(v) if v and v.isdigit() else None
    limit = min(num("limit") or 40, 200)
    return Response({"ok": True, **engine.adaptation_overview(
        store_id=num("store_id"), product_id=num("product_id"), limit=limit)})


@api_view(["POST"])
@handle_game_errors
def adaptation_reset(request):
    return Response({"ok": True, "result": engine.reset_adaptation()})


class OperationPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 200


ALLOWED_ORDERING = {"id", "-id", "game_day", "-game_day", "cash_delta", "-cash_delta"}


@api_view(["GET"])
def operations(request):
    p = request.query_params
    qs = Operation.objects.select_related("store", "product")
    if p.get("type"):
        qs = qs.filter(type=p["type"])
    if p.get("store"):
        qs = qs.filter(store_id=p["store"])
    if p.get("product"):
        qs = qs.filter(product_id=p["product"])
    if p.get("day_from"):
        qs = qs.filter(game_day__gte=p["day_from"])
    if p.get("day_to"):
        qs = qs.filter(game_day__lte=p["day_to"])
    if p.get("q"):
        qs = qs.filter(Q(note__icontains=p["q"]) | Q(product__name__icontains=p["q"]))
    ordering = p.get("ordering", "-id")
    qs = qs.order_by(ordering if ordering in ALLOWED_ORDERING else "-id")

    paginator = OperationPagination()
    page = paginator.paginate_queryset(qs, request)
    response = paginator.get_paginated_response(OperationSerializer(page, many=True).data)
    response.data["filtered_cash_delta"] = qs.aggregate(s=Sum("cash_delta"))["s"] or 0
    return response


@api_view(["GET"])
def report(request):
    p = request.query_params

    def parse_day(name):
        raw = p.get(name)
        if raw in (None, ""):
            return None
        try:
            day = int(raw)
        except (TypeError, ValueError):
            raise ValidationError({name: "Укажите номер игрового дня целым числом."})
        if day < 1:
            raise ValidationError({name: "Номер игрового дня должен быть не меньше 1."})
        return day

    day_from = parse_day("day_from")
    day_to = parse_day("day_to")
    if day_from is not None and day_to is not None and day_from > day_to:
        raise ValidationError({"day_to": "Конечный день не может быть меньше начального."})
    game_state = GameState.objects.first()
    if game_state and day_from is not None and day_from > game_state.day:
        raise ValidationError({"day_from": f"Игра ещё не дошла до дня {day_from}. Текущий день: {game_state.day}."})
    if game_state and day_to is not None and day_to > game_state.day:
        raise ValidationError({"day_to": f"Игра ещё не дошла до дня {day_to}. Текущий день: {game_state.day}."})

    store = get_object_or_404(Store, pk=p["store"], is_active=True) if p.get("store") else None
    return Response({
        "report": engine.report(store, day_from, day_to),
        "reconciliation": engine.reconcile(),
    })


@api_view(["POST"])
@handle_game_errors
def reset(request):
    engine.reset_game()
    return Response({"ok": True, "message": "Игра сброшена к началу."})


# ---------- Автоматизация ----------

@api_view(["GET", "POST"])
@handle_game_errors
def automation(request):
    if request.method == "POST":
        d = RuleIn(data=request.data)
        d.is_valid(raise_exception=True)
        v = d.validated_data
        product = get_object_or_404(Product, pk=v["product_id"])
        if v.get("all_stores"):
            res = engine.create_rules_all_stores(product, v["min_qty"], v["order_qty"])
            return Response({
                "ok": True, "all_stores": True,
                "created": [{"id": r.id, "store_name": r.store.name} for r in res["created"]],
                "skipped": [s.name for s in res["skipped"]],
            }, status=201)
        rule = engine.create_rule(_store(v.get("store_id")), product, v["min_qty"], v["order_qty"])
        return Response({"ok": True, "all_stores": False, "rule": {"id": rule.id},
                         "created": [{"id": rule.id, "store_name": rule.store.name}], "skipped": []},
                        status=201)

    p = request.query_params
    from .models import StockItem
    stock_by_key = {(i.store_id, i.product_id): i.qty for i in StockItem.objects.all()}
    rules_qs = AutomationRule.objects.select_related("store", "product").order_by("id")
    events_qs = AutomationEvent.objects.select_related("store", "product")
    if p.get("store"):
        rules_qs = rules_qs.filter(store_id=p["store"])
        events_qs = events_qs.filter(store_id=p["store"])
    gs = GameState.objects.first()
    return Response({
        "limit": rules.RULE_LIMITS[gs.stage] if gs else 0,
        "used": AutomationRule.objects.count(),
        "rules": [_rule_dict(r, stock_by_key) for r in rules_qs],
        "events": [_event_dict(e) for e in events_qs[:50]],
    })


@api_view(["PATCH", "DELETE"])
@handle_game_errors
def automation_item(request, pk):
    if request.method == "DELETE":
        engine.delete_rule(pk)
        return Response({"ok": True})
    d = RuleUpdateIn(data=request.data)
    d.is_valid(raise_exception=True)
    rule = engine.update_rule(pk, **d.validated_data)
    return Response({"ok": True, "rule": {
        "id": rule.id, "min_qty": rule.min_qty, "order_qty": rule.order_qty, "enabled": rule.enabled}})


# ---------- Сеть и долги ----------

@api_view(["POST"])
@handle_game_errors
def open_store(request):
    d = OpenStoreIn(data=request.data)
    d.is_valid(raise_exception=True)
    v = d.validated_data
    res = engine.open_store(name=(v.get("name") or None), allow_loan=v.get("allow_loan", False))
    return Response({
        "ok": True,
        "store": {"id": res["store"].id, "name": res["store"].name},
        "loan": res["loan"], "from_wallet": res["from_wallet"], "changes": res["changes"],
    })


@api_view(["POST"])
@handle_game_errors
def repay(request):
    d = RepayIn(data=request.data)
    d.is_valid(raise_exception=True)
    return _result(engine.repay_debt(d.validated_data["amount"]))
