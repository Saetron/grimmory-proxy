"use strict";

(() => {
  const initialState = window.INITIAL_MAPPING_STATE || {};
  const PROVIDER_DESCRIPTORS = Array.isArray(initialState.provider_descriptors)
    ? initialState.provider_descriptors
    : [];
  const PROVIDER_LABELS = (() => {
    const labels = {};
    PROVIDER_DESCRIPTORS.forEach((d) => {
      if (d && d.name) labels[String(d.name).toLowerCase()] = String(d.label || d.name);
    });
    if (initialState.provider_labels && typeof initialState.provider_labels === "object") {
      Object.entries(initialState.provider_labels).forEach(([k, v]) => {
        labels[String(k).toLowerCase()] = String(v || k);
      });
    }
    return labels;
  })();
  const SERIES_VOLUME_MAPPING_PROVIDERS = new Set(
    PROVIDER_DESCRIPTORS
      .filter((d) => d && d.name && d.supports_series_volume_mapping)
      .map((d) => String(d.name).toLowerCase())
  );
  const DIRECT_LINK_PREFIXES = (() => {
    const out = ["http://", "https://"];
    const seen = new Set(out);
    PROVIDER_DESCRIPTORS.forEach((d) => {
      (Array.isArray(d?.url_prefixes) ? d.url_prefixes : []).forEach((raw) => {
        const p = String(raw || "").trim().toLowerCase();
        if (p && !seen.has(p)) {
          seen.add(p);
          out.push(p);
        }
      });
    });
    return out;
  })();
  function getAllowedSearchProviders(isSeries) {
    const targetType = isSeries ? "series" : "book";
    if (PROVIDER_DESCRIPTORS.length) {
      return PROVIDER_DESCRIPTORS
        .filter((d) => {
          if (!d || !d.name) return false;
          const types = Array.isArray(d.supported_target_types) ? d.supported_target_types : ["series", "book"];
          return types.includes(targetType);
        })
        .sort((a, b) => Number(a.manual_search_order ?? 100) - Number(b.manual_search_order ?? 100))
        .map((d) => String(d.name).toLowerCase());
    }
    return Array.isArray(initialState.all_providers)
      ? initialState.all_providers.map((p) => String(p).toLowerCase())
      : [];
  }
  const STATUS_LABELS = {
    pending_fetch: "Queued",
    fetching: "Fetching",
    applying: "Applying",
    pending_review: "Ready for Review",
    no_match: "No Match",
    applied: "Applied",
    rejected: "Rejected",
    error: "Error",
  };
  const LIST_FIELDS = new Set(["authors", "tags", "genres", "moods"]);
  const DEFAULT_FIELD_MODES = {
    authors: "fill_missing",
    publisher: "fill_missing",
    language: "fill_missing",
    description: "fill_missing",
    tags: "merge",
    genres: "merge",
    moods: "merge",
    age_rating: "fill_missing",
    content_rating: "fill_missing",
    published_date: "fill_missing",
    isbn: "fill_missing",
  };
  const DIFF_FIELDS = [
    { key: "authors", label: "Authors" },
    { key: "genres", label: "Genres" },
    { key: "tags", label: "Tags" },
    { key: "moods", label: "Moods" },
    { key: "publisher", label: "Publisher" },
    { key: "language", label: "Language" },
    { key: "age_rating", label: "Age Rating" },
    { key: "content_rating", label: "Content Rating" },
    { key: "published_date", label: "Published Date" },
    { key: "isbn", label: "ISBN" },
    { key: "description", label: "Description" },
  ];

  const state = {
    mode: "queue",
    queueLoaded: false,
    statusFilter: "pending_review",
    providerFilter: "",
    page: 0,
    size: 50,
    total: 0,
    items: [],
    selectedQueueId: null,
    selectedItem: null,
    pollTimer: null,
    manualLoaded: false,
    manualPage: 0,
    manualSize: 50,
    manualTotal: 0,
    manualHasMore: false,
    manualLoading: false,
    manualItems: [],
    manualSearchTimer: null,
    preferences: initialState.mapping_preferences || {},
    fieldProviderPriority: Object.assign({}, (initialState.mapping_preferences || {}).mapping_field_provider_priority || {}),
    bwModalItem: null,
    bwModalWriteback: true,
    bwModalFromManualRow: null,
    manualSearchCtx: null,
    missingLoaded: false,
    missingPage: 0,
    missingSize: 25,
    missingTotal: 0,
    missingTotalSeries: 0,
    missingItems: [],
    missingGroups: [],
    missingExpandedState: {},
    missingSearchTimer: null,
    bgQueue: [],
    bgRunning: null,
    bgCompleted: 0,
    bgErrors: 0,
    lastApplySeq: Number(initialState.apply_status?.seq || 0),
  };

  const SERIES_TYPE_LABELS = {
    novel: "Light Novel",
    "light novel": "Light Novel",
    light_novel: "Light Novel",
    manga: "Manga",
    manhwa: "Manhwa",
    manhua: "Manhua",
    comic: "Comic",
    doujinshi: "Doujinshi",
    oel: "OEL",
    audiobook: "Audiobook",
    artbook: "Artbook",
    book: "Book",
  };

  const MEDIA_TYPE_LABELS = {
    light_novel: "Light Novel",
    manga: "Manga",
    manhwa: "Manhwa",
    manhua: "Manhua",
    comic: "Comic",
    doujinshi: "Doujinshi",
    audiobook: "Audiobook",
    artbook: "Artbook",
    book: "Book",
  };

  function formatSeriesTypeLabel(cand) {
    if (!cand) return "";
    const rawType = String(cand.extra?.series_type || "").trim();
    if (rawType) {
      const mapped = SERIES_TYPE_LABELS[rawType.toLowerCase()];
      if (mapped) return mapped;
      return rawType.charAt(0).toUpperCase() + rawType.slice(1);
    }
    const genres = Array.isArray(cand.genres) ? cand.genres : [];
    for (const g of genres) {
      const gl = String(g || "").trim().toLowerCase();
      if (SERIES_TYPE_LABELS[gl]) return SERIES_TYPE_LABELS[gl];
    }
    return "";
  }

  function updateApplyStatusBar(applyStatus) {
    const bar = document.getElementById("mapping-bg-jobs-bar");
    const textEl = document.getElementById("mapping-bg-jobs-text");
    if (!bar || !textEl) return;
    if (!applyStatus || (!applyStatus.is_running && !(applyStatus.queued_count > 0))) {
      bar.style.display = "none";
      return;
    }
    const qCnt = Number(applyStatus.queued_count || 0);
    const suffix = qCnt > 0 ? ` (${qCnt} more queued)` : "";
    const curLabel = applyStatus.current_label || "metadata";
    textEl.textContent = `Background mapping: applying "${curLabel}"${suffix}...`;
    bar.style.display = "flex";
  }

  function setManualRowBadge(manualCtx, text, pillClass = "chip-pill chip-pill-primary") {
    if (!manualCtx || !manualCtx.statusWrap) return;
    clearNode(manualCtx.statusWrap);
    manualCtx.statusWrap.appendChild(el("span", pillClass, text));
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function toSafeHttpUrl(url) {
    if (typeof url !== "string") return null;
    const trimmed = url.trim();
    if (!trimmed) return null;
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol === "https:" || parsed.protocol === "http:") {
        return parsed.href;
      }
    } catch (_) {
      return null;
    }
    return null;
  }

  function showBanner(msg, isError = false) {
    const banner = document.getElementById("mapping-banner");
    if (!banner) return;
    banner.textContent = msg;
    banner.className = isError ? "alert alert-danger" : "alert alert-success";
    banner.style.display = "block";
    window.clearTimeout(banner._hideTimer);
    banner._hideTimer = window.setTimeout(() => {
      banner.style.display = "none";
    }, 6000);
    if (typeof window.showToast === "function") {
      window.showToast(msg, isError ? "danger" : "success");
    }
  }

  async function apiJson(url, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (options.body && typeof options.body === "object" && !(options.body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(url, {
      ...options,
      headers,
      body: options.body && typeof options.body === "object" && !(options.body instanceof FormData)
        ? JSON.stringify(options.body)
        : options.body,
    });
    if (resp.status === 401) {
      window.location.href = "/admin/login";
      throw new Error("Authentication required");
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `Request failed (${resp.status})`);
    }
    return data;
  }

  function updateCounts(counts) {
    if (!counts) return;
    const queued = (counts.pending_fetch || 0) + (counts.fetching || 0) + (counts.applying || 0);
    const map = {
      pending_review: counts.pending_review || 0,
      pending_fetch: queued,
      no_match: counts.no_match || 0,
      applied: counts.applied || 0,
      rejected: counts.rejected || 0,
      error: counts.error || 0,
      total: counts.total || 0,
    };
    Object.entries(map).forEach(([k, v]) => {
      const span = document.getElementById(`count-${k}`);
      if (span) span.textContent = String(v);
    });
    const modeQueue = document.getElementById("count-mode-queue");
    if (modeQueue) modeQueue.textContent = String(map.pending_review);
  }

  function updateMissingCount(count) {
    if (count === undefined || count === null) return;
    const span = document.getElementById("count-mode-missing");
    if (span) span.textContent = String(count);
  }

  function formatAutoUpdateNote(st) {
    if (!st) return "";
    const hrs = Number(st.update_interval_hours ?? 24);
    if (hrs <= 0) return "Auto-update disabled";
    if (!st.installed) return `Checks every ${hrs}h after download`;
    if (st.next_check_at) {
      const dt = new Date(st.next_check_at);
      if (!Number.isNaN(dt.getTime())) {
        return `Every ${hrs}h • next: ${dt.toLocaleString()}`;
      }
    }
    return `Every ${hrs}h`;
  }

  function updateMangaBakaCard(mb) {
    if (!mb) return;
    const badge = document.getElementById("mb-status-badge");
    if (badge) {
      badge.textContent = `MangaBaka: ${mb.installed ? "Installed" : "Not Downloaded"}`;
      badge.className = `chip-pill ${mb.installed ? "chip-pill-success" : "chip-pill-danger"}`;
    }
    const ver = document.getElementById("mb-version");
    if (ver) ver.textContent = mb.dump_date || "—";
    const cnt = document.getElementById("mb-series-count");
    if (cnt) cnt.textContent = mb.series_count ? Number(mb.series_count).toLocaleString() : "—";
    const pathEl = document.getElementById("mb-db-path");
    if (pathEl && mb.db_path) pathEl.textContent = mb.db_path;

    const progBox = document.getElementById("mb-progress-box");
    const progMsg = document.getElementById("mb-progress-msg");
    const progFill = document.getElementById("mb-progress-fill");
    if (progBox) progBox.style.display = mb.is_downloading || mb.error_message ? "block" : "none";
    if (progMsg) progMsg.textContent = mb.error_message ? `Error: ${mb.error_message}` : (mb.stage || "");
    if (progFill) progFill.style.width = `${Math.max(0, Math.min(100, Number(mb.progress_pct || 0)))}%`;
    const nextEl = document.getElementById("mb-next-check");
    if (nextEl) nextEl.textContent = formatAutoUpdateNote(mb);
  }

  function updateBookWalkerCard(bw) {
    if (!bw) return;
    const badge = document.getElementById("bw-db-status-badge");
    if (badge) {
      badge.textContent = `BOOK☆WALKER: ${bw.installed ? "Installed" : "Not Downloaded"}`;
      badge.className = `chip-pill ${bw.installed ? "chip-pill-success" : "chip-pill-danger"}`;
    }
    const ver = document.getElementById("bw-db-version");
    if (ver) ver.textContent = bw.dump_date || "—";
    const cnt = document.getElementById("bw-db-counts");
    if (cnt) {
      cnt.textContent = (bw.series_count || bw.products_count)
        ? `${Number(bw.series_count || 0).toLocaleString()} / ${Number(bw.products_count || 0).toLocaleString()}`
        : "—";
    }
    const pathEl = document.getElementById("bw-db-path");
    if (pathEl && bw.db_path) pathEl.textContent = bw.db_path;

    const progBox = document.getElementById("bw-db-progress-box");
    const progMsg = document.getElementById("bw-db-progress-msg");
    const progFill = document.getElementById("bw-db-progress-fill");
    if (progBox) progBox.style.display = bw.is_downloading || bw.error_message ? "block" : "none";
    if (progMsg) progMsg.textContent = bw.error_message ? `Error: ${bw.error_message}` : (bw.stage || "");
    if (progFill) progFill.style.width = `${Math.max(0, Math.min(100, Number(bw.progress_pct || 0)))}%`;
    const nextEl = document.getElementById("bw-next-check");
    if (nextEl) nextEl.textContent = formatAutoUpdateNote(bw);
  }

  function updateWorkerCard(ws) {
    if (!ws) return;
    const badge = document.getElementById("worker-status-badge");
    const text = document.getElementById("worker-status-text");
    if (badge) {
      badge.textContent = ws.is_running ? "Running" : "Idle";
      badge.className = `chip-pill ${ws.is_running ? "chip-pill-primary" : ""}`;
    }
    if (text) {
      const countsPart = ws.processed_count
        ? ` (${ws.processed_count} checked, ${ws.matched_count || 0} matched, ${ws.error_count || 0} errors)`
        : "";
      text.textContent = `${ws.current_item || "Idle"}${countsPart}`;
    }
  }

  function ensurePolling(active) {
    if (active && !state.pollTimer) {
      state.pollTimer = window.setInterval(async () => {
        try {
          const st = await apiJson("/admin/api/mapping/status");
          updateCounts(st.counts);
          updateMissingCount(st.missing_count);
          updateMangaBakaCard(st.mangabaka_status);
          updateBookWalkerCard(st.bookwalker_status);
          updateWorkerCard(st.worker_status);
          updateApplyStatusBar(st.apply_status);

          const applySeq = Number(st.apply_status?.seq || 0);
          if (applySeq > state.lastApplySeq) {
            state.lastApplySeq = applySeq;
            if (st.apply_status?.last_message) {
              showBanner(st.apply_status.last_message, Boolean(st.apply_status.last_error));
            }
            if (state.mode === "manual") {
              await loadManualCatalog(true);
            } else if (state.mode === "missing") {
              await loadMissingBooks();
            } else {
              await loadQueue(true);
            }
          } else if (state.mode === "queue") {
            await loadQueue(false);
          }

          const stillBusy = Boolean(
            (st.worker_status && st.worker_status.is_running) ||
            (st.apply_status && (st.apply_status.is_running || st.apply_status.queued_count > 0)) ||
            (st.mangabaka_status && st.mangabaka_status.is_downloading) ||
            (st.bookwalker_status && st.bookwalker_status.is_downloading)
          );
          if (!stillBusy) {
            ensurePolling(false);
          }
        } catch (err) {
          console.error("Polling error", err);
        }
      }, 2000);
    } else if (!active && state.pollTimer) {
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function getInspectorFieldModes() {
    const modes = {};
    document.querySelectorAll(".insp-field-mode-select").forEach((sel) => {
      if (sel.dataset.field) modes[sel.dataset.field] = sel.value;
    });
    return modes;
  }

  function applyPresetToInspector(preset) {
    const saved = state.preferences?.mapping_field_modes || {};
    document.querySelectorAll(".insp-field-mode-select").forEach((sel) => {
      const f = sel.dataset.field;
      if (!f) return;
      if (preset === "defaults") {
        sel.value = saved[f] || (LIST_FIELDS.has(f) ? "merge" : "fill_missing");
      } else if (preset === "merge") {
        sel.value = LIST_FIELDS.has(f) ? "merge" : "fill_missing";
      } else if (preset === "fill_missing") {
        sel.value = "fill_missing";
      } else if (preset === "overwrite") {
        sel.value = "overwrite";
      }
    });
  }

  function isBookWalkerSeriesItem(item) {
    if (!item || item.target_type !== "series") return false;
    const prov = String(item.selected_provider || "").toLowerCase();
    if (!SERIES_VOLUME_MAPPING_PROVIDERS.has(prov)) return false;
    const url = typeof item.selected_url === "string" ? item.selected_url.toLowerCase() : "";
    const isSeriesExtra = Boolean(item.proposed_metadata && item.proposed_metadata.extra && item.proposed_metadata.extra.is_series_page);
    return url.includes("/series/") || isSeriesExtra;
  }

  function formatFieldValue(val, fieldKey = "") {
    if (val === null || val === undefined || val === "") return "—";
    if (Array.isArray(val)) {
      if (!val.length) return "—";
      return val
        .map((item) => {
          if (item && typeof item === "object") {
            return item.name ? (item.role ? `${item.name} (${item.role})` : String(item.name)) : JSON.stringify(item);
          }
          return String(item);
        })
        .join(", ");
    }
    const s = String(val);
    const maxLen = fieldKey === "description" ? 2000 : 380;
    return s.length > maxLen ? `${s.slice(0, maxLen)}…` : s;
  }

  function valuesEqual(a, b) {
    return JSON.stringify(a ?? null) === JSON.stringify(b ?? null);
  }

  function renderQueueList() {
    const listEl = document.getElementById("mapping-queue-list");
    const totalEl = document.getElementById("queue-total-label");
    const pageInfoEl = document.getElementById("queue-page-info");
    const prevBtn = document.getElementById("btn-page-prev");
    const nextBtn = document.getElementById("btn-page-next");
    const reapplyAllBtn = document.getElementById("btn-queue-reapply-all");
    const removeAllBtn = document.getElementById("btn-queue-remove-all");
    if (!listEl) return;

    clearNode(listEl);
    if (totalEl) totalEl.textContent = `${state.total} item${state.total === 1 ? "" : "s"}`;
    const activeTabLabel = state.statusFilter ? (STATUS_LABELS[state.statusFilter] || state.statusFilter) : "All";
    if (reapplyAllBtn) {
      reapplyAllBtn.disabled = state.total <= 0;
      reapplyAllBtn.title = `Reapply all items in "${activeTabLabel}" queue (re-queues items without matches)`;
    }
    if (removeAllBtn) {
      removeAllBtn.disabled = state.total <= 0;
      removeAllBtn.title = `Remove all items in "${activeTabLabel}" queue`;
    }
    const totalPages = Math.max(1, Math.ceil(state.total / state.size));
    if (pageInfoEl) pageInfoEl.textContent = `Page ${state.page + 1} of ${totalPages}`;
    if (prevBtn) prevBtn.disabled = state.page <= 0;
    if (nextBtn) nextBtn.disabled = state.page + 1 >= totalPages;

    if (!state.items.length) {
      const empty = el("div", null, "No items in this queue view.");
      empty.style.padding = "1.5rem 0.75rem";
      empty.style.textAlign = "center";
      empty.style.color = "var(--color-text-muted)";
      empty.style.fontSize = "0.84rem";
      listEl.appendChild(empty);
      return;
    }

    state.items.forEach((item) => {
      const card = el("div", `mapping-queue-item${item.id === state.selectedQueueId ? " active" : ""}`);
      card.dataset.queueId = String(item.id);

      const topRow = el("div");
      topRow.style.display = "flex";
      topRow.style.justifyContent = "space-between";
      topRow.style.alignItems = "flex-start";
      topRow.style.gap = "0.4rem";

      const titleEl = el("div", null, item.target_name || `#${item.target_id}`);
      titleEl.style.fontWeight = "600";
      titleEl.style.fontSize = "0.86rem";
      titleEl.style.color = "var(--color-text-strong)";

      const typePill = el("span", "chip-pill", item.target_type === "series" ? "SERIES" : "BOOK");
      topRow.append(titleEl, typePill);

      const metaRow = el("div");
      metaRow.style.display = "flex";
      metaRow.style.gap = "0.4rem";
      metaRow.style.flexWrap = "wrap";
      metaRow.style.marginTop = "0.4rem";
      metaRow.style.fontSize = "0.75rem";
      metaRow.style.color = "var(--color-text-muted)";

      const statusText = STATUS_LABELS[item.status] || item.status;
      metaRow.appendChild(el("span", "chip-pill", statusText));

      if (item.selected_provider) {
        const pct = item.confidence ? ` ${Math.round(item.confidence * 100)}%` : "";
        metaRow.appendChild(
          el("span", "chip-pill chip-pill-primary", `${PROVIDER_LABELS[item.selected_provider] || item.selected_provider}${pct}`)
        );
      }
      const xsrc = item.proposed_metadata?.extra?.crossmatch_source;
      if (item.status === "pending_review" && xsrc === "url_match") {
        metaRow.appendChild(el("span", "chip-pill chip-pill-success", "URL Match"));
      } else if (item.status === "pending_review" && xsrc === "weblink") {
        metaRow.appendChild(el("span", "chip-pill chip-pill-success", "Web Link"));
      } else if (item.status === "pending_review" && xsrc === "title_fallback") {
        metaRow.appendChild(el("span", "chip-pill", "Title Fallback"));
      }

      card.append(topRow, metaRow);
      card.addEventListener("click", () => selectQueueItem(item.id));
      listEl.appendChild(card);
    });
  }

  function syncMappingUrl({ push = false } = {}) {
    if (!window.UrlState) return;
    const payload = { mode: state.mode !== "queue" ? state.mode : null };
    if (state.mode === "queue") {
      const statusParam = state.statusFilter === "" ? "all" : state.statusFilter;
      payload.status = statusParam !== "pending_review" ? statusParam : null;
      payload.provider = state.providerFilter || null;
      payload.page = state.page > 0 ? state.page + 1 : null;
      payload.item = state.selectedQueueId || null;
    } else if (state.mode === "manual") {
      const targetType = document.getElementById("manual-target-type")?.value || "series";
      const libVal = document.getElementById("manual-library-select")?.value || "";
      const langVal = document.getElementById("manual-language-select")?.value || "";
      const pubVal = document.getElementById("manual-publisher-select")?.value || "";
      const searchVal = document.getElementById("manual-search-input")?.value?.trim() || "";
      const missingOnly = Boolean(document.getElementById("manual-missing-only")?.checked);
      const unmappedOnly = Boolean(document.getElementById("manual-unmapped-only")?.checked);
      payload.type = targetType !== "series" ? targetType : null;
      payload.library = libVal || null;
      payload.language = langVal || null;
      payload.publisher = pubVal || null;
      payload.q = searchVal || null;
      payload.missing = missingOnly ? true : null;
      payload.unmapped = unmappedOnly ? true : null;
    } else if (state.mode === "missing") {
      const libVal = document.getElementById("missing-library-select")?.value || "";
      const kindVal = document.getElementById("missing-kind-select")?.value || "";
      const searchVal = document.getElementById("missing-search-input")?.value?.trim() || "";
      const showDismissed = Boolean(document.getElementById("missing-show-dismissed")?.checked);
      payload.library = libVal || null;
      payload.kind = kindVal || null;
      payload.q = searchVal || null;
      payload.dismissed = showDismissed ? true : null;
      payload.page = state.missingPage > 0 ? state.missingPage + 1 : null;
    }
    window.UrlState.write(payload, { replace: !push, keepOnly: [] });
  }

  function updateQueueBulkButtonsState() {
    ["btn-queue-reapply-all", "btn-queue-remove-all"].forEach((id) => {
      const b = document.getElementById(id);
      if (!b) return;
      b.disabled = Boolean(state.providerFilter);
      b.title = state.providerFilter ? "Bulk actions apply to the whole status tab; clear the provider filter to use them." : "";
    });
  }

  async function hydrateMappingFromUrl() {
    const params = window.UrlState ? window.UrlState.read() : new URLSearchParams(window.location.search);
    const rawMode = params.get("mode") || "queue";
    const mode = rawMode === "manual" ? "manual" : (rawMode === "missing" ? "missing" : "queue");

    if (mode === "queue") {
      const rawStatus = params.get("status");
      if (rawStatus === "all") state.statusFilter = "";
      else if (rawStatus && ["pending_review", "pending_fetch", "no_match", "applied", "rejected", "error"].includes(rawStatus)) {
        state.statusFilter = rawStatus;
      } else {
        state.statusFilter = "pending_review";
      }
      document.querySelectorAll("#mapping-status-tabs .tab-btn").forEach((b) => {
        b.classList.toggle("active", (b.dataset.status ?? "") === state.statusFilter);
      });
      const provSel = document.getElementById("queue-provider-filter");
      if (provSel) {
        const pv = params.get("provider") || "";
        if (pv && window.UrlState && window.UrlState.setSelectIfValid(provSel, pv)) {
          state.providerFilter = pv;
        } else {
          provSel.value = "";
          state.providerFilter = "";
        }
      }
      updateQueueBulkButtonsState();
      const parsedPage = parseInt(params.get("page") || "1", 10);
      state.page = Math.max(0, (Number.isFinite(parsedPage) && parsedPage > 0 ? parsedPage : 1) - 1);
      const parsedItem = parseInt(params.get("item") || "", 10);
      state.selectedQueueId = Number.isFinite(parsedItem) && parsedItem > 0 ? parsedItem : null;
      state.selectedItem = null;
    } else if (mode === "manual") {
      const tSel = document.getElementById("manual-target-type");
      if (tSel) {
        const tv = params.get("type") || "series";
        if (!window.UrlState || !window.UrlState.setSelectIfValid(tSel, tv)) tSel.value = "series";
      }
      const libSel = document.getElementById("manual-library-select");
      if (libSel) {
        const lv = params.get("library") || "";
        if (!lv || !window.UrlState || !window.UrlState.setSelectIfValid(libSel, lv)) libSel.value = "";
      }
      const langSel = document.getElementById("manual-language-select");
      if (langSel) {
        const lg = params.get("language") || "";
        if (!lg || !window.UrlState || !window.UrlState.setSelectIfValid(langSel, lg)) langSel.value = "";
      }
      const pubSel = document.getElementById("manual-publisher-select");
      if (pubSel) {
        const pb = params.get("publisher") || "";
        if (!pb || !window.UrlState || !window.UrlState.setSelectIfValid(pubSel, pb)) pubSel.value = "";
      }
      const sInput = document.getElementById("manual-search-input");
      if (sInput) sInput.value = params.get("q") || "";
      const missCb = document.getElementById("manual-missing-only");
      if (missCb) missCb.checked = params.get("missing") === "1" || params.get("missing") === "true";
      const unmapCb = document.getElementById("manual-unmapped-only");
      if (unmapCb) unmapCb.checked = params.get("unmapped") === "1" || params.get("unmapped") === "true";
    } else if (mode === "missing") {
      const libSel = document.getElementById("missing-library-select");
      if (libSel) {
        const lv = params.get("library") || "";
        if (!lv || !window.UrlState || !window.UrlState.setSelectIfValid(libSel, lv)) libSel.value = "";
      }
      const kindSel = document.getElementById("missing-kind-select");
      if (kindSel) {
        const kv = params.get("kind") || "";
        if (!kv || !window.UrlState || !window.UrlState.setSelectIfValid(kindSel, kv)) kindSel.value = "";
      }
      const sInput = document.getElementById("missing-search-input");
      if (sInput) sInput.value = params.get("q") || "";
      const disCb = document.getElementById("missing-show-dismissed");
      if (disCb) disCb.checked = params.get("dismissed") === "1" || params.get("dismissed") === "true";
      const parsedPage = parseInt(params.get("page") || "1", 10);
      state.missingPage = Math.max(0, (Number.isFinite(parsedPage) && parsedPage > 0 ? parsedPage : 1) - 1);
    }

    await switchMode(mode, { syncUrl: false, forceReload: true });
  }

  async function loadQueue(preserveSelection = true) {
    state.queueLoaded = true;
    const params = new URLSearchParams({
      page: String(state.page),
      size: String(state.size),
    });
    if (state.statusFilter) params.set("status", state.statusFilter);
    if (state.providerFilter) params.set("provider", state.providerFilter);

    const data = await apiJson(`/admin/api/mapping/queue?${params.toString()}`);
    state.items = data.items || [];
    state.total = data.total || 0;
    updateCounts(data.counts);

    if (preserveSelection && state.selectedQueueId) {
      const updated = state.items.find((i) => i.id === state.selectedQueueId);
      if (updated) {
        state.selectedItem = updated;
      } else if (state.items.length) {
        state.selectedQueueId = state.items[0].id;
        state.selectedItem = state.items[0];
      } else {
        state.selectedQueueId = null;
        state.selectedItem = null;
      }
    } else if (!state.selectedQueueId && state.items.length) {
      state.selectedQueueId = state.items[0].id;
      state.selectedItem = state.items[0];
    }

    renderQueueList();
    if (state.selectedItem) {
      await renderInspector(state.selectedItem);
    } else {
      renderEmptyInspector();
    }
  }

  function renderEmptyInspector() {
    const empty = document.getElementById("inspector-empty");
    const body = document.getElementById("inspector-body");
    if (empty) empty.style.display = "block";
    if (body) body.style.display = "none";
  }

  async function selectQueueItem(queueId) {
    state.selectedQueueId = queueId;
    state.selectedItem = state.items.find((i) => i.id === queueId) || null;
    syncMappingUrl();
    renderQueueList();
    if (state.selectedItem) {
      await renderInspector(state.selectedItem);
    } else {
      renderEmptyInspector();
    }
  }

  async function refreshPreviewDiff() {
    const item = state.selectedItem;
    const tbody = document.getElementById("insp-diff-tbody");
    const summaryEl = document.getElementById("insp-preview-summary");
    if (!item || !tbody) return;
    clearNode(tbody);

    if (!item.proposed_metadata) {
      if (summaryEl) summaryEl.textContent = "No matched metadata selected yet.";
      const tr = el("tr");
      const td = el("td", null, "Use Manual Search or Paste a Direct URL above to fetch candidate metadata.");
      td.colSpan = 4;
      td.style.padding = "1rem";
      td.style.color = "var(--color-text-muted)";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    const preset = document.getElementById("insp-merge-mode")?.value || "defaults";
    const mergeMode = preset === "defaults" ? "fill_missing" : preset;
    const applyRules = Boolean(document.getElementById("insp-apply-rules")?.checked);
    const fieldModes = getInspectorFieldModes();
    const params = new URLSearchParams({
      merge_mode: mergeMode,
      apply_rules: String(applyRules),
      field_modes: JSON.stringify(fieldModes),
    });

    try {
      const preview = await apiJson(`/admin/api/mapping/queue/${item.id}/preview?${params.toString()}`);
      if (state.selectedItem?.id !== item.id) return;

      const before = preview.before || {};
      const after = preview.after || {};
      const affected = preview.affected_books_count || 0;
      const rulesCount = (preview.matched_rule_ids || []).length;
      if (summaryEl) {
        const spreadTxt = item.target_type === "series"
          ? `Spreads across ${affected} volume(s)`
          : `${affected} book target`;
        const tagsHint = item.proposed_metadata?.extra?.tags_hint;
        const baseSummary = rulesCount
          ? `${spreadTxt} • ${rulesCount} metadata rule(s) matched`
          : spreadTxt;
        summaryEl.textContent = tagsHint ? `${baseSummary} • ${tagsHint}` : baseSummary;
      }

      const changedOnly = Boolean(document.getElementById("insp-diff-changed-only")?.checked);
      let renderedRows = 0;

      const normalizeListItems = (val, key) => {
        if (!Array.isArray(val)) return [];
        return val
          .map((x) => {
            if (key === "authors" && x && typeof x === "object") return String(x.name || "").trim();
            return String(x || "").trim();
          })
          .filter(Boolean);
      };

      DIFF_FIELDS.forEach(({ key, label }) => {
        const beforeVal = before[key];
        const afterVal = after[key];
        const changed = !valuesEqual(beforeVal, afterVal);
        if (changedOnly && !changed) return;
        renderedRows += 1;

        const tr = el("tr");
        if (changed) {
          tr.style.background = "rgba(99, 102, 241, 0.08)";
        }

        const modeSel = document.querySelector(`.insp-field-mode-select[data-field="${key}"]`);
        const curMode = modeSel ? modeSel.value : (LIST_FIELDS.has(key) ? "merge" : "fill_missing");
        const tdApply = el("td");
        tdApply.style.padding = "0.5rem 0.4rem";
        tdApply.style.textAlign = "center";
        tdApply.style.borderTop = "1px solid var(--color-border)";
        tdApply.style.verticalAlign = "top";
        const applyCb = document.createElement("input");
        applyCb.type = "checkbox";
        applyCb.className = "insp-diff-apply-cb";
        applyCb.dataset.field = key;
        applyCb.checked = curMode !== "ignore";
        applyCb.title = curMode === "ignore" ? `Enable applying ${label}` : `Skip applying ${label}`;
        applyCb.setAttribute("aria-label", `Apply ${label}`);
        applyCb.addEventListener("change", () => {
          if (!modeSel) return;
          if (applyCb.checked) {
            modeSel.value = modeSel.dataset.prevMode || DEFAULT_FIELD_MODES[key] || (LIST_FIELDS.has(key) ? "merge" : "fill_missing");
          } else {
            if (modeSel.value !== "ignore") modeSel.dataset.prevMode = modeSel.value;
            modeSel.value = "ignore";
          }
          refreshPreviewDiff();
        });
        tdApply.appendChild(applyCb);

        const tdField = el("td", null, label);
        tdField.style.padding = "0.5rem 0.65rem";
        tdField.style.fontWeight = "600";
        tdField.style.color = "var(--color-text-strong)";
        tdField.style.borderTop = "1px solid var(--color-border)";
        tdField.style.verticalAlign = "top";

        const tdBefore = el("td");
        tdBefore.style.padding = "0.5rem 0.65rem";
        tdBefore.style.color = "var(--color-text-muted)";
        tdBefore.style.borderTop = "1px solid var(--color-border)";
        tdBefore.style.verticalAlign = "top";

        const tdAfter = el("td");
        tdAfter.style.padding = "0.5rem 0.65rem";
        tdAfter.style.color = changed ? "var(--color-text-strong)" : "var(--color-text-secondary)";
        tdAfter.style.fontWeight = changed ? "600" : "400";
        tdAfter.style.borderTop = "1px solid var(--color-border)";
        tdAfter.style.verticalAlign = "top";

        if (LIST_FIELDS.has(key) && changed) {
          const bList = normalizeListItems(beforeVal, key);
          const aList = normalizeListItems(afterVal, key);
          const bSet = new Set(bList.map((s) => s.toLowerCase()));
          const aSet = new Set(aList.map((s) => s.toLowerCase()));
          tdBefore.textContent = formatFieldValue(beforeVal, key);
          const pillWrap = el("div");
          pillWrap.style.display = "flex";
          pillWrap.style.flexWrap = "wrap";
          pillWrap.style.gap = "0.3rem";
          aList.forEach((itemText) => {
            const isNew = !bSet.has(itemText.toLowerCase());
            pillWrap.appendChild(
              el("span", isNew ? "chip-pill chip-pill-success" : "chip-pill", isNew ? `+ ${itemText}` : itemText)
            );
          });
          bList.forEach((itemText) => {
            if (!aSet.has(itemText.toLowerCase())) {
              pillWrap.appendChild(el("span", "chip-pill chip-pill-danger diff-chip-removed", `− ${itemText}`));
            }
          });
          if (!pillWrap.children.length) {
            tdAfter.textContent = "(empty)";
          } else {
            tdAfter.appendChild(pillWrap);
          }
        } else if (key === "description") {
          const beforeWrap = el("div", null, formatFieldValue(beforeVal, key));
          beforeWrap.style.whiteSpace = "pre-wrap";
          beforeWrap.style.wordBreak = "break-word";
          beforeWrap.style.maxHeight = "220px";
          beforeWrap.style.overflowY = "auto";
          tdBefore.appendChild(beforeWrap);

          const afterWrap = el("div", null, formatFieldValue(afterVal, key));
          afterWrap.style.whiteSpace = "pre-wrap";
          afterWrap.style.wordBreak = "break-word";
          afterWrap.style.maxHeight = "220px";
          afterWrap.style.overflowY = "auto";
          tdAfter.appendChild(afterWrap);
        } else {
          tdBefore.textContent = formatFieldValue(beforeVal, key);
          tdAfter.textContent = formatFieldValue(afterVal, key);
        }

        tr.append(tdApply, tdField, tdBefore, tdAfter);
        tbody.appendChild(tr);
      });

      if (changedOnly && renderedRows === 0) {
        const tr = el("tr");
        const td = el("td", null, "No fields changed with current settings.");
        td.colSpan = 4;
        td.style.padding = "1rem";
        td.style.textAlign = "center";
        td.style.color = "var(--color-text-muted)";
        tr.appendChild(td);
        tbody.appendChild(tr);
      }
    } catch (err) {
      if (summaryEl) summaryEl.textContent = `Preview failed: ${err.message}`;
    }
  }

  async function renderInspector(item) {
    const empty = document.getElementById("inspector-empty");
    const body = document.getElementById("inspector-body");
    if (empty) empty.style.display = "none";
    if (body) body.style.display = "block";

    const typeBadge = document.getElementById("insp-type-badge");
    if (typeBadge) typeBadge.textContent = item.target_type === "series" ? "SERIES" : "BOOK";

    const titleEl = document.getElementById("insp-title");
    if (titleEl) titleEl.textContent = item.target_name || `Target #${item.target_id}`;

    const subEl = document.getElementById("insp-subtitle");
    if (subEl) {
      const provText = item.selected_provider ? (PROVIDER_LABELS[item.selected_provider] || item.selected_provider) : "No provider selected";
      const confText = item.confidence ? `${Math.round(item.confidence * 100)}% confidence` : "";
      subEl.textContent = [STATUS_LABELS[item.status] || item.status, provText, confText].filter(Boolean).join(" • ");
    }

    const linkWrap = document.getElementById("insp-source-link-wrap");
    if (linkWrap) {
      clearNode(linkWrap);
      const safeHref = toSafeHttpUrl(item.selected_url);
      if (safeHref) {
        const a = el("a", "btn btn-secondary btn-sm", "Open Source Page");
        a.href = safeHref;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        linkWrap.appendChild(a);
      }
    }

    const errBox = document.getElementById("insp-error-box");
    if (errBox) {
      if (item.error_message) {
        errBox.textContent = item.error_message;
        errBox.style.display = "block";
      } else {
        errBox.style.display = "none";
      }
    }

    const searchInput = document.getElementById("insp-search-input");
    if (searchInput) searchInput.value = item.target_name || "";

    const candWrap = document.getElementById("insp-candidates");
    if (candWrap) {
      clearNode(candWrap);
      const cands = Array.isArray(item.candidates) ? item.candidates : [];
      if (!cands.length) {
        const none = el("span", null, "No candidates yet.");
        none.style.fontSize = "0.8rem";
        none.style.color = "var(--color-text-muted)";
        candWrap.appendChild(none);
      } else {
        cands.forEach((c, idx) => {
          const isSelected =
            c.provider === item.selected_provider &&
            String(c.external_id || "") === String(item.selected_external_id || "");
          const btn = el(
            "button",
            `tab-btn${isSelected ? " active" : ""}`,
            `${PROVIDER_LABELS[c.provider] || c.provider} • ${Math.round((c.confidence || 0) * 100)}% • ${c.title || c.external_id || "Match"}`
          );
          btn.type = "button";
          btn.addEventListener("click", async () => {
            try {
              const res = await apiJson(`/admin/api/mapping/queue/${item.id}/select`, {
                method: "POST",
                body: { candidate_index: idx },
              });
              state.selectedItem = res.item;
              updateCounts(res.counts);
              const idxInList = state.items.findIndex((x) => x.id === item.id);
              if (idxInList >= 0) state.items[idxInList] = res.item;
              renderQueueList();
              await renderInspector(res.item);
            } catch (err) {
              showBanner(err.message, true);
            }
          });
          candWrap.appendChild(btn);
        });
      }
    }

    const hasProposal = Boolean(item.proposed_metadata);
    const btnApproveWb = document.getElementById("btn-approve-writeback");
    const btnApproveLocal = document.getElementById("btn-approve-local");
    if (btnApproveWb) btnApproveWb.disabled = !hasProposal;
    if (btnApproveLocal) btnApproveLocal.disabled = !hasProposal;

    await refreshPreviewDiff();
  }

  function advanceToNextAfterMutation(removedId) {
    const oldIdx = state.items.findIndex((i) => i.id === removedId);
    state.items = state.items.filter((i) => i.id !== removedId);
    if (state.items.length) {
      const nextIdx = Math.min(Math.max(0, oldIdx), state.items.length - 1);
      state.selectedQueueId = state.items[nextIdx].id;
      state.selectedItem = state.items[nextIdx];
    } else {
      state.selectedQueueId = null;
      state.selectedItem = null;
    }
    renderQueueList();
    if (state.selectedItem) {
      renderInspector(state.selectedItem);
    } else {
      loadQueue(false);
    }
  }

  async function applySeriesFallbackDirectly(item, writeback, manualCtx = null) {
    const preset = document.getElementById("insp-merge-mode")?.value || "defaults";
    const mergeMode = preset === "defaults" ? "fill_missing" : preset;
    const applyRules = Boolean(
      state.mode === "manual"
        ? (state.preferences?.mapping_apply_rules ?? true)
        : (document.getElementById("insp-apply-rules")?.checked ?? true)
    );
    const fieldModes = state.mode === "manual"
      ? { ...DEFAULT_FIELD_MODES, ...(state.preferences?.mapping_field_modes || {}) }
      : getInspectorFieldModes();

    const res = await apiJson(`/admin/api/mapping/queue/${item.id}/approve`, {
      method: "POST",
      body: {
        merge_mode: mergeMode,
        field_modes: fieldModes,
        apply_rules: applyRules,
        writeback,
        background: true,
      },
    });
    updateCounts(res.counts);
    updateMissingCount(res.missing_count);
    updateApplyStatusBar(res.apply_status);
    showBanner(`Queued "${item.target_name || item.series_name || ""}" to apply in background.`);
    if (manualCtx && manualCtx.row && res.item) {
      manualCtx.row.queue_id = res.item.id;
      manualCtx.row.queue_status = res.item.status;
      manualCtx.row.error_message = res.item.error_message;
      renderManualRowStatus(manualCtx.row, manualCtx.statusWrap);
    }
    if (state.mode === "queue") {
      if (state.statusFilter === "pending_review" || state.statusFilter === "no_match") {
        advanceToNextAfterMutation(item.id);
      } else {
        await loadQueue(true);
      }
    }
    ensurePolling(true);
  }

  async function handleApprove(writeback) {
    const item = state.selectedItem;
    if (!item) return;
    if (isBookWalkerSeriesItem(item)) {
      await openBookWalkerSeriesModal(item, writeback, null);
      return;
    }
    try {
      await applySeriesFallbackDirectly(item, writeback, null);
    } catch (err) {
      showBanner(err.message, true);
    }
  }

  function closeBookWalkerSeriesModal() {
    const modal = document.getElementById("bw-series-modal");
    if (modal) modal.style.display = "none";
    state.bwModalItem = null;
    state.bwModalFromManualRow = null;
  }

  function setBwModalStatus(msg, isError = false) {
    const box = document.getElementById("bw-modal-status");
    if (!box) return;
    if (!msg) {
      box.style.display = "none";
      return;
    }
    box.textContent = msg;
    box.className = isError ? "alert alert-danger" : "alert alert-success";
    box.style.display = "block";
  }

  async function openBookWalkerSeriesModal(item, writeback, manualRowCtx) {
    state.bwModalItem = item;
    state.bwModalWriteback = Boolean(writeback);
    state.bwModalFromManualRow = manualRowCtx || null;

    const modal = document.getElementById("bw-series-modal");
    const tbody = document.getElementById("bw-modal-tbody");
    const titleEl = document.getElementById("bw-modal-title");
    const confirmBtn = document.getElementById("btn-bw-modal-confirm");
    if (!modal || !tbody) return;

    const provLabel = PROVIDER_LABELS[item.selected_provider] || "BOOK☆WALKER";
    if (titleEl) titleEl.textContent = `Map ${provLabel} Volumes / Chapters — ${item.target_name || item.series_name || ""}`;
    clearNode(tbody);
    setBwModalStatus(`Loading volumes and chapters from ${provLabel}...`);
    if (confirmBtn) confirmBtn.disabled = true;
    modal.style.display = "flex";

    try {
      const plan = await apiJson(`/admin/api/mapping/queue/${item.id}/bookwalker-series-map`);
      const books = plan.books || [];
      const entries = plan.entries || [];
      clearNode(tbody);

      if (!books.length) {
        setBwModalStatus("No active local books found in this series.", true);
        return;
      }

      books.forEach((b) => {
        const tr = el("tr");
        const tdBook = el("td");
        tdBook.style.padding = "0.5rem 0.65rem";
        tdBook.style.borderTop = "1px solid var(--color-border)";
        tdBook.style.verticalAlign = "middle";
        const strong = el("strong", null, b.name || `Book #${b.book_id}`);
        strong.style.color = "var(--color-text-strong)";
        tdBook.appendChild(strong);
        if (b.extracted_number !== null && b.extracted_number !== undefined) {
          const hint = el("div", null, `Detected #${b.extracted_number}`);
          hint.style.fontSize = "0.72rem";
          hint.style.color = "var(--color-text-muted)";
          tdBook.appendChild(hint);
        }

        const tdSel = el("td");
        tdSel.style.padding = "0.5rem 0.65rem";
        tdSel.style.borderTop = "1px solid var(--color-border)";
        const sel = document.createElement("select");
        sel.className = "form-control bw-entry-select";
        sel.dataset.bookId = String(b.book_id);
        sel.style.fontSize = "0.8rem";

        const optSkip = document.createElement("option");
        optSkip.value = "__skip__";
        optSkip.textContent = "— Skip this book —";
        sel.appendChild(optSkip);

        const optFallback = document.createElement("option");
        optFallback.value = "__series__";
        optFallback.textContent = "— Use series overview fallback —";
        sel.appendChild(optFallback);

        entries.forEach((entry) => {
          const opt = document.createElement("option");
          opt.value = entry.url;
          const kindTag = entry.kind === "chapter" ? "Ch" : "Vol";
          opt.textContent = `[${kindTag}] ${entry.label}`;
          if (b.suggested_url && b.suggested_url === entry.url) {
            opt.selected = true;
          }
          sel.appendChild(opt);
        });

        tdSel.appendChild(sel);
        tr.append(tdBook, tdSel);
        tbody.appendChild(tr);
      });

      if (entries.length) {
        setBwModalStatus(`Found ${entries.length} BookWalker volume/chapter item(s). Review the suggested matches and confirm.`, false);
      } else {
        setBwModalStatus("No individual volume or chapter links were listed on this BookWalker series page. You can apply series metadata fallback or cancel.", true);
      }
      if (confirmBtn) confirmBtn.disabled = false;
    } catch (err) {
      setBwModalStatus(`Failed to fetch BookWalker series listing: ${err.message}`, true);
    }
  }

  async function confirmBookWalkerSeriesMapping() {
    const item = state.bwModalItem;
    if (!item) return;

    const mappings = [];
    document.querySelectorAll(".bw-entry-select").forEach((sel) => {
      const bid = Number(sel.dataset.bookId);
      const val = sel.value;
      if (val === "__skip__") {
        mappings.push({ book_id: bid, url: null, use_series_fallback: false });
      } else if (val === "__series__") {
        mappings.push({ book_id: bid, url: null, use_series_fallback: true });
      } else {
        mappings.push({ book_id: bid, url: val, use_series_fallback: false });
      }
    });

    const applyRules = Boolean(
      state.mode === "manual"
        ? (state.preferences?.mapping_apply_rules ?? true)
        : (document.getElementById("insp-apply-rules")?.checked ?? state.preferences?.mapping_apply_rules ?? true)
    );
    const fieldModes = state.mode === "manual"
      ? { ...DEFAULT_FIELD_MODES, ...(state.preferences?.mapping_field_modes || {}) }
      : { ...DEFAULT_FIELD_MODES, ...getInspectorFieldModes() };
    const writeback = Boolean(state.bwModalWriteback);
    const manualCtx = state.bwModalFromManualRow;
    const jobLabel = item.target_name || item.series_name || `Series #${item.target_id}`;

    // Close modal immediately and hand off to the server-side background apply queue
    closeBookWalkerSeriesModal();
    setManualRowBadge(manualCtx, "Applying...", "chip-pill chip-pill-primary");
    try {
      const res = await apiJson(`/admin/api/mapping/queue/${item.id}/bookwalker-series-apply`, {
        method: "POST",
        body: {
          mappings,
          field_modes: fieldModes,
          apply_rules: applyRules,
          writeback,
          background: true,
        },
      });
      updateCounts(res.counts);
      updateMissingCount(res.missing_count);
      updateApplyStatusBar(res.apply_status);
      showBanner(`Queued "${jobLabel}" to apply in background.`);
      if (manualCtx && manualCtx.row && res.item) {
        manualCtx.row.queue_id = res.item.id;
        manualCtx.row.queue_status = res.item.status;
        manualCtx.row.error_message = res.item.error_message;
        renderManualRowStatus(manualCtx.row, manualCtx.statusWrap);
      }
      if (state.mode === "queue") {
        if (state.statusFilter === "pending_review" || state.statusFilter === "no_match") {
          advanceToNextAfterMutation(item.id);
        } else {
          await loadQueue(true);
        }
      }
      ensurePolling(true);
    } catch (err) {
      if (manualCtx && manualCtx.row) {
        manualCtx.row.error_message = err.message;
        renderManualRowStatus(manualCtx.row, manualCtx.statusWrap);
      }
      showBanner(`Failed to queue "${jobLabel}": ${err.message}`, true);
    }
  }

  function bindEvents() {
    document.getElementById("btn-mb-download")?.addEventListener("click", async () => {
      try {
        const res = await apiJson("/admin/api/mapping/mangabaka/download", { method: "POST", body: { force: false } });
        updateMangaBakaCard(res.mangabaka_status);
        showBanner(
          res.status === "already_running"
            ? "MangaBaka DB download is already running."
            : "MangaBaka DB download started."
        );
        if (res.mangabaka_status?.is_downloading) ensurePolling(true);
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("btn-mb-force")?.addEventListener("click", async () => {
      try {
        const res = await apiJson("/admin/api/mapping/mangabaka/download", { method: "POST", body: { force: true } });
        updateMangaBakaCard(res.mangabaka_status);
        showBanner("MangaBaka DB re-download started.");
        ensurePolling(true);
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("btn-bw-db-download")?.addEventListener("click", async () => {
      try {
        const res = await apiJson("/admin/api/mapping/bookwalker/download", { method: "POST", body: { force: false } });
        updateBookWalkerCard(res.bookwalker_status);
        showBanner(
          res.status === "already_running"
            ? "BOOK☆WALKER DB download is already running."
            : "BOOK☆WALKER DB download started."
        );
        if (res.bookwalker_status?.is_downloading) ensurePolling(true);
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("btn-bw-db-force")?.addEventListener("click", async () => {
      try {
        const res = await apiJson("/admin/api/mapping/bookwalker/download", { method: "POST", body: { force: true } });
        updateBookWalkerCard(res.bookwalker_status);
        showBanner("BOOK☆WALKER DB re-download started.");
        ensurePolling(true);
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("map-library-select")?.addEventListener("change", (ev) => {
      const libId = String(ev.target?.value || "").trim();
      const libMap = state.preferences?.mapping_library_providers || {};
      const configured = libId && Array.isArray(libMap[libId]) && libMap[libId].length
        ? libMap[libId]
        : (initialState.default_providers || ["mangabaka", "jnovel", "bookwalker"]);
      const targetSet = new Set(configured);
      document.querySelectorAll(".enqueue-provider-cb").forEach((cb) => {
        cb.checked = targetSet.has(cb.value);
      });
    });

    document.getElementById("btn-enqueue-items")?.addEventListener("click", async () => {
      const targetType = document.getElementById("map-target-type")?.value || "series";
      const libRaw = document.getElementById("map-library-select")?.value;
      const providers = Array.from(document.querySelectorAll(".enqueue-provider-cb:checked")).map((cb) => cb.value);
      const missingOnly = Boolean(document.getElementById("map-missing-only")?.checked);
      const includeRejected = Boolean(document.getElementById("map-include-rejected")?.checked);
      const autoStart = Boolean(document.getElementById("map-auto-start")?.checked);

      try {
        const res = await apiJson("/admin/api/mapping/enqueue", {
          method: "POST",
          body: {
            target_type: targetType,
            library_id: libRaw ? Number(libRaw) : null,
            missing_only: missingOnly,
            providers,
            include_rejected: includeRejected,
            auto_start: autoStart,
          },
        });
        updateCounts(res.counts);
        if (res.worker) updateWorkerCard(res.worker);
        showBanner(`Scanned ${res.total_evaluated || 0} catalog item(s): enqueued ${res.queued || 0} new queue item(s).`);
        if (res.worker?.is_running) ensurePolling(true);
        await loadQueue(true);
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("btn-worker-start")?.addEventListener("click", async () => {
      try {
        const res = await apiJson("/admin/api/mapping/worker/start", { method: "POST" });
        updateWorkerCard(res);
        showBanner("Mapping fetch worker started.");
        ensurePolling(true);
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("btn-worker-stop")?.addEventListener("click", async () => {
      try {
        const res = await apiJson("/admin/api/mapping/worker/stop", { method: "POST" });
        updateWorkerCard(res);
        showBanner("Mapping fetch worker stopped.");
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("btn-clear-finished")?.addEventListener("click", async () => {
      try {
        const r1 = await apiJson("/admin/api/mapping/queue/clear", { method: "POST", body: { status: "applied" } });
        const r2 = await apiJson("/admin/api/mapping/queue/clear", { method: "POST", body: { status: "rejected" } });
        updateCounts(r2.counts);
        showBanner(`Cleared ${(r1.removed || 0) + (r2.removed || 0)} finished queue item(s).`);
        await loadQueue(true);
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("btn-queue-reapply-all")?.addEventListener("click", async () => {
      if (state.total <= 0) return;
      const tabLabel = state.statusFilter ? (STATUS_LABELS[state.statusFilter] || state.statusFilter) : "All";
      if (!window.confirm(`Reapply all ${state.total} item(s) in "${tabLabel}"?\n\nItems with matched metadata will be re-applied using your saved policies & rules; items without matches will be re-queued for fetching.`)) {
        return;
      }
      const btn = document.getElementById("btn-queue-reapply-all");
      const origText = btn ? btn.textContent : "Reapply All";
      if (btn) {
        btn.disabled = true;
        btn.textContent = "Reapplying...";
      }
      try {
        const res = await apiJson("/admin/api/mapping/queue/reapply", {
          method: "POST",
          body: { status: state.statusFilter || null },
        });
        updateCounts(res.counts);
        if (res.worker) updateWorkerCard(res.worker);
        if (res.worker?.is_running) ensurePolling(true);
        const parts = [];
        if (res.applied_items) {
          parts.push(`reapplied ${res.applied_items} item(s) (${res.affected_books || 0} book(s), ${res.written_back_books || 0} written back)`);
        }
        if (res.requeued_items) {
          parts.push(`re-queued ${res.requeued_items} item(s) for fetching`);
        }
        if (!parts.length) parts.push("no items required updates");
        const errSuffix = res.error_count ? ` — ${res.error_count} error(s)` : "";
        showBanner(`"${tabLabel}": ${parts.join(", ")}${errSuffix}.`, Boolean(res.error_count));
        await loadQueue(true);
      } catch (err) {
        showBanner(err.message, true);
      } finally {
        if (btn) {
          btn.textContent = origText;
          btn.disabled = state.total <= 0;
        }
      }
    });

    document.getElementById("btn-queue-remove-all")?.addEventListener("click", async () => {
      if (state.total <= 0) return;
      const tabLabel = state.statusFilter ? (STATUS_LABELS[state.statusFilter] || state.statusFilter) : "All";
      if (!window.confirm(`Remove all ${state.total} item(s) from the "${tabLabel}" queue?`)) {
        return;
      }
      const btn = document.getElementById("btn-queue-remove-all");
      if (btn) btn.disabled = true;
      try {
        const res = await apiJson("/admin/api/mapping/queue/clear", {
          method: "POST",
          body: { status: state.statusFilter || null },
        });
        updateCounts(res.counts);
        if (res.worker) updateWorkerCard(res.worker);
        state.selectedQueueId = null;
        state.selectedItem = null;
        state.page = 0;
        showBanner(`Removed ${res.removed || 0} item(s) from "${tabLabel}".`);
        await loadQueue(false);
      } catch (err) {
        showBanner(err.message, true);
      } finally {
        if (btn) btn.disabled = state.total <= 0;
      }
    });

    document.querySelectorAll("#mapping-status-tabs .tab-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        document.querySelectorAll("#mapping-status-tabs .tab-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.statusFilter = btn.dataset.status ?? "";
        state.page = 0;
        state.selectedQueueId = null;
        state.selectedItem = null;
        syncMappingUrl({ push: true });
        await loadQueue(false);
      });
    });

    document.getElementById("queue-provider-filter")?.addEventListener("change", async (ev) => {
      state.providerFilter = ev.target.value || "";
      state.page = 0;
      state.selectedQueueId = null;
      state.selectedItem = null;
      updateQueueBulkButtonsState();
      syncMappingUrl();
      await loadQueue(false);
    });

    document.getElementById("btn-page-prev")?.addEventListener("click", async () => {
      if (state.page > 0) {
        state.page -= 1;
        syncMappingUrl();
        await loadQueue(false);
      }
    });

    document.getElementById("btn-page-next")?.addEventListener("click", async () => {
      const totalPages = Math.max(1, Math.ceil(state.total / state.size));
      if (state.page + 1 < totalPages) {
        state.page += 1;
        syncMappingUrl();
        await loadQueue(false);
      }
    });

    document.getElementById("btn-insp-search")?.addEventListener("click", async () => {
      const item = state.selectedItem;
      if (!item) return;
      const query = document.getElementById("insp-search-input")?.value?.trim() || "";
      try {
        const res = await apiJson(`/admin/api/mapping/queue/${item.id}/search`, {
          method: "POST",
          body: { query },
        });
        state.selectedItem = res.item;
        updateCounts(res.counts);
        const idx = state.items.findIndex((i) => i.id === item.id);
        if (idx >= 0) state.items[idx] = res.item;
        renderQueueList();
        await renderInspector(res.item);
        showBanner(
          res.item?.proposed_metadata
            ? `Fetched match from ${PROVIDER_LABELS[res.item.selected_provider] || res.item.selected_provider}.`
            : "No matches found for query."
        );
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("insp-merge-mode")?.addEventListener("change", (ev) => {
      applyPresetToInspector(ev.target.value);
      refreshPreviewDiff();
    });
    document.getElementById("insp-apply-rules")?.addEventListener("change", refreshPreviewDiff);
    document.querySelectorAll(".insp-field-mode-select").forEach((sel) => {
      sel.addEventListener("change", refreshPreviewDiff);
    });

    document.getElementById("btn-crossmatch-bw-mb")?.addEventListener("click", async () => {
      const btn = document.getElementById("btn-crossmatch-bw-mb");
      const orig = btn ? btn.textContent : "";
      if (btn) {
        btn.disabled = true;
        btn.textContent = "Cross-matching...";
      }
      try {
        const res = await apiJson("/admin/api/mapping/crossmatch-bookwalker-mangabaka", { method: "POST" });
        if (res.counts) updateCounts(res.counts);
        showBanner(
          `Checked ${res.checked || 0} BOOK☆WALKER target(s): ` +
          `${res.url_matches || 0} URL match(es), ${res.title_fallbacks || 0} title fallback(s) — ` +
          `${res.queued_review || 0} queued for review, ${res.auto_applied || 0} auto-applied.`
        );
        await loadQueue(false);
        if (state.manualLoaded) await loadManualCatalog(true);
      } catch (err) {
        showBanner(`Cross-match failed: ${err.message}`, true);
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = orig || "Cross-Match MangaBaka";
        }
      }
    });

    document.getElementById("btn-scan-weblinks")?.addEventListener("click", async () => {
      const btn = document.getElementById("btn-scan-weblinks");
      const orig = btn ? btn.textContent : "";
      if (btn) {
        btn.disabled = true;
        btn.textContent = "Scanning...";
      }
      try {
        const res = await apiJson("/admin/api/mapping/scan-weblinks", { method: "POST" });
        if (res.counts) updateCounts(res.counts);
        const byProv = res.by_provider && typeof res.by_provider === "object" ? res.by_provider : {};
        const skippedUnready = Object.entries(byProv)
          .filter(([, info]) => info && info.skipped_reason && info.skipped_reason !== "disabled")
          .map(([prov, info]) => `${PROVIDER_LABELS[prov] || prov} (${info.skipped_reason})`);
        const breakdown = Object.entries(byProv)
          .filter(([, info]) => info && !info.skipped_reason)
          .map(([prov, info]) => `${PROVIDER_LABELS[prov] || prov}: ${info.queued || 0} queued`)
          .join(", ");
        const suffix = skippedUnready.length ? ` Skipped: ${skippedUnready.join(", ")}.` : "";
        const detail = breakdown ? ` [${breakdown}]` : "";
        showBanner(
          `Scanned ${res.scanned || 0} candidate book(s): ` +
          `${res.matched || 0} Web Link(s) found — ` +
          `${res.queued || 0} queued${res.worker_started ? " (worker started)" : ""}, ${res.skipped_existing || 0} skipped.${detail}${suffix}`
        );
        await loadQueue(false);
        if (state.manualLoaded) await loadManualCatalog(true);
      } catch (err) {
        showBanner(`Web Link scan failed: ${err.message}`, true);
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = orig || "Link Web Links";
        }
      }
    });

    document.getElementById("btn-scan-isbn")?.addEventListener("click", async () => {
      const btn = document.getElementById("btn-scan-isbn");
      const orig = btn ? btn.textContent : "";
      const libVal = document.getElementById("map-library-select")?.value || "";
      if (btn) {
        btn.disabled = true;
        btn.textContent = "Scanning...";
      }
      try {
        const body = libVal ? { library_id: Number(libVal) } : {};
        const res = await apiJson("/admin/api/mapping/scan-isbn", { method: "POST", body });
        if (res.counts) updateCounts(res.counts);
        showBanner(
          `ISBN scan checked ${res.scanned || 0} book(s): ${res.matched || 0} with ISBN — ` +
          `${res.queued || 0} queued${res.worker_started ? " (worker started)" : ""}, ${res.skipped_existing || 0} skipped.`
        );
        await loadQueue(false);
        if (state.manualLoaded) await loadManualCatalog(true);
      } catch (err) {
        showBanner(`ISBN scan failed: ${err.message}`, true);
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = orig || "Auto-Match by ISBN";
        }
      }
    });

    async function runTestProviderUrl() {
      const input = document.getElementById("test-url-input");
      const typeSel = document.getElementById("test-url-target-type");
      const resultEl = document.getElementById("test-url-result");
      const btn = document.getElementById("btn-test-url");
      const url = (input?.value || "").trim();
      if (!url) {
        showBanner("Please paste a provider URL to inspect.", true);
        return;
      }
      if (btn) {
        btn.disabled = true;
        btn.textContent = "Inspecting...";
      }
      try {
        const res = await apiJson("/admin/api/mapping/test-url", {
          method: "POST",
          body: { url, target_type: typeSel?.value || "book" },
        });
        if (!resultEl) return;
        clearNode(resultEl);
        resultEl.style.display = "block";
        if (!res.matched || !res.candidate) {
          resultEl.appendChild(el("div", "alert alert-danger", `Provider '${res.provider_label || res.provider}' returned no match for this URL.`));
          return;
        }
        const c = res.candidate;
        const card = el("div");
        card.style.padding = "0.75rem";
        card.style.borderRadius = "var(--radius-md)";
        card.style.border = "1px solid var(--color-border)";
        card.style.background = "rgba(255, 255, 255, 0.02)";

        const hdr = el("div");
        hdr.style.display = "flex";
        hdr.style.gap = "0.5rem";
        hdr.style.flexWrap = "wrap";
        hdr.style.alignItems = "center";
        hdr.style.marginBottom = "0.45rem";
        hdr.appendChild(el("span", "chip-pill chip-pill-primary", res.provider_label || res.provider));
        if (res.is_series_volume_mapping) {
          hdr.appendChild(el("span", "chip-pill chip-pill-success", "Series → Volume Mappable"));
        }
        hdr.appendChild(el("strong", null, c.title || "—"));
        card.appendChild(hdr);

        const rows = [
          ["Series", c.series_name],
          ["Volume", c.volume_number],
          ["Authors", (c.authors || []).join(", ")],
          ["Publisher", c.publisher],
          ["Language", c.language],
          ["Published", c.published_date],
          ["ISBN", c.isbn],
          ["Age Rating", c.age_rating],
          ["Content Rating", c.content_rating],
          ["Genres", (c.genres || []).join(", ")],
          ["Tags", (c.tags || []).join(", ")],
          ["Description", c.description ? (c.description.length > 260 ? `${c.description.slice(0, 260)}…` : c.description) : ""],
        ];
        const grid = el("div");
        grid.style.display = "grid";
        grid.style.gridTemplateColumns = "repeat(auto-fit, minmax(220px, 1fr))";
        grid.style.gap = "0.3rem 0.9rem";
        rows.forEach(([k, v]) => {
          if (v === null || v === undefined || v === "") return;
          const item = el("div");
          const lbl = el("span", null, `${k}: `);
          lbl.style.color = "var(--color-text-muted)";
          item.append(lbl, document.createTextNode(String(v)));
          grid.appendChild(item);
        });
        card.appendChild(grid);

        const details = el("details");
        details.style.marginTop = "0.55rem";
        const sum = el("summary", null, "Raw Candidate JSON");
        sum.style.cursor = "pointer";
        sum.style.color = "var(--color-text-muted)";
        sum.style.fontSize = "0.76rem";
        const pre = el("pre", null, JSON.stringify(c, null, 2));
        pre.style.maxHeight = "240px";
        pre.style.overflow = "auto";
        pre.style.fontSize = "0.74rem";
        pre.style.marginTop = "0.35rem";
        details.append(sum, pre);
        card.appendChild(details);

        resultEl.appendChild(card);
      } catch (err) {
        if (resultEl) {
          clearNode(resultEl);
          resultEl.style.display = "block";
          resultEl.appendChild(el("div", "alert alert-danger", `URL test failed: ${err.message}`));
        }
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = "Inspect URL";
        }
      }
    }
    document.getElementById("btn-test-url")?.addEventListener("click", runTestProviderUrl);
    document.getElementById("test-url-input")?.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        runTestProviderUrl();
      }
    });

    function getSelectedManualItems() {
      const items = [];
      document.querySelectorAll(".manual-row-select-cb:checked").forEach((cb) => {
        if (cb.dataset.targetType && cb.dataset.targetId) {
          items.push({ target_type: cb.dataset.targetType, target_id: cb.dataset.targetId });
        }
      });
      return items;
    }

    function updateManualBulkBar() {
      const bar = document.getElementById("manual-bulk-bar");
      const cnt = document.getElementById("manual-bulk-count");
      const selAll = document.getElementById("manual-select-all");
      const allCbs = Array.from(document.querySelectorAll(".manual-row-select-cb"));
      const checked = allCbs.filter((cb) => cb.checked);
      if (bar) bar.style.display = checked.length ? "flex" : "none";
      if (cnt) cnt.textContent = `${checked.length} selected`;
      if (selAll) selAll.checked = allCbs.length > 0 && checked.length === allCbs.length;
    }
    state.updateManualBulkBar = updateManualBulkBar;

    document.getElementById("manual-select-all")?.addEventListener("change", (ev) => {
      const on = Boolean(ev.target && ev.target.checked);
      document.querySelectorAll(".manual-row-select-cb").forEach((cb) => { cb.checked = on; });
      updateManualBulkBar();
    });
    document.getElementById("btn-manual-bulk-clear")?.addEventListener("click", () => {
      document.querySelectorAll(".manual-row-select-cb").forEach((cb) => { cb.checked = false; });
      updateManualBulkBar();
    });

    async function runManualBulkAction(action) {
      const items = getSelectedManualItems();
      if (!items.length) return;
      const body = { action, items };
      if (action === "unlink") {
        const prov = document.getElementById("manual-bulk-unlink-provider")?.value || "";
        if (!prov) {
          showBanner("Select a provider to unlink first.", true);
          return;
        }
        body.provider = prov;
        if (!confirm(`Unlink ${PROVIDER_LABELS[prov] || prov} from ${items.length} selected item(s)?`)) return;
      }
      if (action === "reapply") {
        if (!confirm(`Reapply mapped metadata for ${items.length} selected item(s)?`)) return;
      }
      try {
        const res = await apiJson("/admin/api/mapping/manual/bulk-action", { method: "POST", body });
        if (res.counts) updateCounts(res.counts);
        if (typeof res.missing_count === "number") updateMissingCount(res.missing_count);
        const errs = Array.isArray(res.errors) && res.errors.length ? ` (${res.errors.length} error(s))` : "";
        if (action === "reapply") {
          showBanner(`Bulk reapply: ${res.updated || 0} updated, ${res.skipped || 0} skipped${errs}.`);
        } else if (action === "unlink") {
          showBanner(`Bulk unlink (${PROVIDER_LABELS[res.provider] || res.provider}): ${res.unlinked || 0} unlinked, ${res.skipped || 0} skipped${errs}.`);
        } else {
          showBanner(`Bulk queue: ${res.queued || 0} queued, ${res.skipped || 0} skipped${errs}.`);
        }
        document.querySelectorAll(".manual-row-select-cb").forEach((cb) => { cb.checked = false; });
        updateManualBulkBar();
        await loadQueue(false);
        if (state.manualLoaded) await loadManualCatalog(true);
      } catch (err) {
        showBanner(`Bulk ${action} failed: ${err.message}`, true);
      }
    }
    document.getElementById("btn-manual-bulk-reapply")?.addEventListener("click", () => runManualBulkAction("reapply"));
    document.getElementById("btn-manual-bulk-queue")?.addEventListener("click", () => runManualBulkAction("queue"));
    document.getElementById("btn-manual-bulk-unlink")?.addEventListener("click", () => runManualBulkAction("unlink"));

    document.getElementById("btn-bw-modal-close")?.addEventListener("click", closeBookWalkerSeriesModal);
    document.getElementById("btn-bw-modal-cancel")?.addEventListener("click", closeBookWalkerSeriesModal);
    document.getElementById("btn-bw-modal-confirm")?.addEventListener("click", confirmBookWalkerSeriesMapping);
    document.getElementById("btn-bw-modal-series-only")?.addEventListener("click", async () => {
      const item = state.bwModalItem;
      const wb = Boolean(state.bwModalWriteback);
      const manualCtx = state.bwModalFromManualRow;
      closeBookWalkerSeriesModal();
      if (!item) return;
      try {
        await applySeriesFallbackDirectly(item, wb, manualCtx);
      } catch (err) {
        showBanner(err.message, true);
      }
    });
    document.getElementById("bw-series-modal")?.addEventListener("click", (ev) => {
      if (ev.target && ev.target.id === "bw-series-modal") closeBookWalkerSeriesModal();
    });

    document.getElementById("btn-ms-modal-close")?.addEventListener("click", closeManualSearchModal);
    document.getElementById("btn-ms-modal-search")?.addEventListener("click", () => runManualSearchModalQuery());
    document.getElementById("ms-modal-query")?.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        runManualSearchModalQuery();
      }
    });
    document.getElementById("manual-search-modal")?.addEventListener("click", (ev) => {
      if (ev.target && ev.target.id === "manual-search-modal") closeManualSearchModal();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        const msModal = document.getElementById("manual-search-modal");
        if (msModal && msModal.style.display !== "none") {
          closeManualSearchModal();
          return;
        }
        const bwModal = document.getElementById("bw-series-modal");
        if (bwModal && bwModal.style.display !== "none") {
          closeBookWalkerSeriesModal();
        }
      }
    });

    document.getElementById("btn-approve-writeback")?.addEventListener("click", () => handleApprove(true));
    document.getElementById("btn-approve-local")?.addEventListener("click", () => handleApprove(false));

    document.getElementById("btn-reject-item")?.addEventListener("click", async () => {
      const item = state.selectedItem;
      if (!item) return;
      try {
        const res = await apiJson(`/admin/api/mapping/queue/${item.id}/reject`, { method: "POST" });
        updateCounts(res.counts);
        showBanner(`Rejected "${item.target_name}".`);
        if (state.statusFilter !== "rejected" && state.statusFilter !== "") {
          advanceToNextAfterMutation(item.id);
        } else {
          await loadQueue(true);
        }
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("btn-delete-item")?.addEventListener("click", async () => {
      const item = state.selectedItem;
      if (!item) return;
      try {
        const res = await apiJson(`/admin/api/mapping/queue/${item.id}`, { method: "DELETE" });
        updateCounts(res.counts);
        showBanner(`Removed "${item.target_name}" from queue.`);
        advanceToNextAfterMutation(item.id);
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("btn-skip-next")?.addEventListener("click", async () => {
      if (!state.items.length) return;
      const idx = state.items.findIndex((i) => i.id === state.selectedQueueId);
      const next = state.items[(idx + 1) % state.items.length];
      if (next) await selectQueueItem(next.id);
    });

    // Mode tabs (Approval Queue vs Manual Match Table)
    document.querySelectorAll("#mapping-mode-tabs .tab-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await switchMode(btn.dataset.mode || "queue", { syncUrl: true, push: true });
      });
    });

    // Manual Match Table controls & infinite scroll
    ["manual-target-type", "manual-library-select", "manual-language-select", "manual-publisher-select", "manual-missing-only", "manual-unmapped-only"].forEach((id) => {
      document.getElementById(id)?.addEventListener("change", () => loadManualCatalog(true));
    });
    document.getElementById("manual-search-input")?.addEventListener("input", () => {
      window.clearTimeout(state.manualSearchTimer);
      state.manualSearchTimer = window.setTimeout(() => loadManualCatalog(true), 300);
    });
    document.getElementById("btn-manual-refresh")?.addEventListener("click", () => loadManualCatalog(true));
    document.getElementById("btn-manual-load-more")?.addEventListener("click", () => loadManualCatalog(false));

    const scrollBox = document.getElementById("manual-match-scroll");
    if (scrollBox) {
      scrollBox.addEventListener("scroll", () => {
        if (!state.manualHasMore || state.manualLoading) return;
        if (scrollBox.scrollTop + scrollBox.clientHeight >= scrollBox.scrollHeight - 160) {
          loadManualCatalog(false);
        }
      });
    }

    // Missing Books controls
    ["missing-library-select", "missing-kind-select", "missing-show-dismissed"].forEach((id) => {
      document.getElementById(id)?.addEventListener("change", () => {
        state.missingPage = 0;
        loadMissingBooks();
      });
    });
    document.getElementById("missing-search-input")?.addEventListener("input", () => {
      window.clearTimeout(state.missingSearchTimer);
      state.missingSearchTimer = window.setTimeout(() => {
        state.missingPage = 0;
        loadMissingBooks();
      }, 280);
    });
    document.getElementById("btn-missing-refresh")?.addEventListener("click", refreshMissingBooks);
    document.getElementById("btn-missing-expand-all")?.addEventListener("click", () => {
      state.missingGroups.forEach((g) => {
        state.missingExpandedState[g.group_key] = true;
      });
      renderMissingBooks();
    });
    document.getElementById("btn-missing-collapse-all")?.addEventListener("click", () => {
      state.missingGroups.forEach((g) => {
        state.missingExpandedState[g.group_key] = false;
      });
      renderMissingBooks();
    });
    document.getElementById("btn-missing-prev")?.addEventListener("click", () => {
      if (state.missingPage > 0) {
        state.missingPage -= 1;
        syncMappingUrl();
        loadMissingBooks();
      }
    });
    document.getElementById("btn-missing-next")?.addEventListener("click", () => {
      const totalPages = Math.max(1, Math.ceil(state.missingTotalSeries / state.missingSize));
      if (state.missingPage + 1 < totalPages) {
        state.missingPage += 1;
        syncMappingUrl();
        loadMissingBooks();
      }
    });
  }

  async function switchMode(newMode, { syncUrl = true, push = false, forceReload = false } = {}) {
    state.mode = newMode === "manual" ? "manual" : (newMode === "missing" ? "missing" : "queue");
    document.querySelectorAll("#mapping-mode-tabs .tab-btn").forEach((b) => {
      const active = b.dataset.mode === state.mode;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    const queuePanel = document.getElementById("mapping-panel-queue");
    const manualPanel = document.getElementById("mapping-panel-manual");
    const missingPanel = document.getElementById("mapping-panel-missing");
    if (queuePanel) queuePanel.style.display = state.mode === "queue" ? "block" : "none";
    if (manualPanel) manualPanel.style.display = state.mode === "manual" ? "block" : "none";
    if (missingPanel) missingPanel.style.display = state.mode === "missing" ? "block" : "none";

    if (syncUrl) syncMappingUrl({ push });

    if (state.mode === "queue") {
      if (!state.queueLoaded || forceReload) {
        await loadQueue(Boolean(state.selectedQueueId));
      }
    } else if (state.mode === "manual") {
      if (!state.manualLoaded || forceReload) {
        await loadManualCatalog(true);
      }
    } else if (state.mode === "missing") {
      await loadMissingBooks();
    }
  }

  function formatNumberRanges(nums, prefix) {
    const clean = Array.from(
      new Set(
        nums
          .map((n) => Number(n))
          .filter((n) => Number.isFinite(n))
      )
    ).sort((a, b) => a - b);
    if (!clean.length) return "";
    const ranges = [];
    let start = clean[0];
    let prev = clean[0];
    const fmt = (v) => (Number.isInteger(v) ? String(v) : String(v));
    for (let i = 1; i < clean.length; i += 1) {
      const cur = clean[i];
      if (Math.abs(cur - prev - 1) < 0.001 && Number.isInteger(cur) && Number.isInteger(prev)) {
        prev = cur;
      } else {
        ranges.push(start === prev ? fmt(start) : `${fmt(start)}–${fmt(prev)}`);
        start = cur;
        prev = cur;
      }
    }
    ranges.push(start === prev ? fmt(start) : `${fmt(start)}–${fmt(prev)}`);
    const shown = ranges.slice(0, 5);
    const suffix = ranges.length > 5 ? ", …" : "";
    return `${prefix} ${shown.join(", ")}${suffix}`;
  }

  function formatMissingNumberSummary(items) {
    if (!Array.isArray(items) || !items.length) return "";
    const volNums = [];
    const chNums = [];
    items.forEach((it) => {
      if (it.number === null || it.number === undefined || it.number === "") return;
      if (String(it.kind || "volume").toLowerCase() === "chapter") {
        chNums.push(it.number);
      } else {
        volNums.push(it.number);
      }
    });
    const parts = [];
    if (volNums.length) parts.push(formatNumberRanges(volNums, "Vol."));
    if (chNums.length) parts.push(formatNumberRanges(chNums, "Ch."));
    return parts.filter(Boolean).join(" • ");
  }

  function collectMissingIds(items) {
    const out = new Set();
    (items || []).forEach((it) => {
      if (Array.isArray(it.ids) && it.ids.length) {
        it.ids.forEach((id) => out.add(Number(id)));
      } else if (it.id !== undefined && it.id !== null) {
        out.add(Number(it.id));
      }
    });
    return Array.from(out).filter((id) => Number.isFinite(id));
  }

  function renderMissingBooks() {
    const listEl = document.getElementById("missing-series-list");
    const totalEl = document.getElementById("missing-total-label");
    const pageInfo = document.getElementById("missing-page-info");
    const prevBtn = document.getElementById("btn-missing-prev");
    const nextBtn = document.getElementById("btn-missing-next");
    if (!listEl) return;
    clearNode(listEl);

    if (totalEl) {
      totalEl.textContent = state.missingTotal > 0
        ? `${state.missingTotal} missing (${state.missingTotalSeries} series)`
        : "0 missing";
    }
    const totalPages = Math.max(1, Math.ceil(state.missingTotalSeries / state.missingSize));
    if (pageInfo) pageInfo.textContent = `Page ${state.missingPage + 1} of ${totalPages}`;
    if (prevBtn) prevBtn.disabled = state.missingPage <= 0;
    if (nextBtn) nextBtn.disabled = state.missingPage + 1 >= totalPages;

    if (!state.missingGroups.length) {
      const empty = el("div", null, "No missing books found for mapped BOOK☆WALKER series.");
      empty.style.padding = "1.5rem";
      empty.style.textAlign = "center";
      empty.style.color = "var(--color-text-muted)";
      empty.style.border = "1px solid var(--color-border)";
      empty.style.borderRadius = "var(--radius-md)";
      listEl.appendChild(empty);
      return;
    }

    state.missingGroups.forEach((grp) => {
      const gKey = grp.group_key || grp.series_name;
      const items = Array.isArray(grp.items) ? grp.items : [];
      const hasExpandedPref = Object.prototype.hasOwnProperty.call(state.missingExpandedState, gKey);
      const isExpanded = hasExpandedPref ? Boolean(state.missingExpandedState[gKey]) : items.length <= 5;
      const allDismissed = items.length > 0 && items.every((it) => Boolean(it.dismissed));

      const card = el("div", "missing-series-card");
      if (allDismissed) card.style.opacity = "0.68";

      const header = el("div", "missing-series-header");
      header.setAttribute("role", "button");
      header.setAttribute("tabindex", "0");
      header.setAttribute("aria-expanded", String(isExpanded));
      const toggleExpand = () => {
        state.missingExpandedState[gKey] = !isExpanded;
        renderMissingBooks();
      };
      header.addEventListener("click", toggleExpand);
      header.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          toggleExpand();
        }
      });

      const main = el("div", "missing-series-header-main");
      main.appendChild(el("span", "missing-series-chevron", isExpanded ? "▾" : "▸"));

      const titleEl = el("strong", null, grp.series_name || gKey);
      titleEl.style.color = "var(--color-text-strong)";
      titleEl.style.fontSize = "0.9rem";
      main.appendChild(titleEl);

      (grp.library_names || []).forEach((libName) => {
        if (libName) main.appendChild(el("span", "chip-pill", libName));
      });

      const countParts = [];
      if (grp.volume_count > 0 && grp.chapter_count > 0) {
        countParts.push(`${grp.volume_count} vol`);
        countParts.push(`${grp.chapter_count} ch`);
      } else if (grp.chapter_count > 0) {
        countParts.push(`${grp.chapter_count} ch`);
      } else {
        countParts.push(`${grp.missing_count || items.length} vol`);
      }
      main.appendChild(el("span", "chip-pill chip-pill-primary", `${countParts.join(" + ")} missing`));

      if (allDismissed) {
        main.appendChild(el("span", "chip-pill", "Dismissed"));
      }

      const rangeSummary = formatMissingNumberSummary(items);
      if (rangeSummary) {
        const rangeEl = el("span", null, rangeSummary);
        rangeEl.style.fontSize = "0.76rem";
        rangeEl.style.color = "var(--color-text-muted)";
        main.appendChild(rangeEl);
      }

      const headerActions = el("div");
      headerActions.style.display = "flex";
      headerActions.style.gap = "0.4rem";
      headerActions.style.flexWrap = "wrap";
      headerActions.style.alignItems = "center";
      headerActions.addEventListener("click", (ev) => ev.stopPropagation());

      const safeSeriesHref = toSafeHttpUrl(grp.series_url);
      if (safeSeriesHref) {
        const serLink = el("a", "btn btn-secondary btn-sm", "Series Page");
        serLink.href = safeSeriesHref;
        serLink.target = "_blank";
        serLink.rel = "noopener noreferrer";
        headerActions.appendChild(serLink);
      }

      const targetItems = allDismissed ? items : items.filter((it) => !it.dismissed);
      const targetIds = collectMissingIds(targetItems);
      if (targetIds.length) {
        const bulkBtn = el(
          "button",
          "btn btn-ghost btn-sm",
          allDismissed ? "Restore Series" : "Dismiss Series"
        );
        bulkBtn.type = "button";
        bulkBtn.addEventListener("click", async () => {
          bulkBtn.disabled = true;
          try {
            const res = await apiJson("/admin/api/mapping/missing/dismiss-bulk", {
              method: "POST",
              body: { ids: targetIds, dismissed: !allDismissed },
            });
            updateMissingCount(res.missing_count);
            await loadMissingBooks();
          } catch (err) {
            showBanner(err.message, true);
            bulkBtn.disabled = false;
          }
        });
        headerActions.appendChild(bulkBtn);
      }

      header.append(main, headerActions);
      card.appendChild(header);

      if (isExpanded) {
        const body = el("div", "missing-series-body");
        const tableWrap = el("div", "table-responsive");
        const table = el("table", "data-table");
        table.style.width = "100%";
        table.style.borderCollapse = "collapse";
        table.style.fontSize = "0.82rem";

        const thead = el("thead");
        const headTr = el("tr");
        [
          ["Missing Volume / Chapter", "46%"],
          ["Release / ISBN", "24%"],
          ["BOOK☆WALKER & Action", "30%"],
        ].forEach(([lbl, width]) => {
          const th = el("th", null, lbl);
          th.style.textAlign = "left";
          th.style.width = width;
          th.style.padding = "0.45rem 0.75rem";
          headTr.appendChild(th);
        });
        thead.appendChild(headTr);

        const tbody = el("tbody");
        items.forEach((m) => {
          const tr = el("tr");
          if (m.dismissed) tr.style.opacity = "0.6";

          const tdTitle = el("td");
          tdTitle.style.padding = "0.5rem 0.75rem";
          tdTitle.style.borderTop = "1px solid var(--color-border)";
          tdTitle.style.verticalAlign = "top";
          const rowWrap = el("div");
          rowWrap.style.display = "flex";
          rowWrap.style.gap = "0.4rem";
          rowWrap.style.alignItems = "center";
          rowWrap.style.flexWrap = "wrap";
          rowWrap.appendChild(el("span", "chip-pill", m.kind === "chapter" ? "Ch" : "Vol"));
          if (m.dismissed) rowWrap.appendChild(el("span", "chip-pill", "Dismissed"));
          rowWrap.appendChild(el("span", null, m.title || m.external_id));
          tdTitle.appendChild(rowWrap);

          const tdMeta = el("td");
          tdMeta.style.padding = "0.5rem 0.75rem";
          tdMeta.style.borderTop = "1px solid var(--color-border)";
          tdMeta.style.verticalAlign = "top";
          tdMeta.style.fontSize = "0.78rem";
          tdMeta.style.color = "var(--color-text-secondary)";
          const metaParts = [];
          if (m.published_date) metaParts.push(m.published_date);
          if (m.isbn) metaParts.push(`ISBN ${m.isbn}`);
          tdMeta.textContent = metaParts.length ? metaParts.join(" • ") : "—";

          const tdAct = el("td");
          tdAct.style.padding = "0.5rem 0.75rem";
          tdAct.style.borderTop = "1px solid var(--color-border)";
          tdAct.style.verticalAlign = "top";
          const actRow = el("div");
          actRow.style.display = "flex";
          actRow.style.gap = "0.4rem";
          actRow.style.flexWrap = "wrap";

          const safeHref = toSafeHttpUrl(m.url);
          if (safeHref) {
            const bwLink = el("a", "btn btn-primary btn-sm", "Open on BOOK☆WALKER");
            bwLink.href = safeHref;
            bwLink.target = "_blank";
            bwLink.rel = "noopener noreferrer";
            actRow.appendChild(bwLink);
          }

          const dismissBtn = el("button", "btn btn-ghost btn-sm", m.dismissed ? "Restore" : "Dismiss");
          dismissBtn.type = "button";
          dismissBtn.addEventListener("click", async () => {
            try {
              const res = Array.isArray(m.ids) && m.ids.length > 1
                ? await apiJson("/admin/api/mapping/missing/dismiss-bulk", {
                    method: "POST",
                    body: { ids: m.ids, dismissed: !m.dismissed },
                  })
                : await apiJson(`/admin/api/mapping/missing/${m.id}/dismiss`, {
                    method: "POST",
                    body: { dismissed: !m.dismissed },
                  });
              updateMissingCount(res.missing_count);
              await loadMissingBooks();
            } catch (err) {
              showBanner(err.message, true);
            }
          });
          actRow.appendChild(dismissBtn);
          tdAct.appendChild(actRow);

          tr.append(tdTitle, tdMeta, tdAct);
          tbody.appendChild(tr);
        });

        table.append(thead, tbody);
        tableWrap.appendChild(table);
        body.appendChild(tableWrap);
        card.appendChild(body);
      }

      listEl.appendChild(card);
    });
  }

  async function loadMissingBooks() {
    if (state.mode === "missing") syncMappingUrl();
    try {
      const libVal = document.getElementById("missing-library-select")?.value || "";
      const kindVal = document.getElementById("missing-kind-select")?.value || "";
      const searchVal = document.getElementById("missing-search-input")?.value?.trim() || "";
      const showDismissed = Boolean(document.getElementById("missing-show-dismissed")?.checked);

      const params = new URLSearchParams({
        page: String(state.missingPage),
        size: String(state.missingSize),
        include_dismissed: String(showDismissed),
      });
      if (libVal) params.set("library_id", libVal);
      if (kindVal) params.set("kind", kindVal);
      if (searchVal) params.set("search", searchVal);

      const data = await apiJson(`/admin/api/mapping/missing?${params.toString()}`);
      state.missingGroups = data.series_groups || [];
      state.missingItems = data.items || [];
      state.missingTotal = Number(data.total || 0);
      state.missingTotalSeries = Number(data.total_series ?? state.missingGroups.length);
      state.missingLoaded = true;
      updateMissingCount(data.missing_count);
      renderMissingBooks();
    } catch (err) {
      showBanner(`Failed to load missing books: ${err.message}`, true);
    }
  }

  async function refreshMissingBooks() {
    const btn = document.getElementById("btn-missing-refresh");
    const orig = btn ? btn.textContent : "Refresh Missing";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Refreshing...";
    }
    try {
      const res = await apiJson("/admin/api/mapping/missing/refresh", { method: "POST" });
      updateMissingCount(res.missing_count);
      const errSuffix = res.errors && res.errors.length ? ` (${res.errors.length} error(s))` : "";
      showBanner(`Scanned ${res.refreshed_series || 0} mapped series — ${res.missing_count || 0} missing item(s)${errSuffix}.`, Boolean(res.errors && res.errors.length));
      await loadMissingBooks();
    } catch (err) {
      showBanner(`Refresh failed: ${err.message}`, true);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = orig;
      }
    }
  }

  function extractDroppedUrl(dataTransfer) {
    if (!dataTransfer) return "";
    const uriList = dataTransfer.getData("text/uri-list") || "";
    if (uriList) {
      const firstLine = uriList
        .split(/\r?\n/)
        .map((ln) => ln.trim())
        .find((ln) => ln && !ln.startsWith("#"));
      if (firstLine) return firstLine;
    }
    return (dataTransfer.getData("text/plain") || "").trim();
  }

  function looksLikeDirectLink(text) {
    const low = String(text || "").trim().toLowerCase();
    return DIRECT_LINK_PREFIXES.some((prefix) => low.startsWith(prefix));
  }

  async function openItemInReviewQueue(item) {
    const targetStatus = item.queue_status || item.status || "pending_review";
    state.statusFilter = targetStatus;
    state.page = 0;
    state.selectedQueueId = item.queue_id || item.id || null;

    document.querySelectorAll("#mapping-status-tabs .tab-btn").forEach((b) => {
      b.classList.toggle("active", (b.dataset.status ?? "") === targetStatus);
    });
    await switchMode("queue");
    await loadQueue(true);
  }

  async function submitManualMatch(row, urlValue, uiRefs) {
    const cleaned = String(urlValue || "").trim();
    if (!cleaned) {
      showBanner("Paste or drop a provider URL first.", true);
      return;
    }

    const { input, fetchBtn, statusWrap } = uiRefs;
    if (fetchBtn) fetchBtn.disabled = true;
    if (input) input.disabled = true;
    clearNode(statusWrap);
    statusWrap.appendChild(el("span", "chip-pill chip-pill-primary", "Fetching..."));

    try {
      const autoApply = Boolean(document.getElementById("manual-auto-apply")?.checked);
      const res = await apiJson("/admin/api/mapping/manual-match", {
        method: "POST",
        body: {
          target_type: row.target_type,
          target_id: row.target_id,
          url: cleaned,
          auto_apply: autoApply,
        },
      });
      updateCounts(res.counts);
      updateMissingCount(res.missing_count);
      const qItem = res.item || {};
      row.queue_id = qItem.id;
      row.queue_status = qItem.status;
      row.selected_provider = qItem.selected_provider;
      row.selected_url = qItem.selected_url || null;
      row.confidence = qItem.confidence;
      row.error_message = qItem.error_message;
      row.mapped_via_series = false;
      if (input && qItem.selected_url) input.value = qItem.selected_url;

      renderManualRowStatus(row, statusWrap);
      if (res.needs_bookwalker_series_mapping) {
        await openBookWalkerSeriesModal(
          qItem,
          Boolean(state.preferences?.mapping_writeback_enabled ?? true),
          { row, statusWrap }
        );
      } else if (res.auto_applied && res.approval) {
        const wbTxt = state.preferences?.mapping_writeback_enabled
          ? `, ${res.approval.written_back_books || 0} written back`
          : " (local only)";
        const tagsHint = qItem.proposed_metadata?.extra?.tags_hint;
        const baseMsg = `Auto-applied "${row.title}" (${res.approval.affected_books || 0} book(s)${wbTxt}).`;
        showBanner(tagsHint ? `${baseMsg} ${tagsHint}` : baseMsg);
      } else if (qItem.status === "pending_review") {
        const tagsHint = qItem.proposed_metadata?.extra?.tags_hint;
        const baseMsg = `Fetched "${row.title}" from ${PROVIDER_LABELS[qItem.selected_provider] || qItem.selected_provider}.`;
        showBanner(tagsHint ? `${baseMsg} ${tagsHint}` : baseMsg);
      } else if (qItem.status === "error") {
        showBanner(qItem.error_message || `Fetch error for "${row.title}".`, true);
      } else {
        showBanner(`No match found for "${row.title}".`, true);
      }
    } catch (err) {
      row.error_message = err.message;
      renderManualRowStatus(row, statusWrap);
      showBanner(err.message, true);
    } finally {
      if (fetchBtn) fetchBtn.disabled = false;
      if (input) input.disabled = false;
    }
  }

  function closeManualSearchModal() {
    const modal = document.getElementById("manual-search-modal");
    if (modal) modal.style.display = "none";
    state.manualSearchCtx = null;
  }

  function setManualSearchStatus(msg, variant = "info") {
    const box = document.getElementById("ms-modal-status");
    if (!box) return;
    if (!msg) {
      box.style.display = "none";
      return;
    }
    box.textContent = msg;
    box.className = variant === "danger"
      ? "alert alert-danger"
      : (variant === "success" ? "alert alert-success" : "alert");
    box.style.display = "block";
  }

  async function openManualSearchModal(row, uiRefs) {
    state.manualSearchCtx = { row, uiRefs };
    state.manualSearchTypeFilter = "auto";
    state.manualSearchUserPinnedType = false;
    state.manualSearchLastData = null;
    const modal = document.getElementById("manual-search-modal");
    const badge = document.getElementById("ms-modal-type-badge");
    const titleEl = document.getElementById("ms-modal-title");
    const subEl = document.getElementById("ms-modal-subtitle");
    const queryInput = document.getElementById("ms-modal-query");
    const provWrap = document.getElementById("ms-modal-providers");
    const typeWrap = document.getElementById("ms-modal-type-filters");
    const resultsEl = document.getElementById("ms-modal-results");
    if (!modal || !queryInput || !provWrap || !resultsEl) return;
    if (typeWrap) clearNode(typeWrap);

    const isSeries = row.target_type === "series";
    const libMap = state.preferences?.mapping_library_providers || {};
    const libConfigured = row.library_id !== undefined && row.library_id !== null
      ? (Array.isArray(libMap[String(row.library_id)]) && libMap[String(row.library_id)].length ? libMap[String(row.library_id)] : null)
      : null;

    if (badge) badge.textContent = isSeries ? "SERIES" : "BOOK";
    if (titleEl) titleEl.textContent = `Search — ${row.title || `#${row.target_id}`}`;
    if (subEl) {
      if (libConfigured) {
        subEl.textContent = row.library_name
          ? `Using default sources for "${row.library_name}".`
          : "Using library default sources.";
      } else {
        subEl.textContent = "Search supported sources and select a match.";
      }
    }

    queryInput.value = row.title || row.series_name || "";
    clearNode(provWrap);
    provWrap.appendChild(el("span", null, "Sources:"));
    const allowedProviders = getAllowedSearchProviders(isSeries);
    if (libConfigured) {
      libConfigured.forEach((pKey) => {
        if (!allowedProviders.includes(pKey)) allowedProviders.push(pKey);
      });
    }
    const defaultChecked = new Set(
      libConfigured || (isSeries ? ["bookwalker", "mangabaka"] : ["bookwalker"])
    );
    allowedProviders.forEach((pKey) => {
      const lbl = document.createElement("label");
      lbl.style.display = "inline-flex";
      lbl.style.alignItems = "center";
      lbl.style.gap = "0.3rem";
      lbl.style.cursor = "pointer";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "ms-provider-cb";
      cb.value = pKey;
      cb.checked = defaultChecked.has(pKey);
      cb.addEventListener("change", () => runManualSearchModalQuery());
      lbl.append(cb, el("span", null, PROVIDER_LABELS[pKey] || pKey));
      provWrap.appendChild(lbl);
    });

    clearNode(resultsEl);
    setManualSearchStatus("Searching...", "info");
    modal.style.display = "flex";
    queryInput.focus();
    queryInput.select();
    await runManualSearchModalQuery();
  }

  function renderManualSearchResults() {
    const ctx = state.manualSearchCtx;
    const data = state.manualSearchLastData;
    const resultsEl = document.getElementById("ms-modal-results");
    const typeWrap = document.getElementById("ms-modal-type-filters");
    if (!ctx || !data || !resultsEl) return;
    const { row, uiRefs } = ctx;

    const allResults = Array.isArray(data.all_results)
      ? data.all_results
      : (Array.isArray(data.results) ? data.results : []);
    const warnings = Array.isArray(data.warnings) ? data.warnings : [];
    const detectedType = data.detected_media_type || "";
    const activeType = state.manualSearchUserPinnedType
      ? (state.manualSearchTypeFilter || "all")
      : (data.media_type || "all");
    const typeCounts = (data.type_counts && typeof data.type_counts === "object")
      ? data.type_counts
      : {};

    // Render media-type filter pills (All + detected/present types)
    if (typeWrap) {
      clearNode(typeWrap);
      const pillKeys = [];
      const addKey = (k) => {
        if (k && MEDIA_TYPE_LABELS[k] && !pillKeys.includes(k)) pillKeys.push(k);
      };
      if (detectedType) addKey(detectedType);
      if (activeType !== "all") addKey(activeType);
      Object.keys(typeCounts).sort((a, b) => (typeCounts[b] || 0) - (typeCounts[a] || 0)).forEach(addKey);

      if (pillKeys.length > 0) {
        typeWrap.appendChild(el("span", null, "Type:"));
        const makePill = (key, label, isActive) => {
          const btn = el("button", isActive ? "chip-pill chip-pill-primary" : "chip-pill", label);
          btn.type = "button";
          btn.style.cursor = "pointer";
          btn.style.border = isActive ? "1px solid var(--color-primary)" : "1px solid var(--color-border)";
          btn.addEventListener("click", () => {
            state.manualSearchTypeFilter = key;
            state.manualSearchUserPinnedType = true;
            renderManualSearchResults();
          });
          return btn;
        };
        typeWrap.appendChild(makePill("all", `All (${allResults.length})`, activeType === "all"));
        pillKeys.forEach((k) => {
          const cnt = typeCounts[k] || 0;
          const autoTag = (!state.manualSearchUserPinnedType && detectedType === k && activeType === k) ? " • auto" : "";
          typeWrap.appendChild(makePill(k, `${MEDIA_TYPE_LABELS[k] || k} (${cnt})${autoTag}`, activeType === k));
        });
      }
    }

    const filtered = activeType === "all"
      ? allResults
      : allResults.filter((cand) => (cand.media_type || "") === activeType);
    const hiddenCount = Math.max(0, allResults.length - filtered.length);
    const activeLabel = MEDIA_TYPE_LABELS[activeType] || activeType;

    if (warnings.length) {
      const prefix = filtered.length ? `Found ${filtered.length} result(s). ` : "";
      setManualSearchStatus(`${prefix}${warnings.join(" • ")}`, filtered.length ? "info" : "danger");
    } else if (filtered.length) {
      const filterNote = activeType !== "all"
        ? ` matching ${activeLabel}${hiddenCount > 0 ? ` (${hiddenCount} other type${hiddenCount === 1 ? "" : "s"} hidden)` : ""}`
        : "";
      setManualSearchStatus(`Found ${filtered.length} match${filtered.length === 1 ? "" : "es"}${filterNote}.`, "success");
    } else if (hiddenCount > 0 && activeType !== "all") {
      setManualSearchStatus(`No ${activeLabel} matches found (${hiddenCount} other type${hiddenCount === 1 ? "" : "s"} hidden).`, "info");
    } else {
      setManualSearchStatus("No matches found. Try shortening or simplifying the title.", "info");
    }

    clearNode(resultsEl);
    if (!filtered.length) {
      const empty = el("div", null, hiddenCount > 0 && activeType !== "all"
        ? `No ${activeLabel} results returned, but ${hiddenCount} match${hiddenCount === 1 ? "" : "es"} exist under other types.`
        : "No matching results returned.");
      empty.style.padding = "1.5rem 0.75rem";
      empty.style.textAlign = "center";
      empty.style.color = "var(--color-text-muted)";
      empty.style.fontSize = "0.84rem";
      if (hiddenCount > 0 && activeType !== "all") {
        const showAllWrap = document.createElement("div");
        showAllWrap.style.marginTop = "0.7rem";
        const showAllBtn = el("button", "btn btn-secondary btn-sm", `Show All Types (${allResults.length})`);
        showAllBtn.type = "button";
        showAllBtn.addEventListener("click", () => {
          state.manualSearchTypeFilter = "all";
          state.manualSearchUserPinnedType = true;
          renderManualSearchResults();
        });
        showAllWrap.appendChild(showAllBtn);
        empty.appendChild(showAllWrap);
      }
      resultsEl.appendChild(empty);
      return;
    }

    filtered.forEach((cand) => {
      const card = el("div", "manual-search-card");

      const header = el("div", "manual-search-card-header");
      const left = el("div");
      left.style.display = "flex";
      left.style.flexDirection = "column";
      left.style.gap = "0.25rem";
      left.style.minWidth = "0";

      const badgeRow = el("div");
      badgeRow.style.display = "flex";
      badgeRow.style.gap = "0.35rem";
      badgeRow.style.flexWrap = "wrap";
      badgeRow.style.alignItems = "center";

      badgeRow.appendChild(el("span", "chip-pill chip-pill-primary", PROVIDER_LABELS[cand.provider] || cand.provider));

      const seriesTypeLabel = formatSeriesTypeLabel(cand) || (cand.media_type ? MEDIA_TYPE_LABELS[cand.media_type] : "");
      if (seriesTypeLabel) {
        badgeRow.appendChild(el("span", "chip-pill chip-pill-type", seriesTypeLabel));
      }

      const itemKind = cand.extra?.item_kind;
      if (itemKind === "volume") {
        badgeRow.appendChild(el("span", "chip-pill", "Vol"));
      } else if (itemKind === "chapter") {
        badgeRow.appendChild(el("span", "chip-pill", "Ch"));
      } else if (cand.match_type === "series") {
        badgeRow.appendChild(el("span", "chip-pill", "Series"));
      }

      if (cand.confidence) {
        badgeRow.appendChild(el("span", "chip-pill", `${Math.round(cand.confidence * 100)}%`));
      }
      if (cand.extra?.volume_count) {
        badgeRow.appendChild(el("span", "chip-pill", `${cand.extra.volume_count} vol(s)`));
      }
      if (cand.extra?.chapter_count) {
        badgeRow.appendChild(el("span", "chip-pill", `${cand.extra.chapter_count} ch(s)`));
      }

      const titleEl = el("div", null, cand.title || cand.external_id || "Untitled");
      titleEl.style.fontWeight = "700";
      titleEl.style.fontSize = "0.9rem";
      titleEl.style.color = "var(--color-text-strong)";
      titleEl.style.wordBreak = "break-word";
      left.append(badgeRow, titleEl);

      if (cand.series_name && cand.match_type !== "series" && cand.series_name !== cand.title) {
        const serLine = el("div", null, `Series: ${cand.series_name}`);
        serLine.style.fontSize = "0.75rem";
        serLine.style.color = "var(--color-text-muted)";
        left.appendChild(serLine);
      }

      const actions = el("div");
      actions.style.display = "flex";
      actions.style.gap = "0.4rem";
      actions.style.flexShrink = "0";
      actions.style.alignItems = "flex-start";

      const selectBtn = el("button", "btn btn-primary btn-sm", "Select & Match");
      selectBtn.type = "button";
      selectBtn.addEventListener("click", async () => {
        const chosenUrl = cand.url;
        closeManualSearchModal();
        if (uiRefs.input) uiRefs.input.value = chosenUrl;
        await submitManualMatch(row, chosenUrl, uiRefs);
      });
      actions.appendChild(selectBtn);

      const safeHref = toSafeHttpUrl(cand.url);
      if (safeHref) {
        const openLink = el("a", "btn btn-ghost btn-sm", "Open");
        openLink.href = safeHref;
        openLink.target = "_blank";
        openLink.rel = "noopener noreferrer";
        actions.appendChild(openLink);
      }

      header.append(left, actions);
      card.appendChild(header);

      const metaParts = [];
      if (Array.isArray(cand.authors) && cand.authors.length) metaParts.push(cand.authors.join(", "));
      if (cand.publisher) metaParts.push(cand.publisher);
      if (cand.published_date) metaParts.push(cand.published_date);
      if (cand.isbn) metaParts.push(`ISBN ${cand.isbn}`);
      if (metaParts.length) {
        card.appendChild(el("div", "manual-search-card-meta", metaParts.join(" • ")));
      }

      const chipItems = []
        .concat(Array.isArray(cand.genres) ? cand.genres : [])
        .concat(Array.isArray(cand.tags) ? cand.tags.slice(0, 6) : []);
      if (chipItems.length) {
        const chipsWrap = el("div");
        chipsWrap.style.display = "flex";
        chipsWrap.style.gap = "0.3rem";
        chipsWrap.style.flexWrap = "wrap";
        chipsWrap.style.marginTop = "0.4rem";
        chipItems.forEach((lbl) => chipsWrap.appendChild(el("span", "chip-pill", lbl)));
        card.appendChild(chipsWrap);
      }

      if (cand.description) {
        const rawDesc = String(cand.description).replace(/\s+/g, " ").trim();
        const snippet = rawDesc.length > 260 ? `${rawDesc.slice(0, 260)}…` : rawDesc;
        card.appendChild(el("div", "manual-search-card-desc", snippet));
      }

      resultsEl.appendChild(card);
    });
  }

  async function runManualSearchModalQuery() {
    const ctx = state.manualSearchCtx;
    if (!ctx) return;
    const { row } = ctx;
    const queryInput = document.getElementById("ms-modal-query");
    const searchBtn = document.getElementById("btn-ms-modal-search");
    const resultsEl = document.getElementById("ms-modal-results");
    if (!queryInput || !resultsEl) return;

    const query = queryInput.value.trim();
    if (!query) {
      setManualSearchStatus("Enter a title to search.", "danger");
      clearNode(resultsEl);
      return;
    }

    const selectedProvs = Array.from(document.querySelectorAll(".ms-provider-cb:checked")).map((cb) => cb.value);
    if (!selectedProvs.length) {
      setManualSearchStatus("Select at least one source to search.", "danger");
      clearNode(resultsEl);
      return;
    }

    if (searchBtn) searchBtn.disabled = true;
    setManualSearchStatus("Searching...", "info");
    clearNode(resultsEl);

    try {
      const data = await apiJson("/admin/api/mapping/manual-search", {
        method: "POST",
        body: {
          target_type: row.target_type,
          query,
          volume_number: row.volume_number !== undefined ? row.volume_number : null,
          library_id: row.library_id !== undefined && row.library_id !== null ? Number(row.library_id) : null,
          library_name: row.library_name || null,
          genres: Array.isArray(row.genres) ? row.genres : null,
          media_type: state.manualSearchUserPinnedType ? state.manualSearchTypeFilter : "auto",
          providers: selectedProvs,
          limit: 15,
        },
      });
      if (state.manualSearchCtx !== ctx) return;
      state.manualSearchLastData = data;
      renderManualSearchResults();
    } catch (err) {
      setManualSearchStatus(`Search failed: ${err.message}`, "danger");
    } finally {
      if (searchBtn) searchBtn.disabled = false;
    }
  }

  function renderManualRowStatus(row, statusWrap) {
    clearNode(statusWrap);
    const st = row.queue_status;
    let badgeClass = "chip-pill";
    let label = st ? (STATUS_LABELS[st] || st) : "Unmapped";
    if (st === "pending_review" || st === "applied") {
      badgeClass = st === "applied" ? "chip-pill chip-pill-success" : "chip-pill chip-pill-primary";
      if (row.selected_provider) {
        label = `${label} • ${PROVIDER_LABELS[row.selected_provider] || row.selected_provider}`;
      }
    } else if (st === "error" || row.error_message) {
      badgeClass = "chip-pill chip-pill-danger";
      if (!st) label = "Error";
    }

    const linkedList = Array.isArray(row.linked_providers) ? row.linked_providers : [];
    const rowStack = el("div");
    rowStack.style.display = "flex";
    rowStack.style.flexDirection = "column";
    rowStack.style.gap = "0.35rem";

    if (linkedList.length > 0) {
      const badgesWrap = el("div");
      badgesWrap.style.display = "flex";
      badgesWrap.style.flexWrap = "wrap";
      badgesWrap.style.gap = "0.3rem";
      badgesWrap.style.alignItems = "center";

      linkedList.forEach((lnk, idx) => {
        const pill = el("span", "chip-pill chip-pill-success");
        pill.style.display = "inline-flex";
        pill.style.alignItems = "center";
        pill.style.gap = "0.28rem";
        if (linkedList.length > 1 && idx === 0) {
          pill.title = "Primary provider (highest global precedence)";
        }

        const provName = PROVIDER_LABELS[lnk.provider] || lnk.provider;
        const safeLnk = toSafeHttpUrl(lnk.url);
        if (safeLnk) {
          const a = el("a", null, provName);
          a.href = safeLnk;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.style.color = "inherit";
          a.style.textDecoration = "none";
          pill.appendChild(a);
        } else {
          pill.appendChild(el("span", null, provName));
        }

        if (lnk.match_source !== "bookwalker_series") {
          const unlinkBtn = el("button", null, "×");
          unlinkBtn.type = "button";
          unlinkBtn.title = `Unlink ${provName}`;
          unlinkBtn.style.background = "none";
          unlinkBtn.style.border = "none";
          unlinkBtn.style.color = "inherit";
          unlinkBtn.style.cursor = "pointer";
          unlinkBtn.style.padding = "0 0.1rem";
          unlinkBtn.style.fontWeight = "700";
          unlinkBtn.style.lineHeight = "1";
          unlinkBtn.addEventListener("click", async (ev) => {
            ev.stopPropagation();
            try {
              const res = await apiJson("/admin/api/mapping/links/unlink", {
                method: "POST",
                body: {
                  target_type: row.target_type,
                  target_id: row.target_id,
                  provider: lnk.provider,
                },
              });
              row.linked_providers = linkedList.filter((x) => x.provider !== lnk.provider);
              if (res.counts) updateCounts(res.counts);
              if (res.missing_count !== undefined) updateMissingBadge(res.missing_count);
              if (row.selected_provider === lnk.provider) {
                const next = row.linked_providers[0] || null;
                row.selected_provider = next ? next.provider : null;
                row.selected_url = next ? next.url : null;
                row.queue_status = next ? "applied" : null;
                if (!next) row.queue_id = null;
              }
              renderManualRowStatus(row, statusWrap);
              showBanner(`Unlinked ${provName} from ${row.title || row.target_id}.`);
            } catch (err) {
              showBanner(`Failed to unlink ${provName}: ${err.message}`, true);
            }
          });
          pill.appendChild(unlinkBtn);
        }
        badgesWrap.appendChild(pill);
      });
      rowStack.appendChild(badgesWrap);

      if (st === "pending_review" || st === "error") {
        rowStack.appendChild(el("span", badgeClass, label));
      }
    } else {
      rowStack.appendChild(el("span", badgeClass, label));
    }

    if (row.error_message) {
      const errNote = el("div", null, row.error_message);
      errNote.style.fontSize = "0.72rem";
      errNote.style.color = "#f87171";
      rowStack.appendChild(errNote);
    }

    const actions = el("div");
    actions.style.display = "flex";
    actions.style.gap = "0.35rem";
    actions.style.flexWrap = "wrap";

    if (linkedList.length > 1) {
      const reapplyBtn = el("button", "btn btn-secondary btn-sm", "Reapply");
      reapplyBtn.type = "button";
      reapplyBtn.title = "Re-merge all linked providers using current per-field and global precedence policies";
      reapplyBtn.addEventListener("click", async () => {
        reapplyBtn.disabled = true;
        const origText = reapplyBtn.textContent;
        reapplyBtn.textContent = "Reapplying...";
        try {
          const prefs = state.preferences || {};
          const res = await apiJson("/admin/api/mapping/links/reapply", {
            method: "POST",
            body: {
              target_type: row.target_type,
              target_id: row.target_id,
              merge_mode: "fill_missing",
              field_modes: prefs.mapping_field_modes || undefined,
              apply_rules: prefs.mapping_apply_rules !== false,
              writeback: prefs.mapping_writeback_enabled !== false,
            },
          });
          showBanner(
            `Reapplied ${(res.providers || []).map((p) => PROVIDER_LABELS[p] || p).join(" + ")} ` +
            `on ${row.title || row.target_id} (${res.affected_books || 0} book(s)).`
          );
        } catch (err) {
          showBanner(`Failed to reapply ${row.title || row.target_id}: ${err.message}`, true);
        } finally {
          reapplyBtn.disabled = false;
          reapplyBtn.textContent = origText;
        }
      });
      actions.appendChild(reapplyBtn);
    }
    if (row.queue_id) {
      const reviewBtn = el("button", "btn btn-secondary btn-sm", row.mapped_via_series ? "Review Series" : "Review");
      reviewBtn.type = "button";
      if (row.mapped_via_series) {
        reviewBtn.title = "Open parent series mapping in the Approval Queue";
      }
      reviewBtn.addEventListener("click", () => openItemInReviewQueue(row));
      actions.appendChild(reviewBtn);
    }
    const safeHref = toSafeHttpUrl(row.selected_url);
    if (safeHref) {
      const srcLink = el("a", "btn btn-ghost btn-sm", "Source");
      srcLink.href = safeHref;
      srcLink.target = "_blank";
      srcLink.rel = "noopener noreferrer";
      actions.appendChild(srcLink);
    }
    if (actions.childNodes.length) {
      rowStack.appendChild(actions);
    }
    statusWrap.appendChild(rowStack);
  }

  function renderManualRows(rows, append) {
    const tbody = document.getElementById("manual-match-tbody");
    const totalEl = document.getElementById("manual-total-label");
    const scrollStatus = document.getElementById("manual-scroll-status");
    const loadMoreBtn = document.getElementById("btn-manual-load-more");
    if (!tbody) return;

    if (!append) clearNode(tbody);

    if (!state.manualItems.length) {
      const tr = el("tr");
      const td = el("td", null, "No books or series match your current filters.");
      td.colSpan = 5;
      td.style.padding = "1.5rem";
      td.style.textAlign = "center";
      td.style.color = "var(--color-text-muted)";
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      rows.forEach((row) => {
        const tr = el("tr", "manual-match-row");
        tr.dataset.targetType = row.target_type;
        tr.dataset.targetId = row.target_id;

        // Col 0: Selection Checkbox
        const tdSelect = el("td");
        tdSelect.style.padding = "0.6rem 0.35rem";
        tdSelect.style.borderTop = "1px solid var(--color-border)";
        tdSelect.style.verticalAlign = "top";
        tdSelect.style.textAlign = "center";
        const rowCb = el("input", "manual-row-select-cb");
        rowCb.type = "checkbox";
        rowCb.dataset.targetType = row.target_type;
        rowCb.dataset.targetId = String(row.target_id);
        rowCb.setAttribute("aria-label", `Select ${row.title || row.target_id}`);
        rowCb.addEventListener("change", () => {
          if (typeof state.updateManualBulkBar === "function") state.updateManualBulkBar();
        });
        tdSelect.appendChild(rowCb);

        // Col 1: Title / Series / Library
        const tdTitle = el("td");
        tdTitle.style.padding = "0.6rem 0.65rem";
        tdTitle.style.borderTop = "1px solid var(--color-border)";
        tdTitle.style.verticalAlign = "top";

        const titleWrap = el("div");
        titleWrap.style.display = "flex";
        titleWrap.style.alignItems = "center";
        titleWrap.style.gap = "0.4rem";
        titleWrap.style.flexWrap = "wrap";

        titleWrap.appendChild(el("span", "chip-pill", row.target_type === "series" ? "SERIES" : "BOOK"));
        const titleSpan = el("strong", null, row.title || `#${row.target_id}`);
        titleSpan.style.color = "var(--color-text-strong)";
        titleWrap.appendChild(titleSpan);
        tdTitle.appendChild(titleWrap);

        const subParts = [];
        if (row.series_name && row.target_type === "book" && row.series_name !== row.title) {
          subParts.push(row.series_name);
        }
        if (row.volume_number !== null && row.volume_number !== undefined) {
          subParts.push(`Vol. ${row.volume_number}`);
        } else if (row.target_type === "series" && row.books_count) {
          subParts.push(`${row.books_count} vol(s)`);
        }
        if (row.library_name) subParts.push(row.library_name);
        if (subParts.length) {
          const subDiv = el("div", null, subParts.join(" • "));
          subDiv.style.fontSize = "0.75rem";
          subDiv.style.color = "var(--color-text-muted)";
          subDiv.style.marginTop = "0.25rem";
          tdTitle.appendChild(subDiv);
        }

        // Col 2: Current Metadata summary
        const tdMeta = el("td");
        tdMeta.style.padding = "0.6rem 0.65rem";
        tdMeta.style.borderTop = "1px solid var(--color-border)";
        tdMeta.style.verticalAlign = "top";

        const metaLines = el("div");
        metaLines.style.display = "flex";
        metaLines.style.flexDirection = "column";
        metaLines.style.gap = "0.25rem";
        metaLines.style.fontSize = "0.76rem";

        if (row.authors && row.authors.length) {
          metaLines.appendChild(el("div", null, `Authors: ${row.authors.join(", ")}`));
        } else {
          const noAuth = el("div", null, "No authors");
          noAuth.style.color = "var(--color-text-muted)";
          metaLines.appendChild(noAuth);
        }

        const pillRow = el("div");
        pillRow.style.display = "flex";
        pillRow.style.gap = "0.3rem";
        pillRow.style.flexWrap = "wrap";
        if (row.language) pillRow.appendChild(el("span", "chip-pill", row.language));
        pillRow.appendChild(el("span", "chip-pill", `${row.genres_count || 0} genres`));
        pillRow.appendChild(el("span", "chip-pill", `${row.tags_count || 0} tags`));
        if (row.publisher) pillRow.appendChild(el("span", "chip-pill", row.publisher));
        if (!row.has_description) pillRow.appendChild(el("span", "chip-pill chip-pill-danger", "No desc"));
        metaLines.appendChild(pillRow);
        tdMeta.appendChild(metaLines);

        // Col 3: Drop or Paste Link Input + Fetch button
        const tdDrop = el("td");
        tdDrop.style.padding = "0.6rem 0.65rem";
        tdDrop.style.borderTop = "1px solid var(--color-border)";
        tdDrop.style.verticalAlign = "top";

        const inputRow = el("div");
        inputRow.style.display = "flex";
        inputRow.style.gap = "0.4rem";
        inputRow.style.alignItems = "center";

        const input = document.createElement("input");
        input.type = "text";
        input.className = "form-control manual-link-input";
        input.value = row.selected_url || "";
        input.placeholder = "Drop or paste MangaBaka / J-Novel / BookWalker / Koakuma link...";

        const fetchBtn = el("button", "btn btn-primary btn-sm", "Fetch");
        fetchBtn.type = "button";

        const searchBtn = el("button", "btn btn-secondary btn-sm", "Search");
        searchBtn.type = "button";
        searchBtn.title = row.target_type === "series"
          ? "Search BOOK☆WALKER and MangaBaka"
          : "Search BOOK☆WALKER";

        inputRow.append(input, fetchBtn, searchBtn);
        tdDrop.appendChild(inputRow);

        // Col 4: Status & Actions
        const tdStatus = el("td");
        tdStatus.style.padding = "0.6rem 0.65rem";
        tdStatus.style.borderTop = "1px solid var(--color-border)";
        tdStatus.style.verticalAlign = "top";
        renderManualRowStatus(row, tdStatus);

        const uiRefs = { input, fetchBtn, statusWrap: tdStatus };

        fetchBtn.addEventListener("click", () => submitManualMatch(row, input.value, uiRefs));
        searchBtn.addEventListener("click", () => openManualSearchModal(row, uiRefs));
        input.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter") {
            ev.preventDefault();
            submitManualMatch(row, input.value, uiRefs);
          }
        });
        input.addEventListener("paste", () => {
          const autoFetch = Boolean(document.getElementById("manual-auto-fetch")?.checked);
          window.setTimeout(() => {
            if (autoFetch && looksLikeDirectLink(input.value)) {
              submitManualMatch(row, input.value, uiRefs);
            }
          }, 0);
        });

        tr.addEventListener("dragover", (ev) => {
          ev.preventDefault();
          if (ev.dataTransfer) ev.dataTransfer.dropEffect = "copy";
          tr.classList.add("drop-target-active");
        });
        tr.addEventListener("dragleave", (ev) => {
          if (!tr.contains(ev.relatedTarget)) {
            tr.classList.remove("drop-target-active");
          }
        });
        tr.addEventListener("drop", (ev) => {
          ev.preventDefault();
          tr.classList.remove("drop-target-active");
          const dropped = extractDroppedUrl(ev.dataTransfer);
          if (!dropped) return;
          input.value = dropped;
          const autoFetch = Boolean(document.getElementById("manual-auto-fetch")?.checked);
          if (autoFetch) {
            submitManualMatch(row, dropped, uiRefs);
          }
        });

        tr.append(tdSelect, tdTitle, tdMeta, tdDrop, tdStatus);
        tbody.appendChild(tr);
      });
    }
    if (typeof state.updateManualBulkBar === "function") state.updateManualBulkBar();

    if (totalEl) totalEl.textContent = `${state.manualTotal} item${state.manualTotal === 1 ? "" : "s"}`;
    if (scrollStatus) scrollStatus.textContent = `Loaded ${state.manualItems.length} of ${state.manualTotal} item(s)`;
    if (loadMoreBtn) loadMoreBtn.style.display = state.manualHasMore ? "inline-flex" : "none";
  }

  async function loadManualCatalog(reset = true) {
    if (state.manualLoading) return;
    if (reset) {
      state.manualPage = 0;
      state.manualItems = [];
      state.manualHasMore = false;
    }

    state.manualLoading = true;
    try {
      const targetType = document.getElementById("manual-target-type")?.value || "series";
      const libVal = document.getElementById("manual-library-select")?.value || "";
      const langVal = document.getElementById("manual-language-select")?.value || "";
      const pubVal = document.getElementById("manual-publisher-select")?.value || "";
      const searchVal = document.getElementById("manual-search-input")?.value?.trim() || "";
      const missingOnly = Boolean(document.getElementById("manual-missing-only")?.checked);
      const unmappedOnly = Boolean(document.getElementById("manual-unmapped-only")?.checked);

      const params = new URLSearchParams({
        target_type: targetType,
        page: String(state.manualPage),
        size: String(state.manualSize),
        missing_only: String(missingOnly),
        unmapped_only: String(unmappedOnly),
      });
      if (libVal) params.set("library_id", libVal);
      if (langVal) params.set("language", langVal);
      if (pubVal) params.set("publisher", pubVal);
      if (searchVal) params.set("search", searchVal);
      if (reset && state.mode === "manual") syncMappingUrl();

      const data = await apiJson(`/admin/api/mapping/catalog?${params.toString()}`);
      const newRows = data.items || [];
      state.manualTotal = Number(data.total || 0);
      state.manualHasMore = Boolean(data.has_more);
      state.manualLoaded = true;

      if (reset) {
        state.manualItems = newRows;
      } else {
        state.manualItems = state.manualItems.concat(newRows);
      }
      renderManualRows(newRows, !reset);
      if (state.manualHasMore) state.manualPage += 1;
    } catch (err) {
      showBanner(`Failed to load catalog: ${err.message}`, true);
    } finally {
      state.manualLoading = false;
    }
  }

  document.addEventListener("DOMContentLoaded", async () => {
    updateCounts(initialState.counts);
    updateMissingCount(initialState.missing_count);
    updateMangaBakaCard(initialState.mangabaka_status);
    updateBookWalkerCard(initialState.bookwalker_status);
    updateWorkerCard(initialState.worker_status);
    updateApplyStatusBar(initialState.apply_status);
    bindEvents();

    document.getElementById("insp-diff-changed-only")?.addEventListener("change", () => {
      if (state.selectedItem) refreshPreviewDiff();
    });

    document.addEventListener("keydown", (ev) => {
      const target = ev.target;
      const tag = target && target.tagName ? target.tagName.toUpperCase() : "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (target && target.isContentEditable)) {
        return;
      }
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      const openModal = Array.from(document.querySelectorAll(".ui-modal-backdrop")).some(
        (m) => m.style.display && m.style.display !== "none"
      );
      if (openModal) return;

      const key = ev.key;
      if (key === "/") {
        ev.preventDefault();
        const searchId = state.mode === "manual"
          ? "manual-search-input"
          : (state.mode === "missing" ? "missing-search-input" : "insp-search-input");
        document.getElementById(searchId)?.focus();
      } else if (key === "?") {
        ev.preventDefault();
        if (window.showToast) {
          window.showToast("Shortcuts: J/↓ Next · K/↑ Prev · A Approve · Shift+A Proxy Only · R Reject · S Skip · / Search", "info", { duration: 6000 });
        }
      } else if (state.mode === "queue" && state.items.length) {
        if (key === "j" || key === "ArrowDown") {
          ev.preventDefault();
          const curIdx = state.items.findIndex((x) => x.id === state.selectedQueueId);
          const nextIdx = Math.min(state.items.length - 1, curIdx + 1);
          selectQueueItem(state.items[nextIdx].id);
        } else if (key === "k" || key === "ArrowUp") {
          ev.preventDefault();
          const curIdx = state.items.findIndex((x) => x.id === state.selectedQueueId);
          const prevIdx = Math.max(0, (curIdx === -1 ? 0 : curIdx) - 1);
          selectQueueItem(state.items[prevIdx].id);
        } else if (key === "a" || key === "A") {
          if (state.selectedItem && state.selectedItem.proposed_metadata) {
            ev.preventDefault();
            const wb = ev.shiftKey ? false : Boolean(state.preferences?.mapping_writeback_enabled ?? true);
            handleApprove(wb);
          }
        } else if (key === "r" || key === "R") {
          if (state.selectedItem) {
            ev.preventDefault();
            document.getElementById("btn-reject-item")?.click();
          }
        } else if (key === "s" || key === "S") {
          ev.preventDefault();
          document.getElementById("btn-skip-next")?.click();
        }
      }
    });

    const busy = Boolean(
      initialState.worker_status?.is_running ||
      initialState.apply_status?.is_running ||
      (initialState.apply_status?.queued_count || 0) > 0 ||
      initialState.mangabaka_status?.is_downloading ||
      initialState.bookwalker_status?.is_downloading
    );
    if (busy) ensurePolling(true);
    window.addEventListener("popstate", () => {
      hydrateMappingFromUrl();
    });
    await hydrateMappingFromUrl();
  });
})();
