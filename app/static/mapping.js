"use strict";

(() => {
  const initialState = window.INITIAL_MAPPING_STATE || {};
  const PROVIDER_LABELS = {
    mangabaka: "MangaBaka",
    jnovel: "J-Novel Club",
    bookwalker: "BOOK☆WALKER",
    koakuma: "Koakuma",
  };
  const STATUS_LABELS = {
    pending_fetch: "Queued",
    fetching: "Fetching",
    pending_review: "Ready for Review",
    no_match: "No Match",
    applied: "Applied",
    rejected: "Rejected",
    error: "Error",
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
    { key: "description", label: "Description" },
  ];

  const state = {
    mode: "queue",
    statusFilter: "pending_review",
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
  };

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
    const queued = (counts.pending_fetch || 0) + (counts.fetching || 0);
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

  function updateMangaBakaCard(mb) {
    if (!mb) return;
    const badge = document.getElementById("mb-status-badge");
    if (badge) {
      badge.textContent = mb.installed ? "Installed" : "Not Downloaded";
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
          updateMangaBakaCard(st.mangabaka_status);
          updateWorkerCard(st.worker_status);
          await loadQueue(false);
          const stillBusy = Boolean(
            (st.worker_status && st.worker_status.is_running) ||
            (st.mangabaka_status && st.mangabaka_status.is_downloading)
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

  function getSelectedFields() {
    return Array.from(document.querySelectorAll(".insp-field-cb:checked")).map((cb) => cb.value);
  }

  function formatFieldValue(val) {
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
    return s.length > 380 ? `${s.slice(0, 380)}…` : s;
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
    if (!listEl) return;

    clearNode(listEl);
    if (totalEl) totalEl.textContent = `${state.total} item${state.total === 1 ? "" : "s"}`;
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

      card.append(topRow, metaRow);
      card.addEventListener("click", () => selectQueueItem(item.id));
      listEl.appendChild(card);
    });
  }

  async function loadQueue(preserveSelection = true) {
    const params = new URLSearchParams({
      page: String(state.page),
      size: String(state.size),
    });
    if (state.statusFilter) params.set("status", state.statusFilter);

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
      td.colSpan = 3;
      td.style.padding = "1rem";
      td.style.color = "var(--color-text-muted)";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    const mergeMode = document.getElementById("insp-merge-mode")?.value || "fill_missing";
    const applyRules = Boolean(document.getElementById("insp-apply-rules")?.checked);
    const fields = getSelectedFields();
    const params = new URLSearchParams({
      merge_mode: mergeMode,
      apply_rules: String(applyRules),
      fields: fields.join(","),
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

      DIFF_FIELDS.forEach(({ key, label }) => {
        const tr = el("tr");
        const beforeVal = before[key];
        const afterVal = after[key];
        const changed = !valuesEqual(beforeVal, afterVal);
        if (changed) {
          tr.style.background = "rgba(99, 102, 241, 0.08)";
        }

        const tdField = el("td", null, label);
        tdField.style.padding = "0.5rem 0.65rem";
        tdField.style.fontWeight = "600";
        tdField.style.color = "var(--color-text-strong)";
        tdField.style.borderTop = "1px solid var(--color-border)";
        tdField.style.verticalAlign = "top";

        const tdBefore = el("td", null, formatFieldValue(beforeVal));
        tdBefore.style.padding = "0.5rem 0.65rem";
        tdBefore.style.color = "var(--color-text-muted)";
        tdBefore.style.borderTop = "1px solid var(--color-border)";
        tdBefore.style.verticalAlign = "top";

        const tdAfter = el("td", null, formatFieldValue(afterVal));
        tdAfter.style.padding = "0.5rem 0.65rem";
        tdAfter.style.color = changed ? "var(--color-text-strong)" : "var(--color-text-secondary)";
        tdAfter.style.fontWeight = changed ? "600" : "400";
        tdAfter.style.borderTop = "1px solid var(--color-border)";
        tdAfter.style.verticalAlign = "top";

        tr.append(tdField, tdBefore, tdAfter);
        tbody.appendChild(tr);
      });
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

  async function handleApprove(writeback) {
    const item = state.selectedItem;
    if (!item) return;
    const mergeMode = document.getElementById("insp-merge-mode")?.value || "fill_missing";
    const applyRules = Boolean(document.getElementById("insp-apply-rules")?.checked);
    const selectedFields = getSelectedFields();
    try {
      const res = await apiJson(`/admin/api/mapping/queue/${item.id}/approve`, {
        method: "POST",
        body: {
          merge_mode: mergeMode,
          selected_fields: selectedFields,
          apply_rules: applyRules,
          writeback,
        },
      });
      updateCounts(res.counts);
      const wbMsg = writeback
        ? `, Grimmory writeback succeeded for ${res.written_back_books || 0}, failed ${res.error_count || 0}`
        : " (local proxy only)";
      showBanner(`Applied metadata to ${res.affected_books || 0} book(s)${wbMsg}.`, Boolean(res.error_count));
      if (state.statusFilter === "pending_review" || state.statusFilter === "no_match") {
        advanceToNextAfterMutation(item.id);
      } else {
        await loadQueue(true);
      }
    } catch (err) {
      showBanner(err.message, true);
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

    document.querySelectorAll("#mapping-status-tabs .tab-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        document.querySelectorAll("#mapping-status-tabs .tab-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.statusFilter = btn.dataset.status ?? "";
        state.page = 0;
        state.selectedQueueId = null;
        state.selectedItem = null;
        await loadQueue(false);
      });
    });

    document.getElementById("btn-page-prev")?.addEventListener("click", async () => {
      if (state.page > 0) {
        state.page -= 1;
        await loadQueue(false);
      }
    });

    document.getElementById("btn-page-next")?.addEventListener("click", async () => {
      const totalPages = Math.max(1, Math.ceil(state.total / state.size));
      if (state.page + 1 < totalPages) {
        state.page += 1;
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

    document.getElementById("insp-merge-mode")?.addEventListener("change", refreshPreviewDiff);
    document.getElementById("insp-apply-rules")?.addEventListener("change", refreshPreviewDiff);
    document.querySelectorAll(".insp-field-cb").forEach((cb) => {
      cb.addEventListener("change", refreshPreviewDiff);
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
        await switchMode(btn.dataset.mode || "queue");
      });
    });

    // Manual Match Table controls & infinite scroll
    ["manual-target-type", "manual-library-select", "manual-missing-only", "manual-unmapped-only"].forEach((id) => {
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
  }

  async function switchMode(newMode) {
    state.mode = newMode === "manual" ? "manual" : "queue";
    document.querySelectorAll("#mapping-mode-tabs .tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mode === state.mode);
    });
    const queuePanel = document.getElementById("mapping-panel-queue");
    const manualPanel = document.getElementById("mapping-panel-manual");
    if (queuePanel) queuePanel.style.display = state.mode === "queue" ? "block" : "none";
    if (manualPanel) manualPanel.style.display = state.mode === "manual" ? "block" : "none";

    if (state.mode === "manual" && !state.manualLoaded) {
      await loadManualCatalog(true);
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
    return /^(https?:\/\/|mangabaka:|koakuma:)/i.test(String(text || "").trim());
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
      const res = await apiJson("/admin/api/mapping/manual-match", {
        method: "POST",
        body: {
          target_type: row.target_type,
          target_id: row.target_id,
          url: cleaned,
        },
      });
      updateCounts(res.counts);
      const qItem = res.item || {};
      row.queue_id = qItem.id;
      row.queue_status = qItem.status;
      row.selected_provider = qItem.selected_provider;
      row.selected_url = qItem.selected_url || null;
      row.confidence = qItem.confidence;
      row.error_message = qItem.error_message;
      if (input && qItem.selected_url) input.value = qItem.selected_url;

      renderManualRowStatus(row, statusWrap);
      if (qItem.status === "pending_review") {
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

    const rowStack = el("div");
    rowStack.style.display = "flex";
    rowStack.style.flexDirection = "column";
    rowStack.style.gap = "0.35rem";
    rowStack.appendChild(el("span", badgeClass, label));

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

    if (row.queue_id) {
      const reviewBtn = el("button", "btn btn-secondary btn-sm", "Review");
      reviewBtn.type = "button";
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
      td.colSpan = 4;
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
        pillRow.appendChild(el("span", "chip-pill", `${row.genres_count || 0} genres`));
        pillRow.appendChild(el("span", "chip-pill", `${row.tags_count || 0} tags`));
        if (row.language) pillRow.appendChild(el("span", "chip-pill", row.language));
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

        inputRow.append(input, fetchBtn);
        tdDrop.appendChild(inputRow);

        // Col 4: Status & Actions
        const tdStatus = el("td");
        tdStatus.style.padding = "0.6rem 0.65rem";
        tdStatus.style.borderTop = "1px solid var(--color-border)";
        tdStatus.style.verticalAlign = "top";
        renderManualRowStatus(row, tdStatus);

        const uiRefs = { input, fetchBtn, statusWrap: tdStatus };

        fetchBtn.addEventListener("click", () => submitManualMatch(row, input.value, uiRefs));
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

        tr.append(tdTitle, tdMeta, tdDrop, tdStatus);
        tbody.appendChild(tr);
      });
    }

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
      const targetType = document.getElementById("manual-target-type")?.value || "book";
      const libVal = document.getElementById("manual-library-select")?.value || "";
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
      if (searchVal) params.set("search", searchVal);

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
    updateMangaBakaCard(initialState.mangabaka_status);
    updateWorkerCard(initialState.worker_status);
    bindEvents();

    const busy = Boolean(
      initialState.worker_status?.is_running ||
      initialState.mangabaka_status?.is_downloading
    );
    if (busy) ensurePolling(true);
    await loadQueue(false);
  });
})();
