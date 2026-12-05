/* PhotoArchive 백업·점검 화면 (Phase 6, PRD F9·F10).
   app.js·screens.js의 도움 함수를 함께 쓴다: $, esc, fmtNum, getJSON, post, toast, UI, isRunning, sleep, size, when,
   fmtEta, setHTML, bindActs.
   되살리기는 박사님이 목록에서 고르고 확인 단추를 눌렀을 때만 실행된다. */
"use strict";

const BK_KINDS = ["backup", "verify", "restore"];
const isBkTask = (t) => !!t && BK_KINDS.includes(t.kind);
const BK = {
  overview: null, checks: null,
  task: null, looping: false, confirmCancel: false, dismissed: 0,
  report: null, reportDrive: null,   // 보고 있는 점검 결과
  picked: new Set(), confirmRestore: false,
  tgEdit: null, tgAll: true, tgIds: new Set(),   // 백업 대상 바꾸는 중인 백업 드라이브와 그 초안
};

// ── 화면 뼈대 ────────────────────────────────────────────

function buildBackup() {
  $("view-backup").innerHTML = `
  <div class="page-inner">
    <h1>백업·점검</h1>
    <p class="lead"><b>백업</b>은 보관 드라이브의 사진을 다른 외장하드(백업 드라이브)에 한 벌 더 복사해 두는 것입니다.
      보관 → 백업 한 방향으로만 복사하고, 백업 드라이브의 파일은 덮어쓰거나 지우지 않습니다.
      <b>점검</b>은 드라이브의 파일을 다시 읽어 기록과 같은지(손상·누락이 없는지) 확인합니다. 점검은 읽기만 합니다.</p>
    <div id="bk-task" class="card" hidden></div>
    <div class="card"><h2>백업</h2><div id="bk-list"></div></div>
    <div class="card"><h2>점검</h2>
      <p class="hint">몇 달에 한 번 점검하세요. 손상된 파일이 있으면 다른 드라이브(백업 등)의 정상본으로 되살릴 수 있습니다.
        점검은 파일을 모두 다시 읽으므로 사진이 많으면 오래 걸립니다(멈춰도 다음에 이어서 합니다).</p>
      <div id="vf-list"></div></div>
    <div id="vf-report" class="card" hidden></div>
  </div>`;
}

// ── 백업 목록 ────────────────────────────────────────────

function targetsLine(b, busy) {
  const chosen = b.parts.filter((p) => p.target).map((p) => p.label);
  const text = b.targets_all ? "모든 보관 드라이브 <span class=\"muted\">(나중에 등록하는 보관 드라이브 포함)</span>"
    : esc(chosen.join(", ") || "없음");
  if (BK.tgEdit !== b.drive_id) {
    const dis = !b.connected || busy;
    const why = !b.connected ? `${esc(b.label)}을(를) 연결하면 바꿀 수 있습니다` : busy ? "다른 작업이 진행 중입니다" : "";
    return `<p>백업 대상: <b>${text}</b> <button class="small" data-act="bk-tg-edit" data-id="${esc(b.drive_id)}" ${dis ? "disabled" : ""}>바꾸기</button>
      ${why ? `<span class="muted">${why}</span>` : ""}</p>`;
  }
  const boxes = b.parts.map((p) => `<label class="inline"><input type="checkbox" data-tg-id="${esc(p.drive_id)}"
      ${BK.tgIds.has(p.drive_id) ? "checked" : ""} ${BK.tgAll ? "disabled" : ""}> ${esc(p.label)}</label>`).join(" ");
  const none = !BK.tgAll && !BK.tgIds.size;
  return `<div class="bk-targets"><p><b>${esc(b.label)}에 백업할 보관 드라이브</b></p>
    <label class="block"><input type="radio" name="tg-mode" data-tg-mode="all" ${BK.tgAll ? "checked" : ""}> 모든 보관 드라이브
      <span class="muted">— 나중에 등록하는 보관 드라이브도 자동으로 포함</span></label>
    <label class="block"><input type="radio" name="tg-mode" data-tg-mode="pick" ${BK.tgAll ? "" : "checked"}> 고른 보관 드라이브만:</label>
    <div class="indent">${boxes}</div>
    <p class="hint">대상에서 뺀 보관 드라이브의 사진은 이 백업 드라이브에 새로 복사하지 않습니다. 이미 복사해 둔 사본은 지우지 않고 그대로 둡니다.</p>
    <div class="actions"><button class="primary" data-act="bk-tg-save" data-id="${esc(b.drive_id)}" ${none ? "disabled" : ""}>저장</button>
      <button data-act="bk-tg-cancel">취소</button>${none ? '<span class="muted">하나 이상 고르세요</span>' : ""}</div></div>`;
}

function backupCard(b) {
  const busy = isRunning(UI.status?.task);
  const rows = b.parts.map((p) => !p.target
    ? `<tr class="muted"><td>${esc(p.label)}</td><td class="num">${fmtNum(p.files)}</td><td class="num">${fmtNum(p.backed_up)}</td>
       <td class="num">—</td><td>백업 대상 아님</td></tr>`
    : `<tr><td>${esc(p.label)} ${p.connected ? "" : '<span class="muted">(연결 안 됨)</span>'}</td>
      <td class="num">${fmtNum(p.files)}</td><td class="num">${fmtNum(p.backed_up)}</td>
      <td class="num">${p.pending ? `<b>${fmtNum(p.pending)}</b> <span class="muted">${size(p.pending_bytes)}</span>` : "0"}</td>
      <td>${p.pending && !p.connected ? `${esc(p.label)} 연결 시 백업 가능` : p.pending ? "" : "모두 백업됨"}</td></tr>`).join("");
  const why = !b.connected ? `${esc(b.label)}을(를) 연결하면 백업할 수 있습니다`
    : busy ? "다른 작업이 진행 중입니다"
    : !b.pending ? (b.waiting ? "연결된 보관 드라이브의 사진은 모두 백업되어 있습니다" : "모두 백업되어 있습니다") : "";
  const space = b.connected && b.free != null
    ? `남은 공간 ${size(b.free)}` + (b.pending_bytes > b.free ? ' — <b class="warn-text">부족합니다 (들어가는 만큼 복사하고 멈춥니다)</b>' : "")
    : "";
  return `<div class="bk-drive">
    <h3>${esc(b.label)} <small>${b.connected ? `<span class="on-text">● 연결됨</span> · ${esc(b.path || "")}` : "○ 연결 안 됨"}</small></h3>
    <p class="muted">마지막 백업: ${b.last_backup_at ? esc(when(b.last_backup_at)) : "아직 없음"}${space ? " · " + space : ""}</p>
    ${targetsLine(b, busy)}
    <table class="tbl"><tr><th>보관 드라이브</th><th class="num">사진·동영상</th><th class="num">백업됨</th><th class="num">남음</th><th></th></tr>${rows}</table>
    <div class="actions"><button class="primary" data-act="bk-start" data-id="${esc(b.drive_id)}" ${why ? "disabled" : ""}>
      백업 시작 (${fmtNum(b.pending)}개, ${size(b.pending_bytes)})</button><span class="muted">${why}</span></div>
  </div>`;
}

function renderBackupList() {
  const o = BK.overview;
  if (!o) return;
  let html;
  if (!o.backups.length) {
    html = `<p>등록된 백업 드라이브가 없습니다. 보관 드라이브와 <b>다른</b> 외장하드(보관 드라이브 이상 용량)를
      <a href="#/drives">드라이브</a> 화면에서 <b>백업용</b>으로 등록하세요.</p>`;
  } else {
    html = o.backups.map(backupCard).join("");
  }
  setHTML($("bk-list"), html);
}

// ── 점검 목록 ────────────────────────────────────────────

function renderCheckList() {
  const c = BK.checks;
  if (!c) return;
  const busy = isRunning(UI.status?.task);
  if (!c.drives.length) { setHTML($("vf-list"), "<p>등록된 드라이브가 없습니다.</p>"); return; }
  const rows = c.drives.map((d) => {
    const dis = !d.connected || busy || !d.files ? "disabled" : "";
    const start = d.unfinished
      ? `<button class="primary small" data-act="vf-start" data-id="${esc(d.drive_id)}" ${dis}>이어서 점검</button>
         <button class="small" data-act="vf-restart" data-id="${esc(d.drive_id)}" ${dis}>처음부터</button>`
      : `<button class="small primary" data-act="vf-start" data-id="${esc(d.drive_id)}" ${dis}>점검 시작</button>`;
    const view = d.last_verified_at || d.unfinished
      ? `<button class="small" data-act="vf-view" data-id="${esc(d.drive_id)}" ${!d.connected || busy ? "disabled" : ""}>결과 보기</button>` : "";
    return `<tr><td>${esc(d.label)} <span class="muted">${ROLE_KO[d.role] || d.role}</span></td>
      <td>${d.connected ? '<span class="on-text">● 연결됨</span>' : '<span class="muted">○ 연결 안 됨</span>'}</td>
      <td class="num">${fmtNum(d.files)}</td>
      <td>${d.last_verified_at ? esc(when(d.last_verified_at)) : '<span class="muted">아직 없음</span>'}
        ${d.summary ? `<br><small class="muted">${esc(d.summary)}</small>` : ""}${d.unfinished ? '<br><small class="warn-text">점검이 중간에 멈춰 있습니다</small>' : ""}</td>
      <td>${start} ${view}</td></tr>`;
  }).join("");
  setHTML($("vf-list"), `<table class="tbl"><tr><th>드라이브</th><th>상태</th><th class="num">파일</th><th>마지막 점검</th><th></th></tr>${rows}</table>`);
}

// ── 점검 결과와 되살리기 ─────────────────────────────────

function renderReport() {
  const box = $("vf-report"), r = BK.report;
  box.hidden = !r;
  if (!r) return;
  const cell = (n, label, cls = "") => `<div class="stat ${cls}"><b>${fmtNum(n)}</b><span>${label}</span></div>`;
  const rows = r.problems.map((p) => {
    const can = p.sources.length > 0;
    return `<tr><td>${can ? `<input type="checkbox" data-pick="${esc(p.path)}" ${BK.picked.has(p.path) ? "checked" : ""}>` : ""}</td>
      <td class="${p.status === "corrupt" ? "warn-text" : ""}">${esc(p.status_ko)}</td><td class="path">${esc(p.path)}</td>
      <td>${can ? "정상본: " + esc(p.sources.join(", ")) : '<span class="muted">정상본 없음</span>'}</td></tr>`;
  }).join("");
  const more = r.problem_count > r.problems.length ? `<p class="muted">… 외 ${fmtNum(r.problem_count - r.problems.length)}개 (전체 목록은 드라이브의 점검 기록 파일)</p>` : "";
  const n = BK.picked.size;
  const restoreBtns = !r.restorable ? "" : BK.confirmRestore
    ? `<p class="confirm">고른 ${fmtNum(n)}개를 정상본으로 되살립니다. 정상본을 먼저 복사·검증한 뒤, 손상된 파일은 지우지 않고
        <code>.photoarchive/quarantine</code> 폴더로 옮겨 둡니다. 정상본이 있는 드라이브가 연결되어 있어야 합니다.</p>
       <button class="primary" data-act="vf-restore-yes">예, 되살립니다</button> <button data-act="vf-restore-no">아니요</button>`
    : `<button class="primary" data-act="vf-restore" ${n ? "" : "disabled"}>고른 ${fmtNum(n)}개 되살리기</button>
       <button class="small" data-act="vf-pick-all">되살릴 수 있는 것 모두 고르기</button>`;
  const unreg = r.unregistered_count
    ? `<details><summary>미등록 파일 ${fmtNum(r.unregistered_count)}개 (기록에 없는 파일, 그대로 둠)</summary>
        <ul class="plain">${r.unregistered.map((x) => `<li class="path">${esc(x)}</li>`).join("")}</ul></details>` : "";
  setHTML(box, `<h2>점검 결과: ${esc(r.drive_label)} <small>${r.status === "done" ? "완료" : "중간에 멈춤 — 이어서 점검할 수 있습니다"}
      · ${esc(r.started_at.replace("T", " "))} 시작</small></h2>
    <div class="stats">${cell(r.ok, "정상", "ok")}${cell(r.corrupt, "손상", r.corrupt ? "warn" : "")}${cell(r.missing, "누락", r.missing ? "warn" : "")}
      ${r.restored ? cell(r.restored, "되살림", "ok") : ""}${cell(r.unregistered_count, "미등록")}</div>
    ${r.problems.length ? `<table class="tbl"><tr><th></th><th>상태</th><th>위치</th><th>되살리기</th></tr>${rows}</table>${more}`
      : r.status === "done" ? '<p class="ok-text">손상·누락된 파일이 없습니다.</p>' : ""}
    <div class="actions">${restoreBtns}<button class="small" data-act="vf-close">닫기</button></div>
    ${unreg}${r.log_path ? `<p class="hint">기록 파일: <span class="path">${esc(r.log_path)}</span></p>` : ""}`);
}

async function showReport(driveId, data) {
  BK.reportDrive = driveId;
  BK.report = data || await getJSON(`/api/verify/${encodeURIComponent(driveId)}/report`);
  BK.picked.clear();
  BK.confirmRestore = false;
  renderReport();
  $("vf-report").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ── 작업 진행 ────────────────────────────────────────────

const BK_TITLE = { backup: "백업", verify: "점검", restore: "되살리기" };

async function startBkTask(kind, body) {
  const t = await post(`/api/tasks/${kind}`, body);
  BK.confirmCancel = false;
  BK.task = t;
  renderBkTask();
  bkLoop();
}

async function bkLoop() {
  if (BK.looping) return;
  BK.looping = true;
  try {
    for (;;) {
      const t = (await getJSON("/api/task")).task;
      if (!isBkTask(t)) break;
      const was = BK.task;
      BK.task = t;
      if (was && was.id === t.id && isRunning(was) && !isRunning(t)) bkFinished(t);
      renderBkTask();
      if (!isRunning(t) || UI.view !== "backup") break;
      await sleep(TASK_MS);
    }
  } catch { /* 연결 끊김은 상태 확인(app.js)이 알려 준다 */ } finally {
    BK.looping = false;
  }
}

function bkFinished(t) {
  BK.confirmCancel = false;
  loadBackup().catch(() => {});
  refreshStatus().catch(() => {});
  if (t.kind === "verify" && t.result) showReport(t.params.drive_id, t.result).catch(() => {});
  if (t.kind === "restore" && t.result && BK.reportDrive) showReport(BK.reportDrive).catch(() => {});
}

function renderBkTask() {
  const box = $("bk-task"), t = BK.task;
  const show = !!t && (isRunning(t) || t.id > BK.dismissed);
  box.hidden = !show;
  if (!show) { box.dataset.key = ""; return; }
  const name = BK_TITLE[t.kind] + (t.params?.label ? ` · ${t.params.label}` : "");
  if (isRunning(t)) {
    const paused = t.status === "paused";
    const key = `p${t.id}-${t.status}-${BK.confirmCancel}`;
    if (box.dataset.key !== key) {
      box.dataset.key = key;
      const buttons = BK.confirmCancel
        ? `<p class="confirm">지금 처리 중인 파일까지 안전하게 마치고 멈춥니다. 다시 시작하면 남은 것부터 이어서 합니다.</p>
           <button class="danger" data-act="bk-cancel-yes">예, 멈춥니다</button> <button data-act="bk-cancel-no">아니요, 계속합니다</button>`
        : (paused ? '<button class="primary" data-act="bk-continue">계속</button>' : '<button data-act="bk-pause">일시정지</button>')
          + ' <button data-act="bk-cancel">멈추기</button>';
      box.innerHTML = `<h2 id="bk-title"></h2><div class="bar big"><div id="bk-bar"></div></div>
        <div class="pg-nums"><span id="bk-count"></span><span id="bk-bytes"></span><span id="bk-eta"></span></div>
        <div id="bk-current" class="pg-current path"></div><div class="actions">${buttons}</div>
        <p class="hint">브라우저 창을 닫아도 프로그램이 켜져 있으면 작업은 계속됩니다.</p>`;
    }
    $("bk-title").textContent = `${name} ${paused ? "일시정지됨" : t.finishing ? "마무리 중" : "진행 중"}`;
    const ratio = t.finishing ? 1 : t.bytes_total ? t.bytes_done / t.bytes_total : t.total ? t.done / t.total : 0;
    $("bk-bar").style.width = (Math.min(1, ratio) * 100).toFixed(1) + "%";
    $("bk-count").textContent = t.total ? `${fmtNum(t.done)} / ${fmtNum(t.total)}개` : "준비 중…";
    $("bk-bytes").textContent = t.bytes_total ? `${size(t.bytes_done)} / ${size(t.bytes_total)}` : "";
    $("bk-eta").textContent = paused || t.finishing ? "" : t.eta != null ? `남은 시간 약 ${fmtEta(t.eta)}` : "";
    $("bk-current").textContent = t.current || "";
    box.classList.toggle("paused", paused);
    return;
  }
  const key = `r${t.id}-${t.status}`;
  if (box.dataset.key === key) return;
  box.dataset.key = key;
  box.classList.remove("paused");
  const close = '<div class="actions"><button data-act="bk-dismiss">닫기</button></div>';
  if (t.status === "error") { box.innerHTML = `<h2 class="warn">${esc(name)}을(를) 할 수 없습니다</h2><p>${esc(t.error || "")}</p>${close}`; return; }
  if (!t.result) { box.innerHTML = `<h2>${esc(name)}을(를) 멈췄습니다</h2><p>다시 시작하면 이어서 합니다.</p>${close}`; return; }
  const r = t.result;
  if (t.kind === "backup") {
    const excluded = r.excluded?.length ? `<li class="muted">백업 대상 아님: ${esc(r.excluded.join(", "))}</li>` : "";
    const parts = excluded + r.parts.map((p) => `<li><b>${esc(p.label)}</b>: ${p.connected
      ? `이번에 ${fmtNum(p.copied)}개 복사 (${size(p.copied_bytes)}) · 백업됨 ${fmtNum(p.backed_up + p.copied)} / ${fmtNum(p.files)}`
      : `연결 안 됨 — ${fmtNum(p.pending)}개는 ${esc(p.label)} 연결 시 백업 가능`}
      ${p.only_in_backup_count ? `<br><small class="muted">보관 드라이브에는 없고 백업에만 있는 파일 ${fmtNum(p.only_in_backup_count)}개 (지우지 않고 그대로 둠)</small>` : ""}
      ${p.error_count ? `<br><small class="warn-text">오류 ${fmtNum(p.error_count)}개: ${p.errors.slice(0, 5).map((e) => esc(e.path) + " — " + esc(e.why)).join("<br>")}</small>` : ""}</li>`).join("");
    const state = { done: "백업을 마쳤습니다", interrupted: "백업을 중간에 멈췄습니다 (다시 시작하면 이어서 합니다)",
      stopped_no_space: "백업 드라이브 공간이 부족해 멈췄습니다",
      storage_missing: "보관 드라이브 연결이 끊겨 멈췄습니다 (다시 연결하고 백업을 시작하면 남은 것만 복사합니다)",
      backup_missing: "백업 드라이브 연결이 끊겨 멈췄습니다 (다시 연결하고 백업을 시작하면 남은 것만 복사합니다)" }[r.status] || r.status;
    const notes = r.notes?.length ? `<div class="banner warn">지난번 백업이 끊긴 채 끝나 직전 사본을 다시 확인했습니다.<br>
      ${r.notes.map(esc).join("<br>")}</div>` : "";
    box.innerHTML = `<h2 class="${r.status === "done" ? "ok" : "warn"}">${esc(state)} → ${esc(r.backup_label)}</h2>${notes}<ul class="plain">${parts}</ul>
      ${r.log_path ? `<p class="hint">기록 파일: <span class="path">${esc(r.log_path)}</span></p>` : ""}${close}`;
  } else if (t.kind === "verify" && r.status === "drive_missing") {
    box.innerHTML = `<h2 class="warn">${esc(r.drive_label)} 연결이 끊겨 점검을 멈췄습니다</h2>
      <p>파일을 '누락'으로 잘못 적지 않도록 그 자리에서 멈췄습니다. 케이블·전원을 확인하고 다시 연결한 뒤 점검을 시작하면 이어서 합니다.</p>${close}`;
  } else if (t.kind === "verify") {
    box.innerHTML = `<h2 class="${r.problem_count ? "warn" : "ok"}">${esc(r.drive_label)} 점검 ${r.status === "done" ? "완료" : "중간에 멈춤"}</h2>
      <p>정상 ${fmtNum(r.ok)} · 손상 ${fmtNum(r.corrupt)} · 누락 ${fmtNum(r.missing)} · 미등록 ${fmtNum(r.unregistered_count)} — 아래 '점검 결과'를 보세요.</p>${close}`;
  } else {
    box.innerHTML = `<h2 class="${r.failed.length ? "warn" : "ok"}">${esc(r.drive_label)} 되살리기 결과</h2>
      <p>되살림 ${fmtNum(r.restored.length)}개 · 격리한 손상본 ${fmtNum(r.quarantined.length)}개 · 실패 ${fmtNum(r.failed.length)}개</p>
      ${r.failed.length ? `<ul class="plain">${r.failed.slice(0, 20).map((f) => `<li class="path">${esc(f.path)} — ${esc(f.why)}</li>`).join("")}</ul>` : ""}${close}`;
  }
}

// ── 불러오기·연결 ────────────────────────────────────────

async function loadBackup() {
  const [o, c] = await Promise.all([getJSON("/api/backup/overview"), getJSON("/api/verify/overview")]);
  BK.overview = o;
  BK.checks = c;
  renderBackupList();
  renderCheckList();
}

function enterBackup() {
  renderBackupList();
  renderCheckList();
  loadBackup().catch((e) => toast(e.message));
  const t = UI.status?.task;
  if (isBkTask(t)) { BK.task = BK.task && BK.task.id === t.id ? BK.task : t; renderBkTask(); if (isRunning(t)) bkLoop(); }
}

function onBackupStatus(st) {
  const t = st.task;
  if (isBkTask(t) && isRunning(t) && UI.view === "backup") bkLoop();
  const key = st.drives.map((d) => [d.drive_id, d.connected].join(",")).join("|") + (isRunning(t) ? "busy" : "");
  if (key !== BK.statusKey) {
    BK.statusKey = key;
    if (UI.view === "backup") loadBackup().catch(() => {});
  }
}

function initBackup() {
  buildBackup();
  bindActs($("view-backup"), {
    "bk-start": (b) => startBkTask("backup", { backup_id: b.dataset.id }),
    "vf-start": (b) => startBkTask("verify", { drive_id: b.dataset.id }),
    "vf-restart": (b) => startBkTask("verify", { drive_id: b.dataset.id, restart: true }),
    "vf-view": (b) => showReport(b.dataset.id),
    "vf-close": () => { BK.report = null; renderReport(); },
    "vf-pick-all": () => {
      for (const p of BK.report.problems) if (p.sources.length) BK.picked.add(p.path);
      renderReport();
    },
    "vf-restore": () => { BK.confirmRestore = true; renderReport(); },
    "vf-restore-no": () => { BK.confirmRestore = false; renderReport(); },
    "vf-restore-yes": async () => {
      BK.confirmRestore = false;
      await startBkTask("restore", { drive_id: BK.reportDrive, paths: [...BK.picked] });
      BK.picked.clear();
      renderReport();
    },
    "bk-tg-edit": (b) => {
      const d = BK.overview.backups.find((x) => x.drive_id === b.dataset.id);
      BK.tgEdit = d.drive_id;
      BK.tgAll = d.targets_all;
      BK.tgIds = new Set(d.parts.filter((p) => p.target).map((p) => p.drive_id));
      renderBackupList();
    },
    "bk-tg-cancel": () => { BK.tgEdit = null; renderBackupList(); },
    "bk-tg-save": async (b) => {
      await post(`/api/backup/${encodeURIComponent(b.dataset.id)}/targets`, { all: BK.tgAll, storage_ids: [...BK.tgIds] });
      BK.tgEdit = null;
      toast("백업 대상을 저장했습니다");
      await loadBackup();
    },
    "bk-pause": () => post("/api/task/pause"),
    "bk-continue": () => post("/api/task/continue"),
    "bk-cancel": () => { BK.confirmCancel = true; renderBkTask(); },
    "bk-cancel-no": () => { BK.confirmCancel = false; renderBkTask(); },
    "bk-cancel-yes": () => { BK.confirmCancel = false; return post("/api/task/cancel"); },
    "bk-dismiss": () => { BK.dismissed = BK.task.id; renderBkTask(); },
  });
  // 되살릴 파일 고르기 (체크 상자는 data-act를 쓰지 않는다: bindActs가 click 기본 동작을 막으면 체크가 되돌아가므로)
  $("view-backup").addEventListener("change", (e) => {
    const mode = e.target.closest("[data-tg-mode]"), tg = e.target.closest("[data-tg-id]");
    if (mode) { BK.tgAll = mode.dataset.tgMode === "all"; renderBackupList(); return; }
    if (tg) { if (tg.checked) BK.tgIds.add(tg.dataset.tgId); else BK.tgIds.delete(tg.dataset.tgId); renderBackupList(); return; }
    const b = e.target.closest("[data-pick]");
    if (!b) return;
    if (b.checked) BK.picked.add(b.dataset.pick); else BK.picked.delete(b.dataset.pick);
    BK.confirmRestore = false;
    renderReport();
  });
}
