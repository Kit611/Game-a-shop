"use strict";

(() => {
  // ---------- Утилиты ----------
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

  const nf = new Intl.NumberFormat("ru-RU");
  const money = (n) => `${nf.format(n)} ₽`;
  const signed = (n) => (n > 0 ? "+" : n < 0 ? "−" : "") + nf.format(Math.abs(n));
  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const debounce = (fn, ms) => {
    let t;
    return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
  };

  // ---------- Константы интерфейса ----------
  const STAGES = { kiosk: "Ларёк", shop: "Магазин", chain: "Сеть" };
  const STAGE_ORDER = ["kiosk", "shop", "chain"];
  const PAGE_SIZE = 25;
  const SHELF_FULL = 30; // при таком остатке полка выглядит полной
  const SHELF_LOW = 8;   // ниже этого остатка полка жёлтая

  // Временно: пороги дублируют game/rules.py. Позже отдадим их из API (блок 6).
  const NEXT_STAGE = {
    kiosk: {
      name: "Магазин",
      goals: [
        { key: "revenue", label: "Выручка", target: 50000, money: true },
        { key: "sales", label: "Продаж", target: 100 },
      ],
      unlock: "больше товаров, автоматизация, аналитика",
    },
    shop: {
      name: "Сеть",
      goals: [
        { key: "profit", label: "Прибыль", target: 150000, money: true },
        { key: "sales", label: "Продаж", target: 1000 },
      ],
      unlock: "новые точки со своей кассой и складом, ещё товары",
    },
  };

  const FIELD_NAMES = { qty: "Количество", product_id: "Товар", amount: "Сумма" };

  // ---------- Состояние ----------
  let S = null;          // ответ /api/state/
  let salesCount = 0;    // число операций продажи (для прогресса этапа)
  let storeId = null;    // выбранная точка
  let page = 1;
  let busy = false;

  // ---------- Запросы ----------
  async function api(url, options = {}) {
    const opts = { headers: { "Content-Type": "application/json" }, ...options };
    if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
    let res;
    try {
      res = await fetch(url, opts);
    } catch {
      throw new Error("Нет связи с сервером. Запущен ли runserver?");
    }
    let data = null;
    try { data = await res.json(); } catch { /* не JSON */ }
    if (!res.ok) throw new Error(errorText(data, res.status));
    return data;
  }

  function errorText(data, status) {
    if (data?.error?.message) return data.error.message;
    if (data && typeof data === "object") {
      const parts = Object.entries(data).map(
        ([k, v]) => `${FIELD_NAMES[k] || k}: ${[].concat(v).join(" ")}`);
      if (parts.length) return parts.join("; ");
    }
    return `Ошибка сервера (${status}).`;
  }

  // ---------- Уведомления ----------
  function toast(title, lines = [], isError = false, ttl = 6500) {
    const box = $("#toasts");
    while (box.children.length >= 4) box.firstChild.remove();
    const el = document.createElement("div");
    el.className = "toast" + (isError ? " toast--error" : "");
    el.innerHTML =
      `<div class="toast__title">${esc(title)}</div>` +
      lines.map((l) => `<div class="toast__line">${esc(l)}</div>`).join("");
    el.addEventListener("click", () => el.remove());
    box.append(el);
    if (ttl) setTimeout(() => el.remove(), ttl);
    return el;
  }
  const fail = (e) => toast("Не получилось", [e.message], true);

  function changeLines(ch = {}) {
    const lines = [];
    if (ch.cash) lines.push(`Касса: ${money(ch.cash.before)} → ${money(ch.cash.after)}`);
    if (ch.stock) lines.push(`Остаток: ${ch.stock.before} → ${ch.stock.after} шт.`);
    if (ch.wallet) lines.push(`Деньги игрока: ${money(ch.wallet.before)} → ${money(ch.wallet.after)}`);
    return lines;
  }

  // ---------- Сцена ----------
  function animate(cls, ms) {
    const scene = $("#scene");
    scene.classList.add(cls);
    setTimeout(() => scene.classList.remove(cls), ms);
  }

  function renderShelves(stock) {
    $$(".shelf").forEach((g, i) => {
      const item = stock[i];
      const qty = item ? item.qty : 0;
      g.style.setProperty("--level", Math.min(1, qty / SHELF_FULL).toFixed(2));
      g.dataset.state = qty === 0 ? "out" : qty < SHELF_LOW ? "low" : "ok";
      g.style.display = item ? "" : "none";
    });
  }

  // ---------- Отрисовка состояния ----------
  const currentStore = () =>
    S?.stores.find((s) => String(s.id) === String(storeId)) || S?.stores[0];

  function setKpi(id, value, redIfNegative = false) {
    const el = $("#" + id);
    const text = money(value);
    if (el.textContent !== text) {
      el.textContent = text;
      el.classList.remove("is-bump");
      void el.offsetWidth; // перезапуск анимации
      el.classList.add("is-bump");
    }
    el.classList.toggle("is-negative", redIfNegative && value < 0);
  }

  function fillStoreSelect() {
    const sel = $("#store-select");
    sel.innerHTML = S.stores.map((s) => `<option value="${s.id}">${esc(s.name)}</option>`).join("");
    if (storeId && [...sel.options].some((o) => o.value === String(storeId))) sel.value = storeId;
    storeId = sel.value || null;
  }

  function fillProductSelects(stock) {
    $$("#form-purchase [name=product_id], #form-sell [name=product_id], #form-rule [name=product_id]")
      .forEach((sel) => {
        const prev = sel.value;
        sel.innerHTML = stock.map((i) => `<option value="${i.product_id}">${esc(i.product)}</option>`).join("");
        if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
      });
    const f = $("#filters [name=product]");
    const prev = f.value;
    f.innerHTML = '<option value="">Все товары</option>' +
      stock.map((i) => `<option value="${i.product_id}">${esc(i.product)}</option>`).join("");
    f.value = prev;
  }

  function renderProductsTable(stock) {
    $("#products-body").innerHTML = stock.length
      ? stock.map((i) => {
          const markup = i.buy_price ? Math.round(((i.sell_price - i.buy_price) / i.buy_price) * 100) : 0;
          const cls = i.qty === 0 ? "neg" : "";
          return `<tr>
            <td>${esc(i.product)}</td>
            <td class="num ${cls}">${nf.format(i.qty)}</td>
            <td class="num">${money(i.buy_price)}</td>
            <td class="num">${money(i.sell_price)}</td>
            <td class="num">${markup}%</td></tr>`;
        }).join("")
      : '<tr><td colspan="5" class="muted">Нет данных.</td></tr>';
  }

  function updateHints() {
    const store = currentStore();
    if (!store) return;
    const find = (id) => store.stock.find((i) => String(i.product_id) === String(id));

    const fp = $("#form-purchase");
    const ip = find(fp.elements.product_id.value);
    const qp = Number(fp.elements.qty.value);
    const hp = $('[data-hint="purchase"]');
    if (ip && qp > 0) {
      const cost = qp * ip.buy_price;
      hp.textContent = `Стоимость: ${money(cost)} (${qp} × ${ip.buy_price} ₽). В кассе: ${money(store.cash)}` +
        (cost > store.cash ? ` — не хватает ${money(cost - store.cash)}` : "");
      hp.style.color = cost > store.cash ? "var(--out)" : "";
    } else {
      hp.textContent = ip ? `Цена закупки: ${money(ip.buy_price)} за шт.` : "Стоимость: —";
      hp.style.color = "";
    }

    const fs = $("#form-sell");
    const is = find(fs.elements.product_id.value);
    const qs = Number(fs.elements.qty.value);
    const hs = $('[data-hint="sell"]');
    if (is && qs > 0) {
      hs.textContent = `Выручка: ${money(qs * is.sell_price)} (${qs} × ${is.sell_price} ₽). На складе: ${is.qty} шт.` +
        (qs > is.qty ? " — столько нет в наличии" : "");
      hs.style.color = qs > is.qty ? "var(--out)" : "";
    } else {
      hs.textContent = is ? `Цена: ${money(is.sell_price)}. На складе: ${is.qty} шт.` : "Выручка: —";
      hs.style.color = "";
    }
  }

  function renderStage() {
    const idx = STAGE_ORDER.indexOf(S.stage);
    $$("#steps .steps__item").forEach((li, i) => {
      li.classList.toggle("steps__item--done", i < idx);
      li.classList.toggle("steps__item--current", i === idx);
    });

    const next = NEXT_STAGE[S.stage];
    const goalEl = $(".stage-card__goal");
    const bars = $$(".stage-card .progress");
    if (!next) {
      goalEl.textContent = "Вы достигли максимального этапа — торговой сети 🎉";
      bars.forEach((b) => (b.hidden = true));
      $("#unlock-list").textContent = "всё открыто";
      return;
    }
    goalEl.innerHTML = `До этапа «<b id="next-stage-name">${esc(next.name)}</b>»:`;
    const current = { revenue: S.report.revenue, profit: S.report.profit, sales: salesCount };
    next.goals.forEach((g, i) => {
      const bar = bars[i];
      bar.hidden = false;
      const cur = current[g.key] ?? 0;
      const fmt = (n) => (g.money ? money(n) : nf.format(n));
      const labels = $$(".progress__label span", bar);
      labels[0].textContent = g.label;
      labels[1].textContent = `${fmt(Math.min(cur, g.target))} / ${fmt(g.target)}`;
      $(".progress__fill", bar).style.setProperty("--p", Math.min(100, (cur / g.target) * 100).toFixed(1) + "%");
    });
    $("#unlock-list").textContent = next.unlock;
  }

  function renderState() {
    $("#day").textContent = S.day;
    const badge = $("#stage-badge");
    badge.textContent = STAGES[S.stage] || S.stage;
    badge.dataset.stage = S.stage;
    $("#scene").dataset.stage = S.stage;

    fillStoreSelect();
    const store = currentStore();
    const stock = store ? store.stock : [];

    setKpi("kpi-cash", store ? store.cash : 0);
    setKpi("kpi-wallet", S.player_wallet);
    setKpi("kpi-revenue", S.report.revenue);
    setKpi("kpi-purchases", S.report.purchases);
    setKpi("kpi-profit", S.report.profit, true);
    setKpi("kpi-withdrawn", S.report.withdrawn);

    renderShelves(stock);
    fillProductSelects(stock);
    renderProductsTable(stock);
    updateHints();
  }

  // ---------- Таблица операций ----------
  function opsQuery() {
    const p = new URLSearchParams(new FormData($("#filters")));
    [...p].forEach(([k, v]) => { if (!v) p.delete(k); });
    p.set("page", page);
    p.set("page_size", PAGE_SIZE);
    return p;
  }

  const opRow = (o) => `<tr>
    <td data-label="№">${o.id}</td>
    <td data-label="День">${o.game_day}</td>
    <td data-label="Тип"><span class="tag tag--${esc(o.type)}">${esc(o.type_label)}</span></td>
    <td data-label="Точка">${esc(o.store_name)}</td>
    <td data-label="Товар">${esc(o.product_name ?? "—")}</td>
    <td class="num" data-label="Кол-во">${o.qty ? signed(o.qty) : "—"}</td>
    <td class="num" data-label="Цена">${o.unit_price ? money(o.unit_price) : "—"}</td>
    <td class="num ${o.cash_delta >= 0 ? "pos" : "neg"}" data-label="Δ деньги">${signed(o.cash_delta)} ₽</td>
    <td class="num" data-label="Касса после">${money(o.cash_after)}</td>
    <td class="num" data-label="Остаток после">${o.stock_after ?? "—"}</td>
    <td data-label="Заметка">${esc(o.note)}</td></tr>`;

  async function loadOps() {
    let data;
    try {
      data = await api(`/api/operations/?${opsQuery()}`);
    } catch (e) {
      if (page > 1) { page = 1; return loadOps(); } // страница пропала после фильтрации
      throw e;
    }
    $("#ops-body").innerHTML = data.results.length
      ? data.results.map(opRow).join("")
      : '<tr><td colspan="11" class="muted">Операций по фильтру нет.</td></tr>';

    const pages = Math.max(1, Math.ceil(data.count / PAGE_SIZE));
    $("#pg-info").textContent = `Страница ${page} из ${pages} · операций: ${nf.format(data.count)}`;
    $("#pg-prev").disabled = page <= 1;
    $("#pg-next").disabled = page >= pages;

    const sum = data.filtered_cash_delta;
    const sumEl = $("#filtered-sum");
    sumEl.textContent = `${signed(sum)} ₽`;
    sumEl.className = sum >= 0 ? "pos" : "neg";
  }

  async function loadRecon() {
    const { reconciliation: r } = await api("/api/report/");
    const status = $("#recon-status");
    status.textContent = r.ok ? "сходится ✓" : "есть расхождение ✗";
    status.className = "recon__status " + (r.ok ? "is-ok" : "is-fail");
    $("#recon-list").innerHTML = r.checks.map((c) =>
      `<li><span>${esc(c.name)}</span>` +
      `<span class="${c.ok ? "pos" : "neg"}">${nf.format(c.actual)} / ${nf.format(c.expected)} ${c.ok ? "✓" : "✗"}</span></li>`
    ).join("");
  }

  async function loadSalesCount() {
    const d = await api("/api/operations/?type=sale&page_size=1");
    salesCount = d.count;
  }

  async function refresh() {
    S = await api("/api/state/");
    if (S.day == null) {
      toast("Игра не создана", ["Выполните: python manage.py seed_game"], true, 0);
      return;
    }
    await loadSalesCount();
    renderState();
    renderStage();
    await Promise.all([loadOps(), loadRecon()]);
  }

  // ---------- Действия ----------
  async function run(fn) {
    if (busy) return;
    busy = true;
    try { await fn(); } catch (e) { fail(e); } finally { busy = false; }
  }

  const withStore = (body) => (storeId ? { ...body, store_id: Number(storeId) } : body);

  function tradeHandler(url, title, anim, ms) {
    return (e) => {
      e.preventDefault();
      const f = e.target;
      run(async () => {
        const product_id = Number(f.elements.product_id.value);
        const qty = Number(f.elements.qty.value);
        if (!product_id) throw new Error("Выберите товар.");
        if (!Number.isInteger(qty) || qty < 1) throw new Error("Введите количество: целое число больше нуля.");
        const res = await api(url, { method: "POST", body: withStore({ product_id, qty }) });
        toast(`${title}: ${res.operation.product_name}`,
          [`${Math.abs(res.operation.qty)} шт.`, ...changeLines(res.changes)]);
        animate(anim, ms);
        f.elements.qty.value = "";
        await refresh();
      });
    };
  }

  $("#form-purchase").addEventListener("submit", tradeHandler("/api/purchase/", "Поставка принята", "is-delivery", 2600));
  $("#form-sell").addEventListener("submit", tradeHandler("/api/sell/", "Продано", "is-busy", 2200));

  $("#form-withdraw").addEventListener("submit", (e) => {
    e.preventDefault();
    const f = e.target;
    run(async () => {
      const amount = Number(f.elements.amount.value);
      if (!Number.isInteger(amount) || amount < 1) throw new Error("Введите сумму: целое число больше нуля.");
      const res = await api("/api/withdraw/", { method: "POST", body: withStore({ amount }) });
      toast("Деньги забраны", changeLines(res.changes));
      f.elements.amount.value = "";
      await refresh();
    });
  });

  $("#btn-next-day").addEventListener("click", () =>
    run(async () => {
      const { summary: s } = await api("/api/next-day/", { method: "POST" });
      toast(`День ${s.day} завершён`, [
        `Выручка: ${money(s.revenue)}`,
        `Продано: ${s.sold_items} шт., упущено спроса: ${s.lost_items} шт.`,
      ]);
      animate("is-busy", 3500);
      await refresh();
    }));

  // Временно: цикл на клиенте. В блоке 11 заменим одним запросом на сервере.
  $("#btn-simulate").addEventListener("click", () =>
    run(async () => {
      const n = Number($("#sim-days").value);
      let revenue = 0, sold = 0, lost = 0;
      const progress = toast("Симуляция", [`0 / ${n} дней`], false, 0);
      try {
        for (let i = 1; i <= n; i++) {
          const { summary: s } = await api("/api/next-day/", { method: "POST" });
          revenue += s.revenue; sold += s.sold_items; lost += s.lost_items;
          if (i % 5 === 0 || i === n) $(".toast__line", progress).textContent = `${i} / ${n} дней`;
        }
      } finally {
        progress.remove();
        await refresh();
      }
      toast(`Симуляция: ${n} дн.`, [
        `Выручка: ${money(revenue)}`,
        `Продано: ${nf.format(sold)} шт., упущено спроса: ${nf.format(lost)} шт.`,
      ]);
    }));

  $("#btn-reset").addEventListener("click", () => {
    if (!confirm("Сбросить игру? Все операции, остатки и прогресс будут удалены.")) return;
    run(async () => {
      await api("/api/reset/", { method: "POST" });
      page = 1;
      $("#filters").reset();
      toast("Игра сброшена", ["Начинаем заново: ларёк, стартовая закупка."]);
      await refresh();
    });
  });

  // Заглушки для блоков, которые ещё не написаны
  $("#form-rule").addEventListener("submit", (e) => {
    e.preventDefault();
    toast("Скоро", ["Правила автоматизации появятся в блоке 7."]);
  });
  $("#btn-adapt-reset").addEventListener("click", () =>
    toast("Скоро", ["Адаптация и её сброс появятся в блоке 8."]));

  // ---------- Интерфейс: выбор точки, подсказки, фильтры, страницы ----------
  $("#store-select").addEventListener("change", (e) => {
    storeId = e.target.value;
    page = 1;
    run(refresh);
  });

  ["#form-purchase", "#form-sell"].forEach((id) => {
    $(id).addEventListener("input", updateHints);
    $(id).addEventListener("change", updateHints);
  });

  const reloadOps = () => { page = 1; loadOps().catch(fail); };
  $("#filters").addEventListener("input", debounce(reloadOps, 300));
  $("#filters").addEventListener("reset", () => setTimeout(reloadOps, 0));
  $("#pg-prev").addEventListener("click", () => { page = Math.max(1, page - 1); loadOps().catch(fail); });
  $("#pg-next").addEventListener("click", () => { page += 1; loadOps().catch(fail); });

  // ---------- Старт ----------
  refresh().catch(fail);
})();
