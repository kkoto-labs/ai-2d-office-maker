const POLL_MS = 1000;
const EVENTS_POLL_MS = 2000;
const REPORT_DECAY_MS = 4000;
// 選択欄の「新しく作る」を表す値。実在のキーと衝突しない綴りにしてある。
const NEW_VALUE = "__new__";

const STATE_LABEL = {
  idle: "待機中",
  thinking: "検討中",
  working: "作業中",
  consulting: "相談中",
  reporting: "報告中",
  compacting: "整理中",
  waiting: "確認待ち",
  blocked: "拒否",
  error: "エラー",
  stalled: "無反応",
  offline: "退勤",
};

// 人が見るべき状態。要対応バー・タブの印・通知の対象になる。
const ATTENTION_STATES = new Set(["waiting", "blocked", "error", "stalled"]);
// 時間が経っても勝手に消さない状態。人が対処するか、次の動きがあるまで残す。
const STICKY_STATES = new Set(["waiting", "blocked", "error", "offline", "idle"]);
// コマンドの実行中は長くかかってよいので、無反応の閾値を別に持つ。
const RUN_TOOLS = new Set(["Bash", "PowerShell"]);

const MONITOR_DEFAULTS = { stall_minutes: 5, stall_run_minutes: 15, desktop_notify: false, context_limit: 200000 };

function monitorSettings() {
  return { ...MONITOR_DEFAULTS, ...((office && office.monitor) || {}) };
}

/** 生のstateから、実際に画面へ出す状態を求める。
 *
 *  キャラ本体とタブの「動いているか」表示が別々に鮮度判定をすると、
 *  片方だけ古い状態を出したまま取り残される。
 */
function displayState(data) {
  const ageMs = Date.now() - data.updated_at * 1000;
  let state = data.state || "idle";
  let detail = data.detail || (data.queue_len > 0 ? "指示を受け取りました" : "");
  if (!data.state && data.queue_len > 0) state = "thinking";

  // 動いているはずなのに状態が変わらないものは「無反応」として知らせる。
  // 以前は90秒で黙って待機中に戻していたため、止まっていても気づけなかった。
  if (!STICKY_STATES.has(state) && state !== "reporting") {
    const m = monitorSettings();
    const running = RUN_TOOLS.has(data.current_tool) || data.activity === "run";
    const limitMs = (running ? m.stall_run_minutes : m.stall_minutes) * 60 * 1000;
    if (ageMs > limitMs) {
      detail = `${Math.floor(ageMs / 60000)}分動きがありません: ${detail}`;
      state = "stalled";
    }
  }
  if (state === "reporting" && ageMs > REPORT_DECAY_MS) {
    state = "idle";
    detail = "待機中";
  }
  return { state, detail };
}


// オフィスの構成は config/office.json が真実源で、サーバーの /api/office 経由で
// 受け取る。以前はこのファイルにキャラ定義をベタ書きしていたため、設定を変える
// たびに server.py・hooks・ここの3箇所を直す必要があった。
let AGENTS = [];
let SUBAGENT_SPRITE = {};

let office = null;

const lastRenderedSubagentKey = {};
const lastRenderedGuestKey = {};
// ワークスペースごとに、最後に描いた回答の時刻を覚える。
const lastRenderedReportAt = {};

// --------------------------------------------------------------------------
// オフィスの読み込みと描画
// --------------------------------------------------------------------------

async function loadOffice() {
  office = await fetchOffice();
  AGENTS = office.config.agents;
  SUBAGENT_SPRITE = Object.fromEntries(
    Object.entries(office.config.subagents || {}).map(([name, meta]) => [name, meta.sprite]));
  buildRooms();
}

function buildRooms() {
  const roomsEl = document.getElementById("rooms");
  // 組み直しても、選んでいた宛先と書きかけの指示は失わないようにする。
  const previous = {};
  for (const form of roomsEl.querySelectorAll(".workspace-console")) {
    previous[form.dataset.workspace] = {
      target: form.querySelector(".instruct-target").value,
      text: form.querySelector(".instruct-input").value,
    };
  }

  // エージェントは設定画面で増減するので、毎回まっさらに組み直す。
  roomsEl.innerHTML = "";
  for (const key of Object.keys(lastRenderedSubagentKey)) delete lastRenderedSubagentKey[key];

  // 担当ワークスペースごとにフロアを分ける。別のリポジトリを見ている人が
  // 同じ場所に混ざっていると、どの成果物の話をしているのか読めなくなる。
  const workspaces = office.config.workspaces || {};
  const byWorkspace = new Map();
  for (const agent of AGENTS) {
    const key = (agent.workspaces || [])[0] || "";
    if (!byWorkspace.has(key)) byWorkspace.set(key, []);
    byWorkspace.get(key).push(agent);
  }

  const allDepts = [];
  for (const [workspaceKey, members] of byWorkspace) {
    const floor = document.createElement("section");
    floor.className = "workspace-floor";
    floor.dataset.workspace = workspaceKey;

    const workspace = workspaces[workspaceKey] || {};

    // ワークスペースが1つしかないなら見出しは足さない。分ける意味がないため。
    const head = byWorkspace.size > 1 ? `
      <div class="workspace-floor-head">
        <span class="workspace-floor-name">${escapeHtml(workspace.name || workspaceKey || "未設定")}</span>
        <code class="workspace-floor-path">${escapeHtml(workspace.path || "")}</code>
        <span class="workspace-floor-count">${members.length}人</span>
      </div>` : "";

    // 指示はワークスペースごとに出す。宛先もそのフロアの人だけに絞る。
    // 全員が1つの欄に並んでいると、別のリポジトリの担当へ誤って投げてしまう。
    floor.innerHTML = `${head}
      <form class="workspace-console" data-workspace="${escapeHtml(workspaceKey)}">
        <select class="instruct-target">${members.map((a) =>
          `<option value="${escapeHtml(a.id)}">${escapeHtml(a.dept)} - ${escapeHtml(a.name)}</option>`).join("")}</select>
        <textarea class="instruct-input" rows="2"
          placeholder="${escapeHtml(workspace.name || "このワークスペース")}への指示を入力..."></textarea>
        <button type="submit">指示を送る</button>
      </form>
      <div class="instruct-status" data-status="${escapeHtml(workspaceKey)}"></div>
      <div class="rooms-group"></div>
      <div class="console-reply" data-reply="${escapeHtml(workspaceKey)}">
        <h2 class="reply-title">回答</h2>
        <div class="reply-text">まだ報告はありません。</div>
      </div>`;

    const group = floor.querySelector(".rooms-group");
    roomsEl.appendChild(floor);

    const saved = previous[workspaceKey];
    if (saved) {
      const select = floor.querySelector(".instruct-target");
      if (members.some((a) => a.id === saved.target)) select.value = saved.target;
      floor.querySelector(".instruct-input").value = saved.text;
    }
    wireConsole(floor);

    const byDept = new Map();
    for (const agent of members) {
      if (!byDept.has(agent.dept)) byDept.set(agent.dept, []);
      byDept.get(agent.dept).push(agent);
    }

    for (const [dept, deptMembers] of byDept) {
      if (!allDepts.includes(dept)) allDepts.push(dept);
      const room = document.createElement("section");
      room.className = "room";
      room.dataset.dept = dept;
      room.innerHTML = `<div class="room-label">${escapeHtml(dept)}</div>`
        + deptMembers.map(deskUnitHtml).join("");
      group.appendChild(room);

      for (const agent of deptMembers) {
        document.getElementById(`sprite-${agent.id}`).style.backgroundImage =
          `url("assets/characters/${agent.sprite}")`;
      }
    }
  }

  document.getElementById("topbar-sub").textContent = allDepts.join("・");
  buildWorkspaceTabs([...byWorkspace.keys()], workspaces);
}

// いま見ているワークスペース。タブを切り替えても、設定変更で組み直しても保つ。
let activeWorkspace = null;
// 各ワークスペースで最後に確認した報告の時刻。これより新しければ未読。
const seenReportAt = {};
// 直近のポーリング結果。タブの状況表示はここを見る。
let lastAgentData = {};

function buildWorkspaceTabs(keys, workspaces) {
  const bar = document.getElementById("workspace-tabs");
  // 1つしかないなら切り替える先が無い。タブを出さず、そのまま表示する。
  bar.hidden = keys.length < 2;
  bar.innerHTML = "";
  if (!keys.includes(activeWorkspace)) activeWorkspace = keys[0] ?? null;

  for (const key of keys) {
    const workspace = workspaces[key] || {};
    const tab = document.createElement("button");
    tab.type = "button";
    tab.className = "workspace-tab";
    tab.dataset.tab = key;
    tab.innerHTML = `
      <span class="tab-pulse"></span>
      <span class="tab-name">${escapeHtml(workspace.name || key || "未設定")}</span>
      <span class="tab-badge" hidden>●</span>`;
    tab.addEventListener("click", () => selectWorkspace(key));
    bar.appendChild(tab);
  }
  applyWorkspaceVisibility();
}

function selectWorkspace(key) {
  activeWorkspace = key;
  // 開いた時点で、そのワークスペースの報告は読んだものとして扱う。
  seenReportAt[key] = latestReportAt(key);
  applyWorkspaceVisibility();
}

function workspaceOf(agent) {
  return (agent.workspaces || [])[0] || "";
}

function latestReportAt(key) {
  let latest = 0;
  for (const agent of AGENTS) {
    if (workspaceOf(agent) !== key) continue;
    const data = lastAgentData[agent.id];
    if (data && data.last_report_at > latest) latest = data.last_report_at;
  }
  return latest;
}

function applyWorkspaceVisibility() {
  const single = document.getElementById("workspace-tabs").hidden;
  for (const floor of document.querySelectorAll(".workspace-floor")) {
    floor.hidden = !single && floor.dataset.workspace !== activeWorkspace;
  }
  for (const tab of document.querySelectorAll(".workspace-tab")) {
    tab.classList.toggle("active", tab.dataset.tab === activeWorkspace);
  }
  updateWorkspaceTabs();
}

/** タブに「動いているか」と「未読の報告があるか」を出す。
 *
 *  裏で走らせているワークスペースが終わったことに気づけないと、切り替えて
 *  確認しに行くきっかけが無い。
 */
function updateWorkspaceTabs() {
  for (const tab of document.querySelectorAll(".workspace-tab")) {
    const key = tab.dataset.tab;
    const members = AGENTS.filter((a) => workspaceOf(a) === key);

    const busy = members.some((a) => {
      const data = lastAgentData[a.id];
      return !!data && displayState(data).state !== "idle";
    });
    tab.classList.toggle("busy", busy);
    tab.classList.toggle("attention", members.some((a) => {
      const data = lastAgentData[a.id];
      return !!data && ATTENTION_STATES.has(displayState(data).state);
    }));

    const latest = latestReportAt(key);
    if (key === activeWorkspace) seenReportAt[key] = latest;
    tab.querySelector(".tab-badge").hidden = latest <= (seenReportAt[key] ?? 0);
  }
}

/** 指示を送るAPI呼び出し。指示ボックスと質問モーダルの両方から使う。 */
function sendInstruction(agentId, instruction) {
  return fetch("/instruct", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ instruction, agent_id: agentId }),
  });
}

/** フロアごとの指示ボックスを動かす。 */
function wireConsole(floor) {
  const form = floor.querySelector(".workspace-console");
  const input = form.querySelector(".instruct-input");
  const select = form.querySelector(".instruct-target");
  const button = form.querySelector("button");
  const statusEl = floor.querySelector("[data-status]");

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const instruction = input.value.trim();
    if (!instruction) return;
    const agentId = select.value;

    button.disabled = true;
    statusEl.textContent = "送信中...";
    try {
      const res = await sendInstruction(agentId, instruction);
      if (res.ok) {
        const name = AGENTS.find((a) => a.id === agentId);
        statusEl.textContent = `${name ? name.name : agentId}に指示を送りました。`;
        input.value = "";
      } else {
        const err = await res.json().catch(() => ({}));
        statusEl.textContent = `送信失敗: ${err.error || res.status}`;
      }
    } catch (err) {
      statusEl.textContent = `送信エラー: ${err.message}`;
    } finally {
      button.disabled = false;
    }
  });
}

function deskUnitHtml(agent) {
  return `
    <div class="desk-unit" data-agent="${escapeHtml(agent.id)}">
      <div class="desk">
        <div class="monitor"><div class="monitor-screen"></div></div>
        <div class="character" id="char-${agent.id}">
          <div class="speech-bubble" id="bubble-${agent.id}"></div>
          <div class="thinking-dots" id="dots-${agent.id}"><span></span><span></span><span></span></div>
          <div class="shadow"></div>
          <div class="sprite" id="sprite-${agent.id}"></div>
          <div class="nameplate">
            <span class="nameplate-name">${escapeHtml(agent.name)}</span>
            <span class="nameplate-role">${escapeHtml(agent.role)}</span>
          </div>
        </div>
      </div>
      <div class="status-badge" id="status-${agent.id}">
        <span class="status-dot"></span>
        <span class="status-text">読み込み中...</span>
      </div>
      <button type="button" class="skills-button" data-skills-agent="${escapeHtml(agent.id)}"
        title="このキャラのセッションが認識しているスキル">🧩 スキル</button>
      <div class="subagents" id="subagents-${agent.id}"></div>
    </div>`;
}

async function poll() {
  try {
    const res = await fetch(`../state/agents.json?t=${Date.now()}`, { cache: "no-store" });
    const data = await res.json();
    render(data.agents || {});
    renderGuests(data.guests || {});
    renderAttention(data.agents || {}, data.guests || {});
  } catch (e) {
    // state file not available yet; keep last rendered view
  } finally {
    setTimeout(poll, POLL_MS);
  }
}

function render(agentsData) {
  lastAgentData = agentsData;
  // 回答はワークスペースごとに出す。指示を出した場所で答えが返るほうが追える。
  const latestByWorkspace = new Map();

  for (const agent of AGENTS) {
    // 作ったばかりのエージェントは状態ファイルにまだ現れない。データが無い＝
    // 読み込み中ではなく「まだ一度も動いていない」なので、そう表示する。
    const data = agentsData[agent.id] || { state: "idle", detail: "未出社", updated_at: 0 };
    renderAgent(agent, data);
    if (!agentsData[agent.id]) continue;
    if (data.last_report) {
      const key = (agent.workspaces || [])[0] || "";
      const current = latestByWorkspace.get(key);
      if (!current || data.last_report_at > current.at) {
        latestByWorkspace.set(key, {
          name: agent.name, dept: agent.dept, agentId: agent.id,
          text: data.last_report, at: data.last_report_at,
        });
      }
    }
  }

  for (const [key, report] of latestByWorkspace) renderReport(key, report);
  updateWorkspaceTabs();
}

// このオフィスの管理外で動いている claude。設定に無いので配席もできず、
// 指示も出せない。ロビーに立ち寄っている人として、別枠で見せる。
const GUEST_SPRITES = [
  "pipo-charachip011.png", "pipo-charachip012.png", "pipo-charachip013.png",
  "pipo-charachip014.png", "pipo-charachip019.png", "pipo-charachip022.png",
];

function guestSprite(sessionId) {
  // 同じセッションには毎回同じ見た目を割り当てたいので、IDから決める。
  let hash = 0;
  for (const ch of sessionId) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  return GUEST_SPRITES[hash % GUEST_SPRITES.length];
}

function renderGuests(guests) {
  const lobby = document.getElementById("lobby");
  const entries = Object.values(guests);
  lobby.hidden = entries.length === 0;
  if (!entries.length) {
    lastRenderedGuestKey.key = "";
    return;
  }

  // 中身が変わったときだけ描き直す。毎秒作り直すとアニメーションが途切れる。
  const key = entries.map((g) => `${g.session}:${g.harness}:${g.state}:${g.detail}:${contextPercent(g.context)}`).sort().join("|");
  if (lastRenderedGuestKey.key === key) return;
  lastRenderedGuestKey.key = key;

  lobby.querySelector(".lobby-count").textContent = `${entries.length}人`;
  const list = lobby.querySelector(".lobby-list");
  list.innerHTML = "";
  for (const guest of entries) {
    const el = document.createElement("div");
    el.className = `guest ${guest.state}${ATTENTION_STATES.has(guest.state) ? " attention" : ""}`;
    el.innerHTML = `
      <div class="guest-sprite" style="background-image: url('assets/characters/${guestSprite(guest.session)}')"></div>
      <div class="guest-text">
        <span class="guest-name"><span class="harness-tag ${guest.harness === "codex" ? "codex" : "claude"}">${guest.harness === "codex" ? "Codex" : "Claude"}</span>${escapeHtml(guest.folder)}</span>
        <span class="guest-detail">${escapeHtml(STATE_LABEL[guest.state] || guest.state)}・${escapeHtml(guest.detail)}</span>
        ${contextGaugeHtml(guest.context)}
      </div>`;
    el.title = `${guest.cwd}\nセッション ${guest.short}`;
    const skillsButton = document.createElement("button");
    skillsButton.type = "button";
    skillsButton.className = "guest-adopt";
    skillsButton.textContent = "スキル";
    skillsButton.dataset.skillsSession = guest.session;
    skillsButton.dataset.skillsLabel = `${guest.harness === "codex" ? "Codex" : "Claude"}: ${guest.folder}`;
    el.appendChild(skillsButton);
    el.appendChild(adoptButton(guest));
    list.appendChild(el);
  }
}

function adoptButton(guest) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "guest-adopt";
  button.textContent = "迎え入れる";
  button.addEventListener("click", () => openAdopt(guest));
  return button;
}

// ---- 迎え入れ -------------------------------------------------------------

let adoptTarget = null;

function openAdopt(guest) {
  adoptTarget = guest;
  const config = office.config;
  const depts = Object.keys(config.departments || {});
  // このセッションの作業先が、すでにワークスペースとして登録されているか。
  // 設定上のパスは "." のような相対表記なので、解決済みの絶対パスで比べる。
  const known = Object.entries(office.workspace_paths || {})
    .find(([, abs]) => sameFolder(abs, guest.cwd));

  const workspaceOptions = Object.entries(config.workspaces || {})
    .map(([key, w]) => `<option value="${escapeHtml(key)}"${
      known && known[0] === key ? " selected" : ""}>${escapeHtml(w.name)}</option>`).join("");

  document.getElementById("adopt-body").innerHTML = `
    <div class="adopt-who">
      <div class="guest-sprite" style="background-image: url('assets/characters/${guestSprite(guest.session)}')"></div>
      <div class="nav-text">
        <span class="nav-name">${escapeHtml(guest.folder)}</span>
        <span class="nav-dept">セッション ${escapeHtml(guest.short)}</span>
      </div>
    </div>
    <p class="hint"><code>${escapeHtml(guest.cwd)}</code></p>
    ${guest.state !== "idle" ? `<p class="warn">このセッションはまだ動いているようです。
      ターミナル側を終了してから迎え入れてください。動いたまま指示を送ると、
      同じ会話に2つのプロセスが書き込んで壊れます。</p>` : ""}

    <div class="field-grid">
      <label class="field"><span>名前</span>
        <input type="text" id="adopt-name" value="${escapeHtml(guest.folder)}" maxlength="40" /></label>
      <label class="field"><span>役職</span>
        <input type="text" id="adopt-role" value="担当" maxlength="40" /></label>
    </div>

    <label class="field"><span>配属する部署</span>
      <select id="adopt-dept">
        ${depts.map((d) => `<option value="${escapeHtml(d)}">${escapeHtml(d)}</option>`).join("")}
        <option value="${NEW_VALUE}">＋ 新しい部署をつくる…</option>
      </select></label>

    <label class="field"><span>ワークスペース</span>
      <select id="adopt-workspace">
        ${workspaceOptions}
        <option value="${NEW_VALUE}"${known ? "" : " selected"}>＋ このフォルダを新しいワークスペースにする</option>
      </select>
      <small class="hint">${known
        ? "このフォルダは登録済みです。既存のワークスペースに配属できます。"
        : "未登録のフォルダなので、新しいワークスペースとして追加します。"}</small></label>
  `;

  setAdoptStatus("");
  document.getElementById("adopt-modal").hidden = false;
}

function sameFolder(a, b) {
  // 区切り文字・末尾のスラッシュ・大文字小文字を揃えて比べる（Windows想定）。
  const norm = (p) => String(p || "").replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
  return norm(a) === norm(b);
}

function closeAdopt() {
  document.getElementById("adopt-modal").hidden = true;
  adoptTarget = null;
}

function setAdoptStatus(text, isError) {
  const el = document.getElementById("adopt-status");
  el.textContent = text;
  el.classList.toggle("error", Boolean(isError));
}

async function confirmAdopt() {
  if (!adoptTarget) return;
  const button = document.getElementById("adopt-confirm");

  let dept = document.getElementById("adopt-dept").value;
  if (dept === NEW_VALUE) {
    dept = (window.prompt("新しい部署の名前") || "").trim();
    if (!dept) return;
  }
  const workspaceValue = document.getElementById("adopt-workspace").value;

  button.disabled = true;
  setAdoptStatus("迎え入れています...");
  try {
    const res = await fetch("/api/adopt", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session: adoptTarget.session,
        cwd: adoptTarget.cwd,
        name: document.getElementById("adopt-name").value.trim(),
        role: document.getElementById("adopt-role").value.trim(),
        dept,
        sprite: guestSprite(adoptTarget.session),
        workspace: workspaceValue === NEW_VALUE
          ? { name: adoptTarget.folder }
          : { key: workspaceValue },
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setAdoptStatus(data.error || `迎え入れに失敗しました (${res.status})`, true);
      return;
    }
    // 迎え入れた先のワークスペースを開いて、配属先がすぐ見えるようにする。
    await loadOffice();
    selectWorkspace(data.workspace);
    closeAdopt();
  } catch (e) {
    setAdoptStatus(`エラー: ${e.message}`, true);
  } finally {
    button.disabled = false;
  }
}

function setupAdopt() {
  document.getElementById("adopt-close").addEventListener("click", closeAdopt);
  document.getElementById("adopt-cancel").addEventListener("click", closeAdopt);
  document.getElementById("adopt-confirm").addEventListener("click", confirmAdopt);
  document.getElementById("adopt-modal").addEventListener("click", (e) => {
    if (e.target.id === "adopt-modal") closeAdopt();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeAdopt();
  });
}

// 選択式の確認が複数同時に来た場合、1つずつ順番にモーダルで出す。
const questionQueue = [];
let questionModalOpen = false;
// 表示中(または直前に表示した)質問。閉じる時にlocalStorageへ既読を記録するために使う。
let currentQuestion = null;

// last_report は次の応答が来るまで state/agents.json に残り続けるので、
// リロードするたびに同じ質問がまた出てくる。既読/回答済みをブラウザ側に
// 覚えさせておき、同じ report(agentId + at)なら再ポップアップさせない。
const QUESTION_SEEN_PREFIX = "aimieruka:question-seen:";

function isQuestionHandled(agentId, at) {
  try {
    return localStorage.getItem(QUESTION_SEEN_PREFIX + agentId) === String(at);
  } catch {
    return false;
  }
}

function markQuestionHandled(agentId, at) {
  try {
    localStorage.setItem(QUESTION_SEEN_PREFIX + agentId, String(at));
  } catch {
    // localStorageが使えなくても、モーダル表示自体は諦めない。
  }
}

function setupQuestionModal() {
  document.getElementById("question-close").addEventListener("click", closeQuestionModal);
  document.getElementById("question-later").addEventListener("click", closeQuestionModal);
  document.getElementById("question-modal").addEventListener("click", (e) => {
    if (e.target.id === "question-modal") closeQuestionModal();
  });
}

function queueQuestionModal(payload) {
  if (!payload.agentId) return;
  questionQueue.push(payload);
  if (!questionModalOpen) showNextQuestion();
}

function showNextQuestion() {
  const payload = questionQueue.shift();
  if (!payload) {
    questionModalOpen = false;
    currentQuestion = null;
    return;
  }
  questionModalOpen = true;
  currentQuestion = payload;

  const { agentId, agentName, dept, question, options } = payload;
  document.getElementById("question-title").textContent = `${agentName}からの確認`;

  const body = document.getElementById("question-body");
  body.innerHTML = `
    <p class="question-who">${escapeHtml(dept)}・${escapeHtml(agentName)}</p>
    <p class="question-text">${escapeHtml(question).replace(/\n/g, "<br>")}</p>
    <div class="question-options"></div>
    <div class="question-free">
      <input type="text" class="question-free-input" placeholder="他の答えを書く" />
      <button type="button" class="btn-ghost question-free-send">送信</button>
    </div>`;

  const optionsEl = body.querySelector(".question-options");
  for (const option of options) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-primary question-option";
    btn.textContent = option;
    btn.addEventListener("click", () => answerQuestion(agentId, option));
    optionsEl.appendChild(btn);
  }

  const freeInput = body.querySelector(".question-free-input");
  const sendFree = () => {
    const value = freeInput.value.trim();
    if (value) answerQuestion(agentId, value);
  };
  body.querySelector(".question-free-send").addEventListener("click", sendFree);
  freeInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") sendFree();
  });

  document.getElementById("question-status").textContent = "";
  document.getElementById("question-modal").hidden = false;
}

function closeQuestionModal() {
  document.getElementById("question-modal").hidden = true;
  questionModalOpen = false;
  if (currentQuestion) markQuestionHandled(currentQuestion.agentId, currentQuestion.at);
  currentQuestion = null;
  if (questionQueue.length) showNextQuestion();
}

async function answerQuestion(agentId, answer) {
  const statusEl = document.getElementById("question-status");
  statusEl.textContent = "送信中...";
  try {
    const res = await sendInstruction(agentId, answer);
    if (res.ok) {
      closeQuestionModal();
    } else {
      const err = await res.json().catch(() => ({}));
      statusEl.textContent = `送信失敗: ${err.error || res.status}`;
    }
  } catch (err) {
    statusEl.textContent = `送信エラー: ${err.message}`;
  }
}

function renderAgent(agent, data) {
  const { state, detail } = displayState(data);

  const charEl = document.getElementById(`char-${agent.id}`);
  const bubbleEl = document.getElementById(`bubble-${agent.id}`);
  const statusEl = document.getElementById(`status-${agent.id}`);
  if (!charEl) return;

  // 状態（待機/作業/相談…）に加えて、何をしている作業なのかで動きを変える。
  // 「作業中」だけでは、書いているのか読んでいるのかが見て分からない。
  const activity = state === "working" ? (data.activity || "think") : state;
  charEl.className = `character ${state} act-${activity}`;

  bubbleEl.textContent = detail;
  bubbleEl.classList.toggle("show",
    state === "working" || state === "consulting" || state === "reporting"
    || state === "compacting" || ATTENTION_STATES.has(state));

  statusEl.className = `status-badge ${state}`;
  let statusText = STATE_LABEL[state] || state;
  if (data.queue_len > 0) statusText += ` (待ち${data.queue_len}件)`;
  statusEl.querySelector(".status-text").textContent = statusText;
  charEl.classList.toggle("attention", ATTENTION_STATES.has(state));
  renderContext(agent.id, data);

  renderSubagents(agent.id, data.active_subagents || []);
}

function renderSubagents(agentId, activeSubagents) {
  const container = document.getElementById(`subagents-${agentId}`);
  if (!container) return;

  // Only touch the DOM when the set of active subagents actually changes.
  // Rebuilding on every poll tick would restart each badge's CSS animation,
  // producing a flicker instead of a smooth pulse.
  const key = activeSubagents.map((s) => s.id).sort().join(",");
  if (lastRenderedSubagentKey[agentId] === key) return;
  lastRenderedSubagentKey[agentId] = key;

  container.innerHTML = "";
  for (const sub of activeSubagents) {
    const sprite = SUBAGENT_SPRITE[sub.type] || SUBAGENT_SPRITE_DEFAULT;
    const el = document.createElement("div");
    el.className = "subagent-character";
    el.innerHTML = `
      <div class="subagent-sprite" style="background-image: url('assets/characters/${sprite}')"></div>
      <div class="subagent-label">${escapeHtml(sub.type)}</div>
    `;
    container.appendChild(el);
  }
}

// 報告の末尾にこの形式があれば、社長への選択式の確認だと分かる。
// [SHACHO_QUESTION]\n質問\n1. 選択肢A\n2. 選択肢B\n[/SHACHO_QUESTION]
const QUESTION_RE = /\[SHACHO_QUESTION\]\s*([\s\S]*?)\[\/SHACHO_QUESTION\]/;

// 選択肢の行頭記号は「1.」「A:」「①」など、モデルが書く形がまちまちなので
// 数字・英字のどちらでも受け付ける。記号が無い行も、最初の選択肢が
// 見つかった後に出てくるものは選択肢として扱う。
const OPTION_LINE_RE = /^(?:\d+|[A-Za-zＡ-Ｚａ-ｚ])[.)．、:：]\s*(.+)$/;

// 「1. B: 内容」のように番号とラベルを二重に付ける書き方もあるので、
// 先頭の記号は消えなくなるまで（最大2段まで）剥がす。
function stripOptionPrefix(line) {
  let text = line;
  for (let i = 0; i < 2; i++) {
    const m = OPTION_LINE_RE.exec(text);
    if (!m) break;
    text = m[1].trim();
  }
  return text;
}

function parseQuestion(text) {
  const m = QUESTION_RE.exec(text || "");
  if (!m) return null;

  const lines = m[1].split("\n").map((l) => l.trim()).filter(Boolean);
  if (!lines.length) return null;

  let splitAt = lines.findIndex((l) => OPTION_LINE_RE.test(l));
  if (splitAt <= 0) splitAt = 1; // 記号付きの行が見当たらなければ、先頭1行を質問文とみなす。

  const questionLines = lines.slice(0, splitAt);
  const options = lines.slice(splitAt).map(stripOptionPrefix);
  if (!options.length) return null;

  return {
    question: questionLines.join("\n"),
    options,
    rest: (text.slice(0, m.index) + text.slice(m.index + m[0].length)).trim(),
  };
}

function renderReport(workspaceKey, report) {
  if (lastRenderedReportAt[workspaceKey] === report.at) return;
  const panel = document.querySelector(`[data-reply="${CSS.escape(workspaceKey)}"]`);
  if (!panel) return;
  lastRenderedReportAt[workspaceKey] = report.at;

  const parsed = parseQuestion(report.text);
  panel.querySelector(".reply-title").textContent = `${report.name}（${report.dept}）からの回答`;
  panel.querySelector(".reply-text").innerHTML =
    renderMarkdown(parsed ? (parsed.rest || "（質問はポップアップで確認してください）") : report.text);

  if (parsed && !isQuestionHandled(report.agentId, report.at)) {
    queueQuestionModal({
      agentId: report.agentId, agentName: report.name, dept: report.dept,
      question: parsed.question, options: parsed.options, at: report.at,
    });
  }
}

function renderInline(str) {
  return str
    .replace(/`([^`]+?)`/g, "<code>$1</code>")
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/(?<!\*)\*(?!\*)([^*]+?)\*(?!\*)/g, "<em>$1</em>");
}

function renderMarkdown(raw) {
  const lines = escapeHtml(raw).split("\n");
  let html = "";
  let listType = null;

  const closeList = () => {
    if (listType) {
      html += `</${listType}>`;
      listType = null;
    }
  };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (line === "") {
      closeList();
      continue;
    }
    const numMatch = line.match(/^\d+\.\s+(.*)$/);
    const bulletMatch = line.match(/^[-*]\s+(.*)$/);
    const headingMatch = line.match(/^(#{1,4})\s+(.*)$/);

    if (headingMatch) {
      closeList();
      const level = Math.min(headingMatch[1].length + 3, 6);
      html += `<h${level}>${renderInline(headingMatch[2])}</h${level}>`;
    } else if (numMatch) {
      if (listType !== "ol") {
        closeList();
        html += "<ol>";
        listType = "ol";
      }
      html += `<li>${renderInline(numMatch[1])}</li>`;
    } else if (bulletMatch) {
      if (listType !== "ul") {
        closeList();
        html += "<ul>";
        listType = "ul";
      }
      html += `<li>${renderInline(bulletMatch[1])}</li>`;
    } else {
      closeList();
      html += `<p>${renderInline(line)}</p>`;
    }
  }
  closeList();
  return html;
}

// --------------------------------------------------------------------------
// コンテキストのゲージ
// --------------------------------------------------------------------------

function contextPercent(context) {
  if (!context || !context.tokens) return null;
  const limit = context.limit || monitorSettings().context_limit;
  return Math.min(100, Math.round((context.tokens / limit) * 100));
}

function contextGaugeHtml(context) {
  const pct = contextPercent(context);
  if (pct === null) return "";
  const level = pct >= 85 ? "high" : pct >= 60 ? "mid" : "low";
  const title = `コンテキスト ${context.tokens.toLocaleString()} / ${(context.limit || 0).toLocaleString()} トークン`
    + (context.model ? `（${context.model}）` : "");
  return `<div class="ctx-gauge ${level}" title="${escapeHtml(title)}">
    <div class="ctx-fill" style="width:${pct}%"></div><span class="ctx-label">${pct}%</span></div>`;
}

const lastRenderedContextKey = {};

function renderContext(agentId, data) {
  const statusEl = document.getElementById(`status-${agentId}`);
  if (!statusEl) return;
  const compactions = data.compactions || 0;
  const key = `${contextPercent(data.context)}:${compactions}:${data.model || ""}`;
  if (lastRenderedContextKey[agentId] === key) return;
  lastRenderedContextKey[agentId] = key;

  let el = document.getElementById(`ctx-${agentId}`);
  if (!el) {
    el = document.createElement("div");
    el.id = `ctx-${agentId}`;
    el.className = "ctx-wrap";
    statusEl.insertAdjacentElement("afterend", el);
  }
  const notes = [];
  if (compactions) notes.push(`圧縮${compactions}回`);
  if (data.model) notes.push(data.model);
  el.innerHTML = contextGaugeHtml(data.context)
    + (notes.length ? `<div class="ctx-note">${escapeHtml(notes.join("・"))}</div>` : "");
}

// --------------------------------------------------------------------------
// 要対応バー
// --------------------------------------------------------------------------

let notifiedAttention = new Set();

function renderAttention(agentsData, guests) {
  const items = [];
  for (const agent of AGENTS) {
    const data = agentsData[agent.id];
    if (!data) continue;
    const { state, detail } = displayState(data);
    if (ATTENTION_STATES.has(state)) {
      items.push({ key: `a:${agent.id}:${state}`, kind: state, name: agent.name, detail,
                   workspace: workspaceOf(agent) });
    }
  }
  for (const guest of Object.values(guests)) {
    if (ATTENTION_STATES.has(guest.state)) {
      items.push({ key: `g:${guest.session}:${guest.state}`, kind: guest.state,
                   name: `${guest.harness === "codex" ? "Codex" : "ロビー"}: ${guest.folder}`, detail: guest.detail, workspace: null });
    }
  }

  const bar = document.getElementById("attention-bar");
  bar.hidden = items.length === 0;
  document.title = items.length ? `(${items.length}) AI見える化オフィス` : "AI見える化オフィス";

  const list = bar.querySelector(".attention-list");
  const key = items.map((i) => `${i.key}:${i.detail}`).join("|");
  if (bar.dataset.key !== key) {
    bar.dataset.key = key;
    bar.querySelector(".attention-count").textContent = `要対応 ${items.length}件`;
    list.innerHTML = "";
    for (const item of items) {
      const el = document.createElement("button");
      el.type = "button";
      el.className = `attention-item ${item.kind}`;
      el.innerHTML = `<span class="attention-kind">${escapeHtml(STATE_LABEL[item.kind])}</span>
        <span class="attention-name">${escapeHtml(item.name)}</span>
        <span class="attention-detail">${escapeHtml(item.detail)}</span>`;
      el.addEventListener("click", () => {
        if (item.workspace !== null) selectWorkspace(item.workspace);
        else document.getElementById("lobby").scrollIntoView({ behavior: "smooth" });
      });
      list.appendChild(el);
    }
  }
  notifyAttention(items);
}

function notifyAttention(items) {
  const current = new Set(items.map((i) => i.key));
  const fresh = items.filter((i) => !notifiedAttention.has(i.key));
  notifiedAttention = current;
  if (!fresh.length || !monitorSettings().desktop_notify) return;
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  for (const item of fresh.slice(0, 3)) {
    new Notification(`${STATE_LABEL[item.kind]}: ${item.name}`, { body: item.detail, tag: item.key });
  }
}

// --------------------------------------------------------------------------
// タイムライン
// --------------------------------------------------------------------------

const KIND_LABEL = {
  prompt: "指示", tool: "ツール", error: "失敗", blocked: "拒否", waiting: "確認待ち",
  stop: "応答", subagent: "部下", compact: "圧縮", model: "モデル", session: "セッション", info: "通知",
};
const KIND_ICON = {
  prompt: "💬", tool: "🔧", error: "❗", blocked: "✋", waiting: "❓",
  stop: "✅", subagent: "👥", compact: "🗜", model: "🔁", session: "🚪", info: "ℹ",
};
const TIMELINE_MAX = 400;

let timelineEvents = [];
let timelineSince = 0;
const timelineFilter = { who: "", kind: "" };

async function pollEvents() {
  try {
    const res = await fetch(`/api/events?since=${timelineSince}&limit=${TIMELINE_MAX}`, { cache: "no-store" });
    if (res.ok) {
      const data = await res.json();
      const events = data.events || [];
      if (events.length) {
        timelineEvents = timelineEvents.concat(events).slice(-TIMELINE_MAX);
        timelineSince = events[events.length - 1].ts;
        renderTimeline();
      }
    }
  } catch (e) {
    // サーバーが再起動中など。次の巡回でまた取りに行く。
  } finally {
    setTimeout(pollEvents, EVENTS_POLL_MS);
  }
}

function eventWho(ev) {
  if (ev.agent) {
    const agent = AGENTS.find((a) => a.id === ev.agent);
    return { key: `a:${ev.agent}`, label: agent ? agent.name : ev.agent };
  }
  const short = (ev.session || "").slice(0, 8);
  const name = ev.harness === "codex" ? "Codex" : "ロビー";
  return { key: `s:${ev.session}`, label: `${name} ${short}` };
}

function formatDuration(ms) {
  if (ms === undefined || ms === null) return "";
  if (ms < 1000) return `${ms}ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}秒`;
  return `${Math.floor(ms / 60000)}分${Math.round((ms % 60000) / 1000)}秒`;
}

function renderTimeline() {
  // 絞り込みの選択肢は、届いたイベントに出てくる相手から作る。
  const whoSelect = document.getElementById("timeline-who");
  const known = new Map();
  for (const ev of timelineEvents) {
    const who = eventWho(ev);
    known.set(who.key, who.label);
  }
  const optionsKey = [...known.keys()].join("|");
  if (whoSelect.dataset.key !== optionsKey) {
    whoSelect.dataset.key = optionsKey;
    whoSelect.innerHTML = `<option value="">全員</option>`
      + [...known].map(([k, label]) => `<option value="${escapeHtml(k)}">${escapeHtml(label)}</option>`).join("");
    whoSelect.value = known.has(timelineFilter.who) ? timelineFilter.who : "";
  }

  const list = document.getElementById("timeline-list");
  const shown = timelineEvents.filter((ev) => {
    if (timelineFilter.who && eventWho(ev).key !== timelineFilter.who) return false;
    if (timelineFilter.kind === "problem") return ["error", "blocked", "waiting"].includes(ev.kind);
    if (timelineFilter.kind && ev.kind !== timelineFilter.kind) return false;
    return true;
  });

  list.innerHTML = "";
  for (let i = shown.length - 1; i >= 0; i--) {
    const ev = shown[i];
    // PreToolUse は完了側に所要時間と一緒に出るので、完了したものは畳む。
    if (ev.event === "PreToolUse" && ev.tool_use_id
        && shown.some((o) => o.tool_use_id === ev.tool_use_id && o !== ev && o.event !== "PreToolUse")) {
      continue;
    }
    const who = eventWho(ev);
    const time = new Date(ev.ts).toLocaleTimeString("ja-JP", { hour12: false });
    const li = document.createElement("li");
    li.className = `tl-item kind-${ev.kind}${ev.agent_type || ev.subagent_id ? " sub" : ""}`;
    const duration = formatDuration(ev.duration_ms);
    li.innerHTML = `<span class="tl-time">${time}</span>
      <span class="tl-icon" title="${escapeHtml(KIND_LABEL[ev.kind] || ev.kind)}">${KIND_ICON[ev.kind] || "・"}</span>
      <span class="tl-who">${escapeHtml(who.label)}</span>
      <span class="tl-duration">${duration}</span>
      <span class="tl-summary">${escapeHtml(ev.summary || ev.event)}</span>`;
    li.title = [ev.event, ev.extra].filter(Boolean).join("\n");
    list.appendChild(li);
  }
  if (!list.children.length) {
    list.innerHTML = `<li class="tl-empty">まだ何も起きていません</li>`;
  }
}

function setupTimeline() {
  const whoSelect = document.getElementById("timeline-who");
  const kindSelect = document.getElementById("timeline-kind");
  kindSelect.innerHTML = `<option value="">すべて</option><option value="problem">問題だけ</option>`
    + Object.entries(KIND_LABEL).map(([k, label]) => `<option value="${k}">${label}</option>`).join("");
  whoSelect.addEventListener("change", () => { timelineFilter.who = whoSelect.value; renderTimeline(); });
  kindSelect.addEventListener("change", () => { timelineFilter.kind = kindSelect.value; renderTimeline(); });
  // 開いた時点から過去1時間ぶんを見せる。全部遡ると重い。
  timelineSince = Date.now() - 60 * 60 * 1000;
  pollEvents();
}


// --------------------------------------------------------------------------
// スキル一覧
// --------------------------------------------------------------------------

const SKILL_SOURCE_ORDER = ["managed", "admin", "personal", "legacy", "synced", "project", "added", "plugin", "system", "builtin"];

async function openSkills(query, label) {
  const modal = document.getElementById("skills-modal");
  const body = document.getElementById("skills-body");
  document.getElementById("skills-title").textContent = `${label} が認識しているスキル`;
  body.innerHTML = `<p class="hint">読み込み中...</p>`;
  modal.hidden = false;
  try {
    const res = await fetch(`/api/skills?${query}`, { cache: "no-store" });
    const data = await res.json();
    if (!res.ok) {
      body.innerHTML = `<p class="warn">${escapeHtml(data.error || `読み込めません (${res.status})`)}</p>`;
      return;
    }
    body.innerHTML = skillsHtml(data);
  } catch (e) {
    body.innerHTML = `<p class="warn">読み込めません: ${escapeHtml(e.message)}</p>`;
  }
}

function skillsHtml(data) {
  const used = data.used || {};
  const usedCount = (s) => used[s.name] || used[s.invoke.slice(1)] || 0;
  const groups = new Map();
  for (const skill of data.skills) {
    if (!groups.has(skill.source)) groups.set(skill.source, []);
    groups.get(skill.source).push(skill);
  }
  const sections = SKILL_SOURCE_ORDER.filter((k) => groups.has(k)).map((source) => {
    const items = groups.get(source);
    const rows = items.map((s) => {
      const count = usedCount(s);
      const tags = [
        s.kind === "command" ? `<span class="skill-tag">コマンド</span>` : "",
        !s.model_invocable ? `<span class="skill-tag" title="Claudeは自分の判断では使わず、/名前 で呼んだときだけ動く">手動のみ</span>` : "",
        s.enabled === false ? `<span class="skill-tag off" title="~/.codex/config.toml で無効にされています">無効</span>` : "",
        count ? `<span class="skill-tag used">使用 ${count}回</span>` : "",
      ].join("");
      return `<li class="skill-row${count ? " used" : ""}" title="${escapeHtml(s.path)}">
        <div class="skill-head"><code>${escapeHtml(s.invoke)}</code>${tags}</div>
        ${s.description ? `<div class="skill-desc">${escapeHtml(s.description)}</div>` : ""}
      </li>`;
    }).join("");
    return `<section class="skill-group"><h3>${escapeHtml(items[0].source_label)}（${items.length}）</h3>
      <ul class="skill-list">${rows}</ul></section>`;
  }).join("");
  const dirs = [data.cwd, ...(data.add_dirs || [])].map((d) => `<code>${escapeHtml(d)}</code>`).join("、");
  const fromLog = data.listing_source === "log";
  const missing = data.not_loaded || [];
  const missingHtml = missing.length
    ? `<section class="skill-group not-loaded"><h3>ファイルはあるのに渡っていない（${missing.length}）</h3>
        <p class="hint">置き場所にはあるのに、このセッションには読み込まれていません。
        書式の誤り、無効化、別のフォルダ向けなどが考えられます。</p>
        <ul class="skill-list">${missing.map((s) => `<li class="skill-row" title="${escapeHtml(s.path)}">
          <div class="skill-head"><code>${escapeHtml(s.invoke)}</code>
          <span class="skill-tag off">未読み込み</span></div></li>`).join("")}</ul></section>`
    : "";
  const ai = data.harness === "codex" ? "Codex" : "Claude";
  const sourceNote = fromLog
    ? `<p class="hint">会話ログに残る「${ai} に実際に渡したスキルの一覧」です（いちばん確かな情報）。</p>`
    : `<p class="hint warn-soft">会話ログに一覧が見つからないため、置き場所のファイルから組み立てた推定です。
        ${ai === "Claude" ? "組み込みのスキルなどは含みません。" : ""}</p>`;
  const usedNote = data.harness === "codex"
    ? "「使用」は SKILL.md を読んだ回数です（Codex はスキルを使うときにこのファイルを開きます）。"
    : "「使用」は Skill ツールで呼び出した回数です。";
  return `<p class="hint">作業フォルダ: ${dirs}。全${data.skills.length}件。</p>
    ${sourceNote}
    ${sections || `<p class="hint">スキルは見つかりませんでした。</p>`}
    ${missingHtml}
    <p class="hint">${usedNote}</p>`;
}

function setupSkills() {
  const modal = document.getElementById("skills-modal");
  const close = () => { modal.hidden = true; };
  document.getElementById("skills-close").addEventListener("click", close);
  modal.addEventListener("click", (e) => { if (e.target === modal) close(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !modal.hidden) close(); });
  document.addEventListener("click", (e) => {
    const agentButton = e.target.closest("[data-skills-agent]");
    if (agentButton) {
      const id = agentButton.dataset.skillsAgent;
      const agent = AGENTS.find((a) => a.id === id);
      openSkills(`agent=${encodeURIComponent(id)}`, agent ? agent.name : id);
      return;
    }
    const sessionButton = e.target.closest("[data-skills-session]");
    if (sessionButton) {
      openSkills(`session=${encodeURIComponent(sessionButton.dataset.skillsSession)}`,
        `ロビー: ${sessionButton.dataset.skillsLabel}`);
    }
  });
}

// --------------------------------------------------------------------------
// 起動
// --------------------------------------------------------------------------

async function init() {
  setupAdopt();
  setupQuestionModal();
  setupSkills();
  try {
    await loadOffice();
  } catch (e) {
    document.getElementById("topbar-sub").textContent = `設定を読み込めません: ${e.message}`;
  }
  poll();
  setupTimeline();
}

init();
