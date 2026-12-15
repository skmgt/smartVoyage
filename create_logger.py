# -*- Coding:UTF-8 -*- #
"""
@filename:create_logger.py
@author:skmgt
@time:2026-12-12

统一日志初始化。控制台只输出 INFO 及以上，文件保留 DEBUG 方便排查外部接口问题。
"""
import logging
import os

from config import Config


def setup_logger(name, log_file='logs/app.log'):
    """创建（或复用）一个同时写控制台和文件的日志记录器。

    Args:
        name: logger 名称，项目内统一使用 "SmartVoyage"。
        log_file: 日志文件路径，默认相对当前工作目录。

    Returns:
        配置好的 logging.Logger 实例。
    """
    # 创建日志文件夹；日志目录可能尚未存在，先确保父目录可用
    os.makedirs(os.path.dirname(log_file), exist_ok=True)

    # 获取日志记录器
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    # 防止重复输出的关键！
    logger.propagate = False

    # 定义日志格式
    formatter = logging.Formatter('%(name)s - %(asctime)s - %(levelname)s - %(message)s')

    # 创建控制台处理器
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(logging.INFO)  # 每个日志处理器可以单独设置日志级别，但是这个日志级别必须高于或等于处理器级别

    # 创建文件处理器
    file_handler = logging.FileHandler(filename=log_file, encoding="utf-8", mode="a")
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.DEBUG)

    # 将处理器添加到日志记录器中
    if not logger.handlers:  # 先进行判断，再进行添加。避免重复添加处理器
        logger.addHandler(console_handler)
        logger.addHandler(file_handler)

    return logger

# 模块级单例：其他模块 `from create_logger import logger` 即可复用同一套处理器
logger = setup_logger('SmartVoyage', Config().log_file)