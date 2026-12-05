"use strict";
// PhotoArchive 타임라인 화면 (PRD F7). 빌드 도구 없는 순수 JS.
//
// 가상 스크롤: /api/days(날짜별 개수)로 전체 높이와 칸 위치를 먼저 계산하고,
// 화면에 보이는 칸만 그린다. 항목 정보는 /api/items에서 200개씩 필요할 때만 받아 온다.

const PAGE = 200;        // 한 번에 받아오는 항목 수
const TARGET = 168;      // 칸 크기 목표(px)
const GAP = 4;
const PAD = 12;          // 좌우 여백
const HEAD = 42;         // 날짜 머리줄 높이
const SECTION_GAP = 10;
const BUFFER = 700;      // 화면 위아래로 미리 그려 둘 높이
const POLL_MS = 4000;    // 드라이브 연결·썸네일 진행 확인 주기
const WEEK = ["일", "월", "화", "수", "목", "금", "토"];
const SOURCE_KO = {
  exif: "사진 정보(EXIF)", video_meta: "동영상 정보", filename: "파일 이름",
  mtime: "파일 수정일(추정)", unknown: "알 수 없음", manual: "직접 수정",
};

const $ = (id) => document.getElementById(id);
const scroller = $("scroller");
const canvas = $("canvas");

const S = {
  order: localStorage.getItem("order") || "asc", type: "", drive: "", review: false, unbacked: false,
  cat: "", tags: [],     // 분류 필터 (classify.js)
  days: [], sections: [], total: 0, cols: 2, tile: TARGET,
  pages: new Map(),      // 페이지 번호 → 항목 배열 (null이면 받아오는 중)
  gen: 0,                // 조건이 바뀌면 1씩 → 늦게 도착한 예전 응답은 버림
  drives: new Map(),     // drive_id → {label, connected, role, ...}
  version: null, thumbsDone: -1,
  nodes: new Map(),      // 그려 둔 칸·머리줄
  missing: new Set(),    // 썸네일이 아직 없는 칸 (만들어지면 다시 시도)
  monthLinks: [], currentYm: null,
  pinnedYm: null,        // 막대에서 누른 달 (목록 끝이라 맨 위로 못 올라가도 그 달을 강조)
};

// ── 도움 함수 ────────────────────────────────────────────

const fmtNum = (n) => Number(n).toLocaleString("ko-KR");
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

function fmtDur(sec) {
  const s = Math.round(sec);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  return (h ? `${h}:${String(m).padStart(2, "0")}` : m) + ":" + String(x).padStart(2, "0");
}
function fmtSize(b) {
  if (b == null) return null;
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (b >= 1024 && i < units.length - 1) { b /= 1024; i++; }
  return (i ? b.toFixed(1) : b) + units[i];
}
function dayLabel(day) {
  if (!day) return "날짜 미확인";
  const [y, m, d] = day.split("-").map(Number);
  return `${y}년 ${m}월 ${d}일 (${WEEK[new Date(y, m - 1, d).getDay()]})`;
}
const fmtDateTime = (t) => (t ? `${dayLabel(t.slice(0, 10))} ${t.slice(11, 19)}` : null);

function query(extra = {}) {
  const p = new URLSearchParams({ order: S.order, ...extra });
  if (S.type) p.set("type", S.type);
  if (S.review) p.set("review", "true");
  if (S.unbacked) p.set("unbacked", "true");
  if (S.drive) p.set("drive", S.drive);
  if (S.cat) p.set("cat", S.cat);
  if (S.tags.length) p.set("tags", S.tags.join(","));
  return p.toString();
}

async function getJSON(url) {
  const r = await fetch(url);
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || r.statusText);
  return body;
}
async function post(url, data = {}) {
  const r = await fetch(url, {
    method: "POST",
    headers: { "X-PhotoArchive": "1", "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(errorText(body.detail) || r.statusText);
  return body;
}
// 서버 오류 설명: 문자열이거나, 입력 검사 실패면 목록
function errorText(detail) {
  if (Array.isArray(detail)) return detail.map((d) => d.msg).join(", ");
  return detail;
}

let toastTimer = null;
function toast(text) {
  const n = $("notice");
  n.textContent = text;
  n.hidden = false;
  n.dataset.toast = "1";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { if (n.dataset.toast) { n.hidden = true; delete n.dataset.toast; } }, 5000);
}

// ── 배치 계산 (가상 스크롤) ──────────────────────────────

function layout() {
  const w = Math.max(200, scroller.clientWidth - PAD * 2);
  S.cols = Math.max(2, Math.floor((w + GAP) / (TARGET + GAP)));
  S.tile = (w - GAP * (S.cols - 1)) / S.cols;
  const step = S.tile + GAP;
  let top = 8, start = 0;
  S.sections = S.days.map((d) => {
    const rows = Math.ceil(d.n / S.cols);
    const s = { day: d.day, n: d.n, start, top, body: top + HEAD, rows };
    top += HEAD + rows * step + SECTION_GAP;
    start += d.n;
    return s;
  });
  canvas.style.height = top + 24 + "px";
}

// y 위치에 있는(위쪽이 y 이하인 마지막) 날짜 구역 번호 — 이진 탐색
function sectionAt(y) {
  const a = S.sections;
  let lo = 0, hi = a.length - 1, ans = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (a[mid].top <= y) { ans = mid; lo = mid + 1; } else hi = mid - 1;
  }
  return ans;
}

function sectionOfIndex(idx) {
  const a = S.sections;
  let lo = 0, hi = a.length - 1, ans = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (a[mid].start <= idx) { ans = mid; lo = mid + 1; } else hi = mid - 1;
  }
  return a[ans];
}

function indexTop(idx) {
  const s = sectionOfIndex(idx);
  if (!s) return 0;
  const row = Math.floor((idx - s.start) / S.cols);
  return row === 0 ? s.top : s.body + row * (S.tile + GAP);
}

function firstVisibleIndex() {
  if (!S.sections.length) return 0;
  const y = scroller.scrollTop;
  const s = S.sections[sectionAt(y)];
  const row = Math.max(0, Math.floor((y - s.body) / (S.tile + GAP)));
  return Math.min(s.start + row * S.cols, s.start + s.n - 1);
}

// ── 그리기 ──────────────────────────────────────────────

let renderQueued = false;
function scheduleRender() {
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => { renderQueued = false; render(); });
}

function render() {
  const top = scroller.scrollTop - BUFFER;
  const bottom = scroller.scrollTop + scroller.clientHeight + BUFFER;
  const step = S.tile + GAP;
  const want = new Set();
  for (let k = sectionAt(Math.max(0, top)); k < S.sections.length; k++) {
    const s = S.sections[k];
    if (s.top > bottom) break;
    if (s.body + s.rows * step < top) continue;
    if (s.top + HEAD >= top) want.add(placeHead(s));
    const r0 = Math.max(0, Math.floor((top - s.body) / step));
    const r1 = Math.min(s.rows - 1, Math.floor((bottom - s.body) / step));
    for (let r = r0; r <= r1; r++) {
      for (let c = 0; c < S.cols; c++) {
        const i = r * S.cols + c;
        if (i >= s.n) break;
        want.add(placeTile(s.start + i, PAD + c * step, s.body + r * step));
      }
    }
  }
  for (const [key, el] of S.nodes) {
    if (!want.has(key)) { el.remove(); S.nodes.delete(key); }
  }
  highlightMonth();
}

function placeHead(s) {
  const key = "h" + s.start;
  let el = S.nodes.get(key);
  if (!el) {
    el = document.createElement("div");
    el.className = "day-head";
    el.dataset.start = s.start;
    el.dataset.end = s.start + s.n;
    el.innerHTML = `<button class="tick" type="button" title="이 날짜 전체 고르기"></button>${esc(dayLabel(s.day))} <small>${fmtNum(s.n)}개</small>`;
    canvas.appendChild(el);
    S.nodes.set(key, el);
  }
  el.classList.toggle("on", C.sel.covers(s.start, s.start + s.n));
  el.style.top = s.top + "px";
  el.style.height = HEAD + "px";
  return key;
}

function placeTile(idx, x, y) {
  const key = "t" + idx;
  let el = S.nodes.get(key);
  if (!el) {
    el = document.createElement("div");
    el.className = "tile";
    el.dataset.idx = idx;
    canvas.appendChild(el);
    S.nodes.set(key, el);
  }
  el.style.cssText = `left:${x}px;top:${y}px;width:${S.tile}px;height:${S.tile}px`;
  el.classList.toggle("sel", C.sel.has(idx));
  if (!el.dataset.id) {
    const it = itemAt(idx);
    if (it) fillTile(el, it, idx);
  }
  return key;
}

function badge(el, cls, text) {
  const b = document.createElement("span");
  b.className = "badge " + cls;
  b.textContent = text;
  el.appendChild(b);
}

function fillTile(el, it, idx) {
  const drive = S.drives.get(it.drive_id);
  const offline = drive && !drive.connected;
  el.dataset.id = it.id;
  el.classList.toggle("video", it.media_type === "video");
  el.classList.toggle("offline", !!offline);
  el.title = (fmtDateTime(it.taken_at) || "날짜 미확인") + (offline ? ` · ${drive.label} (연결 안 됨)` : "");
  const img = document.createElement("img");
  img.alt = "";
  img.draggable = false;
  img.decoding = "async";
  img.onerror = () => { el.classList.add("nothumb"); S.missing.add(idx); };
  img.src = "/thumb/" + it.id;
  el.appendChild(img);
  const tick = document.createElement("span");
  tick.className = "tick";
  tick.title = "고르기 (Ctrl+클릭)";
  el.appendChild(tick);
  if (it.category === "work") {
    const names = it.tags.map((id) => tagById(id)?.name).filter(Boolean);
    badge(el, "work", "업무");
    el.title += ` · 업무${names.length ? " › " + names.join(", ") : ""}`;
  } else if (it.tags.length) {
    el.title += " · 개인 › " + it.tags.map((id) => tagById(id)?.name).filter(Boolean).join(", ");
  }
  if (it.media_type === "video") badge(el, "dur", "▶ " + (it.duration_sec ? fmtDur(it.duration_sec) : ""));
  if (offline) badge(el, "drive", drive.label);
  if (it.date_source === "mtime" || it.date_source === "unknown") badge(el, "date", "날짜?");
}

function clearNodes() {
  for (const el of S.nodes.values()) el.remove();
  S.nodes.clear();
}

// 만들어진 썸네일 다시 불러오기
function retryMissing() {
  for (const idx of S.missing) {
    S.missing.delete(idx);
    const el = S.nodes.get("t" + idx);
    if (!el || !el.dataset.id) continue;
    el.classList.remove("nothumb");
    el.querySelector("img").src = `/thumb/${el.dataset.id}?r=${Date.now()}`;
  }
}

// ── 데이터 ──────────────────────────────────────────────

function itemAt(idx) {
  const p = Math.floor(idx / PAGE);
  const arr = S.pages.get(p);
  if (arr === undefined) loadPage(p);
  return arr ? arr[idx % PAGE] : null;
}

function loadPage(p) {
  S.pages.set(p, null);
  const gen = S.gen;
  return getJSON("/api/items?" + query({ offset: p * PAGE, limit: PAGE }))
    .then((d) => {
      if (gen !== S.gen) return null;
      S.pages.set(p, d.items);
      scheduleRender();
      return d.items;
    })
    .catch(() => { if (gen === S.gen) S.pages.delete(p); return null; });
}

async function itemAsync(idx) {
  const p = Math.floor(idx / PAGE);
  const arr = S.pages.get(p) || (await loadPage(p));
  return arr ? arr[idx % PAGE] : null;
}

// keepSel: 목록 모양(날짜별 개수)이 그대로면 고른 것을 유지한다 (분류만 바뀐 경우 등)
async function loadDays(keepPosition = false, keepSel = false) {
  const anchor = keepPosition ? firstVisibleIndex() : 0;
  const gen = ++S.gen;
  const data = await getJSON("/api/days?" + query());
  if (gen !== S.gen) return;
  if (!(keepSel && JSON.stringify(data.days) === JSON.stringify(S.days))) { C.sel.clear(); C.anchor = null; }
  S.days = data.days;
  S.total = data.total;
  S.pages.clear();
  S.missing.clear();
  clearNodes();
  layout();
  buildMonths();
  scroller.scrollTop = keepPosition && S.total ? indexTop(Math.min(anchor, S.total - 1)) : 0;
  $("summary").textContent = `${fmtNum(S.total)}개`;
  showEmpty();
  render();
  selChanged();
}

function showEmpty() {
  const e = $("empty");
  e.hidden = S.total > 0;
  if (S.total > 0) return;
  const filtered = S.type || S.review || S.unbacked || S.drive || S.cat || S.tags.length;
  const hasStorage = [...S.drives.values()].some((d) => d.role === "storage");
  e.innerHTML = filtered
    ? "조건에 맞는 항목이 없습니다."
    : hasStorage
      ? '아직 가져온 사진·동영상이 없습니다.<a class="btn primary" href="#/import">사진·동영상 가져오기</a>'
      : '등록된 보관 드라이브가 없습니다.<br>사진을 정리해 넣을 외장하드를 먼저 등록하세요.'
        + '<a class="btn primary" href="#/drives">보관 드라이브 등록하기</a>';
}

// ── 연·월 탐색 막대 ─────────────────────────────────────

function buildMonths() {
  const nav = $("months");
  nav.innerHTML = "";
  S.monthLinks = [];
  S.currentYm = null;
  S.pinnedYm = null;
  let year, last = null;
  for (const s of S.sections) {
    const ym = s.day ? s.day.slice(0, 7) : "unknown";
    if (last && last.ym === ym) {
      last.n += s.n;
      last.el.querySelector("small").textContent = fmtNum(last.n);
      continue;
    }
    const y = s.day ? s.day.slice(0, 4) + "년" : "기타";
    if (y !== year) {
      year = y;
      const h = document.createElement("div");
      h.className = "year";
      h.textContent = y;
      nav.appendChild(h);
    }
    const a = document.createElement("a");
    a.innerHTML = `<i class="mpick" title="이 달 전체 고르기"></i><span>${s.day ? Number(s.day.slice(5, 7)) + "월" : "날짜 미확인"}</span><small>${fmtNum(s.n)}</small>`;
    a.onclick = (e) => {
      if (e.target.closest(".mpick")) { monthPick(S.monthLinks.find((m) => m.el === a)); return; }
      S.pinnedYm = ym;
      scroller.scrollTop = s.top;
      highlightMonth();
    };
    nav.appendChild(a);
    last = { ym, n: s.n, el: a, top: s.top, start: s.start };
    S.monthLinks.push(last);
  }
}

function highlightMonth() {
  if (!S.sections.length) return;
  const y = scroller.scrollTop;
  const pinned = S.monthLinks.find((m) => m.ym === S.pinnedYm);
  let ym;
  if (pinned && pinned.top >= y - 1 && pinned.top < y + scroller.clientHeight) {
    ym = pinned.ym;
  } else {
    S.pinnedYm = null;
    const s = S.sections[sectionAt(y + HEAD)];
    ym = s.day ? s.day.slice(0, 7) : "unknown";
  }
  if (S.currentYm === ym) return;
  S.currentYm = ym;
  for (const m of S.monthLinks) m.el.classList.toggle("current", m.ym === ym);
  S.monthLinks.find((m) => m.ym === ym)?.el.scrollIntoView({ block: "nearest" });
}

// ── 드라이브 상태·썸네일 진행 (주기적으로 확인) ────────────

function applyStatus(st) {
  S.drives = new Map(st.drives.map((d) => [d.drive_id, d]));

  const box = $("drives");
  box.innerHTML = "";
  for (const d of st.drives) {
    const c = document.createElement("span");
    c.className = "chip" + (d.connected ? " on" : d.unresponsive ? " stuck" : "");
    c.title = `${d.role === "storage" ? "보관" : "백업"} 드라이브 · `
      + (d.connected ? "연결됨" : d.unresponsive ? "꽂혀 있지만 응답하지 않습니다. 케이블·전원·USB 포트를 확인하세요 (다시 응답하면 자동으로 연결됩니다)"
        : "연결 안 됨") + ` · ${fmtNum(d.files)}개`;
    c.innerHTML = `<span class="dot"></span>${esc(d.label)} <small>${d.connected ? "연결됨" : d.unresponsive ? "응답 없음" : "미연결"}</small>`
      + (d.active ? ' <span class="active">사용 중</span>' : "");
    box.appendChild(c);
  }

  const sel = $("f-drive");
  const storages = st.drives.filter((d) => d.role === "storage");
  sel.innerHTML = '<option value="">모든 보관 드라이브</option>'
    + storages.map((d) => `<option value="${esc(d.drive_id)}">${esc(d.label)}</option>`).join("");
  sel.value = S.drive;
  sel.hidden = storages.length < 2;

  const t = st.thumbs;
  $("job").textContent = jobText(st.task)
    || (t.running && t.total ? `썸네일 만드는 중 (${t.drive}) ${fmtNum(t.done)}/${fmtNum(t.total)}` : "");
  onStatus(st);  // screens.js: 알림 막대·화면 갱신
  onClassStatus(st);  // classify.js: 되돌리기 단추·내보내기 진행

  if (S.version !== null && st.version !== S.version) {
    S.version = st.version;
    loadDays(true);  // 드라이브를 꽂거나 빼서 목록이 바뀜
  } else {
    S.version = st.version;
    if (t.done !== S.thumbsDone) { S.thumbsDone = t.done; retryMissing(); }
  }
}

async function poll() {
  try {
    applyStatus(await getJSON("/api/status"));
  } catch {
    $("job").textContent = "프로그램과 연결이 끊겼습니다 (프로그램 창이 닫혔나요?)";
  }
  setTimeout(poll, POLL_MS);
}

// ── 크게 보기 ───────────────────────────────────────────

const LB = { idx: -1, token: 0, item: null, info: localStorage.getItem("lb-info") === "1" };

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function lbMessage(title, text, button) {
  const box = el("div", "lb-msg");
  box.append(el("b", null, title), el("div", null, text));
  if (button) box.append(button);
  return box;
}

function fadedThumb(id) {
  const im = el("img", "faded");
  im.src = "/thumb/" + id;
  im.onerror = () => im.remove();
  return im;
}

function openDefaultButton(d) {
  const b = el("button", null, "기본 플레이어로 열기");
  b.onclick = () => post("/api/open-default/" + d.id).catch((e) => toast(e.message));
  return b;
}

function cannotPlay(d) {
  return lbMessage("브라우저에서 재생할 수 없는 형식입니다", "Windows 기본 플레이어로 열어 보세요.", openDefaultButton(d));
}

function fillInfo(d) {
  const rows = [
    ["촬영일시", fmtDateTime(d.taken_at) || "알 수 없음"],
    ["날짜 출처", SOURCE_KO[d.date_source] || d.date_source, d.date_notes],
    ["원본 이름", d.original_name],
    ["카메라", d.camera],
    ["해상도", d.width && d.height ? `${d.width} × ${d.height}` : null],
    ["길이", d.duration_sec ? fmtDur(d.duration_sec) : null],
    ["용량", fmtSize(d.file_size)],
    ["보관 드라이브", `${d.drive_label} (${d.connected ? "연결됨" : "연결 안 됨"})`],
    ["보관 위치", d.rel_path],
    ["백업", d.backups.length ? d.backups.map((b) => `${b.label} (${b.at.slice(0, 10)})`).join(", ") : "아직 백업 안 됨"],
  ];
  const dl = el("dl");
  for (const [k, v, note] of rows) {
    if (v == null) continue;
    const dd = el("dd", null, v);
    if (note) dd.append(el("div", "note", note));
    dl.append(el("dt", null, k), dd);
  }
  $("lb-info").replaceChildren(el("h4", null, "분류"), classEditor(d), dl);
}

function setInfoVisible(on) {
  LB.info = on;
  localStorage.setItem("lb-info", on ? "1" : "0");
  $("lb-info").hidden = !on;
  $("lightbox").classList.toggle("with-info", on);
  $("lb-info-toggle").classList.toggle("on", on);  // [정보] 단추를 켜진 상태로 표시
}

function preload(idx) {
  const it = idx < S.total ? itemAt(idx) : null;
  if (it && it.media_type !== "video" && S.drives.get(it.drive_id)?.connected) new Image().src = "/view/" + it.id;
}

async function showAt(idx) {
  if (idx < 0 || idx >= S.total) return;
  LB.idx = idx;
  const token = ++LB.token;
  $("lb-prev").disabled = idx <= 0;
  $("lb-next").disabled = idx >= S.total - 1;
  const stage = $("lb-stage");
  try {
    const it = await itemAsync(idx);
    const d = await getJSON("/api/item/" + it.id);
    if (token !== LB.token) return;
    LB.item = d;
    $("lb-title").innerHTML = `<b>${esc(fmtDateTime(d.taken_at) || "날짜 미확인")}</b>${fmtNum(idx + 1)} / ${fmtNum(S.total)}`;
    $("lb-explorer").disabled = !d.connected;
    $("lb-default").disabled = !d.connected;
    fillInfo(d);
    stage.replaceChildren();
    if (!d.connected) {
      stage.append(fadedThumb(d.id), lbMessage(
        `${d.drive_label} 드라이브가 연결되어 있지 않습니다`,
        `크게 보거나 재생하려면 ${d.drive_label} 드라이브를 연결해 주세요. 연결하면 몇 초 안에 자동으로 인식됩니다.`));
    } else if (d.media_type === "video") {
      if (d.playable) {
        const v = el("video");
        v.controls = true;
        v.autoplay = true;
        v.poster = "/thumb/" + d.id;
        v.onerror = () => { if (token === LB.token) { v.remove(); stage.append(fadedThumb(d.id), cannotPlay(d)); } };
        v.src = "/media/" + d.id;
        stage.append(v);
      } else {
        stage.append(fadedThumb(d.id), cannotPlay(d));
      }
    } else {
      const im = el("img");
      im.onerror = () => {
        if (token === LB.token) stage.append(lbMessage("사진을 열 수 없습니다", "파일이 손상되었거나 지원하지 않는 형식입니다."));
      };
      im.src = "/view/" + d.id;
      stage.append(im);
    }
    preload(idx + 1);
  } catch (e) {
    if (token === LB.token) stage.replaceChildren(lbMessage("항목을 불러오지 못했습니다", e.message));
  }
}

function openLightbox(idx) {
  $("lightbox").hidden = false;
  setInfoVisible(LB.info);
  showAt(idx);
}

function closeLightbox() {
  $("lightbox").hidden = true;
  $("lb-stage").replaceChildren();  // 동영상 재생 멈춤
  if (LB.idx >= 0) {  // 마지막으로 본 항목이 격자에서 보이게
    const y = indexTop(LB.idx);
    if (y < scroller.scrollTop || y + S.tile > scroller.scrollTop + scroller.clientHeight) {
      scroller.scrollTop = Math.max(0, y - 80);
    }
  }
  LB.idx = -1;
  LB.token++;
  scroller.focus();
  if (C.dirty) { C.dirty = false; loadDays(true, !(S.cat || S.tags.length)); }
}

// ── 조작 연결 ───────────────────────────────────────────

function bindUI() {
  scroller.addEventListener("scroll", scheduleRender, { passive: true });
  canvas.addEventListener("click", (e) => {
    const t = e.target.closest(".tile");
    if (t) { if (!tileClick(e, Number(t.dataset.idx))) openLightbox(Number(t.dataset.idx)); return; }
    const h = e.target.closest(".day-head");
    if (h && e.target.closest(".tick")) headClick(h);
  });
  canvas.addEventListener("mousedown", (e) => { if (e.shiftKey) e.preventDefault(); });  // Shift+클릭 때 글자 선택 막기

  let lastWidth = 0;
  new ResizeObserver(() => {
    if (scroller.clientWidth === lastWidth) { scheduleRender(); return; }
    lastWidth = scroller.clientWidth;
    const anchor = firstVisibleIndex();
    layout();
    buildMonths();
    if (S.total) scroller.scrollTop = indexTop(anchor);
    render();
  }).observe(scroller);

  $("f-type").onchange = (e) => { S.type = e.target.value; loadDays(); };
  $("f-drive").onchange = (e) => { S.drive = e.target.value; loadDays(); };
  $("f-review").onchange = (e) => { S.review = e.target.checked; loadDays(); };
  $("f-unbacked").onchange = (e) => { S.unbacked = e.target.checked; loadDays(); };
  const orderBtn = $("f-order");
  const showOrder = () => { orderBtn.textContent = S.order === "asc" ? "오래된 순" : "최신 순"; };
  showOrder();
  orderBtn.onclick = () => {
    S.order = S.order === "asc" ? "desc" : "asc";
    localStorage.setItem("order", S.order);
    showOrder();
    loadDays();
  };

  $("lb-close").onclick = closeLightbox;
  $("lb-prev").onclick = () => showAt(LB.idx - 1);
  $("lb-next").onclick = () => showAt(LB.idx + 1);
  $("lb-info-toggle").onclick = () => setInfoVisible(!LB.info);
  $("lb-explorer").onclick = () => LB.item && post("/api/open-in-explorer/" + LB.item.id).catch((e) => toast(e.message));
  $("lb-default").onclick = () => LB.item && post("/api/open-default/" + LB.item.id).catch((e) => toast(e.message));

  document.addEventListener("keydown", (e) => {
    if ($("lightbox").hidden || !$("modal").hidden) return;
    if (e.key === "Escape") closeLightbox();
    else if (e.key === "ArrowLeft") { e.preventDefault(); showAt(LB.idx - 1); }
    else if (e.key === "ArrowRight") { e.preventDefault(); showAt(LB.idx + 1); }
    else if (e.key === "i" || e.key === "I" || e.key === "ㅑ") setInfoVisible(!LB.info);
  });
}

async function init() {
  bindUI();
  try {
    await initScreens();  // screens.js: 설정(기본 정렬)·화면 전환
    await initClassify().catch((e) => toast(e.message));  // classify.js: 분류 목록·고르기·되돌리기
    applyStatus(await getJSON("/api/status"));
    await loadDays();
  } catch (e) {
    toast("화면을 불러오지 못했습니다: " + e.message);
  }
  setTimeout(poll, POLL_MS);
}

document.addEventListener("DOMContentLoaded", init);  // screens.js까지 읽은 뒤 시작
