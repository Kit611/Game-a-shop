"""Все числа игры в одном месте. Меняйте баланс здесь, а не в коде."""

# --- Старт ---
START_CASH = 10_000          # деньги ларька в начале игры, ₽
START_STORE_NAME = "Ларёк №1"
START_STOCK_QTY = 20         # стартовая закупка каждого товара (проводится как обычная поставка)

# --- Спрос ---
NOISE_MIN, NOISE_MAX = 0.7, 1.3   # случайный множитель спроса за день

# --- Товары ---
# buy — закупочная цена, sell — розничная, demand — покупателей в день (до адаптации),
# stage — с какого этапа товар доступен
PRODUCTS = [
    # Ларёк
    {"name": "Хлеб",            "buy": 25,  "sell": 40,  "demand": 14, "stage": "kiosk"},
    {"name": "Молоко",          "buy": 55,  "sell": 80,  "demand": 10, "stage": "kiosk"},
    {"name": "Вода 0,5 л",      "buy": 15,  "sell": 30,  "demand": 16, "stage": "kiosk"},
    {"name": "Чипсы",           "buy": 60,  "sell": 95,  "demand": 6,  "stage": "kiosk"},
    # Магазин
    {"name": "Яйца (10 шт.)",   "buy": 70,  "sell": 105, "demand": 8,  "stage": "shop"},
    {"name": "Сок 1 л",         "buy": 50,  "sell": 80,  "demand": 7,  "stage": "shop"},
    {"name": "Сыр 200 г",       "buy": 180, "sell": 260, "demand": 4,  "stage": "shop"},
    # Сеть
    {"name": "Кофе молотый",    "buy": 200, "sell": 300, "demand": 3,  "stage": "chain"},
    {"name": "Мороженое",       "buy": 45,  "sell": 75,  "demand": 6,  "stage": "chain"},
    {"name": "Курица охл. 1 кг", "buy": 190, "sell": 270, "demand": 4, "stage": "chain"},
]

# --- Условия перехода между этапами ---
# sales — число операций продажи в журнале, revenue/profit — накопленные показатели
STAGE_RULES = {
    "shop":  {"revenue": 50_000, "sales": 100},
    "chain": {"profit": 150_000, "sales": 1_000},
}

# --- Адаптация (блок 8) ---
ADAPT_WINDOW_DAYS = 7
ADAPT_WEIGHT_NEW = 0.2        # вес новых данных при сглаживании
ADAPT_COEF_MIN, ADAPT_COEF_MAX = 0.5, 2.0