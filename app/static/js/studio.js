const STATUS_TH = {
  draft: "ร่าง",
  queued: "รอคิว",
  rendering: "กำลังเรนเดอร์",
  ready: "พร้อมโพสต์",
  published: "โพสต์แล้ว",
  failed: "ไม่สำเร็จ",
};

const card = document.getElementById("progress-card");
if (card) {
  const episodeId = card.dataset.episode;
  const initialStatus = card.dataset.status || "";
  const isWaiting = card.dataset.waiting === "1";
  const shouldPoll = isWaiting || initialStatus === "queued" || initialStatus === "rendering";
  let timer = 0;

  async function poll() {
    try {
      const response = await fetch("/api/episodes/" + episodeId + "/progress", {
        headers: { Accept: "application/json" },
      });
      if (!response.ok) return;
      const payload = await response.json();

      const total = document.getElementById("progress-total");
      if (total) total.textContent = String(payload.progress);

      const badge = document.getElementById("status-badge");
      if (badge && payload.status) {
        badge.textContent = STATUS_TH[payload.status] || payload.status;
        badge.className = "badge " + (
          payload.status === "ready" || payload.status === "published" ? "green"
          : payload.status === "failed" ? "red"
          : payload.status === "queued" || payload.status === "rendering" ? "orange"
          : "gray"
        );
      }

      const error = document.getElementById("progress-error");
      if (error) error.textContent = payload.error || "";

      const totalBar = card.querySelector(".progress > span");
      if (totalBar) totalBar.style.width = (payload.progress || 0) + "%";

      for (const step of payload.steps || []) {
        const bar = card.querySelector('[data-step="' + step.key + '"]');
        if (bar) bar.style.width = step.percent + "%";
        const pill = card.querySelector('[data-step-pill="' + step.key + '"]');
        if (pill) {
          pill.className = "step-pill " + (step.percent >= 100 ? "done" : step.percent > 0 ? "active" : "");
        }
      }

      if (isWaiting && payload.status && payload.status !== "queued") {
        window.location.reload();
        return;
      }

      const done =
        payload.progress === 100 ||
        payload.status === "ready" ||
        payload.status === "published" ||
        payload.status === "failed";
      if (!done) return;

      clearInterval(timer);
      const video = document.getElementById("preview-video");
      if (!video && payload.videos && payload.videos["9:16"]) {
        window.location.reload();
      }
    } catch (_err) {
      // Ignore transient network errors and retry on next tick.
    }
  }

  if (shouldPoll) {
    poll();
    timer = setInterval(poll, 2500);
  }
}

const frame = document.getElementById("preview-frame");
let renderedVideos = {};
if (frame && frame.dataset.videos) {
  try {
    renderedVideos = JSON.parse(frame.dataset.videos);
  } catch (_err) {
    renderedVideos = {};
  }
}

document.querySelectorAll(".aspect-btn[data-ratio]").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".aspect-btn[data-ratio]").forEach((item) => item.classList.remove("active"));
    button.classList.add("active");
    if (!frame) return;

    const ratio = button.dataset.ratio;
    frame.style.width = "100%";
    frame.style.height = "auto";
    if (ratio === "16:9") {
      frame.style.maxWidth = "440px";
      frame.style.aspectRatio = "16 / 9";
    } else if (ratio === "4:5") {
      frame.style.maxWidth = "290px";
      frame.style.aspectRatio = "4 / 5";
    } else {
      frame.style.maxWidth = "286px";
      frame.style.aspectRatio = "9 / 16";
    }

    const video = document.getElementById("preview-video");
    const targetSrc = renderedVideos[ratio] || renderedVideos["9:16"] || "";
    if (video && targetSrc && !video.getAttribute("src").endsWith(targetSrc)) {
      const wasPaused = video.paused;
      const curTime = video.currentTime || 0;
      video.src = targetSrc;
      video.currentTime = curTime;
      if (!wasPaused) video.play().catch(() => {});
    }
  });
});

const safeToggle = document.getElementById("toggle-safe-zone");
if (safeToggle) {
  safeToggle.addEventListener("click", () => {
    const overlay = document.getElementById("safe-overlay");
    const label = document.getElementById("safe-label");
    const hidden = overlay ? overlay.classList.toggle("hidden") : false;
    if (label) label.style.display = hidden ? "none" : "";
    safeToggle.setAttribute("aria-pressed", String(!hidden));
    safeToggle.textContent = hidden ? "แสดงกรอบ" : "ซ่อนกรอบ";
  });
}

document.querySelectorAll("[data-copy-target]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const el = document.getElementById(btn.dataset.copyTarget);
    if (!el) return;
    const orig = btn.textContent;
    try {
      await navigator.clipboard.writeText(el.value || el.textContent || "");
      btn.textContent = "คัดลอกแล้ว ✓";
    } catch (_err) {
      el.select();
      document.execCommand("copy");
      btn.textContent = "คัดลอกแล้ว ✓";
    }
    setTimeout(() => { btn.textContent = orig; }, 1600);
  });
});
