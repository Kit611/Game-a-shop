from django.contrib import admin
from . import models

for m in (models.GameState, models.Store, models.Product, models.StockItem, models.AutomationRule,
          models.AutomationEvent, models.Operation, models.PlayerWallet, models.Debt,
          models.DailyStat, models.AdaptationParam, models.AdaptationLog):
    admin.site.register(m)
