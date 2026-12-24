# -*- coding: utf-8 -*-
"""python -m dashboard [--host HOST] [--port PORT] 启动本地监控面板。"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from automation.config import load_config, sync_orbit_env

from .server import run_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m dashboard",
        description="OKX Orbit 本地监控面板（默认 127.0.0.1:8787，纯标准库实现）",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="监听地址（默认取 Config.dashboard_host，即 127.0.0.1）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="监听端口（默认取 Config.dashboard_port，即 8787；0 表示随机端口）",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config()
    sync_orbit_env(cfg)
    host = args.host if args.host is not None else cfg.dashboard_host
    port = args.port if args.port is not None else cfg.dashboard_port
    try:
        run_server(cfg, host=host, port=port)
    except OSError as e:
        print(f"[错误] 启动监控面板失败（{host}:{port}）：{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
