const dataEl = document.getElementById("chart-data");
if (dataEl && typeof Chart !== "undefined") {
  const data = JSON.parse(dataEl.textContent);
  const spent = document.getElementById("spent-label");
  const bar = document.getElementById("budget-bar");
  if (spent && bar) {
    spent.textContent = "$" + data.spent.toFixed(2);
    const ratio = data.budget > 0 ? Math.min(100, (data.spent / data.budget) * 100) : 0;
    bar.style.width = ratio + "%";
    if (ratio > 80) bar.style.background = "#d93025";
  }

  const completionEl = document.getElementById("completion-label");
  const subsEl = document.getElementById("subs-label");
  const viewsEl = document.getElementById("views-label");
  if (completionEl) completionEl.textContent = data.funnel.completion + "%";
  if (subsEl) subsEl.textContent = String(data.funnel.subscribers);
  if (viewsEl) viewsEl.textContent = String(data.funnel.views);

  const labels = (data.episodes || []).map((item) => item.label);
  const costs = (data.episodes || []).map((item) => item.cost);
  const providers = (data.providers || []).filter((item) => item.count > 0);
  if (!providers.length) providers.push({ name: "ยังไม่มีฉาก", count: 1 });

  const costCanvas = document.getElementById("costChart");
  if (costCanvas) {
    new Chart(costCanvas, {
      type: "bar",
      data: {
        labels: labels.length ? labels : ["ยังไม่มีตอน"],
        datasets: [{
          label: "ต้นทุนประมาณการต่อตอน (USD)",
          data: costs.length ? costs : [0],
          backgroundColor: "#007AFF",
          borderRadius: 8,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (ctx) => "$" + Number(ctx.raw || 0).toFixed(2),
            },
          },
        },
        scales: {
          y: {
            beginAtZero: true,
            ticks: { callback: (v) => "$" + Number(v).toFixed(2) },
          },
        },
      },
    });
  }

  const providerCanvas = document.getElementById("providerChart");
  if (providerCanvas) {
    new Chart(providerCanvas, {
      type: "doughnut",
      data: {
        labels: providers.map((item) => item.name.replace(" ผ่าน OpenRouter", "")),
        datasets: [{
          data: providers.map((item) => item.count),
          backgroundColor: ["#007AFF", "#34C759", "#FF9500", "#5AC8FA", "#D93025"],
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: { legend: { position: "bottom" } },
      },
    });
  }
}
