// Taxonomy Browser & Metadata Rules UI Controller

const _metaNativeFetch = window.fetch.bind(window);
window.fetch = async (...args) => {
  const res = await _metaNativeFetch(...args);
  if (res.status === 401 && !window.location.pathname.startsWith("/admin/login")) {
    window.location.href = "/admin/login";
  }
  return res;
};

let currentRules = Array.isArray(window.INITIAL_RULES) ? window.INITIAL_RULES : [];
let currentTaxKind = "tag";
let currentTaxPage = 0;
let currentDupKind = "tag";
const TAX_PAGE_SIZE = 50;
let dragSourceRuleId = null;
let jobPollTimer = null;

function showMetaBanner(message, type = "info") {
  const banner = document.getElementById("meta-feedback-banner");
  if (!banner) return;
  banner.style.display = "block";
  if (type === "success") {
    banner.style.background = "var(--color-success-bg)";
    banner.style.border = "1px solid var(--color-success-border)";
    banner.style.color = "#4ade80";
  } else if (type === "danger" || type === "error") {
    banner.style.background = "var(--color-danger-bg)";
    banner.style.border = "1px solid var(--color-danger-border)";
    banner.style.color = "#f87171";
  } else {
    banner.style.background = "rgba(59, 130, 246, 0.12)";
    banner.style.border = "1px solid rgba(59, 130, 246, 0.3)";
    banner.style.color = "#60a5fa";
  }
  banner.textContent = message;
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

const DYNAMIC_AUTHOR_MATCH_TYPES = new Set(["matches_book_authors", "matches_any_author"]);
const CONDITIONAL_ACTIONS = new Set(["add_to", "remove_from", "set_age_rating"]);
const MATCH_TYPE_LABELS = {
  case_insensitive: "exact (ci)",
  exact: "exact",
  contains: "contains",
  regex: "regex",
  not_exists: "missing",
  matches_book_authors: "book authors",
  matches_any_author: "any author",
};
const CONTENT_RATING_LABELS = {
  EVERYONE: "Everyone",
  TEEN: "Teen",
  MATURE: "Mature",
  ADULT: "Adult",
  EXPLICIT: "Explicit",
};

function updateActionFieldVisibility() {
  const sourceSelect = document.getElementById("rule-source-field");
  const matchTypeSelect = document.getElementById("rule-match-type");
  const matchType = matchTypeSelect.value;
  const isDynAuthor = DYNAMIC_AUTHOR_MATCH_TYPES.has(matchType);

  Array.from(sourceSelect.options).forEach((opt) => {
    if (opt.value === "author") {
      opt.disabled = isDynAuthor;
    }
  });
  if (isDynAuthor && sourceSelect.value === "author") {
    sourceSelect.value = "tag";
  }

  const sourceField = sourceSelect.value;
  const actionSelect = document.getElementById("rule-action");
  const isDesc = sourceField === "description";
  const isNotExists = matchType === "not_exists";

  Array.from(actionSelect.options).forEach((opt) => {
    if (isNotExists) {
      opt.disabled = !CONDITIONAL_ACTIONS.has(opt.value);
    } else if (opt.value === "copy_to" || opt.value === "move_to") {
      opt.disabled = isDesc;
    } else {
      opt.disabled = false;
    }
  });
  if (isNotExists && !CONDITIONAL_ACTIONS.has(actionSelect.value)) {
    actionSelect.value = "add_to";
  } else if (isDesc && (actionSelect.value === "copy_to" || actionSelect.value === "move_to")) {
    actionSelect.value = "remove";
  }

  const gMatchPattern = document.getElementById("group-match-pattern");
  const patternInput = document.getElementById("rule-match-pattern");
  const patternHint = document.getElementById("hint-match-pattern");
  const gDynHint = document.getElementById("group-dynamic-author-hint");
  const dynHintText = document.getElementById("dynamic-author-hint-text");

  if (isDynAuthor) {
    if (gMatchPattern) gMatchPattern.style.display = "none";
    patternInput.required = false;
    if (gDynHint) gDynHint.style.display = "block";
    if (dynHintText) {
      dynHintText.textContent = matchType === "matches_any_author"
        ? "Automatically matches any author name across the catalog (case-insensitive, including 'Last, First' ↔ 'First Last' and 'author:' / 'artist:' / 'by:' prefixes)."
        : "Automatically matches the book's own authors (case-insensitive, including 'Last, First' ↔ 'First Last' and 'author:' / 'artist:' / 'by:' prefixes).";
    }
  } else {
    if (gMatchPattern) gMatchPattern.style.display = "block";
    if (gDynHint) gDynHint.style.display = "none";
    if (isNotExists) {
      patternInput.required = false;
      patternInput.placeholder = "e.g. nsfw (or leave blank / * for empty field)";
      if (patternHint) {
        patternHint.textContent = "Matches when this value is absent from the source field (leave blank or '*' to match only when empty).";
      }
    } else {
      patternInput.required = true;
      if (isDesc) {
        patternInput.placeholder = "e.g. Source: or ^\\[Scanlated by.*\\]$";
        if (patternHint) {
          patternHint.textContent = "Matches each line of the book description independently.";
        }
      } else {
        patternInput.placeholder = "e.g. nsfw or ^Sci[- ]?Fi$";
        if (patternHint) {
          patternHint.textContent = "";
        }
      }
    }
  }

  const action = actionSelect.value;
  const gTargetField = document.getElementById("group-target-field");
  const gTargetValue = document.getElementById("group-target-value");
  const targetValInput = document.getElementById("rule-target-value");
  const labelTargetValue = document.getElementById("label-target-value");
  const hintTargetValue = document.getElementById("hint-target-value");
  const gAge = document.getElementById("group-age-rating");

  const needsTargetField = action === "copy_to" || action === "move_to" || action === "add_to" || action === "remove_from";
  gTargetField.style.display = needsTargetField ? "block" : "none";
  gTargetValue.style.display = (action === "alias" || needsTargetField) ? "block" : "none";
  gAge.style.display = (action === "set_age_rating") ? "block" : "none";

  if (action === "alias") {
    labelTargetValue.textContent = isDesc ? "Line Replacement" : "Replacement Value";
    if (targetValInput) targetValInput.placeholder = "e.g. Science Fiction";
    hintTargetValue.textContent = isDesc
      ? "Required. Replaces matching lines (or matched text for contains/regex)."
      : "Required. Replaces matched items (supports regex \\1).";
  } else if (action === "add_to") {
    labelTargetValue.textContent = "Value(s) to Add";
    if (targetValInput) targetValInput.placeholder = "e.g. Fantasy or Fantasy, Adventure";
    hintTargetValue.textContent = "Required. Adds these value(s) to the target field when matched (comma-separated for multiple; keeps source intact).";
  } else if (action === "remove_from") {
    labelTargetValue.textContent = "Value(s) to Remove";
    if (targetValInput) targetValInput.placeholder = "e.g. SFW or SFW, Kids";
    hintTargetValue.textContent = "Required. Removes matching value(s) from the target field (case-insensitive, comma-separated for multiple).";
  } else if (action === "copy_to" || action === "move_to") {
    labelTargetValue.textContent = "Override Value (optional)";
    if (targetValInput) targetValInput.placeholder = "Leave blank to keep matched text";
    hintTargetValue.textContent = "Leave blank to keep the matched text when copying/moving.";
  }
}

const CONDITION_FIELD_OPTIONS = [
  ["tag", "Tag"],
  ["genre", "Genre"],
  ["mood", "Mood"],
  ["publisher", "Publisher"],
  ["language", "Language"],
  ["author", "Author"],
  ["description", "Description"],
];
const CONDITION_MATCH_OPTIONS = [
  ["case_insensitive", "Exact (CI)"],
  ["exact", "Exact (Case)"],
  ["contains", "Contains"],
  ["regex", "Regex"],
  ["not_exists", "Missing / Not Exists"],
  ["matches_book_authors", "Book's Authors"],
  ["matches_any_author", "Any Author"],
];

function updateConditionsEmptyHint() {
  const list = document.getElementById("rule-conditions-list");
  const hint = document.getElementById("rule-conditions-empty-hint");
  if (!list || !hint) return;
  hint.style.display = list.children.length ? "none" : "block";
}

function clearConditionRows() {
  const list = document.getElementById("rule-conditions-list");
  if (list) list.textContent = "";
  updateConditionsEmptyHint();
}

function addConditionRow(cond = null) {
  const list = document.getElementById("rule-conditions-list");
  if (!list) return;

  const row = el("div", "rule-condition-row");
  const andBadge = el("span", "chip-pill chip-pill-primary", "AND");

  const sfSel = el("select", "form-control cond-source-field");
  sfSel.setAttribute("aria-label", "Condition field");
  CONDITION_FIELD_OPTIONS.forEach(([val, label]) => {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = label;
    sfSel.appendChild(opt);
  });

  const mtSel = el("select", "form-control cond-match-type");
  mtSel.setAttribute("aria-label", "Condition match type");
  CONDITION_MATCH_OPTIONS.forEach(([val, label]) => {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = label;
    mtSel.appendChild(opt);
  });

  const patInput = el("input", "form-control cond-match-pattern");
  patInput.type = "text";
  patInput.setAttribute("aria-label", "Condition pattern");

  const rmBtn = el("button", "btn btn-sm btn-danger-ghost", "×");
  rmBtn.type = "button";
  rmBtn.title = "Remove condition";
  rmBtn.setAttribute("aria-label", "Remove condition");

  sfSel.value = (cond && cond.source_field) ? cond.source_field : "tag";
  mtSel.value = (cond && cond.match_type) ? cond.match_type : "case_insensitive";
  patInput.value = (cond && cond.match_pattern && cond.match_pattern !== "*")
    ? cond.match_pattern
    : ((cond && cond.match_pattern === "*" && mtSel.value === "not_exists") ? "*" : "");

  const syncCondRowState = () => {
    const mt = mtSel.value;
    const isDyn = DYNAMIC_AUTHOR_MATCH_TYPES.has(mt);
    const isNotExists = mt === "not_exists";
    Array.from(sfSel.options).forEach((opt) => {
      if (opt.value === "author") opt.disabled = isDyn;
    });
    if (isDyn && sfSel.value === "author") {
      sfSel.value = "tag";
    }
    if (isDyn) {
      patInput.style.display = "none";
      patInput.required = false;
    } else {
      patInput.style.display = "block";
      patInput.required = !isNotExists;
      patInput.placeholder = isNotExists ? "missing value or *" : "e.g. comedy";
    }
  };

  sfSel.addEventListener("change", syncCondRowState);
  mtSel.addEventListener("change", syncCondRowState);
  rmBtn.addEventListener("click", () => {
    row.remove();
    updateConditionsEmptyHint();
  });

  row.append(andBadge, sfSel, mtSel, patInput, rmBtn);
  list.appendChild(row);
  syncCondRowState();
  updateConditionsEmptyHint();
}

function collectConditionsFromForm() {
  const list = document.getElementById("rule-conditions-list");
  if (!list) return [];
  const conds = [];
  list.querySelectorAll(".rule-condition-row").forEach((row) => {
    const sf = row.querySelector(".cond-source-field").value;
    const mt = row.querySelector(".cond-match-type").value;
    const rawPat = row.querySelector(".cond-match-pattern").value.trim();
    const mp = (DYNAMIC_AUTHOR_MATCH_TYPES.has(mt) || mt === "not_exists") ? (rawPat || "*") : rawPat;
    conds.push({
      source_field: sf,
      match_type: mt,
      match_pattern: mp,
    });
  });
  return conds;
}

function resetRuleForm() {
  document.getElementById("rule-id").value = "";
  document.getElementById("rule-name").value = "";
  document.getElementById("rule-source-field").value = "tag";
  document.getElementById("rule-match-type").value = "case_insensitive";
  document.getElementById("rule-match-pattern").value = "";
  document.getElementById("rule-action").value = "alias";
  document.getElementById("rule-target-field").value = "genre";
  document.getElementById("rule-target-value").value = "";
  document.getElementById("rule-age-rating").value = "";
  document.getElementById("rule-content-rating").value = "";
  document.getElementById("rule-age-mode").value = "max";
  document.getElementById("rule-library-id").value = "";
  document.getElementById("rule-stop-on-match").value = "false";
  document.getElementById("rule-enabled").checked = true;
  document.getElementById("rule-form-title").textContent = "Create Metadata Rule";
  document.getElementById("btn-reset-rule-form").style.display = "none";
  clearConditionRows();
  updateActionFieldVisibility();
}

function loadRuleIntoForm(rule) {
  document.getElementById("rule-id").value = String(rule.id || "");
  document.getElementById("rule-name").value = rule.name || "";
  document.getElementById("rule-source-field").value = rule.source_field || "tag";
  document.getElementById("rule-match-type").value = rule.match_type || "case_insensitive";
  document.getElementById("rule-match-pattern").value = rule.match_pattern || "";
  document.getElementById("rule-action").value = rule.action || "alias";
  document.getElementById("rule-target-field").value = rule.target_field || "genre";
  document.getElementById("rule-target-value").value = rule.target_value || "";
  document.getElementById("rule-age-rating").value = rule.age_rating !== null && rule.age_rating !== undefined ? String(rule.age_rating) : "";
  document.getElementById("rule-content-rating").value = rule.content_rating ? String(rule.content_rating).toUpperCase() : "";
  document.getElementById("rule-age-mode").value = rule.age_rating_mode || "max";
  document.getElementById("rule-library-id").value = rule.library_id !== null && rule.library_id !== undefined ? String(rule.library_id) : "";
  document.getElementById("rule-stop-on-match").value = rule.stop_on_match ? "true" : "false";
  document.getElementById("rule-enabled").checked = rule.enabled !== false;
  document.getElementById("rule-form-title").textContent = `Edit Rule #${rule.id}`;
  document.getElementById("btn-reset-rule-form").style.display = "inline-flex";
  clearConditionRows();
  if (Array.isArray(rule.conditions)) {
    rule.conditions.forEach((c) => addConditionRow(c));
  }
  updateActionFieldVisibility();
}

function cloneRuleIntoForm(rule) {
  loadRuleIntoForm(rule);
  document.getElementById("rule-id").value = "";
  const curName = document.getElementById("rule-name").value.trim();
  if (curName) {
    document.getElementById("rule-name").value = `${curName} (copy)`;
  }
  document.getElementById("rule-form-title").textContent = "Clone Metadata Rule";
  showMetaBanner("Cloned rule into form — adjust values and click Save Rule.", "info");
  const pat = document.getElementById("rule-match-pattern");
  if (pat && pat.style.display !== "none") {
    pat.focus();
  }
}

function prefillQuickRule(kind, value, action) {
  switchTab("rules");
  resetRuleForm();
  document.getElementById("rule-source-field").value = kind;
  document.getElementById("rule-match-type").value = "case_insensitive";
  document.getElementById("rule-match-pattern").value = value;
  document.getElementById("rule-action").value = action;
  if (action === "move_to" || action === "add_to" || action === "remove_from") {
    document.getElementById("rule-target-field").value = kind === "genre" ? "tag" : "genre";
  } else if (action === "set_age_rating") {
    document.getElementById("rule-age-rating").value = "18";
    document.getElementById("rule-content-rating").value = "";
  }
  updateActionFieldVisibility();
  const focusEl = (action === "alias" || action === "add_to" || action === "remove_from")
    ? document.getElementById("rule-target-value")
    : document.getElementById("rule-name");
  focusEl.focus();
}

function describeAction(rule) {
  const isDesc = rule.source_field === "description";
  if (rule.action === "alias") {
    return isDesc ? `Rewrite Lines → ${rule.target_value || ""}` : `Alias → ${rule.target_value || ""}`;
  }
  if (rule.action === "remove") return isDesc ? "Remove Lines" : "Remove";
  if (rule.action === "copy_to") {
    return rule.target_value
      ? `Copy → ${rule.target_field} (${rule.target_value})`
      : `Copy → ${rule.target_field}`;
  }
  if (rule.action === "move_to") {
    return rule.target_value
      ? `Move → ${rule.target_field} (${rule.target_value})`
      : `Move → ${rule.target_field}`;
  }
  if (rule.action === "add_to") {
    return `Add → ${rule.target_field}: ${rule.target_value || ""}`;
  }
  if (rule.action === "remove_from") {
    return `Remove from ${rule.target_field}: ${rule.target_value || ""}`;
  }
  if (rule.action === "set_age_rating") {
    const parts = [];
    if (rule.age_rating !== null && rule.age_rating !== undefined) {
      parts.push(`Age ${rule.age_rating}+`);
    }
    if (rule.content_rating) {
      const crKey = String(rule.content_rating).toUpperCase();
      const crLabel = CONTENT_RATING_LABELS[crKey] || rule.content_rating;
      parts.push(parts.length ? crLabel : `Content: ${crLabel}`);
    }
    const mode = rule.age_rating_mode || "max";
    return parts.length ? `${parts.join(" · ")} (${mode})` : `Set Rating (${mode})`;
  }
  return rule.action;
}

function renderRulesTable() {
  const tbody = document.getElementById("rules-tbody");
  tbody.textContent = "";

  if (!currentRules.length) {
    const tr = el("tr");
    const td = el("td", null, "No metadata rules configured yet. Create one on the right or quick-add from Taxonomy Browser.");
    td.colSpan = 6;
    td.style.color = "var(--color-text-muted)";
    td.style.textAlign = "center";
    td.style.padding = "1.5rem";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  currentRules.forEach((rule, idx) => {
    const tr = el("tr", "rule-row");
    tr.draggable = true;
    tr.dataset.ruleId = String(rule.id);

    tr.addEventListener("dragstart", (e) => {
      dragSourceRuleId = rule.id;
      tr.classList.add("dragging");
      if (e.dataTransfer) e.dataTransfer.effectAllowed = "move";
    });
    tr.addEventListener("dragend", () => {
      tr.classList.remove("dragging");
      document.querySelectorAll(".rule-row.drag-over").forEach((n) => n.classList.remove("drag-over"));
    });
    tr.addEventListener("dragover", (e) => {
      e.preventDefault();
      tr.classList.add("drag-over");
    });
    tr.addEventListener("dragleave", () => {
      tr.classList.remove("drag-over");
    });
    tr.addEventListener("drop", async (e) => {
      e.preventDefault();
      tr.classList.remove("drag-over");
      if (dragSourceRuleId === null || dragSourceRuleId === rule.id) return;
      const fromIdx = currentRules.findIndex((r) => r.id === dragSourceRuleId);
      const toIdx = currentRules.findIndex((r) => r.id === rule.id);
      if (fromIdx === -1 || toIdx === -1) return;
      const [moved] = currentRules.splice(fromIdx, 1);
      currentRules.splice(toIdx, 0, moved);
      await persistRuleOrder();
    });

    // Order column
    const tdOrder = el("td", "col-tight");
    const orderWrap = el("div");
    orderWrap.style.display = "flex";
    orderWrap.style.alignItems = "center";
    orderWrap.style.gap = "0.25rem";
    const handle = el("span", "drag-handle", "⋮⋮");
    handle.title = "Drag to reorder";
    const numSpan = el("span", null, `${idx + 1}`);
    numSpan.style.fontWeight = "700";
    numSpan.style.color = "var(--color-text-muted)";
    orderWrap.appendChild(handle);
    orderWrap.appendChild(numSpan);
    tdOrder.appendChild(orderWrap);

    // Name / Scope column
    const tdName = el("td");
    const titleDiv = el("div", null, rule.name || `${rule.source_field}: ${rule.match_pattern}`);
    titleDiv.style.fontWeight = "600";
    titleDiv.style.color = "var(--color-text-strong)";
    tdName.appendChild(titleDiv);
    const metaBadges = el("div");
    metaBadges.style.display = "flex";
    metaBadges.style.gap = "0.3rem";
    metaBadges.style.flexWrap = "wrap";
    metaBadges.style.marginTop = "0.2rem";
    if (rule.library_id !== null && rule.library_id !== undefined) {
      metaBadges.appendChild(el("span", "chip-pill", `Lib #${rule.library_id}`));
    }
    if (rule.stop_on_match) {
      metaBadges.appendChild(el("span", "chip-pill chip-pill-primary", "Stop on match"));
    }
    tdName.appendChild(metaBadges);

    // Match column
    const tdMatch = el("td");
    const matchLabel = `${rule.source_field} · ${MATCH_TYPE_LABELS[rule.match_type] || rule.match_type}`;
    const matchPill = el("span", "chip-pill", matchLabel);
    matchPill.title = `${rule.source_field} (${rule.match_type})`;
    tdMatch.appendChild(matchPill);
    const patCode = el("div");
    patCode.style.marginTop = "0.2rem";
    if (rule.match_type === "matches_book_authors") {
      patCode.appendChild(el("span", "chip-pill chip-pill-primary", "Book's authors"));
    } else if (rule.match_type === "matches_any_author") {
      patCode.appendChild(el("span", "chip-pill chip-pill-primary", "Any catalog author"));
    } else if (rule.match_type === "not_exists" && rule.match_pattern === "*") {
      patCode.appendChild(el("span", "chip-pill chip-pill-primary", "Empty field"));
    } else {
      const codeEl = el("code", "rule-pattern-code", rule.match_pattern);
      codeEl.title = rule.match_pattern;
      patCode.appendChild(codeEl);
    }
    tdMatch.appendChild(patCode);
    if (Array.isArray(rule.conditions) && rule.conditions.length > 0) {
      rule.conditions.forEach((cond) => {
        const condWrap = el("div", "rule-cond-summary");
        condWrap.appendChild(el("span", "chip-pill chip-pill-primary", "AND"));
        const cLabel = `${cond.source_field} · ${MATCH_TYPE_LABELS[cond.match_type] || cond.match_type}`;
        condWrap.appendChild(el("span", "chip-pill", cLabel));
        if (cond.match_type === "matches_book_authors") {
          condWrap.appendChild(el("span", "chip-pill chip-pill-primary", "Book's authors"));
        } else if (cond.match_type === "matches_any_author") {
          condWrap.appendChild(el("span", "chip-pill chip-pill-primary", "Any author"));
        } else if (cond.match_type === "not_exists" && cond.match_pattern === "*") {
          condWrap.appendChild(el("span", "chip-pill chip-pill-primary", "Empty field"));
        } else {
          const cCode = el("code", "rule-pattern-code", cond.match_pattern);
          cCode.title = cond.match_pattern;
          condWrap.appendChild(cCode);
        }
        tdMatch.appendChild(condWrap);
      });
    }

    // Action column
    const tdAction = el("td");
    const actClass = (rule.action === "remove" || rule.action === "remove_from")
      ? "chip-pill chip-pill-danger"
      : (rule.action === "set_age_rating" ? "chip-pill chip-pill-primary" : "chip-pill chip-pill-success");
    const actionDesc = describeAction(rule);
    const actPill = el("span", `${actClass} rule-action-pill`, actionDesc);
    actPill.title = (rule.action === "remove" && rule.source_field === "description")
      ? "Remove matching lines from description"
      : actionDesc;
    tdAction.appendChild(actPill);

    // Enabled toggle
    const tdEnabled = el("td", "col-tight col-center");
    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.checked = Boolean(rule.enabled);
    chk.addEventListener("change", () => toggleRuleEnabled(rule, chk.checked));
    tdEnabled.appendChild(chk);

    // Controls
    const tdCtrl = el("td", "col-tight");
    const ctrlWrap = el("div", "rule-controls");

    const btnUp = el("button", "btn btn-sm btn-ghost btn-icon-sm", "↑");
    btnUp.type = "button";
    btnUp.disabled = idx === 0;
    btnUp.title = "Move up";
    btnUp.setAttribute("aria-label", "Move rule up");
    btnUp.addEventListener("click", () => moveRule(idx, -1));

    const btnDown = el("button", "btn btn-sm btn-ghost btn-icon-sm", "↓");
    btnDown.type = "button";
    btnDown.disabled = idx === currentRules.length - 1;
    btnDown.title = "Move down";
    btnDown.setAttribute("aria-label", "Move rule down");
    btnDown.addEventListener("click", () => moveRule(idx, 1));

    const btnEdit = el("button", "btn btn-sm btn-secondary", "Edit");
    btnEdit.type = "button";
    btnEdit.addEventListener("click", () => loadRuleIntoForm(rule));

    const btnClone = el("button", "btn btn-sm btn-ghost", "Clone");
    btnClone.type = "button";
    btnClone.title = "Clone rule into editor";
    btnClone.addEventListener("click", () => cloneRuleIntoForm(rule));

    const btnDel = el("button", "btn btn-sm btn-danger-ghost", "Del");
    btnDel.type = "button";
    btnDel.addEventListener("click", () => deleteRule(rule.id));

    ctrlWrap.append(btnUp, btnDown, btnEdit, btnClone, btnDel);
    tdCtrl.appendChild(ctrlWrap);

    tr.append(tdOrder, tdName, tdMatch, tdAction, tdEnabled, tdCtrl);
    tbody.appendChild(tr);
  });
}

async function moveRule(idx, delta) {
  const targetIdx = idx + delta;
  if (targetIdx < 0 || targetIdx >= currentRules.length) return;
  const [moved] = currentRules.splice(idx, 1);
  currentRules.splice(targetIdx, 0, moved);
  await persistRuleOrder();
}

async function persistRuleOrder() {
  const ruleIds = currentRules.map((r) => r.id);
  try {
    const res = await fetch("/admin/api/metadata/rules/reorder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rule_ids: ruleIds }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to reorder rules");
    currentRules = data.rules || currentRules;
    renderRulesTable();
    showMetaBanner("Rule evaluation order updated.", "success");
  } catch (err) {
    showMetaBanner("Reorder failed: " + err.message, "danger");
  }
}

async function toggleRuleEnabled(rule, enabled) {
  try {
    const res = await fetch(`/admin/api/metadata/rules/${rule.id}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to update rule");
    const idx = currentRules.findIndex((r) => r.id === rule.id);
    if (idx !== -1) currentRules[idx] = data.rule;
    await refreshSummary();
  } catch (err) {
    showMetaBanner("Update failed: " + err.message, "danger");
    renderRulesTable();
  }
}

async function deleteRule(ruleId) {
  if (!confirm(`Delete metadata rule #${ruleId}?`)) return;
  try {
    const res = await fetch(`/admin/api/metadata/rules/${ruleId}`, { method: "DELETE" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Delete failed");
    currentRules = currentRules.filter((r) => r.id !== ruleId);
    if (document.getElementById("rule-id").value === String(ruleId)) {
      resetRuleForm();
    }
    renderRulesTable();
    await refreshSummary();
    showMetaBanner(`Deleted rule #${ruleId}. Re-apply locally to revert local catalog if needed.`, "success");
  } catch (err) {
    showMetaBanner("Delete failed: " + err.message, "danger");
  }
}

async function saveRuleForm(e) {
  e.preventDefault();
  const ruleId = document.getElementById("rule-id").value.trim();
  const action = document.getElementById("rule-action").value;
  const ageRaw = document.getElementById("rule-age-rating").value.trim();
  const contentRaw = document.getElementById("rule-content-rating").value.trim();
  const libRaw = document.getElementById("rule-library-id").value.trim();

  const matchTypeVal = document.getElementById("rule-match-type").value;
  const rawPattern = document.getElementById("rule-match-pattern").value.trim();
  const needsTargetField = action === "copy_to" || action === "move_to" || action === "add_to" || action === "remove_from";
  const payload = {
    name: document.getElementById("rule-name").value.trim(),
    enabled: document.getElementById("rule-enabled").checked,
    source_field: document.getElementById("rule-source-field").value,
    match_type: matchTypeVal,
    match_pattern: (DYNAMIC_AUTHOR_MATCH_TYPES.has(matchTypeVal) || matchTypeVal === "not_exists") ? (rawPattern || "*") : rawPattern,
    action,
    target_field: needsTargetField ? document.getElementById("rule-target-field").value : null,
    target_value: (action === "alias" || needsTargetField) ? (document.getElementById("rule-target-value").value.trim() || null) : null,
    age_rating: action === "set_age_rating" && ageRaw !== "" ? Number(ageRaw) : null,
    content_rating: action === "set_age_rating" && contentRaw !== "" ? contentRaw : null,
    age_rating_mode: document.getElementById("rule-age-mode").value,
    library_id: libRaw !== "" ? Number(libRaw) : null,
    stop_on_match: document.getElementById("rule-stop-on-match").value === "true",
    conditions: collectConditionsFromForm(),
  };

  const url = ruleId ? `/admin/api/metadata/rules/${ruleId}` : "/admin/api/metadata/rules";
  const method = ruleId ? "PUT" : "POST";

  try {
    const res = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to save rule");

    if (ruleId) {
      const idx = currentRules.findIndex((r) => String(r.id) === String(ruleId));
      if (idx !== -1) currentRules[idx] = data.rule;
      showMetaBanner(`Updated rule #${ruleId}.`, "success");
    } else {
      currentRules.push(data.rule);
      showMetaBanner(`Created rule #${data.rule.id}.`, "success");
    }
    resetRuleForm();
    renderRulesTable();
    await refreshSummary();
  } catch (err) {
    showMetaBanner("Validation error: " + err.message, "danger");
  }
}

function updateConfigBadges(cfg) {
  if (!cfg) return;
  const autoBadge = document.getElementById("meta-cfg-auto-badge");
  const scopeBadge = document.getElementById("meta-cfg-scope-badge");
  if (autoBadge) {
    const enabled = Boolean(cfg.metadata_rules_enabled);
    autoBadge.textContent = `Sync Auto-Apply: ${enabled ? "Enabled" : "Disabled"}`;
    autoBadge.className = enabled ? "chip-pill chip-pill-success" : "chip-pill";
  }
  if (scopeBadge) {
    const wb = Boolean(cfg.metadata_rules_writeback_enabled);
    scopeBadge.textContent = `Scope: ${wb ? "Grimmory Writeback" : "Proxy-Side Only"}`;
    scopeBadge.className = wb ? "chip-pill chip-pill-danger" : "chip-pill chip-pill-primary";
  }
  const normBadge = document.getElementById("meta-cfg-norm-badge");
  if (normBadge) {
    const modes = cfg.metadata_taxonomy_case_modes || {};
    const activeModes = Object.entries(modes)
      .filter(([, v]) => v && v !== "none")
      .map(([k, v]) => `${k}=${v}`);
    const mergeDups = Boolean(cfg.metadata_merge_case_duplicates);
    const clearIsbn10 = Boolean(cfg.metadata_clear_isbn10);
    const parts = [];
    if (activeModes.length) parts.push(...activeModes);
    if (mergeDups) parts.push("Merge Case Dups");
    if (clearIsbn10) parts.push("Clear ISBN-10");
    normBadge.textContent = parts.length ? `Normalization: ${parts.join(", ")}` : "Normalization: Off";
    normBadge.className = parts.length ? "chip-pill chip-pill-success" : "chip-pill";
  }
  const mergeCb = document.getElementById("meta-merge-case-dups");
  if (mergeCb && cfg.metadata_merge_case_duplicates !== undefined) {
    mergeCb.checked = Boolean(cfg.metadata_merge_case_duplicates);
  }
  const clearIsbn10Cb = document.getElementById("meta-clear-isbn10");
  if (clearIsbn10Cb && cfg.metadata_clear_isbn10 !== undefined) {
    clearIsbn10Cb.checked = Boolean(cfg.metadata_clear_isbn10);
  }
  if (cfg.metadata_taxonomy_case_modes) {
    document.querySelectorAll(".meta-case-mode-select").forEach((sel) => {
      const f = sel.dataset.field;
      if (f && cfg.metadata_taxonomy_case_modes[f]) {
        sel.value = cfg.metadata_taxonomy_case_modes[f];
      }
    });
  }
}

async function saveNormalizationSettings() {
  const btn = document.getElementById("btn-save-normalization");
  const mergeCb = document.getElementById("meta-merge-case-dups");
  const clearIsbn10Cb = document.getElementById("meta-clear-isbn10");
  const caseModes = {};
  document.querySelectorAll(".meta-case-mode-select").forEach((sel) => {
    if (sel.dataset.field) caseModes[sel.dataset.field] = sel.value;
  });
  if (btn) btn.disabled = true;
  try {
    const res = await fetch("/admin/api/metadata/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        metadata_merge_case_duplicates: mergeCb ? Boolean(mergeCb.checked) : false,
        metadata_clear_isbn10: clearIsbn10Cb ? Boolean(clearIsbn10Cb.checked) : false,
        metadata_taxonomy_case_modes: caseModes,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to save normalization settings");
    if (data.config) {
      window.INITIAL_META_CONFIG = data.config;
      updateConfigBadges(data.config);
    }
    showMetaBanner("Normalization settings saved. Run Preview or Apply Rules to update your catalog.", "success");
  } catch (err) {
    showMetaBanner("Failed to save normalization settings: " + err.message, "danger");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function updateScheduleInfo(st) {
  const infoEl = document.getElementById("meta-schedule-info");
  if (!infoEl) return;
  const fallbackInterval = window.INITIAL_META_CONFIG && window.INITIAL_META_CONFIG.metadata_rules_interval_minutes !== undefined
    ? Number(window.INITIAL_META_CONFIG.metadata_rules_interval_minutes)
    : 0;
  const interval = st && st.interval_minutes !== undefined
    ? Number(st.interval_minutes)
    : fallbackInterval;
  if (interval > 0) {
    const nextStr = st && st.next_run_at ? ` · next run: ${new Date(st.next_run_at).toLocaleString()}` : "";
    infoEl.textContent = `Periodic schedule: Every ${interval} min${nextStr}`;
  } else {
    infoEl.textContent = "Periodic schedule: Disabled (0 min)";
  }
}

async function runPreview() {
  const panel = document.getElementById("preview-panel");
  const listEl = document.getElementById("preview-diffs-list");
  const summaryEl = document.getElementById("preview-summary-text");
  panel.style.display = "block";
  listEl.textContent = "Computing dry-run preview...";

  try {
    const res = await fetch("/admin/api/metadata/rules/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ limit: 50 }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Preview failed");

    summaryEl.textContent =
      `Books scanned: ${data.total_books} | Affected: ${data.affected_books} | Grimmory writeback eligible: ${data.writeback_eligible_books}`;
    listEl.textContent = "";

    if (!data.sample_diffs || !data.sample_diffs.length) {
      listEl.appendChild(el("div", null, "No books would be modified by the currently enabled rules."));
      return;
    }

    data.sample_diffs.forEach((diff) => {
      const card = el("div", "live-job-status");
      card.style.marginTop = "0";
      const header = el("div");
      header.style.display = "flex";
      header.style.justifyContent = "space-between";
      header.style.marginBottom = "0.45rem";
      header.appendChild(el("strong", null, `${diff.book_name} (#${diff.book_id})`));
      header.appendChild(
        el(
          "span",
          "chip-pill",
          Array.isArray(diff.matched_rule_ids) && diff.matched_rule_ids.length
            ? `Matched rules: ${diff.matched_rule_ids.join(", ")}`
            : "Normalization"
        )
      );
      card.appendChild(header);

      const fields = [
        ["Authors", (diff.before.authors || []).map((a) => a.name), (diff.after.authors || []).map((a) => a.name)],
        ["Tags", diff.before.tags || [], diff.after.tags || []],
        ["Genres", diff.before.genres || [], diff.after.genres || []],
        ["Moods", diff.before.moods || [], diff.after.moods || []],
        ["Publisher", diff.before.publisher ? [diff.before.publisher] : [], diff.after.publisher ? [diff.after.publisher] : []],
        ["Language", diff.before.language ? [diff.before.language] : [], diff.after.language ? [diff.after.language] : []],
        ["Age Rating", diff.before.age_rating !== null && diff.before.age_rating !== undefined ? [String(diff.before.age_rating)] : [], diff.after.age_rating !== null && diff.after.age_rating !== undefined ? [String(diff.after.age_rating)] : []],
        ["Content Rating", diff.before.content_rating ? [diff.before.content_rating] : [], diff.after.content_rating ? [diff.after.content_rating] : []],
        ["ISBN-10", diff.before.isbn10 ? [diff.before.isbn10] : [], diff.after.isbn10 ? [diff.after.isbn10] : []],
      ];

      fields.forEach(([label, bArr, aArr]) => {
        if (JSON.stringify(bArr) === JSON.stringify(aArr)) return;
        const row = el("div");
        row.style.fontSize = "0.8rem";
        row.style.marginTop = "0.25rem";
        const lbl = el("span", null, `${label}: `);
        lbl.style.fontWeight = "600";
        lbl.style.color = "var(--color-text-secondary)";
        const beforeSpan = el("span", "chip-pill chip-pill-danger", bArr.length ? bArr.join(", ") : "(none)");
        const arrow = el("span", null, " → ");
        const afterSpan = el("span", "chip-pill chip-pill-success", aArr.length ? aArr.join(", ") : "(none)");
        row.append(lbl, beforeSpan, arrow, afterSpan);
        card.appendChild(row);
      });

      const bDesc = diff.before.description || "";
      const aDesc = diff.after.description || "";
      if (bDesc !== aDesc) {
        const row = el("div");
        row.style.fontSize = "0.8rem";
        row.style.marginTop = "0.35rem";
        const lbl = el("div", null, "Description:");
        lbl.style.fontWeight = "600";
        lbl.style.color = "var(--color-text-secondary)";
        const beforeBox = el("pre", "chip-pill chip-pill-block chip-pill-danger", bDesc || "(empty)");
        const afterBox = el("pre", "chip-pill chip-pill-block chip-pill-success", aDesc || "(empty)");
        row.append(lbl, beforeBox, afterBox);
        card.appendChild(row);
      }

      listEl.appendChild(card);
    });
  } catch (err) {
    listEl.textContent = "";
    showMetaBanner("Preview failed: " + err.message, "danger");
  }
}

async function applyRules(writeback) {
  if (writeback) {
    const ok = confirm(
      "This will apply active rules and WRITE modified authors, tags, genres (categories), moods, publishers, descriptions, and age & content ratings back to your upstream Grimmory server. Continue?"
    );
    if (!ok) return;
  }

  try {
    const res = await fetch("/admin/api/metadata/rules/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ writeback, confirm_writeback: writeback }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to start apply job");

    if (data.status === "already_running") {
      showMetaBanner("A metadata rule job is already running.", "info");
    } else {
      showMetaBanner(
        writeback
          ? "Started rule application with Grimmory writeback."
          : "Started local proxy-only rule application.",
        "success"
      );
    }
    startJobPolling();
  } catch (err) {
    showMetaBanner("Apply failed: " + err.message, "danger");
  }
}

function updateJobStatusBox(st) {
  updateScheduleInfo(st);
  const box = document.getElementById("meta-job-box");
  const badge = document.getElementById("meta-job-badge");
  const cur = document.getElementById("meta-job-current");
  const cnt = document.getElementById("meta-job-counts");
  const bar = document.getElementById("meta-job-bar");
  const logs = document.getElementById("meta-job-logs");

  if (!box || !st) return;
  if (st.is_running || st.last_run_at || (st.logs && st.logs.length)) {
    box.style.display = "block";
  }

  if (badge) {
    badge.textContent = st.is_running ? "RUNNING" : (st.error_message ? "FAILED" : "IDLE");
    badge.className = st.is_running
      ? "status-badge status-running"
      : (st.error_message ? "status-badge status-failed" : "status-badge status-completed");
  }
  if (cur) cur.textContent = st.current_book || "-";
  if (cnt) {
    cnt.textContent = `Processed: ${st.processed_books || 0} / ${st.total_books || 0} | Modified: ${st.modified_books || 0} | Written Back: ${st.written_back_books || 0} | Errors: ${st.error_count || 0}`;
  }
  if (bar) {
    const pct = st.total_books > 0 ? Math.min(100, (st.processed_books / st.total_books) * 100) : 0;
    bar.style.width = `${pct}%`;
  }
  if (logs && Array.isArray(st.logs)) {
    logs.textContent = st.logs.join("\n");
    logs.scrollTop = logs.scrollHeight;
  }
}

function startJobPolling() {
  if (jobPollTimer) clearInterval(jobPollTimer);
  const pollOnce = async () => {
    try {
      const res = await fetch("/admin/api/metadata/status");
      if (!res.ok) return;
      const st = await res.json();
      updateJobStatusBox(st);
      if (!st.is_running) {
        clearInterval(jobPollTimer);
        jobPollTimer = null;
        await refreshSummary();
        if (document.getElementById("tab-panel-taxonomy").style.display !== "none") {
          await loadTaxonomy();
        }
      }
    } catch (_) {
      // ignore transient poll error
    }
  };
  pollOnce();
  jobPollTimer = setInterval(pollOnce, 1200);
}

async function clearIsbn10(writeback) {
  const libSel = document.getElementById("meta-clear-isbn10-lib");
  const libVal = libSel && libSel.value ? Number(libSel.value) : null;
  const libLabel = libVal && libSel ? libSel.options[libSel.selectedIndex].text : "all libraries";
  if (writeback) {
    const ok = confirm(
      `Clear ISBN-10 from books in ${libLabel} locally AND on your upstream Grimmory server (ISBN-13 is kept)?`
    );
    if (!ok) return;
  }

  const localBtn = document.getElementById("btn-clear-isbn10-local");
  const grimmoryBtn = document.getElementById("btn-clear-isbn10-grimmory");
  if (localBtn) localBtn.disabled = true;
  if (grimmoryBtn) grimmoryBtn.disabled = true;
  try {
    const res = await fetch("/admin/api/metadata/clear-isbn10", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ writeback: Boolean(writeback), library_id: libVal, dry_run: false }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to clear ISBN-10");
    const errTxt = data.error_count ? `, ${data.error_count} error(s)` : "";
    const msg = writeback
      ? `Cleared ISBN-10 on ${data.cleared_books || 0} book(s) (${data.written_back_books || 0} written back to Grimmory${errTxt}).`
      : `Cleared ISBN-10 locally on ${data.cleared_books || 0} book(s) (proxy-side only).`;
    showMetaBanner(msg, data.error_count ? "danger" : "success");
    await refreshSummary();
  } catch (err) {
    showMetaBanner("Failed to clear ISBN-10: " + err.message, "danger");
  } finally {
    if (localBtn) localBtn.disabled = false;
    if (grimmoryBtn) grimmoryBtn.disabled = false;
  }
}

async function refreshSummary() {
  try {
    const res = await fetch("/admin/api/metadata/summary");
    if (!res.ok) return;
    const data = await res.json();
    const s = data.summary || {};
    document.getElementById("kpi-authors").textContent = (s.authors_count || 0).toLocaleString();
    document.getElementById("kpi-tags").textContent = (s.tags_count || 0).toLocaleString();
    document.getElementById("kpi-genres").textContent = (s.genres_count || 0).toLocaleString();
    document.getElementById("kpi-moods").textContent = (s.moods_count || 0).toLocaleString();
    const kpiPub = document.getElementById("kpi-publishers");
    if (kpiPub) kpiPub.textContent = (s.publishers_count || 0).toLocaleString();
    const kpiLang = document.getElementById("kpi-languages");
    if (kpiLang) kpiLang.textContent = (s.languages_count || 0).toLocaleString();
    document.getElementById("kpi-rules").textContent = `${s.rules_enabled || 0} / ${s.rules_total || 0}`;
    document.getElementById("kpi-rated").textContent = (s.rated_series_count || 0).toLocaleString();
    const isbn10El = document.getElementById("meta-isbn10-count");
    if (isbn10El) isbn10El.textContent = `${(s.isbn10_books_count || 0).toLocaleString()} books with ISBN-10`;
    if (data.config) {
      window.INITIAL_META_CONFIG = data.config;
      updateConfigBadges(data.config);
    }
    if (data.job_status) updateJobStatusBox(data.job_status);
  } catch (_) {}
}

async function loadTaxonomy() {
  const libVal = document.getElementById("tax-library-filter").value;
  const sortVal = document.getElementById("tax-sort").value;
  const searchVal = document.getElementById("tax-search").value.trim();

  const params = new URLSearchParams({
    kind: currentTaxKind,
    sort: sortVal,
    page: String(currentTaxPage),
    size: String(TAX_PAGE_SIZE),
  });
  if (libVal) params.set("library_id", libVal);
  if (searchVal) params.set("search", searchVal);

  document.getElementById("tax-role-col").style.display = currentTaxKind === "author" ? "table-cell" : "none";

  try {
    const res = await fetch(`/admin/api/metadata/taxonomy?${params.toString()}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to load taxonomy");

    const tbody = document.getElementById("tax-tbody");
    tbody.textContent = "";
    const items = data.items || [];

    if (!items.length) {
      const tr = el("tr");
      const td = el("td", null, "No matching taxonomy entries found.");
      td.colSpan = currentTaxKind === "author" ? 4 : 3;
      td.style.textAlign = "center";
      td.style.color = "var(--color-text-muted)";
      td.style.padding = "1.5rem";
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      items.forEach((item) => {
        const tr = el("tr");
        const tdName = el("td", null, item.name);
        tdName.style.fontWeight = "600";
        tr.appendChild(tdName);

        if (currentTaxKind === "author") {
          tr.appendChild(el("td", null, item.role || "writer"));
        }

        tr.appendChild(el("td", null, String(item.count || 0)));

        const tdAct = el("td", "col-tight");
        const actWrap = el("div", "tax-quick-actions");

        const bAlias = el("button", "chip-btn", "Alias");
        bAlias.type = "button";
        bAlias.addEventListener("click", () => prefillQuickRule(currentTaxKind, item.name, "alias"));

        const bAddTo = el("button", "chip-btn", "+ Add");
        bAddTo.type = "button";
        bAddTo.title = "If matched, add value(s) to another field";
        bAddTo.addEventListener("click", () => prefillQuickRule(currentTaxKind, item.name, "add_to"));

        const bRemove = el("button", "chip-btn", "Remove");
        bRemove.type = "button";
        bRemove.addEventListener("click", () => prefillQuickRule(currentTaxKind, item.name, "remove"));

        const bMove = el("button", "chip-btn", "Move");
        bMove.type = "button";
        bMove.addEventListener("click", () => prefillQuickRule(currentTaxKind, item.name, "move_to"));

        const bAge = el("button", "chip-btn", "Rating");
        bAge.type = "button";
        bAge.title = "Create Age / Content Rating rule";
        bAge.addEventListener("click", () => prefillQuickRule(currentTaxKind, item.name, "set_age_rating"));

        actWrap.append(bAlias, bAddTo, bRemove, bMove, bAge);
        tdAct.appendChild(actWrap);
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
    }

    const total = data.total || 0;
    const start = total === 0 ? 0 : currentTaxPage * TAX_PAGE_SIZE + 1;
    const end = Math.min(total, (currentTaxPage + 1) * TAX_PAGE_SIZE);
    document.getElementById("tax-page-info").textContent = `Showing ${start}-${end} of ${total}`;
    document.getElementById("tax-prev-btn").disabled = currentTaxPage <= 0;
    document.getElementById("tax-next-btn").disabled = (currentTaxPage + 1) * TAX_PAGE_SIZE >= total;
  } catch (err) {
    showMetaBanner("Taxonomy load failed: " + err.message, "danger");
  }
}

function switchTab(tabName) {
  document.querySelectorAll(".tab-bar .tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  document.getElementById("tab-panel-rules").style.display = tabName === "rules" ? "block" : "none";
  document.getElementById("tab-panel-taxonomy").style.display = tabName === "taxonomy" ? "block" : "none";
  const dupPanel = document.getElementById("tab-panel-duplicates");
  if (dupPanel) dupPanel.style.display = tabName === "duplicates" ? "block" : "none";
  if (tabName === "taxonomy") {
    loadTaxonomy();
  } else if (tabName === "duplicates") {
    loadDuplicates();
  }
}

async function autoSortRules() {
  const stratEl = document.getElementById("rule-autosort-strategy");
  const strategy = stratEl ? stratEl.value : "cleanup_first";
  try {
    const res = await fetch("/admin/api/metadata/rules/auto-sort", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ strategy }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Auto-sort failed");
    currentRules = data.rules || currentRules;
    renderRulesTable();
    showMetaBanner(`Rules automatically sorted (${strategy.replace("_", " ")}).`, "success");
  } catch (err) {
    showMetaBanner("Auto-sort failed: " + err.message, "danger");
  }
}

async function exportRulesJson() {
  try {
    const res = await fetch("/admin/api/metadata/rules/export");
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Export failed");
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `grimmory-metadata-rules-${new Date().toISOString().slice(0, 10)}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showMetaBanner(`Exported ${(data.rules || []).length} metadata rule(s) to JSON.`, "success");
  } catch (err) {
    showMetaBanner("Export failed: " + err.message, "danger");
  }
}

async function importRulesJson(file) {
  if (!file) return;
  try {
    const text = await file.text();
    const parsed = JSON.parse(text);
    const rulesArr = Array.isArray(parsed) ? parsed : (Array.isArray(parsed.rules) ? parsed.rules : null);
    if (!rulesArr || !rulesArr.length) {
      throw new Error("JSON file does not contain a non-empty rules list");
    }
    const replaceMode = currentRules.length > 0 && confirm(
      `Import ${rulesArr.length} rule(s):\n\nClick OK to REPLACE existing ${currentRules.length} rule(s), or Cancel to APPEND them at the end.`
    );
    const res = await fetch("/admin/api/metadata/rules/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rules: rulesArr, mode: replaceMode ? "replace" : "append" }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Import failed");
    currentRules = data.rules || currentRules;
    renderRulesTable();
    await refreshSummary();
    showMetaBanner(`Imported ${data.imported_count} rule(s) (mode: ${data.mode}).`, "success");
  } catch (err) {
    showMetaBanner("Import failed: " + err.message, "danger");
  } finally {
    const fileInput = document.getElementById("import-rules-file");
    if (fileInput) fileInput.value = "";
  }
}

async function createAliasRulesForDuplicateGroup(kind, canonical, variants, cardEl, btnEl) {
  if (!variants || !variants.length) return;
  if (btnEl) btnEl.disabled = true;
  let createdCount = 0;
  let skippedCount = 0;
  try {
    for (const v of variants) {
      const vName = String(v.name || "").trim();
      if (!vName) continue;
      const alreadyExists = currentRules.some(
        (r) => r.source_field === kind
          && r.action === "alias"
          && String(r.match_pattern || "").trim().toLowerCase() === vName.toLowerCase()
          && String(r.target_value || "").trim().toLowerCase() === canonical.toLowerCase()
      );
      if (alreadyExists) {
        skippedCount += 1;
        continue;
      }
      const res = await fetch("/admin/api/metadata/rules", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: `Merge ${kind}: ${vName} → ${canonical}`,
          enabled: true,
          source_field: kind,
          match_type: vName.toLowerCase() === canonical.toLowerCase() ? "exact" : "case_insensitive",
          match_pattern: vName,
          action: "alias",
          target_value: canonical,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `Failed creating rule for ${vName}`);
      currentRules.push(data.rule);
      createdCount += 1;
    }
    renderRulesTable();
    await refreshSummary();
    if (btnEl) {
      btnEl.textContent = createdCount > 0 ? `Created (${createdCount})` : "Already Covered";
      btnEl.className = "btn btn-sm btn-ghost";
    }
    if (cardEl) cardEl.style.opacity = "0.72";
    showMetaBanner(
      createdCount > 0
        ? `Created ${createdCount} alias rule(s) merging into '${canonical}'. Run Apply Rules to update catalog.`
        : `All ${skippedCount} variant(s) for '${canonical}' already have matching alias rules.`,
      "success"
    );
  } catch (err) {
    if (btnEl) btnEl.disabled = false;
    showMetaBanner("Failed to create alias rules: " + err.message, "danger");
  }
}

async function loadDuplicates() {
  const libVal = document.getElementById("dup-library-filter").value;
  const params = new URLSearchParams({ kind: currentDupKind });
  if (libVal) params.set("library_id", libVal);
  const summaryEl = document.getElementById("dup-summary-text");
  const listEl = document.getElementById("dup-groups-list");
  if (!listEl) return;
  listEl.textContent = "Scanning taxonomy for duplicates...";

  try {
    const res = await fetch(`/admin/api/metadata/duplicates?${params.toString()}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to scan duplicates");
    const groups = data.groups || [];
    if (summaryEl) {
      summaryEl.textContent = groups.length
        ? `Found ${groups.length} potential duplicate group(s) across ${currentDupKind}s.`
        : `No near-duplicate ${currentDupKind}s detected.`;
    }
    listEl.textContent = "";

    if (!groups.length) {
      const empty = el("div", null, `No duplicate ${currentDupKind} groups found.`);
      empty.style.color = "var(--color-text-muted)";
      empty.style.textAlign = "center";
      empty.style.padding = "1.5rem";
      listEl.appendChild(empty);
      return;
    }

    groups.forEach((grp) => {
      const card = el("div", "dup-group-card");
      const topRow = el("div");
      topRow.style.display = "flex";
      topRow.style.justifyContent = "space-between";
      topRow.style.alignItems = "center";
      topRow.style.flexWrap = "wrap";
      topRow.style.gap = "0.5rem";
      topRow.style.marginBottom = "0.5rem";

      const titleWrap = el("div");
      titleWrap.style.display = "flex";
      titleWrap.style.alignItems = "center";
      titleWrap.style.flexWrap = "wrap";
      titleWrap.style.gap = "0.45rem";
      titleWrap.appendChild(el("span", "chip-pill chip-pill-success", `Canonical: ${grp.canonical} (${grp.canonical_count})`));
      titleWrap.appendChild(el("span", "chip-pill", grp.reason));
      topRow.appendChild(titleWrap);

      const mergeBtn = el("button", "btn btn-sm btn-primary", `Create Alias Rule${grp.variants.length > 1 ? "s" : ""}`);
      mergeBtn.type = "button";
      mergeBtn.addEventListener("click", () => createAliasRulesForDuplicateGroup(
        currentDupKind,
        grp.canonical,
        grp.variants,
        card,
        mergeBtn
      ));
      topRow.appendChild(mergeBtn);
      card.appendChild(topRow);

      const varRow = el("div");
      varRow.style.display = "flex";
      varRow.style.flexWrap = "wrap";
      varRow.style.gap = "0.4rem";
      grp.variants.forEach((v) => {
        const chip = el("button", "chip-btn", `${v.name} (${v.count}) → ${grp.canonical}`);
        chip.type = "button";
        chip.title = "Prefill single alias rule into editor";
        chip.addEventListener("click", () => {
          prefillQuickRule(currentDupKind, v.name, "alias");
          document.getElementById("rule-target-value").value = grp.canonical;
          if (v.name.toLowerCase() === grp.canonical.toLowerCase()) {
            document.getElementById("rule-match-type").value = "exact";
            updateActionFieldVisibility();
          }
        });
        varRow.appendChild(chip);
      });
      card.appendChild(varRow);
      listEl.appendChild(card);
    });
  } catch (err) {
    listEl.textContent = "";
    showMetaBanner("Duplicate scan failed: " + err.message, "danger");
  }
}

document.addEventListener("DOMContentLoaded", () => {
  renderRulesTable();
  updateActionFieldVisibility();
  updateConfigBadges(window.INITIAL_META_CONFIG || {});
  updateScheduleInfo(window.INITIAL_JOB_STATUS || {});
  if (window.INITIAL_JOB_STATUS && window.INITIAL_JOB_STATUS.is_running) {
    startJobPolling();
  }

  document.getElementById("rule-source-field").addEventListener("change", updateActionFieldVisibility);
  document.getElementById("rule-match-type").addEventListener("change", updateActionFieldVisibility);
  document.getElementById("rule-action").addEventListener("change", updateActionFieldVisibility);
  document.getElementById("btn-add-condition").addEventListener("click", () => addConditionRow());
  document.getElementById("rule-form").addEventListener("submit", saveRuleForm);
  document.getElementById("btn-reset-rule-form").addEventListener("click", resetRuleForm);
  document.getElementById("btn-new-rule").addEventListener("click", () => {
    resetRuleForm();
    document.getElementById("rule-match-pattern").focus();
  });
  document.getElementById("btn-quick-remove-author-tags").addEventListener("click", () => {
    switchTab("rules");
    resetRuleForm();
    document.getElementById("rule-name").value = "Remove author names from tags";
    document.getElementById("rule-source-field").value = "tag";
    document.getElementById("rule-match-type").value = "matches_book_authors";
    document.getElementById("rule-action").value = "remove";
    updateActionFieldVisibility();
    document.getElementById("btn-save-rule").focus();
  });

  document.querySelectorAll(".age-preset-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.getElementById("rule-age-rating").value = btn.dataset.age;
    });
  });

  document.getElementById("btn-preview-rules").addEventListener("click", runPreview);
  document.getElementById("btn-apply-local").addEventListener("click", () => applyRules(false));
  document.getElementById("btn-apply-writeback").addEventListener("click", () => applyRules(true));
  const saveNormBtn = document.getElementById("btn-save-normalization");
  if (saveNormBtn) saveNormBtn.addEventListener("click", saveNormalizationSettings);
  const clearIsbn10LocalBtn = document.getElementById("btn-clear-isbn10-local");
  if (clearIsbn10LocalBtn) clearIsbn10LocalBtn.addEventListener("click", () => clearIsbn10(false));
  const clearIsbn10GrimmoryBtn = document.getElementById("btn-clear-isbn10-grimmory");
  if (clearIsbn10GrimmoryBtn) clearIsbn10GrimmoryBtn.addEventListener("click", () => clearIsbn10(true));
  document.getElementById("btn-autosort-rules").addEventListener("click", autoSortRules);
  document.getElementById("btn-export-rules").addEventListener("click", exportRulesJson);
  const importBtn = document.getElementById("btn-import-rules");
  const importFile = document.getElementById("import-rules-file");
  if (importBtn && importFile) {
    importBtn.addEventListener("click", () => importFile.click());
    importFile.addEventListener("change", (e) => {
      if (e.target.files && e.target.files[0]) importRulesJson(e.target.files[0]);
    });
  }

  document.querySelectorAll("#dup-kind-pills .tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#dup-kind-pills .tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      currentDupKind = btn.dataset.kind;
      loadDuplicates();
    });
  });
  const dupLibFilter = document.getElementById("dup-library-filter");
  if (dupLibFilter) dupLibFilter.addEventListener("change", loadDuplicates);
  const rescanDupBtn = document.getElementById("btn-rescan-duplicates");
  if (rescanDupBtn) rescanDupBtn.addEventListener("click", loadDuplicates);

  document.querySelectorAll(".tab-bar .tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  document.querySelectorAll("#tax-kind-pills .tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#tax-kind-pills .tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      currentTaxKind = btn.dataset.kind;
      currentTaxPage = 0;
      loadTaxonomy();
    });
  });

  document.getElementById("tax-library-filter").addEventListener("change", () => {
    currentTaxPage = 0;
    loadTaxonomy();
  });
  document.getElementById("tax-sort").addEventListener("change", () => {
    currentTaxPage = 0;
    loadTaxonomy();
  });
  let searchTimer = null;
  document.getElementById("tax-search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      currentTaxPage = 0;
      loadTaxonomy();
    }, 220);
  });
  document.getElementById("tax-prev-btn").addEventListener("click", () => {
    if (currentTaxPage > 0) {
      currentTaxPage -= 1;
      loadTaxonomy();
    }
  });
  document.getElementById("tax-next-btn").addEventListener("click", () => {
    currentTaxPage += 1;
    loadTaxonomy();
  });
});
