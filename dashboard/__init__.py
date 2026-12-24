# -*- coding: utf-8 -*-
"""OKX Orbit 本地监控面板（阶段 2）。

模块：
    dashboard.queries  面向面板的 SQLite 聚合查询与受控写入
    dashboard.server   ThreadingHTTPServer 静态文件 + REST JSON API
    dashboard.__main__ python -m dashboard 启动入口

纯标准库实现，零第三方依赖；静态页面不引用任何外网 CDN。
"""

__version__ = "0.2.0"
