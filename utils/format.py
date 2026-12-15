# -*- Coding:UTF-8 -*- #
"""
@filename:format.py
@author:skmgt
@time:2026-12-13
@description: JSON 序列化时的日期/数值类型适配

职责：
    Python 的 json 模块不认识 datetime / date / timedelta / Decimal，
    直接 dumps 会抛 TypeError。本模块提供两种等价的解法：
        default_encoder  作为 json.dumps(default=...) 的回调函数使用
        DateEncoder      作为 json.dumps(cls=...) 的自定义编码器类使用

输入 / 输出：
    输入任意对象，输出可被 json 序列化的字符串或数字；
    遇到不支持的类型原样返回（由 json 自己决定报错还是继续）。

被谁调用：
    项目内需要把含日期字段的 dict 落盘或回传给前端的地方
    （接口响应、数据快照导出等）统一走这里，保证时间格式一致。

外部依赖：
    仅标准库 json / datetime / decimal，无第三方包。
时间格式约定：
    datetime → 'YYYY-MM-DD HH:MM:SS'，date → 'YYYY-MM-DD'。
"""
import json
from datetime import date, datetime, timedelta
from decimal import Decimal


def default_encoder(obj):  # 定义编码器方法，用于格式化单个对象
    """json.dumps(default=...) 使用的兜底转换函数。

    参数：
        obj：json 无法直接序列化的对象。
    返回：
        datetime 转 'YYYY-MM-DD HH:MM:SS'，date 转 'YYYY-MM-DD'，
        timedelta 转 str()，Decimal 转 float；其它类型原样返回。
    说明：
        注意判断顺序必须是 datetime 在 date 之前——datetime 是 date 的子类，
        反过来的话 datetime 会先命中 date 分支而丢掉时分秒。
    """
    if isinstance(obj, datetime):  # 检查是否为datetime，返回带时间的格式化字符串
        return obj.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(obj, date):  # 检查是否为date，返回日期格式化字符串
        return obj.strftime('%Y-%m-%d')
    if isinstance(obj, timedelta):  # 检查是否为timedelta，转换为字符串
        return str(obj)
    if isinstance(obj, Decimal):  # 检查是否为Decimal，转换为浮点数
        return float(obj)
    return obj  # 否则返回原对象

# 定义自定义JSON编码器类，继承自json.JSONEncoder，用于处理非标准类型序列化
class DateEncoder(json.JSONEncoder):
    """以 cls=... 方式注入的编码器，行为与 default_encoder 保持一致。

    与 default_encoder 的区别：其他类型这里交给父类抛 TypeError，
    便于尽早暴露「有字段没处理」的问题，而不是悄悄输出不可序列化的值。
    """

    def default(self, obj):  # 重写default方法，处理序列化时的默认对象转换
        """把非标准类型转成 JSON 原生类型。

        参数：
            obj：待序列化对象。
        返回：
            转换后的字符串/浮点数；无法识别的类型交给父类处理。
        """
        if isinstance(obj, (date, datetime)):  # 检查对象是否为date或datetime类型，对于datetime返回带时间的字符串，对于date返回日期字符串
            return obj.strftime('%Y-%m-%d %H:%M:%S') if isinstance(obj, datetime) else obj.strftime('%Y-%m-%d')
        if isinstance(obj, timedelta):  # 检查对象是否为timedelta类型，将时间差转换为字符串
            return str(obj)
        if isinstance(obj, Decimal):  # 检查对象是否为Decimal类型，将Decimal转换为浮点数以兼容JSON
            return float(obj)
        return super().default(obj)  # 对于其他类型，调用父类默认方法