/* PhotoArchive 분류 (Phase 6.6, PRD F12): 여러 장 고르기 · 개인/업무 · 하위 분류 붙이기/빼기 · 분류 필터 ·
   되돌리기 · 내보내기 · 분류 관리 화면.
   app.js의 S(타임라인 상태)·loadDays·showAt 등과 screens.js의 bindActs·KIND_KO 등을 함께 쓴다.

   고르기는 '목록의 몇 번째부터 몇 번째까지' 묶음(범위)으로 기억한다 → 한 달 전체(수천 장)를 골라도 가볍다.
   서버도 같은 목록 조건으로 범위를 풀어 사진을 찾는다(api_classify.resolve). */
"use strict";

const CAT_KO = { personal: "개인", work: "업무" };

// ── 고른 범위 묶음 ([시작, 끝) 목록, 겹치지 않게 정렬) ──────────

class RangeSet {
  constructor() { this.r = []; }
  get size() { return this.r.reduce((a, [s, e]) => a + e - s, 0); }
  has(i) {
    let lo = 0, hi = this.r.length - 1;
    while (lo <= hi) {
      const m = (lo + hi) >> 1, [s, e] = this.r[m];
      if (i < s) hi = m - 1; else if (i >= e) lo = m + 1; else return true;
    }
    return false;
  }
  covers(s, e) { return this.r.some(([a, b]) => a <= s && e <= b); }
  add(s, e) {
    const out = [];
    for (const [a, b] of this.r) {
      if (b < s || a > e) out.push([a, b]);
      else { s = Math.min(s, a); e = Math.max(e, b); }
    }
    out.push([s, e]);
    this.r = out.sort((x, y) => x[0] - y[0]);
  }
  remove(s, e) {
    const out = [];
    for (const [a, b] of this.r) {
      if (b <= s || a >= e) { out.push([a, b]); continue; }
      if (a < s) out.push([a, s]);
      if (b > e) out.push([e, b]);
    }
    this.r = out;
  }
  toggle(s, e) { if (this.covers(s, e)) this.remove(s, e); else this.add(s, e); }
  clear() { this.r = []; }
}

const C = {
  sel: new RangeSet(),
  anchor: null,        // Shift+클릭 범위의 시작
  tags: [],            // 살아 있는 하위 분류 [{id, parent, name, n}]
  cats: [],            // [{id, name, n}]
  undo: null,          // 되돌릴 수 있는 마지막 변경 설명
  dirty: false,        // 크게 보기에서 분류를 바꿈 → 닫을 때 목록 다시 불러오기
  exportTask: null,    // 진행 중인 내보내기 작업 번호
  exportLooping: false,
  onModalClose: null,
};
const MH = {};         // 대화 상자 단추 동작 (열 때마다 바꿔 끼움)
const tagById = (id) => C.tags.find((t) => t.id === id);
const tagLabel = (t) => `${CAT_KO[t.parent]} › ${t.name}`;

// ── 서버 ────────────────────────────────────────────────

async function loadClasses() {
  const d = await getJSON("/api/classes");
  C.tags = d.tags;
  C.cats = d.categories;
  setUndo(d.undo);
  S.tags = S.tags.filter((id) => tagById(id));  // 지워진 하위 분류는 필터에서도 뺀다
  renderClassButton();
  if (UI.view === "classes") renderClasses();
  return d;
}

function selPayload(ids) {
  if (ids) return { ids };
  return { ranges: C.sel.r, total: S.total, order: S.order, type: S.type || null, review: S.review,
    drive: S.drive || null, cat: S.cat || null, tags: S.tags.length ? S.tags : null, unbacked: S.unbacked };
}

// 분류 바꾸기. 상위가 바뀌어 하위 분류가 빠지면 먼저 묻는다 (PRD F12.2). 바꿨으면 true.
async function applyClass(body, ids) {
  const req = { sel: selPayload(ids), ...body };
  const pv = await post("/api/classify", { ...req, preview: true });
  if (!pv.changes) { toast("이미 그렇게 분류되어 있습니다."); return false; }
  if (pv.dropped_tags) {
    const ok = await confirmBox("하위 분류가 빠집니다",
      `상위 분류가 바뀌는 사진 ${fmtNum(pv.dropped_files)}개에서 원래 붙어 있던 하위 분류 표시 ${fmtNum(pv.dropped_tags)}개가 빠집니다.<br>
       (사진 파일은 그대로이며, 바로 '되돌리기'로 취소할 수 있습니다.)`, "계속");
    if (!ok) return false;
  }
  const r = await post("/api/classify", req);
  setUndo(r.undo);
  const pend = r.pending.length ? ` · ${r.pending.join(", ")}은(는) 연결되면 드라이브에도 기록됩니다` : "";
  toastUndo(`${r.label}${r.changes !== r.files ? ` (바뀐 것 ${fmtNum(r.changes)}개)` : ""}${pend}`);
  await loadClasses().catch(() => {});
  return true;
}

async function doUndo() {
  if (!C.undo) return;
  const r = await post("/api/undo");
  setUndo(r.undo);
  if (r.task) {  // 날짜이동 되돌리기: 파일을 제자리로 옮기는 작업이 끝날 때까지
    const t = await waitTaskModal(r.task.id, "날짜이동을 되돌리는 중…");
    if (t && t.status === "done" && t.result && !t.result.errors.length) closeModal();
    else await redateDone(t);
    await refreshUndo();
    if (!$("lightbox").hidden) return;
    await loadDays(true, false);
    toast(`되돌렸습니다: ${r.undone}`);
    return;
  }
  toast(`되돌렸습니다: ${r.undone}`);
  await loadClasses().catch(() => {});
  await afterClassChange();
}

// 분류가 바뀐 뒤 목록 다시 불러오기 (분류 필터가 걸려 있으면 목록 자체가 바뀌므로 고른 것도 풀린다)
async function afterClassChange() {
  if (!$("lightbox").hidden) { C.dirty = true; if (LB.idx >= 0) showAt(LB.idx); return; }
  await loadDays(true, !(S.cat || S.tags.length));
}

function setUndo(label) {
  C.undo = label || null;
  const b = $("undo-btn");
  b.hidden = !C.undo;
  b.title = C.undo ? `되돌리기 (Ctrl+Z): ${C.undo}` : "";
}

function toastUndo(text) {
  toast(text);
  const n = $("notice");
  const b = document.createElement("button");
  b.className = "small";
  b.textContent = "되돌리기";
  b.style.marginLeft = "10px";
  b.onclick = () => doUndo().catch((e) => toast(e.message));
  n.append(b);
}

// ── 대화 상자 ───────────────────────────────────────────

function openModal(html, handlers = {}, cls = "") {
  for (const k of Object.keys(MH)) delete MH[k];
  Object.assign(MH, handlers, { "modal-close": closeModal });
  const m = $("modal");
  m.innerHTML = `<div class="modal-box ${cls}">${html}</div>`;
  m.hidden = false;
  m.querySelector("[autofocus]")?.focus();
}
function closeModal() {
  $("modal").hidden = true;
  $("modal").innerHTML = "";
  for (const k of Object.keys(MH)) delete MH[k];
  if (C.onModalClose) { const f = C.onModalClose; C.onModalClose = null; f(); }
}
function confirmBox(title, html, okLabel = "확인", danger = false) {
  return new Promise((resolve) => {
    C.onModalClose = () => resolve(false);
    openModal(`<h2>${esc(title)}</h2><p>${html}</p>
      <div class="actions"><button class="${danger ? "danger" : "primary"}" data-act="ok" autofocus>${esc(okLabel)}</button>
      <button data-act="modal-close">취소</button></div>`, {
      ok: () => { C.onModalClose = null; closeModal(); resolve(true); },
    });
  });
}

// ── 고르기 (타일·날짜 머리글·월) ──────────────────────────

function selChanged() {
  for (const [key, el] of S.nodes) {
    if (key[0] === "t") el.classList.toggle("sel", C.sel.has(Number(el.dataset.idx)));
    else if (key[0] === "h") el.classList.toggle("on", C.sel.covers(Number(el.dataset.start), Number(el.dataset.end)));
  }
  for (const m of S.monthLinks) m.el.classList.toggle("picked", C.sel.covers(m.start, m.start + m.n));
  renderSelBar();
}

function clearSel() {
  C.sel.clear();
  C.anchor = null;
  selChanged();
}

// 타일을 눌렀을 때: 고르는 중이면(또는 Ctrl·체크 표시) 고르기, Shift면 범위, 아니면 크게 보기 → true면 처리함
function tileClick(e, idx) {
  const tick = e.target.closest(".tick");
  if (e.shiftKey && C.anchor !== null) {
    C.sel.add(Math.min(C.anchor, idx), Math.max(C.anchor, idx) + 1);
  } else if (tick || e.ctrlKey || e.metaKey || C.sel.size) {
    C.sel.toggle(idx, idx + 1);
    C.anchor = idx;
  } else {
    return false;
  }
  selChanged();
  return true;
}

function headClick(head) {
  C.sel.toggle(Number(head.dataset.start), Number(head.dataset.end));
  C.anchor = null;
  selChanged();
}

function monthPick(m) {
  C.sel.toggle(m.start, m.start + m.n);
  C.anchor = null;
  selChanged();
}

function selectAll() {
  if (!S.total) return;
  C.sel.clear();
  C.sel.add(0, S.total);
  selChanged();
}

// ── 고른 사진 막대 ───────────────────────────────────────

function renderSelBar() {
  const n = C.sel.size, bar = $("selbar");
  bar.hidden = !n;
  document.body.classList.toggle("selecting", n > 0);
  if (!n) return;
  $("sb-count").textContent = `${fmtNum(n)}개 고름`;
}

// [개인용 ▾] / [업무용 ▾] 목록: 하위 분류를 체크(붙임)·해제(뺌)·반쯤 표시(일부에만 붙어 있음 — 그대로 둠) 후 [적용].
// 적용 한 번 = 되돌리기 한 번.
const CP = { cat: null, files: 0, cats: {}, counts: {}, state: {}, orig: {}, token: 0, plan: null };

async function openClassPanel(anchor, cat) {
  if (!$("menu").hidden && CP.cat === cat) { hideMenu(); return; }
  const sum = await post("/api/classify/summary", { sel: selPayload() });
  Object.assign(CP, { cat, files: sum.files, cats: sum.categories, counts: sum.tags, state: {}, orig: {}, plan: null });
  for (const t of C.tags.filter((x) => x.parent === cat)) {
    const n = sum.tags[t.id] || 0;
    CP.state[t.id] = CP.orig[t.id] = n === 0 ? "off" : n === sum.files ? "on" : "mixed";
  }
  renderClassPanel(anchor);
}

function cpCount(id) {
  const s = CP.state[id];
  return s === "on" ? CP.files : s === "off" ? 0 : CP.counts[id] || 0;
}

function renderClassPanel(anchor) {
  const cat = CP.cat, list = C.tags.filter((t) => t.parent === cat);
  const rows = list.length ? list.map((t) => `<label class="pick sub cp-row"><input type="checkbox" data-tag="${t.id}">
      <span>${esc(t.name)}</span><small data-n="${t.id}"></small></label>`).join("")
    : `<div class="muted small cp-empty">${CAT_KO[cat]} 하위 분류가 아직 없습니다. 아래에서 만들 수 있습니다.</div>`;
  showMenu(anchor, `<div class="menu-title">${CAT_KO[cat]}용으로 분류 <b>${fmtNum(CP.files)}개</b></div>
    <div class="cp-list">${rows}</div>
    <div class="cp-new"><input id="cp-new" maxlength="30" placeholder="+ 새 하위 분류 만들기"><button class="small" data-act="cp-create">만들기</button></div>
    <div id="cp-note" class="cp-note"></div>
    <div class="actions"><button class="primary" data-act="cp-apply" disabled>적용</button><button data-act="menu-close">취소</button></div>
    <a href="#/classes" data-act="menu-close">하위 분류 관리(이름 바꾸기·지우기)…</a>`, {
    "cp-apply": cpApply,
    "cp-create": cpCreate,
  }, `cp c-${cat}`);
  const m = $("menu");
  for (const input of m.querySelectorAll("[data-tag]")) cpShow(input);
  m.onchange = (e) => {
    const input = e.target;
    if (!input.dataset.tag) return;
    const id = input.dataset.tag, s = CP.state[id];
    // 처음에 반쯤 표시였던 것: 반쯤 → 모두 → 없음 → 반쯤(그대로) 순서로 돌아간다
    CP.state[id] = CP.orig[id] === "mixed" ? { mixed: "on", on: "off", off: "mixed" }[s] : s === "on" ? "off" : "on";
    cpShow(input);
    cpPreview();
  };
  $("cp-new").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); cpCreate().catch((err) => toast(err.message)); } };
  cpPreview();
}

function cpShow(input) {
  const id = input.dataset.tag, s = CP.state[id];
  input.checked = s === "on";
  input.indeterminate = s === "mixed";
  const n = $("menu").querySelector(`[data-n="${id}"]`);
  n.textContent = `${fmtNum(cpCount(id))}/${fmtNum(CP.files)}`;
  input.closest("label").title = s === "mixed" ? "일부 사진에만 붙어 있음 — 이대로 두면 바꾸지 않습니다" : "";
}

function cpBody(preview) {
  const ids = Object.keys(CP.state);
  return { sel: selPayload(), action: "apply", category: CP.cat, preview,
    add: ids.filter((i) => CP.state[i] === "on"), remove: ids.filter((i) => CP.state[i] === "off") };
}

async function cpPreview() {
  const token = ++CP.token;
  const note = $("cp-note"), btn = $("menu").querySelector('[data-act="cp-apply"]');
  try {
    const p = await post("/api/classify", cpBody(true));
    if (token !== CP.token || !note) return;
    CP.plan = p;
    const other = CP.cat === "work" ? "personal" : "work", moving = CP.cats[other] || 0;
    const lines = [];
    if (moving) {
      lines.push(`${CAT_KO[other]}용 사진 ${fmtNum(moving)}개가 ${CAT_KO[CP.cat]}용이 됩니다`
        + (p.dropped_tags ? ` — 원래 붙어 있던 ${CAT_KO[other]} 하위 분류 ${fmtNum(p.dropped_tags)}개가 빠집니다` : "") + ".");
    }
    lines.push(p.changes ? `사진 ${fmtNum(p.changes)}개의 분류가 바뀝니다.` : "바뀌는 것이 없습니다.");
    note.innerHTML = lines.map((l) => `<div>${esc(l)}</div>`).join("");
    note.classList.toggle("warn", !!p.dropped_tags);
    btn.disabled = !p.changes;
  } catch (e) {
    if (token === CP.token && note) { note.textContent = e.message; btn.disabled = true; }
  }
}

async function cpCreate() {
  const input = $("cp-new"), name = input.value.trim();
  if (!name) return;
  const btn = $("menu").querySelector('[data-act="cp-create"]');
  btn.disabled = true;
  let r;
  try {
    r = await post("/api/tags", { parent: CP.cat, name });
  } finally {
    btn.disabled = false;
  }
  setUndo(r.undo);
  await loadClasses();
  const state = { ...CP.state }, orig = { ...CP.orig };
  state[r.id] = "on";   // 새로 만든 것은 바로 체크
  orig[r.id] = "off";
  const anchor = document.querySelector(`#selbar [data-cat="${CP.cat}"]`);
  CP.state = {}; CP.orig = {};
  for (const t of C.tags.filter((x) => x.parent === CP.cat)) { CP.state[t.id] = state[t.id] ?? "off"; CP.orig[t.id] = orig[t.id] ?? "off"; }
  renderClassPanel(anchor);
  $("cp-new").focus();
}

async function cpApply(btn) {
  btn.disabled = true;
  btn.textContent = "적용 중…";
  let r;
  try {
    r = await post("/api/classify", cpBody(false));
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "적용";
    throw e;
  }
  hideMenu();
  setUndo(r.undo);
  const pend = r.pending.length ? ` · ${r.pending.join(", ")}은(는) 연결되면 드라이브에도 기록됩니다` : "";
  toastUndo(`${r.label}${r.changes !== r.files ? ` — 바뀐 것 ${fmtNum(r.changes)}개` : ""}${pend}`);
  clearSel();  // 분류를 적용하면 고른 것을 푼다 (박사님 의견, 2026-12-04)
  await Promise.all([loadClasses().catch(() => {}), afterClassChange()]);
}

const MENU = {};
function showMenu(anchor, html, handlers, cls = "") {
  for (const k of Object.keys(MENU)) delete MENU[k];
  Object.assign(MENU, handlers, {
    "menu-close": (b) => {  // 메뉴를 닫고, 링크면 그 화면으로 (공통 처리가 링크 이동을 막으므로 직접 이동)
      hideMenu();
      const href = b.getAttribute("href");
      if (href) location.hash = href;
    },
  });
  const m = $("menu");
  m.onchange = null;
  m.className = "menu " + cls;  // 폭이 정해진 뒤에 위치를 계산하도록 먼저 붙인다
  m.innerHTML = html;
  m.hidden = false;
  const ar = anchor.getBoundingClientRect();
  const box = (anchor.closest("#selbar") || anchor).getBoundingClientRect();  // 아래 막대 단추면 막대 전체 위로
  const r = { left: ar.left, top: box.top, bottom: box.bottom };
  const h = m.offsetHeight;
  // 단추 위쪽 → 안 되면 아래쪽 → 그래도 안 되면 화면 안에 들어오게 (창이 작을 때)
  // 위쪽에 둘 때는 아래 끝을 단추에 붙인다 → 내용이 늘어나도(미리보기 글 등) 위로 자라서 단추를 가리지 않음
  m.style.left = Math.max(8, Math.min(r.left, innerWidth - m.offsetWidth - 8)) + "px";
  m.style.maxHeight = "";
  if (r.top - h - 6 >= 8) {
    m.style.top = "auto";
    m.style.bottom = innerHeight - r.top + 6 + "px";
    m.style.maxHeight = r.top - 14 + "px";
  } else {
    m.style.bottom = "auto";
    m.style.top = (r.bottom + 6 + h <= innerHeight - 8 ? r.bottom + 6 : Math.max(8, innerHeight - h - 8)) + "px";
  }
}
function hideMenu() { $("menu").hidden = true; }

// ── 분류 필터 (위쪽 막대) ────────────────────────────────

function renderClassButton() {
  const b = $("f-class");
  let text = "분류: 전체";
  if (S.tags.length) text = "분류: " + S.tags.map((id) => tagById(id)?.name).filter(Boolean).join(", ");
  else if (S.cat) text = "분류: " + CAT_KO[S.cat];
  b.textContent = text + " ▾";
  b.classList.toggle("on", !!(S.cat || S.tags.length));
}

function classPopover(anchor) {
  const n = (id) => C.cats.find((c) => c.id === id)?.n ?? 0;
  const total = C.cats.reduce((a, c) => a + c.n, 0);
  const radio = (v, label, cnt) => `<label class="pick${v ? " c-" + v : ""}"><input type="radio" name="fc" value="${v}" ${S.cat === v ? "checked" : ""}>
    ${label} <small>${fmtNum(cnt)}</small></label>`;
  const groups = ["personal", "work"].map((p) => {
    const list = C.tags.filter((t) => t.parent === p).map((t) => `<label class="pick sub">
      <input type="checkbox" data-tag="${t.id}" ${S.tags.includes(t.id) ? "checked" : ""}> ${esc(t.name)} <small>${fmtNum(t.n)}</small></label>`).join("");
    return radio(p, CAT_KO[p], n(p)) + list;
  }).join("");
  showMenu(anchor, `<div class="menu-title">분류로 골라 보기</div>${radio("", "전체", total)}${groups}
    <div class="hint">하위 분류를 여러 개 고르면 그중 하나라도 붙은 사진을 보여 줍니다.</div>
    <a href="#/classes" data-act="menu-close">하위 분류 만들기·관리…</a>`, {});
  const m = $("menu");
  m.onchange = (e) => {
    const t = e.target;
    if (t.name === "fc") { S.cat = t.value; S.tags = []; m.querySelectorAll("[data-tag]").forEach((x) => { x.checked = false; }); }
    else if (t.dataset.tag) {
      S.tags = [...m.querySelectorAll("[data-tag]:checked")].map((x) => x.dataset.tag);
      if (S.tags.length) { S.cat = ""; m.querySelector('input[name="fc"][value=""]').checked = true; }
    }
    renderClassButton();
    loadDays();
  };
}

// ── 크게 보기 정보 패널의 분류 ─────────────────────────────

function classEditor(d) {
  const box = el("div", "class-edit");
  const seg = el("div", "seg");
  for (const c of ["personal", "work"]) {
    const b = el("button", `c-${c}` + (d.category === c ? " on" : ""), CAT_KO[c]);
    b.onclick = () => lbApply(d, { action: "set_category", category: c });
    seg.append(b);
  }
  box.append(seg);
  const mine = new Set(d.tags.map((t) => t.id));
  const list = C.tags.filter((t) => t.parent === d.category);
  const chips = el("div", `chips c-${d.category}`);
  for (const t of list) {
    const b = el("button", "chip-btn" + (mine.has(t.id) ? " on" : ""), t.name);
    b.title = mine.has(t.id) ? "누르면 뺌" : "누르면 붙임";
    b.onclick = () => lbApply(d, { action: mine.has(t.id) ? "remove_tag" : "add_tag", tag: t.id });
    chips.append(b);
  }
  if (!list.length) chips.append(el("span", "muted small", `${CAT_KO[d.category]} 하위 분류 없음`));
  const add = el("a", "small", "관리…");
  add.href = "#/classes";
  add.onclick = () => closeLightbox();
  chips.append(add);
  box.append(chips);
  return box;
}

async function lbApply(d, body) {
  try {
    if (await applyClass(body, [d.id])) await afterClassChange();
  } catch (e) { toast(e.message); }
}

// ── 내보내기 ────────────────────────────────────────────

const EX = { dest: localStorage.getItem("export-dest") || "", check: null, sel: null, n: 0 };

async function openExport() {
  EX.sel = selPayload();
  EX.n = C.sel.size;
  EX.check = null;
  renderExport();
  if (EX.dest) exportCheck().catch((e) => toast(e.message));
}

function renderExport() {
  const c = EX.check;
  let info = `<p class="hint">받는 폴더를 고르면 개수·용량·남은 공간을 확인합니다.</p>`;
  if (c) {
    const off = Object.entries(c.offline).map(([k, v]) => `${esc(k)} ${fmtNum(v)}개`).join(", ");
    info = c.error ? `<div class="verdict bad">${esc(c.error)}</div>` : `
      <div class="verdict ${c.enough ? "ok" : "bad"}">${fmtNum(c.files)}개 · ${fmtSize(c.bytes)}
        ${c.free != null ? ` (남은 공간 ${fmtSize(c.free)})` : ""}${c.enough ? "" : " — 공간이 모자랍니다"}</div>
      ${off ? `<div class="verdict warn">드라이브 연결 필요 — 이번에는 건너뜀: ${off}</div>` : ""}`;
  }
  const can = c && !c.error && c.enough && c.files > 0;
  openModal(`<h2>내보내기 <small>${fmtNum(EX.n)}개 고름</small></h2>
    <p class="hint">고른 사진·동영상을 지정한 폴더로 <b>복사</b>합니다. 보관 드라이브의 파일은 그대로 있습니다.
      이름은 보관된 이름 그대로(예: 2026-12-02_140312.jpg)이고, 받는 폴더에 같은 이름이 있으면 덮어쓰지 않고 _001을 붙입니다.</p>
    <div class="row"><input id="ex-dest" class="grow path" placeholder="받는 폴더 (예: C:\\Users\\…\\Desktop\\강의자료)" value="${esc(EX.dest)}">
      <button data-act="ex-pick">폴더 선택…</button><button data-act="ex-check">확인</button></div>
    ${info}
    <div class="actions"><button class="primary" data-act="ex-start" ${can ? "" : "disabled"}>내보내기 시작</button>
      <button data-act="modal-close">닫기</button></div>`, {
    "ex-pick": async () => {
      const r = await post("/api/pick-folder", { title: "내보낼 폴더 선택" });
      if (r.path) { EX.dest = r.path; await exportCheck(); }
    },
    "ex-check": () => { EX.dest = $("ex-dest").value.trim(); return exportCheck(); },
    "ex-start": startExport,
  }, "export");
}

async function exportCheck() {
  localStorage.setItem("export-dest", EX.dest);
  EX.check = await post("/api/export/check", { sel: EX.sel, dest: EX.dest });
  renderExport();
}

async function startExport() {
  const t = await post("/api/tasks/export", { sel: EX.sel, dest: EX.dest });
  C.exportTask = t.id;
  exportLoop(t.id).catch((e) => toast(e.message));
}

async function exportLoop(id) {
  if (C.exportLooping) return;
  C.exportLooping = true;
  try { await exportPoll(id); } finally { C.exportLooping = false; }
}

async function exportPoll(id) {
  for (;;) {
    const t = (await getJSON("/api/task")).task;
    if (!t || t.id !== id) return;
    const running = t.status === "running" || t.status === "paused";
    if (running) {
      const pct = t.bytes_total ? Math.round((t.bytes_done / t.bytes_total) * 100) : 0;
      const html = `<h2>내보내는 중…</h2>
        <div class="bar big"><div style="width:${pct}%"></div></div>
        <div class="pg-nums"><span>${fmtNum(t.done)} / ${fmtNum(t.total)}개</span><span>${pct}%</span>
          ${t.eta != null ? `<span>남은 시간 약 ${fmtEta(t.eta)}</span>` : ""}</div>
        <div class="pg-current path">${esc(t.current || "")}</div>
        <div class="actions"><button data-act="ex-cancel">멈추기</button><button data-act="modal-close">창 닫기 (계속 진행)</button></div>`;
      if ($("modal").hidden) { await sleep(TASK_MS); continue; }  // 창을 닫아도 작업은 계속 (위쪽 막대에 진행 표시)
      const box = $("modal").querySelector(".modal-box");
      if (box && box.dataset.ex === "run") {
        box.querySelector(".bar > div").style.width = pct + "%";
        box.querySelector(".pg-nums").innerHTML = html.match(/<div class="pg-nums">([\s\S]*?)<\/div>/)[1];
        box.querySelector(".pg-current").textContent = t.current || "";
      } else {
        openModal(html, { "ex-cancel": () => post("/api/task/cancel") }, "export");
        $("modal").querySelector(".modal-box").dataset.ex = "run";
      }
      await sleep(TASK_MS);
      continue;
    }
    C.exportTask = null;
    exportResult(t);
    return;
  }
}

function exportResult(t) {
  const r = t.result;
  if (t.status === "error" || !r) {
    openModal(`<h2>내보내기를 하지 못했습니다</h2><div class="verdict bad">${esc(t.error || "취소됨")}</div>
      <div class="actions"><button data-act="modal-close">닫기</button></div>`);
    return;
  }
  const off = Object.entries(r.offline || {}).map(([k, v]) => `${esc(k)} ${fmtNum(v)}개`).join(", ");
  const errs = r.errors.length ? `<details open><summary>복사하지 못한 파일 ${fmtNum(r.errors.length)}개</summary>
    <ul class="plain small">${r.errors.map((e) => `<li>${esc(e.name)} — ${esc(e.why)}</li>`).join("")}</ul></details>` : "";
  openModal(`<h2 class="${r.errors.length ? "warn" : "ok"}">${t.status === "cancelled" || r.stopped ? "내보내기를 멈췄습니다" : "내보내기 완료"}</h2>
    <div class="stats"><div class="stat ok"><b>${fmtNum(r.copied)}</b><small>복사함 (${fmtSize(r.bytes)})</small></div>
      ${r.remaining ? `<div class="stat warn"><b>${fmtNum(r.remaining)}</b><small>남음</small></div>` : ""}</div>
    ${off ? `<div class="verdict warn">드라이브가 연결되지 않아 건너뜀: ${off}</div>` : ""}${errs}
    <p class="path">${esc(r.dest)}</p>
    <div class="actions"><button data-act="modal-close" autofocus>닫기</button></div>`);
}

// ── 날짜이동 (고른 사진의 촬영일시 고치기) ──────────────────────
// 보관 드라이브 안에서 새 날짜 폴더·이름으로 옮긴다(내용 그대로). 실행 전에 미리 보여 주고, 되돌리기로 취소할 수 있다.

const RD = { sel: null, n: 0, mode: "shift", shift: { years: 0, months: 0, days: 0, hours: 0, minutes: 0 },
  day: "", pv: null, token: 0, timer: null, running: false };
const RD_MODES = [
  ["shift", "시간 옮기기", "카메라 시계가 틀렸을 때. 고른 사진끼리의 순서와 간격은 그대로입니다. 앞당기려면 숫자 앞에 -를 붙입니다."],
  ["set", "날짜 지정", "고른 사진을 모두 이 날짜로 옮깁니다. 각 사진의 시각(시분초)은 그대로 두어 순서가 유지됩니다."],
  ["unknown", "날짜 미확인으로", "날짜가 확실히 틀린 사진을 '_미확인날짜' 폴더로 옮깁니다. 나중에 날짜를 지정할 수 있습니다."],
  ["original", "처음 날짜로", "직접 고치기 전, 처음 사진 정보에서 읽은 날짜로 되돌립니다."],
];
const RD_UNITS = [["years", "년"], ["months", "개월"], ["days", "일"], ["hours", "시간"], ["minutes", "분"]];

function openRedate() {
  RD.sel = selPayload();
  RD.n = C.sel.size;
  RD.pv = null;
  renderRedate();
  redatePreview();
}

function rdBody() {
  return { sel: RD.sel, mode: RD.mode, shift: RD.mode === "shift" ? RD.shift : null, day: RD.mode === "set" ? RD.day : null };
}

function renderRedate() {
  const modes = RD_MODES.map(([k, label]) => `<label class="pick"><input type="radio" name="rd-mode" value="${k}"
    ${RD.mode === k ? "checked" : ""}> ${label}</label>`).join("");
  const hint = RD_MODES.find((m) => m[0] === RD.mode)[2];
  let inputs = "";
  if (RD.mode === "shift") {
    inputs = `<div class="rd-shift">${RD_UNITS.map(([k, u]) => `<label><input type="number" data-unit="${k}" value="${RD.shift[k] || ""}"
      placeholder="0" step="1"> ${u}</label>`).join("")}</div>`;
  } else if (RD.mode === "set") {
    inputs = `<div class="row"><input id="rd-day" type="date" value="${esc(RD.day)}" min="1900-01-01"></div>`;
  }
  openModal(`<h2>날짜이동 <small>${fmtNum(RD.n)}개 고름</small></h2>
    <div class="rd-modes">${modes}</div>
    <p class="hint">${hint}</p>
    ${inputs}
    <div id="rd-pv" class="rd-pv"></div>
    <p class="hint small">보관 드라이브 안에서 새 날짜 폴더·이름으로 파일을 옮깁니다. 파일 내용과 원본 드라이브는 그대로이고,
      백업 사본은 다음 백업 때 함께 옮겨집니다. 실행한 뒤에도 위쪽 <b>↶ 되돌리기</b>로 취소할 수 있습니다.</p>
    <div class="actions"><button class="primary" data-act="rd-run" disabled>날짜이동 실행</button>
      <button data-act="modal-close">취소</button></div>`, { "rd-run": redateRun }, "redate");
  const box = $("modal").querySelector(".modal-box");
  box.onchange = (e) => {
    if (e.target.name === "rd-mode") { RD.mode = e.target.value; renderRedate(); redatePreview(); }
  };
  box.oninput = (e) => {
    const t = e.target;
    if (t.dataset.unit) RD.shift[t.dataset.unit] = parseInt(t.value, 10) || 0;
    else if (t.id === "rd-day") RD.day = t.value;
    else return;
    clearTimeout(RD.timer);
    RD.timer = setTimeout(redatePreview, 300);
  };
  showRedatePreview();
  (box.querySelector("[data-unit], #rd-day") || box.querySelector("[data-act=rd-run]")).focus();
}

async function redatePreview() {
  const token = ++RD.token;
  RD.pv = null;
  if ((RD.mode === "shift" && !RD_UNITS.some(([k]) => RD.shift[k])) || (RD.mode === "set" && !RD.day)) {
    showRedatePreview(RD.mode === "set" ? "날짜를 고르세요." : "옮길 시간을 넣으세요.");
    return;
  }
  showRedatePreview("확인 중…");
  try {
    const pv = await post("/api/redate/preview", rdBody());
    if (token !== RD.token) return;
    RD.pv = pv;
    showRedatePreview();
  } catch (e) {
    if (token === RD.token) showRedatePreview(e.message, true);
  }
}

const rdDay = (s) => s || "날짜 미확인";
const rdRange = (r) => (!r ? "" : r[0] === r[1] ? rdDay(r[0]) : `${rdDay(r[0])} ~ ${rdDay(r[1])}`);

function showRedatePreview(msg, bad) {
  const box = $("rd-pv"), btn = $("modal").querySelector('[data-act="rd-run"]');
  if (!box) return;
  const p = RD.pv;
  btn.disabled = !(p && p.changes && !p.bad_range) || RD.running;
  if (!p) { box.innerHTML = msg ? `<div class="verdict ${bad ? "bad" : ""}">${esc(msg)}</div>` : ""; return; }
  const lines = [];
  if (p.bad_range) lines.push(`<div class="verdict bad">${fmtNum(p.bad_range)}개가 1900년 이전이나 미래 날짜가 됩니다. 값을 다시 확인해 주세요.</div>`);
  if (p.changes) {
    const to = p.to_range ? rdRange(p.to_range) : "";
    const unk = p.to_unknown ? `${to ? " · " : ""}날짜 미확인 ${fmtNum(p.to_unknown)}개` : "";
    lines.push(`<div class="verdict ok"><b>${fmtNum(p.changes)}개</b>가 바뀝니다${p.from_range ? `: ${esc(rdRange(p.from_range))}` : ""}
      → ${esc(to)}${esc(unk)}</div>`);
    lines.push(`<table class="rd-ex"><tbody>${p.examples.map((x) => `<tr><td class="path">${esc(x.name)}</td>
      <td>${esc(rdDay(x.from))}</td><td>→</td><td><b>${esc(rdDay(x.to))}</b></td></tr>`).join("")}
      ${p.changes > p.examples.length ? `<tr><td colspan="4" class="muted">… 외 ${fmtNum(p.changes - p.examples.length)}개</td></tr>` : ""}</tbody></table>`);
  } else if (!p.bad_range) {
    lines.push(`<div class="verdict">바뀌는 사진이 없습니다.</div>`);
  }
  const notes = [];
  if (p.unchanged) notes.push(`이미 그 날짜 ${fmtNum(p.unchanged)}개`);
  if (p.skipped_unknown) notes.push(`날짜 미확인이라 옮길 기준이 없는 사진 ${fmtNum(p.skipped_unknown)}개는 건너뜀 ('날짜 지정'을 쓰세요)`);
  if (p.skipped_original) notes.push(`직접 고친 적이 없는 사진 ${fmtNum(p.skipped_original)}개는 그대로`);
  if (notes.length) lines.push(`<div class="hint">${notes.map(esc).join(" · ")}</div>`);
  const off = Object.entries(p.offline || {}).map(([k, v]) => `${esc(k)} ${fmtNum(v)}개`).join(", ");
  if (off) lines.push(`<div class="verdict warn">드라이브 연결 필요 — 이번에는 건너뜀: ${off}</div>`);
  box.innerHTML = lines.join("");
}

async function redateRun(btn) {
  btn.disabled = true;
  RD.running = true;
  try {
    let t;
    try {
      t = await post("/api/tasks/redate", rdBody());
    } catch (e) {
      RD.running = false;
      showRedatePreview();
      throw e;
    }
    const done = await waitTaskModal(t.id, "날짜를 옮기는 중…");
    redateDone(done);
  } finally {
    RD.running = false;
  }
}

// 작업이 끝날 때까지 대화 상자에 진행률을 보여 준다 (날짜이동·되돌리기). 끝난 작업을 돌려준다.
async function waitTaskModal(id, title) {
  let shown = false;
  for (;;) {
    const t = (await getJSON("/api/task")).task;
    if (!t || t.id !== id) return null;
    if (t.status !== "running" && t.status !== "paused") return t;
    const pct = t.total ? Math.round((t.done / t.total) * 100) : 0;
    if (!shown) {
      openModal(`<h2>${esc(title)}</h2><div class="bar big"><div style="width:${pct}%"></div></div>
        <div class="pg-nums"></div><div class="pg-current path"></div>
        <div class="actions"><button data-act="rd-stop">멈추기</button></div>`, { "rd-stop": () => post("/api/task/cancel") }, "redate");
      shown = true;
    }
    const box = $("modal").querySelector(".modal-box");
    if (box) {
      box.querySelector(".bar > div").style.width = pct + "%";
      box.querySelector(".pg-nums").textContent = `${fmtNum(t.done)} / ${fmtNum(t.total)}개`;
      box.querySelector(".pg-current").textContent = t.current || "";
    }
    await sleep(TASK_MS / 2);
  }
}

async function redateDone(t) {
  const r = t && t.result;
  if (!t || t.status === "error" || !r) {
    openModal(`<h2>날짜이동을 하지 못했습니다</h2><div class="verdict bad">${esc((t && t.error) || "취소됨")}</div>
      <div class="actions"><button data-act="modal-close">닫기</button></div>`);
  } else if (r.errors.length || r.stopped) {
    const errs = r.errors.map((e) => `<li>${esc(e.name)} — ${esc(e.why)}</li>`).join("");
    openModal(`<h2 class="warn">${r.stopped ? "날짜이동을 멈췄습니다" : "일부를 옮기지 못했습니다"}</h2>
      <div class="stats"><div class="stat ok"><b>${fmtNum(r.moved + r.updated)}</b><small>바꿈</small></div>
        <div class="stat warn"><b>${fmtNum(r.files - r.moved - r.updated)}</b><small>못 바꿈</small></div></div>
      ${errs ? `<ul class="plain small">${errs}</ul>` : ""}
      <p class="hint">바꾼 것은 위쪽 ↶ 되돌리기로 취소할 수 있습니다.</p>
      <div class="actions"><button data-act="modal-close" autofocus>닫기</button></div>`);
  } else {
    closeModal();
    toastUndo(`${r.label}${r.recovered ? ` · 지난번에 끊긴 날짜이동 ${fmtNum(r.recovered)}개도 정리했습니다` : ""}`);
  }
  clearSel();
  await refreshUndo();
  await loadDays(true, false);
}

async function refreshUndo() {
  try { setUndo((await getJSON("/api/undo")).undo); } catch (e) { /* 다음 상태 확인 때 맞춰짐 */ }
}

// ── 분류 관리 화면 (#/classes) ─────────────────────────────

const CM = { renaming: null };

function buildClasses() {
  $("view-classes").innerHTML = `<div class="page-inner">
    <h1>분류</h1>
    <p class="lead">사진마다 <b>개인</b> 또는 <b>업무</b> 하나와, 그 아래 <b>하위 분류</b>(예: 업무 › 강의·연구)를 여러 개 붙일 수 있습니다.
      분류는 표시일 뿐이라 바꿔도 사진 파일과 폴더는 그대로입니다. 새로 가져온 사진은 모두 '개인'으로 들어옵니다.</p>
    <div id="cl-cols" class="cl-cols"></div>
    <div class="card"><h2>타임라인에서 분류하는 방법</h2><ul class="plain">
      <li>사진 왼쪽 위의 동그라미를 누르거나 <b>Ctrl+클릭</b>으로 여러 장을 고릅니다. <b>Shift+클릭</b>은 그 사이 전체,
        날짜 머리글의 동그라미는 그날 전체, 왼쪽 연·월 막대의 동그라미는 그 달 전체를 고릅니다. <b>Ctrl+A</b>는 지금 보이는 목록 전체.</li>
      <li>아래쪽에 나오는 막대에서 <b>[개인용 ▾]</b> 또는 <b>[업무용 ▾]</b>을 누르면 하위 분류 목록이 나옵니다.
        붙일 것은 체크, 뺄 것은 체크 해제하고 <b>[적용]</b>을 누릅니다. 아무것도 체크하지 않고 적용하면 상위 분류만 바뀝니다.
        목록에서 바로 새 하위 분류를 만들 수도 있습니다.</li>
      <li>반쯤 표시(▣)는 고른 사진 중 일부에만 붙어 있다는 뜻입니다. 그대로 두면 바꾸지 않고, 누를 때마다 모두 → 없음 → 그대로 순서로 바뀝니다.</li>
      <li>개인용 사진을 업무용으로(또는 반대로) 바꾸면 원래 붙어 있던 하위 분류는 빠집니다 — 적용 전에 목록 아래에 미리 보여 줍니다.</li>
      <li>잘못 바꿨으면 위쪽의 <b>↶ 되돌리기</b>(Ctrl+Z)로 바로 직전 것부터 차례로 취소합니다(최근 20번, 프로그램을 끄면 기록이 비워짐).</li>
      <li>크게 보기의 '정보' 패널에서도 한 장씩 바꿀 수 있습니다. 위쪽 '분류' 단추로 분류별로 골라 볼 수 있습니다.</li></ul></div>
  </div>`;
  bindActs($("view-classes"), {
    "cl-add": async (b) => {
      const input = $("cl-new-" + b.dataset.parent);
      const r = await post("/api/tags", { parent: b.dataset.parent, name: input.value });
      setUndo(r.undo);
      input.value = "";
      await loadClasses();
    },
    "cl-rename": (b) => { CM.renaming = b.dataset.tag; renderClasses(); $("cl-rn")?.focus(); },
    "cl-rename-no": () => { CM.renaming = null; renderClasses(); },
    "cl-rename-save": async (b) => {
      const r = await post(`/api/tags/${b.dataset.tag}/rename`, { name: $("cl-rn").value });
      CM.renaming = null;
      setUndo(r.undo);
      await loadClasses();
    },
    "cl-delete": async (b) => {
      const t = tagById(b.dataset.tag);
      const ok = await confirmBox(`'${tagLabel(t)}' 지우기`,
        `이 하위 분류 표시만 없어집니다. 붙어 있던 사진 ${fmtNum(t.n)}개는 그대로이고 상위 분류(${CAT_KO[t.parent]})도 유지됩니다.<br>
         바로 '되돌리기'로 취소할 수 있습니다.`, "지우기", true);
      if (!ok) return;
      const r = await post(`/api/tags/${t.id}/delete`);
      setUndo(r.undo);
      await loadClasses();
      if (S.tags.includes(t.id)) loadDays();
    },
    "cl-show": (b) => {
      S.cat = b.dataset.cat || ""; S.tags = b.dataset.tag ? [b.dataset.tag] : [];
      renderClassButton();
      location.hash = "#/";
      loadDays();
    },
  });
  $("view-classes").addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    if (e.target.id === "cl-rn") document.querySelector('[data-act="cl-rename-save"]')?.click();
    else if (e.target.id?.startsWith("cl-new-")) e.target.nextElementSibling?.click();
  });
}

function renderClasses() {
  const box = $("cl-cols");
  if (!box) return;
  box.innerHTML = ["personal", "work"].map((p) => {
    const cat = C.cats.find((c) => c.id === p) || { n: 0 };
    const rows = C.tags.filter((t) => t.parent === p).map((t) => CM.renaming === t.id
      ? `<li><input id="cl-rn" value="${esc(t.name)}" maxlength="30">
          <button class="small primary" data-act="cl-rename-save" data-tag="${t.id}">저장</button>
          <button class="small" data-act="cl-rename-no">취소</button></li>`
      : `<li><a data-act="cl-show" data-tag="${t.id}" title="타임라인에서 보기">${esc(t.name)}</a> <small>${fmtNum(t.n)}개</small>
          <span class="li-acts"><button class="small" data-act="cl-rename" data-tag="${t.id}">이름 바꾸기</button>
          <button class="small" data-act="cl-delete" data-tag="${t.id}">지우기</button></span></li>`).join("");
    return `<div class="card c-${p}"><h2><a data-act="cl-show" data-cat="${p}" title="타임라인에서 보기">${CAT_KO[p]}</a>
        <small>${fmtNum(cat.n)}개</small></h2>
      <ul class="tag-list">${rows || `<li class="muted">하위 분류가 아직 없습니다.</li>`}</ul>
      <div class="row"><input id="cl-new-${p}" class="grow" maxlength="30" placeholder="새 하위 분류 이름 (30자 이하)">
        <button data-act="cl-add" data-parent="${p}">만들기</button></div></div>`;
  }).join("");
}

function enterClasses() {
  renderClasses();
  loadClasses().catch((e) => toast(e.message));
}

// ── 연결 ────────────────────────────────────────────────

function onClassStatus(st) {
  if ((st.undo || null) !== C.undo) setUndo(st.undo);
  if (st.task && st.task.kind === "export" && C.exportTask === null && (st.task.status === "running" || st.task.status === "paused")) {
    C.exportTask = st.task.id;  // 다른 창에서 시작했거나 화면을 다시 연 경우
  }
}

function initClassify() {
  buildClasses();
  bindActs($("modal"), MH);
  bindActs($("menu"), MENU);
  $("modal").addEventListener("mousedown", (e) => { if (e.target.id === "modal" && !C.exportTask && !RD.running) closeModal(); });
  document.addEventListener("mousedown", (e) => {
    if (!$("menu").hidden && !e.target.closest("#menu") && !e.target.closest("[data-menu]")) hideMenu();
  });
  bindActs($("selbar"), {
    "sb-cat": (b) => openClassPanel(b, b.dataset.cat),
    "sb-export": () => openExport(),
    "sb-redate": () => openRedate(),
    "sb-all": () => selectAll(),
    "sb-clear": () => clearSel(),
  });
  $("f-class").onclick = (e) => {
    if (!$("menu").hidden) { hideMenu(); return; }
    loadClasses().then(() => classPopover(e.target)).catch((err) => toast(err.message));
  };
  $("undo-btn").onclick = () => doUndo().catch((e) => toast(e.message));
  $("job").addEventListener("click", () => {
    if (C.exportTask !== null) { $("modal").hidden = false; exportLoop(C.exportTask).catch(() => {}); }
  });
  document.addEventListener("keydown", (e) => {
    const typing = e.target instanceof Element && e.target.closest("input, textarea, select");
    if (!$("modal").hidden) { if (e.key === "Escape" && !C.exportTask && !RD.running) closeModal(); return; }
    if (!$("menu").hidden && e.key === "Escape") { hideMenu(); return; }
    if (typing) return;
    if ((e.ctrlKey || e.metaKey) && (e.key === "z" || e.key === "Z" || e.key === "ㅋ")) {
      e.preventDefault();
      doUndo().catch((err) => toast(err.message));
    } else if (UI.view === "timeline" && $("lightbox").hidden) {
      if ((e.ctrlKey || e.metaKey) && (e.key === "a" || e.key === "A" || e.key === "ㅁ")) { e.preventDefault(); selectAll(); }
      else if (e.key === "Escape" && C.sel.size) { hideMenu(); clearSel(); }
    }
  });
  return loadClasses();
}
