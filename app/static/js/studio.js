(() => {
  if (window.__dramaStudioInit) return;
  window.__dramaStudioInit = true;

  const STATUS_TH = {
    draft: "ร่าง",
    pending: "รอคิว",
    queued: "รอคิว",
    generating: "กำลังสร้าง",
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

  /* ── Render Progress Polling (Live Telemetry + Smooth ETA + Matrix) ──── */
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
    let clockTimer = 0;
    let renderStateOk = true;
    let lastElapsedSec = 0;
    let lastElapsedSync = 0;

    const fmtClock = (sec) => {
      const s = Math.max(0, Math.floor(sec || 0));
      const h = Math.floor(s / 3600);
      const m = Math.floor((s % 3600) / 60);
      const r = s % 60;
      const pad = (v) => String(v).padStart(2, "0");
      return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
    };

    const fmtEta = (sec) => {
      if (sec == null || !isFinite(sec) || sec <= 0) return "";
      if (sec < 60) return `เหลือ ~${Math.max(5, Math.round(sec))} วิ`;
      const mins = sec / 60;
      return mins < 10 ? `เหลือ ~${mins.toFixed(1)} นาที` : `เหลือ ~${Math.round(mins)} นาที`;
    };

    const tickClock = () => {
      const el = document.getElementById("progress-elapsed");
      if (!el || !lastElapsedSync) return;
      const liveSec = lastElapsedSec + Math.floor((Date.now() - lastElapsedSync) / 1000);
      el.textContent = fmtClock(liveSec);
      el.hidden = false;
    };

    async function poll() {
      try {
        const [response, rs] = await Promise.all([
          fetch("/api/episodes/" + episodeId + "/progress", { headers: { Accept: "application/json" } }).catch(() => null),
          renderStateOk
            ? fetch("/studio/episodes/" + episodeId + "/render-state", { headers: { Accept: "application/json" } }).catch(() => null)
            : Promise.resolve(null),
        ]);
        let state = null;
        if (rs) {
          if (rs.status === 404) renderStateOk = false;
          else if (rs.ok) state = await rs.json().catch(() => null);
        }
        if ((!response || !response.ok) && !state) return;
        const payload = (response && response.ok) ? await response.json().catch(() => ({})) : {};
        if (state) {
          if (state.status) payload.status = state.status;
          if (typeof state.progress === "number") payload.progress = state.progress;
        }
        const status = payload.status || "";
        const cancelled = !!(state && (state.cancelled || state.step === "cancelled"));
        const activeNow = isActiveStatus(status);

        card.classList.toggle("is-live", activeNow);
        const liveDot = document.getElementById("progress-live-dot");
        if (liveDot) liveDot.hidden = !activeNow;

        // Live elapsed clock + dynamic ETA
        if (state && typeof state.elapsed_sec === "number" && state.elapsed_sec > 0 && activeNow) {
          lastElapsedSec = state.elapsed_sec;
          lastElapsedSync = Date.now();
          tickClock();
        }
        const etaEl = document.getElementById("progress-eta");
        if (etaEl) {
          const etaTxt = activeNow && state ? fmtEta(state.eta_sec) : "";
          etaEl.textContent = etaTxt;
          etaEl.hidden = !etaTxt;
        }

        // Scene counts badge
        if (state && state.counts) {
          const c = state.counts;
          const cntEl = document.getElementById("progress-counter");
          if (cntEl) {
            let txt = `${c.completed}/${c.total} ฉาก`;
            if (c.generating > 0) txt += ` · กำลังทำ ${c.generating}`;
            if (c.failed > 0) txt += ` · ไม่ผ่าน ${c.failed}`;
            cntEl.textContent = txt;
          }
        }

        // Live GPU Telemetry Strip (GPU model, Util %, Temp, Speed, Cost)
        const telWrap = document.getElementById("progress-telemetry");
        if (telWrap && state && state.gpu_telemetry) {
          const gt = state.gpu_telemetry;
          const hasGpuLabel = Boolean(gt.gpu_name || gt.tier);
          const hasInfo = Boolean(
            hasGpuLabel ||
            typeof state.sec_per_scene === "number" ||
            typeof gt.gpu_util_pct === "number" ||
            (activeNow && gt.aspect_mode)
          );
          telWrap.hidden = !hasInfo;
          const gEl = document.getElementById("prog-tel-gpu");
          if (gEl) {
            if (hasGpuLabel) {
              const vramTxt = gt.vram_total_gb ? ` ${gt.vram_total_gb}GB` : "";
              const fmtTxt = gt.aspect_mode ? ` · ${gt.aspect_mode}` : "";
              gEl.textContent = `${gt.provider || "GPU"}: ${gt.tier || gt.gpu_name}${!gt.tier ? vramTxt : ""}${fmtTxt}`;
              gEl.classList.toggle("is-online", Boolean(gt.online));
              gEl.hidden = false;
            } else if (activeNow && gt.aspect_mode) {
              gEl.textContent = `${gt.provider || "GPU"} · ${gt.aspect_mode}`;
              gEl.classList.toggle("is-online", Boolean(gt.online));
              gEl.hidden = false;
            } else {
              gEl.hidden = true;
            }
          }
          const uWrap = document.getElementById("prog-tel-util");
          const uVal = document.getElementById("prog-tel-util-val");
          const uFill = document.getElementById("prog-tel-util-fill");
          if (uWrap && typeof gt.gpu_util_pct === "number") {
            const pct = Math.max(0, Math.min(100, Math.round(gt.gpu_util_pct)));
            uWrap.hidden = false;
            if (uVal) uVal.textContent = `${pct}%`;
            if (uFill) uFill.style.width = `${pct}%`;
          } else if (uWrap) {
            uWrap.hidden = true;
          }
          const tEl = document.getElementById("prog-tel-temp");
          if (tEl && typeof gt.gpu_temp_c === "number" && gt.gpu_temp_c > 0) {
            tEl.hidden = false;
            tEl.textContent = `${Math.round(gt.gpu_temp_c)}°C`;
          } else if (tEl) {
            tEl.hidden = true;
          }
          const spEl = document.getElementById("prog-tel-speed");
          if (spEl && typeof state.sec_per_scene === "number" && state.sec_per_scene > 0) {
            spEl.hidden = false;
            spEl.textContent = `${state.sec_per_scene} วิ/ฉาก`;
          } else if (spEl) {
            spEl.hidden = true;
          }
          const costEl = document.getElementById("prog-tel-cost");
          if (costEl && typeof gt.dph_thb === "number" && gt.dph_thb > 0) {
            costEl.hidden = false;
            costEl.textContent = `฿${gt.dph_thb}/ชม.`;
          } else if (costEl) {
            costEl.hidden = true;
          }
          const vramEl = document.getElementById("prog-tel-vram");
          if (vramEl && typeof gt.vram_total_gb === "number" && gt.vram_total_gb > 0) {
            vramEl.hidden = false;
            vramEl.textContent = typeof gt.vram_used_gb === "number"
              ? `VRAM ${gt.vram_used_gb}/${gt.vram_total_gb}GB`
              : `VRAM ${gt.vram_total_gb}GB`;
          } else if (vramEl) {
            vramEl.hidden = true;
          }
        }
        // Live VPS Server Monitor & Current Server Activity Strip
        if (state && state.server_monitor) {
          const sm = state.server_monitor;
          const vpsEl = document.getElementById("prog-tel-vps");
          if (vpsEl && (typeof sm.vps_ram_pct === "number" || typeof sm.vps_load_1m === "number")) {
            const parts = [];
            if (typeof sm.vps_ram_pct === "number") parts.push(`RAM ${sm.vps_ram_pct}%`);
            if (typeof sm.vps_load_1m === "number") parts.push(`Load ${sm.vps_load_1m}`);
            vpsEl.textContent = `VPS ${parts.join(" · ")}`;
            vpsEl.hidden = false;
            if (telWrap) telWrap.hidden = false;
          } else if (vpsEl) {
            vpsEl.hidden = true;
          }
          const pqEl = document.getElementById("prog-tel-postq");
          if (pqEl && typeof sm.vps_post_queue === "number" && sm.vps_post_queue > 0) {
            pqEl.textContent = `Post-Q: ${sm.vps_post_queue}`;
            pqEl.hidden = false;
            if (telWrap) telWrap.hidden = false;
          } else if (pqEl) {
            pqEl.hidden = true;
          }
          const actWrap = document.getElementById("prog-server-activity");
          const actTxt = document.getElementById("prog-server-activity-text");
          const actPct = document.getElementById("prog-server-activity-pct");
          if (actWrap && actTxt && sm.activity) {
            actWrap.hidden = false;
            actTxt.textContent = sm.activity;
            if (actPct) {
              actPct.textContent = typeof sm.activity_pct === "number" ? `${Math.round(sm.activity_pct)}%` : "";
            }
          }
        }

        // 6-Stage Sub-Pipeline Tracker for the active scene
        const subWrap = document.getElementById("progress-substeps");
        if (subWrap && state && Array.isArray(state.active_scenes)) {
          if (activeNow && state.active_scenes.length) {
            const curSub = Number(state.active_scenes[0].sub_stage_index || 1);
            subWrap.hidden = false;
            subWrap.querySelectorAll("[data-sub]").forEach((el) => {
              const idx = Number(el.getAttribute("data-sub") || 0);
              el.classList.toggle("is-done", idx < curSub);
              el.classList.toggle("is-active", idx === curSub);
            });
          } else {
            subWrap.hidden = true;
          }
        }

        // Active spotlight banner (shows exact active scene(s) + current shot!)
        const spotlight = document.getElementById("progress-spotlight");
        if (spotlight && state && Array.isArray(state.active_scenes)) {
          const totalN = (state.counts && state.counts.total) || (state.scenes ? state.scenes.length : 0);
          if (state.active_scenes.length) {
            spotlight.hidden = false;
            spotlight.replaceChildren(...state.active_scenes.map((sc) => {
              const a = document.createElement("a");
              a.className = "prog-active-item";
              a.href = "#scene-" + sc.id;
              const tag = document.createElement("span");
              tag.className = "prog-active-tag";
              tag.textContent = `ฉาก ${sc.scene_order}/${totalN}`;
              const note = document.createElement("span");
              note.className = "prog-active-note";
              note.textContent = sc.note || "กำลังเรนเดอร์...";
              a.append(tag, note);
              return a;
            }));
          } else {
            spotlight.hidden = true;
          }
        }

        // Clickable scene progress matrix + live sidebar badge sync
        if (state && Array.isArray(state.scenes)) {
          for (const sc of state.scenes) {
            const cell = card.querySelector('[data-scene-cell="' + sc.id + '"]');
            if (cell) {
              cell.className = "prog-cell is-" + sc.status;
              cell.title = `ฉาก ${sc.scene_order}: ${sc.note || STATUS_TH[sc.status] || sc.status}`;
            }
            const sideLink = document.querySelector('#scene-sortable .scene-link[data-scene-id="' + sc.id + '"]');
            if (sideLink) {
              const sideBadge = sideLink.querySelector(".badge");
              if (sideBadge && (sc.status === "completed" || sc.status === "generating" || sc.status === "failed")) {
                sideBadge.textContent = STATUS_TH[sc.status] || sc.status;
                sideBadge.className = "badge " + (
                  sc.status === "completed" ? "green"
                  : sc.status === "failed" ? "red"
                  : "orange"
                );
              }
            }
          }
        }

        // Prioritized activity log (active -> failed -> latest completed; never floods with pending rows)
        const notes = document.getElementById("render-notes");
        if (notes && state && Array.isArray(state.scene_notes)) {
          const items = state.scene_notes.filter((n) => n && n.status !== "generating").slice(0, 4);
          if (items.length) {
            notes.hidden = false;
            notes.replaceChildren(...items.map((n) => {
              const li = document.createElement("li");
              li.className = "is-" + (n.status || "pending");
              li.textContent = typeof n === "string" ? n : (n.note || n.text || "");
              return li;
            }));
          } else {
            notes.hidden = true;
          }
        }

        if (cancelled || (sawActive && status === "draft")) {
          clearInterval(timer);
          clearInterval(clockTimer);
          window.location.reload();
          return;
        }

        if (activeNow) {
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
            : activeNow ? "orange"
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
          clearInterval(timer);
          clearInterval(clockTimer);
          window.location.reload();
          return;
        }

        const done = payload.progress === 100 || isDoneStatus(status);
        if (!done) return;

        clearInterval(timer);
        clearInterval(clockTimer);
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
      clockTimer = setInterval(tickClock, 1000);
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
    if (safeLabel) {
      safeLabel.classList.toggle("hidden", !visible);
      safeLabel.style.display = visible ? "" : "none";
    }

    if (safeToggle) {
      const isTh = document.documentElement.lang === "th";
      safeToggle.disabled = !allowed;
      safeToggle.setAttribute("aria-disabled", String(!allowed));
      safeToggle.setAttribute("aria-pressed", String(visible));
      safeToggle.classList.toggle("active", visible);
      safeToggle.textContent = isTh ? (visible ? "ซ่อนกรอบ" : "กรอบ Safe") : (visible ? "Hide Safe" : "Safe Frame");
      safeToggle.title = isTh
        ? (allowed ? "สลับการแสดงกรอบ Safe Zone (9:16)" : "Safe Zone ใช้ได้เฉพาะสัดส่วน 9:16")
        : (allowed ? "Toggle 9:16 safe zone guide" : "Safe zone is only available in 9:16");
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
      const exactSrc = renderedVideos[ratio] || "";
      if (video && !exactSrc) {
        const toast = document.getElementById("preview-ratio-toast") || (() => {
          const el = document.createElement("div");
          el.id = "preview-ratio-toast";
          el.className = "tiny muted";
          el.style.cssText = "text-align:center;margin-top:6px;color:#f59e0b;font-weight:600";
          frame.parentElement && frame.parentElement.insertBefore(el, frame.nextSibling);
          return el;
        })();
        toast.textContent = `ยังไม่ได้เรนเดอร์สัดส่วน ${ratio} — กำลังแสดงคลิปที่มีอยู่แทน`;
      } else {
        const oldToast = document.getElementById("preview-ratio-toast");
        if (oldToast) oldToast.textContent = "";
      }
      const targetSrc = exactSrc || renderedVideos["9:16"] || renderedVideos["16:9"] || renderedVideos["4:5"] || "";
      if (!video || !targetSrc) return;

      const targetAbs = resolveUrl(targetSrc);
      const currentAbs = video.currentSrc || resolveUrl(video.getAttribute("src") || "");
      if (currentAbs === targetAbs) return;

      const wasPlaying = !video.paused && !video.ended;
      const curTime = video.currentTime || 0;

      if (video.__ratioMetaHandler) {
        video.removeEventListener("loadedmetadata", video.__ratioMetaHandler);
        video.__ratioMetaHandler = null;
      }

      const onLoadedMetadata = () => {
        video.__ratioMetaHandler = null;
        if (curTime > 0 && Number.isFinite(video.duration) && video.duration > 0) {
          video.currentTime = Math.min(curTime, Math.max(0, video.duration - 0.05));
        }
        const speedSel = document.getElementById("preview-speed");
        if (speedSel) {
          const rate = Number(speedSel.value);
          if (Number.isFinite(rate) && rate > 0) video.playbackRate = rate;
        }
        if (wasPlaying) {
          video.play().catch(() => {});
        }
      };

      video.__ratioMetaHandler = onLoadedMetadata;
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

  /* ── Toasts ──────────────────────────────────────────────────────────── */
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  document.querySelectorAll("#toast-stack .flash").forEach((toast, index) => {
    const close = document.createElement("button");
    close.type = "button";
    close.className = "toast-close";
    close.setAttribute("aria-label", "ปิดการแจ้งเตือน");
    close.textContent = "×";
    toast.appendChild(close);
    let hideTimer = 0;
    const dismiss = () => {
      clearTimeout(hideTimer);
      toast.classList.add("is-leaving");
      setTimeout(() => toast.remove(), reducedMotion ? 0 : 220);
    };
    const arm = () => {
      // Errors/warnings linger longer so they can be read.
      const ms = toast.classList.contains("danger") ? 12000 : toast.classList.contains("warn") ? 9000 : 6000;
      hideTimer = setTimeout(dismiss, ms + index * 600);
    };
    close.addEventListener("click", dismiss);
    toast.addEventListener("mouseenter", () => clearTimeout(hideTimer));
    toast.addEventListener("mouseleave", arm);
    toast.addEventListener("focusin", () => clearTimeout(hideTimer));
    arm();
  });

  /* ── Confirm modal (data-confirm) ────────────────────────────────────── */
  let modalOpen = false;

  function confirmDialog({ message, tone, title }) {
    return new Promise((resolve) => {
      modalOpen = true;
      const opener = document.activeElement;
      const backdrop = document.createElement("div");
      backdrop.className = "modal-backdrop";
      const dialog = document.createElement("div");
      dialog.className = "modal";
      dialog.setAttribute("role", "alertdialog");
      dialog.setAttribute("aria-modal", "true");
      dialog.setAttribute("aria-labelledby", "modal-title");
      dialog.setAttribute("aria-describedby", "modal-msg");
      const h = document.createElement("h2");
      h.id = "modal-title";
      h.textContent = title || "ยืนยันการทำรายการ";
      const p = document.createElement("p");
      p.id = "modal-msg";
      p.textContent = message;
      const actions = document.createElement("div");
      actions.className = "modal-actions";
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "btn-ios-quiet";
      cancel.textContent = "ยกเลิก";
      const ok = document.createElement("button");
      ok.type = "button";
      ok.className = tone === "danger" ? "btn-danger-solid" : "btn-ios-primary";
      ok.textContent = "ยืนยัน";
      actions.append(cancel, ok);
      dialog.append(h, p, actions);
      backdrop.appendChild(dialog);
      document.body.appendChild(backdrop);
      document.body.classList.add("modal-open");
      (tone === "danger" ? cancel : ok).focus();

      const close = (result) => {
        document.removeEventListener("keydown", onKey, true);
        backdrop.remove();
        document.body.classList.remove("modal-open");
        modalOpen = false;
        if (opener && typeof opener.focus === "function") opener.focus();
        resolve(result);
      };
      const onKey = (event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          close(false);
        } else if (event.key === "Tab") {
          const items = [cancel, ok];
          const idx = items.indexOf(document.activeElement);
          event.preventDefault();
          const next = event.shiftKey ? (idx <= 0 ? items.length - 1 : idx - 1) : (idx + 1) % items.length;
          items[next].focus();
        }
      };
      document.addEventListener("keydown", onKey, true);
      cancel.addEventListener("click", () => close(false));
      ok.addEventListener("click", () => close(true));
      backdrop.addEventListener("mousedown", (event) => {
        if (event.target === backdrop) close(false);
      });
    });
  }

  /* ── Form submit: confirm, double-submit guard, loading state ────────── */
  const confirmedForms = new WeakSet();

  function clearLoading() {
    document.querySelectorAll("form[data-submitting]").forEach((form) => {
      delete form.dataset.submitting;
      form.removeAttribute("aria-busy");
    });
    document.querySelectorAll(".is-loading").forEach((el) => {
      el.classList.remove("is-loading");
      el.removeAttribute("aria-disabled");
    });
  }
  window.addEventListener("pageshow", clearLoading);

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || event.defaultPrevented) return;
    const submitter = event.submitter || null;
    const owner = (submitter && submitter.dataset.confirm) ? submitter : (form.dataset.confirm ? form : null);

    if (owner && !confirmedForms.has(form)) {
      event.preventDefault();
      if (modalOpen) return;
      confirmDialog({
        message: owner.dataset.confirm,
        tone: owner.dataset.confirmTone || (owner.classList.contains("btn-ios-danger") || owner.classList.contains("btn-danger-solid") ? "danger" : ""),
        title: owner.dataset.confirmTitle,
      }).then((yes) => {
        if (!yes) return;
        confirmedForms.add(form);
        if (typeof form.requestSubmit === "function") {
          form.requestSubmit(submitter && submitter.form === form ? submitter : undefined);
        } else {
          form.submit();
        }
      });
      return;
    }
    confirmedForms.delete(form);

    if (form.dataset.submitting === "1") {
      event.preventDefault();
      return;
    }
    form.dataset.submitting = "1";
    form.setAttribute("aria-busy", "true");
    if (submitter && !form.hasAttribute("data-no-loading")) {
      // Defer so the submitter's name/value/formaction are still part of the submission.
      setTimeout(() => {
        submitter.classList.add("is-loading");
        submitter.setAttribute("aria-disabled", "true");
      }, 0);
    }
  });

  /* ── Lazy media defaults ─────────────────────────────────────────────── */
  const saveData = !!(navigator.connection && navigator.connection.saveData) ||
    window.matchMedia("(prefers-reduced-data: reduce)").matches;
  document.querySelectorAll("video").forEach((v) => {
    if (saveData) v.preload = "none";
    else if (!v.getAttribute("preload")) v.preload = "metadata";
  });
  document.querySelectorAll("img:not([loading])").forEach((img) => {
    img.loading = "lazy";
    img.decoding = "async";
  });

  /* ── Dark Mode Studio Theme Toggle (#nav-theme-toggle) ──────────────── */
  const themeBtn = document.getElementById("nav-theme-toggle");
  const themeMeta = document.querySelector('meta[name="theme-color"]');

  function syncThemeUI() {
    const isDark = document.documentElement.dataset.theme === "dark";
    const isTh = document.documentElement.lang === "th";
    if (themeBtn) {
      themeBtn.innerHTML = isDark
        ? '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>'
        : '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
      themeBtn.setAttribute("aria-pressed", String(isDark));
      themeBtn.title = isTh ? (isDark ? "สลับเป็นโหมดสว่าง" : "สลับเป็นโหมดมืด") : (isDark ? "Switch to light mode" : "Switch to dark mode");
    }
    if (themeMeta) {
      themeMeta.setAttribute("content", isDark ? "#09090b" : "#fafafa");
    }
  }
  syncThemeUI();
  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      document.documentElement.dataset.theme = next;
      try {
        localStorage.setItem("studio_theme", next);
      } catch (_err) {
        // Ignore storage errors in private mode.
      }
      syncThemeUI();
    });
  }

  /* ── Live Colab GPU Status Pill (#nav-colab-pill) ────────────────────── */
  const colabPill = document.getElementById("nav-colab-pill");
  if (colabPill) {
    let colabFetching = false;
    async function refreshColabStatus() {
      if (colabFetching || document.hidden) return;
      colabFetching = true;
      try {
        const res = await fetch("/api/colab/live-status", {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
        });
        if (!res.ok) return;
        const data = await res.json().catch(() => null);
        if (!data || typeof data !== "object") return;
        if (data.online) {
          const info = String(data.gpu_info || "");
          const rawTier = String(data.gpu_tier || "").trim();
          let tier = rawTier;
          if (!tier || tier.length > 13) {
            const prefix = /cluster|2x/i.test(rawTier) ? "2x " : (/vast/i.test(rawTier) ? "Vast " : (/colab/i.test(rawTier) ? "Colab " : ""));
            const chip = /5090/i.test(info + " " + rawTier) ? "5090"
              : (/4090/i.test(info + " " + rawTier) ? "4090"
              : (/H100/i.test(info + " " + rawTier) ? "H100"
              : (/A100/i.test(info + " " + rawTier) ? "A100"
              : (/L4/i.test(info + " " + rawTier) ? "L4"
              : (/T4/i.test(info + " " + rawTier) ? "T4" : "GPU")))));
            tier = `${prefix}${chip}`.trim();
          }
          const dot = document.createElement("span");
          dot.className = "status-dot";
          dot.setAttribute("aria-hidden", "true");
          colabPill.replaceChildren(dot, document.createTextNode(tier));
          colabPill.classList.add("is-online");
          colabPill.classList.remove("is-offline");
          const parts = [data.node_name || "Colab GPU"];
          if (info) parts.push(info);
          if (data.vram_total_mb) {
            parts.push(`VRAM ${data.vram_used_mb ?? 0}/${data.vram_total_mb} MB`);
          }
          if (data.worker_version) parts.push(`v${data.worker_version}`);
          colabPill.title = parts.join(" · ");
        } else {
          colabPill.innerHTML = '<span class="status-dot" aria-hidden="true"></span>Colab';
          colabPill.classList.remove("is-online");
          colabPill.classList.add("is-offline");
          colabPill.title = data.status ? `Colab GPU: ${data.status}` : "Colab GPU Offline";
        }
      } catch (_err) {
        // Fail silently when offline or endpoint unavailable.
      } finally {
        colabFetching = false;
      }
    }
    refreshColabStatus();
    setInterval(refreshColabStatus, 30000);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refreshColabStatus();
    });
  }

  /* ── Pro Preview Player: Timecode, Speed, Fullscreen, Keys & Live Subs ─ */
  const previewVideo = document.getElementById("preview-video");
  const timecodeEl = document.getElementById("preview-timecode");
  const speedEl = document.getElementById("preview-speed");
  const fsBtn = document.getElementById("preview-fs");
  const liveSubBtn = document.getElementById("toggle-live-sub");
  const liveSubOverlay = document.getElementById("live-sub-overlay");

  function formatTimecode(sec) {
    if (!Number.isFinite(sec) || sec < 0) return "00:00";
    const total = Math.floor(sec);
    const m = Math.floor(total / 60);
    const s = total % 60;
    return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
  }

  let subtitleCues = [];
  if (frame && frame.dataset.cues) {
    try {
      const raw = JSON.parse(frame.dataset.cues);
      if (Array.isArray(raw)) {
        let cursor = 0;
        subtitleCues = raw.map((item) => {
          const dur = Math.max(0.5, Number(item && item.dur) || 0);
          const start = cursor;
          cursor += dur;
          return { start, end: cursor, text: String((item && item.text) || "").trim() };
        });
      }
    } catch (_err) {
      subtitleCues = [];
    }
  }

  function updateLiveSubtitle() {
    if (!liveSubOverlay || !subtitleCues.length) return;
    if (liveSubOverlay.style.display === "none" || !liveSubOverlay.style.display) return;
    const t = previewVideo ? (previewVideo.currentTime || 0) : 0;
    let active = subtitleCues.find((c) => t >= c.start && t < c.end);
    if (!active && t >= subtitleCues[subtitleCues.length - 1].start) {
      active = subtitleCues[subtitleCues.length - 1];
    }
    const target = liveSubOverlay.querySelector("span") || liveSubOverlay;
    if (active && active.text) {
      target.textContent = active.text;
      target.style.visibility = "visible";
    } else {
      target.textContent = "";
      target.style.visibility = "hidden";
    }
  }

  function updateTimecode() {
    if (!timecodeEl || !previewVideo) return;
    timecodeEl.textContent =
      formatTimecode(previewVideo.currentTime) + " / " + formatTimecode(previewVideo.duration);
  }

  function toggleFullscreen() {
    const target = previewVideo || frame;
    if (!target) return;
    try {
      if (document.fullscreenElement) {
        document.exitFullscreen().catch(() => {});
      } else if (typeof target.requestFullscreen === "function") {
        target.requestFullscreen().catch(() => {});
      } else if (typeof target.webkitEnterFullscreen === "function") {
        target.webkitEnterFullscreen();
      } else if (typeof target.webkitRequestFullscreen === "function") {
        target.webkitRequestFullscreen();
      }
    } catch (_err) {
      // Ignore fullscreen restrictions.
    }
  }

  if (previewVideo) {
    previewVideo.addEventListener("loadedmetadata", () => {
      updateTimecode();
      updateLiveSubtitle();
    });
    previewVideo.addEventListener("durationchange", updateTimecode);
    previewVideo.addEventListener("timeupdate", () => {
      updateTimecode();
      updateLiveSubtitle();
    });
    previewVideo.addEventListener("seeked", () => {
      updateTimecode();
      updateLiveSubtitle();
    });
    updateTimecode();
  }

  if (speedEl && previewVideo) {
    speedEl.addEventListener("change", () => {
      const rate = Number(speedEl.value);
      if (Number.isFinite(rate) && rate > 0) {
        previewVideo.playbackRate = rate;
      }
    });
  }

  if (fsBtn) {
    fsBtn.addEventListener("click", toggleFullscreen);
  }

  if (liveSubBtn && liveSubOverlay) {
    liveSubBtn.addEventListener("click", () => {
      const show = liveSubOverlay.style.display === "none" || !liveSubOverlay.style.display;
      liveSubOverlay.style.display = show ? "block" : "none";
      liveSubBtn.setAttribute("aria-pressed", show ? "true" : "false");
      liveSubBtn.classList.toggle("active", show);
      if (show) updateLiveSubtitle();
    });
  }

  if (previewVideo) {
    document.addEventListener("keydown", (event) => {
      const lb = document.getElementById("ds-lightbox");
      if (modalOpen || (lb && !lb.hidden) || event.ctrlKey || event.metaKey || event.altKey) return;
      const el = document.activeElement;
      if (
        el &&
        (el.tagName === "INPUT" ||
          el.tagName === "TEXTAREA" ||
          el.tagName === "SELECT" ||
          el.isContentEditable)
      ) {
        return;
      }
      if (event.code === "Space") {
        event.preventDefault();
        if (previewVideo.paused) previewVideo.play().catch(() => {});
        else previewVideo.pause();
      } else if (event.code === "ArrowLeft") {
        event.preventDefault();
        previewVideo.currentTime = Math.max(0, (previewVideo.currentTime || 0) - 5);
      } else if (event.code === "ArrowRight") {
        event.preventDefault();
        const dur = Number.isFinite(previewVideo.duration) ? previewVideo.duration : Infinity;
        previewVideo.currentTime = Math.min(dur, (previewVideo.currentTime || 0) + 5);
      } else if (event.code === "KeyM") {
        previewVideo.muted = !previewVideo.muted;
      } else if (event.code === "KeyF") {
        toggleFullscreen();
      }
    });
  }

  /* ── Per-Scene Voice Preview ─────────────────────────────────────────── */
  document.querySelectorAll(".btn-voice-preview").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const url = btn.dataset.url;
      const csrf = btn.dataset.csrf || "";
      const sid = btn.dataset.scene;
      const audio = document.getElementById(`voice-audio-${sid}`);
      const meta = document.getElementById(`voice-meta-${sid}`);
      if (!url) return;
      const orig = btn.textContent;
      btn.disabled = true;
      btn.textContent = "กำลังสร้างเสียง...";
      if (meta) meta.textContent = "";
      try {
        const fd = new FormData();
        fd.append("csrf", csrf);
        const res = await fetch(url, { method: "POST", body: fd, credentials: "same-origin" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          if (meta) meta.textContent = `ไม่สำเร็จ: ${data.error || "สร้างเสียงไม่สำเร็จ"}`;
          return;
        }
        if (audio) {
          audio.src = data.audio_url;
          audio.style.display = "inline-block";
          audio.play().catch(() => {});
        }
        if (meta) meta.textContent = `${data.provider_label || data.provider || "tts"} · ${data.duration_s || 0}s`;
      } catch (_err) {
        if (meta) meta.textContent = "เชื่อมต่อไม่สำเร็จ";
      } finally {
        btn.disabled = false;
        btn.textContent = orig;
      }
    });
  });

  /* ── Drag-and-Drop Scene Reorder ─────────────────────────────────────── */
  const sortable = document.getElementById("scene-sortable");
  if (sortable) {
    const closestEl = (node, sel) => {
      const el = node instanceof Element ? node : (node && node.parentElement);
      return el ? el.closest(sel) : null;
    };
    let dragged = null;
    sortable.addEventListener("dragstart", (e) => {
      const item = closestEl(e.target, ".scene-link[data-scene-id]");
      if (!item) return;
      dragged = item;
      item.style.opacity = "0.5";
      e.dataTransfer.effectAllowed = "move";
    });
    sortable.addEventListener("dragend", () => {
      if (dragged) dragged.style.opacity = "";
      dragged = null;
    });
    sortable.addEventListener("dragover", (e) => {
      e.preventDefault();
      const target = closestEl(e.target, ".scene-link[data-scene-id]");
      if (!dragged || !target || target === dragged) return;
      const rect = target.getBoundingClientRect();
      const after = (e.clientY - rect.top) > rect.height / 2;
      sortable.insertBefore(dragged, after ? target.nextSibling : target);
    });
    sortable.addEventListener("drop", async (e) => {
      e.preventDefault();
      if (!dragged) return;
      const ep = sortable.dataset.episode;
      const csrf = sortable.dataset.csrf || "";
      const order = Array.from(sortable.querySelectorAll(".scene-link[data-scene-id]"))
        .map((el) => Number(el.dataset.sceneId))
        .filter((n) => Number.isFinite(n) && n > 0);
      if (!ep || order.length < 2) return;
      try {
        const res = await fetch(`/studio/episodes/${ep}/scenes/reorder`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({ csrf, order }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
          window.location.reload();
        } else {
          window.location.reload();
        }
      } catch (_err) {
        window.location.reload();
      }
    });
  }

  /* ── Per-Scene Re-Gen Voice & Re-Mix (.js-regen-voice-form) ──────────── */
  document.querySelectorAll(".js-regen-voice-form").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const sid = form.dataset.scene;
      const btn = form.querySelector('button[type="submit"]');
      const meta = document.getElementById(`regen-voice-meta-${sid}`);
      const audio = document.getElementById(`voice-audio-${sid}`);
      const video = document.getElementById(`scene-video-${sid}`);
      const isTh = document.documentElement.lang === "th";
      const orig = btn ? btn.textContent : "";
      if (btn) {
        btn.disabled = true;
        btn.textContent = isTh ? "กำลังเจนเสียง..." : "Generating...";
      }
      if (meta) meta.textContent = "";
      try {
        const fd = new FormData(form);
        const dlgEl = document.getElementById(`dlg-${sid}`);
        if (dlgEl && dlgEl.value) fd.set("dialogue_text", dlgEl.value);
        const spkEl = document.getElementById(`spk-${sid}`);
        if (spkEl && spkEl.value) fd.set("speaker_character_id", spkEl.value);
        const res = await fetch(form.action, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
          credentials: "same-origin",
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          if (meta) meta.textContent = data.error || (isTh ? "สร้างเสียงไม่สำเร็จ" : "Voice generation failed");
          return;
        }
        const bust = `?v=${Date.now()}`;
        if (audio && data.audio_url) {
          audio.src = data.audio_url.includes("?") ? data.audio_url : data.audio_url + bust;
          audio.style.display = "inline-block";
          audio.play().catch(() => {});
        }
        if (video && data.clip_url) {
          video.src = data.clip_url.includes("?") ? data.clip_url : data.clip_url + bust;
          video.load();
        }
        if (meta) {
          const prov = data.provider_label || data.provider || "tts";
          const dur = data.duration_s ? ` · ${data.duration_s}s` : "";
          const mix = data.remixed ? (isTh ? " · ใส่คลิปแล้ว" : " · remixed") : "";
          meta.textContent = `${prov}${dur}${mix}`;
        }
      } catch (_err) {
        if (meta) meta.textContent = isTh ? "เชื่อมต่อไม่สำเร็จ" : "Connection error";
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = orig;
        }
      }
    });
  });

  /* ── Multi-Frame Storyboard Generator & Strip (.btn-gen-storyboard-img) ── */
  const escHtml = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function renderSbStrip(sid, frames) {
    const strip = document.getElementById(`sb-strip-${sid}`);
    if (!strip) return;
    if (!frames || !frames.length) {
      strip.style.display = "none";
      strip.innerHTML = "";
      return;
    }
    const isTh = document.documentElement.lang === "th";
    strip.style.display = "grid";
    strip.innerHTML = frames.map((fr) => {
      const lbl = escHtml(isTh ? (fr.label_th || `เฟรม ${fr.slot}`) : (fr.label_en || `Frame ${fr.slot}`));
      const thumbUrl = escHtml(fr.thumb_url || fr.url || "");
      const fullUrl = escHtml(fr.url || "");
      const slotNum = Number(fr.slot) || 1;
      const heroCtrl = slotNum > 1
        ? `<button type="button" class="btn-ios-quiet btn-small btn-sb-primary" data-slot="${slotNum}" style="font-size:10.5px;padding:3px 7px">${isTh ? "ตั้งเป็นหลัก" : "Set Hero"}</button>`
        : `<span class="tiny" style="color:var(--ios-green);font-weight:600">${isTh ? "เฟรมหลัก" : "Hero"}</span>`;
      return `
        <div class="sc-sb-card">
          <div class="sc-sb-thumb-wrap">
            <img src="${thumbUrl}" data-zoom-src="${fullUrl}" data-zoomable alt="${lbl}" loading="lazy" decoding="async">
            <span class="sc-sb-badge">${lbl}</span>
          </div>
          <div class="sc-sb-actions">
            <button type="button" class="btn-ios-quiet btn-small btn-sb-regen" data-slot="${slotNum}" style="font-size:10.5px;padding:3px 7px">${isTh ? "เจนซ้ำ" : "Regen"}</button>
            ${heroCtrl}
          </div>
        </div>`;
    }).join("");
  }

  async function runStoryboardGen({ url, csrf, sid, aspectRatio, frameCount, slot, triggerBtn }) {
    const meta = document.getElementById(`sb-meta-${sid}`);
    if (!url) return;
    const orig = triggerBtn ? triggerBtn.textContent : "";
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = slot ? `เจนเฟรม ${slot}...` : (Number(frameCount) >= 2 ? `กำลังเจน ${frameCount} เฟรม (${aspectRatio})...` : `กำลังเจน (${aspectRatio})...`);
    }
    if (meta) meta.textContent = "";
    try {
      const fd = new FormData();
      fd.append("csrf", csrf);
      fd.append("aspect_ratio", aspectRatio || "9:16");
      fd.append("frame_count", String(frameCount || 1));
      if (slot) fd.append("slot", String(slot));
      const res = await fetch(url, { method: "POST", body: fd, credentials: "same-origin" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        if (meta) meta.textContent = `ไม่สำเร็จ: ${data.error || "สร้างภาพไม่สำเร็จ"}`;
        return;
      }
      if (data.frames) renderSbStrip(sid, data.frames);
      if (meta) meta.textContent = `สร้างแล้ว ${(data.generated_slots || []).length || 1} เฟรม (${data.aspect_ratio || aspectRatio})`;
    } catch (_err) {
      if (meta) meta.textContent = "เชื่อมต่อไม่สำเร็จ";
    } finally {
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = orig;
      }
    }
  }

  document.querySelectorAll(".btn-gen-storyboard-img").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sid = btn.dataset.scene;
      const arEl = document.getElementById(`sb-ar-${sid}`);
      const cntEl = document.getElementById(`sb-cnt-${sid}`);
      runStoryboardGen({
        url: btn.dataset.url,
        csrf: btn.dataset.csrf || "",
        sid,
        aspectRatio: arEl ? arEl.value : "9:16",
        frameCount: cntEl ? Number(cntEl.value || 1) : 1,
        slot: 0,
        triggerBtn: btn,
      });
    });
  });

  document.addEventListener("click", async (e) => {
    const regenBtn = e.target instanceof Element ? e.target.closest(".btn-sb-regen") : null;
    if (regenBtn) {
      const strip = regenBtn.closest(".sc-sb-strip");
      if (!strip) return;
      const sid = strip.dataset.scene;
      const arEl = document.getElementById(`sb-ar-${sid}`);
      runStoryboardGen({
        url: strip.dataset.url,
        csrf: strip.dataset.csrf || "",
        sid,
        aspectRatio: arEl ? arEl.value : "9:16",
        frameCount: 1,
        slot: Number(regenBtn.dataset.slot || 1),
        triggerBtn: regenBtn,
      });
      return;
    }
    const primBtn = e.target instanceof Element ? e.target.closest(".btn-sb-primary") : null;
    if (primBtn) {
      const strip = primBtn.closest(".sc-sb-strip");
      if (!strip) return;
      const sid = strip.dataset.scene;
      const meta = document.getElementById(`sb-meta-${sid}`);
      primBtn.disabled = true;
      try {
        const fd = new FormData();
        fd.append("csrf", strip.dataset.csrf || "");
        fd.append("slot", primBtn.dataset.slot || "2");
        const res = await fetch(strip.dataset.primaryUrl, { method: "POST", body: fd, credentials: "same-origin" });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok && data.frames) {
          renderSbStrip(sid, data.frames);
          if (meta) meta.textContent = "สลับเฟรมหลักแล้ว";
        } else if (meta) {
          meta.textContent = `ไม่สำเร็จ: ${data.error || "สลับเฟรมหลักไม่สำเร็จ"}`;
        }
      } catch (_err) {
        if (meta) meta.textContent = "เชื่อมต่อไม่สำเร็จ";
      } finally {
        primBtn.disabled = false;
      }
    }
  });

  /* ── Desktop Grouped Settings Popover & Native Mobile iOS Bottom Sheet ── */
  const settingsBtn = document.getElementById("nav-settings-btn");
  const settingsMenu = document.getElementById("nav-settings-menu");
  if (settingsBtn && settingsMenu) {
    const setMenuOpen = (open) => {
      settingsMenu.hidden = !open;
      settingsBtn.setAttribute("aria-expanded", String(open));
    };
    settingsBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      setMenuOpen(settingsMenu.hidden);
    });
    document.addEventListener("click", (e) => {
      if (!settingsMenu.hidden && !settingsMenu.contains(e.target) && e.target !== settingsBtn) {
        setMenuOpen(false);
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !settingsMenu.hidden) {
        setMenuOpen(false);
        settingsBtn.focus();
      }
    });
  }

  const moreBtn = document.getElementById("tab-more-btn");
  const sheet = document.getElementById("ios-more-sheet");
  const sheetBackdrop = document.getElementById("ios-sheet-backdrop");
  const sheetClose = document.getElementById("ios-sheet-close");
  const sheetThemeBtn = document.getElementById("sheet-theme-toggle");
  if (moreBtn && sheet && sheetBackdrop) {
    const setSheetOpen = (open) => {
      sheet.hidden = !open;
      sheetBackdrop.hidden = !open;
      moreBtn.setAttribute("aria-expanded", String(open));
      document.body.classList.toggle("modal-open", open);
    };
    moreBtn.addEventListener("click", () => setSheetOpen(sheet.hidden));
    sheetBackdrop.addEventListener("click", () => setSheetOpen(false));
    if (sheetClose) sheetClose.addEventListener("click", () => setSheetOpen(false));
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !sheet.hidden) setSheetOpen(false);
    });
    if (sheetThemeBtn) {
      sheetThemeBtn.addEventListener("click", () => {
        const navTheme = document.getElementById("nav-theme-toggle");
        if (navTheme) navTheme.click();
        setSheetOpen(false);
      });
    }
  }

  /* ── Visual Workflow Canvas (View Switch, Drag Assets & Edges) ───────── */
  const wfPanel = document.getElementById("visual-workflow-panel");
  const wfListBtn = document.getElementById("wf-view-list");
  const wfCanvasBtn = document.getElementById("wf-view-canvas");
  const studioGrid = document.querySelector(".studio");
  if (wfPanel && wfListBtn && wfCanvasBtn) {
    const setMode = (isCanvas) => {
      wfPanel.hidden = !isCanvas;
      if (studioGrid) studioGrid.style.display = isCanvas ? "none" : "";
      wfListBtn.classList.toggle("active", !isCanvas);
      wfCanvasBtn.classList.toggle("active", isCanvas);
      wfListBtn.setAttribute("aria-selected", String(!isCanvas));
      wfCanvasBtn.setAttribute("aria-selected", String(isCanvas));
    };
    wfListBtn.addEventListener("click", () => setMode(false));
    wfCanvasBtn.addEventListener("click", () => setMode(true));

    const track = document.getElementById("wf-canvas-track");
    const statusBadge = document.getElementById("wf-save-status");
    const avgScoreBadge = document.getElementById("wf-avg-score");
    const TRANS_CYCLE = [
      { key: "last_frame_chain", label: "Chain →", cls: "is-blue" },
      { key: "crossfade", label: "Fade →", cls: "is-purple" },
      { key: "hard_cut", label: "Cut →", cls: "is-gray" },
    ];

    let saveTimer = null;
    const isThLang = () => document.documentElement.lang === "th";
    const persistGraph = () => {
      if (!track) return;
      clearTimeout(saveTimer);
      if (statusBadge) statusBadge.textContent = isThLang() ? "กำลังบันทึก..." : "Saving...";
      saveTimer = setTimeout(async () => {
        const ep = wfPanel.dataset.episode;
        const csrf = wfPanel.dataset.csrf || "";
        const nodes = Array.from(track.querySelectorAll(".wf-node-card")).map((card) => ({
          scene_id: Number(card.dataset.sceneId),
          character_id: card.dataset.charId ? Number(card.dataset.charId) : null,
          location_id: card.dataset.locId || "",
          ref_slot: (card.querySelector(".wf-ref-select") || {}).value || "auto",
          transition_to_next: card.dataset.transition || "last_frame_chain",
        }));
        try {
          const res = await fetch(`/studio/episodes/${ep}/workflow-graph`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            credentials: "same-origin",
            body: JSON.stringify({ csrf, nodes }),
          });
          const data = await res.json().catch(() => ({}));
          if (res.ok && data.ok && data.graph) {
            if (statusBadge) statusBadge.textContent = isThLang() ? "บันทึกแล้ว" : "Saved";
            if (avgScoreBadge) avgScoreBadge.textContent = `Consistency ${data.graph.avg_consistency}%`;
            const scoreMap = {};
            (data.graph.nodes || []).forEach((n) => { scoreMap[n.scene_id] = n.consistency_score; });
            track.querySelectorAll(".wf-node-card").forEach((card) => {
              const sc = scoreMap[Number(card.dataset.sceneId)];
              const el = card.querySelector(".wf-node-score");
              if (el && sc !== undefined) el.textContent = `${sc}%`;
            });
          } else if (statusBadge) {
            statusBadge.textContent = isThLang() ? "บันทึกไม่สำเร็จ" : "Save failed";
          }
        } catch (_err) {
          if (statusBadge) statusBadge.textContent = isThLang() ? "เชื่อมต่อไม่สำเร็จ" : "Connection error";
        }
      }, 280);
    };

    // Asset dock drag
    let dragPayload = null;
    wfPanel.querySelectorAll(".wf-asset-pill").forEach((pill) => {
      pill.addEventListener("dragstart", (e) => {
        dragPayload = {
          kind: "asset",
          type: pill.dataset.assetType,
          id: pill.dataset.assetId,
          name: pill.dataset.assetName,
        };
        e.dataTransfer.effectAllowed = "copy";
      });
      pill.addEventListener("dragend", () => { dragPayload = null; });
    });

    // Scene card drag/drop (reorder OR receive character/location drop)
    if (track) {
      const closestWf = (node, sel) => {
        const el = node instanceof Element ? node : (node && node.parentElement);
        return el ? el.closest(sel) : null;
      };
      let dragWrap = null;
      track.addEventListener("dragstart", (e) => {
        const card = closestWf(e.target, ".wf-node-card");
        if (!card) return;
        dragWrap = card.closest(".wf-node-wrap");
        dragPayload = { kind: "node" };
        card.style.opacity = "0.55";
        e.dataTransfer.effectAllowed = "move";
      });
      track.addEventListener("dragend", (e) => {
        const card = closestWf(e.target, ".wf-node-card");
        if (card) card.style.opacity = "";
        track.querySelectorAll(".wf-drop-hot").forEach((el) => el.classList.remove("wf-drop-hot"));
        dragWrap = null;
        dragPayload = null;
      });
      track.addEventListener("dragover", (e) => {
        e.preventDefault();
        const card = closestWf(e.target, ".wf-node-card");
        if (!card) return;
        if (dragPayload && dragPayload.kind === "asset") {
          card.classList.add("wf-drop-hot");
        } else if (dragPayload && dragPayload.kind === "node" && dragWrap) {
          const targetWrap = card.closest(".wf-node-wrap");
          if (targetWrap && targetWrap !== dragWrap) {
            const rect = targetWrap.getBoundingClientRect();
            const after = (e.clientX - rect.left) > rect.width / 2;
            track.insertBefore(dragWrap, after ? targetWrap.nextSibling : targetWrap);
          }
        }
      });
      track.addEventListener("dragleave", (e) => {
        const card = closestWf(e.target, ".wf-node-card");
        if (card) card.classList.remove("wf-drop-hot");
      });
      track.addEventListener("drop", (e) => {
        e.preventDefault();
        const card = closestWf(e.target, ".wf-node-card");
        track.querySelectorAll(".wf-drop-hot").forEach((el) => el.classList.remove("wf-drop-hot"));
        if (dragPayload && dragPayload.kind === "asset" && card) {
          if (dragPayload.type === "character") {
            card.dataset.charId = dragPayload.id;
            const lbl = card.querySelector(".wf-tag-char .lbl");
            if (lbl) lbl.textContent = dragPayload.name;
          } else if (dragPayload.type === "location") {
            card.dataset.locId = dragPayload.id;
            const lbl = card.querySelector(".wf-tag-loc .lbl");
            if (lbl) lbl.textContent = dragPayload.name;
          }
          persistGraph();
        } else if (dragPayload && dragPayload.kind === "node") {
          persistGraph();
        }
      });

      // Connector transition cycle
      track.addEventListener("click", (e) => {
        const btn = closestWf(e.target, ".wf-edge-btn");
        if (!btn) return;
        const wrap = btn.closest(".wf-node-wrap");
        const card = wrap && wrap.querySelector(".wf-node-card");
        if (!card) return;
        const cur = card.dataset.transition || "last_frame_chain";
        const idx = TRANS_CYCLE.findIndex((t) => t.key === cur);
        const nxt = TRANS_CYCLE[(idx + 1) % TRANS_CYCLE.length];
        card.dataset.transition = nxt.key;
        btn.classList.remove("is-blue", "is-purple", "is-gray");
        btn.classList.add(nxt.cls);
        btn.textContent = nxt.label;
        persistGraph();
      });

      // Ref-slot select change
      track.addEventListener("change", (e) => {
        if (e.target.classList.contains("wf-ref-select")) persistGraph();
      });
    }
  }

  /* ── Copy Buttons ────────────────────────────────────────────────────── */
  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const el = document.getElementById(btn.dataset.copyTarget);
      if (!el) return;
      const orig = btn.textContent;
      const doneLbl = document.documentElement.lang === "th" ? "คัดลอกแล้ว" : "Copied";
      try {
        await navigator.clipboard.writeText(el.value || el.textContent || "");
        btn.textContent = doneLbl;
      } catch (_err) {
        if (typeof el.select === "function") {
          el.select();
          document.execCommand("copy");
          btn.textContent = doneLbl;
        } else {
          const ta = document.createElement("textarea");
          ta.value = el.textContent || "";
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.select();
          document.execCommand("copy");
          ta.remove();
          btn.textContent = doneLbl;
        }
      }
      setTimeout(() => { btn.textContent = orig; }, 1600);
    });
  });

  /* ── Modern Frosted-Glass Image Lightbox (Zoom / Pan / Swipe / Gallery) ─ */
  (function initLightbox() {
    const ZOOM_SELECTOR = [
      ".ref-slot-thumb img",
      ".char-thumb img",
      ".char-thumb",
      ".cover-preview img",
      "#series-cover-card img",
      ".loc-card img",
      ".sb-thumb img",
      "img[data-zoomable]",
    ].join(", ");

    let overlay = null;
    let stage = null;
    let imgEl = null;
    let captionEl = null;
    let countEl = null;
    let zoomLbl = null;
    let dlLink = null;
    let prevBtn = null;
    let nextBtn = null;

    let gallery = [];
    let curIdx = 0;
    let scale = 1;
    let panX = 0;
    let panY = 0;
    let dragging = false;
    let dragStartX = 0;
    let dragStartY = 0;
    let panStartX = 0;
    let panStartY = 0;
    let touchStartX = 0;
    let touchStartY = 0;

    function buildLightbox() {
      if (overlay) return;
      overlay = document.createElement("div");
      overlay.id = "ds-lightbox";
      overlay.className = "ds-lb";
      overlay.setAttribute("role", "dialog");
      overlay.setAttribute("aria-modal", "true");
      overlay.setAttribute("aria-label", "Image viewer");
      overlay.hidden = true;

      overlay.innerHTML =
        '<div class="ds-lb-top">' +
          '<div class="ds-lb-meta">' +
            '<span class="ds-lb-count" id="ds-lb-count"></span>' +
            '<span class="ds-lb-caption" id="ds-lb-caption"></span>' +
          '</div>' +
          '<div class="ds-lb-tools">' +
            '<button type="button" class="ds-lb-btn" data-lb="out" title="Zoom out" aria-label="Zoom out">−</button>' +
            '<button type="button" class="ds-lb-btn ds-lb-pct" data-lb="reset" id="ds-lb-pct" title="Reset zoom">100%</button>' +
            '<button type="button" class="ds-lb-btn" data-lb="in" title="Zoom in" aria-label="Zoom in">+</button>' +
            '<a class="ds-lb-btn ds-lb-dl" id="ds-lb-dl" download title="Download" aria-label="Download">↓</a>' +
            '<button type="button" class="ds-lb-btn ds-lb-close" data-lb="close" title="Close (Esc)" aria-label="Close">×</button>' +
          '</div>' +
        '</div>' +
        '<button type="button" class="ds-lb-nav ds-lb-prev" data-lb="prev" aria-label="Previous">‹</button>' +
        '<div class="ds-lb-stage" id="ds-lb-stage">' +
          '<img class="ds-lb-img" id="ds-lb-img" alt="" draggable="false">' +
        '</div>' +
        '<button type="button" class="ds-lb-nav ds-lb-next" data-lb="next" aria-label="Next">›</button>';

      document.body.appendChild(overlay);
      stage = overlay.querySelector("#ds-lb-stage");
      imgEl = overlay.querySelector("#ds-lb-img");
      captionEl = overlay.querySelector("#ds-lb-caption");
      countEl = overlay.querySelector("#ds-lb-count");
      zoomLbl = overlay.querySelector("#ds-lb-pct");
      dlLink = overlay.querySelector("#ds-lb-dl");
      prevBtn = overlay.querySelector(".ds-lb-prev");
      nextBtn = overlay.querySelector(".ds-lb-next");

      overlay.addEventListener("click", (e) => {
        const btn = e.target instanceof Element ? e.target.closest("[data-lb]") : null;
        if (btn) {
          const act = btn.getAttribute("data-lb");
          if (act === "close") closeLb();
          else if (act === "in") setZoom(scale + 0.5);
          else if (act === "out") setZoom(scale - 0.5);
          else if (act === "reset") setZoom(1);
          else if (act === "prev") step(-1);
          else if (act === "next") step(1);
          return;
        }
        if (e.target === overlay || e.target === stage) closeLb();
      });

      imgEl.addEventListener("dblclick", (e) => {
        e.preventDefault();
        setZoom(scale > 1.1 ? 1 : 2.2);
      });

      stage.addEventListener("wheel", (e) => {
        if (overlay.hidden) return;
        e.preventDefault();
        setZoom(scale + (e.deltaY < 0 ? 0.35 : -0.35));
      }, { passive: false });

      imgEl.addEventListener("mousedown", (e) => {
        if (scale <= 1.01) return;
        e.preventDefault();
        dragging = true;
        dragStartX = e.clientX;
        dragStartY = e.clientY;
        panStartX = panX;
        panStartY = panY;
        imgEl.classList.add("is-dragging");
      });

      window.addEventListener("mousemove", (e) => {
        if (!dragging) return;
        panX = panStartX + (e.clientX - dragStartX);
        panY = panStartY + (e.clientY - dragStartY);
        applyTransform();
      });

      window.addEventListener("mouseup", () => {
        if (!dragging) return;
        dragging = false;
        if (imgEl) imgEl.classList.remove("is-dragging");
      });

      stage.addEventListener("touchstart", (e) => {
        if (e.touches.length !== 1) return;
        touchStartX = e.touches[0].clientX;
        touchStartY = e.touches[0].clientY;
        if (scale > 1.01) {
          dragging = true;
          dragStartX = touchStartX;
          dragStartY = touchStartY;
          panStartX = panX;
          panStartY = panY;
        }
      }, { passive: true });

      stage.addEventListener("touchmove", (e) => {
        if (!dragging || e.touches.length !== 1) return;
        panX = panStartX + (e.touches[0].clientX - dragStartX);
        panY = panStartY + (e.touches[0].clientY - dragStartY);
        applyTransform();
      }, { passive: true });

      stage.addEventListener("touchend", (e) => {
        if (dragging) {
          dragging = false;
          return;
        }
        if (scale <= 1.01 && e.changedTouches.length === 1 && gallery.length > 1) {
          const dx = e.changedTouches[0].clientX - touchStartX;
          const dy = Math.abs(e.changedTouches[0].clientY - touchStartY);
          if (Math.abs(dx) > 48 && dy < 70) {
            step(dx < 0 ? 1 : -1);
          }
        }
      }, { passive: true });

      document.addEventListener("keydown", (e) => {
        if (!overlay || overlay.hidden) return;
        if (e.key === "Escape") closeLb();
        else if (e.key === "ArrowLeft") step(-1);
        else if (e.key === "ArrowRight") step(1);
        else if (e.key === "+" || e.key === "=") setZoom(scale + 0.5);
        else if (e.key === "-") setZoom(scale - 0.5);
        else if (e.key === "0") setZoom(1);
      });
    }

    function applyTransform() {
      if (!imgEl) return;
      if (scale <= 1.01) {
        scale = 1;
        panX = 0;
        panY = 0;
      }
      imgEl.style.transform = `translate3d(${panX}px, ${panY}px, 0) scale(${scale})`;
      imgEl.classList.toggle("is-zoomed", scale > 1.01);
      if (zoomLbl) zoomLbl.textContent = `${Math.round(scale * 100)}%`;
    }

    function setZoom(nextScale) {
      scale = Math.max(1, Math.min(4, Math.round(nextScale * 100) / 100));
      applyTransform();
    }

    function renderCurrent() {
      const item = gallery[curIdx];
      if (!item || !imgEl) return;
      scale = 1;
      panX = 0;
      panY = 0;
      applyTransform();
      imgEl.src = item.src;
      imgEl.alt = item.caption;
      if (captionEl) captionEl.textContent = item.caption;
      if (countEl) {
        countEl.textContent = gallery.length > 1 ? `${curIdx + 1} / ${gallery.length}` : "";
        countEl.hidden = gallery.length <= 1;
      }
      if (dlLink) dlLink.href = item.src;
      const showNav = gallery.length > 1;
      if (prevBtn) prevBtn.hidden = !showNav;
      if (nextBtn) nextBtn.hidden = !showNav;
    }

    function step(delta) {
      if (gallery.length <= 1) return;
      curIdx = (curIdx + delta + gallery.length) % gallery.length;
      renderCurrent();
    }

    function openLb(items, startIndex) {
      buildLightbox();
      gallery = items;
      curIdx = Math.max(0, Math.min(startIndex, items.length - 1));
      renderCurrent();
      overlay.hidden = false;
      requestAnimationFrame(() => overlay.classList.add("is-open"));
      document.body.classList.add("modal-open");
    }

    function closeLb() {
      if (!overlay || overlay.hidden) return;
      overlay.classList.remove("is-open");
      document.body.classList.remove("modal-open");
      setTimeout(() => {
        if (overlay && !overlay.classList.contains("is-open")) {
          overlay.hidden = true;
          if (imgEl) imgEl.src = "";
        }
      }, 180);
    }

    document.addEventListener("click", (e) => {
      const target = e.target instanceof Element ? e.target.closest(ZOOM_SELECTOR) : null;
      if (!target || target.tagName !== "IMG") return;
      if (e.target instanceof Element && e.target.closest("button, a, form.ref-slot-del")) return;
      const src = target.getAttribute("data-zoom-src") || target.currentSrc || target.getAttribute("src") || "";
      if (!src || src.startsWith("data:image/svg")) return;
      e.preventDefault();
      // Collect sibling zoomable images within the same card/panel for gallery swipe!
      const scope = target.closest("article.ios-card, details.compact-panel, #series-cover-card, section.ios-card, #nas-media-grid") || document;
      const nodes = Array.from(scope.querySelectorAll(ZOOM_SELECTOR)).filter(
        (el) => el.tagName === "IMG" && (el.getAttribute("data-zoom-src") || el.currentSrc || el.getAttribute("src")) && el.naturalWidth > 0
      );
      const unique = [];
      const seen = new Set();
      let startAt = 0;
      for (const el of nodes) {
        const s = el.getAttribute("data-zoom-src") || el.currentSrc || el.getAttribute("src");
        if (!s || seen.has(s)) continue;
        seen.add(s);
        if (el === target) startAt = unique.length;
        unique.push({ src: s, caption: el.getAttribute("alt") || el.getAttribute("title") || "" });
      }
      if (!unique.length) {
        unique.push({ src, caption: target.getAttribute("alt") || "" });
        startAt = 0;
      }
      openLb(unique, startAt);
    });
  })();
  /* ── Live Action Progress Banner for toolbar & per-scene forms ───────── */
  document.addEventListener("submit", (ev) => {
    if (ev.defaultPrevented) return;
    const form = ev.target;
    if (!form || !form.dataset || !form.dataset.progAction) return;
    const banner = document.getElementById("action-progress-banner");
    const label = document.getElementById("action-prog-label");
    const timer = document.getElementById("action-prog-timer");
    const fill = document.getElementById("action-prog-fill");
    const dot = document.getElementById("action-prog-dot");
    const killBtn = document.getElementById("action-prog-kill");
    const est = Math.max(8, Number(form.dataset.progEst || 20));
    if (banner && label && timer && fill) {
      banner.hidden = false;
      banner.style.background = "rgba(37,99,235,0.08)";
      banner.style.borderColor = "rgba(37,99,235,0.28)";
      if (dot) dot.style.background = "";
      fill.style.background = "";
      if (killBtn) {
        killBtn.hidden = true;
        killBtn.disabled = false;
        killBtn.textContent = "หยุด (Kill)";
      }
      label.textContent = form.dataset.progAction;
      banner.scrollIntoView({ behavior: "smooth", block: "nearest" });
      const started = Date.now();
      let pct = 10;
      fill.style.width = pct + "%";
      const tick = () => {
        const s = Math.floor((Date.now() - started) / 1000);
        const mm = String(Math.floor(s / 60)).padStart(2, "0");
        const ss = String(s % 60).padStart(2, "0");
        timer.textContent = `${mm}:${ss}`;
        pct = Math.min(92, Math.round(10 + 82 * (1 - Math.exp(-s / (est * 0.65)))));
        fill.style.width = pct + "%";
      };
      tick();
      if (window.__actionProgTimer) clearInterval(window.__actionProgTimer);
      window.__actionProgTimer = setInterval(tick, 1000);
    }
  });

  /* ── Poll VPS background task status (reassemble / audio / etc.) ─────── */
  (function initBgStatusPolling() {
    const progCard = document.getElementById("progress-card");
    const banner = document.getElementById("action-progress-banner");
    const epId = (banner && banner.dataset && banner.dataset.episode) || (progCard && progCard.dataset ? progCard.dataset.episode : "");
    const csrf = (banner && banner.dataset && banner.dataset.csrf) || "";
    if (!epId) return;
    const label = document.getElementById("action-prog-label");
    const timer = document.getElementById("action-prog-timer");
    const fill = document.getElementById("action-prog-fill");
    const killBtn = document.getElementById("action-prog-kill");
    const dot = document.getElementById("action-prog-dot");
    if (!banner || !label || !timer || !fill) return;
    let wasRunning = false;
    let pollTimer = null;
    const clearActionTimer = () => {
      if (window.__actionProgTimer) {
        clearInterval(window.__actionProgTimer);
        window.__actionProgTimer = null;
      }
    };
    const fmt = (sec) => `${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`;

    if (killBtn) {
      killBtn.addEventListener("click", async () => {
        if (modalOpen) return;
        const confirmed = await confirmDialog({
          title: "ยืนยันการหยุดงาน",
          message: "ต้องการหยุด (Kill) งานพื้นหลังและโปรเซส FFmpeg ของตอนนี้ทันทีหรือไม่?",
          tone: "danger",
        });
        if (!confirmed) return;
        killBtn.disabled = true;
        killBtn.textContent = "กำลังหยุด...";
        try {
          const fd = new FormData();
          fd.append("csrf", csrf);
          const r = await fetch(`/studio/episodes/${epId}/bg-kill`, {
            method: "POST",
            body: fd,
            credentials: "same-origin",
            headers: { Accept: "application/json" },
          });
          const d = await r.json().catch(() => ({}));
          if (!r.ok) {
            killBtn.disabled = false;
            killBtn.textContent = "หยุด (Kill)";
            label.textContent = (d && (d.message || d.detail || d.error)) || "ยกเลิกงานไม่สำเร็จ";
            return;
          }
          if (pollTimer) clearTimeout(pollTimer);
          clearActionTimer();
          wasRunning = false;
          killBtn.hidden = true;
          if (dot) dot.style.background = "#ef4444";
          banner.style.background = "rgba(239,68,68,0.10)";
          banner.style.borderColor = "rgba(239,68,68,0.35)";
          fill.style.width = "100%";
          fill.style.background = "#ef4444";
          label.textContent = d && d.message ? d.message : "ยกเลิกงานพื้นหลังแล้ว";
        } catch (_) {
          killBtn.disabled = false;
          killBtn.textContent = "หยุด (Kill)";
        }
      });
    }

    const poll = async () => {
      try {
        const r = await fetch(`/studio/episodes/${epId}/bg-status`, { credentials: "same-origin" });
        if (!r.ok) return;
        const d = await r.json().catch(() => null);
        if (!d || d.state === "idle") return;
        banner.hidden = false;
        label.textContent = d.label || "กำลังทำงานพื้นหลัง...";
        timer.textContent = fmt(Number(d.elapsed_s || 0));
        fill.style.width = Math.max(8, Math.min(100, Number(d.progress || 15))) + "%";
        if (d.state === "running") {
          clearActionTimer();
          wasRunning = true;
          if (killBtn) {
            killBtn.hidden = false;
            killBtn.disabled = false;
            killBtn.textContent = "หยุด (Kill)";
          }
          if (dot) dot.style.background = "";
          fill.style.background = "";
          banner.style.background = "rgba(37,99,235,0.08)";
          banner.style.borderColor = "rgba(37,99,235,0.28)";
          pollTimer = setTimeout(poll, 2500);
        } else if (d.state === "done") {
          clearActionTimer();
          if (killBtn) killBtn.hidden = true;
          if (dot) dot.style.background = "#10b981";
          fill.style.background = "#10b981";
          banner.style.background = "rgba(16,185,129,0.10)";
          banner.style.borderColor = "rgba(16,185,129,0.35)";
          if (d.message) label.textContent = `${d.label} — ${d.message}`;
          if (wasRunning) {
            wasRunning = false;
            setTimeout(() => window.location.reload(), 1200);
          }
        } else if (d.state === "cancelled") {
          clearActionTimer();
          if (killBtn) killBtn.hidden = true;
          if (dot) dot.style.background = "#f59e0b";
          fill.style.background = "#f59e0b";
          banner.style.background = "rgba(245,158,11,0.10)";
          banner.style.borderColor = "rgba(245,158,11,0.35)";
          label.textContent = `${d.label}${d.message ? " — " + d.message : ""}`;
        } else if (d.state === "error") {
          clearActionTimer();
          if (killBtn) killBtn.hidden = true;
          if (dot) dot.style.background = "#ef4444";
          fill.style.background = "#ef4444";
          banner.style.background = "rgba(239,68,68,0.10)";
          banner.style.borderColor = "rgba(239,68,68,0.35)";
          label.textContent = `${d.label}${d.message ? ": " + d.message : ""}`;
        }
      } catch (_) {}
    };
    poll();
  })();
})();
