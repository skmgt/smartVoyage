/* ============================================================
   SmartVoyage · Web 前端逻辑
   原生 JS，无第三方依赖；与 app.py 提供的 JSON 接口通信
   ============================================================ */

const state = {
  messages: [],
  agents: [],
  busy: false,
  backendReady: false,
};

const els = {
  messages: document.getElementById("messages"),
  agentList: document.getElementById("agent-list"),
  agentCount: document.getElementById("agent-count"),
  input: document.getElementById("input"),
  composer: document.getElementById("composer"),
  send: document.getElementById("send"),
  reset: document.getElementById("reset"),
  notice: document.getElementById("notice"),
  conn: document.getElementById("conn"),
  connText: document.getElementById("conn-text"),
  clock: document.getElementById("clock"),
};

const TONES = ["teal", "amber", "violet"];

// 后端不可达时（例如直接双击打开 index.html）仍然展示完整的智能体卡片
const FALLBACK_AGENTS = [
  {
    title: "天气查询",
    name: "WeatherQueryAssistant",
    description: "基于 LangChain 提供天气查询服务的助手",
    version: "1.0.0",
    gate: 5005,
    tone: "teal",
    skills: [
      { name: "execute weather query", description: "执行天气查询，返回天气数据库结果" },
    ],
  },
  {
    title: "票务查询",
    name: "TicketQueryAssistant",
    description: "基于 LangChain 提供票务查询服务的助手",
    version: "1.0.4",
    gate: 5006,
    tone: "amber",
    skills: [
      { name: "execute ticket query", description: "执行火车票、机票、演唱会票查询" },
    ],
  },
  {
    title: "票务预订",
    name: "TicketOrderAssistant",
    description: "票务预订（开发中）：MCP 预订接口尚未接入",
    version: "1.0.4",
    gate: 5007,
    tone: "violet",
    status: "planned",
    skills: [
      { name: "execute ticket order", description: "根据余票信息执行票务预订" },
    ],
  },
];

/* ---------------- 文本处理 ---------------- */

const ESCAPE_MAP = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ESCAPE_MAP[char]);
}

function formatProse(text) {
  let html = escapeHtml(text);

  html = html.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  html = html.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/^###\s+(.+)$/gm, "<h3>$1</h3>");
  html = html.replace(/^##\s+(.+)$/gm, "<h2>$1</h2>");
  html = html.replace(/^\s*[-*]\s+(.+)$/gm, "• $1");

  return html
    .split(/\n{2,}/)
    .map((block) => block.trim())
    .filter(Boolean)
    .map((block) => {
      if (/^<(h2|h3|pre|ul|ol)/.test(block)) {
        return block;
      }
      return `<p>${block.replace(/\n/g, "<br>")}</p>`;
    })
    .join("");
}

function formatContent(text) {
  const segments = String(text ?? "").split("```");
  return segments
    .map((segment, index) => {
      if (index % 2 === 1) {
        const code = segment.replace(/^[a-zA-Z0-9_+.-]*\n/, "").replace(/\n$/, "");
        return `<pre><code>${escapeHtml(code)}</code></pre>`;
      }
      return formatProse(segment);
    })
    .join("");
}

/* ---------------- 时间 ---------------- */

function nowLabel() {
  try {
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    }).format(new Date());
  } catch {
    return "";
  }
}

function tickClock() {
  try {
    els.clock.textContent = new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hourCycle: "h23",
    }).format(new Date());
  } catch {
    els.clock.textContent = "--:--";
  }
}

/* ---------------- 消息渲染 ---------------- */

function createOptionsEl(options) {
  const box = document.createElement("div");
  box.className = "chips bubble-chips";
  options.forEach((option) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "chip";
    button.dataset.q = option;
    button.textContent = option;
    box.appendChild(button);
  });
  return box;
}

/* ---------------- 追问弹框（选项 + 其他） ---------------- */

let askDialog = null;

function closeAskDialog() {
  if (askDialog) {
    askDialog.remove();
    askDialog = null;
  }
}

function showAskDialog(ask) {
  closeAskDialog();
  if (!ask || !ask.title) {
    return;
  }

  const overlay = document.createElement("div");
  overlay.className = "ask-overlay";

  const card = document.createElement("div");
  card.className = "ask-card";
  card.setAttribute("role", "dialog");
  card.setAttribute("aria-modal", "true");

  const close = document.createElement("button");
  close.type = "button";
  close.className = "ask-close";
  close.setAttribute("aria-label", "关闭");
  close.textContent = "×";
  close.addEventListener("click", closeAskDialog);

  const kicker = document.createElement("div");
  kicker.className = "ask-kicker";
  kicker.textContent = "再确认一个偏好";

  const title = document.createElement("h3");
  title.className = "ask-title";
  title.textContent = ask.title;

  card.append(close, kicker, title);

  if (ask.hint) {
    const hint = document.createElement("p");
    hint.className = "ask-hint";
    hint.textContent = ask.hint;
    card.appendChild(hint);
  }

  const list = document.createElement("div");
  list.className = "ask-options";

  (ask.options || []).forEach((option) => {
    const label = typeof option === "string" ? option : option.label;
    const value = typeof option === "string" ? option : option.value || option.label;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "ask-option";
    button.textContent = label;
    button.addEventListener("click", () => {
      closeAskDialog();
      sendMessage(value);
    });
    list.appendChild(button);
  });

  card.appendChild(list);

  // 「其他」：选项下面常驻一个输入框，直接说条件也行
  const other = document.createElement("div");
  other.className = "ask-other";

  const input = document.createElement("input");
  input.type = "text";
  input.className = "ask-input";
  input.placeholder = "其他：800 以内、早上 7 点后、只要二等座…";

  const submit = document.createElement("button");
  submit.type = "button";
  submit.className = "ask-submit";
  submit.textContent = "确定";

  other.append(input, submit);
  card.appendChild(other);

  const submitOther = () => {
    const value = input.value.trim();
    if (!value) {
      input.focus();
      return;
    }
    closeAskDialog();
    sendMessage(value);
  };
  submit.addEventListener("click", submitOther);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      submitOther();
    }
  });

  overlay.appendChild(card);
  overlay.addEventListener("click", (event) => {
    if (event.target === overlay) {
      closeAskDialog();
    }
  });

  document.body.appendChild(overlay);
  askDialog = overlay;
  title.setAttribute("tabindex", "-1");
  title.focus();
}

function createMessageEl(message) {
  const isUser = message.role === "user";
  const wrap = document.createElement("div");
  wrap.className = `msg ${isUser ? "user" : "assistant"}`;
  if (message.error) {
    wrap.classList.add("error");
  }

  const avatar = document.createElement("div");
  avatar.className = "avatar";
  avatar.setAttribute("aria-hidden", "true");
  avatar.textContent = isUser ? "YOU" : "SV";

  const body = document.createElement("div");
  body.className = "msg-body";

  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.innerHTML = formatContent(message.content);

  const meta = document.createElement("div");
  meta.className = "msg-meta";
  const author = document.createElement("span");
  author.textContent = isUser ? "YOU" : "SMARTVOYAGE";
  const time = document.createElement("span");
  time.textContent = message.time || "";
  meta.append(author, time);

  body.append(bubble, meta);

  // 追问时的快捷选项：点一下直接发送，不用再到输入框里手打
  if (!isUser && Array.isArray(message.options) && message.options.length) {
    body.appendChild(createOptionsEl(message.options));
  }

  wrap.append(avatar, body);
  return wrap;
}

function renderEmptyState() {
  const chips = [
    "北京今天天气怎么样？",
    "查询明天北京到上海的火车票",
    "推荐几个北京必去的景点",
    "查询上海到广州的机票",
  ];

  els.messages.innerHTML = `
    <div class="empty">
      <div class="radar" aria-hidden="true">
        <span class="radar-ring"></span>
        <span class="radar-ring delay"></span>
        <span class="radar-core"></span>
        <span class="radar-plane">✈</span>
      </div>
      <p class="empty-kicker">READY FOR DEPARTURE</p>
      <h2>从一个目的地开始</h2>
      <p class="empty-copy">天气、火车票、机票、演出票查询与景点推荐，交给三个协作智能体。票务预订功能开发中，敬请期待。</p>
      <div class="chips">
        ${chips
          .map(
            (question) =>
              `<button class="chip" type="button" data-q="${escapeHtml(question)}">${escapeHtml(question)}</button>`
          )
          .join("")}
      </div>
    </div>`;
}

function renderMessages() {
  els.messages.innerHTML = "";

  if (!state.messages.length) {
    renderEmptyState();
    return;
  }

  const fragment = document.createDocumentFragment();
  state.messages.forEach((message) => fragment.appendChild(createMessageEl(message)));
  els.messages.appendChild(fragment);
  scrollToBottom();
}

function appendMessage(message) {
  if (!state.messages.length) {
    els.messages.innerHTML = "";
  }
  state.messages.push(message);
  els.messages.appendChild(createMessageEl(message));
  scrollToBottom();
  // 追问弹框只对最新一条消息弹出，历史消息里的不再打扰
  if (message.ask) {
    showAskDialog(message.ask);
  }
}

function scrollToBottom() {
  requestAnimationFrame(() => {
    els.messages.scrollTop = els.messages.scrollHeight;
  });
}

/* ---------------- 打字指示 ---------------- */

function showTyping() {
  removeTyping();

  const wrap = document.createElement("div");
  wrap.className = "msg assistant";
  wrap.id = "typing";

  const avatar = document.createElement("div");
  avatar.className = "avatar";
  avatar.setAttribute("aria-hidden", "true");
  avatar.textContent = "SV";

  const body = document.createElement("div");
  body.className = "msg-body";

  const bubble = document.createElement("div");
  bubble.className = "bubble typing";
  bubble.setAttribute("aria-label", "正在生成回复");
  bubble.innerHTML = "<span></span><span></span><span></span>";

  body.appendChild(bubble);
  wrap.append(avatar, body);
  els.messages.appendChild(wrap);
  scrollToBottom();
}

function removeTyping() {
  document.getElementById("typing")?.remove();
}

/* ---------------- 智能体卡片 ---------------- */

function renderAgents() {
  els.agentCount.textContent = String(state.agents.length).padStart(2, "0");

  if (!state.agents.length) {
    els.agentList.innerHTML = '<p class="agent-empty">暂无可用智能体</p>';
    return;
  }

  els.agentList.innerHTML = state.agents
    .map((agent) => {
      const tone = TONES.includes(agent.tone) ? agent.tone : "teal";
      const planned = agent.status === "planned";
      const skills = (agent.skills || [])
        .slice(0, 2)
        .map((skill) => {
          const name = typeof skill === "string" ? skill : skill.name || "";
          const description = typeof skill === "string" ? "" : skill.description || "";
          return `<span class="skill" title="${escapeHtml(description)}">${escapeHtml(name)}</span>`;
        })
        .join("");

      return `
        <article class="agent-card${planned ? " planned" : ""}" data-tone="${tone}">
          <div class="agent-head">
            <div>
              <p class="agent-title">${escapeHtml(agent.title || agent.name || "")}</p>
              <p class="agent-id">${escapeHtml(agent.name || "")}</p>
            </div>
            <span class="status"><i></i>${planned ? "开发中" : "在线"}</span>
          </div>
          <p class="agent-desc">${escapeHtml(agent.description || "")}</p>
          <div class="agent-skills">${skills}</div>
          <div class="agent-foot">
            <span class="gate">GATE ${escapeHtml(String(agent.gate ?? ""))}</span>
            <span>${planned ? "ROADMAP" : "v" + escapeHtml(String(agent.version ?? ""))}</span>
          </div>
        </article>`;
    })
    .join("");
}

/* ---------------- 连接状态与提示 ---------------- */

function setConnection(ready, text) {
  state.backendReady = Boolean(ready);
  els.conn.dataset.state = ready ? "ready" : "error";
  els.connText.textContent = ready ? "已连接" : text || "后端受限";
}

function showNotice(
  error,
  title = "后端未连接",
  message = "请先运行 <code>.venv/Scripts/python.exe app.py</code>，再访问 <code>http://127.0.0.1:8501</code>。"
) {
  els.notice.hidden = false;
  els.notice.innerHTML =
    `<strong>${title}</strong>：页面可以浏览，但对话接口暂不可用。${message}` +
    (error ? `<br><span class="notice-detail">${escapeHtml(error)}</span>` : "");
}

function backendNotice(error) {
  const keyIssue = /API Key|LLM/i.test(error || "");
  return {
    title: keyIssue ? "LLM 未配置" : "后端未就绪",
    message: keyIssue
      ? "请复制 <code>.env.example</code> 为 <code>.env</code>，填写 <code>DASHSCOPE_API_KEY</code> 后重启 <code>app.py</code>。"
      : "请安装缺失依赖后重启 <code>app.py</code>。",
    detail: keyIssue ? "" : error,
  };
}

function clearNotice() {
  els.notice.hidden = true;
  els.notice.textContent = "";
}

/* ---------------- 交互 ---------------- */

function setBusy(busy) {
  state.busy = busy;
  els.send.disabled = busy;
  els.reset.disabled = busy;
  els.input.disabled = busy;
}

function autoGrow() {
  const field = els.input;
  field.style.height = "auto";
  field.style.height = `${Math.min(field.scrollHeight, 140)}px`;
  field.style.overflowY = field.scrollHeight > 140 ? "auto" : "hidden";
}

async function sendMessage(text) {
  const message = text.trim();
  if (!message || state.busy) {
    return;
  }

  closeAskDialog();
  setBusy(true);
  appendMessage({ role: "user", content: message, time: nowLabel() });
  els.input.value = "";
  autoGrow();
  showTyping();

  try {
    const response = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message }),
    });

    const data = await response.json().catch(() => ({}));
    removeTyping();

    if (!response.ok) {
      const detail = data.detail ? `（${data.detail}）` : "";
      const hint = data.hint ? ` ${data.hint}` : "";
      throw new Error(`${data.error || "请求失败"}${detail}${hint}`);
    }

    appendMessage({
      role: "assistant",
      content: data.reply || "（未返回内容）",
      time: nowLabel(),
      error: Boolean(data.error),
      options: Array.isArray(data.options) ? data.options : [],
      ask: data.ask && typeof data.ask === "object" ? data.ask : null,
    });

    if (data.backend && data.backend.ready === false) {
      const notice = backendNotice(data.backend.error);
      showNotice(notice.detail, notice.title, notice.message);
    }
  } catch (error) {
    removeTyping();
    appendMessage({
      role: "assistant",
      content: `请求未完成：${error.message}`,
      time: nowLabel(),
      error: true,
    });
  } finally {
    removeTyping();
    setBusy(false);
    els.input.focus();
  }
}

async function resetConversation() {
  if (state.busy) {
    return;
  }

  try {
    await fetch("/api/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
  } catch {
    // 本地界面照常清空，接口失败不阻塞
  }

  state.messages = [];
  renderMessages();
  els.input.focus();
}

/* ---------------- 初始化 ---------------- */

async function bootstrap() {
  try {
    const response = await fetch("/api/bootstrap");
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }

    const data = await response.json();
    state.agents =
      Array.isArray(data.agents) && data.agents.length ? data.agents : FALLBACK_AGENTS;
    state.messages = Array.isArray(data.messages)
      ? data.messages.map((item) => ({ ...item, time: "" }))
      : [];

    renderAgents();
    renderMessages();

    const backend = data.backend || {};
    setConnection(backend.ready, backend.ready ? "" : "后端受限");
    if (!backend.ready) {
      const notice = backendNotice(backend.error);
      showNotice(notice.detail, notice.title, notice.message);
    }
  } catch (error) {
    state.agents = FALLBACK_AGENTS;
    setConnection(false, "未连接服务");
    const localFile =
      location.protocol === "file:" || location.protocol === "oc-preview:";
    showNotice(
      localFile
        ? "当前是直接打开 HTML 文件，无法访问 /api 接口。"
        : error.message
    );
    renderAgents();
    renderMessages();
  }
}

els.composer.addEventListener("submit", (event) => {
  event.preventDefault();
  sendMessage(els.input.value);
});

els.input.addEventListener("input", autoGrow);

els.input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    els.composer.requestSubmit();
  }
});

els.reset.addEventListener("click", resetConversation);

// Esc 关闭追问弹框（只关弹框，不影响输入内容）
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    closeAskDialog();
  }
});

els.messages.addEventListener("click", (event) => {
  const chip = event.target.closest(".chip");
  if (!chip || state.busy) {
    return;
  }
  els.input.value = chip.dataset.q || chip.textContent || "";
  autoGrow();
  els.composer.requestSubmit();
});

tickClock();
setInterval(tickClock, 1000);
autoGrow();
bootstrap();
