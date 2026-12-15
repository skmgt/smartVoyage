# SmartVoyage 旅行智能助手

基于 A2A 协议与 MCP 工具的旅行助手。项目的核心交付物不是「查天气 / 查票」，
而是一份**可执行、可校验、可局部重规划的行程方案**：天气和城际票务是规划引擎的输入约束，
景点推荐由结构化 POI 库 + 约束调度产出，而不是让 LLM 直接编。

## 完整运行路径（入口 → 调用链 → 最终产物）

这一节回答三个问题：**从哪个文件启动、一路上调用了谁、最后产出什么**。
项目有三条独立但可串联的链路，先看总览，再按需跳到对应小节。

```text
┌─ 对话链路（浏览器） ───────────────────────────────────────────────┐
│ web/index.html + web/static/app.js                                 │
│   → app.py（FastAPI :8501）                                        │
│   → main.py（意图识别 / A2A 路由 / LLM 总结）                      │
│   → a2a_server/weather_server.py（:5005）                           │
│     a2a_server/ticket_server.py（:5006）                            │
│   → mcp_server/mcp_weather_server.py（:8002）                       │
│     mcp_server/mcp_ticket_server.py（:8001）                        │
│   → UApiPro 天气 / 12306 / 飞常准                                   │
│ 产物：浏览器消息气泡 + 快捷选项 + 追问弹框；进程内会话历史           │
└────────────────────────────────────────────────────────────────────┘

┌─ 行程规划链路（核心交付物） ──────────────────────────────────────┐
│ 入口 A：python -m planner.demo                                     │
│ 入口 B：POST /api/plan（app.py）                                   │
│ 入口 C：POST /api/trip/start + /api/trip/answer（9 步向导）         │
│   → planner/engine.py::ItineraryPlanner.plan()                     │
│   → poi_repo.recall → scheduler.cluster_pois → schedule_day        │
│   → budget.build_budget → constraints.evaluate                     │
│ 产物：Itinerary JSON + 模板化中文行程文本                           │
└────────────────────────────────────────────────────────────────────┘

┌─ 引导式多轮向导（一句模糊需求 → 可下载方案） ─────────────────────┐
│ web/static/app.js（向导卡片：选项 + 自由输入）                     │
│   → POST /api/chat → wizard.py::looks_like_trip_request()（规则）  │
│   → 返回 wizard.question（第 1/9 问，不经过 LLM）                  │
│   → POST /api/trip/answer × N → wizard.py::parse_answer()          │
│   → 第 9 个槽位填满 → app.py::_finalize_trip()                     │
│       → 天气 MCP @8002（失败静默降级）→ ItineraryPlanner.plan()    │
│   → GET /api/trip/download/{id}/docx|pdf → planner/export.py       │
│       → python-docx / reportlab → data/exports/*.docx|*.pdf        │
│ 产物：逐日行程方案 + Word / PDF 两种可下载文档                      │
└────────────────────────────────────────────────────────────────────┘

┌─ POI 数据准备链路（离线，可选） ──────────────────────────────────┐
│ scripts/fetch_sichuan*.py|sh → utils/osm_poi.py                    │
│   → utils/sources.py → utils/poi_align.py                          │
│   → utils/poi_enrich.py → utils/poi_export.py                      │
│ 产物：data/poi_seed*.json（planner 的输入）                        │
└────────────────────────────────────────────────────────────────────┘
```

### 0. 本地全链路的启动顺序

依赖方向是「MCP → A2A → Web」：A2A 服务要调用 MCP，Web 要调用 A2A。
`app.py` 即使 A2A 没启动也能打开页面（会显示“后端受限”），但对话功能需要下游在线。

```bash
# 1) 天气 MCP：8002
.venv/Scripts/python.exe mcp_server/mcp_weather_server.py

# 2) 票务 MCP：8001
.venv/Scripts/python.exe mcp_server/mcp_ticket_server.py

# 3) 天气 A2A：5005
.venv/Scripts/python.exe a2a_server/weather_server.py

# 4) 票务 A2A：5006
.venv/Scripts/python.exe a2a_server/ticket_server.py

# 5) Web：8501
.venv/Scripts/python.exe app.py
```

浏览器访问 <http://127.0.0.1:8501>。如果只想用命令行对话，可以不起 Web，
直接运行 `.venv/Scripts/python.exe main.py`，但 3、4 两个 A2A 服务仍要在线。

---

### 1. 对话链路：从浏览器输入到最终回复

#### 1.1 入口文件

| 入口 | 作用 |
|---|---|
| `web/index.html` | 页面骨架；加载 `web/static/style.css` 与 `web/static/app.js` |
| `web/static/app.js` | 前端状态机：初始化、发送消息、渲染回复/选项/追问弹框 |
| `app.py` | FastAPI 服务，提供 `/api/bootstrap`、`/api/chat`、`/api/plan` 等接口 |
| `main.py` | 对话引擎：意图识别、A2A 路由、LLM 总结；也可用 `python main.py` 单独跑 CLI |

#### 1.2 启动与初始化

1. 运行 `python app.py` → `app.main_entry()` → `uvicorn.run(app, 127.0.0.1:8501)`。
2. 浏览器打开 `/` → `app.index()` 返回 `web/index.html`。
3. `app.js::bootstrap()` 请求 `GET /api/bootstrap`：
   - `app.bootstrap()` 返回应用信息、`agent_cards()`、`_engine.messages`、`backend_status()`；
   - 此时**不会**初始化 LangChain，只做依赖与 Key 的轻量检查，避免首屏卡顿。
4. 首次真正调用 `/api/chat` 时，`app.run_chat()` → `app.get_engine()`：
   - `import main`；
   - `app._skip_agent_card_fetch()` 给 `A2AClient` 打补丁，跳过启动时对 3 个 Agent Card 的网络探测；
   - `main.initialize_system()` 创建 `AgentNetwork` 与 `ChatOpenAI`，并注册 5005/5006/5007 三个地址。

#### 1.3 一条用户消息的完整调用链

以“明天北京到上海的高铁”为例：

```text
app.js::sendMessage()
  → POST /api/chat  {message}
  → app.py::chat_api()
      → 校验非空 / 长度 ≤ 2000 / LLM Key 已配置
      → app.py::run_chat()
          → main.py::process_user_input()
              → main.py::is_ticket_answer()        # 追问短答直接走票务，跳过意图识别
              → main.py::intent_agent()
                  → SmartVoyagePrompts.intent_prompt() | ChatOpenAI
                  → 输出 JSON：intents / user_queries / follow_up_message
              → 按 intent 分派
```

分派规则与下游：

| intent | 路由目标 | 下游调用链 | 最终形态 |
|---|---|---|---|
| `weather` | A2A `WeatherQueryAssistant` @5005 | `weather_server.py::handle_task` → `parse_request()`（LLM 抽城市/日期/天数）→ `get_weather()` → MCP `query_weather` @8002 → `utils/weather_client.query_weather()` → UApiPro → `format_weather_text()` | A2A artifact 文本 → `main` 用 `summarize_weather_prompt` 总结 → 前端气泡 |
| `train` / `flight` | A2A `TicketQueryAssistant` @5006 | `ticket_server.py::handle_task` → `extract_plan_params()`（LLM 抽出发地/目的地/日期/席别/预算）→ `_next_question()` 偏好追问 → `get_ticket_plan()` → MCP `plan_trip` @8001 → `train.search()` 查 12306 / `_call_variflight()` 查飞常准 / `airport_code_dao` 解析三字码 → 归一化、过滤、排序 | A2A artifact 文本 → `main` 用 `summarize_ticket_prompt` 总结；若带 `[[ask: ...]]` 则不再总结 → 前端弹框 |
| `ticket` | 同上 | 主流程把 `flight` + `train` 合并成一次 `transport=both` 查询，避免重复回复 | 同上 |
| `attraction` | 不经过 A2A | `SmartVoyagePrompts.attraction_prompt() | LLM` 直接生成 | 前端气泡（内容仅供参考，**不是**可执行行程） |
| `order` | `TicketOrderAssistant` @5007 | 当前未接入，返回“票务预订功能正在开发中” | 前端气泡 |
| `out_of_scope` | 不路由 | 直接把 `follow_up_message` 返回给用户 | 前端气泡 |

> 分派之前还有一道规则短路：如果这句话像「想出去旅游 / 帮我规划一下」这类规划诉求，
> `app.py::chat_api()` 会在 **LLM 检查之前** 直接返回 `wizard` 字段，不经过意图识别，
> 因此 LLM 未配置时向导依然可用。详见 2.1 的「入口 C」。

#### 1.4 协议标记与前端渲染

后端回复里可能带两种内部标记，`app.py` 负责剥离并转成结构化字段：

- `[[options: A|B|C]]` → `app.split_options()` → `{"options": [...]}` → `app.js::createOptionsEl()` 渲染快捷按钮；
- `[[ask: {"title": ..., "options": [...]}]]` → `app.split_ask()` → `{"ask": {...}}` → `app.js::showAskDialog()` 渲染“选项 + 其他”弹框。

这两个标记不会写入 `engine.messages` / `conversation_history`，避免污染下一轮意图识别。

#### 1.5 最终产物

- **用户可见**：`web/index.html` 中的消息气泡、快捷选项 chips、追问弹框；
- **接口返回**：`POST /api/chat` → `{"reply": ..., "options": [...], "ask": {...}|null, "error": bool, "backend": {...}}`；
- **会话状态**：`main.messages` 与 `main.conversation_history`，只存在进程内存，重启即清空；
- **日志**：`logs/app.log`（`Config.log_file`），记录意图、路由、MCP 原始响应与异常。

---

### 2. 行程规划链路：从约束到可校验的 Itinerary

这是项目的核心交付物，**不依赖 LLM**，只依赖 `pydantic` 和本地 POI 种子库。

#### 2.1 两个入口

**入口 A：命令行（最适合本地验证）**

```bash
.venv/Scripts/python.exe -m planner.demo --city 北京 --days 3 --start 2026-12-20 --budget 3000
.venv/Scripts/python.exe -m planner.demo --city 成都 --days 3 --rain-day 2 \
    --must 成都大熊猫繁育研究基地 --prefer 熊猫 市井
.venv/Scripts/python.exe -m planner.demo --city 上海 --days 2 --json
```

调用链：

```text
planner/demo.py::main()
  → 解析参数，构造 DayWeather / IntercityPlan / TripRequest
  → planner/engine.py::ItineraryPlanner.plan()
  → planner/formatting.py::itinerary_to_json() 或 itinerary_to_text()
  → 标准输出
```

**入口 B：HTTP 接口**

```bash
curl -X POST http://127.0.0.1:8501/api/plan \
  -H "Content-Type: application/json" \
  -d '{"city":"北京","start_date":"2026-12-20","days":3,"budget":3000,
       "preferences":["历史","建筑"],"must_visit":["故宫博物院"]}'
```

调用链：

```text
app.py::plan_api()
  → 校验 PlanRequest（pydantic）
  → 组装 TripRequest / IntercityPlan / DayWeather
  → app.get_planner() → ItineraryPlanner.plan()
  → Itinerary.to_dict() + itinerary_to_text()
  → JSON：{"itinerary": {...}, "text": "..."}
```

#### 2.2 `ItineraryPlanner.plan()` 内部做了什么

```text
plan(request, weather, intercity)
  1. PoiRepository.by_city(request.city)          # 城市不在种子库直接 ValueError
  2. _merge_intercity()                           # 票务到达/发车时刻自动补进请求
  3. build_day_windows()                          # 每日可用时间窗，首末日受车次/航班约束
  4. _caps()                                      # 按 pace 分配每日景点容量，首末日减一
  5. PoiRepository.recall()                       # 按偏好/必去项召回候选，限制片区配额
  6. cluster_pois()                               # 最远点种子 + k-means + 容量分配
       → avoid_closed_days()                      # 闭馆日对调
       → ensure_rain_indoor()                     # 雨天保证至少 2 个室内候选
       → optimize_clusters()                      # 最近邻路径成本局部交换
  7. _anchor()                                    # 住宿片区 / 城市中心作为每日出发点
  8. order_clusters_by_center()                   # 市中心放首日，远郊放中间日
  9. schedule_day() × N                           # 日内贪心插入景点 + 午餐/晚餐
 10. build_budget()                               # 门票/城际/住宿/餐饮/市内交通分项
 11. evaluate()                                   # 开放时间/闭馆/重叠/必去/雨天/预算指标
 12. Itinerary(...)                               # 组装最终交付物
```

关键设计：

- **分天聚类**：同一天尽量玩同一片区，减少跨区折返；容量满时放弃低优先级候选，而不是硬塞。
- **日内调度**：每个候选都要满足「开放时间 + 建议时长 + 通行耗时 + 当日时间窗」；等开门超过 `max_wait_minutes` 就换下一个。
- **雨天**：聚类阶段给室内 POI 加权、室外降权；日内优先级再加/减分。
- **餐食**：只留时间窗和就近商圈，不推荐具体餐厅，这是 MVP 的明确降级。
- **可解释**：预算分项、约束指标、warnings 都可逐条回答“为什么”。

#### 2.3 最终产物：`Itinerary`

`planner/models.py::Itinerary.to_dict()` 输出 JSON，主要字段：

| 字段 | 含义 |
|---|---|
| `id` / `version` | 行程 id；每次局部重规划 `version + 1` |
| `city` / `start_date` / `days` / `end_date` | 行程基本信息 |
| `request` | 原始 `TripRequest`，便于复盘“用户到底要什么” |
| `intercity` | 城际交通摘要、到达/离开时刻、费用 |
| `weather` | 逐日天气槽位 |
| `days_plan[]` | 每天的时间窗、`items[]`（景点/餐食/交通/休息）、通行距离、警告 |
| `budget` | 门票、城际、住宿、餐饮、市内交通、总计、人均、预算差额、建议 |
| `metrics` | 景点数、时间冲突数、必去缺失、总通行、最长单日、过载天数、雨天室外景点、约束评分 |
| `warnings` | 行程级提示（闭馆、时间不足、超预算、必去缺失等） |
| `generated_at` / `data_note` | 生成时间与数据免责声明 |

`text` 字段由 `planner/formatting.py::itinerary_to_text()` 模板化渲染，数字与 JSON 完全一致；
如需更自然的语气，可再把这段文本交给 LLM 润色，但**不要**让 LLM 重新排行程。

#### 2.4 局部重规划与备选

```text
POST /api/plan/replan
  → app.replan_api()
  → ItineraryReplanner.replace_poi(itinerary, old_poi_id, new_poi_id)
      → 校验新 POI 同城、未在其他天使用
      → 只取目标天的 POI 列表
      → schedule_day() 只重排这一天
      → build_budget() / evaluate() 全量重算
      → version + 1、generated_at 更新
  → {"itinerary": {...}, "text": "..."}

POST /api/plan/alternatives
  → app.alternatives_api()
  → ItineraryReplanner.alternatives(itinerary, poi_id, limit)
      → 同城、未使用、当天不闭馆
      → 按「标签重合度 → 距离 → 评分」排序
  → {"alternatives": [...]}
```

产物：更新后的整份 `Itinerary`（其他天保持不变）+ 新版本号；备选接口只返回 POI 列表，不修改行程。

---

### 3. POI 数据准备链路：种子库是怎么来的

规划器默认读取 `data/poi_seed.json`。如果要换城市或扩充数据，走下面这条离线链路：

```text
scripts/fetch_sichuan_parallel.py / fetch_sichuan.sh
  → data/raw/osm/*.osm.pbf                  # 下载 OSM 原始数据
utils/osm_poi.py::main()
  → data/raw/osm_pois.json                  # 提取景点候选
utils/sources.py::load_seed/load_5a/load_hefeng/load_osm()
  → list[Candidate]                         # 合并种子、5A、和风、OSM
utils/poi_align.py::align()
  → 去重、合并多源记录、补全片区/分类/室内外
utils/poi_enrich.py::enrich()
  → data/cache/poi_attrs.json               # LLM 补描述/标签/建议时长（带缓存）
utils/poi_export.py::export()
  → data/poi_seed_v2.json                   # 通过 Pydantic 校验后写出
```

最终产物是符合 `planner/models.py::Poi` 的 JSON；`PoiRepository.from_json()` 读取后
即可被 `recall()` 召回。换数据源时只要保持字段结构不变，调度器无需修改。

---

### 4. 测试与验证入口

| 命令 | 验证内容 | 最终产物 |
|---|---|---|
| `.venv/Scripts/python.exe -m unittest discover -s test -t . -v` | 规划约束、POI 管线、天气客户端 | 测试报告 + 退出码 |
| `.venv/Scripts/python.exe -m planner.demo --city 北京 --days 3` | 不调用 LLM 的完整行程 | 终端文本 |
| `.venv/Scripts/python.exe -m planner.demo --city 上海 --days 2 --json` | 结构化行程 | 终端 JSON |
| `.venv/Scripts/python.exe -m utils.spider_weather --city 北京 --days 3` | 天气实时接口 | 终端文本/JSON |

测试链路：

- `test/test_planner.py` → `planner.engine` / `scheduler` / `budget` / `constraints`；
- `test/test_weather_client.py` → `utils/weather_client`（全程 mock，不发真实请求）；
- `test/test_poi_pipeline.py` → `utils/coord_transform` / `poi_align` / `poi_export` / `osm_poi`。

---

## 行程规划引擎（核心）

新增的 `planner/` 是纯代码规划层，不依赖 LLM 和外部 API，先离线跑通：

```text
召回候选 → 按天地理聚类 → 日内时间窗调度 → 预算汇总 → 规则校验 → 结构化行程
                                                              ↓
                                                    局部重规划（版本号 +1）
```

- **输入**：城市、日期、天数、预算、人数、偏好、必去项、到达/离开时刻、逐日天气
- **输出**：`Itinerary` JSON，包含逐日 item、通行距离、预算分项、约束指标、版本号
- **决策**：同一天尽量玩同一片区；开放时间/闭馆日/建议时长/通行耗时全部参与排程；
  雨天优先室内；首末日受车次/航班时刻约束
- **降级**：住宿只给区域推荐与档位估价，餐饮只留时段与就近商圈，不接真实预订
- **边界**：MVP 覆盖北京 / 上海 / 成都，3–5 天，单用户

```bash
# 跑一份完整行程（不调用 LLM）
.venv/Scripts/python.exe -m planner.demo --city 北京 --days 3 --start 2026-12-20 --budget 3000
.venv/Scripts/python.exe -m planner.demo --city 成都 --days 3 --rain-day 2 \
    --must 成都大熊猫繁育研究基地 --prefer 熊猫 市井
.venv/Scripts/python.exe -m planner.demo --city 上海 --days 2 --json

# 约束、预算、雨天、局部重规划单测
.venv/Scripts/python.exe -m unittest discover -s test -t . -v
```

HTTP 接口（与现有对话接口并存，即使 LLM 未配置也能用）：

| 接口 | 作用 |
|---|---|
| `POST /api/plan` | 结构化约束 → 完整行程 JSON + 文本 |
| `POST /api/plan/alternatives` | 给某个景点列备选 |
| `POST /api/plan/replan` | 替换景点，只重排目标天，版本号 +1 |

`POST /api/plan` 请求示例：

```json
{
  "city": "北京",
  "start_date": "2026-12-20",
  "days": 3,
  "budget": 3000,
  "preferences": ["历史", "建筑"],
  "must_visit": ["故宫博物院"],
  "arrival_time": "2026-12-20T12:00:00",
  "departure_time": "2026-12-22T18:00:00",
  "weather": [{"date": "2026-12-21", "condition": "小雨", "is_rain": true}]
}
```

设计取舍：

- **为什么不让 LLM 直接排行程**：LLM 无法保证开放时间、预算、地理连续性和时间窗，
  也无法解释哪条约束被违反。这里把 LLM 限制在「槽位解析」和「基于已校验 JSON 的叙述」两端。
- **问题本质**：带时间窗的定向越野问题（OP-TW）简化版。用 k-means 分天 + 最近邻成本局部搜索
  + 日内贪心，不追求全局最优，但每个决策可解释、可自动校验。
- **评测指标**：开放时间冲突数、必去项缺失、总通行距离、单日过载、雨天室外景点数、预算偏差率、
  约束满足评分。跑一批需求即可聚合成评测报告。
- **数据现状**：`data/poi_seed.json` 是演示种子库，坐标采用 GCJ-02，`verified=false`
  表示尚未人工核对；开放时间与票价需以官方公告为准。后续替换 `PoiRepository.recall()`
  接高德 POI，天气接和风，攻略语料接 RAG，调度器不用改。

## 环境

- Python 3.14+
- 阿里云百炼 / DashScope API Key
- 天气查询直连 UApiPro 实时接口，**不需要本地数据库**

## 1. 配置 API Key

项目根目录已经准备好 `.env` 与 `.env.example`：

```ini
DASHSCOPE_API_KEY=sk-your-real-api-key
LLM_MODEL=qwen-plus
FLIGHT_API_KEY=your-variflight-api-key   # 飞常准，机票查询必填
# 可选：把天气接口用量归属到 UApiPro 账号；不填也能匿名调用
UAPI_KEY=
```

把 `DASHSCOPE_API_KEY` 换成自己的 Key 即可。环境变量优先级高于 `.env`。

## 2. 天气数据（实时查询，无需建表）

天气链路已从「LLM 生成 SQL → 查 MySQL `weather_data` 表」改为实时查询：

```text
用户问题 → LLM 提取城市 / 日期 / 天数 → 天气 MCP → UApiPro 实时接口
```

- 不建表、不写库，也不需要在 `.env` 配置 MySQL
- 返回当前实况 + 未来 7 天逐日预报；雨天标记会直接传给规划引擎
- 数据源：<https://uapis.cn/docs/api-reference/get-misc-weather>
- 可选设置 `UAPI_KEY`，把调用用量归属到自己的账号

命令行直接验证（不启动任何服务）：

```bash
.venv/Scripts/python.exe -m utils.spider_weather --city 北京 --days 3
.venv/Scripts/python.exe -m utils.spider_weather --city 成都 --json
```

票务查询同样直连第三方，**不再依赖本地票务表**：

- 火车票：12306 实时余票 + 票价，直达无票时自动查中转换乘
- 机票：飞常准 Aviation MCP，需要 `.env` 里配置 `FLIGHT_API_KEY`

>`sql/create_ticket_tables.sql` 是旧版本地票务表，现在仅作历史参考；`sql/create_table.sql` 会先 `DROP DATABASE`，只适合初始化全新的库。

## 3. 启动服务

按顺序在独立终端启动：

```bash
# 天气 MCP（8002，实时查询，无需数据库）
.venv/Scripts/python.exe mcp_server/mcp_weather_server.py

# 票务 MCP（8001）
.venv/Scripts/python.exe mcp_server/mcp_ticket_server.py

# 天气 A2A（5005）
.venv/Scripts/python.exe a2a_server/weather_server.py

# 票务查询 A2A（5006）
.venv/Scripts/python.exe a2a_server/ticket_server.py

# Web 页面（8501）
.venv/Scripts/python.exe app.py
```

浏览器访问 <http://127.0.0.1:8501>，接口文档在 <http://127.0.0.1:8501/api/docs>。

修改 `.env` 后需要重启 A2A 服务与 `app.py`，因为配置只在进程启动时读取。

## 端口

| 服务 | 端口 |
|---|---|
| 票务 MCP | 8001 |
| 天气 MCP | 8002 |
| 票务预订 MCP | 8003（预留） |
| 天气 A2A | 5005 |
| 票务查询 A2A | 5006 |
| 票务预订 A2A | 5007（开发中） |
| Web | 8501 |

## 依赖说明

当前依赖按最新版本解析，重点适配了 mcp 2.x：

- `streamablehttp_client` → `streamable_http_client`
- `FastMCP` → `MCPServer`
- MCP 传输参数改由 `MCPServer.run(transport="streamable-http", host=..., port=...)` 传入

安装 / 升级：

```bash
uv sync
uv lock --upgrade
```

## 安全

- `.env` 已加入 `.gitignore`，不要提交真实 Key。
- 天气与票务 MCP 都只接收结构化参数（城市 / 日期 / 天数 / 出发地 / 目的地 …），
  不接受 SQL、不拼接查询语句，因此 LLM 无法通过参数拼出写库或越权操作。
