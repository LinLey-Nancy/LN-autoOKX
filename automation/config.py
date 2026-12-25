# -*- coding: utf-8 -*-
"""配置加载：可选 .env（纯标准库解析，不覆盖已有环境变量）+ Config dataclass。

所有路径默认基于仓库根目录动态推导（Path(__file__).resolve().parent.parent），
不在代码中硬编码任何绝对路径。
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, Mapping, Optional, Union

# 仓库根目录：automation/ 的上一级
DEFAULT_ROOT_DIR = Path(__file__).resolve().parent.parent

# 默认常量（均可用环境变量覆盖）
DEFAULT_OKX_PROXY = "http://127.0.0.1:7897"
DEFAULT_CDP_URL = "http://127.0.0.1:9333"
DEFAULT_TZ = "Asia/Shanghai"
DEFAULT_AUTHOR_ID = "913845612310216704"
DEFAULT_LLM_BACKEND = "claude_cli"
DEFAULT_CLAUDE_BIN = "claude"
DEFAULT_CLAUDE_EFFORT = "max"
DEFAULT_LLM_TIMEOUT_SEC = 240
DEFAULT_TG_POLL_TIMEOUT_SEC = 25

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ---------------------------------------------------------------------------
# 时间辅助（Windows 无 tzdata 时对 Asia/Shanghai 等提供固定偏移兜底）
# ---------------------------------------------------------------------------

_SHANGHAI_NAMES = {
    "Asia/Shanghai", "Asia/Chongqing", "Asia/Harbin", "Asia/Hong_Kong",
    "Asia/Taipei", "Asia/Macau", "PRC", "ROC",
}


def get_tz(name: Optional[str] = None) -> tzinfo:
    """返回指定时区的 tzinfo；失败时按常见时区做固定偏移兜底。"""
    tz_name = (name or DEFAULT_TZ).strip() or DEFAULT_TZ
    try:
        from zoneinfo import ZoneInfo  # Python 3.9+；Windows 无 tzdata 时可能失败
        return ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        if tz_name in _SHANGHAI_NAMES:
            return timezone(timedelta(hours=8))
        if tz_name.upper() in ("UTC", "GMT", "Z"):
            return timezone.utc
        if tz_name.upper() == "LOCAL":
            return datetime.now().astimezone().tzinfo or timezone.utc
        # 兜底按东八区处理（项目默认时区）
        return timezone(timedelta(hours=8))


def now_iso(tz_name: Optional[str] = None) -> str:
    """当前时间 ISO 8601（带时区偏移），如 2026-12-24T15:20:00+08:00。"""
    return datetime.now(get_tz(tz_name)).isoformat(timespec="seconds")


def to_iso(dt: Optional[datetime], tz_name: Optional[str] = None) -> Optional[str]:
    """把 datetime 规范成带时区偏移的 ISO 字符串。"""
    if dt is None:
        return None
    tz = get_tz(tz_name)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz).isoformat(timespec="seconds")


def parse_datetime(value: object, tz_name: Optional[str] = None) -> Optional[datetime]:
    """宽松解析时间：datetime / 秒或毫秒时间戳 / ISO / 'YYYY-MM-DD HH:MM[:SS]'。

    返回带时区的 datetime；无法解析返回 None。
    """
    if value is None:
        return None
    tz = get_tz(tz_name)
    if isinstance(value, datetime):
        return value.replace(tzinfo=tz) if value.tzinfo is None else value
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # 毫秒
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=tz)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{10,16}", s):
        return parse_datetime(int(s), tz_name)
    # 兼容末尾 Z
    iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso_s)
        return dt.replace(tzinfo=tz) if dt.tzinfo is None else dt
    except ValueError:
        pass
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# .env 解析
# ---------------------------------------------------------------------------

def parse_env_file(path: Union[str, Path]) -> Dict[str, str]:
    """解析 .env 文件（KEY=VALUE）。支持 # 注释、空行、export 前缀、引号。

    不修改环境变量；文件不存在返回空字典。
    """
    p = Path(path)
    result: Dict[str, str] = {}
    if not p.is_file():
        return result
    try:
        text = p.read_text(encoding="utf-8-sig")
    except OSError:
        return result
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.match(key):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            quote = val[0]
            val = val[1:-1]
            if quote == '"':
                val = (
                    val.replace("\\n", "\n")
                    .replace("\\t", "\t")
                    .replace('\\"', '"')
                    .replace("\\\\", "\\")
                )
        else:
            # 去掉未加引号值后面的行内注释（空白 + # 开头）
            val = re.sub(r"\s+#.*$", "", val).strip()
        result[key] = val
    return result


def load_env_file(
    path: Union[str, Path],
    env: Optional[Dict[str, str]] = None,
    *,
    override: bool = False,
) -> Dict[str, str]:
    """加载 .env 到给定映射（默认 os.environ）。默认不覆盖已有键。"""
    target = os.environ if env is None else env
    values = parse_env_file(path)
    for key, val in values.items():
        if override or key not in target:
            target[key] = val
    return values


def _first_env(env: Mapping[str, str], names: tuple, default: str = "") -> str:
    """按顺序取第一个非空环境变量值。"""
    for name in names:
        val = env.get(name)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return default


def _env_int(env: Mapping[str, str], names: tuple, default: int) -> int:
    raw = _first_env(env, names, "")
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return default


def _env_path(env: Mapping[str, str], names: tuple, default: Path) -> Path:
    raw = _first_env(env, names, "")
    if raw:
        return Path(os.path.expanduser(raw))
    return default


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class Config:
    """自动化配置。所有字段均可由环境变量 / .env 覆盖。"""

    root_dir: Path = field(default_factory=lambda: DEFAULT_ROOT_DIR)
    data_dir: Optional[Path] = None
    db_path: Optional[Path] = None
    log_dir: Optional[Path] = None
    okx_proxy: str = DEFAULT_OKX_PROXY
    cdp_url: str = DEFAULT_CDP_URL
    tz: str = DEFAULT_TZ
    author_id: str = DEFAULT_AUTHOR_ID
    llm_backend: str = DEFAULT_LLM_BACKEND
    claude_bin: str = DEFAULT_CLAUDE_BIN
    tg_bot_token: str = field(default="", repr=False)
    tg_chat_id: str = ""
    tg_proxy: Optional[str] = None
    # 阶段 3：LLM 选项（cc-switch 的 Claude CLI 默认最高档；openai_compat 为迁云备用）
    claude_effort: str = DEFAULT_CLAUDE_EFFORT
    llm_base_url: str = ""
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = ""
    llm_timeout_sec: int = DEFAULT_LLM_TIMEOUT_SEC
    # 阶段 3：Telegram 双向 Bot
    tg_bot_enabled: str = "0"
    tg_poll_timeout_sec: int = DEFAULT_TG_POLL_TIMEOUT_SEC
    # 阶段 6：提示词目录与自动截图（均为可选配置，保留既有默认行为）
    prompts_dir: Optional[Path] = None
    capture_enabled: str = "1"
    capture_owner: str = "claude"
    capture_auto_stop_chrome: str = "1"
    # 阶段 7：优先用本地数据图卡片（HTML -> headless PNG），失败再回退网页截图
    capture_local_charts: str = "1"

    def __post_init__(self) -> None:
        self.root_dir = Path(self.root_dir)
        if self.data_dir is None:
            self.data_dir = self.root_dir / "data"
        else:
            self.data_dir = Path(self.data_dir)
        if self.db_path is None:
            self.db_path = self.data_dir / "orbit_auto.db"
        else:
            self.db_path = Path(self.db_path)
        if self.log_dir is None:
            self.log_dir = self.root_dir / "logs"
        else:
            self.log_dir = Path(self.log_dir)
        if self.prompts_dir is None:
            self.prompts_dir = self.root_dir / "automation" / "prompts"
        else:
            self.prompts_dir = Path(self.prompts_dir)
        if not self.tg_proxy:
            self.tg_proxy = self.okx_proxy

    def ensure_dirs(self) -> None:
        """创建数据目录、日志目录与数据库父目录。"""
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)
        Path(self.log_dir).mkdir(parents=True, exist_ok=True)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)


def build_config(
    env: Optional[Mapping[str, str]] = None,
    *,
    root_dir: Optional[Union[str, Path]] = None,
) -> Config:
    """根据环境变量映射构造 Config（路径默认基于 root_dir 推导）。"""
    env_map: Mapping[str, str] = os.environ if env is None else env
    root = Path(root_dir).resolve() if root_dir is not None else DEFAULT_ROOT_DIR
    data_dir = _env_path(env_map, ("OKX_DATA_DIR", "ORBIT_DATA_DIR", "OKX_AUTO_DATA_DIR"), root / "data")
    db_path = _env_path(env_map, ("OKX_DB_PATH", "ORBIT_DB_PATH", "OKX_AUTO_DB_PATH"), data_dir / "orbit_auto.db")
    log_dir = _env_path(env_map, ("OKX_LOG_DIR", "ORBIT_LOG_DIR", "OKX_AUTO_LOG_DIR"), root / "logs")
    okx_proxy = _first_env(env_map, ("OKX_PROXY",), DEFAULT_OKX_PROXY) or DEFAULT_OKX_PROXY
    cdp_url = _first_env(env_map, ("OKX_CDP_URL", "CDP_URL", "BROWSER_CDP_URL"), DEFAULT_CDP_URL) or DEFAULT_CDP_URL
    tz = _first_env(env_map, ("OKX_TZ", "AUTOMATION_TZ"), DEFAULT_TZ) or DEFAULT_TZ
    author_id = _first_env(env_map, ("OKX_AUTHOR_ID", "ORBIT_AUTHOR_ID"), DEFAULT_AUTHOR_ID) or DEFAULT_AUTHOR_ID
    llm_backend = _first_env(env_map, ("LLM_BACKEND", "OKX_LLM_BACKEND"), DEFAULT_LLM_BACKEND) or DEFAULT_LLM_BACKEND
    claude_bin = _first_env(env_map, ("CLAUDE_BIN", "OKX_CLAUDE_BIN"), DEFAULT_CLAUDE_BIN) or DEFAULT_CLAUDE_BIN
    claude_effort = _first_env(env_map, ("CLAUDE_EFFORT", "OKX_CLAUDE_EFFORT"), DEFAULT_CLAUDE_EFFORT) or DEFAULT_CLAUDE_EFFORT
    llm_base_url = _first_env(env_map, ("LLM_BASE_URL", "OKX_LLM_BASE_URL"), "")
    llm_api_key = _first_env(env_map, ("LLM_API_KEY", "OKX_LLM_API_KEY"), "")
    llm_model = _first_env(env_map, ("LLM_MODEL", "OKX_LLM_MODEL"), "")
    llm_timeout_sec = _env_int(env_map, ("LLM_TIMEOUT_SEC", "OKX_LLM_TIMEOUT_SEC"), DEFAULT_LLM_TIMEOUT_SEC)
    tg_bot_token = _first_env(env_map, ("TG_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"), "")
    tg_chat_id = _first_env(env_map, ("TG_CHAT_ID", "TELEGRAM_CHAT_ID"), "")
    # TG_PROXY 未配置时回退到 okx_proxy；direct/none/off 由 notify_tg 统一按强制直连处理
    tg_proxy = _first_env(env_map, ("TG_PROXY", "TELEGRAM_PROXY"), "") or okx_proxy
    tg_bot_enabled = _first_env(env_map, ("TG_BOT_ENABLED", "OKX_TG_BOT_ENABLED"), "0") or "0"
    tg_poll_timeout_sec = _env_int(
        env_map, ("TG_POLL_TIMEOUT_SEC", "OKX_TG_POLL_TIMEOUT_SEC"), DEFAULT_TG_POLL_TIMEOUT_SEC
    )
    prompts_dir = _env_path(
        env_map, ("OKX_PROMPTS_DIR",), root / "automation" / "prompts"
    )
    capture_enabled = _first_env(env_map, ("OKX_CAPTURE_ENABLED",), "1") or "1"
    capture_owner = _first_env(env_map, ("OKX_CAPTURE_OWNER",), "claude") or "claude"
    capture_auto_stop_chrome = (
        _first_env(env_map, ("OKX_CAPTURE_AUTO_STOP_CHROME",), "1") or "1"
    )
    capture_local_charts = (
        _first_env(env_map, ("OKX_CAPTURE_LOCAL_CHARTS",), "1") or "1"
    )

    return Config(
        root_dir=root,
        data_dir=data_dir,
        db_path=db_path,
        log_dir=log_dir,
        okx_proxy=okx_proxy,
        cdp_url=cdp_url,
        tz=tz,
        author_id=str(author_id),
        llm_backend=llm_backend,
        claude_bin=claude_bin,
        tg_bot_token=tg_bot_token,
        tg_chat_id=tg_chat_id,
        tg_proxy=tg_proxy,
        claude_effort=claude_effort,
        llm_base_url=llm_base_url,
        llm_api_key=llm_api_key,
        llm_model=llm_model,
        llm_timeout_sec=llm_timeout_sec,
        tg_bot_enabled=tg_bot_enabled,
        tg_poll_timeout_sec=tg_poll_timeout_sec,
        prompts_dir=prompts_dir,
        capture_enabled=capture_enabled,
        capture_owner=capture_owner,
        capture_auto_stop_chrome=capture_auto_stop_chrome,
        capture_local_charts=capture_local_charts,
    )


def load_config(
    *,
    root_dir: Optional[Union[str, Path]] = None,
    env_file: Optional[Union[str, Path]] = None,
    env: Optional[Dict[str, str]] = None,
    use_dotenv: bool = True,
) -> Config:
    """加载配置。

    - env=None（CLI 常规用法）：读取 os.environ，并把 root_dir/.env 中缺失的键写入 os.environ
      （不覆盖已有环境变量）。
    - 显式传入 env（测试用）：只做本地合并，不修改 os.environ。
    """
    root = Path(root_dir).resolve() if root_dir is not None else DEFAULT_ROOT_DIR
    dotenv_path = Path(env_file) if env_file is not None else (root / ".env")
    if env is None:
        if use_dotenv and dotenv_path.is_file():
            load_env_file(dotenv_path, os.environ, override=False)
        return build_config(os.environ, root_dir=root)
    merged: Dict[str, str] = dict(env)
    if use_dotenv and dotenv_path.is_file():
        for key, val in parse_env_file(dotenv_path).items():
            merged.setdefault(key, val)
    return build_config(merged, root_dir=root)


def sync_orbit_env(cfg: Config) -> None:
    """把配置中的代理同步给 orbit.api（其运行时读取 OKX_PROXY）。"""
    current = os.environ.get("OKX_PROXY")
    if current is None or str(current).strip() == "":
        os.environ["OKX_PROXY"] = cfg.okx_proxy or ""


# ---------------------------------------------------------------------------
# 文件日志（轮转）
# ---------------------------------------------------------------------------

_FILE_HANDLER_MARK = "_okx_rotating_file_handler"
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5MB
DEFAULT_LOG_BACKUP_COUNT = 5


class _AutoCloseRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler 变体：每次写入后关闭文件句柄。

    后台 tick / tg-bot 日志量很低，关句柄不影响性能；好处是 Windows 下不会长期占用
    日志文件（轮转/清理/测试临时目录删除都不会被锁）。
    """

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("delay", True)
        super().__init__(*args, **kwargs)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                self.acquire()
                try:
                    if self.stream is not None:
                        try:
                            self.stream.close()
                        finally:
                            self.stream = None
                finally:
                    self.release()
            except Exception:  # noqa: BLE001
                pass

    def handleError(self, record: logging.LogRecord) -> None:
        # 日志文件暂时不可写（如目录被清理）时静默跳过，避免 stderr 刷 "--- Logging error ---"
        return


def setup_file_logging(
    config: Optional[Config],
    name: str = "automation",
    *,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
    level: int = logging.INFO,
) -> Optional[logging.Handler]:
    """为指定 logger 配置轮转文件日志（logs/<name>.log，UTF-8，5MB × 5，幂等）。

    返回挂上的 handler；配置失败返回 None（日志不可用不应影响主流程）。
    重复调用会替换旧的文件 handler，不会叠加重复写同一行。
    """
    if config is None:
        return None
    try:
        log_dir = Path(getattr(config, "log_dir", None) or (Path(config.root_dir) / "logs"))
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{name}.log"
        target_logger = logging.getLogger(name)
        for old in list(target_logger.handlers):
            if getattr(old, _FILE_HANDLER_MARK, False):
                target_logger.removeHandler(old)
                try:
                    old.close()
                except Exception:  # noqa: BLE001
                    pass
        handler = _AutoCloseRotatingFileHandler(
            str(log_path),
            maxBytes=int(max_bytes),
            backupCount=int(backup_count),
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        handler.setLevel(level)
        setattr(handler, _FILE_HANDLER_MARK, True)
        target_logger.addHandler(handler)
        if target_logger.level == logging.NOTSET or target_logger.level > level:
            target_logger.setLevel(level)
        return handler
    except Exception:  # noqa: BLE001
        return None
