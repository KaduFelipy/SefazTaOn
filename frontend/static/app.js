(() => {
  const $ = (id) => document.getElementById(id);
  // Base da API (vazia = mesma origem). Definida em static/config.js.
  const API = String(window.SEFAZTAON_API_BASE || "").replace(/\/+$/, "");
  const api = (path) => `${API}${path}`;
  const REFRESH_MS = 15_000;
  const SVG_NS = "http://www.w3.org/2000/svg";

  const STATE_LABELS = {
    operacional: "Operacional",
    lento: "Lento",
    instavel: "Instável",
    fora: "Fora",
    contingencia: "Contingência",
    svc_inativo: "SVC inativa",
    desconhecido: "Aguardando",
  };

  const DOC_LABELS = {
    NFe: "NF-e",
    NFCe: "NFC-e",
    CTe: "CT-e",
  };

  const POINT_COLORS = {
    online: "#22c55e",
    svc_inativo: "#94a3b8",
    instavel: "#f59e0b",
    paralisado_temp: "#eab308",
    paralisado: "#ef4444",
    rejeicao: "#ef4444",
    erro_tls: "#ef4444",
    erro_rede: "#ef4444",
    timeout: "#ef4444",
    erro_http: "#ef4444",
    erro: "#ef4444",
  };

  // Pequenos ajustes de posição (dx, dy em unidades do viewBox 760x660) para estados pequenos/litorâneos
  const LABEL_OFFSETS = {
    RN: [26, -6],
    PB: [30, 2],
    PE: [26, 8],
    AL: [28, 12],
    SE: [24, 16],
    ES: [24, 6],
    RJ: [22, 16],
    DF: [18, -10],
    SC: [10, 4],
  };

  // Estado único de navegação (lido da URL: ?uf=SP&doc=CTe; aceita também /uf/SP)
  const VALID_DOCS = { nfe: "NFe", nfce: "NFCe", cte: "CTe" };
  const urlParams = new URLSearchParams(location.search);
  const pathUf = /\/uf\/([a-z]{2})\/?$/i.exec(location.pathname)?.[1];
  const queryUf = /^[a-z]{2}$/i.test(urlParams.get("uf") || "") ? urlParams.get("uf") : null;
  let selectedUf = (queryUf || pathUf || "PR").toUpperCase();
  let selectedDoc = VALID_DOCS[(urlParams.get("doc") || "").toLowerCase()] || "NFe";
  let currentWindow = "24h";
  let compareUf = "";
  let filterAuth = "";
  let lastAuthDoc = "";
  let showFullRanking = false;
  let showAllQueries = false;

  // Estado remoto
  let lastOverview = null;
  let lastDetail = null;
  let overviewSeq = 0;
  let detailSeq = 0;
  let overviewAbort = null;
  let detailAbort = null;
  let refreshTimer = null;

  // Cache dos elementos SVG do mapa (criados uma única vez)
  const mapNodes = new Map(); // uf -> { poly, labelGroup, latText }
  let mapReady = false;

  const fmtTime = (iso) =>
    iso ? new Date(iso).toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "—";
  const fmtMs = (v) => (v == null ? "—" : `${Math.round(v).toLocaleString("pt-BR")} ms`);
  const fmtPct = (v) => (v == null ? "—" : `${Number(v).toFixed(1).replace(".", ",")}%`);

  // --- Chart.js ---
  const chartCanvas = $("chart");
  const chartCtx = chartCanvas.getContext("2d");
  const areaGrad = chartCtx.createLinearGradient(0, 0, 0, 260);
  areaGrad.addColorStop(0, "rgba(22, 119, 255, 0.34)");
  areaGrad.addColorStop(1, "rgba(22, 119, 255, 0.02)");

  const chart = new Chart(chartCtx, {
    type: "line",
    data: { labels: [], datasets: [] },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      scales: {
        x: {
          ticks: { color: "#94a3b8", maxTicksLimit: 8, font: { size: 11 } },
          grid: { color: "rgba(41, 53, 72, 0.55)" },
        },
        y: {
          beginAtZero: true,
          ticks: { color: "#94a3b8", font: { size: 11 } },
          grid: { color: "rgba(41, 53, 72, 0.55)" },
        },
      },
      plugins: {
        legend: {
          position: "top",
          labels: { color: "#e2e8f0", boxWidth: 16, font: { size: 11 } },
        },
        tooltip: {
          backgroundColor: "rgba(11, 17, 27, 0.96)",
          borderColor: "#3b4b61",
          borderWidth: 1,
          callbacks: {
            afterBody: (items) => {
              const p = chart.$primaryPoints?.[items[0]?.dataIndex];
              if (!p) return "";
              const lines = [];
              if (p.connect_ms != null || p.tls_ms != null) {
                lines.push(`Connect ${fmtMs(p.connect_ms)} · TLS ${fmtMs(p.tls_ms)}`);
              } else if (p.conn_reused === true) {
                lines.push("Conexão keep-alive (sem handshake)");
              }
              if (p.error) lines.push(`Erro: ${p.error}`);
              else if (p.c_stat) lines.push(`cStat ${p.c_stat} – ${p.x_motivo ?? ""}`);
              else if (p.availability != null) lines.push(`Disponibilidade no bucket: ${p.availability}% (${p.count} amostras)`);
              return lines;
            },
          },
        },
      },
    },
  });

  // --- Mapa geográfico SVG oficial (IBGE GeoJSON) ---
  function projectMercator(lon, lat) {
    const rad = Math.PI / 180;
    const x = lon * rad;
    const clamped = Math.max(-85, Math.min(85, lat));
    const y = -Math.log(Math.tan(Math.PI / 4 + (clamped * rad) / 2));
    return [x, y];
  }

  function ringAreaAndCentroid(pts) {
    let area2 = 0, cx = 0, cy = 0;
    const n = pts.length;
    for (let i = 0; i < n; i++) {
      const [x0, y0] = pts[i];
      const [x1, y1] = pts[(i + 1) % n];
      const cross = x0 * y1 - x1 * y0;
      area2 += cross;
      cx += (x0 + x1) * cross;
      cy += (y0 + y1) * cross;
    }
    if (Math.abs(area2) < 1e-9) {
      const sx = pts.reduce((a, p) => a + p[0], 0) / Math.max(1, n);
      const sy = pts.reduce((a, p) => a + p[1], 0) / Math.max(1, n);
      return { area: 0, cx: sx, cy: sy };
    }
    return { area: Math.abs(area2) / 2, cx: cx / (3 * area2), cy: cy / (3 * area2) };
  }

  function featurePolygons(geom) {
    if (!geom) return [];
    if (geom.type === "Polygon") return [geom.coordinates];
    if (geom.type === "MultiPolygon") return geom.coordinates;
    return [];
  }

  async function initBrazilMap() {
    const svg = $("brazil-svg");
    try {
      const resp = await fetch("static/maps/brazil-states.geojson");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const geo = await resp.json();

      // 1. Projeta todas as coordenadas e acha bounding box
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      const projected = geo.features.map((feat) => {
        const polys = featurePolygons(feat.geometry).map((poly) =>
          poly.map((ring) =>
            ring.map(([lon, lat]) => {
              const [x, y] = projectMercator(lon, lat);
              if (x < minX) minX = x;
              if (y < minY) minY = y;
              if (x > maxX) maxX = x;
              if (y > maxY) maxY = y;
              return [x, y];
            })
          )
        );
        return { uf: feat.properties.uf, name: feat.properties.name, polys };
      });

      // 2. FitExtent dentro do viewBox 760x660 (com margem extra à direita para labels litorâneos)
      const padLeft = 70, padRight = 75, padTop = 22, padBottom = 22;
      const availW = 760 - padLeft - padRight;
      const availH = 660 - padTop - padBottom;
      const scale = Math.min(availW / (maxX - minX), availH / (maxY - minY));
      const offX = padLeft + (availW - (maxX - minX) * scale) / 2;
      const offY = padTop + (availH - (maxY - minY) * scale) / 2;
      const toSvg = ([x, y]) => [offX + (x - minX) * scale, offY + (y - minY) * scale];

      const pathsGroup = document.createElementNS(SVG_NS, "g");
      const labelsGroup = document.createElementNS(SVG_NS, "g");

      projected.forEach(({ uf, name, polys }) => {
        const dParts = [];
        let best = { area: -1, cx: 380, cy: 330 };

        polys.forEach((poly) => {
          poly.forEach((ring, rIdx) => {
            const pts = ring.map(toSvg);
            if (!pts.length) return;
            dParts.push(
              "M" + pts.map(([px, py]) => `${px.toFixed(1)},${py.toFixed(1)}`).join("L") + "Z"
            );
            if (rIdx === 0) {
              const c = ringAreaAndCentroid(pts);
              if (c.area > best.area) best = c;
            }
          });
        });

        const path = document.createElementNS(SVG_NS, "path");
        path.setAttribute("d", dParts.join(" "));
        path.setAttribute("class", "uf-poly st-desconhecido");
        path.setAttribute("data-uf", uf);
        path.setAttribute("tabindex", "0");
        path.setAttribute("role", "button");
        path.setAttribute("aria-label", `${name} (${uf})`);
        path.addEventListener("click", () => selectUf(uf));
        path.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            selectUf(uf);
          }
        });
        path.addEventListener("mouseenter", (ev) => showTooltip(uf, ev));
        path.addEventListener("mousemove", (ev) => moveTooltip(ev));
        path.addEventListener("mouseleave", hideTooltip);
        path.addEventListener("focus", () => showTooltipAt(uf, best.cx, best.cy));
        path.addEventListener("blur", hideTooltip);
        pathsGroup.appendChild(path);

        // Label (sigla + latência)
        const lg = document.createElementNS(SVG_NS, "g");
        lg.setAttribute("class", "uf-label-group");
        const off = LABEL_OFFSETS[uf];
        const lx = best.cx + (off ? off[0] : 0);
        const ly = best.cy + (off ? off[1] : 0);

        if (off) {
          const line = document.createElementNS(SVG_NS, "line");
          line.setAttribute("class", "uf-callout");
          line.setAttribute("x1", best.cx.toFixed(1));
          line.setAttribute("y1", best.cy.toFixed(1));
          line.setAttribute("x2", (lx - Math.sign(off[0]) * 10).toFixed(1));
          line.setAttribute("y2", ly.toFixed(1));
          lg.appendChild(line);
        }

        const tSigla = document.createElementNS(SVG_NS, "text");
        tSigla.setAttribute("class", "uf-sigla");
        tSigla.setAttribute("x", lx.toFixed(1));
        tSigla.setAttribute("y", (ly - 1).toFixed(1));
        tSigla.textContent = uf;

        const tLat = document.createElementNS(SVG_NS, "text");
        tLat.setAttribute("class", "uf-lat-txt");
        tLat.setAttribute("x", lx.toFixed(1));
        tLat.setAttribute("y", (ly + 11).toFixed(1));
        tLat.textContent = "—";

        lg.append(tSigla, tLat);
        labelsGroup.appendChild(lg);
        mapNodes.set(uf, { poly: path, labelGroup: lg, latText: tLat });
      });

      svg.replaceChildren(pathsGroup, labelsGroup);
      mapReady = true;
      if (lastOverview) updateMapColors(lastOverview);
    } catch (err) {
      console.error("Erro ao carregar GeoJSON do Brasil:", err);
      $("map-viewport").hidden = true;
      $("map-fallback").hidden = false;
    }
  }

  function effectiveVisualState(u) {
    return u.em_contingencia ? "contingencia" : (u.state || "desconhecido");
  }

  function updateMapColors(ov) {
    if (!mapReady) return;
    const byUf = new Map(ov.ufs.map((u) => [u.uf, u]));
    mapNodes.forEach(({ poly, labelGroup, latText }, uf) => {
      const u = byUf.get(uf);
      const vis = u ? effectiveVisualState(u) : "desconhecido";
      const dimmed = Boolean(filterAuth && u && u.autorizador !== filterAuth && u.contingencia !== filterAuth);
      const isSel = uf === selectedUf;

      poly.setAttribute(
        "class",
        `uf-poly st-${vis}${isSel ? " selected" : ""}${dimmed ? " dimmed" : ""}`
      );
      labelGroup.setAttribute("class", `uf-label-group${dimmed ? " dimmed" : ""}`);
      latText.textContent = u?.last?.latency_ms != null ? `${Math.round(u.last.latency_ms)} ms` : "—";
      poly.setAttribute(
        "aria-label",
        `${u?.nome || uf} (${uf}) – ${STATE_LABELS[vis] || vis}`
          + (u?.last?.latency_ms != null ? `, ${Math.round(u.last.latency_ms)} ms` : "")
      );
    });
  }

  function fillTooltipContent(uf) {
    const tt = $("map-tooltip");
    const u = lastOverview?.ufs?.find((item) => item.uf === uf);
    if (!u) return false;
    const vis = effectiveVisualState(u);
    const title = document.createElement("strong");
    title.textContent = `${u.nome} (${u.uf}) · ${STATE_LABELS[vis] || vis}`;
    const r1 = document.createElement("div");
    r1.className = "tt-row";
    r1.textContent = `Autorizador: ${u.autorizador}${u.contingencia ? ` · SVC: ${u.contingencia}` : ""}`;
    const r2 = document.createElement("div");
    r2.className = "tt-row";
    r2.textContent = `Latência: ${fmtMs(u.last?.latency_ms)} · P95 24h: ${fmtMs(u.p95_24h_ms)}`;
    const r3 = document.createElement("div");
    r3.className = "tt-row";
    r3.textContent = `Disp. 24h: ${fmtPct(u.availability_24h)}`
      + (u.last?.c_stat ? ` · cStat ${u.last.c_stat}` : (u.last?.error ? ` · ${u.last.error}` : ""));
    tt.replaceChildren(title, r1, r2, r3);
    return true;
  }

  function showTooltip(uf, ev) {
    if (!fillTooltipContent(uf)) return;
    $("map-tooltip").hidden = false;
    moveTooltip(ev);
  }

  function moveTooltip(ev) {
    const tt = $("map-tooltip");
    if (tt.hidden) return;
    const rect = $("map-viewport").getBoundingClientRect();
    let x = ev.clientX - rect.left + 14;
    let y = ev.clientY - rect.top + 14;
    if (x + 250 > rect.width) x = Math.max(8, x - 260);
    if (y + 110 > rect.height) y = Math.max(8, y - 110);
    tt.style.left = `${x}px`;
    tt.style.top = `${y}px`;
  }

  function showTooltipAt(uf, svgX, svgY) {
    if (!fillTooltipContent(uf)) return;
    const tt = $("map-tooltip");
    tt.hidden = false;
    const rect = $("map-viewport").getBoundingClientRect();
    const px = Math.min(rect.width - 250, Math.max(12, (svgX / 760) * rect.width + 12));
    const py = Math.min(rect.height - 110, Math.max(12, (svgY / 660) * rect.height));
    tt.style.left = `${px}px`;
    tt.style.top = `${py}px`;
  }

  function hideTooltip() {
    $("map-tooltip").hidden = true;
  }

  // --- Renderização das seções ---
  function renderBanner(ov) {
    const banner = $("alert-banner");
    const msgs = [];
    let isDanger = false;
    if (ov.monitor_offline) {
      msgs.push("Mais de 80% dos alvos falharam com erro de rede/timeout — verifique a conexão local do monitor.");
      isDanger = true;
    }
    if (!ov.verify_tls) {
      msgs.push("Atenção: validação TLS do servidor está desativada (SEFAZ_VERIFY_TLS=false).");
    }
    if (ov.certificate?.expiring_soon) {
      msgs.push(`Certificado A1 vence em ${ov.certificate.days_left} dias (${new Date(ov.certificate.not_after).toLocaleDateString("pt-BR")}).`);
    }
    if (msgs.length) {
      banner.hidden = false;
      banner.className = isDanger ? "banner danger" : "banner";
      banner.textContent = msgs.join(" · ");
    } else {
      banner.hidden = true;
    }
  }

  function populateSelects(ov) {
    const authSel = $("filter-auth");
    if (lastAuthDoc !== ov.documento) {
      lastAuthDoc = ov.documento;
      filterAuth = "";
      authSel.replaceChildren(new Option("Todos", ""));
      ov.autorizadores.forEach((a) => authSel.appendChild(new Option(`${a.id} (${a.tipo})`, a.id)));
    }
    const ufSel = $("sel-uf");
    const cmpSel = $("sel-compare");
    if (ufSel.options.length === 0) {
      ov.ufs.forEach((u) => {
        ufSel.appendChild(new Option(`${u.uf} – ${u.nome}`, u.uf));
        cmpSel.appendChild(new Option(`${u.uf} – ${u.nome}`, u.uf));
      });
    }
    ufSel.value = selectedUf;
  }

  function renderUfTable(ov) {
    const tbody = $("uf-table-body");
    const filtered = ov.ufs.filter((u) => !filterAuth || u.autorizador === filterAuth || u.contingencia === filterAuth);
    if (!filtered.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "muted";
      td.textContent = "Nenhuma UF para o filtro selecionado.";
      tr.appendChild(td);
      tbody.replaceChildren(tr);
      return;
    }
    tbody.replaceChildren(
      ...filtered.map((u) => {
        const tr = document.createElement("tr");
        tr.className = "clickable";
        const vis = effectiveVisualState(u);
        const ret = u.last?.c_stat
          ? `${u.last.c_stat} – ${u.last.x_motivo ?? ""}`
          : (u.last?.error || u.last?.x_motivo || "—");
        const cells = [
          `${u.uf} – ${u.nome}`,
          u.regiao,
          u.em_contingencia ? `${u.autorizador} → ${u.contingencia}` : u.autorizador,
          STATE_LABELS[vis] || vis,
          fmtMs(u.last?.latency_ms),
          fmtMs(u.p95_24h_ms),
          fmtPct(u.availability_24h),
          ret,
        ];
        cells.forEach((text, idx) => {
          const td = document.createElement("td");
          td.textContent = text;
          if (idx === 3) td.className = `s-${vis}`;
          if (idx === 7) { td.className = "td-detail"; td.title = text; }
          tr.appendChild(td);
        });
        tr.addEventListener("click", () => selectUf(u.uf));
        return tr;
      })
    );
  }

  function renderAuthTable(ov) {
    const tbody = $("auth-table-body");
    tbody.replaceChildren(
      ...ov.autorizadores.map((a) => {
        const tr = document.createElement("tr");
        const cells = [
          `${a.id} – ${a.nome}`,
          a.tipo,
          STATE_LABELS[a.state] || a.state,
          a.ufs.length ? a.ufs.join(", ") : "(contingência)",
          fmtMs(a.p95_24h_ms),
          fmtPct(a.availability_24h),
          a.tls_profile,
        ];
        cells.forEach((text, idx) => {
          const td = document.createElement("td");
          td.textContent = text;
          if (idx === 2) td.className = `s-${a.state}`;
          tr.appendChild(td);
        });
        return tr;
      })
    );
  }

  function renderRanking(ov) {
    const box = $("ranking-list");
    const btn = $("btn-ranking-toggle");
    const note = $("ranking-note");
    const scoped = ov.ufs.filter((u) => !filterAuth || u.autorizador === filterAuth || u.contingencia === filterAuth);
    const ranked = scoped
      .filter((u) => u.p95_24h_ms != null)
      .map((u) => ({ uf: u.uf, val: u.p95_24h_ms }))
      .sort((a, b) => (b.val - a.val) || a.uf.localeCompare(b.uf));

    const missing = scoped.length - ranked.length;
    note.textContent = filterAuth
      ? `Filtrado · ${filterAuth}`
      : (missing > 0 && ranked.length > 0 ? `${missing} sem P95` : "");

    if (!ranked.length) {
      box.textContent = "Sem amostras P95 ainda.";
      btn.hidden = true;
      return;
    }

    const limit = showFullRanking ? ranked.length : 6;
    const slice = ranked.slice(0, limit);
    const maxVal = Math.max(...ranked.map((r) => r.val), 1);

    box.replaceChildren(
      ...slice.map((r) => {
        const row = document.createElement("div");
        row.className = `rank-row${r.uf === selectedUf ? " selected" : ""}`;
        row.setAttribute("role", "button");
        row.setAttribute("tabindex", "0");

        const lbl = document.createElement("span");
        lbl.className = "rank-uf";
        lbl.textContent = r.uf;

        const wrap = document.createElement("div");
        wrap.className = "rank-bar-wrap";
        const bar = document.createElement("div");
        bar.className = "rank-bar";
        bar.style.width = `${Math.max(4, (r.val / maxVal) * 100)}%`;
        wrap.appendChild(bar);

        const val = document.createElement("span");
        val.className = "rank-val";
        val.textContent = fmtMs(r.val);

        row.append(lbl, wrap, val);
        row.addEventListener("click", () => selectUf(r.uf));
        row.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); selectUf(r.uf); }
        });
        return row;
      })
    );

    btn.hidden = ranked.length <= 6;
    btn.textContent = showFullRanking ? "Mostrar top 6 ↑" : `Ver ranking completo (${ranked.length}) →`;
  }

  function renderEvents(ov) {
    const box = $("events-list");
    const docPrefix = `${ov.documento}:`;
    const relevant = (ov.events || []).filter((e) => {
      if (e.scope === "system") return true;
      return String(e.ref || "").startsWith(docPrefix);
    });

    $("inc-count").textContent = relevant.length;
    const bell = $("bell-count");
    bell.textContent = relevant.length;
    bell.hidden = relevant.length === 0;

    if (!relevant.length) {
      box.textContent = "Nenhum incidente registrado para este documento.";
      return;
    }

    box.replaceChildren(
      ...relevant.slice(0, 20).map((e) => {
        const div = document.createElement("div");
        div.className = `event-item ev-${e.to_state}`;
        const left = document.createElement("div");
        const scopeTag = e.scope === "system" ? "[Global] " : "";
        left.textContent = `${scopeTag}${e.ref}: ${e.from_state ? `${e.from_state} → ` : ""}${e.to_state}`
          + (e.detail ? ` — ${e.detail}` : "");
        const meta = document.createElement("span");
        meta.className = "event-meta";
        meta.textContent = fmtTime(e.timestamp);
        div.append(left, meta);
        return div;
      })
    );
  }

  function renderOverview(ov) {
    lastOverview = ov;

    const docLabel = DOC_LABELS[ov.documento] || ov.documento;
    const svcInfo = ov.documento === "NFCe" ? "27 UFs" : "27 UFs + SVC";
    const proto = (ov.settings.probe || "soap") === "soap" ? "SOAP 1.2" : "HTTP HEAD";
    $("header-sub").textContent = `${docLabel} 4.00 · Monitor Nacional (${svcInfo}) · ${proto} · mTLS`;

    // Ambiente
    const amb = ov.settings.ambiente;
    const envPill = $("env-pill");
    envPill.textContent = amb === 1 ? "PRODUÇÃO" : "HOMOLOGAÇÃO";
    envPill.className = amb === 1 ? "chip chip-ok" : "chip chip-warn";

    // Certificado (a API pública só informa validade; nunca titular/CNPJ)
    const c = ov.certificate;
    const certPill = $("cert-pill");
    const certText = $("cert-pill-text");
    certBusyElsewhere = Boolean(c && ov.cert_session_active && !sessionToken);
    renderCertForm();
    if (!c) {
      certPill.className = "chip chip-err chip-btn";
      certText.textContent = "Certificado ausente";
      certPill.title = "Sem certificado: anexe um A1 para iniciar a coleta";
      $("cert-acc-summary").textContent = "Nenhum certificado anexado";
      $("cert-status").textContent = "Ausente: coleta pausada";
      $("cert-valid-until").textContent = "–";
      $("cert-days-left").textContent = "–";
    } else {
      const until = new Date(c.not_after).toLocaleDateString("pt-BR");
      certPill.className = `chip ${c.expiring_soon ? "chip-warn" : "chip-ok"} chip-btn`;
      certText.textContent = c.expiring_soon ? `Vence em ${c.days_left}d` : "Certificado válido";
      certPill.title = `Certificado A1 válido até ${until}`;
      $("cert-acc-summary").textContent = `Válido até ${until} · ${c.days_left} dias restantes`;
      const owner = sessionToken ? " · anexado por você" : (ov.cert_session_active ? " · em uso por outra sessão" : "");
      $("cert-status").textContent = (c.expiring_soon ? "Válido (vence em breve)" : "Válido") + owner;
      $("cert-valid-until").textContent = until;
      $("cert-days-left").textContent = String(c.days_left);
    }

    // Configuração da coleta (somente leitura)
    const st = ov.settings;
    $("cfg-ambiente").textContent = st.ambiente === 1 ? "1 – Produção" : "2 – Homologação";
    $("cfg-mode").textContent = st.mode === "autorizador" ? "Por autorizador" : "Por UF (27 UFs + SVCs)";
    $("cfg-probe").textContent = (st.probe || "soap") === "soap" ? "Latência detalhada (POST · SOAP 1.2)" : "Ping rápido (HEAD)";
    $("cfg-interval").textContent = `${st.interval} s`;
    $("cfg-contingencia").textContent = st.contingencia ? "Monitoradas" : "Não monitoradas";
    $("cfg-docs").textContent = (st.docs || []).map((d) => DOC_LABELS[d] || d).join(", ") || "–";
    $("cfg-targets").textContent = String(st.target_count);

    const probeLabel = (ov.settings.probe || "soap") === "soap" ? "POST SOAP 1.2" : "HEAD";
    $("settings-meta").textContent = `${ov.settings.target_count} alvos · ${probeLabel} · a cada ${ov.settings.interval}s`;
    $("refresh-label").textContent = `Atualizar (${ov.settings.interval}s)`;
    $("tab-auth-label").textContent = `Autorizadores (${ov.autorizadores.length})`;

    // Abas de documento fiscal
    document.querySelectorAll(".doc-tab").forEach((btn) => {
      const active = btn.dataset.doc === selectedDoc;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    });

    // Resumo de status (27 UFs)
    $("sum-op").textContent = ov.summary.operacional;
    $("sum-lento").textContent = ov.summary.lento;
    $("sum-inst").textContent = ov.summary.instavel;
    $("sum-fora").textContent = ov.summary.fora;
    $("sum-svc").textContent = ov.summary.em_contingencia;
    $("sum-desc").textContent = ov.summary.desconhecido;

    renderBanner(ov);
    populateSelects(ov);
    updateMapColors(ov);
    renderUfTable(ov);
    renderAuthTable(ov);
    renderRanking(ov);
    renderEvents(ov);
  }

  function renderQueriesTable(samples) {
    const tbody = $("rows");
    const btn = $("btn-queries-toggle");
    if (!samples.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "muted";
      td.textContent = "Ainda não há consultas para esta UF no período.";
      tr.appendChild(td);
      tbody.replaceChildren(tr);
      btn.hidden = true;
      return;
    }

    const ordered = [...samples].reverse();
    const limit = showAllQueries ? ordered.length : 6;
    const slice = ordered.slice(0, limit);

    tbody.replaceChildren(
      ...slice.map((s) => {
        const tr = document.createElement("tr");
        const detail = s.error || s.x_motivo || "—";
        // Conexão keep-alive reaproveitada: não houve TCP/TLS nesta consulta.
        const reused = s.conn_reused === true && s.connect_ms == null;
        const cells = [
          fmtTime(s.timestamp), s.status, s.c_stat ?? "—",
          fmtMs(s.latency_ms),
          reused ? "keep-alive" : fmtMs(s.connect_ms),
          reused ? "keep-alive" : fmtMs(s.tls_ms),
          fmtMs(s.ttfb_ms), detail,
        ];
        cells.forEach((text, i) => {
          const td = document.createElement("td");
          td.textContent = text;
          if (i === 1) td.className = s.status === "online" ? "s-online" : (s.status === "svc_inativo" ? "s-svc_inativo" : "s-err");
          if ((i === 4 || i === 5) && reused) {
            td.className = "td-reused";
            td.title = "Conexão reaproveitada (keep-alive): sem novo handshake TCP/TLS";
          }
          if (i === 7) { td.className = "td-detail"; td.title = detail; }
          tr.appendChild(td);
        });
        return tr;
      })
    );

    btn.hidden = ordered.length <= 6;
    btn.textContent = showAllQueries ? "Mostrar últimas 6 ↑" : `Ver todas as consultas (${ordered.length}) →`;
  }

  async function refreshDetail() {
    const seq = ++detailSeq;
    if (detailAbort) detailAbort.abort();
    detailAbort = new AbortController();
    const { signal } = detailAbort;

    try {
      const qs = new URLSearchParams({ doc: selectedDoc, window: currentWindow });
      qs.append("uf", selectedUf);
      if (compareUf && compareUf !== selectedUf) qs.append("uf", compareUf);

      const [det, ser] = await Promise.all([
        fetch(api(`/api/v1/ufs/${selectedUf}?doc=${encodeURIComponent(selectedDoc)}`), { signal }).then((r) => r.json()),
        fetch(api(`/api/v1/series?${qs.toString()}`), { signal }).then((r) => r.json()),
      ]);
      if (seq !== detailSeq || det.error) return;

      lastDetail = det;
      const docLabel = DOC_LABELS[det.documento] || det.documento;

      $("summary-title").textContent = `Resumo da conexão – ${docLabel} · ${det.uf.sigla}`;
      $("detail-title").textContent = `Conexões individuais – Últimas consultas (${docLabel})`;
      $("queries-title").textContent = `Últimas consultas – ${det.uf.sigla}`;

      const contText = det.uf.contingencia
        ? `${det.uf.contingencia} (${STATE_LABELS[det.svc_state] || det.svc_state})`
        : "Offline (sem SVC)";
      $("detail-sub").textContent =
        `${det.uf.nome} (${det.uf.sigla}) · cUF ${det.uf.cuf} · Autorizador: ${det.uf.autorizador} · Contingência: ${contText}`
        + (det.target ? ` · ${det.target.url}` : "");
      $("btn-export").href = api(`/api/v1/export.csv?doc=${encodeURIComponent(selectedDoc)}&uf=${det.uf.sigla}&days=7`);

      const samples = det.samples || [];
      const last = samples[samples.length - 1];
      $("k-last").textContent = last && last.status === "online" ? fmtMs(last.latency_ms) : "—";
      $("k-avg").textContent = fmtMs(det.stats_24h?.avg_24h_ms);
      $("k-p95").textContent = fmtMs(det.stats_24h?.p95_24h_ms);
      $("k-up").textContent = fmtPct(det.stats_24h?.availability_24h);
      const motivoText = last
        ? (last.error
            ? `Erro: ${last.error}`
            : (last.c_stat ? `${last.c_stat} – ${last.x_motivo ?? ""}` : (last.x_motivo ?? "—")))
        : "—";
      $("k-motivo").textContent = motivoText;
      $("k-motivo").title = motivoText;

      // Gráfico temporal
      const primary = ser.series?.[0];
      const secondary = ser.series?.[1];
      const pts = primary?.points || [];
      chart.$primaryPoints = pts;
      chart.data.labels = pts.map((p) => fmtTime(p.timestamp));

      const datasets = [
        {
          label: `${det.uf.sigla} – Latência total (ms)`,
          data: pts.map((p) => (p.latency_ms != null && p.status === "online" ? p.latency_ms : null)),
          borderColor: "#1677ff",
          backgroundColor: areaGrad,
          fill: true,
          tension: 0.3,
          borderWidth: 2.2,
          pointRadius: pts.length > 80 ? 1.5 : 3.5,
          pointBackgroundColor: pts.map((p) => POINT_COLORS[p.status] || "#1677ff"),
          pointBorderColor: "#0b111b",
          spanGaps: false,
        },
        {
          // Só existe nas consultas que abriram conexão nova; as de keep-alive ficam
          // sem ponto e a linha liga os handshakes medidos (spanGaps).
          label: "Handshake TCP+TLS (ms)",
          data: pts.map((p) => p.handshake_ms ?? null),
          borderColor: "#cbd5e1",
          backgroundColor: "#cbd5e1",
          borderDash: [4, 4],
          borderWidth: 1.5,
          pointRadius: pts.length > 80 ? 1 : 2.5,
          tension: 0.3,
          fill: false,
          spanGaps: true,
        },
      ];
      if (secondary) {
        datasets.push({
          label: `${secondary.label} (ms)`,
          data: secondary.points.map((p) => (p.latency_ms != null && p.status === "online" ? p.latency_ms : null)),
          borderColor: "#a78bfa",
          borderWidth: 2,
          pointRadius: 0,
          tension: 0.3,
          fill: false,
          spanGaps: false,
        });
      }
      chart.data.datasets = datasets;
      chart.update();

      renderQueriesTable(samples);
    } catch (e) {
      if (e.name !== "AbortError") console.error(e);
    }
  }

  async function refreshAll() {
    if (document.visibilityState === "hidden") return;
    const seq = ++overviewSeq;
    if (overviewAbort) overviewAbort.abort();
    overviewAbort = new AbortController();

    try {
      const r = await fetch(api(`/api/v1/overview?doc=${encodeURIComponent(selectedDoc)}`), { signal: overviewAbort.signal });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const ov = await r.json();
      if (seq !== overviewSeq) return;
      renderOverview(ov);
      await refreshDetail();
    } catch (e) {
      if (e.name !== "AbortError") console.error(e);
    }
  }

  function syncUrl() {
    const qs = `?uf=${selectedUf}&doc=${encodeURIComponent(selectedDoc)}`;
    // Mantém o diretório atual (no GitHub Pages o site fica em /<repo>/).
    const base = location.pathname.replace(/\/uf\/[a-z]{2}\/?$/i, "/").replace(/[^/]*$/, "");
    history.replaceState(null, "", `${base}${qs}`);
  }

  function selectUf(uf) {
    selectedUf = uf.toUpperCase();
    $("sel-uf").value = selectedUf;
    syncUrl();
    if (lastOverview) {
      updateMapColors(lastOverview);
      renderRanking(lastOverview);
    }
    refreshDetail();
  }

  function selectDoc(doc) {
    if (doc === selectedDoc) return;
    selectedDoc = doc;
    filterAuth = "";
    syncUrl();
    refreshAll();
  }

  // --- Accordions independentes ---
  function setAccordion(sectionId, open) {
    const sec = $(sectionId);
    if (!sec) return;
    const btn = sec.querySelector(".acc-trigger");
    const body = sec.querySelector(".acc-body");
    btn.setAttribute("aria-expanded", String(open));
    body.hidden = !open;
  }

  function jumpToAccordion(sectionId) {
    setAccordion(sectionId, true);
    $(sectionId).scrollIntoView({ behavior: "smooth", block: "start" });
  }

  document.querySelectorAll(".acc-trigger").forEach((btn) => {
    btn.addEventListener("click", () => {
      const open = btn.getAttribute("aria-expanded") !== "true";
      btn.setAttribute("aria-expanded", String(open));
      const body = $(btn.getAttribute("aria-controls"));
      if (body) body.hidden = !open;
    });
  });

  // --- Event listeners ---
  $("cert-pill").addEventListener("click", () => jumpToAccordion("acc-cert"));
  $("btn-jump-incidents").addEventListener("click", () => jumpToAccordion("acc-incidents"));
  $("btn-jump-settings").addEventListener("click", () => jumpToAccordion("acc-settings"));

  document.querySelectorAll(".doc-tab").forEach((btn) => {
    btn.addEventListener("click", () => selectDoc(btn.dataset.doc));
  });

  document.querySelectorAll(".view-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".view-tab").forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      const view = btn.dataset.view;
      $("view-map").hidden = view !== "map";
      $("view-table").hidden = view !== "table";
      $("view-auth").hidden = view !== "auth";
    });
  });

  $("filter-auth").addEventListener("change", (ev) => {
    filterAuth = ev.target.value;
    if (lastOverview) {
      updateMapColors(lastOverview);
      renderUfTable(lastOverview);
      renderRanking(lastOverview);
    }
  });

  $("btn-refresh").addEventListener("click", () => refreshAll());
  $("sel-uf").addEventListener("change", (ev) => selectUf(ev.target.value));
  $("sel-window").addEventListener("change", (ev) => { currentWindow = ev.target.value; refreshDetail(); });
  $("sel-compare").addEventListener("change", (ev) => { compareUf = ev.target.value; refreshDetail(); });

  $("btn-ranking-toggle").addEventListener("click", () => {
    showFullRanking = !showFullRanking;
    if (lastOverview) renderRanking(lastOverview);
  });

  $("btn-queries-toggle").addEventListener("click", () => {
    showAllQueries = !showAllQueries;
    if (lastDetail) renderQueriesTable(lastDetail.samples || []);
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") refreshAll();
  });

  // --- Certificado anexado pela web ---
  // O token da sessão vive só nesta variável: não vai para cookie, localStorage
  // nem sessionStorage. Ao sair da página ele some e o servidor descarta o A1.
  let sessionToken = null;
  let heartbeatTimer = null;
  let certBusyElsewhere = false;

  function setCertMsg(text, kind) {
    const el = $("cert-msg");
    el.textContent = text || "";
    el.className = `msg${kind ? ` ${kind}` : ""}`;
  }

  function renderCertForm() {
    const mine = Boolean(sessionToken);
    $("cert-file").disabled = mine || certBusyElsewhere;
    $("cert-password").disabled = mine || certBusyElsewhere;
    $("btn-cert-attach").hidden = mine;
    $("btn-cert-attach").disabled = certBusyElsewhere;
    $("btn-cert-remove").hidden = !mine;
    const busyMsg = "Outro usuário está com um certificado ativo. Aguarde ele sair da página.";
    if (certBusyElsewhere && !mine) {
      setCertMsg(busyMsg, "");
    } else if ($("cert-msg").textContent === busyMsg) {
      setCertMsg("", "");
    }
  }

  function endSession(message, kind) {
    sessionToken = null;
    if (heartbeatTimer) clearInterval(heartbeatTimer);
    heartbeatTimer = null;
    renderCertForm();
    if (message) setCertMsg(message, kind);
  }

  async function sendHeartbeat() {
    if (!sessionToken) return;
    try {
      const r = await fetch(api("/api/v1/session/heartbeat"), {
        method: "POST",
        headers: { "X-Session-Token": sessionToken },
        cache: "no-store",
      });
      if (r.status === 401) {
        endSession("A sessão do certificado expirou. Anexe novamente para retomar a coleta.", "error");
        refreshAll();
      }
    } catch (_) {
      // rede instável: tenta de novo no próximo ciclo (o servidor tolera alguns perdidos)
    }
  }

  $("cert-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const fileInput = $("cert-file");
    const pwdInput = $("cert-password");
    const file = fileInput.files && fileInput.files[0];
    if (!file) {
      setCertMsg("Selecione o arquivo .pfx/.p12.", "error");
      return;
    }
    const btn = $("btn-cert-attach");
    btn.disabled = true;
    setCertMsg("Validando certificado…", "");
    let body = new FormData();
    body.append("pfx", file);
    body.append("password", pwdInput.value);
    // Limpa os campos imediatamente: o navegador não guarda arquivo nem senha.
    pwdInput.value = "";
    fileInput.value = "";
    try {
      const r = await fetch(api("/api/v1/session/certificate"), { method: "POST", body, cache: "no-store" });
      body = null;
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        setCertMsg(data.error || `Falha ao anexar (HTTP ${r.status}).`, "error");
        return;
      }
      sessionToken = data.token;
      const every = Math.max(10, Number(data.heartbeat_s) || 30) * 1000;
      heartbeatTimer = setInterval(sendHeartbeat, every);
      setCertMsg("Certificado anexado. A coleta começa em instantes e para quando você sair da página.", "ok");
      renderCertForm();
      refreshAll();
    } catch (e) {
      setCertMsg("Não foi possível falar com o servidor. Ele pode estar acordando; tente de novo em alguns segundos.", "error");
    } finally {
      body = null;
      btn.disabled = certBusyElsewhere;
    }
  });

  $("btn-cert-remove").addEventListener("click", async () => {
    const token = sessionToken;
    if (!token) return;
    endSession("Certificado removido da memória do servidor.", "ok");
    try {
      await fetch(api("/api/v1/session"), { method: "DELETE", headers: { "X-Session-Token": token } });
    } catch (_) { /* o servidor expira sozinho por falta de heartbeat */ }
    refreshAll();
  });

  // Ao sair/fechar a página o servidor descarta o certificado na hora.
  window.addEventListener("pagehide", () => {
    if (!sessionToken) return;
    const blob = new Blob([sessionToken], { type: "text/plain" });
    navigator.sendBeacon(api("/api/v1/session/end"), blob);
    endSession("", "");
  });

  // Inicialização
  initBrazilMap();
  refreshAll();
  refreshTimer = setInterval(refreshAll, REFRESH_MS);
})();
