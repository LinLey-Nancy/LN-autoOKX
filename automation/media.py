# -*- coding: utf-8 -*-
"""图片校验（纯标准库，不依赖 Pillow）。

支持解析 PNG / JPEG / WEBP 文件头获取宽高，并校验：
- 文件存在且为普通文件
- 大小：> 0 且 ≤ 10MB（可配置）
- 分辨率：默认 width ≥ 300 且 height ≥ 200（可配置）
- 格式：仅接受 PNG / JPEG / WEBP

对外主入口：
    validate_images(paths, ...) -> {"ok": bool, "items": [...], "errors": [...]}
    parse_image_paths(post_row) -> List[str]
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10MB（与 OKX 短帖图片上限一致）
DEFAULT_MIN_WIDTH = 300
DEFAULT_MIN_HEIGHT = 200
SUPPORTED_FORMATS = ("PNG", "JPEG", "WEBP")

# 读取文件头用于解析的最大字节数（足够覆盖常见 EXIF / 扩展段）
_HEADER_READ_BYTES = 2 * 1024 * 1024


# ---------------------------------------------------------------------------
# 文件头解析
# ---------------------------------------------------------------------------

def _parse_png(data: bytes) -> Optional[Tuple[int, int]]:
    """PNG：签名 8 字节 + IHDR 长度(4)+类型(4)+宽(4)+高(4)。"""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    if data[12:16] != b"IHDR":
        return None
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return width, height


def _parse_jpeg(data: bytes) -> Optional[Tuple[int, int]]:
    """JPEG：扫描段标记，遇到 SOF 段读取高度与宽度。"""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(data)
    # SOF 标记：C0-C3, C5-C7, C9-CB, CD-CF；排除 C4(DHT)/C8(JPG)/CC(DAC)
    sof_markers = set(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
    while i + 1 < n:
        # 跳过非 0xFF 填充字节
        if data[i] != 0xFF:
            i += 1
            continue
        # 跳过连续的 0xFF 填充
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        # 无长度字段的标记
        if marker == 0xD9:  # EOI
            break
        if marker == 0xD8 or marker == 0x01 or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            break
        seg_len = int.from_bytes(data[i:i + 2], "big")
        if seg_len < 2:
            break
        if marker in sof_markers:
            # 段内容：长度(2) + 精度(1) + 高(2) + 宽(2)
            if i + 7 > n:
                break
            height = int.from_bytes(data[i + 3:i + 5], "big")
            width = int.from_bytes(data[i + 5:i + 7], "big")
            return width, height
        # 跳过整段（段长度包含自身 2 字节）
        i += seg_len
    return None


def _parse_webp(data: bytes) -> Optional[Tuple[int, int]]:
    """WEBP：RIFF....WEBP + VP8 / VP8L / VP8X 块。"""
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunk = data[12:16]
    if chunk == b"VP8 ":
        # 有损：3 字节帧标记 + 同步码 9D 01 2A + 宽(2 LE, 14bit) + 高(2 LE, 14bit)
        if len(data) < 30 or data[23:26] != b"\x9d\x01\x2a":
            return None
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
        return width, height
    if chunk == b"VP8L":
        # 无损：签名 0x2F + 4 字节比特流（前 14bit 宽-1，接着 14bit 高-1）
        if len(data) < 25 or data[20] != 0x2F:
            return None
        bits = int.from_bytes(data[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return width, height
    if chunk == b"VP8X":
        # 扩展：1 字节 flags + 3 字节保留 + 宽-1(3 LE) + 高-1(3 LE)
        if len(data) < 30:
            return None
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return width, height
    return None


def parse_image_header(data: bytes) -> Optional[Dict[str, Any]]:
    """解析内存中的图片字节头，返回 {format, width, height}；无法识别返回 None。"""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        return None
    raw = bytes(data)
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        dims = _parse_png(raw)
        fmt = "PNG"
    elif raw[:2] == b"\xff\xd8":
        dims = _parse_jpeg(raw)
        fmt = "JPEG"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        dims = _parse_webp(raw)
        fmt = "WEBP"
    else:
        return None
    if dims is None:
        return None
    width, height = dims
    if width <= 0 or height <= 0:
        return None
    return {"format": fmt, "width": int(width), "height": int(height)}


def probe_image(path: Union[str, Path]) -> Optional[Dict[str, Any]]:
    """读取文件头并返回 {format, width, height}；读取/解析失败返回 None。"""
    try:
        with open(path, "rb") as f:
            data = f.read(_HEADER_READ_BYTES)
    except OSError:
        return None
    return parse_image_header(data)


# ---------------------------------------------------------------------------
# 单张 / 批量校验
# ---------------------------------------------------------------------------

def _resolve_path(path: Union[str, Path], base_dir: Optional[Union[str, Path]] = None) -> Path:
    p = Path(str(path))
    if not p.is_absolute() and base_dir is not None:
        p = Path(base_dir) / p
    return p


def validate_image(
    path: Union[str, Path],
    *,
    base_dir: Optional[Union[str, Path]] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    min_width: int = DEFAULT_MIN_WIDTH,
    min_height: int = DEFAULT_MIN_HEIGHT,
) -> Dict[str, Any]:
    """校验单张图片，返回 {path, ok, format, width, height, size, errors}。"""
    raw_path = str(path) if path is not None else ""
    item: Dict[str, Any] = {
        "path": raw_path,
        "ok": False,
        "format": None,
        "width": None,
        "height": None,
        "size": None,
        "errors": [],
    }
    if not raw_path.strip():
        item["errors"].append("图片路径为空")
        return item

    resolved = _resolve_path(raw_path, base_dir)
    if not resolved.exists():
        item["errors"].append(f"图片文件不存在：{raw_path}")
        return item
    if not resolved.is_file():
        item["errors"].append(f"图片路径不是普通文件：{raw_path}")
        return item

    try:
        size = int(resolved.stat().st_size)
    except OSError as e:
        item["errors"].append(f"无法读取文件信息：{e}")
        return item
    item["size"] = size
    if size <= 0:
        item["errors"].append(f"图片文件为空（0 字节）：{raw_path}")
        return item
    if max_bytes is not None and max_bytes > 0 and size > int(max_bytes):
        item["errors"].append(
            f"图片过大：{size / (1024 * 1024):.2f}MB（上限 {int(max_bytes) / (1024 * 1024):.2f}MB）"
        )

    info = probe_image(resolved)
    if info is None:
        item["errors"].append(f"无法识别图片格式（仅支持 PNG/JPEG/WEBP）：{raw_path}")
        return item
    item["format"] = info["format"]
    item["width"] = info["width"]
    item["height"] = info["height"]

    if min_width and item["width"] < int(min_width):
        item["errors"].append(
            f"图片宽度不足：{item['width']}px（要求 ≥ {int(min_width)}px）"
        )
    if min_height and item["height"] < int(min_height):
        item["errors"].append(
            f"图片高度不足：{item['height']}px（要求 ≥ {int(min_height)}px）"
        )

    item["ok"] = len(item["errors"]) == 0
    return item


def validate_images(
    paths: Optional[Iterable[Any]],
    *,
    base_dir: Optional[Union[str, Path]] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    min_width: int = DEFAULT_MIN_WIDTH,
    min_height: int = DEFAULT_MIN_HEIGHT,
    max_count: Optional[int] = None,
) -> Dict[str, Any]:
    """批量校验图片，返回 {ok, items, errors}。

    - paths 为空 / None 时视为通过（ok=True，items=[]）。
    - 任意一张不通过则整体 ok=False，errors 汇总为「path: 原因」。
    """
    if paths is None:
        raw_paths: List[Any] = []
    elif isinstance(paths, (str, Path)):
        raw_paths = [paths]
    else:
        raw_paths = list(paths)

    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    if max_count is not None and max_count >= 0 and len(raw_paths) > int(max_count):
        errors.append(f"图片数量过多：{len(raw_paths)} 张（最多 {int(max_count)} 张）")

    for p in raw_paths:
        item = validate_image(
            p,
            base_dir=base_dir,
            max_bytes=max_bytes,
            min_width=min_width,
            min_height=min_height,
        )
        items.append(item)
        for err in item["errors"]:
            errors.append(f"{item['path']}: {err}" if item["path"] else err)

    ok = len(errors) == 0 and all(it["ok"] for it in items)
    return {"ok": ok, "items": items, "errors": errors}


# ---------------------------------------------------------------------------
# posts.image_paths_json 安全解析
# ---------------------------------------------------------------------------

def _row_value(post_row: Any, key: str) -> Any:
    if post_row is None:
        return None
    if isinstance(post_row, dict):
        return post_row.get(key)
    try:
        return post_row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _extract_path_item(item: Any) -> Optional[str]:
    if isinstance(item, str):
        s = item.strip()
        return s or None
    if isinstance(item, dict):
        for key in ("path", "file", "local_path", "filename"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def parse_image_paths(post_row: Any) -> List[str]:
    """安全解析 posts.image_paths_json，返回去重后的本地路径列表（绝不抛异常）。

    兼容：JSON 字符串数组、JSON 对象数组（取 path/file 字段）、已解析的 list、
    以及 sqlite3.Row / dict。空值或非法 JSON 返回 []。
    """
    raw = _row_value(post_row, "image_paths_json")
    if raw is None or raw == "":
        return []
    data: Any
    if isinstance(raw, (list, tuple)):
        data = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return []
    else:
        return []
    if isinstance(data, dict):
        if isinstance(data.get("paths"), list):
            data = data["paths"]
        else:
            data = [data]
    if not isinstance(data, list):
        return []

    out: List[str] = []
    seen = set()
    for item in data:
        p = _extract_path_item(item)
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


# 兼容不同调用习惯的别名（模块未显式要求，但便于复用）
get_image_dimensions = probe_image

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MIN_WIDTH",
    "DEFAULT_MIN_HEIGHT",
    "SUPPORTED_FORMATS",
    "parse_image_header",
    "probe_image",
    "get_image_dimensions",
    "validate_image",
    "validate_images",
    "parse_image_paths",
]
