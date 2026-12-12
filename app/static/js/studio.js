const card = document.getElementById("progress-card");
if (card) {
  const episodeId = card.dataset.episode;
  async function poll() {
    const response = await fetch("/api/episodes/" + episodeId + "/progress", { headers: { Accept: "application/json" } });
    if (!response.ok) return;
    const payload = await response.json();
    const total = document.getElementById("progress-total");
    if (total) total.textContent = String(payload.progress);
    const error = document.getElementById("progress-error");
    if (error) error.textContent = payload.error || "";
    for (const step of payload.steps) {
      const bar = card.querySelector('[data-step="' + step.key + '"]');
      if (bar) bar.style.width = step.percent + "%";
    }
    const video = document.getElementById("preview-video");
    if (!video && payload.videos && payload.videos["9:16"] && payload.progress === 100) {
      window.location.reload();
    }
  }
  poll();
  setInterval(poll, 2500);
}

document.querySelectorAll(".aspect-btn").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".aspect-btn").forEach((item) => item.classList.remove("active"));
    button.classList.add("active");
    const frame = document.getElementById("preview-frame");
    const ratio = button.dataset.ratio;
    if (ratio === "16:9") {
      frame.style.width = "420px";
      frame.style.height = "236px";
    } else if (ratio === "4:5") {
      frame.style.width = "280px";
      frame.style.height = "350px";
    } else {
      frame.style.width = "280px";
      frame.style.height = "500px";
    }
  });
});
