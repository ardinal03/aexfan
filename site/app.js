(() => {
  "use strict";

  const CURVES = {
    silent: {
      name: "Silent",
      governor: "schedutil",
      boost: "AMD Boost OFF",
      points: [
        [45, 0],
        [55, 22],
        [65, 35],
        [75, 50],
        [85, 65],
      ],
    },
    balanced: {
      name: "Balanced",
      governor: "schedutil",
      boost: "AMD Boost ON",
      points: [
        [45, 0],
        [50, 25],
        [62, 42],
        [72, 62],
        [82, 82],
        [90, 100],
      ],
    },
    performance: {
      name: "Performance",
      governor: "performance",
      boost: "AMD Boost ON",
      points: [
        [40, 25],
        [45, 35],
        [58, 55],
        [70, 78],
        [80, 95],
        [86, 100],
      ],
    },
  };

  const MAX_RPM = 5500;
  const HYSTERESIS_C = 5;
  const EMERGENCY_C = 92;
  const GPU_D3_RATIO = 0.75;

  let activeProfile = "balanced";

  function interpolateCurve(points, temp) {
    if (temp <= points[0][0]) return points[0][1];
    if (temp >= points[points.length - 1][0]) return points[points.length - 1][1];
    for (let i = 0; i < points.length - 1; i++) {
      const [t0, p0] = points[i];
      const [t1, p1] = points[i + 1];
      if (temp >= t0 && temp <= t1) {
        const ratio = (temp - t0) / (t1 - t0);
        return Math.round((p0 + ratio * (p1 - p0)) * 10) / 10;
      }
    }
    return points[points.length - 1][1];
  }

  function pctToRpm(pct) {
    const units = Math.round((pct / 100) * (MAX_RPM / 100));
    return units * 100;
  }

  function renderSimulator() {
    const slider = document.getElementById("temp-slider");
    const dgpuSleep = document.getElementById("dgpu-sleep-toggle");
    const svg = document.getElementById("curve-svg");
    if (!slider || !dgpuSleep || !svg) return;

    const temp = Number(slider.value);
    const prof = CURVES[activeProfile] || CURVES.balanced;
    const isEmergency = temp >= EMERGENCY_C;
    const fan1Pct = isEmergency ? 100 : interpolateCurve(prof.points, temp);
    const fan2Pct = isEmergency
      ? 100
      : dgpuSleep.checked && fan1Pct > 0
      ? Math.round(fan1Pct * GPU_D3_RATIO * 10) / 10
      : fan1Pct;

    document.getElementById("sim-temp-val").textContent = `${temp}°C`;
    document.getElementById("out-fan1").textContent = `${Math.round(fan1Pct)}%`;
    document.getElementById("out-rpm1").textContent = `~${pctToRpm(fan1Pct).toLocaleString()} RPM`;
    document.getElementById("out-fan2").textContent = `${Math.round(fan2Pct)}%`;
    document.getElementById("out-rpm2").textContent = `~${pctToRpm(fan2Pct).toLocaleString()} RPM`;
    document.getElementById("out-gov").textContent = prof.governor;
    document.getElementById("out-boost").textContent = prof.boost;
    document.getElementById("out-state").textContent = isEmergency ? "FAILSAFE MAX" : "EC Curve";
    document.getElementById("out-hyst").textContent = isEmergency
      ? "Cools <= 75°C"
      : `Hold >= ${Math.max(35, temp - HYSTERESIS_C)}°C`;

    document.getElementById("sim-chart-title").textContent = `${prof.name} Curve · ±${HYSTERESIS_C}°C Hysteresis`;
    const badge = document.getElementById("sim-status-badge");
    badge.className = "status-badge";
    if (isEmergency) {
      badge.classList.add("danger");
      badge.textContent = "Emergency Failsafe (100%)";
    } else if (temp >= 75) {
      badge.classList.add("warn");
      badge.textContent = "Warm · Ramping";
    } else {
      badge.textContent = "Normal";
    }

    // Build SVG chart
    const W = 640;
    const H = 310;
    const padL = 48;
    const padR = 20;
    const padT = 20;
    const padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const minT = 35;
    const maxT = 100;

    const tx = (t) => padL + plotW * ((Math.max(minT, Math.min(maxT, t)) - minT) / (maxT - minT));
    const py = (p) => padT + plotH * (1 - Math.max(0, Math.min(100, p)) / 100);

    const pts1 = [[minT, prof.points[0][1]], ...prof.points, [maxT, prof.points[prof.points.length - 1][1]]];
    const linePath1 = pts1.map(([t, p], i) => `${i === 0 ? "M" : "L"}${tx(t).toFixed(1)},${py(p).toFixed(1)}`).join(" ");
    const areaPath1 = `${linePath1} L${tx(maxT).toFixed(1)},${py(0).toFixed(1)} L${tx(minT).toFixed(1)},${py(0).toFixed(1)} Z`;

    const pts2 = pts1.map(([t, p]) => [t, dgpuSleep.checked && p > 0 ? p * GPU_D3_RATIO : p]);
    const linePath2 = pts2.map(([t, p], i) => `${i === 0 ? "M" : "L"}${tx(t).toFixed(1)},${py(p).toFixed(1)}`).join(" ");

    const hystLo = tx(Math.max(minT, temp - HYSTERESIS_C));
    const hystHi = tx(temp);
    const emX = tx(EMERGENCY_C);
    const opX = tx(temp);
    const opY = py(fan1Pct);
    const opColor = isEmergency ? "#ef4444" : temp >= 75 ? "#f59e0b" : "#10b981";

    let gridSvg = "";
    for (const p of [0, 25, 50, 75, 100]) {
      const y = py(p);
      gridSvg += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(148,163,184,0.14)" stroke-width="1"/>`;
      gridSvg += `<text x="${padL - 8}" y="${y + 4}" text-anchor="end" fill="rgba(148,163,184,0.72)" font-family="JetBrains Mono, monospace" font-size="11">${p}%</text>`;
    }
    for (const t of [40, 50, 60, 70, 80, 90, 100]) {
      const x = tx(t);
      gridSvg += `<line x1="${x}" y1="${padT}" x2="${x}" y2="${H - padB}" stroke="rgba(148,163,184,0.10)" stroke-width="1"/>`;
      gridSvg += `<text x="${x}" y="${H - 12}" text-anchor="middle" fill="rgba(148,163,184,0.72)" font-family="JetBrains Mono, monospace" font-size="11">${t}°C</text>`;
    }

    const dotsSvg = prof.points
      .map(([t, p]) => `<circle cx="${tx(t).toFixed(1)}" cy="${py(p).toFixed(1)}" r="3.5" fill="#38bdf8"/>`)
      .join("");

    const dgpuLineSvg = dgpuSleep.checked
      ? `<path d="${linePath2}" fill="none" stroke="#38bdf8" stroke-width="1.8" stroke-dasharray="5 4" opacity="0.85"/>`
      : "";

    svg.innerHTML = `
      <defs>
        <linearGradient id="curveFill" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#4f8cff" stop-opacity="0.30"/>
          <stop offset="100%" stop-color="#4f8cff" stop-opacity="0.02"/>
        </linearGradient>
      </defs>
      ${gridSvg}
      <rect x="${hystLo.toFixed(1)}" y="${padT}" width="${Math.max(0, hystHi - hystLo).toFixed(1)}" height="${plotH}" fill="rgba(245,158,11,0.16)"/>
      <line x1="${emX.toFixed(1)}" y1="${padT}" x2="${emX.toFixed(1)}" y2="${H - padB}" stroke="rgba(239,68,68,0.72)" stroke-width="1.5" stroke-dasharray="5 4"/>
      <path d="${areaPath1}" fill="url(#curveFill)"/>
      <path d="${linePath1}" fill="none" stroke="#4f8cff" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round"/>
      ${dgpuLineSvg}
      ${dotsSvg}
      <circle cx="${opX.toFixed(1)}" cy="${opY.toFixed(1)}" r="10" fill="${opColor}" opacity="0.24"/>
      <circle cx="${opX.toFixed(1)}" cy="${opY.toFixed(1)}" r="5" fill="${opColor}"/>
    `;
  }

  // Profile buttons
  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeProfile = btn.dataset.profile || "balanced";
      document.querySelectorAll(".seg-btn").forEach((b) => {
        const active = b === btn;
        b.classList.toggle("active", active);
        b.setAttribute("aria-selected", String(active));
      });
      renderSimulator();
    });
  });

  const slider = document.getElementById("temp-slider");
  if (slider) slider.addEventListener("input", renderSimulator);
  const dgpuToggle = document.getElementById("dgpu-sleep-toggle");
  if (dgpuToggle) dgpuToggle.addEventListener("change", renderSimulator);
  renderSimulator();

  // Code Tabs
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      document.querySelectorAll(".tab-btn").forEach((b) => {
        const active = b === btn;
        b.classList.toggle("active", active);
        b.setAttribute("aria-selected", String(active));
      });
      document.querySelectorAll(".tab-panel").forEach((panel) => {
        panel.classList.toggle("active", panel.id === `tab-${target}`);
      });
    });
  });

  // Copy buttons
  document.querySelectorAll(".copy-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const targetId = btn.dataset.copyTarget;
      const el = targetId ? document.getElementById(targetId) : null;
      if (!el) return;
      try {
        await navigator.clipboard.writeText(el.textContent || "");
        const prev = btn.textContent;
        btn.textContent = "Copied!";
        setTimeout(() => {
          btn.textContent = prev;
        }, 1600);
      } catch (_err) {
        btn.textContent = "Select & Copy";
      }
    });
  });

  // Mobile Menu
  const menuToggle = document.getElementById("menu-toggle");
  const navLinks = document.getElementById("nav-links");
  if (menuToggle && navLinks) {
    menuToggle.addEventListener("click", () => {
      const open = navLinks.classList.toggle("open");
      menuToggle.setAttribute("aria-expanded", String(open));
    });
    navLinks.querySelectorAll("a").forEach((a) => {
      a.addEventListener("click", () => {
        navLinks.classList.remove("open");
        menuToggle.setAttribute("aria-expanded", "false");
      });
    });
  }

  // Subtle ambient cursor glow on desktop pointers
  const cursor = document.getElementById("ambient-cursor");
  if (cursor && window.matchMedia("(pointer: fine)").matches) {
    window.addEventListener(
      "pointermove",
      (ev) => {
        cursor.style.opacity = "1";
        cursor.style.left = `${ev.clientX}px`;
        cursor.style.top = `${ev.clientY}px`;
      },
      { passive: true }
    );
  }
})();
