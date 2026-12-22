/* Paffloat : affichage de l'inventaire.
 *
 * Les cartes sont gérées ici, en JavaScript simple, car il peut y en avoir des
 * centaines ; Alpine.js ne pilote que les filtres et les fenêtres. Seules les
 * cartes proches de l'écran sont créées, puis mises à jour sur place.
 */
(() => {
  "use strict";

  const PAGE_SIZE = 48;
  const POLL_ACTIVE = 1500; // Prix ou inventaire en cours d'actualisation
  const POLL_IDLE = 60000;

  const SORT_LABELS = {
    profit_desc: "Meilleur bénéfice",
    profit_asc: "Plus faible bénéfice",
    roi_desc: "Meilleur ROI (%)",
    roi_asc: "Pire ROI (%)",
    price_desc: "Achat le plus cher",
    price_asc: "Achat le moins cher",
    float_asc: "Float le plus bas",
    float_desc: "Float le plus élevé",
  };
  const CATEGORIES = ["armes", "gants", "agents", "caisses", "stickers", "porte-cles", "ecussons", "pins", "kits_musique", "autre"];
  const CONFIDENCE = {
    HIGH: ["🟢", "Élevée"],
    MEDIUM: ["🟡", "Moyenne"],
    LOW: ["🔴", "Faible"],
  };

  const byId = (id) => document.getElementById(id);
  const dataElement = byId("initial-data");
  const grid = byId("inventory-container");
  const cardTemplate = byId("card-template");
  const batchTemplate = byId("batch-template");

  const items = new Map(); // asset_id -> objet + état local
  let visible = []; // objets filtrés et triés
  let shown = 0; // nombre de cartes présentes dans la page
  let ready = false;
  let orderIsStale = false;
  let usdToEur = 0.87;
  let currency = localStorage.getItem("paffloat_currency") === "USD" ? "USD" : "EUR";
  let filters = { search: "", categories: CATEGORIES, sort: "profit_desc" };

  // --- Calculs ---------------------------------------------------------------

  const number = (value) => Number(String(value ?? "").replace(",", ".")) || 0;
  const convert = (euros) => (currency === "EUR" ? euros : euros / usdToEur);
  const money = (euros) => `${convert(euros).toFixed(2)} ${currency === "EUR" ? "€" : "$"}`;
  const signedMoney = (euros) => (euros >= 0 ? "+ " : "") + money(euros);
  const signedPercent = (value) => `(${value >= 0 ? "+" : ""}${value.toFixed(1)}%)`;
  const normalize = (text) => text.toLowerCase().replace(/[ \-|]/g, "");
  const setText = (element, text) => {
    if (element.textContent !== text) element.textContent = text;
  };

  function compute(item) {
    const stack = item.is_stackable;
    item.assigned = stack ? item.lots.reduce((sum, lot) => sum + number(lot.qty), 0) : 1;
    item.cost = stack
      ? item.lots.reduce((sum, lot) => sum + number(lot.qty) * number(lot.price), 0)
      : number(item.price);
    item.resale = (item.estimated_price || 0) * item.assigned;
    item.profit = item.estimated_price ? item.resale - item.cost : 0;
    item.roi = item.estimated_price && item.cost ? (item.profit / item.cost) * 100 : 0;
  }

  function updateTotals() {
    let spent = 0;
    let profit = 0;
    for (const item of items.values()) {
      spent += item.cost;
      profit += item.profit;
    }
    setText(byId("total-spent"), money(spent));
    setText(byId("total-value"), money(spent + profit));
    const profitElement = byId("total-profit");
    setText(profitElement, signedMoney(profit));
    profitElement.className = profit >= 0 ? "text-success" : "text-danger";
    setText(byId("total-percent"), signedPercent(spent ? (profit / spent) * 100 : 0));
  }

  // --- Cartes ------------------------------------------------------------------

  function titleColor(name) {
    if (name.includes("StatTrak")) return "#ff782c";
    if (name.includes("Souvenir")) return "#e0e051";
    if (name.includes("★")) return "#ffd7aa";
    return "#ffffff";
  }

  function createCard(item) {
    const card = cardTemplate.content.firstElementChild.cloneNode(true);
    const refs = {};
    for (const element of card.querySelectorAll("[data-ref]")) refs[element.dataset.ref] = element;
    card.dataset.id = item.asset_id;
    item.card = card;
    item.refs = refs;

    refs.image.src = item.image_url;
    refs.image.alt = item.name;
    card.style.setProperty("--rarity", `#${item.rarity_color}`);
    refs.title.textContent = item.name;
    refs.title.title = item.market_hash_name;
    refs.title.style.color = titleColor(item.market_hash_name);

    const stack = item.is_stackable;
    refs.stats.hidden = refs.single.hidden = stack;
    refs.stackStats.hidden = refs.stack.hidden = refs.resaleRow.hidden = !stack;
    refs.unitLabel.textContent = stack ? "Revente unitaire" : "Prix moyen";
    refs.profitLabel.textContent = stack ? "Bénéfice total" : "Bénéfice";
    renderDetails(item);
    renderInputs(item);
    renderFinance(item);
  }

  function renderDetails(item) {
    const { refs } = item;
    if (item.is_stackable) {
      setText(refs.count, String(item.count));
      return;
    }
    const known = item.float_value !== null;
    refs.wear.hidden = !known;
    refs.wear.className = `badge badge-${item.float_category}`;
    setText(refs.wear, known ? item.float_category : "");
    setText(refs.float, known ? item.float_value : item.has_float ? "N/A" : "-");
    refs.float.classList.toggle("unknown", !known);
    setText(refs.seed, known ? String(item.seed ?? "N/A") : "-");
    refs.seed.classList.toggle("unknown", !known);
  }

  function renderInputs(item) {
    const { refs } = item;
    if (!item.is_stackable) {
      refs.price.value = item.price;
      return;
    }
    refs.batches.replaceChildren(
      ...item.lots.map((lot, index) => {
        const row = batchTemplate.content.firstElementChild.cloneNode(true);
        row.dataset.index = index;
        row.querySelector("[data-field=qty]").value = lot.qty;
        row.querySelector("[data-field=price]").value = lot.price;
        row.querySelector("[data-action=remove]").hidden = item.lots.length < 2;
        return row;
      }),
    );
  }

  function confidenceTitle(item) {
    if (item.confidence_score === "MARKET") {
      return item.price_checked
        ? "Aucune annonce comparable : prix le plus bas du marché"
        : "Provisoire : prix le plus bas du marché, estimation détaillée en attente";
    }
    const level = CONFIDENCE[item.confidence_score];
    if (item.estimated_price === null || !level || !item.sample_count) {
      return "Indisponible : Aucune annonce pour cet objet";
    }
    const noun = item.sample_count > 1 ? "annonces analysées" : "annonce analysée";
    return `Fiabilité ${level[1]} : ${item.sample_count} ${noun}`;
  }

  function confidenceIcon(item) {
    if (item.confidence_score === "MARKET") return item.price_checked ? "⚪" : "⏳";
    return (CONFIDENCE[item.confidence_score] || ["⚪"])[0];
  }

  /** Met à jour les montants d'une carte sans toucher aux champs de saisie. */
  function renderFinance(item) {
    const { refs } = item;
    if (!refs) return;
    const priced = item.estimated_price !== null;

    setText(refs.lowest, item.lowest_price !== null ? money(item.lowest_price) : "-");
    setText(refs.estimate, priced ? money(item.estimated_price) : "Indisponible");
    refs.estimate.classList.toggle("text-danger", !priced);
    setText(refs.confidence, priced ? confidenceIcon(item) : "");
    refs.estimateBox.title = confidenceTitle(item);

    refs.profitRow.hidden = !priced;
    setText(refs.profit, signedMoney(item.profit));
    refs.profit.className = item.profit >= 0 ? "text-success" : "text-danger";

    if (item.is_stackable) {
      refs.resaleRow.hidden = !priced;
      setText(refs.resale, money(item.resale));
      const remaining = item.count - item.assigned;
      refs.addBatch.hidden = remaining <= 0;
      setText(refs.addBatch, `+ Ajouter un lot (Reste: ${remaining})`);
      refs.overflow.hidden = remaining >= 0;
      setText(refs.overflow, `Quantité dépassée de ${-remaining} !`);
      item.lots.forEach((lot, index) => {
        const row = refs.batches.children[index];
        if (row) row.querySelector("[data-field=qty]").max = Math.max(1, number(lot.qty) + remaining);
      });
    } else {
      refs.percent.hidden = item.cost <= 0;
      setText(refs.percent, signedPercent(item.roi));
    }
  }

  // --- Grille : filtre, tri et affichage progressif ---------------------------------

  const SORT_KEYS = {
    profit: (item) => item.profit,
    roi: (item) => item.roi,
    price: (item) => item.cost,
    float: (item) => (item.float_value === null || item.is_stackable ? null : Number(item.float_value)),
  };

  function computeVisible() {
    const words = filters.search.trim().split(/\s+/).map(normalize);
    const categories = new Set(filters.categories);
    const [field, direction] = filters.sort.split("_");
    const sign = direction === "asc" ? 1 : -1;
    const key = SORT_KEYS[field];

    return [...items.values()]
      .filter((item) => categories.has(item.item_type) && words.every((word) => item.searchText.includes(word)))
      .map((item) => [key(item), item])
      .sort(([a], [b]) => {
        if (a === null || b === null) return (a === null) - (b === null); // Sans float : toujours à la fin
        return sign * (a - b);
      })
      .map(([, item]) => item);
  }

  function cardsBetween(start, end) {
    return visible.slice(start, end).map((item) => {
      if (!item.card) createCard(item);
      return item.card;
    });
  }

  function renderGrid({ keepCount = false } = {}) {
    if (!grid || !ready) return;
    orderIsStale = false;
    visible = computeVisible();
    shown = Math.min(visible.length, keepCount ? Math.max(shown, PAGE_SIZE) : PAGE_SIZE);
    if (visible.length) {
      const cards = cardsBetween(0, shown);
      // Ne touche pas au DOM si l'ordre n'a pas bougé.
      const same = cards.length === grid.children.length && cards.every((card, i) => card === grid.children[i]);
      if (!same) grid.replaceChildren(...cards);
    } else {
      const message = document.createElement("p");
      message.className = "empty-message";
      message.textContent = items.size
        ? "Aucun objet ne correspond à ces filtres."
        : "Aucun objet vendable trouvé dans cet inventaire.";
      grid.replaceChildren(message);
    }
    updateCount();
    requestAnimationFrame(fillViewport);
  }

  function updateCount() {
    setText(byId("item-count"), ready ? `${visible.length} objet${visible.length > 1 ? "s" : ""}` : "");
  }

  function fillViewport() {
    while (shown < visible.length && sentinel.getBoundingClientRect().top < innerHeight + 1200) {
      const next = Math.min(shown + PAGE_SIZE, visible.length);
      grid.append(...cardsBetween(shown, next));
      shown = next;
    }
  }

  /** Reclasse les cartes seulement quand cela ne déplace rien sous les yeux de l'utilisateur. */
  function refreshOrder() {
    if (orderIsStale && scrollY < 200 && !grid.contains(document.activeElement)) renderGrid({ keepCount: true });
  }

  // --- Synchronisation avec le serveur ------------------------------------------------

  function makeLots(item) {
    if (!item.is_stackable) return [];
    return item.batches?.length
      ? item.batches.map((lot) => ({ qty: lot.qty, price: lot.price }))
      : [{ qty: item.count, price: item.purchase_price }];
  }

  function applyData(data, requestedAt) {
    usdToEur = data.usd_to_eur || usdToEur;
    ready = data.ready;
    renderStatus(data);
    if (!ready) {
      if (data.status.error) grid.replaceChildren();
      return;
    }

    let structureChanged = !grid.querySelector(".card");
    const seen = new Set();
    for (const fresh of data.items) {
      seen.add(fresh.asset_id);
      let item = items.get(fresh.asset_id);
      if (!item) {
        item = { ...fresh, price: fresh.purchase_price, lots: makeLots(fresh), savedAt: 0, saving: 0 };
        item.searchText = normalize(fresh.market_hash_name || fresh.name);
        items.set(fresh.asset_id, item);
        structureChanged = true;
        compute(item);
        continue;
      }
      // Une saisie en cours, ou plus récente que cette réponse, a priorité sur le serveur.
      const editing = item.saving || item.dirty || item.savedAt > requestedAt || item.card?.contains(document.activeElement);
      const purchaseChanged =
        fresh.purchase_price !== item.purchase_price ||
        fresh.count !== item.count ||
        JSON.stringify(fresh.batches) !== JSON.stringify(item.batches);
      const { purchase_price, batches, ...rest } = fresh;
      Object.assign(item, rest);
      if (purchaseChanged && !editing) {
        Object.assign(item, { purchase_price, batches, price: purchase_price, lots: makeLots(fresh) });
        if (item.card) renderInputs(item);
      }
      const before = item.profit + item.cost;
      compute(item);
      if (before !== item.profit + item.cost) orderIsStale = true;
      if (item.card) {
        renderDetails(item);
        renderFinance(item);
      }
    }
    for (const [id, item] of items) {
      if (!seen.has(id)) {
        item.card?.remove();
        items.delete(id);
        structureChanged = true;
      }
    }

    updateTotals();
    if (structureChanged) renderGrid({ keepCount: true });
    else refreshOrder();
  }

  function renderStatus({ status, updated_at, ready: hasInventory }) {
    const element = byId("sync-status");
    const time = (date) => date.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
    const count = `${status.pending} estimation${status.pending > 1 ? "s" : ""}`;
    let text = "";
    let mode = "busy";
    if (status.error) {
      [text, mode] = [status.error, "error"];
    } else if (!hasInventory) {
      text = "Récupération de l'inventaire Steam…";
    } else if (status.paused_until) {
      const resume = time(new Date(status.paused_until * 1000));
      [text, mode] = [`Quota CSFloat atteint : ${count} en attente (⏳), reprise vers ${resume}`, "paused"];
    } else if (status.pending) {
      text = `Affinage des prix : ${count} restante${status.pending > 1 ? "s" : ""}`;
    } else if (status.refreshing) {
      text = "Actualisation…";
    } else {
      [text, mode] = [`Inventaire à jour (${time(new Date(updated_at))})`, "idle"];
    }
    element.dataset.mode = mode;
    setText(byId("sync-text"), text);
    active = !status.paused_until && (status.pending > 0 || status.refreshing || (!hasInventory && !status.error));
  }

  let active = false;
  let timer = 0;
  let etag = "";
  let polling = false;

  async function poll() {
    clearTimeout(timer);
    if (polling || document.hidden) return;
    polling = true;
    const requestedAt = performance.now();
    try {
      const response = await fetch("/api/inventory", { cache: "no-store", headers: etag ? { "If-None-Match": etag } : {} });
      if (response.status === 401) {
        location.reload();
        return;
      }
      if (response.ok) {
        etag = response.headers.get("ETag") || "";
        applyData(await response.json(), requestedAt);
      }
    } catch (error) {
      console.warn("Actualisation impossible :", error);
    } finally {
      polling = false;
    }
    timer = setTimeout(poll, active ? POLL_ACTIVE : POLL_IDLE);
  }

  async function forceRefresh() {
    byId("sync-status").dataset.mode = "busy";
    setText(byId("sync-text"), "Actualisation…");
    await fetch("/api/refresh", { method: "POST" }).catch(() => {});
    etag = "";
    active = true;
    await poll();
  }

  // --- Saisie des prix d'achat ------------------------------------------------------------

  async function save(item) {
    const form = new FormData();
    form.append("asset_id", item.asset_id);
    form.append("name", item.name);
    if (item.is_stackable) {
      if (item.assigned === 0) return;
      form.append("price", (item.cost / item.assigned || 0).toFixed(2));
      form.append("batches", JSON.stringify(item.lots.map((lot) => ({ qty: number(lot.qty), price: number(lot.price) }))));
    } else {
      form.append("price", number(item.price));
    }
    item.saving += 1;
    let saved = false;
    try {
      saved = (await fetch("/update_price", { method: "POST", body: form })).ok;
    } catch (error) {
      console.warn("Enregistrement impossible :", error);
    }
    item.saving -= 1;
    item.savedAt = performance.now();
    item.dirty = !saved; // Conserve la saisie tant qu'elle n'est pas enregistrée
    item.refs.saveError.hidden = saved;
  }

  function onEdited(item) {
    compute(item);
    renderFinance(item);
    updateTotals();
    orderIsStale = true;
  }

  const itemOf = (target) => items.get(target.closest(".card")?.dataset.id);

  function bindGrid() {
    grid.addEventListener("input", ({ target }) => {
      const item = itemOf(target);
      if (!item) return;
      item.dirty = true;
      const field = target.dataset.field;
      if (field !== "qty" && target.value.includes(",")) target.value = target.value.replace(",", ".");
      if (field) item.lots[target.closest(".batch-row").dataset.index][field] = target.value;
      else item.price = target.value;
      onEdited(item);
    });
    grid.addEventListener("change", ({ target }) => {
      const item = itemOf(target);
      if (item) save(item);
    });
    grid.addEventListener("click", ({ target }) => {
      const item = itemOf(target);
      if (!item) return;
      if (target === item.refs.addBatch) {
        const remaining = item.count - item.assigned;
        if (remaining > 0) item.lots.push({ qty: remaining, price: 0 });
        item.dirty = true;
      } else if (target.dataset.action === "remove") {
        item.lots.splice(target.closest(".batch-row").dataset.index, 1);
      } else {
        return;
      }
      renderInputs(item);
      onEdited(item);
      if (target.dataset.action === "remove") save(item);
    });
  }

  // --- Alpine : filtres et devise -------------------------------------------------------------

  document.addEventListener("alpine:init", () => {
    Alpine.store("filters", {
      search: "",
      categories: [...CATEGORIES],
      sort: "profit_desc",
      sortLabels: SORT_LABELS,
      total: CATEGORIES.length,
      get active() {
        return this.search.trim() !== "" || this.categories.length < this.total;
      },
      selectAll() {
        this.categories = [...CATEGORIES];
      },
    });
    Alpine.store("portfolio", {
      currency,
      setCurrency(value) {
        this.currency = currency = value;
        localStorage.setItem("paffloat_currency", value);
        updateTotals();
        for (const item of items.values()) renderFinance(item);
      },
    });

    let first = true;
    Alpine.effect(() => {
      const store = Alpine.store("filters");
      const next = { search: store.search, categories: [...store.categories], sort: store.sort };
      if (first) {
        first = false; // La grille est déjà affichée avec ces valeurs
        return;
      }
      filters = next;
      queueMicrotask(() => renderGrid());
    });
  });

  // --- Démarrage --------------------------------------------------------------------------------

  const sentinel = byId("grid-sentinel");
  if (dataElement) {
    window.paffloat = { forceRefresh };
    bindGrid();
    applyData(JSON.parse(dataElement.textContent), performance.now());
    new IntersectionObserver(fillViewport, { rootMargin: "1200px" }).observe(sentinel);
    addEventListener("scroll", refreshOrder, { passive: true });
    document.addEventListener("visibilitychange", poll);
    timer = setTimeout(poll, active ? 400 : POLL_IDLE);
  }
})();
