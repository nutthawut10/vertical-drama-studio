(() => {
  if (window.__dramaStudioInit) return;
  window.__dramaStudioInit = true;

  const STATUS_TH = {
    draft: "ร่าง",
    queued: "รอคิว",
    rendering: "กำลังเรนเดอร์",
    completed: "เสร็จสิ้น",
    ready: "พร้อมโพสต์",
    published: "โพสต์แล้ว",
    failed: "ไม่สำเร็จ",
  };

  /* ── Navbar: Mobile Drawer, Active Auto-Scroll & Edge-Fade Masks ──────── */
  const navbar = document.getElementById("site-navbar");
  const navLinks = document.getElementById("primary-nav");
  const navToggle = document.getElementById("nav-toggle");

  function setNavOpen(open) {
    if (!navLinks || !navToggle) return;
    navLinks.classList.toggle("is-open", open);
    navToggle.setAttribute("aria-expanded", String(open));
    navToggle.setAttribute("aria-label", open ? "ปิดเมนูนำทาง" : "เปิดเมนูนำทาง");
    if (navbar) navbar.classList.toggle("nav-open", open);
  }

  function updateNavOverflowMasks() {
    if (!navLinks) return;
    const isMobile = window.matchMedia("(max-width: 760px)").matches;
    if (isMobile) {
      navLinks.classList.remove("overflow-left", "overflow-right");
      return;
    }
    const maxScroll = navLinks.scrollWidth - navLinks.clientWidth;
    if (maxScroll <= 2) {
      navLinks.classList.remove("overflow-left", "overflow-right");
      return;
    }
    navLinks.classList.toggle("overflow-left", navLinks.scrollLeft > 4);
    navLinks.classList.toggle("overflow-right", navLinks.scrollLeft < maxScroll - 4);
  }

  if (navToggle && navLinks) {
    navToggle.addEventListener("click", () => {
      const next = navToggle.getAttribute("aria-expanded") !== "true";
      setNavOpen(next);
    });

    navLinks.querySelectorAll("a").forEach((link) => {
      link.addEventListener("click", () => {
        if (window.matchMedia("(max-width: 760px)").matches) {
          setNavOpen(false);
        }
      });
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && navLinks.classList.contains("is-open")) {
        setNavOpen(false);
        navToggle.focus();
      }
    });

    document.addEventListener("click", (event) => {
      if (!navLinks.classList.contains("is-open")) return;
      if (navbar && !navbar.contains(event.target)) {
        setNavOpen(false);
      }
    });
  }

  if (navLinks) {
    const activeLink = navLinks.querySelector('a[aria-current="page"], a.active');
    if (activeLink && navLinks.scrollWidth > navLinks.clientWidth) {
      try {
        activeLink.scrollIntoView({ behavior: "auto", inline: "center", block: "nearest" });
      } catch (_err) {
        // Fallback for older browsers.
        activeLink.scrollIntoView(false);
      }
    }
    navLinks.addEventListener("scroll", updateNavOverflowMasks, { passive: true });
    window.addEventListener("resize", () => {
      if (!window.matchMedia("(max-width: 760px)").matches) {
        setNavOpen(false);
      }
      updateNavOverflowMasks();
    });
    updateNavOverflowMasks();
  }

  /* ── Render Progress Polling ─────────────────────────────────────────── */
  const card = document.getElementById("progress-card");
  if (card) {
    const episodeId = card.dataset.episode;
    const initialStatus = card.dataset.status || "";
    const isWaiting = card.dataset.waiting === "1";
    const isActiveStatus = (st) => st === "queued" || st === "rendering";
    const isDoneStatus = (st) =>
      st === "completed" || st === "ready" || st === "published" || st === "failed";

    let sawActive = isWaiting || isActiveStatus(initialStatus);
    const shouldPoll = sawActive;
    let timer = 0;

    async function poll() {
      try {
        const response = await fetch("/api/episodes/" + episodeId + "/progress", {
          headers: { Accept: "application/json" },
        });
        if (!response.ok) return;
        const payload = await response.json();
        const status = payload.status || "";

        if (isActiveStatus(status)) {
          sawActive = true;
        }

        const total = document.getElementById("progress-total");
        if (total) total.textContent = String(payload.progress ?? 0);

        const badge = document.getElementById("status-badge");
        if (badge && status) {
          badge.textContent = STATUS_TH[status] || status;
          badge.className = "badge " + (
            status === "completed" || status === "ready" || status === "published" ? "green"
            : status === "failed" ? "red"
            : isActiveStatus(status) ? "orange"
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

        if (isWaiting && status && status !== "queued") {
          window.location.reload();
          return;
        }

        const done = payload.progress === 100 || isDoneStatus(status);
        if (!done) return;

        clearInterval(timer);
        const video = document.getElementById("preview-video");
        const completedTransition =
          sawActive && (status === "completed" || status === "ready" || status === "published" || payload.progress === 100);
        if (completedTransition || (!video && payload.videos && payload.videos["9:16"])) {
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

  /* ── Aspect Ratio Switcher & Safe-Zone Overlay ───────────────────────── */
  const frame = document.getElementById("preview-frame");
  const safeToggle = document.getElementById("toggle-safe-zone");
  const safeOverlay = document.getElementById("safe-overlay");
  const safeLabel = document.getElementById("safe-label");

  let renderedVideos = {};
  if (frame && frame.dataset.videos) {
    try {
      renderedVideos = JSON.parse(frame.dataset.videos);
    } catch (_err) {
      renderedVideos = {};
    }
  }

  let currentRatio = "9:16";
  let safeZoneUserVisible = safeOverlay ? !safeOverlay.classList.contains("hidden") : true;

  function applySafeZone(ratio) {
    const allowed = ratio === "9:16";
    const visible = allowed && safeZoneUserVisible;

    if (safeOverlay) safeOverlay.classList.toggle("hidden", !visible);
    if (safeLabel) safeLabel.style.display = visible ? "" : "none";

    if (safeToggle) {
      safeToggle.disabled = !allowed;
      safeToggle.setAttribute("aria-disabled", String(!allowed));
      safeToggle.setAttribute("aria-pressed", String(visible));
      safeToggle.textContent = visible ? "ซ่อนกรอบ" : "แสดงกรอบ";
      safeToggle.title = allowed ? "สลับการแสดงกรอบ Safe Zone (9:16)" : "Safe Zone ใช้ได้เฉพาะสัดส่วน 9:16";
    }
  }

  function resolveUrl(url) {
    try {
      return new URL(url, window.location.href).href;
    } catch (_err) {
      return url;
    }
  }

  document.querySelectorAll(".aspect-btn[data-ratio]").forEach((button) => {
    button.addEventListener("click", () => {
      document.querySelectorAll(".aspect-btn[data-ratio]").forEach((item) => {
        item.classList.remove("active");
        item.setAttribute("aria-pressed", "false");
      });
      button.classList.add("active");
      button.setAttribute("aria-pressed", "true");

      const ratio = button.dataset.ratio || "9:16";
      currentRatio = ratio;
      applySafeZone(ratio);

      if (!frame) return;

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
      if (!video || !targetSrc) return;

      const targetAbs = resolveUrl(targetSrc);
      const currentAbs = video.currentSrc || resolveUrl(video.getAttribute("src") || "");
      if (currentAbs === targetAbs) return;

      const wasPlaying = !video.paused && !video.ended;
      const curTime = video.currentTime || 0;

      const onLoadedMetadata = () => {
        if (curTime > 0 && Number.isFinite(video.duration) && video.duration > 0) {
          video.currentTime = Math.min(curTime, Math.max(0, video.duration - 0.05));
        }
        if (wasPlaying) {
          video.play().catch(() => {});
        }
      };

      video.addEventListener("loadedmetadata", onLoadedMetadata, { once: true });
      video.src = targetSrc;
      video.load();
    });
  });

  if (safeToggle) {
    safeToggle.addEventListener("click", () => {
      if (safeToggle.disabled || currentRatio !== "9:16") return;
      safeZoneUserVisible = !safeZoneUserVisible;
      applySafeZone(currentRatio);
    });
  }

  /* ── Copy Buttons ────────────────────────────────────────────────────── */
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
})();
