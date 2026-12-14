# -*- Coding:UTF-8 -*- #
"""
@filename:train.py
@author:skmgt
@time:2026-12-13

12306 余票 / 中转换乘查询，已封装为可直接 import 的方法。
调用者只需要传参数，不用关心 Cookie、站点表、接口回退这些细节。

基本用法：
    from mcp_server.train import search, format_train, format_plan

    # 默认 mode="direct"：直达无票会自动补查中转换乘，票价自动补齐
    r = search("2026-12-20", "北京", "上海",
               depart_after="06:30", depart_before="12:00",
               seat="二等座", high_speed_only=True)
    for t in r["direct"]:
        print(format_train(t))
    if r.get("auto_transfer"):
        print("直达无票，以下是中转方案：")
        for p in r["transfer"]:
            print(format_plan(p))

车站既可以写中文站名（"北京" / "上海虹桥"），也可以写电报码（"BJP" / "AOH"）。
注意：导入本模块不会联网，所有函数在第一次调用时才初始化会话并加载站点表。
"""
import json
import re
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
import requests

__all__ = [
    "search",                                 # 对外唯一入口（直达 / 中转 / 两者）
    "format_train", "format_plan",            # 结果格式化
    "station_code",                           # 站名 -> 电报码
    "query", "parse", "filter_trains",        # 底层，可按需组合
    "query_price", "parse_price", "fill_prices", "debug_price",   # 票价
    "transfer", "parse_transfer",
]

# ---------------- 会话 ----------------
S = requests.Session()
S.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36",
    "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
})

def init_session():
    """先访问首页拿 JSESSIONID 等 Cookie（12306 必须）"""
    S.get("https://kyfw.12306.cn/otn/leftTicket/init", timeout=10)

def load_stations():
    """返回 (站名->电报码, 电报码->站名) 两个映射"""
    url = "https://kyfw.12306.cn/otn/resources/js/framework/station_name.js"
    txt = S.get(url, timeout=10).text
    body = txt.split("'")[1]          # @bjb|北京北|VAP|beijingbei|bjb|0@...
    name2code, code2name = {}, {}
    for p in body.split("@"):
        if len(p.split("|")) >= 3:
            _, cname, code = p.split("|")[:3]
            name2code[cname] = code   # 北京北 -> VAP
            code2name[code] = cname   # VAP -> 北京北（用于解析结果反查）
    return name2code, code2name

# ---------------- 懒加载：导入时不联网 ----------------
NAME2CODE = {}       # 站名 -> 电报码
CODE2NAME = {}       # 电报码 -> 站名
_READY = False
_LOCK = threading.Lock()

def _ensure_ready():
    """首次调用时才初始化会话 + 加载站点表，多线程安全"""
    global _READY
    if _READY:
        return
    with _LOCK:
        if _READY:
            return
        init_session()
        name2code, code2name = load_stations()
        NAME2CODE.clear()
        NAME2CODE.update(name2code)
        CODE2NAME.clear()
        CODE2NAME.update(code2name)
        _READY = True

def station_code(name):
    """站名或电报码 -> 电报码；未知车站抛 KeyError"""
    _ensure_ready()
    name = str(name).strip()
    if name in NAME2CODE:
        return NAME2CODE[name]
    code = name.upper()
    if code in CODE2NAME:
        return code
    raise KeyError(f"未知车站: {name}")

# ---------------- 直达余票 ----------------
def query(date, from_cn, to_cn, purpose="ADULT", retry=2):
    """查询余票原始 JSON，依次尝试 queryZ / queryG / queryA（旧版 query 不保证可用）"""
    _ensure_ready()
    S.headers["Referer"] = "https://kyfw.12306.cn/otn/leftTicket/init"
    params = {
        "leftTicketDTO.train_date": date,                     # 2026-12-20
        "leftTicketDTO.from_station": station_code(from_cn),
        "leftTicketDTO.to_station": station_code(to_cn),
        "purpose_codes": purpose,                             # 成人 ADULT / 学生 0X00
    }
    for path in ("leftTicket/queryZ", "leftTicket/queryG", "leftTicket/queryA"):
        for _ in range(retry + 1):
            try:
                r = S.get(f"https://kyfw.12306.cn/otn/{path}", params=params, timeout=15)
                j = r.json()
                if j.get("data", {}).get("result"):
                    return j
            except (ValueError, requests.RequestException):
                pass
            time.sleep(0.5)
    raise RuntimeError(f"余票查询失败: {date} {from_cn}->{to_cn}")

IDX = {"secret": 0, "train_no": 2,
       "train": 3, "from_code": 6, "to_code": 7,
       "depart": 8, "arrive": 9, "duration": 10, "can_buy": 11,
       "from_no": 16, "to_no": 17, "seat_types": 35,
       "swz": 32, "zy": 31, "ze": 30, "rw": 23, "yw": 28, "yz": 29, "wz": 26}

def parse(j):
    """原始 JSON -> list[dict]

    除了展示字段，还保留查票价需要的 train_no / from_no / to_no / seat_types。
    """
    _ensure_ready()
    out = []
    for row in j["data"]["result"]:
        f = row.split("|")
        out.append({
            "secret": f[IDX["secret"]],           # secretStr，预订页 toLogOnInit 要用
            "train_no": f[IDX["train_no"]],       # 车次内部编号，如 240000G1010C
            "train": f[IDX["train"]],             # 车次号，如 G1010
            "from": CODE2NAME.get(f[IDX["from_code"]], f[IDX["from_code"]]),
            "to": CODE2NAME.get(f[IDX["to_code"]], f[IDX["to_code"]]),
            "depart": f[IDX["depart"]], "arrive": f[IDX["arrive"]],
            "duration": f[IDX["duration"]],       # 历时，如 04:40
            "can_buy": f[IDX["can_buy"]],         # Y=可预订 / N=不可
            "from_no": f[IDX["from_no"]],         # 出发站序号，查票价用
            "to_no": f[IDX["to_no"]],             # 到达站序号，查票价用
            "seat_types": f[IDX["seat_types"]],   # 席别代码串，如 OM9
            "seats": {"商务座": f[IDX["swz"]], "一等座": f[IDX["zy"]], "二等座": f[IDX["ze"]],
                      "软卧": f[IDX["rw"]], "硬卧": f[IDX["yw"]], "硬座": f[IDX["yz"]],
                      "无座": f[IDX["wz"]]},
        })
    return out

def filter_trains(trains, depart_after=None, depart_before=None,
                  seat=None, high_speed_only=False):
    """客户端二次筛选

    depart_after/before: "HH:MM" 格式，如 "06:30" / "18:00"
    seat:               席别名（商务座/一等座/二等座/软卧/硬卧/硬座），要求该席别存在
    high_speed_only:    True=只保留 G/D 开头的高铁动车
    """
    out = []
    for t in trains:
        # 时间段过滤（"HH:MM" 字符串可直接比大小）
        if depart_after and t["depart"] < depart_after:
            continue
        if depart_before and t["depart"] > depart_before:
            continue
        # 高铁动车过滤
        if high_speed_only and not t["train"][0] in "GD":
            continue
        # 席别过滤：该席别不存在（空串）则剔除；"无"是售罄但席别存在，保留自行判断
        if seat and not t["seats"].get(seat):
            continue
        out.append(t)
    return out

# ---------------- 票价 ----------------
# 价格接口返回的座席代码 -> 席别名（未收录的组合键会被跳过，避免张冠李戴）
SEAT_CODE2NAME = {
    "9": "商务座", "A9": "商务座",
    "P": "特等座",
    "M": "一等座",
    "O": "二等座",
    "Q": "观光座", "S": "一等包座",
    "6": "高级软卧", "A6": "高级软卧",
    "4": "软卧", "A4": "软卧",
    "F": "动卧",
    "3": "硬卧",
    "2": "软座",
    "1": "硬座",
}

def query_price(train_no, from_no, to_no, seat_types, date, retry=2):
    """查单个车次的票价，返回接口 data（dict）；失败返回 {}

    参数全部来自余票结果里的同名字段，一般由 fill_prices() 统一调用。
    """
    _ensure_ready()
    S.headers["Referer"] = "https://kyfw.12306.cn/otn/leftTicket/init"
    params = {
        "train_no": train_no,             # 如 240000G1010C
        "from_station_no": from_no,       # 如 01
        "to_station_no": to_no,           # 如 12
        "seat_types": seat_types,         # 如 OM9
        "train_date": date,
    }
    # 新版 DTO 接口为主，老接口兜底（部分车次/时段只有其中一个可用）
    urls = (
        "https://kyfw.12306.cn/otn/leftTicket/queryTicketPriceDTO",
        "https://kyfw.12306.cn/otn/leftTicket/queryTicketPrice",
    )
    for url in urls:
        for _ in range(retry + 1):
            try:
                j = S.get(url, params=params, timeout=15).json()
                if isinstance(j.get("data"), dict) and j["data"]:
                    return j["data"]
            except (ValueError, requests.RequestException):
                pass
            time.sleep(0.3)
    return {}

# 组合键首字符兜底：如接口返回 "OT"（二等座）、"MT"（一等座）时也能认
_PRICE_PREFIX = {"O": "二等座", "M": "一等座", "P": "特等座", "9": "商务座", "F": "动卧"}

# 接口里出现的非票价键，直接忽略（train_no 的值是长数字，误当价格会非常离谱）
_PRICE_SKIP_KEYS = {"TRAIN_NO", "FROM_STATION", "TO_STATION", "FROM_STATION_NO",
                    "TO_STATION_NO", "SEAT_TYPES", "TRAIN_DATE", "YP_INFO", "CONTROLLED_TRAIN"}

def _price_value(raw):
    """把价格字段转成 float 元；无法识别返回 None

    12306 实际返回有两种写法（同一接口里会混用）：
        "O":  "¥498.0"    带人民币符号，直接取数字
        "9":  "17440"     不带符号也不带小数点，最后一位是"角"位 -> 1744.0
    所以不能直接 float()，否则 498.0 会解析失败、17440 会放大 10 倍。
    """
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) or None

    s = str(raw).strip()
    if not s:
        return None

    # 带货币符号或小数点：从中提取数字，"¥498.0" -> 498.0
    if "¥" in s or "￥" in s or "." in s:
        m = re.search(r"\d+(?:\.\d+)?", s)
        if not m:
            return None
        try:
            return float(m.group()) or None
        except ValueError:
            return None

    # 纯整数串：老格式，最后一位是小数位，"17440" -> 1744.0、"1565" -> 156.5
    if s.isdigit():
        if len(s) == 1:
            return float(s) or None
        try:
            return float(f"{s[:-1]}.{s[-1]}") or None
        except ValueError:
            return None
    return None

def parse_price(data):
    """价格接口 data -> {"二等座": 524.0, "一等座": 874.0, ...}

    解析规则：
      1. 键先精确匹配 SEAT_CODE2NAME；不中再按首字符兜底（仅限白名单），
         如 "OT" 视作二等座、"MT" 视作一等座。
      2. 值为空列表 / 空串（如 "OT": []）表示该席别无票，跳过。
      3. 同一席别可能同时出现两种键（"9" 和 "A9"），取最低价。
      4. 精确键解析成功时，不再用兜底键覆盖，避免中转价混进来。
    """
    out = {}
    if not isinstance(data, dict):
        return out

    # 第一轮：只用精确键，结果最可靠
    pending = {}                      # 兜底键候选：{席别名: [价格, ...]}
    for code, v in data.items():
        key = str(code).upper()
        if key in _PRICE_SKIP_KEYS:
            continue
        raw = v[0] if isinstance(v, (list, tuple)) and v else v
        price = _price_value(raw)
        if price is None:
            continue

        name = SEAT_CODE2NAME.get(key)
        if name is not None:
            if name not in out or price < out[name]:
                out[name] = price
        elif len(key) >= 2 and key[0] in _PRICE_PREFIX:
            pending.setdefault(_PRICE_PREFIX[key[0]], []).append(price)   # "OT" -> 二等座

    # 第二轮：兜底键只补精确键没给出的席别
    for name, prices in pending.items():
        if name not in out:
            out[name] = min(prices)
    return out

def fill_prices(trains, date, workers=4):
    """给车次列表补 price 字段（原地修改并返回列表）

    workers 是并发请求数，太大容易被 12306 风控，默认 4；
    单个车次查价失败只记空 dict，不影响整批结果。
    """
    if not trains:
        return trains

    def one(t):
        """单条车次查价，任何异常都按无价格处理"""
        try:
            return parse_price(query_price(t["train_no"], t["from_no"],
                                           t["to_no"], t["seat_types"], date))
        except Exception:
            return {}

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for t, price in zip(trains, ex.map(one, trains)):
            t["price"] = price
    return trains

def debug_price(date, from_cn, to_cn, train=None, limit=3):
    """打印票价接口的原始返回，排查“查不到票价”时用

    用法：python -m mcp_server.train --debug-price
          debug_price("2026-12-20", "北京", "上海", train="G1")
    """
    trains = parse(query(date, from_cn, to_cn))
    shown = 0
    for t in trains:
        if train and t["train"] != train:
            continue
        data = query_price(t["train_no"], t["from_no"], t["to_no"],
                           t["seat_types"], date)
        print(f'{t["train"]}  train_no={t["train_no"]}  from_no={t["from_no"]}  '
              f'to_no={t["to_no"]}  seat_types={t["seat_types"]!r}')
        print("  原始返回:", json.dumps(data, ensure_ascii=False))
        print("  解析结果:", parse_price(data))
        shown += 1
        if shown >= limit:
            break
    if not shown:
        print("没有匹配到车次")

# ---------------- 中转换乘（接续换乘） ----------------
_RE_TRAIN = re.compile(r"^[GCDKZTSYL]\d{1,4}$")   # G1 / D311 / K1234 / Z5 / T109 ...
_RE_TIME  = re.compile(r"^\d{1,2}:\d{2}$")        # 06:30

def transfer(date, from_cn, to_cn, purpose="ADULT", retry=2):
    """中转换乘查询，返回接口 data 部分（失败抛 RuntimeError）"""
    _ensure_ready()
    S.headers["Referer"] = "https://kyfw.12306.cn/otn/lcxxcx/init"
    params = {
        "purpose_codes": purpose,
        "queryDate": date,
        "from_station": station_code(from_cn),
        "to_station": station_code(to_cn),
    }
    url = "https://kyfw.12306.cn/otn/lcxxcx/query"
    for _ in range(retry + 1):
        try:
            r = S.get(url, params=params, timeout=15)
            j = r.json()
            if j.get("data"):
                return j["data"]
        except (ValueError, requests.RequestException):
            pass
        time.sleep(0.5)
    raise RuntimeError(f"中转换乘查询失败: {date} {from_cn}->{to_cn}")

def _plan_rows(data):
    """从 data 里捞出『方案』列表，兼容 dict / list 两种外壳"""
    if isinstance(data, list):
        return data
    for key in ("results", "datas", "list", "middleList"):
        v = data.get(key)
        if isinstance(v, list) and v:
            return v
    for v in data.values():          # 兜底：取第一个非空 list
        if isinstance(v, list) and v:
            return v
    return []

def _leg_info(leg):
    """把一段字段拆成：车次 / 时间 / 站名（电报码反查）/ 其余"""
    info = {"train": None, "times": [], "stations": [], "others": []}
    for x in leg:
        if not x:
            continue
        if _RE_TRAIN.match(x) and info["train"] is None:
            info["train"] = x
        elif _RE_TIME.match(x):
            info["times"].append(x)
        elif x in CODE2NAME:
            info["stations"].append(CODE2NAME[x])
        else:
            info["others"].append(x)
    return info

def parse_transfer(data):
    """解析中转结果 -> [{'legs': [...], 'fields': [...]}, ...]"""
    _ensure_ready()
    plans = []
    for row in _plan_rows(data):
        if isinstance(row, dict):                 # 结构是对象时直接按常见字段取
            keys = ("station_train_code", "start_time", "arrive_time",
                    "from_station_name", "to_station_name")
            legs = [_leg_info([str(row[k]) for k in keys if row.get(k)])]
        else:                                     # 结构是 '|' 分隔的字符串
            f = str(row).split("|")
            legs, cur = [], []
            for x in f:
                if _RE_TRAIN.match(x):            # 遇到车次就切下一段
                    if cur:
                        legs.append(cur)
                    cur = [x]
                else:
                    cur.append(x)
            if cur:
                legs.append(cur)
            plans.append({"legs": [_leg_info(l) for l in legs], "fields": f})
            continue
        plans.append({"legs": legs, "fields": []})
    return plans

# ---------------- 对外封装（调用者只需要传参数） ----------------
def _has_ticket(trains, seat=None):
    """判断直达结果里是否还有票可买

    seat 为空时：任一席别有票（非空串且非"无"）即算有票
    seat 有值  ：该席别有票才算
    """
    for t in trains:
        if seat:
            v = t["seats"].get(seat)
            if v and v != "无":
                return True
        elif any(v and v != "无" for v in t["seats"].values()):
            return True
    return False

def _fetch_transfer(date, from_cn, to_cn, purpose="ADULT", retry=2):
    """查中转，返回 (plans, error)；接口异常不抛出，交给调用方判断"""
    try:
        return parse_transfer(transfer(date, from_cn, to_cn,
                                       purpose=purpose, retry=retry)), None
    except Exception as e:                 # 中转接口失败不应连累直达结果
        return [], str(e)

def search(date, from_cn, to_cn, purpose="ADULT",
           depart_after=None, depart_before=None, seat=None,
           high_speed_only=False, available_only=False,
           mode="direct", auto_transfer=True):
    """【唯一入口】查 12306 余票 / 中转换乘，返回全部结果（自动带票价）

    参数:
        date:            乘车日期，如 "2026-12-20"
        from_cn, to_cn:  出发 / 到达车站，中文站名或电报码均可
        purpose:         "ADULT" 成人 / "0X00" 学生
        depart_after:    最早出发时间 "HH:MM"（含），仅作用于直达
        depart_before:   最晚出发时间 "HH:MM"（含），仅作用于直达
        seat:            需要的席别，如 "二等座"（只保留该席别存在的车次，仅作用于直达）
        high_speed_only: True 时只保留 G/D 开头的高铁动车（仅作用于直达）
        available_only:  True 时再剔除所选席别已售罄（"无"）的车次，需同时给 seat
        mode:            "direct" 只查直达（默认，无票时自动补查中转）
                         "transfer" 只查中转换乘
                         "both" 两者都查
        auto_transfer:   mode="direct" 时，直达无票（或筛完为空）自动转查中转，
                         默认 True；设为 False 可关闭

    返回: dict
        mode="direct"   -> {"direct": [车次, ...]}
                           无票自动降级时额外含
                           {"transfer": [方案, ...], "auto_transfer": True}
        mode="transfer" -> {"transfer": [方案, ...]}
        mode="both"     -> {"direct": [...], "transfer": [...]}
        中转接口异常时 transfer 为 []，并给出 "transfer_error": "原因"

        车次: secret / train / from / to / depart / arrive / duration /
              can_buy / seats（各席别余票文案）/ price（各席别票价）
        方案: legs（每趟车的车次/时间/站名）/ fields（接口原始字段）
    """
    if mode not in ("direct", "transfer", "both"):
        raise ValueError('mode 只能是 "direct" / "transfer" / "both"')

    result = {}
    if mode in ("direct", "both"):
        trains = parse(query(date, from_cn, to_cn, purpose=purpose))
        trains = filter_trains(trains, depart_after=depart_after,
                               depart_before=depart_before,
                               seat=seat, high_speed_only=high_speed_only)
        if available_only and seat:
            trains = [t for t in trains if t["seats"].get(seat) != "无"]
        fill_prices(trains, date)           # 先筛后查价，减少无谓请求
        result["direct"] = trains

        # 无票自动转中转（mode="both" 本来就会查，不必重复）
        if mode == "direct" and auto_transfer and not _has_ticket(trains, seat):
            plans, err = _fetch_transfer(date, from_cn, to_cn, purpose=purpose)
            result["transfer"] = plans
            result["auto_transfer"] = True
            if err:
                result["transfer_error"] = err

    if mode in ("transfer", "both"):
        plans, err = _fetch_transfer(date, from_cn, to_cn, purpose=purpose)
        result["transfer"] = plans
        if err:
            result["transfer_error"] = err
    return result

def format_train(t):
    """把一条车次 dict 格式化成一行字符串，方便直接 print（有 price 时一并显示）"""
    seats = "  ".join(f"{k}:{v}" for k, v in t["seats"].items() if v)
    price = ""
    if t.get("price"):
        price = "  " + "  ".join(f"{k}¥{v:g}" for k, v in t["price"].items())
    return (f'{t["train"]}  {t["from"]} {t["depart"]} -> {t["to"]} {t["arrive"]}'
            f'  历时 {t["duration"]}  可订:{t["can_buy"]}  {seats}{price}')

def format_plan(plan):
    """把一条中转方案格式化成多行字符串（每趟车一行）"""
    lines = []
    for leg in plan["legs"]:
        s = leg["train"] or "(车次未识别)"
        if leg["times"]:
            s += "  " + " / ".join(leg["times"])
        if leg["stations"]:
            s += "  " + "->".join(dict.fromkeys(leg["stations"]))   # 去重且保序
        lines.append("    " + s)
    return "\n".join(lines)

print_plan = format_plan   # 兼容旧名字

if __name__ == "__main__":
    if "--debug-price" in sys.argv:          # 排查票价：打印接口原始返回
        debug_price("2026-12-20", "北京", "上海")
        raise SystemExit(0)

    r = search("2026-12-20", "北京", "上海",
               depart_after="06:30", depart_before="12:00",
               seat="二等座", high_speed_only=True,
               available_only=True)

    print("=== 直达余票（06:30~12:00，有票高铁，含票价）===")
    for t in r["direct"]:
        print(format_train(t))

    if r.get("auto_transfer"):
        print("\n=== 直达无票，自动转查中转换乘 ===")
        for p in r["transfer"]:
            print(format_plan(p))
        if r.get("transfer_error"):
            print("中转查询失败：", r["transfer_error"])
