(() => {
  'use strict';

  // Mobile navigation toggle
  const menuToggle = document.getElementById('menu-toggle');
  const navLinks = document.getElementById('nav-links');
  const siteHeader = document.querySelector('.site-header');

  if (menuToggle && navLinks) {
    const closeMenu = () => {
      navLinks.classList.remove('open');
      menuToggle.setAttribute('aria-expanded', 'false');
    };

    menuToggle.addEventListener('click', () => {
      const expanded = navLinks.classList.toggle('open');
      menuToggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    });

    navLinks.querySelectorAll('a').forEach((link) => {
      link.addEventListener('click', closeMenu);
    });

    document.addEventListener('click', (event) => {
      if (navLinks.classList.contains('open') && siteHeader && !siteHeader.contains(event.target)) {
        closeMenu();
      }
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && navLinks.classList.contains('open')) {
        closeMenu();
        menuToggle.focus();
      }
    });

    const desktopMedia = window.matchMedia('(min-width: 721px)');
    if (desktopMedia.addEventListener) {
      desktopMedia.addEventListener('change', (e) => { if (e.matches) closeMenu(); });
    }
  }

  const prefersReducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const hasFinePointer = window.matchMedia('(hover: hover) and (pointer: fine)').matches;

  // Soft cursor spotlight
  const ambientCursor = document.getElementById('ambient-cursor');
  if (ambientCursor && !prefersReducedMotion && hasFinePointer) {
    let tx = 0, ty = 0, cx = 0, cy = 0, init = false, raf = null;
    const tick = () => {
      cx += (tx - cx) * 0.08;
      cy += (ty - cy) * 0.08;
      ambientCursor.style.setProperty('--cursor-x', `${cx.toFixed(1)}px`);
      ambientCursor.style.setProperty('--cursor-y', `${cy.toFixed(1)}px`);
      if (Math.abs(tx - cx) < 0.4 && Math.abs(ty - cy) < 0.4) { raf = null; return; }
      raf = window.requestAnimationFrame(tick);
    };
    window.addEventListener('pointermove', (e) => {
      tx = e.clientX; ty = e.clientY;
      if (!init) { cx = tx; cy = ty; init = true; }
      ambientCursor.classList.add('is-visible');
      if (raf === null) raf = window.requestAnimationFrame(tick);
    });
    const hide = () => ambientCursor.classList.remove('is-visible');
    document.documentElement.addEventListener('pointerleave', hide);
    window.addEventListener('blur', hide);
  }

  // Headline rotator ("silent" <-> "steady")
  const rotator = document.getElementById('device-rotator');
  if (rotator && !prefersReducedMotion) {
    const items = Array.from(rotator.querySelectorAll('.rotator-item'));
    if (items.length >= 2) {
      let activeIndex = 0;
      let timer = null;
      const step = () => {
        const prev = items[activeIndex];
        const nextIndex = (activeIndex + 1) % items.length;
        const next = items[nextIndex];
        next.classList.remove('is-exiting');
        prev.classList.remove('is-active');
        prev.classList.add('is-exiting');
        prev.setAttribute('aria-hidden', 'true');
        next.classList.add('is-active');
        next.removeAttribute('aria-hidden');
        activeIndex = nextIndex;
        window.setTimeout(() => {
          prev.classList.add('no-transition');
          prev.classList.remove('is-exiting');
          void prev.offsetWidth;
          prev.classList.remove('no-transition');
        }, 560);
      };
      timer = window.setInterval(step, 3000);
      document.addEventListener('visibilitychange', () => {
        if (document.hidden) { window.clearInterval(timer); timer = null; }
        else if (!timer) { timer = window.setInterval(step, 3000); }
      });
    }
  }

  // Subtle 3D tilt on Hero turbine stage
  const heroStage = document.getElementById('hero-stage');
  if (heroStage && !prefersReducedMotion && hasFinePointer) {
    heroStage.addEventListener('pointermove', (e) => {
      const r = heroStage.getBoundingClientRect();
      if (!r.width || !r.height) return;
      const nx = (e.clientX - r.left) / r.width - 0.5;
      const ny = (e.clientY - r.top) / r.height - 0.5;
      heroStage.style.setProperty('--tilt-x', `${(-ny * 6).toFixed(2)}deg`);
      heroStage.style.setProperty('--tilt-y', `${(nx * 6).toFixed(2)}deg`);
    });
    heroStage.addEventListener('pointerleave', () => {
      heroStage.style.setProperty('--tilt-x', '0deg');
      heroStage.style.setProperty('--tilt-y', '0deg');
    });
  }

  // Interactive Fan Curve & Hysteresis Simulator
  const CURVES = {
    silent: {
      name: 'Silent',
      governor: 'schedutil',
      boost: 'AMD Boost OFF',
      points: [[45, 0], [55, 22], [65, 35], [75, 50], [85, 65]],
    },
    balanced: {
      name: 'Balanced',
      governor: 'schedutil',
      boost: 'AMD Boost ON',
      points: [[45, 0], [50, 25], [62, 42], [72, 62], [82, 82], [90, 100]],
    },
    performance: {
      name: 'Performance',
      governor: 'performance',
      boost: 'AMD Boost ON',
      points: [[40, 25], [45, 35], [58, 55], [70, 78], [80, 95], [86, 100]],
    },
  };

  const MAX_RPM = 5500;
  const HYSTERESIS_C = 5;
  const EMERGENCY_C = 92;
  const GPU_D3_RATIO = 0.75;
  let activeProfile = 'balanced';

  const interpolateCurve = (points, temp) => {
    if (temp <= points[0][0]) return points[0][1];
    if (temp >= points[points.length - 1][0]) return points[points.length - 1][1];
    for (let i = 0; i < points.length - 1; i++) {
      const [t0, p0] = points[i];
      const [t1, p1] = points[i + 1];
      if (temp >= t0 && temp <= t1) {
        return Math.round((p0 + ((temp - t0) / (t1 - t0)) * (p1 - p0)) * 10) / 10;
      }
    }
    return points[points.length - 1][1];
  };

  const pctToRpm = (pct) => Math.round((pct / 100) * (MAX_RPM / 100)) * 100;

  const renderSimulator = () => {
    const slider = document.getElementById('temp-slider');
    const dgpuSleep = document.getElementById('dgpu-sleep-toggle');
    const svg = document.getElementById('curve-svg');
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

    document.getElementById('sim-temp-val').textContent = `${temp}°C`;
    document.getElementById('out-fan1').textContent = `${Math.round(fan1Pct)}%`;
    document.getElementById('out-rpm1').textContent = `~${pctToRpm(fan1Pct).toLocaleString()} RPM`;
    document.getElementById('out-fan2').textContent = `${Math.round(fan2Pct)}%`;
    document.getElementById('out-rpm2').textContent = `~${pctToRpm(fan2Pct).toLocaleString()} RPM`;
    document.getElementById('out-gov').textContent = prof.governor;
    document.getElementById('out-boost').textContent = prof.boost;
    document.getElementById('out-state').textContent = isEmergency ? 'FAILSAFE MAX' : 'EC Curve';
    document.getElementById('out-hyst').textContent = isEmergency
      ? 'Cools <= 75°C'
      : `Hold >= ${Math.max(35, temp - HYSTERESIS_C)}°C`;

    document.getElementById('sim-chart-title').textContent = `${prof.name} Curve · ${HYSTERESIS_C}°C Hysteresis`;
    const badge = document.getElementById('sim-status-badge');
    badge.className = 'sim-status';
    if (isEmergency) {
      badge.classList.add('danger');
      badge.textContent = 'Emergency Failsafe (100%)';
    } else if (temp >= 75) {
      badge.classList.add('warn');
      badge.textContent = 'Warm · Ramping';
    } else {
      badge.textContent = 'Normal';
    }

    const W = 640, H = 310, padL = 48, padR = 20, padT = 20, padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const minT = 35, maxT = 100;
    const tx = (t) => padL + plotW * ((Math.max(minT, Math.min(maxT, t)) - minT) / (maxT - minT));
    const py = (p) => padT + plotH * (1 - Math.max(0, Math.min(100, p)) / 100);

    const pts1 = [[minT, prof.points[0][1]], ...prof.points, [maxT, prof.points[prof.points.length - 1][1]]];
    const linePath1 = pts1.map(([t, p], i) => `${i === 0 ? 'M' : 'L'}${tx(t).toFixed(1)},${py(p).toFixed(1)}`).join(' ');
    const areaPath1 = `${linePath1} L${tx(maxT).toFixed(1)},${py(0).toFixed(1)} L${tx(minT).toFixed(1)},${py(0).toFixed(1)} Z`;

    const pts2 = pts1.map(([t, p]) => [t, dgpuSleep.checked && p > 0 ? p * GPU_D3_RATIO : p]);
    const linePath2 = pts2.map(([t, p], i) => `${i === 0 ? 'M' : 'L'}${tx(t).toFixed(1)},${py(p).toFixed(1)}`).join(' ');

    const hystLo = tx(Math.max(minT, temp - HYSTERESIS_C));
    const hystHi = tx(temp);
    const emX = tx(EMERGENCY_C);
    const opX = tx(temp);
    const opY = py(fan1Pct);
    const opColor = isEmergency ? '#ef4444' : temp >= 75 ? '#f59e0b' : '#10b981';

    let gridSvg = '';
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
      .join('');
    const dgpuLineSvg = dgpuSleep.checked
      ? `<path d="${linePath2}" fill="none" stroke="#38bdf8" stroke-width="1.8" stroke-dasharray="5 4" opacity="0.85"/>`
      : '';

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
  };

  document.querySelectorAll('.sim-tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      activeProfile = btn.dataset.profile || 'balanced';
      document.querySelectorAll('.sim-tab').forEach((b) => {
        const active = b === btn;
        b.classList.toggle('is-active', active);
        b.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      renderSimulator();
    });
  });

  const slider = document.getElementById('temp-slider');
  if (slider) slider.addEventListener('input', renderSimulator);
  const dgpuToggle = document.getElementById('dgpu-sleep-toggle');
  if (dgpuToggle) dgpuToggle.addEventListener('change', renderSimulator);
  renderSimulator();

  // Interactive 3-Node Architecture Stage
  const STAGE_NODES = {
    desktop: {
      kicker: 'GNOME UI & CLI',
      title: 'Native GTK4 dashboard, compact tray, and no-sudo terminal control',
      desc: 'Follows Ubuntu Yaru Light and Dark mode natively with live GSK telemetry charts, 3-minute cool-down countdowns, and zero idle memory once the window is closed.',
      points: [
        'Communicates over /run/aexfan/control.sock with zero sudo prompts',
        'Two-way sync with GNOME Quick Settings power profiles',
        'Built-in aexfan doctor diagnostics and thermal spike CSV logs',
      ],
    },
    daemon: {
      kicker: 'THERMAL DAEMON',
      title: 'Under 40 MB of memory with pure sysfs telemetry and zero pip packages',
      desc: 'Runs inside a tightly confined systemd unit that tunes CPU governor, AMD Turbo Boost, AC/battery switching, and sleep recovery without spawning subprocesses.',
      points: [
        'Automatically switches to Silent on battery and restores AC profile',
        '92°C hard thermal failsafe plus 10-second sensor-loss protection',
        'Live config validation and reload without restarting the service',
      ],
    },
    hardware: {
      kicker: 'HYBRID HARDWARE',
      title: 'Verified ACPI EC curves with automatic safe hp-wmi fallback',
      desc: 'Writes smooth piecewise-linear fan speeds directly to verified HP OMEN EC registers, and falls back cleanly to hp-wmi hysteresis on unverified boards.',
      points: [
        'Verified allowlist for HP OMEN 15-en0xxx boards (8787 and siblings)',
        'Independent FAN2 0.75x scaling while NVIDIA dGPU stays in D3 sleep',
        'Restores HP BIOS Auto cleanly on suspend, shutdown, or SIGTERM',
      ],
    },
  };

  const nodeBtns = Array.from(document.querySelectorAll('[data-stage-node]'));
  const dKicker = document.getElementById('stage-detail-kicker');
  const dTitle = document.getElementById('stage-detail-title');
  const dDesc = document.getElementById('stage-detail-desc');
  const dList = document.getElementById('stage-detail-highlights');

  nodeBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      const data = STAGE_NODES[btn.dataset.stageNode];
      if (!data) return;
      nodeBtns.forEach((b) => {
        const active = b === btn;
        b.classList.toggle('is-selected', active);
        b.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      if (dKicker) dKicker.textContent = data.kicker;
      if (dTitle) dTitle.textContent = data.title;
      if (dDesc) dDesc.textContent = data.desc;
      if (dList) dList.innerHTML = data.points.map((p) => `<li>${p}</li>`).join('');
    });
  });

  // CLI & Install Tabs + Copy
  const cliTabs = Array.from(document.querySelectorAll('.cli-tab'));
  const cliPanels = Array.from(document.querySelectorAll('.cli-code'));
  const copyBtn = document.getElementById('copy-active-code');

  cliTabs.forEach((tab) => {
    tab.addEventListener('click', () => {
      const target = tab.dataset.tab;
      cliTabs.forEach((t) => {
        const active = t === tab;
        t.classList.toggle('is-active', active);
        t.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      cliPanels.forEach((p) => p.classList.toggle('is-active', p.id === `panel-${target}`));
    });
  });

  if (copyBtn) {
    copyBtn.addEventListener('click', async () => {
      const activePanel = document.querySelector('.cli-code.is-active');
      if (!activePanel) return;
      try {
        await navigator.clipboard.writeText(activePanel.textContent.trim());
        copyBtn.textContent = 'Copied';
        window.setTimeout(() => { copyBtn.textContent = 'Copy'; }, 1600);
      } catch (_err) {
        copyBtn.textContent = 'Select text';
      }
    });
  }

  // Floating Dock Visibility
  const heroSection = document.querySelector('.hero');
  const footerSection = document.getElementById('site-footer');
  const floatingDock = document.getElementById('floating-dock');

  if (floatingDock && 'IntersectionObserver' in window && (heroSection || footerSection)) {
    let heroVisible = Boolean(heroSection);
    let footerVisible = false;

    const syncDock = () => {
      const visible = !heroVisible && !footerVisible;
      floatingDock.classList.toggle('is-visible', visible);
      floatingDock.setAttribute('aria-hidden', visible ? 'false' : 'true');
      floatingDock.inert = !visible;
    };

    const dockObserver = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.target === heroSection) heroVisible = entry.isIntersecting;
          else if (entry.target === footerSection) footerVisible = entry.isIntersecting;
        });
        syncDock();
      },
      { threshold: 0.08 }
    );

    if (heroSection) dockObserver.observe(heroSection);
    if (footerSection) dockObserver.observe(footerSection);
  }

  // Navbar Scroll-Spy
  if (navLinks && 'IntersectionObserver' in window) {
    const sections = Array.from(document.querySelectorAll('main section[id]'));
    const navAnchors = Array.from(navLinks.querySelectorAll('a[href^="#"]'));
    if (sections.length && navAnchors.length) {
      const spy = new IntersectionObserver(
        (entries) => {
          entries.forEach((entry) => {
            if (!entry.isIntersecting) return;
            const id = `#${entry.target.id}`;
            navAnchors.forEach((a) => a.classList.toggle('active', a.getAttribute('href') === id));
          });
        },
        { rootMargin: '-35% 0px -55% 0px' }
      );
      sections.forEach((s) => spy.observe(s));
    }
  }

  // Gradual Scroll Fade Reveal & Soft Viewport Bottom Fade
  const revealEls = Array.from(document.querySelectorAll('[data-reveal]'));
  const bottomFade = document.getElementById('viewport-bottom-fade');

  if (revealEls.length && !prefersReducedMotion) {
    document.documentElement.classList.add('js-reveal');
  }

  if (revealEls.length || bottomFade) {
    let scrollRaf = null;

    const updateScrollFade = () => {
      scrollRaf = null;
      const vh = window.innerHeight || 800;
      const docHeight = document.documentElement.scrollHeight;
      const atBottom = window.scrollY + vh >= docHeight - 24;
      const canScroll = docHeight > vh + 32;

      if (bottomFade) {
        bottomFade.classList.toggle('is-hidden', !canScroll || atBottom);
      }

      if (!prefersReducedMotion && revealEls.length) {
        const startY = vh * 0.98;
        const endY = vh * 0.64;
        const span = Math.max(1, startY - endY);
        revealEls.forEach((el) => {
          if (atBottom) {
            el.style.setProperty('--reveal', '1');
            return;
          }
          const rect = el.getBoundingClientRect();
          const raw = Math.max(0, Math.min(1, (startY - rect.top) / span));
          const eased = raw * raw * (3 - 2 * raw);
          el.style.setProperty('--reveal', eased.toFixed(3));
        });
      }
    };

    const onScroll = () => {
      if (scrollRaf === null) scrollRaf = window.requestAnimationFrame(updateScrollFade);
    };

    updateScrollFade();
    window.addEventListener('scroll', onScroll, { passive: true });
    window.addEventListener('resize', onScroll, { passive: true });
  }
})();
