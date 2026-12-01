"use strict";

// Search evidence and selected files have their own lifecycle, outside the chat.
(() => {
  let saved = {workspace: {}, revision: 0, context: {}}, queue = Promise.resolve(), taskProfiles = [];
  const notice = text => { $("workspace-status").textContent = text; };
  async function api(path, body, signal) {
    const response = await fetch(path, body === undefined ? {signal} : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body), signal,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Не удалось сохранить подбор.");
    return data;
  }
  async function refresh() {
    saved = await api("/api/workspace"); render();
    if (saved.previous_session_expired) notice("Предыдущая сессия истекла. Сохранённый в ней подбор больше недоступен; начат новый.");
    return saved;
  }
  function mutate(path, body) {
    const task = queue.catch(() => {}).then(async () => {
      await selectionWorkspace.ready;
      let data;
      try { data = await api(path, {...body, revision: saved.revision}); }
      catch (error) { await refresh(); throw error; }
      saved = {...saved, ...data}; render(); window.Sputnik?.store.refresh().catch(() => {}); return data;
    });
    queue = task; return task;
  }
  window.setSearchStep = step => {
    if (step === "area" && !product) { notice("Сначала выберите продукт."); return; }
    if (step === "results" && !searchParams) { notice("Сначала выполните поиск."); return; }
    $("manual-workspace").dataset.searchStep = step;
    for (const button of document.querySelectorAll("[data-search-step]")) {
      if (button.dataset.searchStep === step) button.setAttribute("aria-current", "step");
      else button.removeAttribute("aria-current");
    }
    requestAnimationFrame(() => map?.resize());
  };
  function queryText(query) {
    const item = catalog.find(row => row.id === query.product);
    return [item?.name || query.product, query.provider === "nasa-cmr" ? "NASA Earthdata" : "Planetary Computer",
      query.start ? query.start + " — " + query.end : "Период задан продуктом",
      "Область: " + query.bbox.map(value => Number(value.toFixed(4))).join(", ")].join(" · ");
  }
  function useQuery(query, run) {
    const item = catalog.find(row => row.id === query.product); if (!item) return;
    chooseProduct(item); setArea(query.bbox, "custom", true);
    dateFields[0].value = query.start || ""; dateFields[1].value = query.end || "";
    const role = query.product_reason;
    if (role && role.length <= 80) {
      const select = $("material-role");
      if (![...select.options].some(option => option.value === role)) select.append(new Option(role, role));
      select.value = role;
    }
    researchAOI = query.geometry || null;
    if (run) {
      clearResults(); researchAOI = query.geometry || null;
      searchParams = {product: query.product, bbox: query.bbox.join(","), start: query.start, end: query.end};
      if (query.geometry) searchParams.region = JSON.stringify(query.geometry);
      resultQuery = query; nextPage = run.next; appendResults(run.items);
      $("results-body").hidden = !run.items.length && !run.next;
      $("more").hidden = !run.next || run.limited;
      $("result-status").textContent = run.items.length ? "Восстановлено записей: " + run.items.length : "Сохранённый поиск не дал записей.";
      if (run.limited) $("result-status").textContent += ". Сохранены первые 200 записей; уточните условия.";
      showConditions(query, run.checked_at); setSearchStep("results");
    } else setSearchStep("area");
  }
  function showConditions(query, checkedAt) {
    $("result-conditions").textContent = queryText(query) + (checkedAt ? " · Поиск: " + new Date(checkedAt).toLocaleString("ru-RU") : "");
    $("explain-results").disabled = false;
  }
  function render() {
    const value = saved.workspace || {}, materials = value.materials || [];
    const taskInfo = $("workspace-limitations-body"); taskInfo.replaceChildren();
    const goal = saved.context?.goal, limits = saved.context?.searches?.[0]?.limitations;
    $("workspace-limitations").hidden = !goal && !limits;
    if (goal) taskInfo.append(node("p", goal));
    if (limits) taskInfo.append(node("p", limits));
    const task = taskProfiles.find(row => row.question === goal);
    for (const source of task?.sources || []) {
      const link = node("a", source.title); link.href = source.url; link.target = "_blank"; link.rel = "noopener";
      const line = node("p"); line.append(link); taskInfo.append(line);
    }
    const container = $("selected-materials"); container.replaceChildren();
    for (const material of materials) {
      const row = node("div", "", "selected-material");
      row.append(node("strong", material.role + " · " + (catalog.find(p => p.id === material.query.product)?.name || material.query.product)),
        node("p", material.item_id + " · " + material.asset, "muted"), node("p", queryText(material.query), "muted"));
      if (material.requires_login) row.append(node("p", "Получение файла требует входа в NASA Earthdata.", "muted"));
      const download = node("a", "Получить файл у поставщика");
      download.href = "/api/download?" + new URLSearchParams({product: material.query.product, id: material.item_id, asset: material.asset});
      download.target = "_blank"; download.rel = "noopener";
      const remove = node("button", "Убрать", "link-button"); remove.type = "button";
      remove.addEventListener("click", () => mutate("/api/workspace/material", {
        query_id: material.query_id, item_id: material.item_id, asset: material.asset, remove: true,
      }).catch(error => notice(error.message)));
      row.append(download, remove); container.append(row);
    }
    if (!materials.length) container.append(node("p", "Добавляйте нужные файлы из карточки наблюдения.", "muted"));
    $("selection-enough").disabled = !materials.length;
    $("selection-export").disabled = !materials.length;
    const decisions = {enough: "Вы отметили, что материалов достаточно. Научная пригодность и скачивание отдельно не подтверждены.",
      refine: "Уточните условия текущего поиска.", next: "Выберите следующий поиск задачи или другой продукт. Выбранные материалы сохраняются."};
    $("selection-decision").textContent = decisions[value.decision] || "";
    $("workspace-expiry").textContent = saved.expires ? "Подбор хранится в этой сессии до " + new Date(saved.expires).toLocaleString("ru-RU") + ". Сохраните паспорт для продолжения вне сервиса." : "";
    const pending = $("pending-searches"); pending.replaceChildren();
    const roles = saved.search_roles || [];
    if (roles.length) pending.append(node("p", "Есть выбранные файлы для " + roles.filter(row => row.has_selected_files).length + " из " + roles.length + " поисков. Полноту состава и пригодность проверьте отдельно.", "muted"));
    for (const [index, query] of (saved.context?.searches || []).entries()) {
      const button = node("button", (index + 1) + ". " + (query.target || "Участок") + " · " +
        (query.product_reason ? query.product_reason + " · " : "") + (catalog.find(row => row.id === query.product)?.name || "Продукт уточняется") + " · " + (query.start ? query.start + " — " + query.end : "Без периода") + " · " + (roles[index]?.has_selected_files ? "Есть выбранные файлы" : "Файлы не выбраны"));
      button.type = "button"; button.disabled = !query.product || !query.bbox;
      button.addEventListener("click", () => useQuery(query)); pending.append(button);
    }
    if (!pending.children.length) pending.append(node("p", "Дополнительные поиски можно подготовить с помощником.", "muted"));
  }
  window.selectionWorkspace = {
    ready: null,
    async search(params) {
      const data = await mutate("/api/workspace/search", {params});
      showConditions(data.result.query, data.result.checked_at); return data.result;
    },
    async add(item, asset, button) {
      if (!resultQuery) { notice("Сначала выполните поиск, чтобы сохранить происхождение файла."); return; }
      button.disabled = true;
      try {
        await mutate("/api/workspace/material", {query_id: resultQuery.id, item_id: item.id, asset, role: $("material-role").value});
        button.textContent = "Добавлено";
      } catch (error) { notice(error.message); button.disabled = false; }
    },
    refresh, useQuery, showConditions,
  };
  for (const button of document.querySelectorAll("[data-search-step]")) button.addEventListener("click", () => setSearchStep(button.dataset.searchStep));
  $("refine-search").addEventListener("click", () => {
    setSearchStep("area"); mutate("/api/workspace/decision", {decision: "refine"}).catch(error => notice(error.message));
  });
  $("explain-results").addEventListener("click", () => {
    if (resultQuery) window.dispatchEvent(new CustomEvent("sputnik:explain-results", {detail: resultQuery}));
  });
  $("selection-enough").addEventListener("click", () => mutate("/api/workspace/decision", {decision: "enough"}).catch(error => notice(error.message)));
  $("selection-next").addEventListener("click", async () => {
    try { await mutate("/api/workspace/decision", {decision: "next"}); setSearchStep("product"); } catch (error) { notice(error.message); }
  });
  $("selection-export").addEventListener("click", () => {
    const link = document.createElement("a"); link.href = "/api/workspace/export"; link.download = "sputnik-materials.json";
    document.body.append(link); link.click(); link.remove();
  });
  $("workspace-reset").addEventListener("click", async () => {
    if (!confirm("Начать новый подбор? Условия задачи, выдачи, выбранные материалы и диалог будут очищены. Лимиты сохранятся.")) return;
    try { await mutate("/api/workspace/reset", {}); clearResults(); resultQuery = null;
      product = null; researchAOI = null; for (const field of [...coordFields, ...dateFields]) field.value = "";
      $("region").value = ""; $("tag").value = ""; $("selected").hidden = true; renderCatalog();
      saved.context = {}; saved.search_roles = []; render(); setSearchStep("product");
      window.dispatchEvent(new Event("sputnik:workspace-reset"));
    } catch (error) { notice(error.message); }
  });
  const ready = refresh().catch(error => { notice(error.message); return null; });
  selectionWorkspace.ready = ready;
  let restored = false;
  async function restore() {
    if (restored) return; restored = true;
    await ready; render();
    const run = saved.workspace?.runs?.find(row => row.query.id === saved.workspace.active_id);
    if (run) { useQuery(run.query, run); notice("Восстановлен подбор из текущей сессии. Доступ к файлам проверяется заново."); }
  }
  window.addEventListener("sputnik:catalog-ready", restore);
  if (catalog.length) restore();
  window.addEventListener("sputnik:context-saved", () => refresh().catch(error => notice(error.message)));
  request("/api/tasks").then(tasks => {
    taskProfiles = tasks; render();
    for (const task of tasks) {
      const button = node("button", task.title); button.type = "button";
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await ready;
          await refresh();
          if (saved.context?.goal && saved.context.goal !== task.question &&
              ((saved.workspace.materials || []).length || (saved.context.searches || []).length)) {
            if (!confirm("Открыть пример как новый подбор? Текущие условия, выдачи, выбранные материалы и диалог будут очищены. Сначала сохраните паспорт, если хотите оставить их.")) return;
            await mutate("/api/workspace/reset", {});
          }
          const groupId = "demo_" + task.id;
          const searches = task.materials.map((row, index) => ({
            id: groupId + "_" + index, object_id: groupId, goal: task.question,
            target: task.title, product: row.product_id, bbox: row.bbox,
            start: row.start || "", end: row.end || "", confirmed: false,
            limitations: task.limitations.join(" "), product_reason: row.role_title || row.role,
          }));
          const data = await api("/api/workspace/context", {...searches[0], goal: task.question, searches, revision:saved.revision});
          saved = {...saved,...data}; saved.context = data.context; render(); window.Sputnik?.store.refresh().catch(() => {});
          $("template-note").textContent = task.limitations.join(" ");
          window.dispatchEvent(new Event("sputnik:context-updated"));
          $("manual-mode").click(); useQuery(searches[0]);
          notice(task.title + ". " + task.candidate_caveat.replaceAll("AOI", "Область").replaceAll("scene IDs", "идентификаторы снимков"));
        } catch (error) { $("template-note").textContent = error.message; }
        finally { button.disabled = false; }
      });
      $("task-templates").append(button);
    }
  }).catch(error => { $("template-note").textContent = error.message; });
  setSearchStep("product");
})();
