(function () {
  const DATA_URL = "data/cineca-events.json";
  const DAY_MS = 864e5;
  // The cron commits only when content changes (at least once a day), so 48h means the pipeline is broken.
  const STALE_MS = 48 * 3600e3;

  const STATE_LABELS = {
    operational: "Operational",
    maintenance: "Maintenance",
    partial: "Partial Outage",
    major: "Major Outage",
    unknown: "Unknown",
  };
  const BANNER_LABELS = {
    operational: "All Systems Operational",
    maintenance: "Maintenance In Progress",
    partial: "Partial Outage",
    major: "Major Outage",
    unknown: "Status Unknown",
  };
  const SEV_RANK = { operational: 0, info: 0, maintenance: 1, partial: 2, major: 3 };
  const SEV_LABELS = {
    info: "Info",
    maintenance: "Maintenance",
    partial: "Partial",
    major: "Major",
  };
  const KIND_LABELS = {
    incident: "Incident",
    scheduled: "Scheduled",
    reminder: "Reminder",
    update: "Update",
    resolved: "Resolved",
    info: "Notice",
  };

  let _cache = null;
  let _loading = null;

  function E(s) {
    return String(s ?? "").replace(/[&<>"]/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])
    );
  }

  function fmtDate(iso, opts) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    // Date-only values are stored as 00:00 UTC; real timestamps are shown in CINECA's local time.
    // Either way the day doesn't shift with the viewer's timezone.
    const timeZone = d.getTime() % DAY_MS === 0 ? "UTC" : "Europe/Rome";
    return d.toLocaleDateString(
      "en-GB",
      { timeZone, ...(opts || { day: "2-digit", month: "short", year: "numeric" }) }
    );
  }

  function fmtRange(start, end) {
    const s = fmtDate(start);
    const e = fmtDate(end);
    if (!start || !end || s === e) return s;
    return `${s} → ${e}`;
  }

  function fmtAge(ms) {
    const h = Math.floor(ms / 3600e3);
    if (h < 1) return "just now";
    if (h < 48) return `${h}h ago`;
    return `${Math.floor(h / 24)}d ago`;
  }

  // Date-only ends (00:00 UTC) mean "the whole day"; timestamped ends are exact.
  function endMs(e) {
    const t = Date.parse(e.end || e.start);
    if (!Number.isFinite(t)) return NaN;
    return t % DAY_MS === 0 ? t + DAY_MS : t;
  }

  function worst(evs) {
    return evs.reduce(
      (w, e) => ((SEV_RANK[e.severity] || 0) > SEV_RANK[w] ? e.severity : w),
      "operational"
    );
  }

  function derive(data, now) {
    const fetched = Date.parse(data.fetched_at || "");
    const age = Number.isFinite(fetched) ? now - fetched : Infinity;
    const stale = age > STALE_MS;

    const relevant = (data.events || []).filter(
      (e) =>
        ["scheduled", "reminder", "incident"].includes(e.kind) &&
        (SEV_RANK[e.severity] || 0) > 0
    );
    const scheduledDays = new Set(
      relevant.filter((e) => e.kind === "scheduled").map((e) => (e.start || "").slice(0, 10))
    );
    const deduped = relevant.filter(
      (e) => e.kind !== "reminder" || !scheduledDays.has((e.start || "").slice(0, 10))
    );

    const active = [];
    const upcoming = [];
    deduped.forEach((e) => {
      const s = Date.parse(e.start);
      if (!Number.isFinite(s)) return;
      if (s <= now && now < endMs(e)) active.push(e);
      else if (s > now && s - now <= 14 * DAY_MS) upcoming.push(e);
    });
    upcoming.sort((a, b) => Date.parse(a.start) - Date.parse(b.start));

    const compState = {};
    (data.components || []).forEach((c) => {
      compState[c.id] = stale
        ? "unknown"
        : worst(active.filter((e) => (e.components || []).includes(c.id)));
    });

    return {
      stale,
      age,
      fetched,
      active,
      upcoming,
      state: stale ? "unknown" : worst(active),
      compState,
    };
  }

  function fetchData(force) {
    if (_cache && !force) return Promise.resolve(_cache);
    if (_loading) return _loading;
    _loading = fetch(DATA_URL, { cache: "no-cache" })
      .then((r) => {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then((j) => {
        _cache = j;
        return j;
      })
      .finally(() => {
        _loading = null;
      });
    return _loading;
  }

  function renderStatusBanner(data, st) {
    const fetchedTxt = Number.isFinite(st.fetched)
      ? new Date(st.fetched).toLocaleString("en-GB", {
          day: "2-digit",
          month: "short",
          year: "numeric",
          hour: "2-digit",
          minute: "2-digit",
        })
      : "never";
    const sub = st.stale
      ? `No feed update for ${Number.isFinite(st.age) ? fmtAge(st.age).replace(" ago", "") : "a while"} · showing last known data`
      : "Leonardo · CINECA newsletter feed";

    return `<div class="cineca-banner cineca-state-${E(st.state)}">
      <div class="cineca-banner-main">
        <span class="cineca-banner-dot"></span>
        <div>
          <div class="cineca-banner-label">${E(BANNER_LABELS[st.state])}</div>
          <div class="cineca-banner-sub">${E(sub)}</div>
        </div>
      </div>
      <div class="cineca-banner-meta">
        <div class="cineca-banner-meta-label">Last update</div>
        <div class="cineca-banner-meta-val mono">${E(fetchedTxt)}</div>
      </div>
    </div>`;
  }

  function renderTimeline(data, compId) {
    const days = (data.daily && data.daily.days) || [];
    const row = (data.daily && data.daily.matrix && data.daily.matrix[compId]) || {};
    return `<div class="cineca-timeline" style="grid-template-columns:repeat(${days.length || 1},1fr)" role="img" aria-label="${days.length}-day status for ${E(compId)}">
      ${days
        .map((d) => {
          const sev = row[d] || "operational";
          return `<span class="cineca-tcell cineca-sev-${E(sev)}" title="${E(d)} · ${E(STATE_LABELS[sev] || sev)}"></span>`;
        })
        .join("")}
    </div>`;
  }

  function renderComponents(data, st) {
    const comps = data.components || [];
    if (!comps.length) return "";
    const uptime = (data.daily && data.daily.uptime) || {};
    const days = (data.daily && data.daily.days) || [];
    const start = days[0] || "—";
    const end = days[days.length - 1] || "—";

    return `<div class="cineca-comp-card">
      <div class="cineca-comp-head">
        <div>
          <div class="cineca-sec-title">Components</div>
          <div class="cineca-sec-sub">${E(days.length || data.history_days || 90)}-day timeline · ${E(start)} → ${E(end)}</div>
        </div>
        <div class="cineca-legend">
          <span class="cineca-legend-item"><span class="cineca-tcell cineca-sev-operational"></span>Operational</span>
          <span class="cineca-legend-item"><span class="cineca-tcell cineca-sev-maintenance"></span>Maintenance</span>
          <span class="cineca-legend-item"><span class="cineca-tcell cineca-sev-partial"></span>Partial</span>
          <span class="cineca-legend-item"><span class="cineca-tcell cineca-sev-major"></span>Major</span>
        </div>
      </div>
      ${comps
        .map((c) => {
          const cur = st.compState[c.id] || "operational";
          const up = uptime[c.id] || {};
          const strict =
            typeof up.strict_pct === "number" ? up.strict_pct.toFixed(2) : "—";
          return `<div class="cineca-comp-row">
            <div class="cineca-comp-name">
              <span class="cineca-dot cineca-sev-${E(cur)}"></span>
              <div>
                <div class="cineca-comp-label">${E(c.label)}</div>
                <div class="cineca-comp-state mono">${E(STATE_LABELS[cur] || cur)}</div>
              </div>
            </div>
            ${renderTimeline(data, c.id)}
            <div class="cineca-comp-uptime">
              <div class="cineca-comp-uptime-val mono">${E(strict)}%</div>
              <div class="cineca-comp-uptime-lbl">uptime</div>
            </div>
          </div>`;
        })
        .join("")}
    </div>`;
  }

  function renderActiveUpcoming(st) {
    if (!st.active.length && !st.upcoming.length) return "";
    const blocks = [];
    if (st.active.length) {
      blocks.push(`<div class="cineca-au-block">
        <div class="cineca-au-head cineca-au-head-active">Active now · ${st.active.length}</div>
        ${st.active.map(renderEventCompact).join("")}
      </div>`);
    }
    if (st.upcoming.length) {
      blocks.push(`<div class="cineca-au-block">
        <div class="cineca-au-head">Upcoming · next 14 days</div>
        ${st.upcoming.map(renderEventCompact).join("")}
      </div>`);
    }
    return `<div class="cineca-au-wrap">${blocks.join("")}</div>`;
  }

  function renderEventCompact(e) {
    const sev = e.severity || "info";
    const kind = e.kind || "info";
    const comps = (e.components || []).join(", ");
    return `<div class="cineca-au-row">
      <span class="chip cineca-chip cineca-chip-${E(sev)}">${E(KIND_LABELS[kind] || kind)}</span>
      <div class="cineca-au-body">
        <a class="cineca-au-title" href="${E(e.link || "#")}" target="_blank" rel="noopener">${E(e.title || "Untitled")}</a>
        <div class="cineca-au-meta mono">${E(fmtRange(e.start, e.end))}${comps ? ` · ${E(comps)}` : ""}</div>
      </div>
    </div>`;
  }

  function renderEvents(data) {
    // Continuations are reopened slices of an earlier outage; their notice is already listed.
    const events = (data.events || []).filter((e) => !e.continues).slice(0, 30);
    if (!events.length) {
      return `<div class="cineca-comp-card"><div class="cineca-sec-title">Recent events</div><div class="cineca-sec-sub">Nothing reported in the last ${E(data.history_days || 90)} days.</div></div>`;
    }
    return `<div class="cineca-comp-card">
      <div class="cineca-comp-head">
        <div>
          <div class="cineca-sec-title">Recent events</div>
          <div class="cineca-sec-sub">Last ${E(data.history_days || 90)} days · sourced from <a href="${E(data.source || "https://www.hpc.cineca.it/feed/")}" target="_blank" rel="noopener">CINECA feed</a></div>
        </div>
      </div>
      <div class="cineca-events">
        ${events
          .map((e) => {
            const sev = e.severity || "info";
            const kind = e.kind || "info";
            const comps = (e.components || []).join(", ");
            const resolvedTxt = e.resolved_at
              ? ` · resolved ${E(fmtDate(e.resolved_at))}`
              : "";
            return `<div class="cineca-event">
              <div class="cineca-event-top">
                <span class="chip cineca-chip cineca-chip-${E(sev)}">${E(KIND_LABELS[kind] || kind)}</span>
                <span class="cineca-event-sev mono">${E(SEV_LABELS[sev] || sev)}</span>
                <span class="cineca-event-date mono">${E(fmtDate(e.pub))}</span>
              </div>
              <a class="cineca-event-title" href="${E(e.link || "#")}" target="_blank" rel="noopener">${E(e.title || "Untitled")}</a>
              <div class="cineca-event-meta mono">${E(fmtRange(e.start, e.end))}${comps ? ` · ${E(comps)}` : ""}${resolvedTxt}</div>
            </div>`;
          })
          .join("")}
      </div>
    </div>`;
  }

  function renderError(msg) {
    return `<div style="margin-top:20px"><div class="banner" style="border-left-color:var(--bad);background:rgba(130,34,53,.04);border-color:rgba(130,34,53,.2)">
      Could not load CINECA status: ${E(msg)}.
    </div></div>`;
  }

  function renderInto(host, data) {
    const st = derive(data, Date.now());
    host.innerHTML = `<div style="margin-top:20px">
      ${renderStatusBanner(data, st)}
      ${renderActiveUpcoming(st)}
      ${renderComponents(data, st)}
      ${renderEvents(data)}
    </div>`;
  }

  function mount() {
    const host = document.getElementById("content");
    if (!host || !host.querySelector("[data-cineca-loading]")) return;
    if (_cache) {
      renderInto(host, _cache);
      return;
    }
    // Only fill the host if the user is still on this tab when the fetch lands.
    const stillHere = () => !!host.querySelector("[data-cineca-loading]");
    fetchData()
      .then((d) => {
        if (stillHere()) renderInto(host, d);
      })
      .catch((err) => {
        if (stillHere()) host.innerHTML = renderError(err.message || String(err));
      });
  }

  window.cinecaStatus = { mount, fetchData, derive };
})();
