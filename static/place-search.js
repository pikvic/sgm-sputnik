"use strict";
(() => {
  const mounted = new WeakMap();
  const radians = value => value * Math.PI / 180;
  const degrees = value => value * 180 / Math.PI;
  const validPoint = point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite)
    && Math.abs(point[0]) <= 180 && Math.abs(point[1]) <= 90;
  const validBox = box => Array.isArray(box) && box.length === 4 && box.every(Number.isFinite)
    && box[0] >= -180 && box[2] <= 180 && box[0] < box[2] && box[1] >= -90 && box[3] <= 90 && box[1] < box[3];

  // Vincenty's direct WGS 84 solution: the entered distance is a ground distance,
  // rather than a degree offset or a circle in Web Mercator.
  function destination(point, bearing, metres) {
    const a = 6378137, f = 1 / 298.257223563, b = (1 - f) * a;
    const phi = radians(point[1]), alpha = radians(bearing);
    const tanU = (1 - f) * Math.tan(phi), cosU = 1 / Math.sqrt(1 + tanU * tanU), sinU = tanU * cosU;
    const sigma1 = Math.atan2(tanU, Math.cos(alpha)), sinAlpha = cosU * Math.sin(alpha);
    const cosSqAlpha = 1 - sinAlpha * sinAlpha, uSq = cosSqAlpha * (a * a - b * b) / (b * b);
    const A = 1 + uSq / 16384 * (4096 + uSq * (-768 + uSq * (320 - 175 * uSq)));
    const B = uSq / 1024 * (256 + uSq * (-128 + uSq * (74 - 47 * uSq)));
    let sigma = metres / (b * A), previous;
    for (let i = 0; i < 100; i++) {
      const middle = Math.cos(2 * sigma1 + sigma), sin = Math.sin(sigma), cos = Math.cos(sigma);
      const delta = B * sin * (middle + B / 4 * (cos * (-1 + 2 * middle * middle)
        - B / 6 * middle * (-3 + 4 * sin * sin) * (-3 + 4 * middle * middle)));
      previous = sigma; sigma = metres / (b * A) + delta;
      if (Math.abs(sigma - previous) < 1e-12) break;
    }
    const sin = Math.sin(sigma), cos = Math.cos(sigma), middle = Math.cos(2 * sigma1 + sigma);
    const temp = sinU * sin - cosU * cos * Math.cos(alpha);
    const latitude = Math.atan2(sinU * cos + cosU * sin * Math.cos(alpha), (1 - f) * Math.sqrt(sinAlpha * sinAlpha + temp * temp));
    const lambda = Math.atan2(sin * Math.sin(alpha), cosU * cos - sinU * sin * Math.cos(alpha));
    const C = f / 16 * cosSqAlpha * (4 + f * (4 - 3 * cosSqAlpha));
    const L = lambda - (1 - C) * f * sinAlpha * (sigma + C * sin * (middle + C * cos * (-1 + 2 * middle * middle)));
    return [((point[0] + degrees(L) + 540) % 360) - 180, degrees(latitude)];
  }

  function selection(candidate, options = {}) {
    if (!candidate || !validPoint(candidate.point)) throw new Error("У объекта нет корректной точки WGS 84.");
    let bbox, geometry, description;
    if (options.useExtent) {
      if (!validBox(candidate.bbox)) throw new Error("Источник не предоставил подходящих границ. Задайте радиус или координаты.");
      bbox = [...candidate.bbox];
      const [w, s, e, n] = bbox;
      geometry = {type: "Polygon", coordinates: [[[w, s], [e, s], [e, n], [w, n], [w, s]]]};
      description = "Прямоугольный охват источника; это не точная граница объекта.";
    } else {
      const radius = Number(options.radiusKm);
      if (options.radiusKm === "" || !Number.isFinite(radius) || radius < .05 || radius > 1000) {
        throw new Error("Задайте радиус от 0,05 до 1000 км. Для найденной точки размер области не выбирается автоматически.");
      }
      if (Math.abs(candidate.point[1]) + radius / 110 > 89.9) throw new Error("Для области у полюса укажите границы вручную.");
      const ring = Array.from({length: 72}, (_, i) => destination(candidate.point, i * 5, radius * 1000));
      ring.push([...ring[0]]);
      bbox = [Math.min(...ring.map(p => p[0])), Math.min(...ring.map(p => p[1])), Math.max(...ring.map(p => p[0])), Math.max(...ring.map(p => p[1]))];
      if (bbox[2] - bbox[0] > 180) throw new Error("Эта область пересекает 180°. Укажите отдельный участок без перехода антимеридиана.");
      geometry = {type: "Polygon", coordinates: [ring]};
      description = "Область вокруг точки, радиус " + radius + " км, задан пользователем.";
    }
    return {bbox, geometry, name: candidate.name, point: [...candidate.point], description,
      coordinate_source: {kind: candidate.source === "gazetteer" ? "gazetteer" : "geocoder", object_ref: candidate.id, label: candidate.name},
      source_url: candidate.source_url, source_name: candidate.source_name, coordinate_note: candidate.coordinate_note};
  }

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function button(text, fn) {
    const node = element("button", text); node.type = "button"; node.addEventListener("click", fn); return node;
  }
  function field(text, input) {
    const label = element("label", "", "field"); label.append(element("span", text), input); return label;
  }
  function mount(root, options) {
    if (!root || mounted.has(root)) return mounted.get(root);
    let version = 0, selected = null, controller;
    root.classList.add("place-search");
    const query = element("input"); query.type = "search"; query.maxLength = 180; query.placeholder = "Месторождение, карьер, город…";
    const status = element("p", "", "muted"); status.setAttribute("role", "status");
    const results = element("div", "", "place-search-results");
    const point = element("div", "", "place-search-point"); point.hidden = true;
    const coordinates = element("p", "", "muted");
    const radius = element("input"); radius.type = "number"; radius.min = ".05"; radius.max = "1000"; radius.step = "any"; radius.placeholder = "Задайте размер области";
    // These controls belong to the lookup helper, not its surrounding search or
    // area form. A hidden invalid radius must not block that form's submission.
    query.setAttribute("form", ""); radius.setAttribute("form", "");
    const radiusButton = button("Использовать точку и радиус", () => apply(selected, {radiusKm: radius.value}));
    point.append(coordinates, field("Радиус области от точки, км", radius), radiusButton);
    function apply(candidate, mode) {
      try {
        const value = selection(candidate, mode);
        options.onApply(value);
        status.textContent = "Координаты подставлены в форму. " + value.description + " Проверьте их перед продолжением.";
      } catch (error) { status.textContent = error.message; }
    }
    function showItems(items) {
      results.replaceChildren();
      for (const candidate of items) {
        const row = element("article", "", "place-candidate");
        row.append(element("strong", candidate.name), element("p", [candidate.type, candidate.region].filter(Boolean).join(" · "), "muted"));
        if (validPoint(candidate.point)) row.append(element("p", "Долгота " + candidate.point[0].toFixed(6) + "°, широта " + candidate.point[1].toFixed(6) + "° · WGS 84", "muted"));
        row.append(element("p", candidate.coordinate_note || "Точку и соответствие объекту нужно проверить.", "muted"));
        if (candidate.source_url && /^https?:\/\//i.test(candidate.source_url)) {
          const link = element("a", candidate.source_name || "Источник координат"); link.href = candidate.source_url; link.target = "_blank"; link.rel = "noopener noreferrer"; row.append(link);
        }
        const actions = element("div", "", "assistant-actions");
        if (validPoint(candidate.point)) actions.append(button("Выбрать точку", () => {
          selected = candidate; radius.value = ""; point.hidden = false;
          coordinates.textContent = candidate.name + " · " + candidate.point.map(n => n.toFixed(6)).join(", ") + " · WGS 84";
          status.textContent = "Точка выбрана. Задайте радиус области или выберите охват источника; форма пока не изменена.";
          radius.focus();
        }));
        if (validBox(candidate.bbox)) actions.append(button("Использовать охват источника", () => apply(candidate, {useExtent: true})));
        row.append(actions); results.append(row);
      }
    }
    async function search() {
      const value = query.value.trim();
      if (value.length < 2) { status.textContent = "Введите хотя бы два символа названия."; return; }
      const requestVersion = ++version;
      controller?.abort(); controller = new AbortController();
      const signal = controller.signal;
      find.disabled = true; status.textContent = "Ищем в справочнике, Nominatim и Wikidata…";
      results.replaceChildren(); selected = null; point.hidden = true;
      try {
        // The catalogue can be opened before another component creates a session.
        const sessionResponse = await fetch("/api/assistant/session", {signal});
        if (requestVersion !== version || !root.isConnected) return;
        if (!sessionResponse.ok) throw new Error("Не удалось открыть сессию поиска объектов.");
        const response = await fetch("/api/geocode?" + new URLSearchParams({q: value, mode: "search"}), {signal});
        const data = await response.json();
        if (requestVersion !== version || !root.isConnected) return;
        if (!response.ok) throw new Error(data.error || "Не удалось найти объект.");
        showItems(data.items || []);
        status.textContent = [data.warning, data.items?.length ? "Выберите подходящий объект." : "Объект не найден. Уточните название или задайте координаты вручную.", data.attribution].filter(Boolean).join(" ");
      } catch (error) {
        if (requestVersion === version && error.name !== "AbortError" && root.isConnected) status.textContent = error.message;
      } finally { if (requestVersion === version) find.disabled = false; }
    }
    const find = button("Найти объект", search), actions = element("div", "", "assistant-actions"); actions.append(find);
    query.addEventListener("input", () => {
      ++version; controller?.abort(); find.disabled = false;
      selected = null; point.hidden = true; results.replaceChildren();
      status.textContent = "Нажмите «Найти объект», чтобы проверить название.";
    });
    query.addEventListener("keydown", event => { if (event.key === "Enter") { event.preventDefault(); event.stopPropagation(); search(); } });
    radius.addEventListener("keydown", event => { if (event.key === "Enter") { event.preventDefault(); event.stopPropagation(); radiusButton.click(); } });
    root.append(field("Найти объект по названию", query), actions,
      element("p", "Поиск без ИИ: справочник → Nominatim → Wikidata. Название может передаваться географическим источникам.", "muted"), status, results, point);
    const instance = {destroy() { ++version; controller?.abort(); mounted.delete(root); root.replaceChildren(); }};
    mounted.set(root, instance); return instance;
  }
  window.SputnikPlaces = {mount, selection, destination, get:root=>mounted.get(root)};
})();
