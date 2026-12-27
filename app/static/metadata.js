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
let currentMainTab = "rules";
let currentTaxKind = "tag";
let currentTaxPage = 0;
let currentDupKind = "tag";
const TAX_PAGE_SIZE = 50;
const VALID_META_TABS = ["rules", "taxonomy", "duplicates", "inspector"];
const VALID_TAX_KINDS = ["tag", "genre", "mood", "publisher", "language", "author"];
const TAX_AUTOCOMPLETE_KINDS = new Set(VALID_TAX_KINDS);
const LIBRARY_NAMES = Object.fromEntries(
  (Array.isArray(window.INITIAL_LIBRARIES) ? window.INITIAL_LIBRARIES : []).map((l) => [String(l.id), l.name])
);
let dragSourceRuleId = null;
let jobPollTimer = null;
const selectedRuleIds = new Set();
const selectedTaxTerms = new Set();
let lastDiagDeadIds = [];
let currentInspectorBookId = null;
let editingRuleId = null;
let mergeModalRuleIds = null;
let ruleHitCounts = {};
const taxonomyCache = new Map();
let taxAcTimers = {};

function syncMetadataUrl({ push = false } = {}) {
  if (!window.UrlState) return;
  const payload = { tab: currentMainTab !== "rules" ? currentMainTab : null };
  if (currentMainTab === "rules") {
    const rq = (document.getElementById("rules-search-input")?.value || "").trim();
    const rsource = document.getElementById("rules-filter-source")?.value || "";
    const raction = document.getElementById("rules-filter-action")?.value || "";
    const rlib = document.getElementById("rules-filter-library")?.value || "";
    const rstatus = document.getElementById("rules-filter-status")?.value || "";
    payload.rq = rq || null;
    payload.rsource = rsource || null;
    payload.raction = raction || null;
    payload.rlib = rlib || null;
    payload.rstatus = rstatus || null;
  } else if (currentMainTab === "taxonomy") {
    const lib = document.getElementById("tax-library-filter")?.value || "";
    const sort = document.getElementById("tax-sort")?.value || "count_desc";
    const q = (document.getElementById("tax-search")?.value || "").trim();
    payload.kind = currentTaxKind !== "tag" ? currentTaxKind : null;
    payload.library = lib || null;
    payload.sort = sort !== "count_desc" ? sort : null;
    payload.q = q || null;
    payload.page = currentTaxPage > 0 ? currentTaxPage + 1 : null;
  } else if (currentMainTab === "duplicates") {
    const lib = document.getElementById("dup-library-filter")?.value || "";
    payload.kind = currentDupKind !== "tag" ? currentDupKind : null;
    payload.library = lib || null;
  } else if (currentMainTab === "inspector") {
    payload.book = currentInspectorBookId ? String(currentInspectorBookId) : null;
  }
  window.UrlState.write(payload, { replace: !push, keepOnly: [] });
}

function hydrateMetadataFromUrl() {
  const params = window.UrlState ? window.UrlState.read() : new URLSearchParams(window.location.search);
  const rawTab = params.get("tab") || "rules";
  const tab = VALID_META_TABS.includes(rawTab) ? rawTab : "rules";
  const rawKind = params.get("kind") || "tag";
  const kind = VALID_TAX_KINDS.includes(rawKind) ? rawKind : "tag";

  if (tab === "rules") {
    const rq = document.getElementById("rules-search-input");
    if (rq) rq.value = params.get("rq") || "";
    [
      ["rules-filter-source", "rsource"],
      ["rules-filter-action", "raction"],
      ["rules-filter-library", "rlib"],
      ["rules-filter-status", "rstatus"],
    ].forEach(([id, key]) => {
      const sel = document.getElementById(id);
      if (!sel) return;
      const v = params.get(key) || "";
      if (!v || !window.UrlState || !window.UrlState.setSelectIfValid(sel, v)) sel.value = "";
    });
    renderRulesTable();
  } else if (tab === "taxonomy") {
    currentTaxKind = kind;
    const taxLib = document.getElementById("tax-library-filter");
    if (taxLib) {
      const lv = params.get("library") || "";
      if (!lv || !window.UrlState || !window.UrlState.setSelectIfValid(taxLib, lv)) taxLib.value = "";
    }
    const taxSort = document.getElementById("tax-sort");
    if (taxSort) {
      const sv = params.get("sort") || "count_desc";
      if (!window.UrlState || !window.UrlState.setSelectIfValid(taxSort, sv)) taxSort.value = "count_desc";
    }
    const taxSearch = document.getElementById("tax-search");
    if (taxSearch) taxSearch.value = params.get("q") || "";
    const parsedPage = parseInt(params.get("page") || "1", 10);
    currentTaxPage = Math.max(0, (Number.isFinite(parsedPage) && parsedPage > 0 ? parsedPage : 1) - 1);
    document.querySelectorAll("#tax-kind-pills .tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.kind === currentTaxKind);
    });
  } else if (tab === "duplicates") {
    currentDupKind = kind;
    const dupLib = document.getElementById("dup-library-filter");
    if (dupLib) {
      const lv = params.get("library") || "";
      if (!lv || !window.UrlState || !window.UrlState.setSelectIfValid(dupLib, lv)) dupLib.value = "";
    }
    document.querySelectorAll("#dup-kind-pills .tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.kind === currentDupKind);
    });
  } else if (tab === "inspector") {
    const bid = parseInt(params.get("book") || "", 10);
    currentInspectorBookId = Number.isFinite(bid) && bid > 0 ? bid : null;
  }

  switchTab(tab, { syncUrl: false });
}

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
  if (typeof window.showToast === "function") {
    window.showToast(message, type);
  }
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

  const patInput = document.createElement("input");
  patInput.className = "form-control cond-match-pattern";
  patInput.type = "text";
  patInput.setAttribute("list", "meta-cond-datalist");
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
      patInput.setCustomValidity("");
    } else {
      patInput.style.display = "block";
      patInput.required = !isNotExists;
      patInput.placeholder = isNotExists ? "missing value or *" : "e.g. comedy";
      if (mt === "regex" && patInput.value.trim()) {
        try {
          new RegExp(patInput.value.trim());
          patInput.setCustomValidity("");
          patInput.style.borderColor = "";
        } catch (err) {
          patInput.setCustomValidity("Invalid regex: " + err.message);
          patInput.style.borderColor = "var(--color-danger)";
        }
      } else {
        patInput.setCustomValidity("");
        patInput.style.borderColor = "";
      }
    }
  };

  sfSel.addEventListener("change", () => {
    syncCondRowState();
    scheduleTaxonomyDatalist("meta-cond-datalist", sfSel.value, patInput.value);
  });
  mtSel.addEventListener("change", syncCondRowState);
  patInput.addEventListener("focus", () => scheduleTaxonomyDatalist("meta-cond-datalist", sfSel.value, patInput.value));
  patInput.addEventListener("input", () => {
    syncCondRowState();
    scheduleTaxonomyDatalist("meta-cond-datalist", sfSel.value, patInput.value);
  });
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

function openRuleModal() {
  const modal = document.getElementById("rule-editor-modal");
  if (modal) modal.style.display = "flex";
}

function closeRuleModal() {
  const modal = document.getElementById("rule-editor-modal");
  if (modal) modal.style.display = "none";
  if (editingRuleId !== null) {
    editingRuleId = null;
    renderRulesTable();
  }
}

function hideRuleTestResults() {
  const box = document.getElementById("rule-test-results");
  if (box) box.style.display = "none";
  const diffs = document.getElementById("rule-test-diffs");
  if (diffs) diffs.textContent = "";
}

function validateMainRegexStatus() {
  const statusEl = document.getElementById("rule-regex-status");
  const mt = document.getElementById("rule-match-type")?.value || "";
  const patInput = document.getElementById("rule-match-pattern");
  if (!statusEl || !patInput) return true;
  const val = patInput.value.trim();
  if (mt !== "regex" || !val) {
    statusEl.style.display = "none";
    statusEl.textContent = "";
    patInput.setCustomValidity("");
    return true;
  }
  try {
    new RegExp(val);
    statusEl.style.display = "block";
    statusEl.className = "regex-status-ok";
    statusEl.textContent = "Valid regular expression.";
    patInput.setCustomValidity("");
    return true;
  } catch (err) {
    statusEl.style.display = "block";
    statusEl.className = "regex-status-err";
    statusEl.textContent = `Invalid regex: ${err.message}`;
    patInput.setCustomValidity(`Invalid regex: ${err.message}`);
    return false;
  }
}

function escapeRegexLiteral(text) {
  return String(text).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function unescapeRegexLiteral(text) {
  return String(text).replace(/\\([.*+?^${}()|[\]\\])/g, "$1");
}

function splitTopLevelRegexAlt(inner) {
  const parts = [];
  let buf = "";
  let depth = 0;
  let inClass = false;
  for (let i = 0; i < inner.length; i += 1) {
    const ch = inner[i];
    if (ch === "\\" && i + 1 < inner.length) {
      buf += ch + inner[i + 1];
      i += 1;
      continue;
    }
    if (inClass) {
      buf += ch;
      if (ch === "]") inClass = false;
      continue;
    }
    if (ch === "[") { inClass = true; buf += ch; }
    else if (ch === "(") { depth += 1; buf += ch; }
    else if (ch === ")") { if (depth > 0) depth -= 1; buf += ch; }
    else if (ch === "|" && depth === 0) { parts.push(buf); buf = ""; }
    else buf += ch;
  }
  parts.push(buf);
  return parts;
}

function unwrapOuterNonCapturing(inner) {
  if (!inner.startsWith("(?:") || !inner.endsWith(")")) return null;
  let depth = 0;
  let inClass = false;
  for (let i = 0; i < inner.length; i += 1) {
    const ch = inner[i];
    if (ch === "\\") { i += 1; continue; }
    if (inClass) {
      if (ch === "]") inClass = false;
      continue;
    }
    if (ch === "[") inClass = true;
    else if (ch === "(") depth += 1;
    else if (ch === ")") {
      depth -= 1;
      if (depth === 0) return i === inner.length - 1 ? inner.slice(3, -1) : null;
    }
  }
  return null;
}

function parseRegexChipsPattern(pattern) {
  const p = String(pattern || "").trim();
  if (!p) return null;
  let family = null;
  let unwrapped = null;
  if (p.startsWith("^.*") && p.endsWith(".*$")) {
    unwrapped = unwrapOuterNonCapturing(p.slice(3, -3));
    family = "contains_full";
  } else if (p.startsWith("^\\s*") && p.endsWith("\\s*$")) {
    unwrapped = unwrapOuterNonCapturing(p.slice(4, -4));
    family = "desc_ci_line";
  } else if (p.startsWith("^") && p.endsWith("$")) {
    unwrapped = unwrapOuterNonCapturing(p.slice(1, -1));
    family = "ci_exact";
  } else {
    unwrapped = unwrapOuterNonCapturing(p);
    family = "contains_sub";
  }
  if (unwrapped === null) return null;
  const terms = splitTopLevelRegexAlt(unwrapped).filter(Boolean);
  if (!terms.length) return null;
  return { family, terms };
}

function buildPatternFromChips(family, terms) {
  const joined = terms.join("|");
  if (family === "contains_full") return `^.*(?:${joined}).*$`;
  if (family === "desc_ci_line") return `^\\s*(?:${joined})\\s*$`;
  if (family === "ci_exact") return `^(?:${joined})$`;
  return `(?:${joined})`;
}

function renderRegexChipsEditor() {
  const box = document.getElementById("regex-chips-editor");
  const listEl = document.getElementById("regex-chips-list");
  const splitBtn = document.getElementById("btn-split-rule");
  const mt = document.getElementById("rule-match-type")?.value || "";
  const pat = document.getElementById("rule-match-pattern")?.value || "";
  if (!box || !listEl) return;

  if (mt !== "regex") {
    box.style.display = "none";
    return;
  }
  const parsed = parseRegexChipsPattern(pat);
  if (!parsed) {
    box.style.display = "none";
    return;
  }
  box.style.display = "block";
  if (splitBtn) {
    splitBtn.style.display = (editingRuleId !== null && parsed.terms.length >= 2) ? "inline-flex" : "none";
  }
  listEl.textContent = "";
  parsed.terms.forEach((rawTerm, idx) => {
    const chip = el("span", "regex-chip");
    const display = unescapeRegexLiteral(rawTerm);
    chip.appendChild(el("span", null, display));
    const rm = el("button", "regex-chip-remove", "×");
    rm.type = "button";
    rm.title = `Remove '${display}'`;
    rm.setAttribute("aria-label", `Remove ${display}`);
    rm.addEventListener("click", () => {
      const nextTerms = parsed.terms.filter((_, i) => i !== idx);
      const patInput = document.getElementById("rule-match-pattern");
      if (patInput) {
        if (nextTerms.length === 1) {
          const singleUnesc = unescapeRegexLiteral(nextTerms[0]);
          const isLit = escapeRegexLiteral(singleUnesc) === nextTerms[0];
          if (isLit) {
            document.getElementById("rule-match-type").value =
              (parsed.family === "ci_exact" || parsed.family === "desc_ci_line") ? "case_insensitive" : "contains";
            patInput.value = singleUnesc;
          } else {
            patInput.value = buildPatternFromChips(parsed.family, nextTerms);
          }
        } else {
          patInput.value = nextTerms.length ? buildPatternFromChips(parsed.family, nextTerms) : "";
        }
      }
      updateActionFieldVisibility();
      validateMainRegexStatus();
      renderRegexChipsEditor();
    });
    chip.appendChild(rm);
    listEl.appendChild(chip);
  });
}

function addRegexChipTerms() {
  const input = document.getElementById("regex-chip-add-input");
  const patInput = document.getElementById("rule-match-pattern");
  if (!input || !patInput) return;
  const parsed = parseRegexChipsPattern(patInput.value);
  if (!parsed) return;
  const existingLower = new Set(parsed.terms.map((t) => unescapeRegexLiteral(t).toLowerCase()));
  let added = 0;
  (input.value || "").split(/[\n,]+/).forEach((raw) => {
    const t = raw.trim();
    if (!t || existingLower.has(t.toLowerCase())) return;
    existingLower.add(t.toLowerCase());
    parsed.terms.push(escapeRegexLiteral(t));
    added += 1;
  });
  input.value = "";
  if (added > 0) {
    patInput.value = buildPatternFromChips(parsed.family, parsed.terms);
    validateMainRegexStatus();
    renderRegexChipsEditor();
  }
}

async function splitCurrentRule() {
  if (!editingRuleId) return;
  if (!confirm(`Split rule #${editingRuleId} back into separate individual rules?`)) return;
  try {
    const res = await fetch(`/admin/api/metadata/rules/${editingRuleId}/split`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Split failed");
    currentRules = data.rules || currentRules;
    resetRuleForm();
    closeRuleModal();
    renderRulesTable();
    await refreshSummary();
    await refreshMergeBadge();
    showMetaBanner(`Split into ${data.split_count} separate rules.`, "success");
  } catch (err) {
    showMetaBanner("Split failed: " + err.message, "danger");
  }
}

function buildMultiTermRegex(exact) {
  const raw = document.getElementById("multi-term-input")?.value || "";
  const seen = new Set();
  const terms = [];
  raw.split(/[\n,]+/).forEach((part) => {
    const t = part.trim();
    const key = t.toLowerCase();
    if (t && !seen.has(key)) {
      seen.add(key);
      terms.push(escapeRegexLiteral(t));
    }
  });
  if (!terms.length) {
    showMetaBanner("Enter at least one term in the multi-term regex builder.", "info");
    return;
  }
  const mtSel = document.getElementById("rule-match-type");
  const patInput = document.getElementById("rule-match-pattern");
  if (mtSel) mtSel.value = "regex";
  if (patInput) patInput.value = exact ? `^(?:${terms.join("|")})$` : `(?:${terms.join("|")})`;
  const builderBox = document.getElementById("multi-term-builder-box");
  if (builderBox) builderBox.style.display = "none";
  updateActionFieldVisibility();
  validateMainRegexStatus();
  renderRegexChipsEditor();
  patInput?.focus();
}

function scheduleTaxonomyDatalist(datalistId, kind, query) {
  if (!TAX_AUTOCOMPLETE_KINDS.has(kind)) {
    const dl = document.getElementById(datalistId);
    if (dl) dl.textContent = "";
    return;
  }
  clearTimeout(taxAcTimers[datalistId]);
  taxAcTimers[datalistId] = setTimeout(async () => {
    const q = (query || "").trim();
    const cacheKey = `${kind}::${q.toLowerCase()}`;
    let items = taxonomyCache.get(cacheKey);
    if (!items) {
      try {
        const params = new URLSearchParams({ kind, sort: "count_desc", page: "0", size: "30" });
        if (q) params.set("search", q);
        const res = await fetch(`/admin/api/metadata/taxonomy?${params.toString()}`);
        if (!res.ok) return;
        const data = await res.json();
        items = (data.items || []).map((it) => it.name).filter(Boolean);
        taxonomyCache.set(cacheKey, items);
        if (taxonomyCache.size > 120) {
          taxonomyCache.delete(taxonomyCache.keys().next().value);
        }
      } catch (_) {
        return;
      }
    }
    const dl = document.getElementById(datalistId);
    if (!dl) return;
    dl.textContent = "";
    items.forEach((name) => {
      const opt = document.createElement("option");
      opt.value = name;
      dl.appendChild(opt);
    });
  }, 180);
}

function resetRuleForm() {
  editingRuleId = null;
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
  const autoMergeGroup = document.getElementById("group-rule-auto-merge");
  if (autoMergeGroup) autoMergeGroup.style.display = "block";
  const autoMergeChk = document.getElementById("rule-auto-merge");
  if (autoMergeChk) autoMergeChk.checked = true;
  document.getElementById("rule-form-title").textContent = "Create Metadata Rule";
  const builderBox = document.getElementById("multi-term-builder-box");
  if (builderBox) builderBox.style.display = "none";
  hideRuleTestResults();
  clearConditionRows();
  updateActionFieldVisibility();
  validateMainRegexStatus();
  renderRegexChipsEditor();
}

function loadRuleIntoForm(rule) {
  editingRuleId = rule.id;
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
  const autoMergeGroup = document.getElementById("group-rule-auto-merge");
  if (autoMergeGroup) autoMergeGroup.style.display = "none";
  document.getElementById("rule-form-title").textContent = `Edit Rule #${rule.id}`;
  const builderBox = document.getElementById("multi-term-builder-box");
  if (builderBox) builderBox.style.display = "none";
  hideRuleTestResults();
  clearConditionRows();
  if (Array.isArray(rule.conditions)) {
    rule.conditions.forEach((c) => addConditionRow(c));
  }
  updateActionFieldVisibility();
  validateMainRegexStatus();
  renderRegexChipsEditor();
  renderRulesTable();
  openRuleModal();
}

function cloneRuleIntoForm(rule) {
  loadRuleIntoForm(rule);
  editingRuleId = null;
  document.getElementById("rule-id").value = "";
  const curName = document.getElementById("rule-name").value.trim();
  if (curName) {
    document.getElementById("rule-name").value = `${curName} (copy)`;
  }
  document.getElementById("rule-form-title").textContent = "Clone Metadata Rule";
  const autoMergeGroup = document.getElementById("group-rule-auto-merge");
  if (autoMergeGroup) autoMergeGroup.style.display = "block";
  const autoMergeChk = document.getElementById("rule-auto-merge");
  if (autoMergeChk) autoMergeChk.checked = true;
  renderRulesTable();
  const pat = document.getElementById("rule-match-pattern");
  if (pat && pat.style.display !== "none") {
    pat.focus();
  }
}

function applyRuleTemplate(key) {
  if (!key) return;
  resetRuleForm();
  if (key === "nsfw_rating") {
    document.getElementById("rule-name").value = "Mark 18+ from NSFW tag";
    document.getElementById("rule-source-field").value = "tag";
    document.getElementById("rule-match-type").value = "regex";
    document.getElementById("rule-match-pattern").value = "^(?:nsfw|18\\+|adult)$";
    document.getElementById("rule-action").value = "set_age_rating";
    document.getElementById("rule-age-rating").value = "18";
    document.getElementById("rule-content-rating").value = "ADULT";
  } else if (key === "move_tag_genre") {
    document.getElementById("rule-name").value = "Move tag to genre";
    document.getElementById("rule-source-field").value = "tag";
    document.getElementById("rule-match-type").value = "case_insensitive";
    document.getElementById("rule-action").value = "move_to";
    document.getElementById("rule-target-field").value = "genre";
  } else if (key === "strip_desc_line") {
    document.getElementById("rule-name").value = "Strip credit line from description";
    document.getElementById("rule-source-field").value = "description";
    document.getElementById("rule-match-type").value = "contains";
    document.getElementById("rule-match-pattern").value = "Source:";
    document.getElementById("rule-action").value = "remove";
  } else if (key === "fill_missing_lang") {
    document.getElementById("rule-name").value = "Fill missing language";
    document.getElementById("rule-source-field").value = "language";
    document.getElementById("rule-match-type").value = "not_exists";
    document.getElementById("rule-match-pattern").value = "*";
    document.getElementById("rule-action").value = "add_to";
    document.getElementById("rule-target-field").value = "language";
    document.getElementById("rule-target-value").value = "en";
  } else if (key === "multi_regex_alias") {
    document.getElementById("rule-name").value = "Alias multiple variants";
    document.getElementById("rule-source-field").value = "tag";
    document.getElementById("rule-match-type").value = "regex";
    document.getElementById("rule-action").value = "alias";
    const builderBox = document.getElementById("multi-term-builder-box");
    if (builderBox) builderBox.style.display = "block";
  }
  updateActionFieldVisibility();
  validateMainRegexStatus();
  openRuleModal();
}

function prefillQuickRule(kind, value, action) {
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
  openRuleModal();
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

function hasActiveRuleFilters() {
  return Boolean(
    (document.getElementById("rules-search-input")?.value || "").trim() ||
    (document.getElementById("rules-filter-source")?.value || "") ||
    (document.getElementById("rules-filter-action")?.value || "") ||
    (document.getElementById("rules-filter-library")?.value || "") ||
    (document.getElementById("rules-filter-status")?.value || "")
  );
}

function getFilteredRules() {
  const q = (document.getElementById("rules-search-input")?.value || "").trim().toLowerCase();
  const src = document.getElementById("rules-filter-source")?.value || "";
  const act = document.getElementById("rules-filter-action")?.value || "";
  const lib = document.getElementById("rules-filter-library")?.value || "";
  const st = document.getElementById("rules-filter-status")?.value || "";

  return currentRules
    .map((rule, originalIndex) => ({ rule, originalIndex }))
    .filter(({ rule }) => {
      if (src && rule.source_field !== src) return false;
      if (act && rule.action !== act) return false;
      if (lib === "__global__" && rule.library_id !== null && rule.library_id !== undefined) return false;
      if (lib && lib !== "__global__" && String(rule.library_id) !== lib) return false;
      if (st === "enabled" && !rule.enabled) return false;
      if (st === "disabled" && rule.enabled) return false;
      if (q) {
        const hay = [
          rule.name || "",
          rule.source_field || "",
          rule.match_pattern || "",
          rule.target_field || "",
          rule.target_value || "",
          rule.action || "",
          `#${rule.id}`,
        ].join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
}

function updateBulkRulesBar(visibleEntries) {
  const bar = document.getElementById("rules-bulk-bar");
  const countEl = document.getElementById("rules-bulk-count");
  const selectAll = document.getElementById("rules-select-all");
  const validIds = new Set(currentRules.map((r) => r.id));
  Array.from(selectedRuleIds).forEach((id) => {
    if (!validIds.has(id)) selectedRuleIds.delete(id);
  });
  const count = selectedRuleIds.size;
  if (bar) bar.style.display = count > 0 ? "flex" : "none";
  if (countEl) countEl.textContent = `${count} selected`;
  if (selectAll) {
    const visibleIds = (visibleEntries || []).map((e) => e.rule.id);
    const allChecked = visibleIds.length > 0 && visibleIds.every((id) => selectedRuleIds.has(id));
    selectAll.checked = allChecked;
    selectAll.indeterminate = !allChecked && visibleIds.some((id) => selectedRuleIds.has(id));
  }
}

function renderRulesTable() {
  const tbody = document.getElementById("rules-tbody");
  if (!tbody) return;
  tbody.textContent = "";

  const filtered = getFilteredRules();
  const isFiltered = hasActiveRuleFilters();
  const countBadge = document.getElementById("rules-visible-count");
  if (countBadge) {
    countBadge.textContent = isFiltered
      ? `${filtered.length} / ${currentRules.length} rules`
      : `${currentRules.length} rule${currentRules.length === 1 ? "" : "s"}`;
  }
  updateBulkRulesBar(filtered);

  if (!currentRules.length) {
    const tr = el("tr");
    const td = el("td", null, "No metadata rules configured yet. Click + New Rule, pick a Template, or quick-add from Taxonomy Browser.");
    td.colSpan = 7;
    td.style.color = "var(--color-text-muted)";
    td.style.textAlign = "center";
    td.style.padding = "1.5rem";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  if (!filtered.length) {
    const tr = el("tr");
    const td = el("td", null, "No rules match the current search or filters.");
    td.colSpan = 7;
    td.style.color = "var(--color-text-muted)";
    td.style.textAlign = "center";
    td.style.padding = "1.5rem";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  filtered.forEach(({ rule, originalIndex }) => {
    const rowClasses = ["rule-row"];
    if (!rule.enabled) rowClasses.push("rule-row-disabled");
    if (editingRuleId !== null && String(editingRuleId) === String(rule.id)) rowClasses.push("rule-row-editing");
    const tr = el("tr", rowClasses.join(" "));
    tr.draggable = !isFiltered;
    tr.dataset.ruleId = String(rule.id);

    if (!isFiltered) {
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
        await moveRuleTo(fromIdx, toIdx);
      });
    }

    // Bulk checkbox
    const tdSel = el("td", "col-tight col-center");
    const selChk = document.createElement("input");
    selChk.type = "checkbox";
    selChk.className = "rule-select-cb";
    selChk.checked = selectedRuleIds.has(rule.id);
    selChk.setAttribute("aria-label", `Select rule #${rule.id}`);
    selChk.addEventListener("change", () => {
      if (selChk.checked) selectedRuleIds.add(rule.id);
      else selectedRuleIds.delete(rule.id);
      updateBulkRulesBar(filtered);
    });
    tdSel.appendChild(selChk);

    // Order column with click-to-jump input
    const tdOrder = el("td", "col-tight");
    const orderWrap = el("div");
    orderWrap.style.display = "flex";
    orderWrap.style.alignItems = "center";
    orderWrap.style.gap = "0.2rem";
    const handle = el("span", "drag-handle", "⋮⋮");
    handle.title = isFiltered ? "Clear filters to drag-reorder" : "Drag to reorder";
    if (isFiltered) handle.style.opacity = "0.35";
    const posBtn = el("button", "rule-order-btn", `#${originalIndex + 1}`);
    posBtn.type = "button";
    posBtn.title = "Click to jump to a position";
    posBtn.addEventListener("click", () => {
      const inp = document.createElement("input");
      inp.type = "number";
      inp.min = "1";
      inp.max = String(currentRules.length);
      inp.value = String(originalIndex + 1);
      inp.className = "form-control form-control-sm rule-order-input";
      let done = false;
      const commit = async (apply) => {
        if (done) return;
        done = true;
        if (apply) {
          const targetPos = parseInt(inp.value, 10);
          if (Number.isFinite(targetPos)) {
            const clamped = Math.max(0, Math.min(currentRules.length - 1, targetPos - 1));
            if (clamped !== originalIndex) {
              await moveRuleTo(originalIndex, clamped);
              return;
            }
          }
        }
        renderRulesTable();
      };
      inp.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") { ev.preventDefault(); commit(true); }
        else if (ev.key === "Escape") { ev.preventDefault(); commit(false); }
      });
      inp.addEventListener("blur", () => commit(true));
      posBtn.replaceWith(inp);
      inp.focus();
      inp.select();
    });
    orderWrap.append(handle, posBtn);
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
      const libName = LIBRARY_NAMES[String(rule.library_id)] || `Lib #${rule.library_id}`;
      metaBadges.appendChild(el("span", "chip-pill", libName));
    }
    if (rule.stop_on_match) {
      metaBadges.appendChild(el("span", "chip-pill chip-pill-primary", "Stop on match"));
    }
    const hitCount = ruleHitCounts[String(rule.id)];
    if (hitCount !== undefined) {
      metaBadges.appendChild(el("span", "chip-pill rule-hit-badge", `${hitCount} match${hitCount === 1 ? "" : "es"}`));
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
      if (rule.match_type === "regex") {
        const cpBtn = el("button", "chip-btn", "Copy");
        cpBtn.type = "button";
        cpBtn.style.marginLeft = "0.3rem";
        cpBtn.title = "Copy regex pattern";
        cpBtn.addEventListener("click", () => {
          if (window.copyToClipboard) window.copyToClipboard(rule.match_pattern, "Regex pattern copied");
        });
        patCode.appendChild(cpBtn);
      }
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

    const btnTop = el("button", "btn btn-sm btn-ghost btn-icon-sm", "⤒");
    btnTop.type = "button";
    btnTop.disabled = originalIndex === 0;
    btnTop.title = "Move to top";
    btnTop.setAttribute("aria-label", "Move rule to top");
    btnTop.addEventListener("click", () => moveRuleTo(originalIndex, 0));

    const btnUp = el("button", "btn btn-sm btn-ghost btn-icon-sm", "↑");
    btnUp.type = "button";
    btnUp.disabled = originalIndex === 0;
    btnUp.title = "Move up";
    btnUp.setAttribute("aria-label", "Move rule up");
    btnUp.addEventListener("click", () => moveRuleTo(originalIndex, originalIndex - 1));

    const btnDown = el("button", "btn btn-sm btn-ghost btn-icon-sm", "↓");
    btnDown.type = "button";
    btnDown.disabled = originalIndex === currentRules.length - 1;
    btnDown.title = "Move down";
    btnDown.setAttribute("aria-label", "Move rule down");
    btnDown.addEventListener("click", () => moveRuleTo(originalIndex, originalIndex + 1));

    const btnBottom = el("button", "btn btn-sm btn-ghost btn-icon-sm", "⤓");
    btnBottom.type = "button";
    btnBottom.disabled = originalIndex === currentRules.length - 1;
    btnBottom.title = "Move to bottom";
    btnBottom.setAttribute("aria-label", "Move rule to bottom");
    btnBottom.addEventListener("click", () => moveRuleTo(originalIndex, currentRules.length - 1));

    const btnEdit = el("button", "btn btn-sm btn-secondary", "Edit");
    btnEdit.type = "button";
    btnEdit.addEventListener("click", () => loadRuleIntoForm(rule));

    const btnClone = el("button", "btn btn-sm btn-ghost", "Clone");
    btnClone.type = "button";
    btnClone.title = "Clone rule into editor";
    btnClone.addEventListener("click", () => cloneRuleIntoForm(rule));

    const btnRun = el("button", "btn btn-sm btn-ghost", "Run");
    btnRun.type = "button";
    btnRun.title = "Apply this rule only (proxy-side)";
    btnRun.disabled = !rule.enabled;
    btnRun.addEventListener("click", () => applyRules(false, { ruleId: rule.id }));

    const btnDel = el("button", "btn btn-sm btn-danger-ghost", "Del");
    btnDel.type = "button";
    btnDel.addEventListener("click", () => deleteRule(rule.id));

    ctrlWrap.append(btnTop, btnUp, btnDown, btnBottom, btnRun, btnEdit, btnClone, btnDel);
    tdCtrl.appendChild(ctrlWrap);

    tr.append(tdSel, tdOrder, tdName, tdMatch, tdAction, tdEnabled, tdCtrl);
    tbody.appendChild(tr);
  });
}

async function moveRuleTo(fromIdx, toIdx) {
  if (fromIdx < 0 || fromIdx >= currentRules.length) return;
  const clamped = Math.max(0, Math.min(currentRules.length - 1, toIdx));
  if (clamped === fromIdx) return;
  const [moved] = currentRules.splice(fromIdx, 1);
  currentRules.splice(clamped, 0, moved);
  await persistRuleOrder();
}

async function runBulkRuleAction(action, libraryId = null) {
  const ids = Array.from(selectedRuleIds);
  if (!ids.length) return;
  if (action === "delete" && !confirm(`Delete ${ids.length} selected metadata rule(s)?`)) return;
  try {
    const res = await fetch("/admin/api/metadata/rules/bulk", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, rule_ids: ids, library_id: libraryId }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Bulk action failed");
    currentRules = data.rules || currentRules;
    selectedRuleIds.clear();
    renderRulesTable();
    await refreshSummary();
    await refreshMergeBadge();
    showMetaBanner(`Bulk ${action.replace("_", " ")} applied to ${data.affected ?? ids.length} rule(s).`, "success");
  } catch (err) {
    showMetaBanner("Bulk action failed: " + err.message, "danger");
  }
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
    await refreshMergeBadge();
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
    await refreshMergeBadge();
    showMetaBanner(`Deleted rule #${ruleId}. Re-apply locally to revert local catalog if needed.`, "success");
  } catch (err) {
    showMetaBanner("Delete failed: " + err.message, "danger");
  }
}

function buildRulePayloadFromForm() {
  const action = document.getElementById("rule-action").value;
  const ageRaw = document.getElementById("rule-age-rating").value.trim();
  const contentRaw = document.getElementById("rule-content-rating").value.trim();
  const libRaw = document.getElementById("rule-library-id").value.trim();
  const matchTypeVal = document.getElementById("rule-match-type").value;
  const rawPattern = document.getElementById("rule-match-pattern").value.trim();
  const needsTargetField = action === "copy_to" || action === "move_to" || action === "add_to" || action === "remove_from";
  return {
    name: document.getElementById("rule-name").value.trim(),
    enabled: true,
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
}

async function saveRuleForm(e) {
  e.preventDefault();
  if (!validateMainRegexStatus()) return;
  const ruleId = document.getElementById("rule-id").value.trim();
  const payload = buildRulePayloadFromForm();
  payload.enabled = document.getElementById("rule-enabled").checked;
  if (!ruleId) {
    payload.auto_merge = Boolean(document.getElementById("rule-auto-merge")?.checked);
  }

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
    } else if (data.merged) {
      const idx = currentRules.findIndex((r) => String(r.id) === String(data.rule.id));
      if (idx !== -1) currentRules[idx] = data.rule;
      else currentRules.push(data.rule);
      if (data.merge_kind === "duplicate") {
        showMetaBanner(`Identical rule already exists (#${data.rule.id}): ${data.reason || "no duplicate created"}.`, "info");
      } else {
        showMetaBanner(`Auto-merged into existing rule #${data.rule.id} (${data.rule.match_pattern}).`, "success");
      }
    } else {
      currentRules.push(data.rule);
      showMetaBanner(`Created rule #${data.rule.id}.`, "success");
    }
    resetRuleForm();
    closeRuleModal();
    renderRulesTable();
    await refreshSummary();
    await refreshMergeBadge();
  } catch (err) {
    showMetaBanner("Validation error: " + err.message, "danger");
  }
}

async function testDraftRule() {
  if (!validateMainRegexStatus()) return;
  const btn = document.getElementById("btn-test-single-rule");
  const box = document.getElementById("rule-test-results");
  const summaryEl = document.getElementById("rule-test-summary");
  const diffsEl = document.getElementById("rule-test-diffs");
  if (!box || !summaryEl || !diffsEl) return;

  const payload = buildRulePayloadFromForm();
  payload.enabled = true;
  if (btn) { btn.disabled = true; btn.textContent = "Testing..."; }
  box.style.display = "block";
  summaryEl.textContent = "Running draft rule against catalog...";
  diffsEl.textContent = "";

  try {
    const res = await fetch("/admin/api/metadata/rules/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        rules: [payload],
        limit: 12,
        include_normalization: false,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Test failed");
    const affected = Number(data.affected_books || 0);
    const total = Number(data.total_books || 0);
    summaryEl.textContent = affected > 0
      ? `Matched ${affected.toLocaleString()} of ${total.toLocaleString()} books (showing up to ${(data.sample_diffs || []).length}):`
      : `0 of ${total.toLocaleString()} books matched this draft rule.`;
    (data.sample_diffs || []).forEach((diff) => {
      diffsEl.appendChild(renderDiffCard(diff));
    });
  } catch (err) {
    summaryEl.textContent = `Test failed: ${err.message}`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Test This Rule"; }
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

function renderDiffCard(diff) {
  const card = el("div", "live-job-status");
  card.style.marginTop = "0";
  const header = el("div");
  header.style.display = "flex";
  header.style.justifyContent = "space-between";
  header.style.gap = "0.5rem";
  header.style.flexWrap = "wrap";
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
  return card;
}

function populatePreviewRuleSelect(changesByRule) {
  const sel = document.getElementById("preview-filter-rule");
  if (!sel) return;
  const prevVal = sel.value;
  sel.textContent = "";
  const allOpt = document.createElement("option");
  allOpt.value = "";
  allOpt.textContent = "All Enabled Rules";
  sel.appendChild(allOpt);
  const normOpt = document.createElement("option");
  normOpt.value = "0";
  normOpt.textContent = "Normalization Only";
  sel.appendChild(normOpt);
  currentRules.forEach((rule) => {
    const hits = changesByRule && changesByRule[String(rule.id)] ? Number(changesByRule[String(rule.id)]) : 0;
    if (!rule.enabled && hits === 0) return;
    const opt = document.createElement("option");
    opt.value = String(rule.id);
    const label = rule.name || `${rule.source_field}: ${rule.match_pattern}`;
    opt.textContent = `#${rule.id} ${label} (${hits})`;
    sel.appendChild(opt);
  });
  if (Array.from(sel.options).some((o) => o.value === prevVal)) {
    sel.value = prevVal;
  }
}

function closePreviewModal() {
  const modal = document.getElementById("preview-modal");
  if (modal) modal.style.display = "none";
}

async function runPreview(opts = null) {
  const modal = document.getElementById("preview-modal");
  const listEl = document.getElementById("preview-diffs-list");
  const summaryEl = document.getElementById("preview-summary-text");
  const ruleSel = document.getElementById("preview-filter-rule");
  const searchEl = document.getElementById("preview-filter-search");

  const useRuleVal = opts && opts.ruleId !== undefined ? opts.ruleId : (ruleSel ? ruleSel.value : "");
  const ruleIdFilter = useRuleVal !== "" && useRuleVal !== null ? Number(useRuleVal) : null;
  const searchVal = opts && opts.search !== undefined ? opts.search : (searchEl ? searchEl.value.trim() : "");

  if (modal) modal.style.display = "flex";
  if (listEl) listEl.textContent = "Computing dry-run preview...";

  try {
    const res = await fetch("/admin/api/metadata/rules/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        limit: 50,
        rule_id: Number.isFinite(ruleIdFilter) ? ruleIdFilter : null,
        search: searchVal || null,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Preview failed");

    ruleHitCounts = data.changes_by_rule || {};
    populatePreviewRuleSelect(ruleHitCounts);
    renderRulesTable();

    const filteredNote = (ruleIdFilter !== null || searchVal)
      ? ` | Filtered matches: ${data.filtered_affected_books ?? (data.sample_diffs || []).length}`
      : "";
    if (summaryEl) {
      summaryEl.textContent =
        `Books scanned: ${data.total_books} | Affected: ${data.affected_books} | Grimmory writeback eligible: ${data.writeback_eligible_books}${filteredNote}`;
    }
    if (listEl) {
      listEl.textContent = "";
      if (!data.sample_diffs || !data.sample_diffs.length) {
        listEl.appendChild(el("div", null, "No books match the current preview filter."));
        return;
      }
      data.sample_diffs.forEach((diff) => {
        listEl.appendChild(renderDiffCard(diff));
      });
    }
  } catch (err) {
    if (listEl) listEl.textContent = "";
    showMetaBanner("Preview failed: " + err.message, "danger");
  }
}

async function applyRules(writeback, opts = null) {
  const ruleId = opts && opts.ruleId ? Number(opts.ruleId) : null;
  const libSel = document.getElementById("meta-apply-library");
  const libVal = libSel && libSel.value ? Number(libSel.value) : null;
  if (writeback) {
    const scopeTxt = libVal && libSel ? ` for library '${libSel.options[libSel.selectedIndex].text}'` : "";
    const ok = confirm(
      `This will apply active rules${scopeTxt} and WRITE modified authors, tags, genres (categories), moods, publishers, descriptions, and age & content ratings back to your upstream Grimmory server. Continue?`
    );
    if (!ok) return;
  }

  const body = { writeback, confirm_writeback: writeback };
  if (Number.isFinite(libVal) && libVal > 0) body.library_id = libVal;
  if (Number.isFinite(ruleId) && ruleId > 0) body.rule_id = ruleId;

  try {
    const res = await fetch("/admin/api/metadata/rules/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to start apply job");

    if (data.status === "already_running") {
      showMetaBanner("A metadata rule job is already running.", "info");
    } else if (ruleId) {
      showMetaBanner(`Started scoped rule application for rule #${ruleId}.`, "success");
    } else if (libVal) {
      showMetaBanner(
        writeback
          ? `Started rule application with Grimmory writeback for library #${libVal}.`
          : `Started proxy-only rule application for library #${libVal}.`,
        "success"
      );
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

function updateTaxBulkBar(visibleItems) {
  const bar = document.getElementById("tax-bulk-bar");
  const countEl = document.getElementById("tax-bulk-count");
  const selectAll = document.getElementById("tax-select-all");
  const count = selectedTaxTerms.size;
  if (bar) bar.style.display = count > 0 ? "flex" : "none";
  if (countEl) countEl.textContent = `${count} selected`;
  if (selectAll) {
    const visNames = (visibleItems || []).map((i) => i.name).filter(Boolean);
    const allChecked = visNames.length > 0 && visNames.every((n) => selectedTaxTerms.has(n));
    selectAll.checked = allChecked;
    selectAll.indeterminate = !allChecked && visNames.some((n) => selectedTaxTerms.has(n));
  }
}

function openTaxBulkRule(action) {
  const terms = Array.from(selectedTaxTerms);
  if (!terms.length) return;
  resetRuleForm();
  document.getElementById("rule-source-field").value = currentTaxKind;
  if (terms.length === 1) {
    document.getElementById("rule-match-type").value = "case_insensitive";
    document.getElementById("rule-match-pattern").value = terms[0];
  } else {
    document.getElementById("rule-match-type").value = "regex";
    document.getElementById("rule-match-pattern").value = `^(?:${terms.map(escapeRegexLiteral).join("|")})$`;
  }
  document.getElementById("rule-action").value = action;
  if (action === "move_to") {
    document.getElementById("rule-target-field").value = currentTaxKind === "genre" ? "tag" : "genre";
  } else if (action === "set_age_rating") {
    document.getElementById("rule-age-rating").value = "18";
  }
  updateActionFieldVisibility();
  validateMainRegexStatus();
  renderRegexChipsEditor();
  openRuleModal();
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
    updateTaxBulkBar(items);

    if (!items.length) {
      const tr = el("tr");
      const td = el("td", null, "No matching taxonomy entries found.");
      td.colSpan = currentTaxKind === "author" ? 5 : 4;
      td.style.textAlign = "center";
      td.style.color = "var(--color-text-muted)";
      td.style.padding = "1.5rem";
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      items.forEach((item) => {
        const tr = el("tr");
        const tdSel = el("td", "col-tight col-center");
        const chk = document.createElement("input");
        chk.type = "checkbox";
        chk.className = "tax-select-cb";
        chk.dataset.term = item.name;
        chk.checked = selectedTaxTerms.has(item.name);
        chk.setAttribute("aria-label", `Select ${item.name}`);
        chk.addEventListener("change", () => {
          if (chk.checked) selectedTaxTerms.add(item.name);
          else selectedTaxTerms.delete(item.name);
          updateTaxBulkBar(items);
        });
        tdSel.appendChild(chk);
        tr.appendChild(tdSel);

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

function switchTab(tabName, { syncUrl = true, push = false } = {}) {
  const validTab = VALID_META_TABS.includes(tabName) ? tabName : "rules";
  currentMainTab = validTab;
  document.querySelectorAll(".tab-bar > .tab-btn[data-tab]").forEach((b) => {
    const active = b.dataset.tab === validTab;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.getElementById("tab-panel-rules").style.display = validTab === "rules" ? "block" : "none";
  document.getElementById("tab-panel-taxonomy").style.display = validTab === "taxonomy" ? "block" : "none";
  const dupPanel = document.getElementById("tab-panel-duplicates");
  if (dupPanel) dupPanel.style.display = validTab === "duplicates" ? "block" : "none";
  const inspPanel = document.getElementById("tab-panel-inspector");
  if (inspPanel) inspPanel.style.display = validTab === "inspector" ? "block" : "none";
  if (syncUrl) syncMetadataUrl({ push });
  if (validTab === "taxonomy") {
    loadTaxonomy();
  } else if (validTab === "duplicates") {
    loadDuplicates();
  } else if (validTab === "inspector" && currentInspectorBookId) {
    inspectBookById(currentInspectorBookId, { syncUrl: false });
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
    await refreshMergeBadge();
    showMetaBanner(`Imported ${data.imported_count} rule(s) (mode: ${data.mode}).`, "success");
  } catch (err) {
    showMetaBanner("Import failed: " + err.message, "danger");
  } finally {
    const fileInput = document.getElementById("import-rules-file");
    if (fileInput) fileInput.value = "";
  }
}

async function refreshMergeBadge() {
  const badge = document.getElementById("merge-rules-badge");
  if (!badge) return;
  if (currentRules.length < 2) {
    badge.style.display = "none";
    badge.textContent = "";
    return;
  }
  try {
    const res = await fetch("/admin/api/metadata/rules/merge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dry_run: true, merge_same_outcome: true }),
    });
    if (!res.ok) return;
    const data = await res.json();
    const removed = Number(data.removed_count || 0);
    if (removed > 0) {
      badge.textContent = String(removed);
      badge.title = `${removed} rule(s) can be merged`;
      badge.style.display = "inline-flex";
    } else {
      badge.style.display = "none";
      badge.textContent = "";
    }
  } catch (_) {
    // ignore background badge refresh errors
  }
}

function openDiagnosticsModal() {
  const modal = document.getElementById("rule-diagnostics-modal");
  if (modal) modal.style.display = "flex";
  runRuleDiagnostics();
}

function closeDiagnosticsModal() {
  const modal = document.getElementById("rule-diagnostics-modal");
  if (modal) modal.style.display = "none";
}

async function runRuleDiagnostics() {
  const summaryEl = document.getElementById("diag-summary");
  const listEl = document.getElementById("diag-issues-list");
  const disableBtn = document.getElementById("btn-diag-disable-dead");
  const includeScan = Boolean(document.getElementById("diag-include-catalog")?.checked);
  if (summaryEl) summaryEl.textContent = includeScan ? "Scanning rules & catalog..." : "Analyzing rules...";
  if (listEl) listEl.textContent = "";
  if (disableBtn) disableBtn.style.display = "none";
  lastDiagDeadIds = [];

  try {
    const res = await fetch("/admin/api/metadata/rules/diagnostics", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ include_catalog_scan: includeScan }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Diagnostics failed");
    const s = data.summary || {};
    const issues = data.issues || [];
    lastDiagDeadIds = Array.isArray(s.zero_match_rule_ids) ? s.zero_match_rule_ids : [];
    if (disableBtn && lastDiagDeadIds.length) {
      disableBtn.textContent = `Disable ${lastDiagDeadIds.length} 0-Match Rule${lastDiagDeadIds.length === 1 ? "" : "s"}`;
      disableBtn.style.display = "inline-flex";
    }
    if (summaryEl) {
      summaryEl.textContent = issues.length
        ? `${s.errors || 0} error(s) · ${s.warnings || 0} warning(s) · ${s.info || 0} suggestion(s)`
        : "No rule health issues found — everything looks clean.";
    }
    if (!listEl) return;
    if (!issues.length) {
      const ok = el("div", null, "All enabled rules look healthy.");
      ok.style.color = "var(--color-text-muted)";
      ok.style.textAlign = "center";
      ok.style.padding = "1.5rem";
      listEl.appendChild(ok);
      return;
    }
    issues.forEach((issue) => {
      const card = el("div", "diag-issue-card");
      const top = el("div");
      top.style.display = "flex";
      top.style.justifyContent = "space-between";
      top.style.alignItems = "center";
      top.style.gap = "0.5rem";
      top.style.flexWrap = "wrap";

      const left = el("div");
      left.style.display = "flex";
      left.style.alignItems = "center";
      left.style.gap = "0.45rem";
      left.style.flexWrap = "wrap";
      const sevCls = issue.severity === "error"
        ? "chip-pill chip-pill-danger"
        : (issue.severity === "warning" ? "chip-pill chip-pill-primary" : "chip-pill");
      left.appendChild(el("span", sevCls, String(issue.severity || "info").toUpperCase()));
      left.appendChild(el("span", null, issue.message || ""));
      top.appendChild(left);

      const actions = el("div");
      actions.style.display = "flex";
      actions.style.gap = "0.35rem";
      if (issue.kind === "mergeable_rules") {
        const mBtn = el("button", "btn btn-sm btn-secondary", "Open Merge");
        mBtn.type = "button";
        mBtn.addEventListener("click", () => {
          closeDiagnosticsModal();
          openMergeModal(null);
        });
        actions.appendChild(mBtn);
      } else if (Array.isArray(issue.rule_ids) && issue.rule_ids.length) {
        const targetRule = currentRules.find((r) => Number(r.id) === Number(issue.rule_ids[0]));
        if (targetRule) {
          const eBtn = el("button", "btn btn-sm btn-ghost", `Edit #${targetRule.id}`);
          eBtn.type = "button";
          eBtn.addEventListener("click", () => {
            closeDiagnosticsModal();
            loadRuleIntoForm(targetRule);
          });
          actions.appendChild(eBtn);
        }
      }
      top.appendChild(actions);
      card.appendChild(top);
      listEl.appendChild(card);
    });
  } catch (err) {
    if (summaryEl) summaryEl.textContent = `Diagnostics failed: ${err.message}`;
  }
}

async function disableDeadRules() {
  if (!lastDiagDeadIds.length) return;
  if (!confirm(`Disable ${lastDiagDeadIds.length} rule(s) that match 0 books?`)) return;
  try {
    const res = await fetch("/admin/api/metadata/rules/bulk", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "disable", rule_ids: lastDiagDeadIds }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to disable rules");
    currentRules = data.rules || currentRules;
    renderRulesTable();
    await refreshSummary();
    await refreshMergeBadge();
    showMetaBanner(`Disabled ${data.affected || lastDiagDeadIds.length} 0-match rule(s).`, "success");
    await runRuleDiagnostics();
  } catch (err) {
    showMetaBanner("Failed to disable rules: " + err.message, "danger");
  }
}

function openHistoryModal() {
  const modal = document.getElementById("rule-history-modal");
  if (modal) modal.style.display = "flex";
  loadRuleHistory();
}

function closeHistoryModal() {
  const modal = document.getElementById("rule-history-modal");
  if (modal) modal.style.display = "none";
}

async function loadRuleHistory() {
  const listEl = document.getElementById("history-snapshots-list");
  if (!listEl) return;
  listEl.textContent = "Loading rule snapshots...";
  try {
    const res = await fetch("/admin/api/metadata/rules/history");
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to load history");
    const snaps = data.snapshots || [];
    listEl.textContent = "";
    if (!snaps.length) {
      const empty = el("div", null, "No snapshots saved yet. Snapshots are created automatically before deletes, bulk edits, merges, splits, auto-sorts, and imports.");
      empty.style.color = "var(--color-text-muted)";
      empty.style.textAlign = "center";
      empty.style.padding = "1.5rem";
      listEl.appendChild(empty);
      return;
    }
    snaps.forEach((snap) => {
      const row = el("div", "history-row");
      const info = el("div");
      const title = el("div", null, snap.reason || `Snapshot #${snap.id}`);
      title.style.fontWeight = "600";
      title.style.color = "var(--color-text-strong)";
      const meta = el("div", null, `${snap.rule_count} rule(s) · ${snap.created_at || ""}`);
      meta.style.fontSize = "0.76rem";
      meta.style.color = "var(--color-text-muted)";
      info.append(title, meta);

      const restoreBtn = el("button", "btn btn-sm btn-secondary", "Restore");
      restoreBtn.type = "button";
      restoreBtn.addEventListener("click", () => restoreRuleSnapshot(snap));
      row.append(info, restoreBtn);
      listEl.appendChild(row);
    });
  } catch (err) {
    listEl.textContent = `Failed to load history: ${err.message}`;
  }
}

async function restoreRuleSnapshot(snap) {
  if (!confirm(`Restore snapshot #${snap.id} (${snap.rule_count} rules)? Current rules will be backed up as a snapshot first.`)) return;
  try {
    const res = await fetch(`/admin/api/metadata/rules/history/${snap.id}/restore`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Restore failed");
    currentRules = data.rules || currentRules;
    selectedRuleIds.clear();
    renderRulesTable();
    await refreshSummary();
    await refreshMergeBadge();
    closeHistoryModal();
    showMetaBanner(`Restored ${data.restored_count} rule(s) from snapshot #${snap.id}.`, "success");
  } catch (err) {
    showMetaBanner("Restore failed: " + err.message, "danger");
  }
}

function formatInspectValue(val) {
  if (val === null || val === undefined || val === "") return "(empty)";
  if (Array.isArray(val)) {
    if (!val.length) return "(empty)";
    return val.map((item) => (typeof item === "object" && item ? item.name || JSON.stringify(item) : String(item))).join(", ");
  }
  return String(val);
}

async function searchInspectorBooks() {
  const input = document.getElementById("inspector-book-search");
  const resultsEl = document.getElementById("inspector-search-results");
  if (!input || !resultsEl) return;
  const q = input.value.trim();
  if (!q) return;
  if (/^\d+$/.test(q)) {
    await inspectBookById(Number(q), { syncUrl: true });
    resultsEl.textContent = "";
    return;
  }
  resultsEl.textContent = "Searching books...";
  try {
    const res = await fetch(`/admin/api/books/search?limit=12&query=${encodeURIComponent(q)}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Search failed");
    const books = data.books || [];
    resultsEl.textContent = "";
    if (!books.length) {
      resultsEl.appendChild(el("div", null, "No matching books found."));
      return;
    }
    books.forEach((b) => {
      const btn = el("button", "inspector-search-item", "");
      btn.type = "button";
      const left = el("strong", null, b.name || `Book #${b.id}`);
      const right = el("span", "chip-pill", `#${b.id}${b.series_name ? ` · ${b.series_name}` : ""}`);
      btn.append(left, right);
      btn.addEventListener("click", () => {
        resultsEl.textContent = "";
        inspectBookById(b.id, { syncUrl: true });
      });
      resultsEl.appendChild(btn);
    });
  } catch (err) {
    resultsEl.textContent = `Search failed: ${err.message}`;
  }
}

async function inspectBookById(bookId, { syncUrl = true } = {}) {
  const card = document.getElementById("inspector-detail-card");
  const headerEl = document.getElementById("inspector-book-header");
  const linksEl = document.getElementById("inspector-links");
  const traceEl = document.getElementById("inspector-trace");
  const tbody = document.getElementById("inspector-diff-table");
  if (!card || !headerEl || !linksEl || !traceEl || !tbody) return;

  currentInspectorBookId = Number(bookId);
  if (syncUrl) syncMetadataUrl({ push: false });

  try {
    const res = await fetch(`/admin/api/metadata/inspect/${bookId}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Book inspection failed");
    card.style.display = "block";
    const b = data.book || {};
    headerEl.textContent = "";
    const title = el("div", null, b.name || `Book #${b.id}`);
    title.style.fontSize = "1.1rem";
    title.style.fontWeight = "700";
    title.style.color = "var(--color-text-strong)";
    const sub = el("div", null, `Book #${b.id} · ${b.series_name || b.series_id || "Standalone"} · ${b.library_name || ""} · ${b.book_type || ""}`);
    sub.style.fontSize = "0.8rem";
    sub.style.color = "var(--color-text-muted)";
    headerEl.append(title, sub);

    linksEl.textContent = "";
    const bLinks = (data.provider_links && data.provider_links.book) || [];
    const sLinks = (data.provider_links && data.provider_links.series) || [];
    const allLinks = [
      ...bLinks.map((l) => ({ ...l, scope: "book" })),
      ...sLinks.map((l) => ({ ...l, scope: "series" })),
    ];
    if (!allLinks.length) {
      linksEl.appendChild(el("span", "chip-pill", "No external provider links"));
    } else {
      allLinks.forEach((lnk) => {
        const pillText = `${lnk.provider} (${lnk.scope}): ${lnk.external_id || lnk.url || "linked"}`;
        if (lnk.url && /^https?:\/\//i.test(lnk.url)) {
          const a = el("a", "chip-pill chip-pill-primary", pillText);
          a.href = lnk.url;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.style.textDecoration = "none";
          linksEl.appendChild(a);
        } else {
          linksEl.appendChild(el("span", "chip-pill chip-pill-primary", pillText));
        }
      });
    }

    traceEl.textContent = "";
    const steps = (data.trace && data.trace.steps) || [];
    if (!steps.length) {
      traceEl.appendChild(el("div", "chip-pill", "No rules matched this book."));
    } else {
      steps.forEach((step, idx) => {
        const stepCard = el("div", "inspector-trace-step");
        const top = el("div");
        top.style.display = "flex";
        top.style.gap = "0.45rem";
        top.style.flexWrap = "wrap";
        top.style.alignItems = "center";
        top.appendChild(el("span", "chip-pill", `Step ${idx + 1}`));
        top.appendChild(el("strong", null, step.rule_id ? `#${step.rule_id} ${step.rule_name || step.match_pattern}` : step.rule_name));
        top.appendChild(el("span", "chip-pill chip-pill-primary", step.action));
        if (step.stop_on_match) top.appendChild(el("span", "chip-pill chip-pill-danger", "Stop on match"));
        stepCard.appendChild(top);
        const diffs = step.field_diffs || {};
        Object.keys(diffs).forEach((fk) => {
          const dRow = el("div");
          dRow.style.fontSize = "0.78rem";
          dRow.style.marginTop = "0.3rem";
          dRow.appendChild(el("span", null, `${fk}: `));
          dRow.appendChild(el("span", "chip-pill chip-pill-danger", formatInspectValue(diffs[fk].before)));
          dRow.appendChild(el("span", null, " → "));
          dRow.appendChild(el("span", "chip-pill chip-pill-success", formatInspectValue(diffs[fk].after)));
          stepCard.appendChild(dRow);
        });
        traceEl.appendChild(stepCard);
      });
    }

    tbody.textContent = "";
    const before = (data.trace && data.trace.before) || {};
    const after = (data.trace && data.trace.after) || {};
    ["authors", "tags", "genres", "moods", "publisher", "language", "age_rating", "content_rating", "isbn10", "description"].forEach((fk) => {
      const bStr = formatInspectValue(before[fk]);
      const aStr = formatInspectValue(after[fk]);
      const tr = el("tr");
      if (bStr !== aStr) tr.style.background = "rgba(34, 197, 94, 0.06)";
      const tdF = el("td", null, fk);
      tdF.style.fontWeight = "600";
      const tdB = el("td", null, bStr);
      tdB.style.color = "var(--color-text-muted)";
      const tdA = el("td", null, aStr);
      if (bStr !== aStr) tdA.style.fontWeight = "600";
      tr.append(tdF, tdB, tdA);
      tbody.appendChild(tr);
    });
  } catch (err) {
    card.style.display = "none";
    showMetaBanner("Inspector failed: " + err.message, "danger");
  }
}

function openMergeModal(ruleIds = null) {
  mergeModalRuleIds = Array.isArray(ruleIds) && ruleIds.length ? ruleIds.slice() : null;
  const scopePill = document.getElementById("merge-scope-pill");
  if (scopePill) {
    scopePill.textContent = mergeModalRuleIds
      ? `${mergeModalRuleIds.length} selected rule${mergeModalRuleIds.length === 1 ? "" : "s"}`
      : `All ${currentRules.length} rules`;
  }
  const modal = document.getElementById("rule-merge-modal");
  if (modal) modal.style.display = "flex";
  loadMergePreview();
}

function closeMergeModal() {
  const modal = document.getElementById("rule-merge-modal");
  if (modal) modal.style.display = "none";
}

function renderMergeGroupCard(grp) {
  const card = el("div", "merge-group-card");
  const header = el("div");
  header.style.display = "flex";
  header.style.justifyContent = "space-between";
  header.style.alignItems = "center";
  header.style.flexWrap = "wrap";
  header.style.gap = "0.45rem";
  header.style.marginBottom = "0.55rem";

  const left = el("div");
  left.style.display = "flex";
  left.style.alignItems = "center";
  left.style.flexWrap = "wrap";
  left.style.gap = "0.4rem";
  const badgeClass = grp.kind === "duplicate" ? "chip-pill chip-pill-primary" : "chip-pill chip-pill-success";
  left.appendChild(el("span", badgeClass, grp.kind === "duplicate" ? "Duplicate" : "Same Outcome"));
  left.appendChild(el("span", "chip-pill", grp.reason || "Mergeable"));
  header.appendChild(left);

  const absorbedIds = (grp.absorbed_rule_ids || []).map((id) => `#${id}`).join(", ");
  header.appendChild(el("span", "chip-pill", `Keep #${grp.surviving_rule_id} · Remove ${absorbedIds}`));
  card.appendChild(header);

  const sourcesWrap = el("div", "merge-group-sources");
  (grp.source_rules || []).forEach((srcRule) => {
    const row = el("div", "merge-source-row");
    row.appendChild(el("span", "chip-pill", `#${srcRule.id}`));
    const srcPat = el("code", "rule-pattern-code", srcRule.match_pattern || "");
    srcPat.title = srcRule.match_pattern || "";
    row.appendChild(srcPat);
    row.appendChild(el("span", "merge-group-arrow", describeAction(srcRule)));
    sourcesWrap.appendChild(row);
  });
  card.appendChild(sourcesWrap);

  const resultRow = el("div", "merge-result-row");
  resultRow.appendChild(el("strong", null, "Result: "));
  const mr = grp.merged_rule || {};
  const resPat = el("code", "rule-pattern-code", mr.match_pattern || "");
  resPat.title = mr.match_pattern || "";
  resultRow.appendChild(resPat);
  resultRow.appendChild(el("span", "chip-pill chip-pill-success", describeAction(mr)));
  if (mr.name) {
    const nameEl = el("span", "merge-result-name", mr.name);
    resultRow.appendChild(nameEl);
  }
  card.appendChild(resultRow);
  return card;
}

async function loadMergePreview() {
  const summaryEl = document.getElementById("merge-preview-summary");
  const groupsEl = document.getElementById("merge-preview-groups");
  const applyBtn = document.getElementById("btn-merge-modal-apply");
  const includeSame = Boolean(document.getElementById("merge-include-same-outcome")?.checked);
  if (summaryEl) summaryEl.textContent = "Analyzing rules for duplicates and mergeable outcomes...";
  if (groupsEl) groupsEl.textContent = "";
  if (applyBtn) applyBtn.disabled = true;

  try {
    const res = await fetch("/admin/api/metadata/rules/merge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dry_run: true,
        merge_same_outcome: includeSame,
        rule_ids: mergeModalRuleIds,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Failed to preview rule merge");
    const groups = data.merged_groups || [];
    if (!groups.length) {
      if (summaryEl) summaryEl.textContent = "No duplicate or safely mergeable rules found.";
      if (groupsEl) {
        const empty = el("div", null, "Your metadata rules are already clean — nothing to merge.");
        empty.style.color = "var(--color-text-muted)";
        empty.style.textAlign = "center";
        empty.style.padding = "1.5rem";
        groupsEl.appendChild(empty);
      }
      return;
    }

    if (summaryEl) {
      summaryEl.textContent =
        `${data.original_count} rules → ${data.merged_count} rules (${data.removed_count} removed: ` +
        `${data.duplicates_removed || 0} duplicate, ${data.same_outcome_merged || 0} same-outcome across ${groups.length} group(s)).`;
    }
    if (groupsEl) {
      groups.forEach((grp) => groupsEl.appendChild(renderMergeGroupCard(grp)));
    }
    if (applyBtn) applyBtn.disabled = false;
  } catch (err) {
    if (summaryEl) summaryEl.textContent = `Preview failed: ${err.message}`;
  }
}

async function applyMergeRules() {
  const applyBtn = document.getElementById("btn-merge-modal-apply");
  const includeSame = Boolean(document.getElementById("merge-include-same-outcome")?.checked);
  if (applyBtn) {
    applyBtn.disabled = true;
    applyBtn.textContent = "Merging...";
  }
  try {
    const res = await fetch("/admin/api/metadata/rules/merge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dry_run: false,
        merge_same_outcome: includeSame,
        rule_ids: mergeModalRuleIds,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Merge failed");
    currentRules = data.rules || currentRules;
    selectedRuleIds.clear();
    renderRulesTable();
    await refreshSummary();
    await refreshMergeBadge();
    closeMergeModal();
    showMetaBanner(
      data.removed_count > 0
        ? `Merged ${(data.merged_groups || []).length} group(s): ${data.original_count} → ${data.merged_count} rules (${data.removed_count} removed).`
        : "No rules needed merging.",
      "success"
    );
  } catch (err) {
    showMetaBanner("Merge failed: " + err.message, "danger");
  } finally {
    if (applyBtn) {
      applyBtn.disabled = false;
      applyBtn.textContent = "Apply Merge";
    }
  }
}

async function createAliasRulesForDuplicateGroup(kind, canonical, variants, cardEl, btnEl) {
  if (!variants || !variants.length) return;
  if (btnEl) btnEl.disabled = true;
  let createdCount = 0;
  let mergedCount = 0;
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
          auto_merge: true,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `Failed creating rule for ${vName}`);
      if (data.merged) {
        const idx = currentRules.findIndex((r) => String(r.id) === String(data.rule.id));
        if (idx !== -1) currentRules[idx] = data.rule;
        else currentRules.push(data.rule);
        if (data.merge_kind === "duplicate") skippedCount += 1;
        else mergedCount += 1;
      } else {
        currentRules.push(data.rule);
        createdCount += 1;
      }
    }
    renderRulesTable();
    await refreshSummary();
    await refreshMergeBadge();
    const totalApplied = createdCount + mergedCount;
    if (btnEl) {
      btnEl.textContent = totalApplied > 0 ? (mergedCount > 0 ? `Merged (${totalApplied})` : `Created (${createdCount})`) : "Already Covered";
      btnEl.className = "btn btn-sm btn-ghost";
    }
    if (cardEl) cardEl.style.opacity = "0.72";
    showMetaBanner(
      totalApplied > 0
        ? `Added ${totalApplied} variant(s) merging into '${canonical}'${mergedCount > 0 ? " (combined into a single rule)" : ""}. Run Apply Rules to update catalog.`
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
  refreshMergeBadge();
  if (window.INITIAL_JOB_STATUS && window.INITIAL_JOB_STATUS.is_running) {
    startJobPolling();
  }

  document.getElementById("rule-source-field").addEventListener("change", () => {
    updateActionFieldVisibility();
    scheduleTaxonomyDatalist("meta-source-datalist", document.getElementById("rule-source-field").value, document.getElementById("rule-match-pattern").value);
  });
  document.getElementById("rule-match-type").addEventListener("change", () => {
    updateActionFieldVisibility();
    validateMainRegexStatus();
  });
  document.getElementById("rule-action").addEventListener("change", updateActionFieldVisibility);
  document.getElementById("rule-target-field").addEventListener("change", () => {
    scheduleTaxonomyDatalist("meta-target-datalist", document.getElementById("rule-target-field").value, document.getElementById("rule-target-value").value);
  });

  const patInput = document.getElementById("rule-match-pattern");
  if (patInput) {
    patInput.addEventListener("focus", () => {
      scheduleTaxonomyDatalist("meta-source-datalist", document.getElementById("rule-source-field").value, patInput.value);
    });
    patInput.addEventListener("input", () => {
      validateMainRegexStatus();
      renderRegexChipsEditor();
      scheduleTaxonomyDatalist("meta-source-datalist", document.getElementById("rule-source-field").value, patInput.value);
    });
  }
  document.getElementById("btn-copy-pattern")?.addEventListener("click", () => {
    const val = document.getElementById("rule-match-pattern")?.value || "";
    if (val && window.copyToClipboard) window.copyToClipboard(val, "Match pattern copied");
  });
  document.getElementById("btn-regex-chip-add")?.addEventListener("click", addRegexChipTerms);
  document.getElementById("regex-chip-add-input")?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); addRegexChipTerms(); }
  });
  document.getElementById("btn-split-rule")?.addEventListener("click", splitCurrentRule);
  const targetValInput = document.getElementById("rule-target-value");
  if (targetValInput) {
    const targetKind = () => (document.getElementById("rule-action").value === "alias"
      ? document.getElementById("rule-source-field").value
      : document.getElementById("rule-target-field").value);
    targetValInput.addEventListener("focus", () => scheduleTaxonomyDatalist("meta-target-datalist", targetKind(), targetValInput.value));
    targetValInput.addEventListener("input", () => scheduleTaxonomyDatalist("meta-target-datalist", targetKind(), targetValInput.value));
  }

  document.getElementById("btn-toggle-multi-builder")?.addEventListener("click", () => {
    const box = document.getElementById("multi-term-builder-box");
    if (box) box.style.display = box.style.display === "none" ? "block" : "none";
  });
  document.getElementById("btn-build-exact-regex")?.addEventListener("click", () => buildMultiTermRegex(true));
  document.getElementById("btn-build-contains-regex")?.addEventListener("click", () => buildMultiTermRegex(false));

  document.getElementById("btn-add-condition").addEventListener("click", () => addConditionRow());
  document.getElementById("rule-form").addEventListener("submit", saveRuleForm);
  document.getElementById("btn-test-single-rule")?.addEventListener("click", testDraftRule);
  document.getElementById("btn-reset-rule-form").addEventListener("click", () => {
    resetRuleForm();
    closeRuleModal();
  });
  document.getElementById("btn-rule-modal-close")?.addEventListener("click", closeRuleModal);
  document.getElementById("rule-editor-modal")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "rule-editor-modal") closeRuleModal();
  });

  document.getElementById("btn-preview-modal-close")?.addEventListener("click", closePreviewModal);
  document.getElementById("preview-modal")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "preview-modal") closePreviewModal();
  });
  document.getElementById("preview-filter-rule")?.addEventListener("change", () => runPreview());
  document.getElementById("btn-preview-apply-filter")?.addEventListener("click", () => runPreview());
  document.getElementById("preview-filter-search")?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); runPreview(); }
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      const ruleModal = document.getElementById("rule-editor-modal");
      if (ruleModal && ruleModal.style.display !== "none") closeRuleModal();
      const prevModal = document.getElementById("preview-modal");
      if (prevModal && prevModal.style.display !== "none") closePreviewModal();
      const mergeModal = document.getElementById("rule-merge-modal");
      if (mergeModal && mergeModal.style.display !== "none") closeMergeModal();
      const diagModal = document.getElementById("rule-diagnostics-modal");
      if (diagModal && diagModal.style.display !== "none") closeDiagnosticsModal();
      const histModal = document.getElementById("rule-history-modal");
      if (histModal && histModal.style.display !== "none") closeHistoryModal();
    }
  });

  document.getElementById("btn-rule-diagnostics")?.addEventListener("click", openDiagnosticsModal);
  document.getElementById("btn-diag-modal-close")?.addEventListener("click", closeDiagnosticsModal);
  document.getElementById("btn-diag-rescan")?.addEventListener("click", runRuleDiagnostics);
  document.getElementById("diag-include-catalog")?.addEventListener("change", runRuleDiagnostics);
  document.getElementById("btn-diag-disable-dead")?.addEventListener("click", disableDeadRules);
  document.getElementById("rule-diagnostics-modal")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "rule-diagnostics-modal") closeDiagnosticsModal();
  });

  document.getElementById("btn-rule-history")?.addEventListener("click", openHistoryModal);
  document.getElementById("btn-history-modal-close")?.addEventListener("click", closeHistoryModal);
  document.getElementById("rule-history-modal")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "rule-history-modal") closeHistoryModal();
  });

  document.getElementById("btn-inspector-search")?.addEventListener("click", searchInspectorBooks);
  document.getElementById("inspector-book-search")?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); searchInspectorBooks(); }
  });

  document.getElementById("tax-select-all")?.addEventListener("change", (ev) => {
    const checked = Boolean(ev.target.checked);
    document.querySelectorAll(".tax-select-cb").forEach((cb) => {
      cb.checked = checked;
      const term = cb.dataset.term;
      if (!term) return;
      if (checked) selectedTaxTerms.add(term);
      else selectedTaxTerms.delete(term);
    });
    const visibleItems = Array.from(document.querySelectorAll(".tax-select-cb")).map((cb) => ({ name: cb.dataset.term }));
    updateTaxBulkBar(visibleItems);
  });
  document.getElementById("btn-tax-bulk-alias")?.addEventListener("click", () => openTaxBulkRule("alias"));
  document.getElementById("btn-tax-bulk-remove")?.addEventListener("click", () => openTaxBulkRule("remove"));
  document.getElementById("btn-tax-bulk-move")?.addEventListener("click", () => openTaxBulkRule("move_to"));
  document.getElementById("btn-tax-bulk-rating")?.addEventListener("click", () => openTaxBulkRule("set_age_rating"));
  document.getElementById("btn-tax-bulk-clear")?.addEventListener("click", () => {
    selectedTaxTerms.clear();
    document.querySelectorAll(".tax-select-cb").forEach((cb) => { cb.checked = false; });
    updateTaxBulkBar([]);
  });

  document.getElementById("btn-merge-rules")?.addEventListener("click", () => openMergeModal(null));
  document.getElementById("btn-rules-bulk-merge")?.addEventListener("click", () => {
    const ids = Array.from(selectedRuleIds);
    if (!ids.length) return;
    openMergeModal(ids);
  });
  document.getElementById("btn-merge-modal-close")?.addEventListener("click", closeMergeModal);
  document.getElementById("btn-merge-modal-cancel")?.addEventListener("click", closeMergeModal);
  document.getElementById("btn-merge-modal-apply")?.addEventListener("click", applyMergeRules);
  document.getElementById("merge-include-same-outcome")?.addEventListener("change", loadMergePreview);
  document.getElementById("rule-merge-modal")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "rule-merge-modal") closeMergeModal();
  });

  document.getElementById("btn-new-rule").addEventListener("click", () => {
    resetRuleForm();
    openRuleModal();
    document.getElementById("rule-match-pattern")?.focus();
  });
  document.getElementById("rule-template-select")?.addEventListener("change", (ev) => {
    const val = ev.target.value;
    ev.target.value = "";
    if (val) applyRuleTemplate(val);
  });
  document.getElementById("btn-quick-remove-author-tags").addEventListener("click", () => {
    resetRuleForm();
    document.getElementById("rule-name").value = "Remove author names from tags";
    document.getElementById("rule-source-field").value = "tag";
    document.getElementById("rule-match-type").value = "matches_book_authors";
    document.getElementById("rule-action").value = "remove";
    updateActionFieldVisibility();
    openRuleModal();
    document.getElementById("btn-save-rule").focus();
  });

  // Rules search & filter toolbar
  let rulesSearchTimer = null;
  document.getElementById("rules-search-input")?.addEventListener("input", () => {
    clearTimeout(rulesSearchTimer);
    rulesSearchTimer = setTimeout(() => {
      syncMetadataUrl();
      renderRulesTable();
    }, 180);
  });
  ["rules-filter-source", "rules-filter-action", "rules-filter-library", "rules-filter-status"].forEach((id) => {
    document.getElementById(id)?.addEventListener("change", () => {
      syncMetadataUrl();
      renderRulesTable();
    });
  });
  document.getElementById("btn-rules-clear-filters")?.addEventListener("click", () => {
    const rq = document.getElementById("rules-search-input");
    if (rq) rq.value = "";
    ["rules-filter-source", "rules-filter-action", "rules-filter-library", "rules-filter-status"].forEach((id) => {
      const sel = document.getElementById(id);
      if (sel) sel.value = "";
    });
    syncMetadataUrl();
    renderRulesTable();
  });

  // Bulk actions
  document.getElementById("rules-select-all")?.addEventListener("change", (ev) => {
    const checked = Boolean(ev.target.checked);
    getFilteredRules().forEach(({ rule }) => {
      if (checked) selectedRuleIds.add(rule.id);
      else selectedRuleIds.delete(rule.id);
    });
    renderRulesTable();
  });
  document.getElementById("btn-rules-bulk-enable")?.addEventListener("click", () => runBulkRuleAction("enable"));
  document.getElementById("btn-rules-bulk-disable")?.addEventListener("click", () => runBulkRuleAction("disable"));
  document.getElementById("btn-rules-bulk-set-library")?.addEventListener("click", () => {
    const val = document.getElementById("rules-bulk-library")?.value || "";
    runBulkRuleAction("set_library", val === "" ? null : Number(val));
  });
  document.getElementById("btn-rules-bulk-delete")?.addEventListener("click", () => runBulkRuleAction("delete"));
  document.getElementById("btn-rules-bulk-clear")?.addEventListener("click", () => {
    selectedRuleIds.clear();
    renderRulesTable();
  });

  document.getElementById("btn-preview-rules").addEventListener("click", () => runPreview());
  document.getElementById("btn-apply-local").addEventListener("click", () => applyRules(false));
  document.getElementById("btn-apply-writeback").addEventListener("click", () => applyRules(true));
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
      syncMetadataUrl();
      loadDuplicates();
    });
  });
  const dupLibFilter = document.getElementById("dup-library-filter");
  if (dupLibFilter) dupLibFilter.addEventListener("change", () => {
    syncMetadataUrl();
    loadDuplicates();
  });
  const rescanDupBtn = document.getElementById("btn-rescan-duplicates");
  if (rescanDupBtn) rescanDupBtn.addEventListener("click", loadDuplicates);

  document.querySelectorAll(".tab-bar > .tab-btn[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab, { syncUrl: true, push: true }));
  });

  document.querySelectorAll("#tax-kind-pills .tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#tax-kind-pills .tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      currentTaxKind = btn.dataset.kind;
      currentTaxPage = 0;
      selectedTaxTerms.clear();
      syncMetadataUrl();
      loadTaxonomy();
    });
  });

  document.getElementById("tax-library-filter").addEventListener("change", () => {
    currentTaxPage = 0;
    selectedTaxTerms.clear();
    syncMetadataUrl();
    loadTaxonomy();
  });
  document.getElementById("tax-sort").addEventListener("change", () => {
    currentTaxPage = 0;
    syncMetadataUrl();
    loadTaxonomy();
  });
  let searchTimer = null;
  document.getElementById("tax-search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      currentTaxPage = 0;
      syncMetadataUrl();
      loadTaxonomy();
    }, 220);
  });
  document.getElementById("tax-prev-btn").addEventListener("click", () => {
    if (currentTaxPage > 0) {
      currentTaxPage -= 1;
      syncMetadataUrl();
      loadTaxonomy();
    }
  });
  document.getElementById("tax-next-btn").addEventListener("click", () => {
    currentTaxPage += 1;
    syncMetadataUrl();
    loadTaxonomy();
  });

  window.addEventListener("popstate", hydrateMetadataFromUrl);
  hydrateMetadataFromUrl();
});
