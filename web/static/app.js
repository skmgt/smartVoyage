/* ============================================================
   SmartVoyage · Web 前端逻辑
   原生 JS，无第三方依赖；与 app.py 提供的 JSON 接口通信
   主链路：bootstrap() 拉取智能体/历史 → sendMessage() 调 /api/chat
           → 渲染回复、快捷选项与追问弹框
   ============================================================ */

// 前端运行态：消息、智能体卡片、请求中标记、后端是否就绪
const state = {
  messages: [],
  agents: [],
  busy: false,
  backendReady: false,
  // 多轮行程向导：{session_id, question, selected:Set, busy}
  wizard: null,
};

// 一次性缓存 DOM 节点，避免每次渲染都重复查询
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
  // 所有来自模型/接口的文本都先转义，避免 XSS；再把换行与 Markdown 子集转成 HTML
  return String(value ?? "").replace(/[&<>"']/g, (char) => ESCAPE_MAP[char]);
}

function formatProse(text) {
  // 仅支持行内代码、粗体、二级/三级标题、无序列表；其余内容按段落 + <br> 渲染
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
  // 用 ``` 切分普通文本与代码块；奇数段是代码，转义后放进 <pre><code>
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
  // 消息时间戳只显示 HH:MM，统一按 Asia/Shanghai 时区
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
  // 顶栏时钟每秒刷新；Intl 不可用时回退为占位符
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
  // 把后端 [[options: A|B]] 解析出的选项渲染成可点击 chips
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

/**
 * 渲染行程下载按钮（Word / PDF）。
 * downloads 由 /api/trip/answer 在完成时返回，形如 {docx: "/api/...", pdf: "/api/..."}。
 */
function createDownloadsEl(downloads) {
  const box = document.createElement("div");
  box.className = "downloads";

  const defs = [
    ["docx", "WORD", "Word 文档", "可继续编辑，适合再改细节"],
    ["pdf", "PDF", "PDF 文档", "版式固定，适合打印或分享"],
  ];

  defs.forEach(([key, ext, label, desc]) => {
    const url = downloads && downloads[key];
    if (!url) {
      return;
    }
    const link = document.createElement("a");
    link.className = "dl-btn";
    link.href = url;
    link.setAttribute("download", "");
    link.innerHTML = `<span class="dl-ext">${ext}</span><span class="dl-copy"><strong>${label}</strong><small>${desc}</small></span>`;
    box.appendChild(link);
  });

  return box;
}

/* ---------------- 行程方案预览（在对话里直接看，不必下载） ---------------- */

// 行程条目类型 → 中文标签，与 planner/export.py 的 _KIND_LABELS 保持一致
const PLAN_KINDS = {
  sight: "景点",
  meal: "餐饮",
  transfer: "通行",
  rest: "休息",
};

const PLAN_MODES = {
  walk: "步行",
  transit: "公交/地铁",
  metro: "地铁",
  bus: "公交",
  taxi: "打车",
  train: "火车",
  flight: "航班",
};

/** 金额统一「¥1,820」；空值给占位符，避免出现 NaN。 */
function planMoney(value) {
  if (value === null || value === undefined || value === "") {
    return "—";
  }
  const number = Number(value);
  if (!Number.isFinite(number)) {
    return "—";
  }
  return `¥${Math.round(number).toLocaleString("zh-CN")}`;
}

/** 从 ISO 时间串里取 HH:MM；日期串直接返回空。 */
function planTime(value) {
  const text = String(value || "");
  return text.length >= 16 ? text.slice(11, 16) : "—";
}

/** 日期加减：'2026-12-26' + 2 → '2026-12-28'。 */
function planAddDays(iso, offset) {
  const base = new Date(`${iso}T00:00:00`);
  if (Number.isNaN(base.getTime())) {
    return iso;
  }
  base.setDate(base.getDate() + offset);
  const pad = (n) => String(n).padStart(2, "0");
  return `${base.getFullYear()}-${pad(base.getMonth() + 1)}-${pad(base.getDate())}`;
}

/** ISO 日期 → 中文星期（周一…周日）。 */
function planWeekday(iso) {
  const base = new Date(`${iso}T00:00:00`);
  if (Number.isNaN(base.getTime())) {
    return "";
  }
  return `周${"日一二三四五六"[base.getDay()]}`;
}

/**
 * 渲染完整行程预览卡片。
 * 数据直接来自 /api/trip/answer（或 /api/chat 的短路返回）里的 itinerary，
 * 字段结构见 planner/models.py::Itinerary。
 */
function createPlanEl(itinerary, downloads) {
  if (!itinerary || !Array.isArray(itinerary.days_plan) || !itinerary.days_plan.length) {
    return null;
  }

  const request = itinerary.request || {};
  const budget = itinerary.budget || {};
  const metrics = itinerary.metrics || {};
  const start = String(itinerary.start_date || "");
  const end = start ? planAddDays(start, Math.max(0, (itinerary.days || 1) - 1)) : "";

  // 逐日天气按日期建索引：规划器会把天气 MCP 的结果回填到 itinerary.weather
  const weatherByDate = new Map(
    (itinerary.weather || []).map((item) => [String(item.date || ""), item])
  );

  // 顶部四格概览：先看结论，再看细节
  const stats = [
    ["景点", `${metrics.total_sights ?? 0} 个`],
    ["总通行", `${Number(metrics.total_travel_km || 0).toFixed(1)} km`],
    ["合计", planMoney(budget.total)],
    ["人均", planMoney(budget.per_person)],
  ]
    .map(
      ([label, value]) =>
        `<div class="plan-stat"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`
    )
    .join("");

  // 逐日时间轴：时间 + 类型徽标 + 标题 + 门票/通行
  const days = itinerary.days_plan
    .map((day, index) => {
      const iso = String(day.date || "");
      const weather = weatherByDate.get(iso);
      let weatherText = "";
      if (weather) {
        const temps = [weather.temp_low, weather.temp_high]
          .filter((value) => value !== null && value !== undefined)
          .join("~");
        weatherText = [weather.condition, temps ? `${temps}℃` : ""].filter(Boolean).join(" ");
      }

      const items = (day.items || [])
        .map((item) => {
          const kind = PLAN_KINDS[item.kind] || "安排";
          const travel = item.travel_from_prev_minutes
            ? `<span class="plan-travel">↳ ${escapeHtml(PLAN_MODES[item.travel_mode] || "前往")} ${item.travel_from_prev_minutes} 分钟${
                item.travel_distance_km
                  ? ` · ${Number(item.travel_distance_km).toFixed(1)} km`
                  : ""
              }</span>`
            : "";
          const price = Number(item.ticket_price) > 0
            ? `<span class="plan-price">${escapeHtml(planMoney(item.ticket_price))}</span>`
            : "";
          return `<li class="plan-item" data-kind="${escapeHtml(String(item.kind || "sight"))}">
            <span class="plan-time">${escapeHtml(planTime(item.start))}</span>
            <span class="plan-dot" aria-hidden="true"></span>
            <span class="plan-item-main">
              <span class="plan-item-title">
                <em>${escapeHtml(kind)}</em>
                <span class="plan-name">${escapeHtml(item.title || "")}</span>
                ${price}
              </span>
              ${travel}
            </span>
          </li>`;
        })
        .join("");

      return `<div class="plan-day">
        <div class="plan-day-head">
          <span class="plan-day-no">DAY ${index + 1}</span>
          <span class="plan-day-date">${escapeHtml(iso.slice(5))} ${escapeHtml(planWeekday(iso))}</span>
          ${weatherText ? `<span class="plan-weather${weather.is_rain ? " is-rain" : ""}">${escapeHtml(weatherText)}</span>` : ""}
          <span class="plan-window">${escapeHtml(planTime(day.window_start))}–${escapeHtml(planTime(day.window_end))}</span>
        </div>
        ${items ? `<ul class="plan-items">${items}</ul>` : '<p class="plan-empty">当天没有排入内容</p>'}
        ${
          day.warnings && day.warnings.length
            ? `<p class="plan-day-note">${escapeHtml(day.warnings.join("；"))}</p>`
            : ""
        }
      </div>`;
    })
    .join("");

  // 预算分项：只列出实际产生费用的项，全免时也保留「合计」一行
  const budgetRows = [
    ["门票", budget.tickets],
    ["城际交通", budget.intercity],
    ["住宿", budget.lodging],
    ["餐饮", budget.meals],
    ["市内交通", budget.local_transport],
  ].filter(([, value]) => Number(value) > 0);

  const budgetList = budgetRows
    .map(
      ([label, value]) =>
        `<div class="plan-row"><span>${escapeHtml(label)}</span><b>${escapeHtml(planMoney(value))}</b></div>`
    )
    .join("");
  const budgetDelta = budget.budget
    ? `<div class="plan-row plan-row-total"><span>${Number(budget.delta) >= 0 ? "预算余量" : "超出预算"}</span><b>${escapeHtml(planMoney(Math.abs(Number(budget.delta) || 0)))}</b></div>`
    : "";

  // 约束校验：把指标翻成人话，用户一眼能判断这份方案靠不靠谱
  const checks = [
    ["开放冲突", `${metrics.open_time_conflicts ?? 0} 处`],
    ["必去缺失", metrics.must_visit_missing && metrics.must_visit_missing.length
      ? metrics.must_visit_missing.join("、")
      : "无"],
    ["雨天室外", `${metrics.rain_day_outdoor_sights ?? 0} 个`],
    ["过载天数", `${metrics.overload_days ?? 0} 天`],
  ]
    .map(
      ([label, value]) =>
        `<span class="plan-check"><span>${escapeHtml(label)}</span>${escapeHtml(value)}</span>`
    )
    .join("");

  const warnings = (itinerary.warnings || []).length
    ? `<div class="plan-warn"><b>需要留意</b><ul>${itinerary.warnings
        .map((text) => `<li>${escapeHtml(text)}</li>`)
        .join("")}</ul></div>`
    : "";

  const card = document.createElement("section");
  card.className = "plan-card";

  const score = Number(metrics.constraint_score);
  const scoreText = Number.isFinite(score) ? `${Math.round(score * 100)}` : "—";

  card.innerHTML = `
    <header class="plan-head">
      <div class="plan-head-main">
        <p class="plan-kicker">ITINERARY PREVIEW</p>
        <h3 class="plan-title">${escapeHtml(itinerary.city || "")} · ${escapeHtml(String(itinerary.days || ""))} 天</h3>
        <p class="plan-sub">${escapeHtml(start)} ~ ${escapeHtml(end)}　${escapeHtml(String(request.travelers || 1))} 人${
          request.preferences && request.preferences.length
            ? `　偏好 ${escapeHtml(request.preferences.join("、"))}`
            : ""
        }</p>
      </div>
      <span class="plan-score" title="约束满足评分，满分 100"><b>${escapeHtml(scoreText)}</b><small>评分</small></span>
    </header>
    <div class="plan-stats">${stats}</div>
    <div class="plan-days">${days}</div>
    <div class="plan-panels">
      <div class="plan-panel">
        <p class="plan-panel-title">费用估算</p>
        ${budgetList}
        <div class="plan-row plan-row-total"><span>合计</span><b>${escapeHtml(planMoney(budget.total))}</b></div>
        <div class="plan-row plan-row-total"><span>人均</span><b>${escapeHtml(planMoney(budget.per_person))}</b></div>
        ${budgetDelta}
        ${
          budget.lodging_area
            ? `<p class="plan-panel-note">住宿片区：${escapeHtml(budget.lodging_area)}</p>`
            : ""
        }
      </div>
      <div class="plan-panel">
        <p class="plan-panel-title">约束校验</p>
        <div class="plan-checks">${checks}</div>
        ${
          metrics.max_daily_minutes
            ? `<p class="plan-panel-note">最长单日 ${escapeHtml(String(metrics.max_daily_minutes))} 分钟</p>`
            : ""
        }
      </div>
    </div>
    ${warnings}
    <footer class="plan-foot">
      <p class="plan-note">${escapeHtml(itinerary.data_note || "")}</p>
      <div class="plan-actions"></div>
    </footer>`;

  // 下载按钮挂在卡片底部，和预览共处一块，用户先看再决定要不要文件
  const actions = card.querySelector(".plan-actions");
  const links = createDownloadsEl(downloads);
  if (links.childElementCount) {
    actions.appendChild(links);
  } else {
    actions.remove();
  }

  return card;
}

let askDialog = null;

function closeAskDialog() {
  // 同一时间只允许一个追问弹框，关闭时同时解引用避免内存泄漏
  if (askDialog) {
    askDialog.remove();
    askDialog = null;
  }
}

function showAskDialog(ask) {
  // ask = {title, hint?, options: [string|{label,value}]}，由 app.py 从 [[ask: {...}]] 解析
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

/* ---------------- 多轮行程向导（9 步问满 → 生成方案） ---------------- */

// 槽位名 → 中文标签，用于卡片顶部的「已选」摘要
const SLOT_NAMES = {
  city: "目的地",
  start_date: "出发",
  days: "天数",
  travelers: "人数",
  budget: "预算",
  preferences: "偏好",
  must_visit: "必去",
  lodging_level: "住宿",
  meal_level: "餐饮",
};

/**
 * 取（或创建）向导遮罩层。
 * 遮罩只创建一次，后续每一问只重写 innerHTML，避免重复绑定事件。
 */
function wizardOverlay() {
  let overlay = document.querySelector(".wiz-overlay");
  if (overlay) {
    return overlay;
  }

  overlay = document.createElement("div");
  overlay.className = "wiz-overlay";

  // 事件委托：选项、关闭、下一步、输入框回车全部走这里
  overlay.addEventListener("click", (event) => {
    if (event.target === overlay) {
      closeWizard();
      return;
    }
    onWizardClick(event);
  });

  overlay.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      closeWizard();
      return;
    }
    if (
      event.key === "Enter" &&
      !event.isComposing &&
      event.target.classList.contains("wiz-input")
    ) {
      event.preventDefault();
      submitWizardInput();
    }
  });

  document.body.appendChild(overlay);
  return overlay;
}

/** 打开向导：payload = {session_id, question}，由 /api/chat 或 /api/trip/start 返回。 */
function openWizard(payload) {
  if (!payload || !payload.question) {
    return;
  }
  closeAskDialog();
  state.wizard = {
    session_id: payload.session_id,
    question: payload.question,
    selected: new Set(),
    busy: false,
  };
  renderWizard();
}

/** 关闭向导；中途关闭不保留进度，下次会重新从第 1 步开始。 */
function closeWizard() {
  document.querySelector(".wiz-overlay")?.remove();
  state.wizard = null;
}

/** 渲染当前追问卡片（进度、已选摘要、选项、输入框、错误提示）。 */
function renderWizard(error = "") {
  const wiz = state.wizard;
  if (!wiz) {
    return;
  }

  const q = wiz.question;
  const overlay = wizardOverlay();
  const progress = q.total ? Math.round(((q.step - 1) / q.total) * 100) : 0;

  // 已选槽位摘要：让用户随时知道前面定了什么
  const chosen = Object.entries(q.summary || {})
    .map(
      ([key, value]) =>
        `<span class="wiz-chip"><b>${escapeHtml(SLOT_NAMES[key] || key)}</b>${escapeHtml(value)}</span>`
    )
    .join("");

  // 选项：编号 + 标题 + 灰色描述 + 右侧单选/多选标记
  const options = (q.options || [])
    .map((option, index) => {
      const on = wiz.selected.has(option.value) ? " is-on" : "";
      return `<button class="wiz-opt${on}" type="button" data-value="${escapeHtml(option.value)}"${option.exclusive ? ' data-exclusive="1"' : ""}>
        <span class="wiz-opt-index">${String(index + 1).padStart(2, "0")}</span>
        <span class="wiz-opt-copy">
          <strong>${escapeHtml(option.label)}</strong>
          ${option.desc ? `<small>${escapeHtml(option.desc)}</small>` : ""}
        </span>
        <span class="wiz-opt-mark" aria-hidden="true"></span>
      </button>`;
    })
    .join("");

  overlay.innerHTML = `
    <div class="wiz-card${wiz.busy ? " is-busy" : ""}" role="dialog" aria-modal="true">
      <div class="wiz-progress"><span style="width:${progress}%"></span></div>
      <button class="wiz-close" type="button" aria-label="关闭向导">×</button>
      <p class="wiz-kicker">${escapeHtml(q.kicker)}</p>
      <h3 class="wiz-title">${escapeHtml(q.title)}</h3>
      ${q.hint ? `<p class="wiz-hint">${escapeHtml(q.hint)}</p>` : ""}
      ${chosen ? `<div class="wiz-chosen">${chosen}</div>` : ""}
      <div class="wiz-options">${options}</div>
      <div class="wiz-foot">
        <input class="wiz-input" type="text" placeholder="${escapeHtml(q.placeholder || "输入你的答案…")}"
          ${wiz.busy ? "disabled" : ""}>
        <button class="wiz-next" type="button" ${wiz.busy ? "disabled" : ""}>${wiz.busy ? "生成中…" : "下一步"}</button>
      </div>
      <p class="wiz-error">${escapeHtml(error || "")}</p>
      <div class="wiz-steps">STEP ${q.step} / ${q.total}</div>
    </div>`;

  if (q.multi) {
    updateWizardNextLabel();
  }

  if (!wiz.busy) {
    overlay.querySelector(".wiz-input")?.focus();
  }
}

/** 多选时把底部按钮文案改成「确认（N 项）」或「跳过」。 */
function updateWizardNextLabel() {
  const wiz = state.wizard;
  const button = document.querySelector(".wiz-next");
  if (!wiz || !button || wiz.busy) {
    return;
  }
  const count = wiz.selected.size;
  button.textContent = count ? `确认（${count} 项）` : "跳过";
}

/** 卡片点击：关闭 / 下一步 / 选项（单选立即提交，多选切换选中）。 */
function onWizardClick(event) {
  const wiz = state.wizard;
  if (!wiz || wiz.busy) {
    return;
  }

  if (event.target.closest(".wiz-close")) {
    closeWizard();
    return;
  }
  if (event.target.closest(".wiz-next")) {
    submitWizardInput();
    return;
  }

  const option = event.target.closest(".wiz-opt");
  if (!option) {
    return;
  }

  const value = option.dataset.value || "";
  // 多选：普通选项只切换选中；「没有 / 都行」这类终止项直接提交
  if (wiz.question.multi && option.dataset.exclusive !== "1") {
    if (wiz.selected.has(value)) {
      wiz.selected.delete(value);
    } else {
      wiz.selected.add(value);
    }
    option.classList.toggle("is-on", wiz.selected.has(value));
    updateWizardNextLabel();
    return;
  }

  // 单选：点击即前进，少一次确认点击，符合连续追问的节奏
  submitWizard(value);
}

/** 底部「下一步」：优先用输入框内容，其次用多选结果，最后按「都行」跳过。 */
function submitWizardInput() {
  const wiz = state.wizard;
  if (!wiz || wiz.busy) {
    return;
  }

  const input = document.querySelector(".wiz-input");
  const typed = input ? input.value.trim() : "";
  if (typed) {
    submitWizard(typed);
    return;
  }

  if (wiz.question.multi) {
    const picked = [...wiz.selected];
    submitWizard(picked.length ? picked.join("、") : "都行");
    return;
  }

  input?.focus();
}

/** 提交一步回答；成功后渲染下一问，全部完成则出方案并关闭向导。 */
async function submitWizard(value) {
  const wiz = state.wizard;
  if (!wiz || wiz.busy) {
    return;
  }

  const text = String(value || "").trim();
  if (!text) {
    return;
  }

  wiz.busy = true;
  renderWizard();

  try {
    const response = await fetch("/api/trip/answer", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: wiz.session_id,
        message: text,
        slot: wiz.question.key,
      }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || data.detail || `HTTP ${response.status}`);
    }

    if (data.done) {
      finishWizard(data);
      return;
    }
    if (data.error) {
      wiz.busy = false;
      renderWizard(data.message || "没太听懂，再试一次？");
      return;
    }

    wiz.question = data.question;
    wiz.selected = new Set();
    wiz.busy = false;
    renderWizard();
  } catch (error) {
    wiz.busy = false;
    renderWizard(`提交失败：${error.message}`);
  }
}

/** 生成完成：关闭向导，在对话里插入整份方案预览（下载按钮在卡片底部）。 */
function finishWizard(data) {
  closeWizard();
  appendMessage({
    role: "assistant",
    content: data.reply || "行程方案已生成。",
    time: nowLabel(),
    itinerary: data.itinerary || null,
    downloads: data.downloads || null,
  });
}

function createMessageEl(message) {
  // 单条消息 DOM：头像 + 气泡 + 时间 + 可选快捷选项；错误消息加 error 样式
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

  // 行程方案：把整份安排直接渲染成预览卡片，下载只是附带选项
  const plan = !isUser && message.itinerary ? createPlanEl(message.itinerary, message.downloads) : null;
  if (plan) {
    wrap.classList.add("has-plan");
    body.appendChild(plan);
  } else if (!isUser && message.downloads) {
    body.appendChild(createDownloadsEl(message.downloads));
  }

  // 追问时的快捷选项：点一下直接发送，不用再到输入框里手打
  if (!isUser && Array.isArray(message.options) && message.options.length) {
    body.appendChild(createOptionsEl(message.options));
  }

  wrap.append(avatar, body);
  return wrap;
}

function renderEmptyState() {
  // 无消息时展示引导问题；点击 chip 会走统一的 messages 事件委托
  const chips = [
    "我想出去玩几天，帮我规划一下",
    "北京今天天气怎么样？",
    "查询明天北京到上海的火车票",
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
      <p class="empty-copy">说一句「我想出去玩几天」，我会一步步问清城市、日期、人数与偏好，先给出可直接预览的完整行程，再允许下载 Word / PDF。也可以直接查天气或票务。</p>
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
  // 全量重绘消息区；消息数量不大，简单可靠优先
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
  // 增量追加一条消息，避免整页重绘导致输入框/滚动位置抖动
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
  // 等下一帧再滚，确保新节点已经完成布局
  requestAnimationFrame(() => {
    els.messages.scrollTop = els.messages.scrollHeight;
  });
}

/* ---------------- 打字指示 ---------------- */

function showTyping() {
  // 等待后端时显示三点动画；先移除旧节点避免重复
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
  // 用可选链兼容节点已被其他渲染逻辑移除的情况
  document.getElementById("typing")?.remove();
}

/* ---------------- 智能体卡片 ---------------- */

function renderAgents() {
  // 右侧网络拓扑：只展示前两个技能，避免卡片高度失控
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
  // 顶部连接指示灯：ready=true 绿色，否则红色并显示原因
  state.backendReady = Boolean(ready);
  els.conn.dataset.state = ready ? "ready" : "error";
  els.connText.textContent = ready ? "已连接" : text || "后端受限";
}

function showNotice(
  error,
  title = "后端未连接",
  message = "请先运行 <code>.venv/Scripts/python.exe app.py</code>，再访问 <code>http://127.0.0.1:8501</code>。"
) {
  // 页面顶部提示条：页面仍可浏览，但明确告知对话接口不可用及修复方式
  els.notice.hidden = false;
  els.notice.innerHTML =
    `<strong>${title}</strong>：页面可以浏览，但对话接口暂不可用。${message}` +
    (error ? `<br><span class="notice-detail">${escapeHtml(error)}</span>` : "");
}

function backendNotice(error) {
  // 根据错误文本区分“缺 Key”与“缺依赖”，给出不同的修复提示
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
  // 隐藏提示条并清空内容，避免旧的 HTML 片段残留
  els.notice.hidden = true;
  els.notice.textContent = "";
}

/* ---------------- 交互 ---------------- */

function setBusy(busy) {
  // 请求进行中禁用发送/清空/输入，避免并发请求打乱会话状态
  state.busy = busy;
  els.send.disabled = busy;
  els.reset.disabled = busy;
  els.input.disabled = busy;
}

function autoGrow() {
  // 输入框随内容自动增高，最高 140px，超过后内部滚动
  const field = els.input;
  field.style.height = "auto";
  field.style.height = `${Math.min(field.scrollHeight, 140)}px`;
  field.style.overflowY = field.scrollHeight > 140 ? "auto" : "hidden";
}

async function sendMessage(text) {
  // 对话主流程：本地回显 → POST /api/chat → 渲染回复/选项/追问弹框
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
      // 首句就把 9 项说全时，/api/chat 直接返回行程，同样走预览卡片
      itinerary: data.itinerary || null,
      downloads: data.downloads || null,
    });

    // 后端判断为规划诉求：打开 9 步向导，后续交互不再经过 /api/chat
    if (data.wizard && data.wizard.question) {
      openWizard(data.wizard);
    }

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
  // 先通知后端清空 main.py 的全局会话，再重置本地 UI；接口失败不阻塞前端清空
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
  closeWizard();
  renderMessages();
  els.input.focus();
}

/* ---------------- 初始化 ---------------- */

async function bootstrap() {
  // 页面启动：拉取 /api/bootstrap，失败时回退到内置智能体卡片并提示配置方法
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

// 表单提交：Enter 发送、Shift+Enter 换行由下面的 keydown 处理
els.composer.addEventListener("submit", (event) => {
  event.preventDefault();
  sendMessage(els.input.value);
});

// 输入时自适应高度
els.input.addEventListener("input", autoGrow);

// Enter 发送、Shift+Enter 换行；输入法组合中的 Enter 不拦截
els.input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    els.composer.requestSubmit();
  }
});

els.reset.addEventListener("click", resetConversation);

// Esc 关闭追问弹框与行程向导（只关弹层，不影响输入内容）
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    closeAskDialog();
    closeWizard();
  }
});

// 事件委托：所有快捷选项（空状态 + 消息气泡）点击后填入输入框并发送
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
