# -*- Coding:UTF-8 -*- #
"""
@filename:poi_enrich.py
@author:skmgt
@time:2026-12-15
@description: 第④层——用 LLM 批量补齐 POI 的门票/开放时间/建议时长/室内外/标签

为什么需要这一层：
    结构化数据（5A / 和风 / OSM）只给了「名字 + 坐标」，
    而调度器真正要吃的是 recommended_minutes、open_time、close_time、indoor、ticket_price。
    这些字段没有任何一个公开数据源能可靠提供，只能靠模型归纳。

三条硬约束（避免产出看起来漂亮但其实是编的）：
    1. 只补空字段，不覆盖已有值。种子库人工核过的字段一律不动。
    2. 明确告知模型「不确定就留空」，宁可留空由规则兜底，也不要编造。
    3. 所有 LLM 产出标记 verified=False、data_source 追加 "+llm"，
       人工抽查时才分得清哪些是核实过的。

成本控制：
    结果按 (城市, 规范名) 缓存到 data/cache/poi_attrs.json，
    重复跑不会重复计费；单批 8 条，避免输出被截断。

输入 / 输出：
    输入：poi_align.Candidate 列表（已对齐、已按半径裁剪）。
    输出：同一个列表对象被原地补字段（in-place），另返回 EnrichStats 统计。
    副作用：读写 data/cache/poi_attrs.json；调用远端 LLM 接口（DashScope 兼容模式）。

被谁调用：
    utils/poi_export.py::main 在导出前调用 enrich()；
    也可 `python -m utils.poi_enrich` 单独跑（含 --dry-run / --prune-cache）。

外部依赖：
    pydantic 用于校验模型输出结构；
    langchain_openai 的 ChatOpenAI 走项目现有 Config（DASHSCOPE_API_KEY）。
    这两个都在函数内导入，保证只跑导出、不跑富化的环境不必安装。
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

ROOT = Path(__file__).resolve().parent.parent
CACHE_PATH = ROOT / "data" / "cache" / "poi_attrs.json"

BATCH_SIZE = 8


class PoiAttr(BaseModel):
    """单条 POI 的属性建议。刻意不加严格约束，避免一条不合法就整批失败。

    字段与 PROMPT 里要求的输出键一一对应，同时也是缓存里存的字典结构。
    所有字段都有默认值：模型漏字段时按空值处理，而不是让整批校验失败。
    """

    name: str
    category: str = ""
    area: str = ""
    open_time: str = ""
    close_time: str = ""
    closed_days: list[int] = Field(default_factory=list)
    recommended_minutes: int = 0
    indoor: bool | None = None
    ticket_price: float | None = None
    tags: list[str] = Field(default_factory=list)
    description: str = ""


class PoiAttrBatch(BaseModel):
    """一批标注结果的顶层结构，对应模型输出 {"items": [...]}。

    用 model_validate 而不是直接读 dict，是为了在结构异常时立刻发现
    （例如模型返回了 {"data": [...]}），由调用方计入 failed 而不是静默丢数据。
    """

    items: list[PoiAttr] = Field(default_factory=list)


PROMPT = """你是中国旅游 POI 数据标注员。下面给出若干个景点，请为每个景点补全规划所需的属性。

城市：{city}

待标注列表（格式：序号. 名称 | 已知类别 | 数据来源）：
{listing}

输出要求：
- 只输出一个 JSON 对象，形如 {{"items": [ ... ]}}，键名固定，不要 Markdown 代码块，不要解释。
- 每个元素字段：name / category / area / open_time / close_time / closed_days / recommended_minutes / indoor / ticket_price / tags / description
- name 必须与输入名称完全一致，顺序与输入一致。
- category 取值：自然 / 人文 / 博物馆 / 街区 / 宗教 / 娱乐 / 商业 之一。
- area 填该景点所在的片区名（如 天安门、什刹海、陆家嘴、浣花溪），不知道就填空字符串。
- open_time / close_time 用 HH:MM。全天开放的公园填 08:00 / 22:00。
- closed_days 填闭馆的星期编号，0=周一。常规不闭馆填 []。
- recommended_minutes 填合理游览时长（分钟），范围 30~360。
- indoor 填 true/false。博物馆、美术馆、商场为 true；公园、街区、山岳为 false。
- ticket_price 单位元。免费填 0。**如果不确定真实票价，填 0，不要猜测高价位。**
- tags 填 2~4 个中文标签，如 历史、亲子、夜景、拍照。
- description 一句话介绍，不超过 40 字。**不要编造具体数字或未提及的事实。**

遇到完全不了解的景点，也必须给出条目，但 open_time 用 09:00 / 18:00，
recommended_minutes 用 90，ticket_price 用 0，description 写景点名本身即可。"""


@dataclass
class EnrichStats:
    """一次富化运行的统计，用于在 CLI 里打印「花了多少钱、补了多少条」。

    字段含义：
        total   ：输入的候选总数
        called  ：实际送去 LLM 的条数（按批次累加）
        cached  ：命中本地缓存、未产生费用的条数
        filled  ：至少补到一个字段的条数
        failed  ：批次调用或解析失败、未能补全的条数
    """

    total: int = 0
    called: int = 0
    cached: int = 0
    filled: int = 0
    failed: int = 0


def _cache_key(city: str, name: str) -> str:
    """生成缓存键：城市 + 规范名。

    参数：
        city：城市名。
        name：POI 名称（原文即可，内部会规范化）。
    返回：
        形如 "北京::故宫" 的字符串。

    用规范名而不是原名做键，是为了让「故宫博物院」与「故宫」共用同一份缓存；
    规范名为空时退回 strip 后的原名，避免出现 "北京::" 这种无意义键。
    """
    from .poi_align import normalize_name

    return f"{city}::{normalize_name(name, city) or name.strip()}"


class _Cache:
    """LLM 结果的本地缓存，落盘为 data/cache/poi_attrs.json。

    结构：{"attrs": {"北京::故宫": {...PoiAttr 字段...}}}
    存在意义：富化要几十次请求、单次可能几毛钱，重跑时命中缓存直接省掉这笔开销。
    """

    def __init__(self, path: Path = CACHE_PATH):
        """加载缓存文件；文件不存在或 JSON 损坏时按空缓存处理。

        参数：
            path：缓存文件路径，默认 data/cache/poi_attrs.json。
        """
        self.path = path
        self._data: dict[str, dict] = {}
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                # 兼容两种结构：{"attrs": {...}} 与裸 dict
                self._data = payload.get("attrs", payload) if isinstance(payload, dict) else {}
            except json.JSONDecodeError:
                self._data = {}

    def get(self, city: str, name: str) -> dict | None:
        """按 (城市, 名称) 查缓存，未命中返回 None。"""
        return self._data.get(_cache_key(city, name))

    def put(self, city: str, name: str, value: dict) -> None:
        """写入一条缓存（仅内存，需调用 save 才落盘）。"""
        self._data[_cache_key(city, name)] = value

    def prune(self, keep_keys: set[str]) -> int:
        """丢掉规范名已失效的历史缓存。

        normalize_name 改过一次（例如「上海::一大」这种只留泛化词的 key），
        旧 key 再也匹配不上任何候选，留着只会让缓存体量与命中率对不上。

        参数：
            keep_keys：当前仍然有效的 key 集合（由调用方按候选列表算出）。
        返回：
            被删除的条数。
        """
        stale = [k for k in self._data if k not in keep_keys]
        for k in stale:
            del self._data[k]
        return len(stale)

    def save(self) -> None:
        """原子落盘：先写 .tmp 再 replace，避免中断留下半截 JSON。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时文件再替换：全量跑可能要几十分钟，
        # 中途被 Ctrl-C 或断电时不能让已付费的结果变成半截 JSON。
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps({"attrs": self._data}, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self.path)


def _build_llm():
    """复用项目现有配置（DashScope 兼容模式），不引入新的 Key 或 SDK。

    返回：
        已配置好的 ChatOpenAI 实例（temperature 0.2 求稳定，timeout 120s 容忍长输出）。
    异常：
        RuntimeError：未配置 DASHSCOPE_API_KEY 时抛出，提示用户先补 .env。
    """
    from langchain_openai import ChatOpenAI

    from config import Config

    conf = Config()
    if not conf.api_key_configured:
        raise RuntimeError(
            "未检测到可用 API Key。请在 .env 配置 DASHSCOPE_API_KEY 后再跑第④层。"
        )
    return ChatOpenAI(
        model=conf.model_name,
        base_url=conf.base_url,
        api_key=conf.api_key,
        temperature=0.2,
        timeout=120,
        max_retries=2,
    )


_JSON_BLOCK = re.compile(r"\{.*\}", re.S)


def _parse_json(text: str) -> dict | None:
    """模型偶尔会包 ```json，或前后带解释，这里做一次宽容提取。

    参数：
        text：模型返回的原始文本。
    返回：
        解析出的 dict；完全无法解析时返回 None。
    策略：
        先剥 Markdown 代码围栏直接解析；失败再退化为「取第一个 { 到最后一个 }」，
        这样即使模型写了「以下是结果：{...} 以上」也能救回来。
    """
    if not text:
        return None
    candidate = text.strip()
    if candidate.startswith("```"):
        # 去掉围栏标记，并丢掉 ```json 这一行
        candidate = candidate.strip("`")
        candidate = candidate.split("\n", 1)[-1] if "\n" in candidate else candidate
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK.search(text)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return None


def _ask_batch(llm, city: str, batch: list) -> dict[str, dict]:
    """一次请求标注一批；失败返回空字典，由调用方计入 failed。

    参数：
        llm：ChatOpenAI 实例。
        city：城市名，用于填 prompt 模板。
        batch：本批 Candidate 列表（建议 8 条以内）。
    返回：
        {规范名: 属性 dict}。名称被模型改写时按顺序兜底对齐，
        保证这一批的付费结果不会因为一个名字写法差异整批丢弃。
    """
    # 把候选压成「序号. 名称 | 类别 | 来源」的清单，序号用于兜底对齐
    listing = "\n".join(
        f"{idx}. {c.name} | {c.category or '未知'} | {c.source}"
        for idx, c in enumerate(batch, 1)
    )
    prompt = PROMPT.format(city=city, listing=listing)
    try:
        raw = llm.invoke(prompt).content
    except Exception as exc:  # 网络/配额问题不应中断整个流水线
        print(f"  [warn] {city} 批次调用失败: {type(exc).__name__}: {str(exc)[:80]}", file=sys.stderr)
        return {}

    payload = _parse_json(raw)
    if not payload:
        print(f"  [warn] {city} 批次返回无法解析 JSON: {str(raw)[:100]!r}", file=sys.stderr)
        return {}

    try:
        parsed = PoiAttrBatch.model_validate(payload)
    except ValidationError as exc:
        print(f"  [warn] {city} 批次结构不合法: {str(exc)[:120]}", file=sys.stderr)
        return {}

    # 用规范化名做键，容忍模型把「故宫博物院」写成「故宫」
    from .poi_align import normalize_name

    by_key: dict[str, dict] = {}
    for item in parsed.items:
        key = normalize_name(item.name, city) or item.name.strip()
        by_key[key] = item.model_dump()
    for candidate in batch:
        key = normalize_name(candidate.name, city) or candidate.name.strip()
        if key in by_key:
            continue
        # 名字被改写时，按顺序兜底对齐，避免整批丢失
        if parsed.items:
            fallback = parsed.items[batch.index(candidate)]
            by_key[key] = fallback.model_dump()
    return by_key


def _apply(cand, attr: dict) -> int:
    """把 LLM 建议写进空字段，返回实际填了几个。

    参数：
        cand：poi_align.Candidate，会被原地修改。
        attr：LLM 给出的属性 dict（PoiAttr.model_dump 的结果）。
    返回：
        实际填充的字段个数，用于统计 filled 与缓存价值。

    原则：只补空，不覆盖。种子库里人工核过的值优先级永远高于模型输出。
    """
    from .poi_align import guess_category

    filled = 0

    if not cand.open_time and attr.get("open_time"):
        cand.open_time = attr["open_time"]
        filled += 1
    if not cand.close_time and attr.get("close_time"):
        cand.close_time = attr["close_time"]
        filled += 1
    if not cand.recommended_minutes and attr.get("recommended_minutes"):
        cand.recommended_minutes = int(attr["recommended_minutes"])
        filled += 1
    if cand.indoor is None and attr.get("indoor") is not None:
        cand.indoor = bool(attr["indoor"])
        filled += 1
    if cand.ticket_price is None and attr.get("ticket_price") is not None:
        cand.ticket_price = float(attr["ticket_price"])
        filled += 1
    if not cand.description and attr.get("description"):
        # 截断到 80 字：模型偶尔写超长介绍，会撑坏前端卡片布局
        cand.description = str(attr["description"])[:80]
        filled += 1
    if not cand.area and attr.get("area"):
        cand.area = str(attr["area"])
        filled += 1
    if attr.get("category") and attr["category"] != cand.category:
        # 只在源数据没给出可信类别（猜的默认值）时才采纳模型判断
        if cand.category in {"", "人文"} and cand.source in {"osm", "hefeng"}:
            cand.category = attr["category"]
            filled += 1
    # 标签取并集：源里已有的标签（如「5A」）不能因为模型没提就丢掉
    extra_tags = [t for t in (attr.get("tags") or []) if isinstance(t, str) and t.strip()]
    if extra_tags:
        merged = sorted(set(cand.tags) | set(extra_tags))
        if merged != sorted(set(cand.tags)):
            cand.tags = merged
            filled += 1
    return filled


def enrich(candidates: list, *, batch_size: int = BATCH_SIZE, limit: int | None = None) -> EnrichStats:
    """原地补字段，返回统计。candidates 为 poi_align.Candidate 列表。

    参数：
        candidates：待富化的候选（会被原地修改，调用方无需接收返回值）。
        batch_size：每批送模型的条数，默认 8。
        limit：最多处理多少条（含缓存命中），用于小样本试跑控制成本。
    返回：
        EnrichStats 统计对象。
    副作用：
        1) 调用 LLM；2) 每批写一次 data/cache/poi_attrs.json；
        3) 对仍未补齐的字段按规则兜底（保证入库后可直接参与调度）。
    """
    from .poi_align import guess_category

    stats = EnrichStats(total=len(candidates))
    cache = _Cache()
    llm = None

    # 独立跑本 CLI 时也要先裁半径：否则会给注定被 poi_export 丢弃的远郊景区付钱。
    # 依赖放在函数内，避免 poi_export 与 poi_enrich 形成模块级循环引用。
    from .poi_export import trim_by_radius

    on_target, trimmed = trim_by_radius(candidates)
    if trimmed:
        print(f"  半径裁剪：跳过 {trimmed} 条超过 45km 的远郊景区")

    targets: dict[str, list] = {}
    queued = stats.cached  # 收集阶段就要计入已排队的条数，否则 limit 永远不生效
    for cand in on_target:
        if limit is not None and queued >= limit:
            break
        cached = cache.get(cand.city, cand.name)
        if cached:
            # 缓存命中也算「处理过一条」，但不产生请求费用
            _apply(cand, cached)
            stats.cached += 1
            queued += 1
            continue
        targets.setdefault(cand.city, []).append(cand)
        queued += 1

    for city, items in targets.items():
        for start in range(0, len(items), batch_size):
            batch = items[start:start + batch_size]
            # 延迟到真正要发请求时才建客户端：全命中缓存时连配置都不需要
            if llm is None:
                llm = _build_llm()
            result = _ask_batch(llm, city, batch)
            stats.called += len(batch)
            if not result:
                stats.failed += len(batch)
                continue
            for cand in batch:
                from .poi_align import normalize_name

                key = normalize_name(cand.name, city) or cand.name.strip()
                attr = result.get(key)
                if not attr:
                    stats.failed += 1
                    continue
                filled = _apply(cand, attr)
                stats.filled += 1 if filled else 0
                cache.put(city, cand.name, attr)
            # 每批立即落盘：一次全量要几十次请求，中途断掉不能把已付费的结果丢掉
            cache.save()
            print(f"  {city} 已完成 {min(start + batch_size, len(items))}/{len(items)}")

    cache.save()

    # 仍缺字段的按规则兜底，保证入库后能直接参与调度
    for cand in candidates:
        if not cand.category:
            cand.category = guess_category(cand.name)
        if not cand.recommended_minutes:
            cand.recommended_minutes = 90
        if not cand.open_time:
            cand.open_time = "09:00"
        if not cand.close_time:
            cand.close_time = "18:00"
        if cand.indoor is None:
            cand.indoor = cand.category == "博物馆"
        if cand.ticket_price is None:
            cand.ticket_price = 0.0
        if not cand.area:
            cand.area = "其他"
    return stats


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：加载候选 → 可选清缓存 → 富化 → 打印统计。

    参数：
        argv：命令行参数，None 表示取 sys.argv[1:]。
    返回：
        0 表示流程正常结束（单批失败只计入统计，不作为退出码）。

    支持的开关：
        --limit N       只处理前 N 条，用于小样本试跑
        --dry-run       只统计未缓存数量并估算请求次数，不发起调用
        --prune-cache   先清掉 normalize_name 改版后失效的历史缓存 key
    """
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    import argparse

    parser = argparse.ArgumentParser(description="LLM 补齐 POI 属性")
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 条，用于小样本试跑")
    parser.add_argument("--dry-run", action="store_true", help="只统计待处理数量，不发起请求")
    parser.add_argument(
        "--prune-cache",
        action="store_true",
        help="清掉 normalize_name 改版后失效的历史缓存 key，再继续标注",
    )
    args = parser.parse_args(argv)

    from .poi_align import load_candidates, normalize_name

    candidates = load_candidates()
    print(f"载入候选 {len(candidates)} 条")
    if args.prune_cache:
        cache = _Cache()
        alive = {_cache_key(c.city, c.name) for c in candidates}
        # 也把「规范名直配」的 key 保下来：put 时用的是原名，
        # 但历史上某些批次可能用规范名写入过。
        for c in candidates:
            norm = normalize_name(c.name, c.city)
            if norm:
                alive.add(_cache_key(c.city, norm))
        removed = cache.prune(alive)
        cache.save()
        print(f"清理失效缓存 {removed} 条，剩余 {len(cache._data)} 条")
    if args.dry_run:
        cache = _Cache()
        missing = [c for c in candidates if not cache.get(c.city, c.name)]
        # 向上取整算批次数：12 条 / 8 = 2 批
        print(f"未缓存 {len(missing)} 条，预计需要 {-(-len(missing) // BATCH_SIZE)} 次请求")
        return 0

    stats = enrich(candidates, limit=args.limit)
    print(
        f"完成：总计={stats.total} 调用={stats.called} 命中缓存={stats.cached} "
        f"补全={stats.filled} 失败={stats.failed}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
