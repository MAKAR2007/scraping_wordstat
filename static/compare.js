// Сравнение нескольких фраз — самодостаточный модуль (IIFE), не трогает
// основной дашборд (app.js). Всегда запрашивает полную историю (48 мес.),
// а период анализа и гранулярность применяются на клиенте — как в основном
// дашборде (parseMonthKey из app.js понимает дд.мм.гггг и пустые границы).
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const fmt = (n) => Math.round(Number(n) || 0).toLocaleString("ru-RU");
  const COLORS = ["#6C4CF1", "#7AB829", "#FF7A1A", "#22B8CF", "#E8467C"];
  const MONTH_RU = ["янв", "фев", "мар", "апр", "май", "июн",
    "июл", "авг", "сен", "окт", "ноя", "дек"];

  let chart = null;
  let lastData = null;   // полный ответ /api/compare (48 мес.)

  document.addEventListener("DOMContentLoaded", () => {
    const toggle = $("compareToggle");
    if (!toggle) return;
    toggle.addEventListener("click", toggleBody);
    toggle.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggleBody(); }
    });
    $("compareBtn").addEventListener("click", runCompare);
    $("compareExportBtn").addEventListener("click", exportCompare);
    // Период/гранулярность пересчитывают уже загруженные данные без запроса.
    ["cmpFrom", "cmpTo"].forEach((id) =>
      $(id).addEventListener("change", () => { if (lastData) render(); }));
    $("cmpGran").addEventListener("change", () => { if (lastData) render(); });
  });

  function toggleBody() {
    const open = $("compareBody").classList.toggle("hidden") === false;
    $("compareCaret").classList.toggle("open", open);
    $("compareToggle").setAttribute("aria-expanded", String(open));
  }

  function parsePhrases() {
    const out = [], seen = new Set();
    for (let p of ($("comparePhrases").value || "").split("\n")) {
      p = p.trim();
      const key = p.toLowerCase();
      if (p && !seen.has(key)) { seen.add(key); out.push(p); }
    }
    return out.slice(0, 5);
  }

  async function runCompare() {
    const phrases = parsePhrases();
    showErr("");
    if (phrases.length < 2) {
      showErr("Введите минимум 2 разные фразы (по одной в строке).");
      return;
    }
    const dev = ($("device") && $("device").value) || "DEVICE_ALL";
    setLoading(true);
    try {
      const resp = await fetch("/api/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ phrases, months: 48, devices: [dev] }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || "Ошибка сравнения");
      lastData = data;
      render();
      $("compareResults").classList.remove("hidden");
    } catch (e) {
      showErr(e.message);
    } finally {
      setLoading(false);
    }
  }

  // Срез полной истории по периоду анализа (границы могут быть пустыми).
  function slicedView() {
    const keys = lastData.keys || [];
    if (!keys.length) return null;
    const lo = keys[0], hi = keys[keys.length - 1];
    let from = (window.parseMonthKey ? parseMonthKey($("cmpFrom").value) : null) || lo;
    let to = (window.parseMonthKey ? parseMonthKey($("cmpTo").value) : null) || hi;
    if (from < lo) from = lo; if (from > hi) from = hi;
    if (to < lo) to = lo; if (to > hi) to = hi;
    if (from > to) { const t = from; from = to; to = t; }
    let i0 = 0, i1 = keys.length - 1;
    for (let i = 0; i < keys.length; i++) { if (keys[i] >= from) { i0 = i; break; } }
    for (let i = keys.length - 1; i >= 0; i--) { if (keys[i] <= to) { i1 = i; break; } }
    return {
      keys: keys.slice(i0, i1 + 1),
      series: lastData.series.map((s) => ({
        phrase: s.phrase, monthly: (s.monthly || []).slice(i0, i1 + 1),
      })),
    };
  }

  // Бакетирование месячного ряда по гранулярности (мес/кв/год) — локальная
  // копия, не зависящая от state основного дашборда.
  function aggCmp(keys, values, per) {
    if (per === "month") {
      return {
        labels: keys.map((k) => MONTH_RU[+k.slice(5, 7) - 1] + " " + k.slice(0, 4)),
        values: values.slice(),
      };
    }
    const order = [], map = {};
    keys.forEach((k, i) => {
      const y = k.slice(0, 4), m = +k.slice(5, 7);
      const id = per === "year" ? y : y + "Q" + Math.ceil(m / 3);
      const label = per === "year" ? y : Math.ceil(m / 3) + " кв. " + y;
      if (!(id in map)) { map[id] = { sum: 0, label }; order.push(id); }
      if (values[i] != null) map[id].sum += values[i];
    });
    return {
      labels: order.map((id) => map[id].label),
      values: order.map((id) => map[id].sum),
    };
  }

  function render() {
    const view = slicedView();
    if (!view) return;
    const per = $("cmpGran").value || "month";
    const aggd = view.series.map((s) => aggCmp(view.keys, s.monthly, per));
    const labels = aggd.length ? aggd[0].labels : [];
    const totals = view.series.map((s) => s.monthly.reduce((a, b) => a + (b || 0), 0));
    const grand = totals.reduce((a, b) => a + b, 0) || 1;

    if (chart) chart.destroy();
    chart = new Chart($("compareChart"), {
      type: "line",
      data: {
        labels,
        datasets: view.series.map((s, i) => ({
          label: s.phrase,
          data: aggd[i].values,
          borderColor: COLORS[i % COLORS.length],
          backgroundColor: COLORS[i % COLORS.length],
          borderWidth: 2.5, tension: .35, cubicInterpolationMode: "monotone",
          pointRadius: 0, pointHoverRadius: 4,
        })),
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          // Легенда сверху — как в остальных графиках дашборда.
          legend: { position: "top", labels: { boxWidth: 12, font: { weight: 700 } } },
          tooltip: { callbacks: { label: (c) => " " + c.dataset.label + ": " + fmt(c.parsed.y) } },
        },
        scales: {
          x: { ticks: { maxRotation: 50, minRotation: 45, autoSkip: true, font: { size: 10 } } },
          y: { beginAtZero: true, ticks: { callback: (v) => fmt(v) } },
        },
      },
    });

    const tbody = $("compareTable").querySelector("tbody");
    tbody.innerHTML = "";
    view.series.forEach((s, i) => {
      const m = s.monthly || [];
      const first = m.find((v) => v > 0) || 0;
      const last = m.length ? m[m.length - 1] : 0;
      const growth = first ? (last - first) / first * 100 : 0;
      const tr = document.createElement("tr");
      tr.innerHTML =
        '<td><span class="cmp-dot" style="background:' + COLORS[i % COLORS.length] + '"></span>' +
          escHtml(s.phrase) + '</td>' +
        '<td>' + fmt(totals[i]) + '</td>' +
        '<td>' + (totals[i] / grand * 100).toFixed(1).replace(".", ",") + '%</td>' +
        '<td class="' + (growth >= 0 ? "cmp-pos" : "cmp-neg") + '">' +
          (growth >= 0 ? "+" : "−") + Math.abs(growth).toFixed(1).replace(".", ",") + '%</td>';
      tbody.appendChild(tr);
    });
  }

  async function exportCompare() {
    if (!lastData) return;
    const btn = $("compareExportBtn"), label = btn.textContent;
    btn.disabled = true; btn.textContent = "…";
    // Выгружаем ровно то, что на экране: срез периода + гранулярность.
    const view = slicedView();
    const per = $("cmpGran").value || "month";
    const aggd = view.series.map((s) => aggCmp(view.keys, s.monthly, per));
    const labels = aggd.length ? aggd[0].labels : [];
    const series = view.series.map((s, i) => ({
      phrase: s.phrase, monthly: aggd[i].values,
      total: view.series[i].monthly.reduce((a, b) => a + (b || 0), 0),
    }));
    try {
      const resp = await fetch("/api/compare/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ labels, series }),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      dl(await resp.blob(), "wordstat_сравнение.xlsx");
    } catch (e) {
      // Сеть/фильтр недоступны — CSV собирается в браузере, без запросов.
      const q = (s) => '"' + String(s == null ? "" : s).replace(/"/g, '""') + '"';
      const rows = [[q("Период")].concat(series.map((s) => q(s.phrase))).join(";")];
      labels.forEach((lab, i) => {
        rows.push([q(lab)].concat(series.map((s) => s.monthly[i] != null ? s.monthly[i] : "")).join(";"));
      });
      rows.push([q("Итого")].concat(series.map((s) => s.total)).join(";"));
      dl(new Blob(["﻿" + rows.join("\r\n")], { type: "text/csv;charset=utf-8" }),
         "wordstat_сравнение.csv");
    } finally {
      btn.disabled = false; btn.textContent = label;
    }
  }

  function dl(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  function setLoading(on) {
    $("compareLoader").classList.toggle("hidden", !on);
    $("compareBtn").disabled = on;
  }

  function showErr(msg) {
    const el = $("compareError");
    if (!msg) { el.classList.add("hidden"); el.textContent = ""; return; }
    el.textContent = msg; el.classList.remove("hidden");
  }

  function escHtml(s) {
    const d = document.createElement("div");
    d.textContent = s;
    return d.innerHTML;
  }
})();
