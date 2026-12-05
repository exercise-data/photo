/* PhotoArchive 관리 화면 (Phase 5): 가져오기 · 드라이브 · 설정 · 도움말, 위쪽 알림 막대.
   app.js의 도움 함수와 상태를 함께 쓴다: $, S, scroller, getJSON, post, toast, esc, fmtNum, fmtSize, SOURCE_KO,
   loadDays, applyStatus.  화면 전환은 주소의 # 뒤 (#/import, #/drives …)로 한다. */
"use strict";

const VIEWS = ["timeline", "import", "drives", "backup", "classes", "settings", "help"];
const TASK_MS = 700;  // 작업 진행 중 진행률 확인 주기
const KIND_KO = { survey: "기종 조사", preview: "미리보기", import: "가져오기", resume: "이어하기", export: "내보내기",
  backup: "백업", verify: "점검", restore: "되살리기", redate: "날짜이동" };
// 가져오기 화면이 보여 줄 작업 (내보내기·날짜이동은 classify.js, 백업·점검·되살리기는 backup.js가)
const importTask = (t) => (t && !["export", "backup", "verify", "restore", "redate"].includes(t.kind) ? t : null);
const PHASE_KO = { analyze: "파일 정보 읽는 중", check: "중복 확인 중", recheck: "직전 복사본 다시 확인 중", copy: "복사 중",
  backup: "백업 복사 중", verify: "파일 다시 읽는 중", restore: "되살리는 중", redate: "날짜 옮기는 중" };
const ROLE_KO = { storage: "보관", backup: "백업" };
const TOOL_INFO = {
  exiftool: ["ExifTool", "사진·동영상의 촬영일시·기종을 읽습니다 (꼭 필요)", "winget install --id OliverBetz.ExifTool --exact"],
  ffmpeg: ["FFmpeg", "동영상 썸네일을 만듭니다", "winget install --id Gyan.FFmpeg --exact"],
  ffprobe: ["ffprobe", "동영상 길이·해상도를 읽습니다 (FFmpeg와 함께 설치됨)", "winget install --id Gyan.FFmpeg --exact"],
};

const UI = {
  view: "timeline",
  status: null,            // 마지막 /api/status
  settings: null,
  unfinished: [],          // 끝나지 않은 가져오기 작업
  confirmDiscard: null,    // '버리기' 확인 중인 작업 번호
  task: null,              // 마지막으로 본 작업 상태
  taskLooping: false,
  confirmCancel: false,
  dismissed: 0,            // 이 번호까지의 작업 결과는 닫음 ('처음으로')
  sources: JSON.parse(sessionStorage.getItem("im-sources") || "[]"),
  drives: null, lowSpace: 0, drivesKey: "",
  renaming: null,          // 이름 바꾸는 중인 drive_id
  regPath: "", check: null, prompt: null,
  snoozed: new Set(JSON.parse(sessionStorage.getItem("snoozed") || "[]")),  // '나중에'를 누른 알림
};

// ── 도움 함수 ────────────────────────────────────────────

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const isRunning = (t) => !!t && (t.status === "running" || t.status === "paused");
const size = (b) => fmtSize(b) ?? "-";
const when = (iso) => (iso || "").slice(0, 16).replace("T", " ");

function fmtEta(sec) {
  if (sec < 60) return `${Math.max(1, Math.round(sec))}초`;
  const m = Math.round(sec / 60);
  return m < 60 ? `${m}분` : `${Math.floor(m / 60)}시간 ${m % 60}분`;
}
function fmtShift(min) {
  const a = Math.abs(min);
  return `${min > 0 ? "+" : "−"} ${Math.floor(a / 60)}시간` + (a % 60 ? ` ${a % 60}분` : "");
}
function setHTML(el, html) {  // 내용이 같으면 다시 그리지 않음 (누르던 단추·입력 유지)
  if (el && el.dataset.html !== html) { el.innerHTML = html; el.dataset.html = html; }
}
// data-act="이름" 단추를 누르면 handlers[이름](단추) 실행. 오류는 안내 막대로.
function bindActs(root, handlers) {
  root.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-act]");
    if (!b || !root.contains(b) || b.disabled) return;
    const fn = handlers[b.dataset.act];
    if (!fn) return;
    e.preventDefault();
    try { await fn(b, e); } catch (err) { toast(err.message); }
  });
}
function activeStorage() {
  return UI.status?.drives.find((d) => d.role === "storage" && d.active) || null;
}
function importBlocker() {  // 가져오기를 할 수 없는 이유 (PRD F1.6). 할 수 있으면 ""
  const a = activeStorage();
  if (!UI.status) return "";
  if (!a) return "보관 드라이브가 등록되어 있지 않아 가져올 수 없습니다. '드라이브' 화면에서 먼저 등록하세요.";
  if (!a.connected) return `현재 사용 중인 보관 드라이브 '${a.label}'이(가) 연결되어 있지 않습니다. 연결하면 단추가 켜집니다.`;
  return "";
}
async function refreshStatus() {
  applyStatus(await getJSON("/api/status"));
}
function setOrder(order, reload) {
  S.order = order;
  $("f-order").textContent = order === "asc" ? "오래된 순" : "최신 순";
  if (reload) { localStorage.setItem("order", order); loadDays(); }
}

// ── 위쪽 알림 막대: 도구 미설치(F8.3), 보관 드라이브 없음(F1.6), 끝나지 않은 작업(F4.7) ──

function renderBanners() {
  const st = UI.status;
  if (!st) return;
  const out = [];
  const missing = Object.entries(st.tools).filter(([, ok]) => !ok).map(([n]) => TOOL_INFO[n]?.[0] || n);
  if (missing.length) {
    out.push(`<div class="banner warn">${esc(missing.join(", "))}이(가) 설치되어 있지 않아 일부 기능(촬영일시 읽기·동영상 썸네일)이
      동작하지 않습니다. <a href="#/settings">설치 안내 보기</a></div>`);
  }
  if (UI.view !== "import" && UI.view !== "drives") {
    const storages = st.drives.filter((d) => d.role === "storage");
    const a = activeStorage();
    if (!storages.length) {
      out.push(`<div class="banner">보관 드라이브가 아직 등록되지 않았습니다. 사진을 가져오려면 먼저 사진을 정리해 넣을 외장하드를
        등록하세요. <a class="btn primary small" href="#/drives">보관 드라이브 등록하기</a></div>`);
    } else if (!a) {
      out.push(`<div class="banner warn">'현재 사용 중'인 보관 드라이브가 정해져 있지 않습니다. <a href="#/drives">드라이브 화면에서 지정하기</a></div>`);
    } else if (!a.connected) {
      out.push(`<div class="banner warn">현재 사용 중인 보관 드라이브 <b>${esc(a.label)}</b>이(가) 연결되어 있지 않아 가져오기를 할 수 없습니다.
        드라이브를 연결하면 몇 초 안에 자동으로 알아챕니다. (이미 보관된 사진 보기는 계속할 수 있습니다)</div>`);
    }
  }
  if (UI.view === "timeline") {  // 마지막 백업·점검이 오래됨 (PRD F9.7·F10.5) — '나중에'를 누르면 이번 실행 동안 숨김
    for (const r of st.reminders || []) {
      const key = `${r.kind}:${r.drive_id}`;
      if (UI.snoozed.has(key)) continue;
      const what = r.kind === "backup" ? `${esc(r.label)}을(를) 연결하고 백업하세요.` : "점검을 권합니다.";
      out.push(`<div class="banner warn">${esc(r.text)}. ${what} <a class="btn small primary" href="#/backup">백업·점검 화면으로</a>
        <button class="small" data-act="snooze" data-key="${esc(key)}">나중에</button></div>`);
    }
  }
  // 빠졌던 드라이브가 다시 연결됨 (자동으로 이어하지 않고 알리기만). 가져오기는 아래 '끝나지 않은 작업' 막대에 합친다
  const rc = st.reconnect && !UI.snoozed.has(`reconnect:${st.reconnect.task_id}`) ? st.reconnect : null;
  const rcImport = rc && (rc.kind === "import" || rc.kind === "resume");
  if (rc && !rcImport) {
    out.push(`<div class="banner ok">${esc(rc.text)} <a class="btn small primary" href="#/backup">백업·점검 화면으로</a>
      <button class="small" data-act="snooze" data-key="reconnect:${rc.task_id}">닫기</button></div>`);
  }
  for (const j of UI.unfinished) {
    const name = j.source_label || j.source_roots.join(", ");
    if (rcImport && rc.job_id === j.id && UI.confirmDiscard !== j.id) {
      out.push(`<div class="banner ok"><b>${esc(rc.labels.join(", "))}이(가) 다시 연결되었습니다.</b> 멈췄던 가져오기
        <b>${esc(name)}</b>를 남은 ${fmtNum(j.remaining)}개부터 이어서 할 수 있습니다.
        <button class="small primary" data-act="resume" data-job="${j.id}">이어하기</button>
        <button class="small" data-act="discard" data-job="${j.id}">버리기</button></div>`);
      continue;
    }
    const buttons = UI.confirmDiscard === j.id
      ? `<span class="confirm">버리면 이 작업을 다시 묻지 않습니다. 이미 복사된 ${fmtNum(j.copied)}개는 그대로 보관됩니다.</span>
         <button class="small danger" data-act="discard-yes" data-job="${j.id}">버리기</button>
         <button class="small" data-act="discard-no">아니요</button>`
      : `<button class="small primary" data-act="resume" data-job="${j.id}">이어하기</button>
         <button class="small" data-act="discard" data-job="${j.id}">버리기</button>`;
    out.push(`<div class="banner job">끝나지 않은 가져오기 작업이 있습니다: <b>${esc(name)}</b>
      (${esc(when(j.created_at))} 시작 · ${fmtNum(j.total)}개 중 ${fmtNum(j.remaining)}개 남음) ${buttons}</div>`);
  }
  setHTML($("banners"), out.join(""));
}

async function loadUnfinished() {
  UI.unfinished = (await getJSON("/api/jobs/unfinished")).jobs;
  renderBanners();
}

// ── 상태 확인 결과 반영 (app.js의 applyStatus가 부름) ──────────

function jobText(t) {  // 위쪽 막대 오른쪽에 보이는 작업 진행 (다른 화면에 있을 때)
  if (!isRunning(t)) return "";
  const n = t.total ? ` ${fmtNum(t.done)}/${fmtNum(t.total)}` : "";
  return `${KIND_KO[t.kind]} ${t.status === "paused" ? "일시정지됨" : "중"} · ${t.finishing ? "마무리 중" : PHASE_KO[t.phase] || "준비 중"}${n}`;
}

function onStatus(st) {
  UI.status = st;
  const rc = st.reconnect;
  if (rc && UI.reconnectSeen !== rc.task_id && (rc.kind === "import" || rc.kind === "resume")) {
    UI.reconnectSeen = rc.task_id;  // 가져오기 알림은 '끝나지 않은 작업' 막대에 합치므로 그 목록을 새로 받음
    loadUnfinished().catch(() => {});
  }
  $("job").classList.toggle("link", isRunning(st.task));
  renderBanners();
  renderTarget();
  updateStartButton();
  const it = importTask(st.task);
  if (it && (!UI.task || it.id !== UI.task.id || it.status !== UI.task.status)) taskChanged(it);
  if (isRunning(it) && UI.view === "import") taskLoop();
  onBackupStatus(st);  // backup.js
  const key = st.drives.map((d) => [d.drive_id, d.connected, d.label, d.active, d.files].join(",")).join("|");
  if (key !== UI.drivesKey) {
    UI.drivesKey = key;
    if ((UI.view === "drives" || UI.view === "import") && !UI.renaming) loadDrives().catch(() => {});
  }
}

// ── 작업 진행 (미리보기·가져오기·이어하기·기종 조사) ──────────

async function startTask(kind, body) {
  const t = await post(`/api/tasks/${kind}`, body);
  UI.confirmCancel = false;
  if (UI.view !== "import") location.hash = "#/import";
  taskChanged(t);
  loadUnfinished().catch(() => {});
  taskLoop();
}

async function taskLoop() {  // 가져오기 화면에서 작업이 끝날 때까지 진행률을 자주 확인
  if (UI.taskLooping) return;
  UI.taskLooping = true;
  try {
    for (;;) {
      const t = importTask((await getJSON("/api/task")).task);
      if (!t) break;
      taskChanged(t);
      if (!isRunning(t) || UI.view !== "import") break;
      await sleep(TASK_MS);
    }
  } catch { /* 연결 끊김은 상태 확인(app.js)이 알려 준다 */ } finally {
    UI.taskLooping = false;
  }
}

function taskChanged(t) {
  const was = UI.task;
  UI.task = t;
  if (was && t && was.id === t.id && isRunning(was) && !isRunning(t)) taskFinished(t);
  renderTask();
}

function taskFinished(t) {
  UI.confirmCancel = false;
  loadUnfinished().catch(() => {});
  if (UI.view === "import" || UI.view === "drives") loadDrives().catch(() => {});
  refreshStatus().catch(() => {});  // 새로 가져온 사진을 타임라인에 바로 반영
  if (UI.view !== "import") toast(`${KIND_KO[t.kind]}가 끝났습니다. '가져오기' 화면에서 결과를 볼 수 있습니다.`);
}

// ── 가져오기 화면 ────────────────────────────────────────

function buildImport() {
  $("view-import").innerHTML = `
  <div class="page-inner">
    <h1>가져오기</h1>
    <p class="lead">SD카드·USB 메모리·외장하드, 또는 폰에서 PC로 복사해 둔 폴더의 사진·동영상을 <b>현재 사용 중인 보관 드라이브</b>로
      복사해 <code>연/연-월/연-월-일_시분초</code> 이름으로 정리합니다. 원본은 읽기만 하고 절대 바꾸거나 지우지 않습니다.</p>
    <div id="im-target"></div>
    <div id="im-select" class="card">
      <h2>1. 원본 폴더 고르기</h2>
      <p class="hint">고른 폴더의 하위 폴더까지 모두 찾습니다. 여러 폴더를 한 번에 가져올 수 있습니다.</p>
      <ul id="im-sources" class="sources"></ul>
      <div class="row">
        <button data-act="pick">폴더 선택…</button>
        <input id="im-path" class="grow" placeholder="또는 경로를 붙여 넣고 [추가]  (예: F:\\)">
        <button data-act="add-path">추가</button>
      </div>
      <div id="im-suggest" class="suggest"></div>
      <h2>2. 출처 이름 <small>(선택)</small></h2>
      <input id="im-label" class="wide" maxlength="60" placeholder="예: WX50 SD카드, 폰 2026-12">
      <p class="hint">가져오기 기록에 남는 메모입니다. 나중에 어디서 가져왔는지 알아보기 쉽습니다.</p>
      <details id="im-adv">
        <summary>고급: 카메라 시계 보정</summary>
        <p class="hint">카메라 시계가 틀리게 맞춰져 있던 경우에만 씁니다. 예) 카메라 시계가 실제보다 1시간 느렸다면 <b>+ 1시간</b>.
          이번에 고른 원본 폴더의 모든 사진·동영상에 적용되고, 보정 내용은 파일 정보에 기록됩니다.</p>
        <div class="row">
          <select id="im-sign"><option value="1">+ 더하기</option><option value="-1">− 빼기</option></select>
          <input id="im-hours" type="number" min="0" max="48" value="0" class="num"> 시간
          <select id="im-mins"><option>0</option><option>15</option><option>30</option><option>45</option></select> 분
        </div>
      </details>
      <div class="actions">
        <button class="primary" data-act="preview">미리보기 →</button>
        <button data-act="survey">기종 조사만 하기</button>
      </div>
      <p class="hint"><b>미리보기</b>: 아무것도 복사하지 않고 "무엇이 어디로 갈지", 중복·날짜 미확인 개수를 먼저 보여줍니다.<br>
        <b>기종 조사</b>: 어떤 카메라·폰으로 찍었는지, 날짜를 어디서 읽었는지, 의심스러운 점이 있는지 살펴봅니다 (읽기만 함).</p>
    </div>
    <div id="im-task" class="card" hidden></div>
  </div>`;
}

function renderSources() {
  sessionStorage.setItem("im-sources", JSON.stringify(UI.sources));
  $("im-sources").innerHTML = UI.sources.length
    ? UI.sources.map((p, i) => `<li><span class="path">${esc(p)}</span>
        <button class="small" data-act="remove-src" data-i="${i}">빼기</button></li>`).join("")
    : '<li class="muted">아직 고른 폴더가 없습니다.</li>';
}

function addSource(p) {
  p = (p || "").trim().replace(/^"|"$/g, "");
  if (!p) return;
  if (UI.sources.some((s) => s.toLowerCase() === p.toLowerCase())) { toast("이미 목록에 있는 폴더입니다"); return; }
  UI.sources.push(p);
  renderSources();
}

async function loadSuggest() {  // 꽂혀 있는 SD카드(DCIM 폴더가 있는 드라이브)를 바로 고를 수 있게
  const { volumes } = await getJSON("/api/volumes");
  const cards = volumes.filter((v) => v.dcim && !v.registered);
  setHTML($("im-suggest"), cards.length
    ? "SD카드·카메라처럼 보이는 드라이브: " + cards.map((v) => `<button class="small" data-act="add-src" data-path="${esc(v.path)}">
        ${esc(v.path)} ${esc(v.name || "")} 추가</button>`).join(" ")
    : "");
}

function renderTarget() {
  const box = $("im-target");
  if (!box || !UI.status) return;
  const a = activeStorage();
  const why = importBlocker();
  let html;
  if (why) {
    html = `<div class="banner warn">${esc(why)} <a href="#/drives">드라이브 화면으로</a>
      <br><small>미리보기와 기종 조사는 지금도 할 수 있습니다.</small></div>`;
  } else {
    const d = UI.drives?.find((x) => x.drive_id === a.drive_id);
    html = `<div class="target">보관 위치: <b>${esc(a.label)}</b>`
      + (d ? ` <span class="path">${esc(d.path)}</span> · 남은 공간 ${size(d.free)}` : "")
      + ' <a href="#/drives">바꾸기</a></div>';
  }
  setHTML(box, html);
}

function formParams() {
  const h = Number($("im-hours").value) || 0, m = Number($("im-mins").value) || 0;
  if (h < 0 || h > 48) throw new Error("시계 보정 시간은 0~48 사이로 입력하세요");
  return {
    sources: [...UI.sources],
    label: $("im-label").value.trim() || null,
    shift_minutes: Number($("im-sign").value) * (h * 60 + m),
  };
}
const sameParams = (p) => ({ sources: p.sources, label: p.label, shift_minutes: p.shift_minutes });

function renderTask() {
  const box = $("im-task"), sel = $("im-select"), t = UI.task;
  if (!box) return;
  const show = !!t && (isRunning(t) || t.id > UI.dismissed);
  box.hidden = !show;
  sel.hidden = show;
  if (!show) { box.dataset.key = ""; return; }
  if (isRunning(t)) renderProgress(box, t);
  else renderResult(box, t);
}

function renderProgress(box, t) {
  const paused = t.status === "paused";
  const key = `p${t.id}-${t.status}-${UI.confirmCancel ? t.phase : ""}`;
  if (box.dataset.key !== key) {  // 단추는 상태가 바뀔 때만 다시 그림 (누르는 중에 사라지지 않게)
    box.dataset.key = key;
    let buttons;
    if (UI.confirmCancel) {
      const msg = t.phase === "copy"
        ? "지금 복사 중인 파일까지 안전하게 마치고 멈춥니다. 이미 복사한 파일은 보관되고, 나머지는 나중에 '이어하기'로 가져올 수 있습니다."
        : "아직 아무것도 복사하지 않았으므로 바로 그만둡니다.";
      buttons = `<p class="confirm">${msg}</p>
        <button class="danger" data-act="cancel-yes">예, 취소합니다</button>
        <button data-act="cancel-no">아니요, 계속합니다</button>`;
    } else {
      buttons = (paused ? '<button class="primary" data-act="continue">계속</button>' : '<button data-act="pause">일시정지</button>')
        + ' <button data-act="cancel">취소</button>';
    }
    box.innerHTML = `<h2 id="pg-title"></h2>
      <div id="pg-phase" class="pg-phase"></div>
      <div class="bar big"><div id="pg-bar"></div></div>
      <div class="pg-nums"><span id="pg-count"></span><span id="pg-bytes"></span><span id="pg-eta"></span></div>
      <div id="pg-current" class="pg-current path"></div>
      <div class="actions">${buttons}</div>
      <p class="hint">일시정지·취소는 파일과 파일 사이에서 안전하게 처리됩니다.
        브라우저 창을 닫아도 프로그램이 켜져 있으면 작업은 계속되고, 다시 열면 진행 상황이 보입니다.</p>`;
  }
  $("pg-title").textContent = `${KIND_KO[t.kind]} ${paused ? "일시정지됨" : "진행 중"}`;
  $("pg-phase").textContent = t.finishing ? "마무리하는 중 (목록 정리)…" : PHASE_KO[t.phase] || "준비 중…";
  const useBytes = t.phase === "copy" && t.bytes_total > 0;
  const ratio = t.finishing ? 1 : useBytes ? t.bytes_done / t.bytes_total : t.total ? t.done / t.total : 0;
  $("pg-bar").style.width = (Math.min(1, ratio) * 100).toFixed(1) + "%";
  $("pg-count").textContent = t.total ? `${fmtNum(t.done)} / ${fmtNum(t.total)}개` : "";
  $("pg-bytes").textContent = useBytes ? `${size(t.bytes_done)} / ${size(t.bytes_total)}` : "";
  $("pg-eta").textContent = paused || t.finishing ? "" : t.eta != null ? `남은 시간 약 ${fmtEta(t.eta)}` : t.total ? "남은 시간 계산 중…" : "";
  $("pg-current").textContent = t.current && !t.finishing ? t.current : "";
  box.classList.toggle("paused", paused);
}

function renderResult(box, t) {
  const key = `r${t.id}-${t.status}`;
  if (box.dataset.key !== key) {
    box.dataset.key = key;
    if (t.status === "error") box.innerHTML = errorHTML(t);
    else if (!t.result) {
      box.innerHTML = `<h2>${KIND_KO[t.kind]}를 취소했습니다</h2><p>아무것도 복사하지 않았습니다.</p>
        <div class="actions"><button data-act="dismiss">처음으로</button></div>`;
    } else if (t.kind === "survey") box.innerHTML = surveyHTML(t);
    else if (t.kind === "preview") box.innerHTML = previewHTML(t);
    else box.innerHTML = reportHTML(t);
  }
  updateStartButton();
}

function updateStartButton() {
  const b = document.querySelector('#im-task [data-act="start-import"]');
  if (!b) return;
  const noNew = b.dataset.nonew === "1";
  const why = importBlocker() || (noNew ? "새로 가져올 파일이 없습니다 (모두 이미 보관되어 있습니다)." : "");
  b.disabled = !!why;
  $("im-why").textContent = why;
}

function paramsHTML(p) {
  if (!p.sources) return `<div class="params">작업 번호 ${esc(p.job_id ?? "(가장 최근)")} 이어하기</div>`;
  return '<div class="params">'
    + `<div>원본: ${p.sources.map((s) => `<span class="path">${esc(s)}</span>`).join(", ")}</div>`
    + (p.label ? `<div>출처 이름: ${esc(p.label)}</div>` : "")
    + (p.shift_minutes ? `<div>카메라 시계 보정: <b>${fmtShift(p.shift_minutes)}</b></div>` : "")
    + "</div>";
}

function statsHTML(r, dry) {
  const dup = Object.entries(r.duplicates).map(([k, v]) => `${esc(k)} ${fmtNum(v)}개`).join(", ");
  const cell = (n, label, sub, cls = "") =>
    `<div class="stat ${cls}"><b>${fmtNum(n)}</b><span>${label}</span>${sub ? `<small>${sub}</small>` : ""}</div>`;
  return '<div class="stats">'
    + cell(r.new, dry ? "새로 가져올 파일" : "새로 복사함", size(r.new_bytes), "ok")
    + cell(r.duplicate_total, "중복 (복사 안 함)", dup ? `이미 있는 곳 · ${dup}` : "")
    + cell(r.unknown_date, "날짜 미확인", "_미확인날짜 폴더로", r.unknown_date ? "warn" : "")
    + cell(r.errors.length, "오류·건너뜀", "", r.errors.length ? "warn" : "")
    + (r.remaining ? cell(r.remaining, "남은 파일", "이어하기로 가져옴", "warn") : "")
    + "</div>";
}

const warningsHTML = (r) => r.warnings.map((w) => `<div class="banner warn">${esc(w)}</div>`).join("");

function samplesHTML(r, title) {
  if (!r.samples.length) return "";
  return `<h3>${title}</h3><table class="tbl"><thead><tr><th>원본</th><th></th><th>보관 위치</th></tr></thead><tbody>`
    + r.samples.map((s) => `<tr><td class="path">${esc(s.source)}</td><td>→</td><td class="path">${esc(s.dest)}</td></tr>`).join("")
    + "</tbody></table>";
}

function errorsHTML(r, open) {
  let html = "";
  if (r.errors.length) {
    html += `<details ${open ? "open" : ""}><summary>오류·건너뛴 파일 ${fmtNum(r.errors.length)}개</summary>
      <table class="tbl"><tbody>`
      + r.errors.slice(0, 300).map((e) => `<tr><td class="path">${esc(e.path)}</td><td>${esc(e.why)}</td></tr>`).join("")
      + "</tbody></table>"
      + (r.errors.length > 300 ? '<p class="hint">처음 300개만 보입니다. 전체 목록은 로그 파일에 있습니다.</p>' : "")
      + "</details>";
  }
  if (r.orphan_sidecars.length) {
    html += `<details><summary>짝이 없는 부속 파일 ${fmtNum(r.orphan_sidecars.length)}개 (복사하지 않음)</summary><ul class="plain">`
      + r.orphan_sidecars.slice(0, 300).map((p) => `<li class="path">${esc(p)}</li>`).join("") + "</ul></details>";
  }
  return html;
}

function errorHTML(t) {
  const needDrive = /보관 드라이브/.test(t.error || "");
  return `<h2 class="warn">${KIND_KO[t.kind]}를 할 수 없습니다</h2><div class="banner warn">${esc(t.error)}</div>
    <div class="actions">${needDrive ? '<a class="btn primary" href="#/drives">드라이브 화면으로</a>' : ""}
    <button data-act="dismiss">처음으로</button></div>`;
}

function previewHTML(t) {
  const r = t.result;
  return '<h2>미리보기 결과 <small>아직 아무것도 복사하지 않았습니다</small></h2>'
    + paramsHTML(t.params)
    + statsHTML(r, true)
    + `<p>보관 위치: <b>${esc(r.storage_label || "(없음)")}</b> · 전체 ${fmtNum(r.total)}개</p>`
    + warningsHTML(r)
    + samplesHTML(r, "예시 (원본 → 보관 위치)")
    + errorsHTML(r, false)
    + `<div class="actions"><button class="primary" data-act="start-import" data-nonew="${r.new ? 0 : 1}">가져오기 시작</button>
       <button data-act="dismiss">다시 고르기</button></div><p id="im-why" class="hint warn"></p>`;
}

const REPORT_HEAD = {
  done: ["가져오기 완료", "ok", ""],
  interrupted: ["중단됨", "warn", "지금까지 복사한 파일은 안전하게 보관되었습니다. 나머지는 [이어하기]로 가져올 수 있습니다."],
  stopped_no_space: ["보관 드라이브 공간이 부족해 멈췄습니다", "warn",
    "지금까지 복사한 파일은 안전하게 보관되었습니다. 새 외장하드를 연결해 '드라이브' 화면에서 보관 드라이브로 등록하고 "
    + "'현재 사용 중'으로 바꾼 뒤 [이어하기]를 누르세요."],
  source_missing: ["원본을 찾을 수 없어 멈췄습니다", "warn",
    "SD카드나 USB가 빠졌을 수 있습니다. 다시 연결한 뒤 [이어하기]를 누르세요. 지금까지 복사한 파일은 안전하게 보관되었습니다."],
  storage_missing: ["보관 드라이브 연결이 끊겨 멈췄습니다", "warn",
    "외장하드의 케이블·전원을 확인하고 다시 연결한 뒤 [이어하기]를 누르세요. 지금까지 복사한 파일은 안전하게 보관되었고, "
    + "복사 중이던 파일은 이어하기 때 다시 확인합니다."],
};

function reportHTML(t) {
  const r = t.result;
  const [head, cls, text] = REPORT_HEAD[r.status] || [r.status, "", ""];
  const resume = r.status !== "done" && r.job_id
    ? `<button class="primary" data-act="resume" data-job="${r.job_id}">이어하기</button>` : "";
  const drives = r.status === "stopped_no_space" ? '<a class="btn" href="#/drives">드라이브 화면으로</a>' : "";
  return `<h2 class="${cls}">${head}</h2>` + (text ? `<p>${text}</p>` : "")
    + paramsHTML(t.params)
    + statsHTML(r, false)
    + `<p>보관 위치: <b>${esc(r.storage_label || "")}</b> · 걸린 시간 ${fmtEta(t.elapsed)}</p>`
    + warningsHTML(r)
    + samplesHTML(r, "가져온 예시 (원본 → 보관 위치)")
    + errorsHTML(r, true)
    + (r.log_path ? `<p class="hint">자세한 기록(로그 파일): <span class="path">${esc(r.log_path)}</span></p>` : "")
    + (r.new ? '<p class="hint">새 사진은 타임라인에 바로 보이고, 썸네일은 뒤에서 차례로 만들어집니다.</p>' : "")
    + `<div class="actions">${resume}${drives}
       <a class="btn ${r.status === "done" ? "primary" : ""}" href="#/">타임라인에서 보기</a>
       <button data-act="dismiss">다른 원본 가져오기</button></div>`;
}

function surveyHTML(t) {
  const r = t.result;
  const rows = r.models.map((m) => {
    const kinds = [["사진", m.photo], ["RAW", m.raw], ["동영상", m.video]].filter(([, n]) => n)
      .map(([k, n]) => `${k} ${fmtNum(n)}`).join(" · ");
    const src = Object.entries(m.sources).map(([k, v]) => `${esc(SOURCE_KO[k] || k)} ${fmtNum(v)}`).join("<br>");
    const sus = Object.entries(m.suspects).map(([k, v]) => `<div class="warn">${esc(k)}: ${fmtNum(v)}개</div>`).join("");
    return `<tr><td><b>${esc(m.name)}</b></td><td class="num">${fmtNum(m.total)}</td><td>${kinds}</td>
      <td>${m.first ? `${esc(m.first)} ~ ${esc(m.last)}` : "-"}</td><td>${src}</td>
      <td>${sus || '<span class="muted">없음</span>'}</td></tr>`;
  }).join("");
  return '<h2>기종 조사 결과 <small>읽기만 했습니다 — 아무것도 복사하지 않았습니다</small></h2>'
    + paramsHTML(t.params)
    + `<p>사진·동영상 ${fmtNum(r.media)}개 · 무시한 파일 ${fmtNum(r.ignored)}개 · 짝 없는 부속 파일 ${fmtNum(r.orphan_sidecars)}개
       · 읽기 오류 ${fmtNum(r.errors.length)}개</p>`
    + `<table class="tbl survey"><thead><tr><th>기종</th><th>개수</th><th>종류</th><th>촬영 기간</th><th>날짜를 읽은 곳</th>
       <th>주의할 점</th></tr></thead><tbody>${rows}</tbody></table>`
    + '<p class="hint">\'주의할 점\'이 있는 기종은 미리보기에서 날짜가 맞는지 확인하세요. 카메라 시계가 틀렸다면 \'고급: 카메라 시계 보정\'을 쓰세요.</p>'
    + errorsHTML({ errors: r.errors, orphan_sidecars: [] }, false)
    + `<div class="actions"><button class="primary" data-act="preview-from">이 원본으로 미리보기 →</button>
       <button data-act="dismiss">처음으로</button></div>`;
}

function bindImport() {
  const root = $("view-import");
  bindActs(root, {
    pick: async (b) => {
      b.disabled = true;
      b.textContent = "선택 창이 열려 있습니다…";
      try {
        const { path } = await post("/api/pick-folder", { title: "가져올 원본 폴더 선택" });
        if (path) addSource(path);
      } finally {
        b.disabled = false;
        b.textContent = "폴더 선택…";
      }
    },
    "add-path": () => { addSource($("im-path").value); $("im-path").value = ""; },
    "add-src": (b) => addSource(b.dataset.path),
    "remove-src": (b) => { UI.sources.splice(Number(b.dataset.i), 1); renderSources(); },
    preview: () => startFromForm("preview"),
    survey: () => startFromForm("survey"),
    pause: async () => { await post("/api/task/pause"); taskLoop(); },
    continue: async () => { await post("/api/task/continue"); taskLoop(); },
    cancel: () => { UI.confirmCancel = true; renderTask(); },
    "cancel-no": () => { UI.confirmCancel = false; renderTask(); },
    "cancel-yes": async () => { UI.confirmCancel = false; await post("/api/task/cancel"); taskLoop(); },
    "start-import": () => startTask("import", { ...sameParams(UI.task.params), preview_id: UI.task.id }),
    "preview-from": () => startTask("preview", sameParams(UI.task.params)),
    resume: (b) => startTask("resume", { job_id: Number(b.dataset.job) }),
    dismiss: () => { UI.dismissed = UI.task ? UI.task.id : 0; renderTask(); root.scrollTop = 0; },
  });
  $("im-path").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { addSource(e.target.value); e.target.value = ""; }
  });
}

async function startFromForm(kind) {
  const p = formParams();
  if (!p.sources.length) throw new Error("원본 폴더를 하나 이상 고르세요");
  await startTask(kind, p);
}

function enterImport() {
  renderSources();
  renderTarget();
  renderTask();
  loadDrives().catch(() => {});
  loadSuggest().catch(() => {});
  taskLoop();
}

// ── 드라이브 화면 (PRD F8.4) ─────────────────────────────

function buildDrives() {
  $("view-drives").innerHTML = `
  <div class="page-inner">
    <div class="title-row"><h1>드라이브</h1>
      <button data-act="rescan" title="꽂거나 뺀 드라이브를 지금 다시 찾습니다 (평소에는 몇 초마다 자동으로 확인)">다시 찾기</button></div>
    <p class="lead"><b>보관 드라이브</b>: 사진·동영상을 정리해 넣는 외장하드입니다. 여러 개를 순서대로 채우며,
      새 사진은 '현재 사용 중' 드라이브 하나에만 들어갑니다.<br>
      <b>백업 드라이브</b>: 보관 드라이브의 사본을 두는 외장하드입니다. 백업·점검은 <a href="#/backup">백업·점검</a> 화면에서 합니다.<br>
      드라이브 문자(E:, F: …)가 바뀌어도 같은 드라이브로 알아봅니다.</p>
    <div id="dr-prompt"></div>
    <div id="dr-list" class="drive-list"></div>
    <div id="dr-register" class="card">
      <h2>새 드라이브 등록</h2>
      <div class="roles">
        <label><input type="radio" name="dr-role" value="storage" checked> 보관 드라이브 <small>사진을 정리해 넣을 곳</small></label>
        <label><input type="radio" name="dr-role" value="backup"> 백업 드라이브 <small>사본을 둘 곳</small></label>
      </div>
      <h3>위치 고르기</h3>
      <div id="dr-volumes" class="volumes"></div>
      <div class="row">
        <button data-act="dr-pick">폴더 선택…</button>
        <input id="dr-path" class="grow" placeholder="경로 직접 입력 (예: F:\\) 후 [확인]">
        <button data-act="dr-check">확인</button>
      </div>
      <p class="hint">드라이브 전체(예: F:\\)를 권장합니다. 특별한 경우에만 드라이브 안의 폴더를 지정하세요.</p>
      <div id="dr-check-result"></div>
    </div>
  </div>`;
}

async function loadDrives() {
  const data = await getJSON("/api/drives");
  UI.drives = data.drives;
  UI.lowSpace = data.low_space_bytes;
  renderDrives();
  renderTarget();
}

function driveCard(d) {
  const used = d.total ? d.total - d.free : 0;
  const low = d.role === "storage" && d.connected && d.free != null && d.free < UI.lowSpace;
  const usage = d.connected && d.total
    ? `<div class="usage"><div class="bar ${low ? "low" : ""}"><div style="width:${(used / d.total * 100).toFixed(1)}%"></div></div>
       <span>${size(used)} 사용 / ${size(d.total)} · 남은 공간 <b class="${low ? "warn" : ""}">${size(d.free)}</b></span></div>`
      + (low ? `<div class="warn small">남은 공간이 경고 기준(${size(UI.lowSpace)})보다 적습니다. 새 보관 드라이브를 준비하세요.</div>` : "")
    : "";
  const where = d.connected
    ? `연결됨 · <span class="path">${esc(d.path)}</span>${d.filesystem ? " · " + esc(d.filesystem) : ""}`
    : "연결 안 됨" + (d.path ? ` · 마지막 위치 <span class="path">${esc(d.path)}</span>` : "")
      + (d.last_seen_at ? ` · 마지막 연결 ${esc(when(d.last_seen_at))}` : "");
  const name = UI.renaming === d.drive_id
    ? `<input id="dr-rename" value="${esc(d.label)}" maxlength="30">
       <button class="small primary" data-act="rename-save" data-id="${d.drive_id}">저장</button>
       <button class="small" data-act="rename-cancel">취소</button>`
    : `<b class="dname">${esc(d.label)}</b>`;
  const acts = [];
  if (d.role === "storage" && !d.active) acts.push(`<button data-act="activate" data-id="${d.drive_id}">현재 사용 중으로 지정</button>`);
  if (UI.renaming !== d.drive_id) {
    acts.push(`<button data-act="rename" data-id="${d.drive_id}" ${d.connected ? ""
      : 'disabled title="드라이브를 연결해야 이름을 바꿀 수 있습니다 (드라이브 안의 신분증도 함께 바꿉니다)"'}>이름 바꾸기</button>`);
  }
  const meta = d.role === "storage" ? `보관된 파일 ${fmtNum(d.files)}개` : `백업해 둔 사진·동영상 ${fmtNum(d.backup_copies || 0)}개`;
  const backupInfo = d.role === "backup"
    ? `마지막 백업 ${d.last_backup_at ? esc(when(d.last_backup_at)) : "아직 없음"}`
    : d.unbacked == null ? "백업 드라이브 없음"
    : d.unbacked ? `<span class="warn-text">백업 안 된 사진·동영상 ${fmtNum(d.unbacked)}개</span>`
    : d.files ? '<span class="ok-text">모두 백업됨</span>' : "";
  const checkInfo = `마지막 점검 ${d.last_verified_at ? esc(when(d.last_verified_at)) : "아직 없음"}`
    + (d.verify_summary ? ` <span class="small">(${esc(d.verify_summary)})</span>` : "");
  const dates = `<div class="drive-dates">${[backupInfo, checkInfo].filter(Boolean).join(" · ")}
    · <a href="#/backup">백업·점검</a></div>`;
  return `<div class="drive-card ${d.connected ? "on" : "off"}">
    <div class="dc-head"><span class="dot"></span>${name}<span class="tag">${ROLE_KO[d.role]}</span>
      ${d.active ? '<span class="tag active">현재 사용 중</span>' : ""}</div>
    <div class="dc-where">${where}</div>${usage}
    <div class="dc-meta">${meta} · 등록 ${esc((d.created_at || "").slice(0, 10))}</div>${dates}
    <div class="dc-actions">${acts.join(" ")}</div></div>`;
}

function renderDrives() {
  const list = $("dr-list");
  if (!list || !UI.drives) return;
  setHTML(list, UI.drives.length ? UI.drives.map(driveCard).join("")
    : '<div class="card muted">등록된 드라이브가 없습니다. 아래에서 보관 드라이브를 먼저 등록하세요.</div>');
  const input = $("dr-rename");
  if (input && document.activeElement !== input) { input.focus(); input.select(); }
}

async function loadVolumes() {
  const { volumes } = await getJSON("/api/volumes");
  setHTML($("dr-volumes"), volumes.length ? volumes.map((v) => {
    const flags = [];
    if (v.registered) flags.push(`이미 등록됨: ${esc(v.registered)}`);
    if (v.system) flags.push("Windows가 설치된 PC 내장 디스크 — 외장하드를 권장합니다");
    if (v.dcim) flags.push("DCIM 폴더 있음 — SD카드·카메라일 수 있습니다");
    return `<button class="volume" data-act="dr-vol" data-path="${esc(v.path)}" ${v.registered ? "disabled" : ""}>
      <b>${esc(v.path)}</b> ${esc(v.name || "")}<span>${esc(v.filesystem || "")} · 남은 공간 ${size(v.free)} / ${size(v.total)}</span>
      ${flags.map((f) => `<small>${f}</small>`).join("")}</button>`;
  }).join("") : '<p class="hint">연결된 드라이브를 찾지 못했습니다. 아래에서 폴더를 고르거나 경로를 직접 입력하세요.</p>');
  markVolume();
}

function markVolume() {
  for (const b of document.querySelectorAll("#dr-volumes .volume")) b.classList.toggle("sel", b.dataset.path === UI.regPath);
}

const regRole = () => document.querySelector('input[name="dr-role"]:checked').value;

async function checkPath(path) {
  path = (path || "").trim().replace(/^"|"$/g, "");
  if (!path) throw new Error("위치를 고르거나 입력하세요");
  UI.regPath = path;
  $("dr-path").value = path;
  markVolume();
  const role = regRole();
  UI.check = { ...(await post("/api/drives/check", { path, role })), role };
  renderCheck();
}

function renderCheck() {
  const c = UI.check, box = $("dr-check-result");
  if (!c) { box.innerHTML = ""; return; }
  const roleKo = ROLE_KO[c.role];
  if (c.errors.length) {
    box.innerHTML = `<div class="verdict bad"><b>이 위치는 ${roleKo} 드라이브로 등록할 수 없습니다</b>
      <ul>${c.errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>`;
    return;
  }
  const warn = c.warnings.length
    ? `<div class="verdict warn"><b>확인이 필요합니다</b><ul>${c.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>
       <label class="ack"><input type="checkbox" id="dr-ack"> 위 내용을 확인했고, 이 위치를 ${roleKo} 드라이브로 등록합니다</label></div>`
    : '<div class="verdict ok">문제없이 등록할 수 있는 위치입니다.</div>';
  box.innerHTML = `<div class="reg-summary"><span class="path">${esc(c.path)}</span>${c.filesystem ? " · " + esc(c.filesystem) : ""}
      ${c.free != null ? ` · 남은 공간 ${size(c.free)} / ${size(c.total)}` : ""}</div>${warn}
    <label class="field">드라이브 이름 <input id="dr-label" value="${esc(c.suggested_label)}" maxlength="30"></label>
    <p class="hint">등록하면 이 위치에 숨김 폴더 <code>.photoarchive</code>가 만들어지고, 그 안에 드라이브 신분증(drive.json)이 기록됩니다.
      이미 있는 다른 파일은 건드리지 않습니다.</p>
    <div class="actions"><button class="primary" data-act="dr-register" ${c.warnings.length ? "disabled" : ""}>${roleKo} 드라이브로 등록</button>
      <button data-act="dr-reset">취소</button></div>`;
}

function renderPrompt() {
  const p = UI.prompt, box = $("dr-prompt");
  if (!p) { box.innerHTML = ""; return; }
  if (p.ask) {  // PRD F1.7: 새 보관 드라이브를 등록하면 '현재 사용 중'을 넘길지 묻는다
    box.innerHTML = `<div class="banner ask">새 보관 드라이브 <b>${esc(p.label)}</b>을(를) 등록했습니다. 지금부터 새 사진을 이 드라이브에 넣을까요?
      <small>새 사진은 '현재 사용 중' 드라이브 하나에만 들어갑니다. 지금 드라이브에 공간이 넉넉하면 나중에 바꿔도 됩니다.</small>
      <div class="actions"><button class="small primary" data-act="activate" data-id="${p.drive_id}">예, 현재 사용 중으로 바꿉니다</button>
      <button class="small" data-act="prompt-close">아니요, 지금 드라이브를 계속 씁니다</button></div></div>`;
  } else {
    box.innerHTML = `<div class="banner ok">${esc(p.text)}
      ${p.active ? '<a class="btn primary small" href="#/import">사진 가져오기 →</a>' : ""}
      <button class="small" data-act="prompt-close">닫기</button></div>`;
  }
}

function bindDrives() {
  const root = $("view-drives");
  bindActs(root, {
    rescan: async () => {
      await post("/api/refresh");
      await refreshStatus();
      await Promise.all([loadDrives(), loadVolumes()]);
      toast("드라이브를 다시 찾았습니다");
    },
    "dr-vol": (b) => checkPath(b.dataset.path),
    "dr-check": () => checkPath($("dr-path").value),
    "dr-pick": async (b) => {
      b.disabled = true;
      try {
        const { path } = await post("/api/pick-folder", { title: "보관·백업 드라이브(또는 폴더) 선택" });
        if (path) await checkPath(path);
      } finally { b.disabled = false; }
    },
    "dr-reset": () => { UI.check = null; UI.regPath = ""; $("dr-path").value = ""; markVolume(); renderCheck(); },
    "dr-register": async (b) => {
      const c = UI.check;
      b.disabled = true;
      try {
        const r = await post("/api/drives/register", {
          path: c.path, role: c.role, label: $("dr-label").value, accept_warnings: !!$("dr-ack")?.checked,
        });
        UI.check = null; UI.regPath = ""; $("dr-path").value = "";
        renderCheck();
        const others = (UI.drives || []).some((d) => d.role === "storage");
        UI.prompt = r.role === "storage" && !r.active && others
          ? { ask: true, ...r }
          : { text: `'${r.label}'을(를) ${ROLE_KO[r.role]} 드라이브로 등록했습니다.`
              + (r.active ? " 지금부터 새 사진은 이 드라이브에 들어갑니다." : ""), active: r.active };
        renderPrompt();
        await refreshStatus();
        await Promise.all([loadDrives(), loadVolumes()]);
      } catch (e) {
        b.disabled = false;
        throw e;
      }
    },
    activate: async (b) => {
      await post(`/api/drives/${b.dataset.id}/activate`);
      const d = UI.drives.find((x) => x.drive_id === b.dataset.id);
      UI.prompt = { text: `'${d ? d.label : ""}'을(를) 현재 사용 중인 보관 드라이브로 지정했습니다. 새 사진은 이 드라이브에 들어갑니다.`,
        active: true };
      renderPrompt();
      await refreshStatus();
      await loadDrives();
    },
    "prompt-close": () => { UI.prompt = null; renderPrompt(); },
    rename: (b) => { UI.renaming = b.dataset.id; renderDrives(); },
    "rename-cancel": () => { UI.renaming = null; renderDrives(); },
    "rename-save": (b) => renameSave(b.dataset.id),
  });
  root.addEventListener("change", (e) => {
    if (e.target.id === "dr-ack") root.querySelector('[data-act="dr-register"]').disabled = !e.target.checked;
    if (e.target.name === "dr-role" && UI.regPath) checkPath(UI.regPath).catch((err) => toast(err.message));
  });
  root.addEventListener("keydown", (e) => {
    if (e.target.id === "dr-rename" && e.key === "Enter") renameSave(UI.renaming).catch((err) => toast(err.message));
    if (e.target.id === "dr-rename" && e.key === "Escape") { UI.renaming = null; renderDrives(); }
    if (e.target.id === "dr-path" && e.key === "Enter") checkPath(e.target.value).catch((err) => toast(err.message));
  });
}

async function renameSave(id) {
  await post(`/api/drives/${id}/rename`, { label: $("dr-rename").value });
  UI.renaming = null;
  await refreshStatus();
  await loadDrives();
  toast("이름을 바꿨습니다");
}

function enterDrives() {
  renderPrompt();
  renderCheck();
  loadDrives().catch((e) => toast(e.message));
  loadVolumes().catch(() => {});
}

// ── 설정 화면 (PRD F8.2, F8.3) ───────────────────────────

function buildSettings() {
  $("view-settings").innerHTML = `
  <div class="page-inner">
    <h1>설정</h1>
    <form id="st-form" class="card">
      <label class="field">기본 시간대 <input id="st-tz" list="st-tz-list" class="wide" autocomplete="off">
        <span class="hint">시간대 정보가 없는 사진·동영상의 촬영 시각을 해석하는 기준입니다. 보통 Asia/Seoul (한국).</span></label>
      <datalist id="st-tz-list"></datalist>
      <label class="field">타임라인 기본 정렬
        <select id="st-order"><option value="asc">오래된 순</option><option value="desc">최신 순</option></select></label>
      <label class="field">남은 용량 경고 기준 <span><input id="st-low" type="number" min="0" max="100000" class="num"> GB</span>
        <span class="hint">현재 사용 중인 보관 드라이브의 남은 공간이 이보다 적으면 알려 줍니다.</span></label>
      <label class="field">백업·점검 알림 주기 <span><input id="st-remind" type="number" min="1" max="60" class="num"> 개월</span>
        <span class="hint">백업·점검 기능(다음 단계)에서 사용합니다.</span></label>
      <div class="actions"><button class="primary" type="submit">저장</button><span id="st-msg" class="hint"></span></div>
    </form>
    <div class="card"><h2>카메라 시계 보정</h2>
      <p>카메라 시계가 틀렸던 원본은 <a href="#/import">가져오기</a> 화면의 '고급: 카메라 시계 보정'에서 원본 폴더마다 지정합니다.
        그 가져오기에만 적용되므로, 다른 카메라 사진에는 영향을 주지 않습니다.</p></div>
    <div class="card"><h2>외부 도구</h2><div id="st-tools"></div></div>
    <div class="card"><h2>PC 데이터 위치</h2><div id="st-paths"></div></div>
  </div>`;
  $("st-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const msg = $("st-msg");
    try {
      const s = await post("/api/settings", {
        timezone: $("st-tz").value.trim(), default_order: $("st-order").value,
        low_space_gb: Number($("st-low").value), reminder_months: Number($("st-remind").value),
      });
      UI.settings = { ...UI.settings, ...s };
      setOrder(s.default_order, true);
      msg.textContent = "저장했습니다";
      msg.className = "hint ok";
    } catch (err) {
      msg.textContent = err.message;
      msg.className = "hint warn";
    }
  });
}

async function enterSettings() {
  const s = UI.settings = await getJSON("/api/settings");
  $("st-tz-list").innerHTML = s.timezones.map((z) => `<option value="${esc(z)}">`).join("");
  $("st-tz").value = s.timezone;
  $("st-order").value = s.default_order;
  $("st-low").value = s.low_space_gb;
  $("st-remind").value = s.reminder_months;
  $("st-msg").textContent = "";
  $("st-tools").innerHTML = Object.entries(TOOL_INFO).map(([key, [name, what, cmd]]) => {
    const p = s.tools[key];
    return `<div class="tool ${p ? "ok" : "bad"}"><b>${name}</b> <span class="tag">${p ? "설치됨" : "없음"}</span> <small>${what}</small>`
      + (p ? `<div class="path muted">${esc(p)}</div>`
        : `<div>프로그램 폴더의 <code>tools\\</code> 안에 <code>${key}.exe</code>를 넣거나, PowerShell에서
           <code>${cmd}</code> 를 실행한 뒤 PhotoArchive를 다시 시작하세요.</div>`)
      + "</div>";
  }).join("");
  $("st-paths").innerHTML = `<p>PC 데이터 폴더: <span class="path">${esc(s.app_data)}</span><br>
      <small class="muted">통합 목록(catalog.db), 가져오기 기록(jobs.db), 설정(settings.json)이 들어 있습니다.</small></p>
    <p>PC 썸네일 캐시: <span class="path">${esc(s.app_data)}\\thumbs</span><br>
      <small class="muted">연결되지 않은 보관 드라이브의 사진도 타임라인에 보이게 하는 썸네일 사본입니다.
      위치를 바꾸는 기능은 배포 준비 단계(Phase 7)에서 추가합니다.</small></p>
    <p class="muted">PhotoArchive ${esc(s.version)}</p>`;
}

// ── 도움말 화면 (안드로이드·SD카드 가져오기 안내) ──────────

function buildHelp() {
  $("view-help").innerHTML = `
  <div class="page-inner help">
    <h1>도움말</h1>
    <div class="card"><h2>처음 사용하는 순서</h2><ol>
      <li><a href="#/drives">드라이브</a> 화면에서 사진을 정리해 넣을 외장하드를 <b>보관 드라이브</b>로 등록합니다.</li>
      <li><a href="#/import">가져오기</a> 화면에서 SD카드나 사진 폴더를 고르고 <b>미리보기</b>로 확인한 뒤 <b>가져오기 시작</b>을 누릅니다.</li>
      <li><a href="#/">타임라인</a>에서 모든 사진·동영상을 찍은 순서대로 봅니다.</li></ol></div>
    <div class="card"><h2>개인·업무로 나누기와 내보내기</h2><ul>
      <li>가져온 사진은 모두 '개인'으로 들어옵니다. <a href="#/classes">분류</a> 화면에서 하위 분류(예: 업무 › 강의)를 만들고,
        타임라인에서 여러 장을 고른 뒤 아래 막대의 [개인용 ▾]/[업무용 ▾] 목록에서 체크하고 [적용]을 누릅니다. 분류는 표시일 뿐이라 파일과 폴더는 바뀌지 않습니다.</li>
      <li>잘못 바꾸면 위쪽 <b>↶ 되돌리기</b>(Ctrl+Z)로 취소합니다.</li>
      <li><b>내보내기</b>는 고른 사진을 다른 폴더(예: 강의 자료 폴더)로 <b>복사</b>합니다. 보관 드라이브의 사진은 그대로이고,
        받는 폴더의 기존 파일은 덮어쓰지 않습니다. 보관·백업 드라이브 안이나 원본 폴더로는 내보낼 수 없습니다.</li>
      <li><b>날짜이동</b>으로 날짜가 틀린 사진을 고칩니다. 고른 뒤 아래 막대의 [날짜이동…]에서 <b>시간 옮기기</b>(카메라 시계가 틀렸을 때, 순서·간격 유지),
        <b>날짜 지정</b>(시각은 그대로 날짜만), <b>날짜 미확인으로</b>, <b>처음 날짜로</b> 중 하나를 고르고, 미리보기를 확인한 뒤 실행합니다.
        보관 드라이브 안에서 새 날짜 폴더·이름으로 옮겨지고(파일 내용·원본은 그대로), 백업 사본은 다음 백업 때 함께 옮겨집니다.
        사진이 있는 보관 드라이브가 연결되어 있어야 하며, ↶ 되돌리기로 취소할 수 있습니다.</li></ul></div>
    <div class="card"><h2>백업과 점검</h2><ul>
      <li>보관 드라이브와 <b>다른</b> 외장하드를 <a href="#/drives">드라이브</a> 화면에서 <b>백업용</b>으로 등록합니다.
        보관 드라이브 이상 용량이 좋고, 평소에는 빼서 따로 보관합니다.</li>
      <li>가끔 백업 드라이브를 연결하고 <a href="#/backup">백업·점검</a> 화면에서 <b>백업 시작</b>을 누르면, 아직 백업되지 않은 사진만 복사합니다.
        백업 드라이브 안에는 <code>보관1_xxxxxxxx/연/연-월/…</code>처럼 보관 드라이브와 같은 구조로 들어갑니다.</li>
      <li>백업 드라이브마다 <b>백업 대상</b>(어느 보관 드라이브를 백업할지)을 정할 수 있습니다. 기본은 모든 보관 드라이브이고,
        [바꾸기]로 일부만 고를 수 있습니다. 대상에서 빼도 이미 복사해 둔 사본은 지우지 않습니다.</li>
      <li>백업·점검·가져오기 도중 외장하드 연결이 끊기면 그 자리에서 안전하게 멈춥니다. 케이블·전원을 확인하고 다시 연결한 뒤
        같은 작업을 다시 시작하면 남은 것부터 이어서 합니다. 빠졌던 드라이브가 다시 연결되면 위쪽에 알림이 뜹니다
        (저절로 이어하지는 않습니다). 이어할 때는 끊기기 직전에 복사한 파일 몇 개를 먼저 다시 읽어 확인하고,
        끊기는 순간 내용을 잃은 파일이 있으면 원본에서 다시 복사합니다(손상본은 지우지 않고 격리).</li>
      <li>작업이 도는 동안에는 PC가 절전 모드로 들어가지 않습니다(화면은 꺼질 수 있음). 다만 노트북 덮개를 닫으면 절전되니
        긴 작업 중에는 덮개를 열어 두세요. 외장하드가 자주 끊기면 Windows 전원 옵션의 '하드 디스크 끄기'와
        'USB 선택적 절전 모드'를 끄거나 전원 어댑터가 있는 USB 허브를 쓰면 좋아집니다.</li>
      <li><b>점검</b>은 파일을 다시 읽어 기록과 같은지 확인합니다(읽기만 함). 손상·누락이 있으면 정상본이 있는 드라이브를 연결하고
        목록에서 골라 <b>되살리기</b>를 누릅니다. 손상된 파일은 지우지 않고 <code>.photoarchive/quarantine</code>으로 옮겨 둡니다.</li>
      <li>마지막 백업·점검이 설정의 알림 주기(기본 6개월)를 넘으면 타임라인 위에 안내가 나옵니다.</li>
      <li>타임라인의 <b>'백업 안 된 것만'</b>으로 아직 백업되지 않은 사진을 볼 수 있고, 사진 정보에서 어느 백업 드라이브에 있는지 보입니다.</li></ul></div>
    <div class="card"><h2>안드로이드 폰 사진 가져오기</h2>
      <p>폰은 PC에 연결해도 일반 드라이브(E:, F:)처럼 보이지 않아서(MTP 방식) 이 프로그램이 직접 읽지 않습니다.
        먼저 PC로 복사한 뒤 가져옵니다.</p>
      <ol>
        <li>USB 케이블로 폰을 PC에 연결합니다.</li>
        <li>폰 화면 위쪽을 아래로 내려 알림창을 열고, USB 연결 알림을 눌러 <b>"파일 전송"</b>(또는 "MTP")을 고릅니다.
          "이 기기의 데이터에 접근을 허용할까요?"가 나오면 <b>허용</b>을 누릅니다.</li>
        <li>PC에서 <b>파일 탐색기 → 내 PC → 폰 이름 → 내장 저장공간</b>으로 들어갑니다.</li>
        <li><b>DCIM</b> 폴더(카메라로 찍은 사진·동영상)를 PC의 빈 폴더(예: <code>바탕 화면\\폰사진_2026-12</code>)로 <b>복사</b>합니다.
          필요하면 <b>Pictures</b> 폴더(스크린샷, 메신저로 받은 사진 등)도 함께 복사합니다.</li>
        <li>복사가 끝나면 <a href="#/import">가져오기</a>에서 그 폴더를 원본으로 골라 <b>미리보기 → 가져오기 시작</b>을 누릅니다.</li>
        <li>완료 보고서와 타임라인에서 사진이 잘 들어왔는지 확인한 뒤, PC에 복사해 둔 임시 폴더와 폰의 사진은 <b>직접</b> 정리합니다.
          (이 프로그램은 원본을 지우지 않습니다.)</li>
      </ol>
      <p class="hint">복사하면 파일의 '수정한 날짜'가 바뀔 수 있지만, 촬영일시는 사진 안의 정보(EXIF)와 파일 이름에서 읽으므로 대부분 정확합니다.
        사진이 많으면 복사가 오래 걸리니 폰 화면이 꺼지지 않게 해 두세요.</p></div>
    <div class="card"><h2>디지털카메라 SD카드</h2><ol>
      <li>카드 리더에 SD카드를 꽂으면 드라이브(예: <code>F:\\</code>)로 보입니다.</li>
      <li><a href="#/import">가져오기</a>에서 화면에 나오는 "SD카드처럼 보이는 드라이브" 단추를 누르거나, '폴더 선택…'으로 그 드라이브를 고릅니다.
        드라이브 전체를 고르면 사진(DCIM)과 동영상(소니 AVCHD·MP4 폴더)을 모두 찾습니다.</li>
      <li>SD카드를 <b>보관 드라이브로 등록하지 마세요</b>. 보관 드라이브는 오래 둘 외장하드입니다.</li></ol></div>
    <div class="card"><h2>안전 원칙</h2><ul>
      <li>원본은 읽기만 합니다. 이 프로그램에는 사진을 지우는 기능이 없습니다.</li>
      <li>복사한 뒤 원본과 내용이 같은지(SHA-256 지문) 확인하고 나서 최종 이름을 붙입니다.</li>
      <li>이미 보관된 사진은 다시 복사하지 않습니다(중복 건너뜀). 연결되지 않은 보관 드라이브의 사진도 기억합니다.</li>
      <li>중간에 멈추거나 전원이 꺼져도 '이어하기'로 남은 파일만 가져옵니다.</li></ul></div>
  </div>`;
}

// ── 화면 전환 ───────────────────────────────────────────

function route() {
  const name = (location.hash.match(/^#\/(\w+)/) || [])[1];
  const view = VIEWS.includes(name) ? name : "timeline";
  UI.view = view;
  document.body.dataset.view = view;
  for (const v of VIEWS.slice(1)) $("view-" + v).hidden = v !== view;
  for (const a of document.querySelectorAll("#tabs a")) a.classList.toggle("current", a.dataset.view === view);
  renderBanners();
  try {
    if (view === "import") enterImport();
    else if (view === "drives") enterDrives();
    else if (view === "settings") enterSettings().catch((e) => toast(e.message));
    else if (view === "classes") enterClasses();
    else if (view === "backup") enterBackup();
    else scroller.focus();
  } catch (e) {
    toast(e.message);
  }
}

async function initScreens() {
  buildImport();
  buildDrives();
  buildSettings();
  buildHelp();
  initBackup();
  bindImport();
  bindDrives();
  bindActs($("banners"), {
    resume: (b) => startTask("resume", { job_id: Number(b.dataset.job) }),
    discard: (b) => { UI.confirmDiscard = Number(b.dataset.job); renderBanners(); },
    "discard-no": () => { UI.confirmDiscard = null; renderBanners(); },
    snooze: (b) => {
      UI.snoozed.add(b.dataset.key);
      sessionStorage.setItem("snoozed", JSON.stringify([...UI.snoozed]));
      renderBanners();
    },
    "discard-yes": async (b) => {
      await post(`/api/jobs/${b.dataset.job}/discard`);
      UI.confirmDiscard = null;
      toast("작업을 버렸습니다. 이미 복사된 파일은 그대로 보관되어 있습니다.");
      await loadUnfinished();
    },
  });
  $("job").addEventListener("click", () => {
    const t = UI.status?.task;
    if (isRunning(importTask(t))) location.hash = "#/import";
    else if (isRunning(t) && ["backup", "verify", "restore"].includes(t.kind)) location.hash = "#/backup";
  });
  try {
    UI.settings = await getJSON("/api/settings");
    if (!localStorage.getItem("order")) setOrder(UI.settings.default_order, false);
  } catch { /* 기본값으로 계속 */ }
  window.addEventListener("hashchange", route);
  route();
  loadUnfinished().catch(() => {});
}
