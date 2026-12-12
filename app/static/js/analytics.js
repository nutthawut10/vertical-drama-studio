const data = JSON.parse(document.getElementById("chart-data").textContent);
const spent = document.getElementById("spent-label");
const bar = document.getElementById("budget-bar");
if (spent) {
  spent.textContent = "$" + data.spent.toFixed(2);
  const ratio = data.budget > 0 ? Math.min(100, (data.spent / data.budget) * 100) : 0;
  bar.style.width = ratio + "%";
  if (ratio > 80) bar.style.background = "#ff3b30";
}
document.getElementById("completion-label").textContent = data.funnel.completion + "%";
document.getElementById("subs-label").textContent = String(data.funnel.subscribers);
document.getElementById("views-label").textContent = String(data.funnel.views);

const labels = data.episodes.map((item) => item.label);
const costs = data.episodes.map((item) => item.cost);
new Chart(document.getElementById("costChart"), {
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
  options: { plugins: { legend: { display: false } }, scales: { y: { beginAtZero: true } } },
});
new Chart(document.getElementById("providerChart"), {
  type: "doughnut",
  data: {
    labels: data.providers.map((item) => item.name),
    datasets: [{
      data: data.providers.map((item) => item.count),
      backgroundColor: ["#007AFF", "#34C759", "#FF9500", "#5AC8FA", "#FF3B30"],
    }],
  },
  options: { plugins: { legend: { position: "bottom" } } },
});
