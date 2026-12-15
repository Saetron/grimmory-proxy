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
    statusFilter: "pending_review",
    page: 0,
    size: 50,
    total: 0,
    items: [],
    selectedQueueId: null,
    selectedItem: null,
    pollTimer: null,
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

  function isSafeHttpUrl(url) {
    return typeof url === "string" && /^https?:\/\//i.test(url.trim());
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
        summaryEl.textContent = rulesCount
          ? `${spreadTxt} • ${rulesCount} metadata rule(s) matched`
          : spreadTxt;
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
      if (isSafeHttpUrl(item.selected_url)) {
        const a = el("a", "btn btn-secondary btn-sm", "Open Source Page");
        a.href = item.selected_url;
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
