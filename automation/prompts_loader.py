# -*- coding: utf-8 -*-
"""提示词文件加载与安全渲染（纯标准库，零第三方依赖）。

- 提示词统一放在 ``automation/prompts/*.md``（UTF-8），优先读取
  ``config.prompts_dir``（环境变量 ``OKX_PROMPTS_DIR``），默认
  ``<root_dir>/automation/prompts``；若该默认目录不存在（例如临时目录单测），
  自动回退到包内自带的 ``automation/prompts``。
- 占位符写法为 ``{{variable_name}}``；**不使用 str.format()**，因此提示词里的
  JSON 示例 ``{ ... }`` 单花括号不会报错。
- ``strict=True``（默认）时缺少占位符变量会抛出清晰的 ``ValueError``；
  ``strict=False`` 时未提供的占位符原样保留。
- 对外入口：``load_prompt(name, config=None)`` 与
  ``render_prompt(name, context, config=None, strict=True)``。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

# 包内默认提示词目录：automation/prompts/
DEFAULT_PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _normalize_name(name: Any) -> str:
    """校验提示词名称（不允许路径分隔符 / 目录穿越），自动补全 .md 后缀。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("提示词名称不能为空")
    raw = name.strip()
    if "/" in raw or "\\" in raw or ".." in raw or not _NAME_RE.match(raw):
        raise ValueError(f"非法的提示词名称：{name!r}（只允许文件名，不允许路径）")
    return raw if raw.endswith(".md") else raw + ".md"


def _candidate_dirs(config: Any = None) -> List[Path]:
    """按优先级返回要查找的提示词目录列表。"""
    raw_dir = getattr(config, "prompts_dir", None) if config is not None else None
    if raw_dir not in (None, ""):
        base = Path(raw_dir)
    else:
        base = DEFAULT_PROMPTS_DIR

    dirs: List[Path] = []
    seen = set()

    def _add(path: Path) -> None:
        try:
            key = str(path.resolve())
        except Exception:  # noqa: BLE001
            key = str(path)
        if key not in seen:
            seen.add(key)
            dirs.append(path)

    _add(base)

    # 自定义目录（含默认的 root_dir / "automation" / "prompts"）里没有同名文件时，
    # 回退到包内自带的 automation/prompts，方便只覆盖单个提示词文件。
    if base != DEFAULT_PROMPTS_DIR:
        _add(DEFAULT_PROMPTS_DIR)
    return dirs


def _resolve_prompt_path(name: Any, config: Any = None) -> Path:
    filename = _normalize_name(name)
    dirs = _candidate_dirs(config)
    for directory in dirs:
        candidate = directory / filename
        if candidate.is_file():
            return candidate
    searched = ", ".join(str(d) for d in dirs)
    raise FileNotFoundError(f"提示词文件不存在：{filename}（已查找：{searched}）")


def load_prompt(name: Any, config: Any = None) -> str:
    """读取指定提示词文件（UTF-8），返回去除首尾空白、统一换行后的文本。"""
    path = _resolve_prompt_path(name, config)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as e:
        raise ValueError(f"提示词文件不是合法 UTF-8：{path}（{e}）") from e
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def render_prompt(
    name: Any,
    context: Mapping[str, Any],
    config: Any = None,
    strict: bool = True,
) -> str:
    """渲染提示词中的 ``{{variable_name}}`` 占位符。

    - context 中存在的变量替换为 ``str(value)``（None 转空字符串）；
    - 未提供的变量：strict=True 抛出 ValueError（列出缺失变量），
      strict=False 原样保留 ``{{variable_name}}``；
    - 提示词里的 JSON ``{...}`` 单花括号不受影响（不使用 str.format）。
    """
    template = load_prompt(name, config)
    ctx: Dict[str, Any] = dict(context or {})
    missing: List[str] = []

    def _replace(match: "re.Match[str]") -> str:
        var = match.group(1)
        if var in ctx:
            value = ctx[var]
            return "" if value is None else str(value)
        if var not in missing:
            missing.append(var)
        return match.group(0)

    rendered = _PLACEHOLDER_RE.sub(_replace, template)
    if missing and strict:
        raise ValueError(
            f"提示词 {name!r} 缺少占位符变量：{', '.join(missing)}"
        )
    return rendered


def list_prompt_files(config: Any = None) -> List[str]:
    """列出提示词目录中的 .md 文件名（按名称排序，便于自检）。"""
    dirs = _candidate_dirs(config)
    names = set()
    for directory in dirs:
        if not directory.is_dir():
            continue
        for p in directory.glob("*.md"):
            names.add(p.name)
    return sorted(names)


__all__ = [
    "DEFAULT_PROMPTS_DIR",
    "load_prompt",
    "render_prompt",
    "list_prompt_files",
]
