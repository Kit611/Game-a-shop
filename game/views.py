from functools import wraps

from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from . import engine
from .models import GameState, Operation, PlayerWallet, Product, Store
from .serializers import OperationSerializer, TradeIn, WithdrawIn


def handle_game_errors(fn):
    """Превращает ошибки игры в единый формат ответа с понятным текстом."""
    @wraps(fn)
    def wrapper(request, *args, **kwargs):
        try:
            return fn(request, *args, **kwargs)
        except engine.GameError as e:
            return Response({"ok": False, "error": {"code": e.code, "message": e.message}}, status=400)
    return wrapper


def _store(store_id):
    if store_id is None:
        return Store.objects.filter(is_active=True).order_by("id").first() or get_object_or_404(Store, pk=0)
    return get_object_or_404(Store, pk=store_id)


def _result(res):
    return Response({
        "ok": True,
        "operation": OperationSerializer(res.operation).data,
        "changes": res.changes,
    })


@api_view(["GET"])
def state(request):
    gs = GameState.objects.first()
    wallet = PlayerWallet.objects.first()
    stores = []
    for s in Store.objects.filter(is_active=True).order_by("id"):
        stores.append({
            "id": s.id, "name": s.name, "stage": s.stage, "cash": s.cash,
            "stock": [
                {"product_id": i.product_id, "product": i.product.name, "qty": i.qty,
                 "sell_price": i.sell_price, "buy_price": i.product.buy_price}
                for i in s.stock.select_related("product").order_by("product_id")
            ],
        })
    return Response({
        "day": gs.day if gs else None,
        "stage": gs.stage if gs else None,
        "player_wallet": wallet.balance if wallet else 0,
        "stores": stores,
        "report": engine.report(),
    })


@api_view(["POST"])
@handle_game_errors
def sell(request):
    d = TradeIn(data=request.data)
    d.is_valid(raise_exception=True)
    v = d.validated_data
    product = get_object_or_404(Product, pk=v["product_id"])
    return _result(engine.sell(_store(v.get("store_id")), product, v["qty"]))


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
    # итог по текущему фильтру, чтобы игрок мог сверить таблицу вручную
    response.data["filtered_cash_delta"] = qs.aggregate(s=Sum("cash_delta"))["s"] or 0
    return response


@api_view(["GET"])
def report(request):
    p = request.query_params
    store = get_object_or_404(Store, pk=p["store"]) if p.get("store") else None
    return Response({
        "report": engine.report(store, p.get("day_from"), p.get("day_to")),
        "reconciliation": engine.reconcile(),
    })


@api_view(["POST"])
@handle_game_errors
def reset(request):
    engine.reset_game()
    return Response({"ok": True, "message": "Игра сброшена к началу."})