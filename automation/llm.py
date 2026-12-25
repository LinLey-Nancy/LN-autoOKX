# -*- coding: utf-8 -*-
"""LLM 封装：统一支持 claude_cli（复用本机 cc-switch 配置）与 openai_compat（迁云备用）。

设计要点：
- claude_cli：通过 subprocess 调起 ``claude`` CLI，prompt 走 stdin 喂入（规避 Windows
  命令行 32KB 限制与引号转义问题），在临时空目录运行以隔离当前仓库上下文；
  不读取、不保存、不修改用户任何配置文件或密钥。
- openai_compat：纯标准库 urllib 调用 ``<base_url>/chat/completions``。
- 所有异常统一封装为 :class:`LLMError`，错误信息自动脱敏，绝不打印 API Key。
- 提供 JSON 容错提取 + 自动 repair 重试，以及多候选生成 + 独立评委盲评。
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .config import Config, DEFAULT_CLAUDE_EFFORT, DEFAULT_CLAUDE_BIN, load_config

DEFAULT_JUDGE_SYSTEM = (
    "你是一名严格、独立的评审员。只依据给定的评分标准评判匿名候选，"
    "不偏袒任何候选，也不猜测候选来源；只输出合法 JSON。"
)

_FENCE_RE = re.compile(r"```[A-Za-z0-9_-]*[ \t]*\r?\n?(.*?)```", re.S)


class LLMError(RuntimeError):
    """LLM 调用 / 解析错误（消息已脱敏，不包含任何密钥）。"""


@dataclass
class LLMResult:
    """一次 LLM 调用的结果。"""

    text: str
    backend: str
    effort: str
    duration_ms: int
    raw_meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "backend": self.backend,
            "effort": self.effort,
            "duration_ms": self.duration_ms,
            "raw_meta": self.raw_meta,
        }


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _clip_text(value: Any, limit: int = 400) -> str:
    """压缩空白并截断文本，仅用于错误信息与日志。"""
    s = "" if value is None else str(value)
    s = s.replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def redact_secrets(text: Any, secrets: Iterable[str]) -> str:
    """把文本中的密钥替换为 ***，并兜底遮蔽常见 token 形态。"""
    s = "" if text is None else str(text)
    for sec in secrets:
        sec_s = str(sec or "").strip()
        if len(sec_s) >= 4:
            s = s.replace(sec_s, "***")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+", r"\1***", s)
    s = re.sub(r"\bsk-[A-Za-z0-9_\-]{6,}", "sk-***", s)
    return s


def normalize_backend(value: Any) -> str:
    """归一化 LLM_BACKEND 取值。"""
    v = str(value or "").strip().lower()
    if v in ("", "claude", "claude-cli", "claude_cli", "claude_code", "claude-code"):
        return "claude_cli"
    if v in ("openai", "openai_compat", "openai-compat", "openai-compatible", "http"):
        return "openai_compat"
    return v


# ---------------------------------------------------------------------------
# claude_cli 命令构造
# ---------------------------------------------------------------------------

def _is_windows() -> bool:
    """是否运行在 Windows（独立成函数便于离线单测模拟 Windows 环境）。"""
    return os.name == "nt"


def _npm_native_exe_candidates(shim_path: str, stem: str) -> List[str]:
    """npm 全局 shim 同目录下的原生 claude.exe 候选路径。

    Windows 上 npm 安装的 ``claude``（无扩展名 POSIX 脚本）/ ``claude.cmd`` /
    ``claude.ps1`` 都只是 shim，真正可执行文件在
    ``<npm_dir>/node_modules/@anthropic-ai/claude-code/bin/claude.exe``。
    直接调用该 exe 可彻底避免 WinError 193 与 cmd/ps1 的参数转义、UTF-8 编码问题。
    """
    directory = os.path.dirname(shim_path)
    if not directory:
        return []
    candidates = [
        os.path.join(
            directory, "node_modules", "@anthropic-ai", "claude-code", "bin", "claude.exe"
        )
    ]
    if stem and stem.lower() != "claude":
        candidates.append(
            os.path.join(
                directory, "node_modules", "@anthropic-ai", "claude-code", "bin", f"{stem}.exe"
            )
        )
    return candidates


def _resolve_windows_claude_path(resolved: str) -> str:
    """Windows 下修正 claude 可执行路径（纯函数，不联网，仅检查本地文件是否存在）。

    1) 若解析到 npm shim（无扩展名 / .cmd / .ps1 / .bat），优先同目录
       ``node_modules/@anthropic-ai/claude-code/bin/claude.exe``；
    2) 否则若无扩展名或为脚本类型，按 ``.exe -> .ps1 -> .cmd -> .bat`` 优先级
       在同目录查找同名文件；
    3) 找不到更合适的候选时原样返回。
    """
    raw = str(resolved or "").strip()
    if not raw:
        return raw
    directory = os.path.dirname(raw)
    base = os.path.basename(raw)
    stem, ext = os.path.splitext(base)
    ext_l = ext.lower()
    if ext_l == ".exe":
        return raw

    if ext_l in ("", ".cmd", ".ps1", ".bat"):
        for cand in _npm_native_exe_candidates(raw, stem):
            if os.path.isfile(cand):
                return cand

    if ext_l in ("", ".cmd", ".ps1", ".bat", ".sh") and directory:
        for suffix in (".exe", ".ps1", ".cmd", ".bat"):
            cand = os.path.join(directory, stem + suffix)
            if cand != raw and os.path.isfile(cand):
                return cand
    return raw


def resolve_claude_bin(claude_bin: str) -> str:
    """解析 claude 实际可执行路径。

    - 非 Windows：保持 ``shutil.which`` 行为不变（Linux 云服务器迁移）。
    - Windows：npm 安装目录同时存在无扩展名脚本 / ``claude.cmd`` / ``claude.ps1``，
      ``shutil.which("claude")`` 可能命中无扩展名脚本导致 ``WinError 193``；
      因此解析后再做一次本地修正，优先指向原生 ``claude.exe`` 或可用的脚本包装。
    """
    raw = str(claude_bin or DEFAULT_CLAUDE_BIN).strip() or DEFAULT_CLAUDE_BIN
    resolved = shutil.which(raw)
    if not _is_windows():
        return resolved or raw
    if resolved:
        return _resolve_windows_claude_path(resolved)
    # which 未命中时，如果传入的是带目录的本地路径，也尝试同目录修正
    return _resolve_windows_claude_path(raw) if raw else raw


def build_claude_command(
    claude_bin: str,
    effort: str = DEFAULT_CLAUDE_EFFORT,
    system_prompt: str = "",
) -> List[str]:
    """构造 claude CLI 命令（prompt 不进命令行参数，由 stdin 喂入）。

    - .ps1：``powershell -NoProfile -ExecutionPolicy Bypass -File <path> ...``
    - .cmd / .bat：直接调用（由系统 shell 处理）
    - 其它：直接调用解析后的可执行文件
    """
    resolved = resolve_claude_bin(claude_bin)
    args: List[str] = [
        "-p",
        "--output-format", "json",
        "--tools", "",
        "--effort", str(effort or DEFAULT_CLAUDE_EFFORT),
    ]
    if system_prompt:
        args.extend(["--system-prompt", str(system_prompt)])

    lower = resolved.lower()
    if lower.endswith(".ps1"):
        return [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy", "Bypass",
            "-File", resolved,
        ] + args
    # .cmd / .bat / 可执行文件直接调用
    return [resolved] + args


def parse_claude_output(stdout: str, stderr: str, returncode: int) -> Tuple[str, Dict[str, Any]]:
    """解析 claude CLI 输出：优先 JSON 的 result 字段，兜底纯文本。"""
    out = (stdout or "").lstrip("\ufeff").strip()
    err = (stderr or "").lstrip("\ufeff").strip()
    parsed: Any = None

    if out:
        try:
            parsed = json.loads(out)
        except ValueError:
            parsed = None
            # 有时 stdout 前面混有日志，尝试从末尾行找 JSON 对象
            for line in reversed([ln.strip() for ln in out.splitlines() if ln.strip()]):
                try:
                    candidate = json.loads(line)
                except ValueError:
                    continue
                if isinstance(candidate, dict):
                    parsed = candidate
                    break

    if isinstance(parsed, dict):
        subtype = str(parsed.get("subtype") or "").lower()
        if parsed.get("is_error") is True or subtype.startswith("error"):
            msg = (
                parsed.get("result")
                or parsed.get("error")
                or parsed.get("message")
                or err
                or "未知错误"
            )
            raise LLMError(f"claude_cli 返回错误：{_clip_text(msg, 500)}")
        if returncode not in (0, None):
            msg = parsed.get("result") or err or out
            raise LLMError(f"claude_cli 退出码 {returncode}：{_clip_text(msg, 400)}")
        if "result" in parsed:
            result = parsed.get("result")
            if result is None:
                result_text = ""
            elif isinstance(result, str):
                result_text = result
            else:
                result_text = json.dumps(result, ensure_ascii=False)
            meta: Dict[str, Any] = {k: v for k, v in parsed.items() if k != "result"}
            meta["returncode"] = returncode
            return result_text, meta
        return out, {"returncode": returncode, "fallback": "json_without_result"}

    if returncode not in (0, None):
        raise LLMError(f"claude_cli 退出码 {returncode}：{_clip_text(err or out, 400)}")
    if not out:
        raise LLMError(f"claude_cli 无输出：{_clip_text(err, 400) or '空响应'}")
    return out, {"returncode": returncode, "fallback": "plain_text"}


# ---------------------------------------------------------------------------
# JSON 容错提取
# ---------------------------------------------------------------------------

def _ensure_json_container(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    raise ValueError("JSON 顶层必须是对象或数组")


def extract_json(text: Any) -> Any:
    """从模型输出中提取首个合法 JSON（支持 markdown 代码围栏与前后杂文）。

    顶层必须是 dict 或 list；失败抛 ValueError。
    """
    if text is None:
        raise ValueError("输出为空，无法解析 JSON")
    raw = str(text).lstrip("\ufeff").strip()
    if not raw:
        raise ValueError("输出为空，无法解析 JSON")

    candidates: List[str] = []
    for match in _FENCE_RE.finditer(raw):
        inner = (match.group(1) or "").strip()
        if inner:
            candidates.append(inner)
    candidates.append(raw)

    decoder = json.JSONDecoder()
    for cand in candidates:
        try:
            return _ensure_json_container(json.loads(cand))
        except (ValueError, TypeError):
            pass
        for idx, ch in enumerate(cand):
            if ch not in "{[":
                continue
            try:
                obj, _end = decoder.raw_decode(cand[idx:])
            except ValueError:
                continue
            try:
                return _ensure_json_container(obj)
            except ValueError:
                continue
    raise ValueError("未能从输出中提取到合法 JSON 对象或数组")


def _build_repair_prompt(original_prompt: str, bad_output: str, error: str) -> str:
    bad_raw = "" if bad_output is None else str(bad_output)
    if len(bad_raw) > 8000:
        bad_raw = bad_raw[:8000] + "…"
    task_raw = "" if original_prompt is None else str(original_prompt)
    if len(task_raw) > 3000:
        task_raw = task_raw[:3000] + "…"
    return (
        "你上一次的输出无法解析为合法 JSON。\n"
        f"解析错误：{error}\n\n"
        "上一次的原始输出：\n<<<OUTPUT\n"
        f"{bad_raw}\n"
        "OUTPUT>>>\n\n"
        "原始任务要求（供参考）：\n<<<TASK\n"
        f"{task_raw}\n"
        "TASK>>>\n\n"
        "请修正格式并只输出一个合法 JSON 对象或数组："
        "不要 markdown 代码围栏，不要输出任何解释文字。"
    )


# ---------------------------------------------------------------------------
# 评委输出解析
# ---------------------------------------------------------------------------

def _to_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        m = re.search(r"-?\d+", value)
        if m:
            try:
                return int(m.group(0))
            except ValueError:
                return None
    return None


def _to_score(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _parse_judge_verdict(
    verdict: Any,
    n: int,
    *,
    rng: Optional[random.Random] = None,
    scores_out: Optional[Dict[int, float]] = None,
) -> Tuple[int, Optional[float], str]:
    """解析评委 JSON，返回 (0 基 chosen_index, score, reason)。

    ``rng`` 用于同分时的随机 tie-break（默认使用系统随机源，避免固定选最小下标）；
    ``scores_out`` 非空时回填各候选评分（0 基下标 -> 分数）供上层复盘。
    """
    if n <= 0:
        raise LLMError("候选数量无效")
    if not isinstance(verdict, (dict, list)):
        raise LLMError("评委返回的 JSON 不是对象或数组")

    entries: List[Any] = []
    best_raw: Any = None
    best_is_index = False
    overall_reason = ""
    overall_score: Optional[float] = None

    if isinstance(verdict, dict):
        for key in ("scores", "evaluations", "candidates", "ratings", "ranking"):
            value = verdict.get(key)
            if isinstance(value, list):
                entries = value
                break
            if isinstance(value, dict):
                for k, val in value.items():
                    cand_num = _to_int(k)
                    if cand_num is None:
                        continue
                    if isinstance(val, dict):
                        item = dict(val)
                        item.setdefault("candidate", cand_num)
                        entries.append(item)
                    else:
                        entries.append({"candidate": cand_num, "score": val})
                break
        for key in ("best", "best_candidate", "winner", "chosen"):
            if verdict.get(key) is not None:
                best_raw = verdict.get(key)
                best_is_index = False
                break
        if best_raw is None:
            for key in ("best_index", "chosen_index", "index"):
                if verdict.get(key) is not None:
                    best_raw = verdict.get(key)
                    best_is_index = True
                    break
        for key in ("reason", "rationale", "comment"):
            if isinstance(verdict.get(key), str) and verdict.get(key).strip():
                overall_reason = verdict[key].strip()
                break
        overall_score = _to_score(verdict.get("score"))
    else:
        entries = verdict

    scores: Dict[int, float] = {}
    reasons: Dict[int, str] = {}
    # 兼容 0 基编号：若任何候选项编号为 0，则整体按 0 基解释，否则按 1 基
    raw_cand_nums: List[int] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for key in ("candidate", "candidate_index", "index", "id", "label", "number"):
            if entry.get(key) is not None:
                nval = _to_int(entry.get(key))
                if nval is not None:
                    raw_cand_nums.append(nval)
                    break
    zero_based = bool(raw_cand_nums) and 0 in raw_cand_nums

    for entry in entries:
        if isinstance(entry, dict):
            cand_num = None
            for key in ("candidate", "candidate_index", "index", "id", "label", "number"):
                if entry.get(key) is not None:
                    cand_num = _to_int(entry.get(key))
                    if cand_num is not None:
                        break
            if cand_num is None:
                continue
            idx = cand_num if zero_based else cand_num - 1
            if not (0 <= idx < n):
                continue
            sc = None
            for key in ("score", "rating", "points", "value"):
                if key in entry:
                    sc = _to_score(entry.get(key))
                    if sc is not None:
                        break
            if sc is not None:
                scores[idx] = sc
            for key in ("reason", "comment", "rationale", "feedback"):
                text = entry.get(key)
                if isinstance(text, str) and text.strip():
                    reasons[idx] = text.strip()
                    break
        elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
            idx = len(scores)
            if idx < n:
                scores[idx] = float(entry)
        elif isinstance(entry, str):
            m = re.match(r"\s*(?:候选)?\s*(\d+)\s*[:：\s]\s*([0-9]+(?:\.[0-9]+)?)", entry)
            if m:
                idx = int(m.group(1)) - 1
                if 0 <= idx < n:
                    scores[idx] = float(m.group(2))

    chosen_index: Optional[int] = None
    if best_raw is not None:
        if isinstance(best_raw, dict):
            for key in ("candidate", "index", "id", "label"):
                if best_raw.get(key) is not None:
                    best_raw = best_raw.get(key)
                    break
        b = _to_int(best_raw)
        if b is not None:
            if best_is_index:
                if 0 <= b < n:
                    chosen_index = b
                elif 1 <= b <= n:  # 容错：评委仍按 1 基给值
                    chosen_index = b - 1
            else:
                if 1 <= b <= n:
                    chosen_index = b - 1
                elif b == 0:  # 容错：评委按 0 基给值
                    chosen_index = 0
    if chosen_index is None and scores:
        best_score = max(scores.values())
        tied = sorted(i for i, v in scores.items() if v == best_score)
        if len(tied) == 1:
            chosen_index = tied[0]
        else:
            picker = rng.choice if rng is not None else random.choice
            chosen_index = picker(tied)
    if chosen_index is None:
        raise LLMError("评委输出缺少有效的候选编号或评分")

    if scores_out is not None:
        try:
            scores_out.update({int(k): float(v) for k, v in scores.items()})
        except Exception:  # noqa: BLE001
            pass
    score = scores.get(chosen_index)
    if score is None:
        score = overall_score
    reason = reasons.get(chosen_index) or overall_reason or "评委未给出理由"
    return chosen_index, score, reason


_CANDIDATE_DIRECTIONS: Dict[int, str] = {
    1: "换一种开头钩子与段落顺序：用更具体的数字/场景切入，不要重复候选 #1 的切入思路；",
    2: "换一个观察视角与数据切入点：可以更短、更口语，换一种叙事节奏，不要重复前两个候选的结构；",
}
_CANDIDATE_FALLBACK_DIRECTION = "换一个完全不同的角度与结构，不要重复前面候选的开头与叙事顺序；"


def _candidate_prompt(task_prompt: str, index: int) -> str:
    """第 2 个及以后的候选追加明确的差异化写作方向，提升候选多样性。"""
    if index == 0:
        return task_prompt
    direction = _CANDIDATE_DIRECTIONS.get(index, _CANDIDATE_FALLBACK_DIRECTION)
    return (
        f"{task_prompt}\n\n"
        f"（独立候选 #{index + 1}：请完整满足以上全部要求，同时{direction}"
        "目标始终是自然、有判断、抓人，且不编造数据。）"
    )


def _build_judge_prompt(
    task_prompt: str,
    rubric_prompt: str,
    candidates: Sequence[str],
    judge_context: Optional[str] = None,
) -> str:
    """构造盲评 prompt。

    评委需要看到完整 rubric 与关键上下文：``judge_context`` 非空时用它（精简后的
    post_meta / outline / snapshot / 规则 / 近期摘要）；未提供时使用**完整** task_prompt，
    不再截断 2000 字，避免评委看不到要打分的依据。
    """
    context_text = str(judge_context) if judge_context not in (None, "") else str(task_prompt or "")
    lines = [
        "请作为独立评委，严格按照评分标准对以下匿名候选进行盲评，选出质量最高的一个。",
        "",
        "【任务要求与关键上下文】",
        context_text,
        "",
        "【评分标准】",
        str(rubric_prompt or "综合准确性、可读性、完整性与任务契合度打分。"),
        "",
        "【候选列表】",
    ]
    for i, cand in enumerate(candidates):
        lines.append(f"--- 候选 {i + 1} 开始 ---")
        lines.append(str(cand))
        lines.append(f"--- 候选 {i + 1} 结束 ---")
    lines.extend([
        "",
        "【输出要求】",
        "只输出 JSON，不要 markdown 代码围栏或解释文字，格式示例：",
        '{"scores": [{"candidate": 1, "score": 8.5, "reason": "简短理由"}], '
        '"best": 1, "reason": "选择该候选的总体理由"}',
        "说明：candidate / best 均为候选编号（从 1 开始），score 为 0-10 的数字。",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# LLMClient
# ---------------------------------------------------------------------------

class LLMClient:
    """统一 LLM 客户端。"""

    def __init__(self, config: Optional[Config] = None) -> None:
        self.config = config if config is not None else load_config()
        self.backend = normalize_backend(getattr(self.config, "llm_backend", "claude_cli"))

    # -- 内部辅助 ---------------------------------------------------------

    def _secrets(self) -> List[str]:
        key = str(getattr(self.config, "llm_api_key", "") or "").strip()
        return [key] if key else []

    def _redact(self, text: Any) -> str:
        return redact_secrets(text, self._secrets())

    def _default_effort(self, effort: Optional[str]) -> str:
        return str(effort or getattr(self.config, "claude_effort", "") or DEFAULT_CLAUDE_EFFORT).strip()

    def _resolve_timeout(self, timeout: Optional[float]) -> float:
        if timeout is None:
            value = getattr(self.config, "llm_timeout_sec", 240)
        else:
            value = timeout
        try:
            timeout_s = float(value)
        except (TypeError, ValueError):
            timeout_s = 240.0
        return timeout_s if timeout_s > 0 else 240.0

    # -- 后端：claude_cli --------------------------------------------------

    def _call_claude(
        self,
        prompt: str,
        system: str,
        effort: str,
        timeout_s: float,
    ) -> Tuple[str, Dict[str, Any]]:
        cmd = build_claude_command(
            getattr(self.config, "claude_bin", DEFAULT_CLAUDE_BIN),
            effort=effort,
            system_prompt=system or "",
        )
        env = os.environ.copy()
        # 在临时空目录运行，隔离当前仓库上下文；不读写任何用户配置文件
        with tempfile.TemporaryDirectory(prefix="orbit-llm-") as tmpdir:
            try:
                proc = subprocess.run(
                    cmd,
                    input=prompt,
                    cwd=tmpdir,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_s,
                    env=env,
                )
            except subprocess.TimeoutExpired:
                raise LLMError(f"claude_cli 调用超时（{int(timeout_s)}s）")
            except OSError as e:
                raise LLMError(f"无法启动 claude_cli（{cmd[0]}）：{type(e).__name__}: {_clip_text(e, 200)}")
        return parse_claude_output(
            getattr(proc, "stdout", "") or "",
            getattr(proc, "stderr", "") or "",
            int(getattr(proc, "returncode", 0) or 0),
        )

    # -- 后端：openai_compat ----------------------------------------------

    def _call_openai(
        self,
        prompt: str,
        system: str,
        timeout_s: float,
    ) -> Tuple[str, Dict[str, Any]]:
        base_url = str(getattr(self.config, "llm_base_url", "") or "").strip()
        if not base_url:
            raise LLMError("openai_compat 需要配置 LLM_BASE_URL")
        url = base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url = url + "/chat/completions"

        messages: List[Dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload: Dict[str, Any] = {
            "model": str(getattr(self.config, "llm_model", "") or "").strip(),
            "messages": messages,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        api_key = str(getattr(self.config, "llm_api_key", "") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                detail = ""
            reason = detail or getattr(e, "reason", "") or ""
            raise LLMError(self._redact(f"openai_compat HTTP {e.code}：{_clip_text(reason, 500)}"))
        except urllib.error.URLError as e:
            raise LLMError(self._redact(f"openai_compat 网络错误：{_clip_text(getattr(e, 'reason', e), 300)}"))
        except Exception as e:  # noqa: BLE001
            raise LLMError(self._redact(f"openai_compat 请求失败：{type(e).__name__}: {_clip_text(e, 300)}"))

        try:
            obj = json.loads(body)
        except ValueError:
            raise LLMError(self._redact(f"openai_compat 返回非 JSON：{_clip_text(body, 300)}"))
        if not isinstance(obj, dict):
            raise LLMError(self._redact(f"openai_compat 返回格式异常：{_clip_text(body, 300)}"))
        if obj.get("error"):
            err = obj.get("error")
            if isinstance(err, Mapping):
                err = err.get("message") or err.get("code") or err
            raise LLMError(self._redact(f"openai_compat 返回错误：{_clip_text(err, 400)}"))

        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError("openai_compat 返回缺少 choices")
        first = choices[0]
        message = first.get("message") if isinstance(first, Mapping) else None
        content = message.get("content") if isinstance(message, Mapping) else None
        if isinstance(content, list):
            parts: List[str] = []
            for item in content:
                if isinstance(item, Mapping):
                    parts.append(str(item.get("text") or ""))
                else:
                    parts.append(str(item))
            content = "".join(parts)
        if content is None:
            raise LLMError("openai_compat 返回缺少 message.content")
        meta = {
            "id": obj.get("id"),
            "model": obj.get("model") or getattr(self.config, "llm_model", ""),
            "usage": obj.get("usage"),
        }
        return str(content), meta

    # -- 公开方法 ----------------------------------------------------------

    def generate_text(
        self,
        prompt: str,
        system: str = "",
        effort: Optional[str] = None,
        timeout: Optional[float] = None,
        retries: int = 2,
    ) -> LLMResult:
        """调用 LLM 生成文本，返回 LLMResult；失败抛出脱敏后的 LLMError。"""
        if self.backend not in ("claude_cli", "openai_compat"):
            raise LLMError(f"不支持的 LLM_BACKEND：{self.backend}（仅支持 claude_cli / openai_compat）")
        if self.backend == "openai_compat" and not str(getattr(self.config, "llm_base_url", "") or "").strip():
            raise LLMError("openai_compat 需要配置 LLM_BASE_URL")

        effort_used = self._default_effort(effort)
        timeout_s = self._resolve_timeout(timeout)
        try:
            attempts = max(0, int(retries)) + 1
        except (TypeError, ValueError):
            attempts = 3
        prompt_text = "" if prompt is None else str(prompt)
        system_text = "" if system is None else str(system)

        last_err: Optional[LLMError] = None
        for _attempt in range(attempts):
            started = time.monotonic()
            try:
                if self.backend == "claude_cli":
                    text, meta = self._call_claude(prompt_text, system_text, effort_used, timeout_s)
                else:
                    text, meta = self._call_openai(prompt_text, system_text, timeout_s)
                duration_ms = max(0, int((time.monotonic() - started) * 1000))
                return LLMResult(
                    text=text,
                    backend=self.backend,
                    effort=effort_used,
                    duration_ms=duration_ms,
                    raw_meta=meta if isinstance(meta, dict) else {"raw": meta},
                )
            except LLMError as e:
                last_err = LLMError(self._redact(str(e)))
            except Exception as e:  # noqa: BLE001
                last_err = LLMError(self._redact(f"{type(e).__name__}: {_clip_text(e, 400)}"))
        if last_err is not None:
            raise last_err
        raise LLMError("LLM 调用失败")

    def generate_json(
        self,
        prompt: str,
        system: str = "",
        effort: Optional[str] = None,
        timeout: Optional[float] = None,
        max_repairs: int = 2,
        retries: Optional[int] = None,
    ) -> Any:
        """生成并解析 JSON；解析失败自动把报错与原输出喂回模型 repair。

        repair 阶段与底层传输重试分离：首次调用沿用 ``retries``（默认 2），
        每次 repair 只做一次底层传输重试（``retries=1``），避免 3×3=9 次放大。
        """
        try:
            repairs = max(0, int(max_repairs))
        except (TypeError, ValueError):
            repairs = 2
        attempts = repairs + 1
        current_prompt = "" if prompt is None else str(prompt)
        last_error: Optional[Exception] = None
        last_text = ""
        initial_retries = retries

        for attempt in range(attempts):
            transport_retries = initial_retries if attempt == 0 else 1
            res = self.generate_text(
                current_prompt,
                system=system,
                effort=effort,
                timeout=timeout,
                retries=transport_retries if transport_retries is not None else 2,
            )
            last_text = res.text
            try:
                return extract_json(res.text)
            except (ValueError, TypeError) as e:
                last_error = e
                if attempt >= attempts - 1:
                    break
                current_prompt = _build_repair_prompt(prompt, res.text, str(e))
        raise LLMError(
            self._redact(
                f"JSON 解析失败（已 repair 重试 {repairs} 次）：{last_error}；"
                f"最后输出片段：{_clip_text(last_text, 300)}"
            )
        )

    def generate_candidates_and_pick(
        self,
        task_prompt: str,
        rubric_prompt: str,
        n: int = 3,
        system: str = "",
        effort: Optional[str] = None,
        judge_effort: str = "max",
        judge_context: Optional[str] = None,
        rng: Optional[random.Random] = None,
    ) -> Dict[str, Any]:
        """生成 n 个候选，再用独立盲评调用打分挑出最优。

        - 盲评失败（格式抖动/调用异常）时优雅降级：保留已生成的候选，默认选候选 1，
          并在返回值的 ``judge_fallback`` 中记录原因（同时给出 ``warnings``）。
        - 同分时用 ``rng`` 随机挑（避免固定位置偏差）。
        - 返回：{"chosen", "chosen_index", "score", "reason", "candidates",
          "judge_fallback", "judge_scores", "warnings"}
        """
        try:
            count = int(n)
        except (TypeError, ValueError):
            raise ValueError("候选数量 n 必须为正整数")
        if count < 1:
            raise ValueError("候选数量 n 必须为正整数")

        candidates: List[str] = []
        for i in range(count):
            res = self.generate_text(
                _candidate_prompt(task_prompt, i),
                system=system,
                effort=effort,
            )
            candidates.append((res.text or "").strip())

        if count == 1:
            return {
                "chosen": candidates[0],
                "chosen_index": 0,
                "score": None,
                "reason": "仅 1 个候选，未调用评委",
                "candidates": candidates,
                "judge_fallback": None,
                "judge_scores": [],
                "warnings": [],
            }

        judge_prompt = _build_judge_prompt(
            task_prompt, rubric_prompt, candidates, judge_context=judge_context,
        )
        judge_fallback: Optional[str] = None
        judge_scores: Dict[int, float] = {}
        warnings: List[str] = []
        try:
            verdict = self.generate_json(
                judge_prompt,
                system=DEFAULT_JUDGE_SYSTEM,
                effort=judge_effort,
                max_repairs=1,
                retries=1,
            )
            chosen_index, score, reason = _parse_judge_verdict(
                verdict, count, rng=rng, scores_out=judge_scores,
            )
        except Exception as e:  # noqa: BLE001 - 盲评失败降级，保留已生成候选
            chosen_index = 0
            score = None
            judge_fallback = f"{type(e).__name__}: {_clip_text(e, 200)}"
            reason = f"评委不可用，降级选择候选 1（{judge_fallback}）"
            warnings.append(f"盲评失败已降级：{judge_fallback}")
        indexed_scores = [
            {"candidate": int(i) + 1, "score": float(judge_scores[int(i)])}
            for i in sorted(judge_scores)
        ]
        return {
            "chosen": candidates[chosen_index],
            "chosen_index": chosen_index,
            "score": score,
            "reason": reason,
            "candidates": candidates,
            "judge_fallback": judge_fallback,
            "judge_scores": indexed_scores,
            "warnings": warnings,
        }
