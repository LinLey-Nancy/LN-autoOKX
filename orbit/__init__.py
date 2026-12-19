# -*- coding: utf-8 -*-
"""OKX 星球（OKX Orbit）操作工具。

模块：
    orbit.api      只读 HTTP 接口（匿名可调，经本地代理）
    orbit.signing  OKX ont SDK needSign 签名复现（Ok-Verify-*）
    orbit.bridge   通过 browser-harness 在已登录的 Agent Chrome 页面上下文调用写接口
    orbit.cli      命令行入口（python -m orbit ...）
"""

__version__ = "0.1.0"
