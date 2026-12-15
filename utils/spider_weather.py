# -*- Coding:UTF-8 -*- #
"""
@filename:spider_weather.py
@author:skmgt
@time:2026-12-12
@description: 实时天气查询命令行工具（无数据库依赖）

历史上这里是「调用 UApiPro → 写入 MySQL weather_data / weather_current」的采集脚本。
现在查询链路已改为实时接口，本文件只保留命令行诊断/演示能力，不再建表、不再写库。

用法（项目根目录执行）：
    python -m utils.spider_weather --city 北京
    python -m utils.spider_weather --city 上海 --date 2026-12-20 --days 3
    python -m utils.spider_weather --city 北京 成都 --json

输入 / 输出：
    输入：命令行给出的城市列表、起始日期、天数。
    输出：stdout 打印中文文本或 JSON；stderr 打印失败原因。
    退出码：0 表示全部城市查询成功，1 表示至少一个城市失败（便于脚本判错）。

被谁调用：
    人工排障与演示入口；程序内部一律直接调用 utils.weather_client.query_weather，
    不经过本文件，这样不必依赖命令行参数解析。

外部依赖：
    utils.weather_client（内部再请求 UApiPro 实时接口），无数据库、无第三方 SDK。
"""
import argparse
import json
import sys
from pathlib import Path

# 直接运行本文件时，把项目根目录加入模块搜索路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils.weather_client import WeatherError, format_weather_text, query_weather


def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器。

    返回：
        已注册 --city / --date / --days / --json 的 ArgumentParser。
    说明：
        单独抽成函数是为了让测试可以传入自定义 argv，而不必走 sys.argv。
    """
    parser = argparse.ArgumentParser(description="实时天气查询（UApiPro，无数据库）")
    parser.add_argument("--city", nargs="+", required=True, help="城市名，可一次查询多个")
    parser.add_argument("--date", default="", help="起始日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--days", type=int, default=1, help="查询天数 1-7，默认 1")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：逐城市查询天气并输出。

    参数：
        argv：命令行参数，None 表示取 sys.argv[1:]。
    返回：
        0 表示全部成功；1 表示至少一个城市查询失败或无数据。
    说明：
        单个城市失败只记 failed 并继续查下一个，最后统一用退出码反映结果，
        避免一个城市名写错就中断整批查询。
    """
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)

    results = []
    failed = False
    for city in args.city:
        try:
            result = query_weather(city, target_date=args.date or None, days=args.days)
        except WeatherError as exc:
            # 网络/参数错误：错误信息本身已是中文，直接给用户看
            print(f"查询失败（{city}）：{exc}", file=sys.stderr)
            failed = True
            continue
        results.append(result)
        # 接口可达但没数据（例如日期超出 7 天预报范围）也算失败退出码
        if result.get("status") != "success":
            print(f"未获取到 {city} 的天气：{result.get('message')}", file=sys.stderr)
            failed = True

    if args.json:
        # 多城市时输出列表，单城市保持对象，方便脚本直接消费
        payload = results[0] if len(results) == 1 else results
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for index, result in enumerate(results):
            # 城市之间空一行，长列表更易读
            if index:
                print()
            print(format_weather_text(result))

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
