# -*- Coding:UTF-8 -*- #
"""
@filename:__init__.py.py
@author:skmgt
@time:2026-12-12

测试包标记文件。

作用：
    1) 让 test/ 目录被识别为 Python 包，从而支持
       `.venv/Scripts/python.exe -m unittest discover -s test -t .` 这类
       以仓库根目录为顶层（-t .）的发现方式；
    2) 为 test 包内的用例提供共享命名空间（本身不导出任何对象）。

运行方式：
    .venv/Scripts/python.exe -m unittest discover -s test -t . -v

依赖：
    无。本文件不导入任何模块，保证测试发现阶段不会因为缺少第三方库而失败。
"""
