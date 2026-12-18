from django.urls import path
from . import views

urlpatterns = [
    path("state/", views.state),
    path("sell/", views.sell),
    path("purchase/", views.purchase),
    path("withdraw/", views.withdraw),
    path("next-day/", views.next_day),
    path("simulate/", views.simulate),
    path("adaptation/", views.adaptation),
    path("adaptation/reset/", views.adaptation_reset),
    path("operations/", views.operations),
    path("report/", views.report),
    path("reset/", views.reset),
    path("automation/", views.automation),
    path("automation/<int:pk>/", views.automation_item),
    path("stores/open/", views.open_store),
    path("debts/repay/", views.repay),
]
