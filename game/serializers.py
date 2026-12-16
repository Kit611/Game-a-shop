from rest_framework import serializers
from .models import Operation


class TradeIn(serializers.Serializer):
    store_id = serializers.IntegerField(required=False)
    product_id = serializers.IntegerField()
    qty = serializers.IntegerField()


class WithdrawIn(serializers.Serializer):
    store_id = serializers.IntegerField(required=False)
    amount = serializers.IntegerField()


class OperationSerializer(serializers.ModelSerializer):
    store_name = serializers.CharField(source="store.name", read_only=True)
    type_label = serializers.CharField(source="get_type_display", read_only=True)
    product_name = serializers.SerializerMethodField()

    class Meta:
        model = Operation
        fields = ["id", "game_day", "type", "type_label", "store", "store_name",
                  "product", "product_name", "qty", "unit_price", "unit_cost",
                  "cash_delta", "cash_after", "stock_after", "note", "created_at"]

    def get_product_name(self, obj):
        return obj.product.name if obj.product else None