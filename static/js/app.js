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
  const SVG_NS = "http://www.w3.org/2000/svg";

  const FIELD_NAMES = {
    qty: "Количество", product_id: "Товар", amount: "Сумма",
    min_qty: "Порог остатка", order_qty: "Размер заказа",
  };

  // ---------- Состояние ----------
  let S = null;          // ответ /api/state/
  let A = null;          // ответ /api/automation/
  let storeId = null;    // выбранная точка
  let page = 1;
  let busy = false;
  let editingRule = null; // id правила, которое сейчас редактируется
  let focusEdit = false;

  // ---------- Запросы ----------
  class ApiError extends Error {
    constructor(message, code, details, status) {
      super(message);
      this.code = code;
      this.details = details || {};
      this.status = status;
    }
  }

  async function api(url, options = {}) {
    const opts = { headers: { "Content-Type": "application/json" }, ...options };
    if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
    let res;
    try {
      res = await fetch(url, opts);
    } catch {
      throw new ApiError("Нет связи с сервером. Запущен ли runserver?", "network");
    }
    let data = null;
    try { data = await res.json(); } catch { /* не JSON */ }
    if (!res.ok) {
      throw new ApiError(errorText(data, res.status), data?.error?.code, data?.error?.details, res.status);
    }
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
  function toast(title, lines = [], isError = false, ttl = 6500, kind = "") {
    const box = $("#toasts");
    while (box.children.length >= 4) box.firstChild.remove();
    const el = document.createElement("div");
    el.className = "toast" + (isError ? " toast--error" : "") + (kind ? ` toast--${kind}` : "");
    el.innerHTML =
      `<div class="toast__title">${esc(title)}</div>` +
      lines.map((l) => `<div class="toast__line">${esc(l)}</div>`).join("");
    el.addEventListener("click", () => el.remove());
    box.append(el);
    if (ttl) setTimeout(() => el.remove(), ttl);
    return el;
  }
  const fail = (e) => toast("Не получилось", [e.message], true, 9000);

  function changeLines(ch = {}) {
    const lines = [];
    if (ch.cash) lines.push(`Касса: ${money(ch.cash.before)} → ${money(ch.cash.after)}`);
    if (ch.stock) lines.push(`Остаток: ${ch.stock.before} → ${ch.stock.after} шт.`);
    if (ch.wallet) lines.push(`Деньги игрока: ${money(ch.wallet.before)} → ${money(ch.wallet.after)}`);
    if (ch.debt) lines.push(`Долг: ${money(ch.debt.before)} → ${money(ch.debt.after)}`);
    return lines;
  }

  function announceUnlocks(list = []) {
    list.forEach((u) => {
      toast(`Новый этап: «${u.name}»!`, [
        `Открыто: ${u.unlock}`,
        ...(u.new_products?.length ? [`Новые товары: ${u.new_products.join(", ")}`] : []),
      ], false, 15000, "stage");
    });
  }

  // ---------- Сцена ----------
  function animate(cls, ms) {
    const scene = $("#scene");
    scene.classList.add(cls);
    setTimeout(() => scene.classList.remove(cls), ms);
  }

  function svgEl(name, attrs = {}) {
    const el = document.createElementNS(SVG_NS, name);
    Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, v));
    return el;
  }

  // По одной полке на товар; уровень заливки и цвет зависят от остатка
  function renderShelves(stock) {
    const g = $("#shelves");
    const n = stock.length;
    const X0 = 255, WIDTH = 130, Y = 122, H = 32;
    const gap = n > 6 ? 3 : 6;
    const w = n ? (WIDTH - gap * (n - 1)) / n : 0;

    if (g.children.length !== n) {
      g.replaceChildren();
      stock.forEach((_, i) => {
        const x = (X0 + i * (w + gap)).toFixed(1);
        const shelf = svgEl("g", { class: "shelf" });
        shelf.append(
          svgEl("title"),
          svgEl("rect", { x, y: Y, width: w.toFixed(1), height: H, class: "sc-slot" }),
          svgEl("rect", { x, y: Y, width: w.toFixed(1), height: H, class: "sc-fill" }),
          svgEl("text", { class: "sc-qty", x: (Number(x) + w / 2).toFixed(1), y: Y + H - 4 }),
        );
        g.append(shelf);
      });
    }
    stock.forEach((item, i) => {
      const shelf = g.children[i];
      shelf.style.setProperty("--level", Math.min(1, item.qty / SHELF_FULL).toFixed(2));
      shelf.dataset.state = item.qty === 0 ? "out" : item.qty < SHELF_LOW ? "low" : "ok";
      shelf.firstChild.textContent = `${item.product}: ${item.qty} шт.`;
      const label = item.qty > 99 ? "99+" : String(item.qty);
      const text = shelf.lastChild;
      text.textContent = label;
      text.style.fontSize = Math.max(5.5, Math.min(11, w / (label.length * 0.62))).toFixed(1) + "px";
    });
  }

  // Остатки числами: плашка на каждый товар + общий итог
  function renderChips(stock) {
    $("#stock-chips").innerHTML = stock.map((i) => {
      const state = i.qty === 0 ? "out" : i.qty < SHELF_LOW ? "low" : "ok";
      return `<li class="chip" data-state="${state}"><span>${esc(i.product)}</span><b>${nf.format(i.qty)}</b></li>`;
    }).join("");
    const total = stock.reduce((sum, i) => sum + i.qty, 0);
    const empty = stock.filter((i) => i.qty === 0).length;
    $("#stock-total").textContent = stock.length
      ? `Всего на складе: ${nf.format(total)} шт., позиций: ${stock.length}` +
        (empty ? `, нет в наличии: ${empty}` : "")
      : "";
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

  // Таблица товаров: поиск, фильтр по наличию, сортировка по клику на заголовок
  const prodView = { query: "", status: "", key: null, dir: 1, stock: [] };
  const STATE_LABELS = { ok: "В наличии", low: "Мало", out: "Нет" };
  const stockState = (qty) => (qty === 0 ? "out" : qty < SHELF_LOW ? "low" : "ok");
  const STATE_ORDER = { out: 0, low: 1, ok: 2 };
  const normName = (t) => String(t).toLowerCase().replaceAll("ё", "е").trim();

  function productRows(stock) {
    return stock.map((i, idx) => ({
      idx, name: i.product, state: stockState(i.qty), qty: i.qty,
      buy_price: i.buy_price, sell_price: i.sell_price,
      markup: i.buy_price ? Math.round(((i.sell_price - i.buy_price) / i.buy_price) * 100) : 0,
      value: i.qty * i.buy_price,
    }));
  }

  function renderProductsTable(stock) {
    if (stock) prodView.stock = stock;
    let rows = productRows(prodView.stock);
    const total = rows.length;
    const q = normName(prodView.query);
    if (q) rows = rows.filter((r) => normName(r.name).includes(q));
    if (prodView.status) rows = rows.filter((r) => r.state === prodView.status);

    const { key, dir } = prodView;
    if (key) {
      rows.sort((a, b) => {
        let c;
        if (key === "name") c = a.name.localeCompare(b.name, "ru");
        else if (key === "state") c = STATE_ORDER[a.state] - STATE_ORDER[b.state];
        else c = a[key] - b[key];
        return (c || a.idx - b.idx) * dir;       // при равенстве сохраняем порядок каталога
      });
    }

    document.querySelectorAll("#products-table th[data-sort]").forEach((th) => {
      th.setAttribute("aria-sort", th.dataset.sort !== key ? "none" : dir === 1 ? "ascending" : "descending");
    });
    $("#products-body").innerHTML = rows.length
      ? rows.map((r) => `<tr>
            <td>${esc(r.name)}</td>            <td><span class="state-badge" data-state="${r.state}">${STATE_LABELS[r.state]}</span></td>
            <td class="num ${r.qty === 0 ? "neg" : ""}">${nf.format(r.qty)}</td>
            <td class="num">${money(r.buy_price)}</td>
            <td class="num">${money(r.sell_price)}</td>
            <td class="num">${r.markup}%</td>
            <td class="num">${money(r.value)}</td></tr>`).join("")
      : `<tr><td colspan="7" class="muted">${total ? "Ничего не найдено: измените поиск или фильтр." : "Нет данных."}</td></tr>`;
    const filtered = rows.length !== total;
    $("#products-foot").textContent = total
      ? `Показано ${rows.length} из ${total}` +
        (rows.length ? `. Запас в показанных: ${nf.format(rows.reduce((s, r) => s + r.qty, 0))} шт. на ${money(rows.reduce((s, r) => s + r.value, 0))} (по закупке)` : "") +
        (filtered ? "." : "")
      : "";
  }

  $("#product-search").addEventListener("input", (e) => { prodView.query = e.target.value; renderProductsTable(); });
  $("#product-status").addEventListener("change", (e) => { prodView.status = e.target.value; renderProductsTable(); });
  $("#product-filters").addEventListener("reset", () =>
    setTimeout(() => { prodView.query = ""; prodView.status = ""; renderProductsTable(); }, 0));
  $("#product-filters").addEventListener("submit", (e) => e.preventDefault());
  // клик по заголовку: по возрастанию → по убыванию → как в каталоге
  $("#products-table thead").addEventListener("click", (e) => {
    const th = e.target.closest("th[data-sort]");
    if (!th) return;
    const k = th.dataset.sort;
    if (prodView.key !== k) { prodView.key = k; prodView.dir = 1; }
    else if (prodView.dir === 1) prodView.dir = -1;
    else { prodView.key = null; prodView.dir = 1; }
    renderProductsTable();
  });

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

  // Прогресс до следующего этапа приходит из API (пороги живут только в game/rules.py)
  function renderStage() {
    const idx = STAGE_ORDER.indexOf(S.stage);
    $$("#steps .steps__item").forEach((li, i) => {
      li.classList.toggle("steps__item--done", i < idx);
      li.classList.toggle("steps__item--current", i === idx);
    });

    const next = S.progress.next;
    const goalEl = $("#stage-goal");
    const box = $("#progress-goals");
    const unlockEl = $("#stage-unlock");

    if (!next) {
      goalEl.textContent = "Вы достигли максимального этапа — торговой сети 🎉";
      box.innerHTML = "";
      unlockEl.textContent =
        `Можно открывать новые точки (до ${S.network.max_stores}), у каждой своя касса и склад.`;
      return;
    }
    goalEl.innerHTML = `До этапа «<b>${esc(next.name)}</b>» (по всей сети):`;
    box.innerHTML = next.goals.map((g) => {
      const fmt = (n) => (g.money ? money(n) : nf.format(n));
      const pct = Math.min(100, (g.current / g.target) * 100).toFixed(1);
      return `<div class="progress">
        <div class="progress__label"><span>${esc(g.label)}${g.done ? " ✓" : ""}</span>
          <span>${fmt(Math.min(g.current, g.target))} / ${fmt(g.target)}</span></div>
        <div class="progress__bar"><div class="progress__fill" style="--p:${pct}%"></div></div>
      </div>`;
    }).join("");
    unlockEl.textContent = `Откроется: ${next.unlock}`;
  }

  function renderNetwork() {
    const card = $("#network-card");
    const show = S.stage === "chain" || S.debt_total > 0 || S.stores.length > 1;
    card.hidden = !show;
    if (!show) return;

    const n = S.network;
    const btn = $("#btn-open-store");
    btn.disabled = !n.can_open;
    btn.textContent = `+ Открыть точку (${money(n.cost)})`;
    const head = S.stores[0];
    $("#network-note").textContent =
      `Точек: ${n.count} из ${n.max_stores}. Стартовые деньги новой точки вносите вы из кошелька ` +
      `«Деньги игрока» (сейчас ${money(S.player_wallet)}). Если не хватает, недостающее можно временно ` +
      `взять из кассы «${head.name}», но потом долг нужно вернуть.`;

    $("#stores-body").innerHTML = S.stores.map((s) => `<tr>
      <td>${esc(s.name)}</td><td>${esc(STAGES[s.stage] || s.stage)}</td>
      <td class="num">${money(s.cash)}</td>
      <td class="num">${nf.format(s.stock.reduce((sum, i) => sum + i.qty, 0))} шт.</td>
      <td class="num">${money(s.report.revenue)}</td>
      <td class="num">${money(s.report.profit)}</td><td class="num">${s.opened_day}</td></tr>`).join("");

    const open = S.debts.filter((d) => d.left > 0);
    $("#debt-summary").textContent = open.length
      ? `Всего к возврату: ${money(S.debt_total)}. Деньги вернутся в кассу «${head.name}».`
      : "Долгов нет.";
    $("#debt-list").innerHTML = open.map((d) =>
      `<li class="is-fail"><b>${esc(d.store_name)}</b>: взято ${money(d.amount)} в день ${d.created_day}, ` +
      `возвращено ${money(d.repaid)}, осталось <b>${money(d.left)}</b></li>`).join("");
    $("#form-repay").hidden = !open.length;
  }

  function renderState() {
    $("#day").textContent = S.day;
    const badge = $("#stage-badge");
    badge.textContent = STAGES[S.stage] || S.stage;
    badge.dataset.stage = S.stage;
    const scene = $("#scene");
    scene.dataset.stage = S.stage;
    scene.dataset.multi = S.stores.length > 1 ? "1" : "0";
    $("#chain-sign").textContent = S.stores.length > 1 ? `ТОЧЕК: ${S.stores.length}` : "СКОРО ТОЧКА";

    fillStoreSelect();
    const store = currentStore();
    const stock = store ? store.stock : [];
    const r = store ? store.report : S.report;     // показатели выбранной точки

    setKpi("kpi-cash", store ? store.cash : 0);
    setKpi("kpi-wallet", S.player_wallet);
    $("#kpi-wallet-sub").textContent = S.debt_total > 0 ? `долг: ${money(S.debt_total)}` : "";
    setKpi("kpi-revenue", r.revenue);
    setKpi("kpi-purchases", r.purchases);
    setKpi("kpi-profit", r.profit, true);
    setKpi("kpi-withdrawn", r.withdrawn);

    renderShelves(stock);
    renderChips(stock);
    fillProductSelects(stock);
    renderProductsTable(stock);
    updateHints();
  }

  // ---------- Автоматизация ----------
  function ruleRow(r, multi) {
    const where = multi ? ` (${esc(r.store_name)})` : "";
    if (r.id === editingRule) {
      return `<li class="rule rule--edit"><form class="rule-form" data-id="${r.id}">
        <span class="rule__text"><b>${esc(r.product_name)}</b>${where}:
          если остаток &lt; <input type="number" name="min_qty" min="1" step="1" value="${r.min_qty}" aria-label="Порог остатка">,
          заказать <input type="number" name="order_qty" min="1" step="1" value="${r.order_qty}" aria-label="Размер заказа"> шт.</span>
        <span class="rule__actions">
          <button class="btn btn--tiny btn--primary" type="submit">Сохранить</button>
          <button class="btn btn--tiny" type="button" data-act="cancel">Отмена</button>
        </span></form></li>`;
    }
    const current = multi && r.store === currentStore()?.id ? " is-current" : "";
    return `<li class="rule${r.enabled ? "" : " is-off"}${current}">
      <span class="rule__text"><b>${esc(r.product_name)}</b>${where}:
        если остаток &lt; ${r.min_qty}, заказать ${r.order_qty} шт.
        <span class="muted">· сейчас ${r.stock_now ?? "—"} шт.${r.enabled ? "" : " · выключено"}</span></span>
      <span class="rule__actions">
        <button class="btn btn--tiny" data-act="edit" data-id="${r.id}" aria-label="Изменить правило">Изменить</button>
        <button class="btn btn--tiny" data-act="toggle" data-id="${r.id}" data-enabled="${r.enabled}">${r.enabled ? "Выкл." : "Вкл."}</button>
        <button class="btn btn--tiny btn--danger" data-act="delete" data-id="${r.id}" aria-label="Удалить правило">✕</button>
      </span></li>`;
  }

  // Показывает, где именно будет действовать новое правило
  function updateRuleScope() {
    if (!S || !A) return;
    const f = $("#form-rule");
    const multi = S.stores.length > 1;
    $("#rule-all-wrap").hidden = !multi;
    if (!multi) f.elements.all_stores.checked = false;
    $("#rule-all-label").textContent = `Применить ко всем точкам (${S.stores.length})`;

    const pid = Number(f.elements.product_id.value);
    const pname = f.elements.product_id.selectedOptions[0]?.textContent || "товар";
    const store = currentStore();
    const free = Math.max(0, A.limit - A.used);
    const all = multi && f.elements.all_stores.checked;
    const names = (list) => list.map((s) => `«${esc(s.name)}»`).join(", ");
    let mode = "one", html;

    if (A.limit === 0) {
      mode = "warn";
      html = "Автоматизация пока закрыта: она откроется на следующем этапе.";
    } else if (!all) {
      html = multi
        ? `Правило будет действовать <b>только в точке «${esc(store.name)}»</b>. Остальные точки не затрагиваются.`
        : `Правило будет действовать в точке <b>«${esc(store.name)}»</b>.`;
      if (A.rules.some((r) => r.product === pid && r.store === store.id)) {
        mode = "warn";
        html += ` Для «${esc(pname)}» здесь правило уже есть: измените его кнопкой «Изменить».`;
      } else if (free === 0) {
        mode = "warn";
        html += ` Лимит правил исчерпан (${A.used} / ${A.limit}).`;
      }
    } else {
      mode = "all";
      const targets = S.stores.filter((s) => s.stock.some((i) => i.product_id === pid));
      const have = new Set(A.rules.filter((r) => r.product === pid).map((r) => r.store));
      const todo = targets.filter((s) => !have.has(s.id));
      const skip = targets.filter((s) => have.has(s.id));
      if (!todo.length) {
        mode = "warn";
        html = `Во всех точках, где продаётся «${esc(pname)}», правило уже есть.`;
      } else {
        html = `Правило будет создано в точках: <b>${names(todo)}</b> (правил: ${todo.length}).`;
        if (skip.length) html += ` Уже есть в ${names(skip)}: там ничего не изменится.`;
        if (todo.length > free) {
          mode = "warn";
          html += ` Не хватает места в лимите (свободно ${free} из ${A.limit}): ни одно правило не будет создано.`;
        }
      }
    }
    $("#rule-scope").dataset.mode = mode;
    $("#rule-scope-text").innerHTML = html;
  }

  function renderAutomation() {
    const multi = S.stores.length > 1;
    $("#rules-limit").textContent = `${A.used} / ${A.limit} правил`;
    $("#auto-note").hidden = A.limit === 0;

    const list = $("#rules-list");
    list.innerHTML = A.rules.length
      ? A.rules.map((r) => ruleRow(r, multi)).join("")
      : `<li class="list__empty">${A.limit === 0 ? "Автоматизация откроется на следующем этапе." : "Правил пока нет."}</li>`;
    if (focusEdit) {
      const input = list.querySelector("form.rule-form input[name=min_qty]");
      if (input) { input.focus(); input.select(); }
      focusEdit = false;
    }    $("#rules-head").textContent = multi && A.rules.length
      ? `Правила (полоса слева — выбранная точка «${currentStore().name}»)` : "Правила";
    updateRuleScope();

    $("#auto-feed").innerHTML = A.events.length
      ? A.events.map((e) => {
          const cls = e.status === "done" ? "is-ok" : e.status === "no_money" ? "is-fail" : "";
          return `<li class="${cls}"><span class="feed__day">День ${e.game_day}</span> · ` +
            `${esc(e.product_name ?? "—")}${multi && e.store_name ? ` (${esc(e.store_name)})` : ""} — ` +
            `${esc(e.status_label)}<span class="feed__reason">${esc(e.reason)}</span></li>`;
        }).join("")
      : '<li class="list__empty">Срабатываний пока не было.</li>';
  }

  async function loadAutomation() {
    A = await api("/api/automation/");
    renderAutomation();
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

  function reportRow(label, value, strong = false) {
    return `<div${strong ? ' class="period-report__strong"' : ""}><dt>${esc(label)}</dt><dd>${money(value)}</dd></div>`;
  }

  function updateReportStoreOptions() {
    const sel = $("#period-report-form [name=store]");
    const previous = sel.value;
    sel.innerHTML = '<option value="">Вся сеть</option>' +
      S.stores.map((store) => `<option value="${store.id}">${esc(store.name)}</option>`).join("");
    if ([...sel.options].some((option) => option.value === previous)) sel.value = previous;
  }

  function preparePeriodReport() {
    const form = $("#period-report-form");
    const maxDay = Math.max(1, S?.day || 1);
    const from = form.elements.day_from;
    const to = form.elements.day_to;
    from.max = String(maxDay);
    to.max = String(maxDay);
    if (!from.value) from.value = "1";
    // При каждом открытии предлагаем весь доступный период до текущего игрового дня.
    to.value = String(maxDay);
    updateReportStoreOptions();
  }

  async function loadPeriodReport() {
    const form = $("#period-report-form");
    const from = form.elements.day_from;
    const to = form.elements.day_to;
    const maxDay = Math.max(1, S.day);
    from.max = String(maxDay);
    to.max = String(maxDay);
    updateReportStoreOptions();

    const dayFrom = Number(from.value);
    const dayTo = Number(to.value);
    if (!Number.isInteger(dayFrom) || dayFrom < 1 || dayFrom > maxDay ||
        !Number.isInteger(dayTo) || dayTo < 1 || dayTo > maxDay || dayFrom > dayTo) {
      $("#period-report-range").textContent = "Проверьте диапазон: укажите целые игровые дни от 1 до текущего дня, начальный день не может быть позже конечного.";
      return;
    }

    const params = new URLSearchParams({ day_from: String(dayFrom), day_to: String(dayTo) });
    const store = form.elements.store.value;
    if (store) params.set("store", store);
    const { report: r } = await api(`/api/report/?${params.toString()}`);
    const storeName = store ? S.stores.find((item) => String(item.id) === store)?.name || "Выбранная точка" : "Вся сеть";

    $("#period-report-scope").textContent = storeName;
    $("#period-report-range").textContent = `Игровые дни ${dayFrom}–${dayTo} · ${storeName} · ${nf.format(r.operations)} операций`;
    $("#period-report-kpis").innerHTML = [
      reportRow("Выручка", r.revenue),
      reportRow("Себестоимость проданного", r.cogs),
      reportRow("Валовая прибыль", r.profit, true),
    ].join("");
    $("#period-report-purchases").innerHTML = [
      reportRow(`Обычные закупки · ${nf.format(r.purchase_operations)} операций`, r.manual_purchases),
      reportRow(`Автозаказы · ${nf.format(r.auto_order_operations)} операций`, r.auto_orders),
      reportRow("Всего денежный отток на закупки", r.purchases, true),
    ].join("");
    $("#period-report-other").innerHTML = [
      reportRow("Изъято игроком (не расход)", r.withdrawn),
      reportRow("Вложения игрока (не выручка)", r.invested),
      `<div><dt>Продаж</dt><dd>${nf.format(r.sales_operations)} · ${nf.format(r.sold_items)} шт.</dd></div>`,
    ].join("");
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

  async function refresh() {
    S = await api("/api/state/");
    if (S.day == null) {
      toast("Игра не создана", ["Выполните: python manage.py seed_game"], true, 0);
      return;
    }
    renderState();
    renderStage();
    renderNetwork();
    await Promise.all([loadAutomation(), loadOps(), loadRecon(), loadAdaptation()]);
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
        announceUnlocks(res.unlocked);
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

  const autoLine = (a) => {
    if (!a || (!a.done && !a.no_money)) return null;
    return `Автоматизация: заказов ${a.done}` + (a.no_money ? `, не хватило денег: ${a.no_money}` : "");
  };

  $("#btn-next-day").addEventListener("click", () =>
    run(async () => {
      const { summary: s } = await api("/api/next-day/", { method: "POST" });
      toast(`День ${s.day} завершён`, [
        `Выручка: ${money(s.revenue)}`,
        `Продано: ${s.sold_items} шт., упущено спроса: ${s.lost_items} шт.`,
        ...[autoLine(s.automation)].filter(Boolean),
      ]);
      announceUnlocks(s.unlocked);
      animate("is-busy", 3500);
      await refresh();
    }));

  // Симуляция считается на сервере одним запросом (блок 11)
  function renderSimSummary(s) {
    const cell = (label, value, sub = "") =>
      `<div><dt>${esc(label)}</dt><dd>${esc(value)}${sub ? `<small>${esc(sub)}</small>` : ""}</dd></div>`;
    const a = s.automation || {};
    $("#sim-range").textContent = s.days_done
      ? `дни ${s.from_day}–${s.to_day} · ${s.days_done} из ${s.days_requested} · расчёт ${s.elapsed_ms} мс`
      : `проведено 0 из ${s.days_requested} дн.`;
    const stop = $("#sim-stop");
    stop.hidden = !s.stopped;
    stop.textContent = s.stopped ? `Остановлено на дне ${s.stopped.day}: ${s.stopped.message}` : "";
    $("#sim-grid").innerHTML = [
      cell("Записано операций", nf.format(s.operations), `продаж: ${nf.format(s.sales_operations)}`),
      cell("Выручка", money(s.revenue)),
      cell("Себестоимость", money(s.cogs)),
      cell("Валовая прибыль", money(s.profit)),
      cell("Продано", `${nf.format(s.sold_items)} шт.`, `упущено спроса: ${nf.format(s.lost_items)} шт.`),
      cell("Автозаказы", `${nf.format(s.auto_orders)} на ${money(s.auto_order_cost)}`,
           `не хватило денег: ${a.no_money || 0}, пропущено: ${a.skipped || 0}`),
      cell("Адаптация спроса", `▲ ${s.adaptation?.up || 0} / ▼ ${s.adaptation?.down || 0}`, "изменений коэффициентов"),
      cell("Деньги магазинов", `${money(s.cash_before)} → ${money(s.cash_after)}`),
      ...(s.unlocked?.length ? [cell("Новые этапы", s.unlocked.map((u) => `«${u.name}» (день ${u.day})`).join(", "))] : []),
    ].join("");
    $("#sim-summary").hidden = false;
  }

  $("#btn-simulate").addEventListener("click", () =>
    run(async () => {
      const n = Number($("#sim-days").value);
      const btn = $("#btn-simulate");
      btn.disabled = true;      const progress = toast("Симуляция", [`Считаем ${n} дн. на сервере…`], false, 0);
      let s;
      try {
        ({ summary: s } = await api("/api/simulate/", { method: "POST", body: { days: n } }));
      } finally {
        progress.remove();
        btn.disabled = false;
      }
      renderSimSummary(s);
      announceUnlocks(s.unlocked);
      toast(`Симуляция: ${s.days_done} из ${s.days_requested} дн.`, [
        `Выручка: ${money(s.revenue)}, валовая прибыль: ${money(s.profit)}`,
        `Записано операций: ${nf.format(s.operations)}`,
      ], false, 6500, s.stopped ? "warn" : "");
      if (s.stopped) toast("Симуляция остановлена", [s.stopped.message], false, 12000, "warn");
      await refresh();
      $("#sim-summary").scrollIntoView({ block: "nearest", behavior: "smooth" });
    }));

  $("#btn-reset").addEventListener("click", () => {
    if (!confirm("Сбросить игру? Все операции, остатки и прогресс будут удалены.")) return;
    run(async () => {
      await api("/api/reset/", { method: "POST" });
      page = 1;
      storeId = null;
      editingRule = null;
      $("#filters").reset();
      $("#sim-summary").hidden = true;
      toast("Игра сброшена", ["Начинаем заново: ларёк, стартовая закупка."]);
      await refresh();
    });
  });

  // ---------- Автоматизация: правила ----------
  $("#form-rule").addEventListener("submit", (e) => {
    e.preventDefault();
    const f = e.target;
    run(async () => {
      const product_id = Number(f.elements.product_id.value);
      const min_qty = Number(f.elements.min_qty.value);
      const order_qty = Number(f.elements.order_qty.value);
      const all = S.stores.length > 1 && f.elements.all_stores.checked;
      if (!product_id) throw new Error("Выберите товар.");
      if (!Number.isInteger(min_qty) || min_qty < 1) throw new Error("Порог остатка: целое число больше нуля.");
      if (!Number.isInteger(order_qty) || order_qty < 1) throw new Error("Размер заказа: целое число больше нуля.");
      const body = all ? { product_id, min_qty, order_qty, all_stores: true }
                       : withStore({ product_id, min_qty, order_qty });
      const res = await api("/api/automation/", { method: "POST", body });
      const name = f.elements.product_id.selectedOptions[0].textContent;
      const where = res.created.map((c) => c.store_name).join(", ");
      toast(all ? `Правила добавлены: ${res.created.length}` : "Правило добавлено", [
        `${name}: если остаток < ${min_qty}, заказать ${order_qty} шт.`,
        `${res.created.length > 1 ? "Точки" : "Точка"}: ${where}`,
        ...(res.skipped.length ? [`Пропущено (правило уже было): ${res.skipped.join(", ")}`] : []),
        "Проверяется в начале каждого дня, до прихода покупателей.",
      ]);
      f.elements.all_stores.checked = false;      // массовое создание включается осознанно каждый раз
      await refresh();
    });
  });

  $("#form-rule").addEventListener("change", updateRuleScope);

  $("#rules-list").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-act]");
    if (!btn) return;
    const { act, id } = btn.dataset;
    if (act === "edit") { editingRule = Number(id); focusEdit = true; renderAutomation(); return; }
    if (act === "cancel") { editingRule = null; renderAutomation(); return; }
    run(async () => {
      if (act === "delete") {
        if (Number(id) === editingRule) editingRule = null;
        await api(`/api/automation/${id}/`, { method: "DELETE" });
        toast("Правило удалено", ["История срабатываний осталась в ленте."]);
      } else {
        await api(`/api/automation/${id}/`, { method: "PATCH", body: { enabled: btn.dataset.enabled !== "true" } });
      }
      await refresh();
    });
  });

  $("#rules-list").addEventListener("submit", (ev) => {
    const f = ev.target.closest("form.rule-form");
    if (!f) return;
    ev.preventDefault();
    const id = Number(f.dataset.id);
    const old = A.rules.find((r) => r.id === id);
    run(async () => {
      const min_qty = Number(f.elements.min_qty.value);
      const order_qty = Number(f.elements.order_qty.value);
      if (!Number.isInteger(min_qty) || min_qty < 1) throw new Error("Порог остатка: целое число больше нуля.");
      if (!Number.isInteger(order_qty) || order_qty < 1) throw new Error("Размер заказа: целое число больше нуля.");
      if (old && old.min_qty === min_qty && old.order_qty === order_qty) {
        editingRule = null;
        renderAutomation();
        toast("Без изменений", ["Значения правила остались прежними."]);
        return;
      }
      await api(`/api/automation/${id}/`, { method: "PATCH", body: { min_qty, order_qty } });
      editingRule = null;
      toast("Правило изменено", [
        old ? old.product_name : "Правило",
        `Порог: ${old?.min_qty} → ${min_qty}`,
        `Размер заказа: ${old?.order_qty} → ${order_qty} шт.`,
        "Новые значения действуют со следующей проверки (в начале дня).",
      ]);
      await refresh();
    });
  });

  $("#rules-list").addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && editingRule !== null) { editingRule = null; renderAutomation(); }
  });

  // ---------- Сеть: новая точка, заём, возврат долга ----------
  $("#btn-open-store").addEventListener("click", () =>
    run(async () => {
      let res;
      try {
        res = await api("/api/stores/open/", { method: "POST", body: {} });
      } catch (e) {
        if (e.code !== "wallet_insufficient" || !e.details.can_loan) throw e;
        // Игроку не хватает своих денег: предлагаем временный заём из головного магазина
        if (!confirm(`${e.message}\n\nВзять заём из кассы «${e.details.head_name}»?`)) return;
        res = await api("/api/stores/open/", { method: "POST", body: { allow_loan: true } });
      }
      const c = res.changes;
      toast(`Открыта «${res.store.name}»`, [
        `Деньги игрока: ${money(c.wallet.before)} → ${money(c.wallet.after)}`,
        `Касса новой точки: ${money(c.new_store_cash.before)} → ${money(c.new_store_cash.after)}`,
        ...(res.loan ? [
          `Заём из головного магазина: ${money(res.loan)} (касса ${money(c.head_cash.before)} → ${money(c.head_cash.after)})`,
          "Долг нужно вернуть из своего кошелька.",
        ] : []),
      ], false, 10000, "stage");
      storeId = String(res.store.id);
      await refresh();
    }));

  $("#form-repay").addEventListener("submit", (e) => {
    e.preventDefault();
    const f = e.target;
    run(async () => {
      const amount = Number(f.elements.amount.value);
      if (!Number.isInteger(amount) || amount < 1) throw new Error("Введите сумму: целое число больше нуля.");
      const res = await api("/api/debts/repay/", { method: "POST", body: { amount } });
      toast("Долг возвращён", changeLines(res.changes));
      f.elements.amount.value = "";
      await refresh();
    });
  });

  // ---------- Адаптация спроса ----------
  async function loadAdaptation() {
    const q = storeId ? `?store_id=${storeId}&limit=30` : "?limit=30";
    const d = await api("/api/adaptation/" + q);
    const cfg = d.settings;
    $("#adapt-note").textContent =
      `Раз в день смотрим продажи за последние ${cfg.window_days} дн. (не меньше ${cfg.min_days} новых дней). ` +
      `Продано ≥ ${Math.round(cfg.up_fill * 100)}% от желаемого — спрос растёт на ${Math.round(cfg.step * 100)}%, ` +
      `≤ ${Math.round(cfg.down_fill * 100)}% — падает. Коэффициент от ${cfg.coef_min} до ${cfg.coef_max}. ` +
      `Сброс влияет только на будущие дни.`;
    $("#adapt-body").innerHTML = d.items.map((i) => {
      const cls = i.trend === "up" ? "coef--up" : i.trend === "down" ? "coef--down" : "";
      const arrow = i.trend === "up" ? "▲ " : i.trend === "down" ? "▼ " : "";
      return `<tr><td>${esc(i.store_name)}</td><td>${esc(i.product_name)}</td>` +
        `<td class="num"><span class="coef ${cls}">${arrow}${i.coef.toFixed(2)}</span></td>` +
        `<td class="num">${i.demand_per_day} <span class="muted">(база ${i.base_demand})</span></td>` +
        `<td>${i.last_reason ? `<span class="muted">день ${i.last_day}:</span> ${esc(i.last_reason)}` : '<span class="muted">пока без изменений</span>'}</td></tr>`;
    }).join("") || '<tr><td colspan="5" class="muted">Нет товаров.</td></tr>';
    $("#adapt-log-count").textContent = d.log_total ? `(последние ${d.log.length} из ${d.log_total})` : "";
    $("#adapt-log").innerHTML = d.log.map((l) => {
      const kind = l.sold === 0 && l.wanted === 0 ? "is-reset" : l.new_coef > l.old_coef ? "is-up" : "is-down";
      return `<li class="${kind}"><b>День ${l.game_day}</b> · ${esc(l.store_name)} · ${esc(l.product_name)}: ` +
        `<b>${l.old_coef.toFixed(2)} → ${l.new_coef.toFixed(2)}</b><br><span class="muted">${esc(l.reason)}</span></li>`;
    }).join("") || '<li class="list__empty">Изменений пока не было: нужно хотя бы несколько дней продаж.</li>';
  }

  $("#btn-adapt-reset").addEventListener("click", () => {
    if (!confirm("Сбросить адаптацию? Коэффициенты спроса вернутся к 1.00. Прошлые дни не изменятся, влияет только на будущее.")) return;
    run(async () => {
      const { result: r } = await api("/api/adaptation/reset/", { method: "POST" });
      toast("Адаптация сброшена", [
        r.reset ? `Коэффициентов возвращено к 1.00: ${r.reset} из ${r.total}.` : "Все коэффициенты уже были равны 1.00.",
        "Прошлые продажи не пересчитываются, данные копятся заново.",
      ]);
      await refresh();
    });
  });

  const reportDialog = $("#period-report-dialog");
  $("#btn-open-report").addEventListener("click", () => {
    if (!S) return;
    preparePeriodReport();
    if (!reportDialog.open) reportDialog.showModal();
  });
  $("#btn-close-report").addEventListener("click", () => reportDialog.close());
  reportDialog.addEventListener("click", (event) => {
    // Клик по затемнённой области за пределами карточки закрывает окно.
    if (event.target === reportDialog) reportDialog.close();
  });

  $("#period-report-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const from = Number(form.elements.day_from.value);
    const to = Number(form.elements.day_to.value);
    if (!Number.isInteger(from) || from < 1 || !Number.isInteger(to) || to < 1) {
      toast("Некорректный период", ["Укажите целые номера игровых дней, начиная с 1."], true);
      return;
    }
    if (from > to) {
      toast("Некорректный период", ["Начальный день не может быть позже конечного."], true);
      return;
    }
    run(loadPeriodReport);
  });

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