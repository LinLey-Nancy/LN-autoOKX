# -*- coding: utf-8 -*-
"""阶段 3 自动化测试：LLM 封装、Telegram 通知与双向 Bot（全离线，mock subprocess / urllib）。"""

import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from automation import db as dbmod
from automation import notify_tg
from automation import tg_bot
from automation.config import get_tz, load_config, now_iso
from automation.llm import (
    DEFAULT_JUDGE_SYSTEM,
    LLMClient,
    LLMError,
    LLMResult,
    build_claude_command,
    extract_json,
    parse_claude_output,
    redact_secrets,
)
from automation.notify_tg import (
    TelegramClient,
    TelegramError,
    flush_alerts,
    format_alert_message,
    normalize_proxy,
    split_message,
)


def make_config(tmp: Path, env=None):
    merged = {"OKX_TZ": "Asia/Shanghai", "OKX_PROXY": "direct"}
    if env:
        merged.update(env)
    return load_config(root_dir=tmp, env=merged, use_dotenv=False)


def make_proc(stdout="", stderr="", returncode=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


class TestConfigStage3(unittest.TestCase):
    def test_new_fields_defaults_and_env_mapping(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = load_config(root_dir=Path(td), env={}, use_dotenv=False)
            self.assertEqual(cfg.claude_effort, "max")
            self.assertEqual(cfg.llm_base_url, "")
            self.assertEqual(cfg.llm_api_key, "")
            self.assertEqual(cfg.llm_model, "")
            self.assertEqual(cfg.llm_timeout_sec, 240)
            self.assertEqual(cfg.tg_bot_enabled, "0")
            self.assertEqual(cfg.tg_poll_timeout_sec, 25)

            cfg2 = make_config(
                Path(td),
                {
                    "CLAUDE_EFFORT": "high",
                    "LLM_BASE_URL": "https://api.example.com/v1",
                    "LLM_API_KEY": "sk-secret-config-key",
                    "LLM_MODEL": "test-model",
                    "LLM_TIMEOUT_SEC": "300",
                    "TG_BOT_ENABLED": "1",
                    "TG_POLL_TIMEOUT_SEC": "40",
                    "TG_PROXY": "none",
                    "TG_BOT_TOKEN": "123:secret-token",
                    "TG_CHAT_ID": "999",
                },
            )
            self.assertEqual(cfg2.claude_effort, "high")
            self.assertEqual(cfg2.llm_base_url, "https://api.example.com/v1")
            self.assertEqual(cfg2.llm_api_key, "sk-secret-config-key")
            self.assertEqual(cfg2.llm_model, "test-model")
            self.assertEqual(cfg2.llm_timeout_sec, 300)
            self.assertEqual(cfg2.tg_bot_enabled, "1")
            self.assertEqual(cfg2.tg_poll_timeout_sec, 40)
            self.assertEqual(cfg2.tg_proxy, "none")
            # 密钥字段不应出现在 repr 中（避免意外打印泄露）
            self.assertNotIn("sk-secret-config-key", repr(cfg2))
            self.assertNotIn("123:secret-token", repr(cfg2))


class TestLLMClaudeCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = make_config(
            self.root,
            {
                "LLM_BACKEND": "claude_cli",
                "CLAUDE_BIN": "claude",
                "CLAUDE_EFFORT": "max",
                "CLAUDE_EFORT_UNUSED": "x",
                "LLM_API_KEY": "sk-should-not-leak-123456",
            },
        )

    def test_build_claude_command_variants(self):
        with patch("automation.llm.shutil.which", return_value="/usr/local/bin/claude"):
            cmd = build_claude_command("claude", effort="max", system_prompt="你是助手")
        self.assertEqual(cmd[0], "/usr/local/bin/claude")
        self.assertEqual(cmd[1], "-p")
        self.assertIn("--output-format", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")
        self.assertIn("--tools", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertIn("--effort", cmd)
        self.assertEqual(cmd[cmd.index("--effort") + 1], "max")
        self.assertIn("--system-prompt", cmd)
        self.assertEqual(cmd[cmd.index("--system-prompt") + 1], "你是助手")

        ps1_path = r"C:\Users\demo\AppData\Roaming\npm\claude.ps1"
        with patch("automation.llm.shutil.which", return_value=ps1_path):
            ps_cmd = build_claude_command("claude")
        self.assertEqual(
            ps_cmd[:6],
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1_path],
        )
        self.assertIn("-p", ps_cmd)
        self.assertEqual(ps_cmd[ps_cmd.index("--effort") + 1], "max")
        self.assertNotIn("--system-prompt", ps_cmd)

        cmd_path = r"C:\Users\demo\AppData\Roaming\npm\claude.cmd"
        with patch("automation.llm.shutil.which", return_value=cmd_path):
            cmd_cmd = build_claude_command("claude", effort="high")
        self.assertEqual(cmd_cmd[0], cmd_path)
        self.assertEqual(cmd_cmd[1], "-p")
        self.assertEqual(cmd_cmd[cmd_cmd.index("--effort") + 1], "high")

        bat_path = r"C:\npm\claude.bat"
        with patch("automation.llm.shutil.which", return_value=bat_path):
            bat_cmd = build_claude_command("claude")
        self.assertEqual(bat_cmd[0], bat_path)
        self.assertNotEqual(bat_cmd[0], "powershell")

    def test_generate_text_feeds_prompt_via_stdin_and_parses_result(self):
        long_prompt = "请认真分析下面的中文行情并给出结论。" * 200  # 超长 prompt 不能进命令行
        stdout = json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "你好世界",
            "duration_ms": 1234,
            "session_id": "sess-1",
        }, ensure_ascii=False)
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            captured["cwd_exists"] = Path(kwargs["cwd"]).is_dir()
            return make_proc(stdout=stdout, returncode=0)

        client = LLMClient(self.cfg)
        with patch("automation.llm.shutil.which", return_value="/opt/claude"), \
                patch("automation.llm.subprocess.run", side_effect=fake_run) as mock_run:
            res = client.generate_text(long_prompt, system="你是助手")

        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(res.text, "你好世界")
        self.assertEqual(res.backend, "claude_cli")
        self.assertEqual(res.effort, "max")
        self.assertGreaterEqual(res.duration_ms, 0)
        self.assertEqual(res.raw_meta.get("duration_ms"), 1234)
        self.assertEqual(res.raw_meta.get("session_id"), "sess-1")

        cmd = captured["cmd"]
        kwargs = captured["kwargs"]
        self.assertEqual(cmd[0], "/opt/claude")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "max")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertEqual(cmd[cmd.index("--system-prompt") + 1], "你是助手")
        # prompt 只通过 stdin 传入，不出现在命令行参数中
        self.assertEqual(kwargs["input"], long_prompt)
        self.assertNotIn(long_prompt, cmd)
        self.assertTrue(all(long_prompt != part for part in cmd))
        # 在临时空目录运行，隔离仓库上下文
        self.assertTrue(captured["cwd_exists"])
        self.assertNotEqual(Path(kwargs["cwd"]).resolve(), self.root.resolve())
        # 不泄露 API Key
        self.assertNotIn("sk-should-not-leak-123456", " ".join(cmd))

    def test_plain_text_fallback_and_error_wrapping(self):
        client = LLMClient(self.cfg)
        with patch("automation.llm.shutil.which", return_value="/opt/claude"), \
                patch("automation.llm.subprocess.run", return_value=make_proc(stdout="纯文本回复")):
            res = client.generate_text("hi")
        self.assertEqual(res.text, "纯文本回复")

        with patch("automation.llm.shutil.which", return_value="/opt/claude"), \
                patch(
                    "automation.llm.subprocess.run",
                    return_value=make_proc(stdout="", stderr="boom sk-should-not-leak-123456", returncode=2),
                ):
            with self.assertRaises(LLMError) as ctx:
                client.generate_text("hi", retries=0)
        self.assertIn("退出码 2", str(ctx.exception))
        self.assertNotIn("sk-should-not-leak-123456", str(ctx.exception))

        err_json = json.dumps({"is_error": True, "result": "额度或鉴权错误"})
        with patch("automation.llm.shutil.which", return_value="/opt/claude"), \
                patch("automation.llm.subprocess.run", return_value=make_proc(stdout=err_json, returncode=1)):
            with self.assertRaises(LLMError) as ctx2:
                client.generate_text("hi", retries=0)
        self.assertIn("额度或鉴权错误", str(ctx2.exception))

        with patch("automation.llm.shutil.which", return_value="/opt/claude"), \
                patch(
                    "automation.llm.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(cmd="claude", timeout=1),
                ):
            with self.assertRaises(LLMError) as ctx3:
                client.generate_text("hi", retries=0)
        self.assertIn("超时", str(ctx3.exception))

        text, meta = parse_claude_output("直接输出", "", 0)
        self.assertEqual(text, "直接输出")
        self.assertEqual(meta.get("fallback"), "plain_text")


class TestLLMOpenAICompat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.secret = "sk-super-secret-key-987654"
        self.cfg = make_config(
            self.root,
            {
                "LLM_BACKEND": "openai_compat",
                "LLM_BASE_URL": "https://api.example.com/v1/",
                "LLM_API_KEY": self.secret,
                "LLM_MODEL": "test-model",
            },
        )

    def test_openai_compat_request_and_parse(self):
        response_obj = {
            "id": "cmpl-1",
            "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "来自兼容接口"}}],
            "usage": {"total_tokens": 12},
        }
        cm = MagicMock()
        cm.__enter__.return_value = cm
        cm.read.return_value = json.dumps(response_obj, ensure_ascii=False).encode("utf-8")

        client = LLMClient(self.cfg)
        with patch("automation.llm.urllib.request.urlopen", return_value=cm) as mock_open:
            res = client.generate_text("你好", system="系统提示")

        self.assertEqual(res.text, "来自兼容接口")
        self.assertEqual(res.backend, "openai_compat")
        self.assertEqual(res.raw_meta.get("model"), "test-model")
        self.assertEqual(mock_open.call_count, 1)
        req = mock_open.call_args[0][0]
        self.assertEqual(req.full_url, "https://api.example.com/v1/chat/completions")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer " + self.secret)
        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["messages"][0], {"role": "system", "content": "系统提示"})
        self.assertEqual(payload["messages"][1], {"role": "user", "content": "你好"})

    def test_openai_compat_errors_are_redacted(self):
        client = LLMClient(self.cfg)
        body = io.BytesIO(json.dumps({"error": "invalid key " + self.secret}).encode("utf-8"))
        http_err = urllib.error.HTTPError(
            "https://api.example.com/v1/chat/completions", 401, "Unauthorized", {}, body
        )
        with patch("automation.llm.urllib.request.urlopen", side_effect=http_err):
            with self.assertRaises(LLMError) as ctx:
                client.generate_text("hi", retries=0)
        msg = str(ctx.exception)
        self.assertIn("401", msg)
        self.assertNotIn(self.secret, msg)

        with patch(
            "automation.llm.urllib.request.urlopen",
            side_effect=urllib.error.URLError("connect failed for " + self.secret),
        ):
            with self.assertRaises(LLMError) as ctx2:
                client.generate_text("hi", retries=0)
        self.assertNotIn(self.secret, str(ctx2.exception))

        # 直接调用 redact_secrets 也覆盖常见形态
        masked = redact_secrets("Authorization: Bearer abc.def-123 sk-abcdef123456", [])
        self.assertNotIn("abc.def-123", masked)
        self.assertNotIn("sk-abcdef123456", masked)

    def test_openai_compat_retries_then_succeeds(self):
        cm = MagicMock()
        cm.__enter__.return_value = cm
        cm.read.return_value = json.dumps(
            {"choices": [{"message": {"content": "重试成功"}}]}
        ).encode("utf-8")
        client = LLMClient(self.cfg)
        side_effect = [urllib.error.URLError("temporary"), cm]
        with patch("automation.llm.urllib.request.urlopen", side_effect=side_effect) as mock_open:
            res = client.generate_text("hi", retries=2)
        self.assertEqual(res.text, "重试成功")
        self.assertEqual(mock_open.call_count, 2)


class TestLLMJsonAndJudge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = make_config(
            self.root,
            {"LLM_BACKEND": "claude_cli", "CLAUDE_EFFORT": "max"},
        )

    def test_extract_json_tolerant(self):
        self.assertEqual(extract_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(extract_json('这是解释文字 {"b": [1, 2]} 后面还有话'), {"b": [1, 2]})
        self.assertEqual(extract_json("```\n[1, 2, 3]\n```"), [1, 2, 3])
        self.assertEqual(
            extract_json('前置 {"text": "包含 { 花括号 } 的字符串"} 后置'),
            {"text": "包含 { 花括号 } 的字符串"},
        )
        with self.assertRaises(ValueError):
            extract_json("完全不是 JSON")
        with self.assertRaises(ValueError):
            extract_json('"仅是一个字符串"')

    def test_generate_json_repair_retry(self):
        client = LLMClient(self.cfg)
        bad = LLMResult(text="这不是合法 JSON，抱歉", backend="claude_cli", effort="max", duration_ms=1)
        good = LLMResult(text='```json\n{"ok": true}\n```', backend="claude_cli", effort="max", duration_ms=1)
        with patch.object(client, "generate_text", side_effect=[bad, good]) as mocked:
            result = client.generate_json("请输出 JSON", max_repairs=2)

        self.assertEqual(result, {"ok": True})
        self.assertEqual(mocked.call_count, 2)
        first_prompt = mocked.call_args_list[0][0][0]
        second_prompt = mocked.call_args_list[1][0][0]
        self.assertEqual(first_prompt, "请输出 JSON")
        self.assertIn("这不是合法 JSON，抱歉", second_prompt)
        self.assertIn("JSON", second_prompt)

        with patch.object(client, "generate_text", side_effect=[bad, bad, bad]) as mocked2:
            with self.assertRaises(LLMError):
                client.generate_json("请输出 JSON", max_repairs=2)
        self.assertEqual(mocked2.call_count, 3)

    def test_generate_candidates_and_pick_blind_judge(self):
        client = LLMClient(self.cfg)
        calls = []

        def fake_generate_text(prompt, system="", effort=None, timeout=None, retries=2):
            calls.append({"prompt": prompt, "system": system, "effort": effort})
            if "评审员" in system:
                verdict = {
                    "scores": [
                        {"candidate": 1, "score": 7.0, "reason": "一般"},
                        {"candidate": 2, "score": 9.5, "reason": "最好"},
                        {"candidate": 3, "score": 8.0, "reason": "不错"},
                    ],
                    "best": 2,
                    "reason": "候选 2 更完整",
                }
                return LLMResult(
                    text=json.dumps(verdict, ensure_ascii=False),
                    backend="claude_cli",
                    effort=effort or "max",
                    duration_ms=1,
                )
            idx = sum(1 for c in calls if "评审员" not in c["system"])
            return LLMResult(
                text=f"候选内容{idx}",
                backend="claude_cli",
                effort=effort or "max",
                duration_ms=1,
            )

        with patch.object(client, "generate_text", side_effect=fake_generate_text):
            out = client.generate_candidates_and_pick(
                "写一篇帖子",
                "准确性 40%，可读性 60%",
                n=3,
                system="你是作者",
                effort="max",
                judge_effort="max",
            )

        self.assertEqual(out["chosen"], "候选内容2")
        self.assertEqual(out["chosen_index"], 1)
        self.assertEqual(out["score"], 9.5)
        self.assertEqual(out["reason"], "最好")
        self.assertEqual(out["candidates"], ["候选内容1", "候选内容2", "候选内容3"])

        self.assertEqual(len(calls), 4)
        self.assertTrue(all(c["system"] == "你是作者" for c in calls[:3]))
        self.assertIn("独立候选 #", calls[1]["prompt"])
        self.assertIn("独立候选 #", calls[2]["prompt"])
        self.assertNotIn("独立候选 #", calls[0]["prompt"])
        self.assertTrue(all(c["effort"] == "max" for c in calls))

        judge_call = calls[3]
        self.assertEqual(judge_call["system"], DEFAULT_JUDGE_SYSTEM)
        self.assertEqual(judge_call["effort"], "max")
        self.assertIn("准确性 40%，可读性 60%", judge_call["prompt"])
        self.assertIn("候选内容1", judge_call["prompt"])
        self.assertIn("候选内容2", judge_call["prompt"])
        self.assertIn("候选内容3", judge_call["prompt"])
        self.assertIn("候选 1", judge_call["prompt"])
        self.assertNotIn("独立候选 #", judge_call["prompt"])

    def test_judge_verdict_index_fallback(self):
        client = LLMClient(self.cfg)
        calls = []

        def fake_generate_text(prompt, system="", effort=None, timeout=None, retries=2):
            calls.append(prompt)
            if "评审员" in system:
                # 不给 best，只给 scores，应按最高分选择（候选 3 => 0 基 2）
                verdict = {
                    "scores": [
                        {"candidate": 1, "score": 6},
                        {"candidate": 2, "score": 7},
                        {"candidate": 3, "score": 9},
                    ]
                }
                return LLMResult(text=json.dumps(verdict), backend="claude_cli", effort="max", duration_ms=1)
            return LLMResult(text=f"cand-{len(calls)}", backend="claude_cli", effort="max", duration_ms=1)

        with patch.object(client, "generate_text", side_effect=fake_generate_text):
            out = client.generate_candidates_and_pick("任务", "标准", n=3)
        self.assertEqual(out["chosen_index"], 2)
        self.assertEqual(out["chosen"], "cand-3")
        self.assertEqual(out["score"], 9.0)


class FakeTelegramClient:
    """flush_alerts 测试用假客户端。"""

    def __init__(self, fail_keyword=None, configured=True):
        self.fail_keyword = fail_keyword
        self.configured = configured
        self.sent_messages = []

    def is_configured(self):
        return self.configured

    def send_message(self, text, chat_id=None, **kwargs):
        if self.fail_keyword and self.fail_keyword in text:
            raise TelegramError("模拟发送失败")
        self.sent_messages.append(text)
        return {"message_id": len(self.sent_messages)}


class TestNotifyTelegram(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_split_message_by_paragraph_and_send_chunks(self):
        paragraphs = [f"第{i}段：" + ("内容" * 500) for i in range(1, 5)]
        text = "\n\n".join(paragraphs)
        self.assertGreater(len(text), 4000)
        chunks = split_message(text, 4000)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(all(len(c) <= 4000 for c in chunks))
        self.assertEqual("".join(chunks), text)

        client = TelegramClient("123:ABC", "999", proxy="direct")
        with patch.object(client, "_call", side_effect=lambda method, payload=None, timeout=None: {"message_id": 7}) as mock_call:
            res = client.send_message(text, reply_markup={"inline_keyboard": []})

        self.assertEqual(mock_call.call_count, len(chunks))
        payloads = [c.args[1] for c in mock_call.call_args_list]
        self.assertTrue(all(p["chat_id"] == "999" for p in payloads))
        self.assertTrue(all(len(p["text"]) <= 4000 for p in payloads))
        self.assertEqual("".join(p["text"] for p in payloads), text)
        self.assertIn("reply_markup", payloads[0])
        self.assertTrue(all("reply_markup" not in p for p in payloads[1:]))
        self.assertIsInstance(res, dict)

    def test_token_never_appears_in_errors(self):
        token = "123456789:AAE_secret-token-XYZ"
        client = TelegramClient(token, "999", proxy="direct")

        opener = MagicMock()
        body = io.BytesIO(json.dumps({"ok": False, "description": "bad token " + token}).encode("utf-8"))
        opener.open.side_effect = urllib.error.HTTPError(
            "https://api.telegram.org/bot" + token + "/sendMessage",
            401,
            "Unauthorized",
            {},
            body,
        )
        with patch.object(client, "_build_opener", return_value=opener):
            with self.assertRaises(TelegramError) as ctx:
                client.send_message("hi", retries=0)
        msg = str(ctx.exception)
        self.assertIn("401", msg)
        self.assertNotIn(token, msg)
        self.assertNotIn("AAE_secret-token-XYZ", msg)

        opener2 = MagicMock()
        opener2.open.side_effect = urllib.error.URLError(
            "cannot reach https://api.telegram.org/bot" + token + "/sendMessage"
        )
        with patch.object(client, "_build_opener", return_value=opener2):
            with self.assertRaises(TelegramError) as ctx2:
                client.get_updates(offset=1, timeout=1)
        self.assertNotIn(token, str(ctx2.exception))

        opener3 = MagicMock()
        opener3.open.return_value.__enter__.return_value.read.return_value = b'{"ok":false,"description":"bad"}'
        with patch.object(client, "_build_opener", return_value=opener3):
            with self.assertRaises(TelegramError) as ctx3:
                client.send_message("hi", retries=0)
        self.assertNotIn(token, str(ctx3.exception))

    def test_proxy_and_direct_branch(self):
        self.assertIsNone(normalize_proxy("direct"))
        self.assertIsNone(normalize_proxy("none"))
        self.assertIsNone(normalize_proxy("off"))
        self.assertIsNone(normalize_proxy(""))
        self.assertIsNone(normalize_proxy(None))
        self.assertEqual(normalize_proxy("http://127.0.0.1:7897"), "http://127.0.0.1:7897")

        with patch("automation.notify_tg.urllib.request.build_opener") as mock_build:
            direct = TelegramClient("t", "c", proxy="direct")
            direct._build_opener()
            handler = mock_build.call_args[0][0]
            self.assertEqual(handler.proxies, {})

            proxied = TelegramClient("t", "c", proxy="http://127.0.0.1:7897")
            proxied._build_opener()
            handler2 = mock_build.call_args[0][0]
            self.assertEqual(
                handler2.proxies,
                {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"},
            )

        socks = TelegramClient("t", "c", proxy="socks5://127.0.0.1:1080")
        with self.assertRaises(TelegramError):
            socks._build_opener()

        cfg_direct = make_config(self.root, {"TG_PROXY": "direct", "TG_BOT_TOKEN": "t", "TG_CHAT_ID": "c"})
        self.assertIsNone(TelegramClient.from_config(cfg_direct).proxy)

        cfg_fallback = make_config(self.root, {"OKX_PROXY": "http://127.0.0.1:8888"})
        self.assertEqual(TelegramClient.from_config(cfg_fallback).proxy, "http://127.0.0.1:8888")

    def test_send_message_requires_configuration(self):
        client = TelegramClient()
        self.assertFalse(client.is_configured())
        with self.assertRaises(TelegramError):
            client.send_message("hi")
        with self.assertRaises(TelegramError):
            client.get_me()
        with self.assertRaises(TelegramError):
            client.get_updates()

    def test_flush_alerts_batch_success_and_failure(self):
        cfg = make_config(self.root, {"TG_BOT_TOKEN": "123:TOKEN", "TG_CHAT_ID": "999"})
        cfg.ensure_dirs()
        conn = dbmod.init_db(cfg.db_path)
        self.addCleanup(conn.close)
        for i in range(1, 8):
            dbmod.enqueue_alert(
                conn,
                f"k{i}",
                level="error" if i == 3 else "warn",
                title=f"告警{i}",
                body=f"详情{i}",
                channel="telegram",
                cooldown_sec=0,
            )

        fake = FakeTelegramClient(fail_keyword="告警3")
        res = flush_alerts(conn, cfg, max_batch=5, client=fake)
        self.assertEqual(res["status"], "warn")
        self.assertEqual(res["processed"], 5)
        self.assertEqual(res["sent"], 4)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["ids"], [1, 2, 3, 4, 5])
        self.assertEqual(len(fake.sent_messages), 4)
        self.assertTrue(fake.sent_messages[0].startswith("【告警】"))
        self.assertIn("告警1", fake.sent_messages[0])
        self.assertIn("详情1", fake.sent_messages[0])

        rows = conn.execute("SELECT id, sent_status, sent_at FROM alerts ORDER BY id").fetchall()
        statuses = {int(r["id"]): (r["sent_status"], r["sent_at"]) for r in rows}
        for aid in (1, 2, 4, 5):
            self.assertEqual(statuses[aid][0], "sent")
            self.assertIsNotNone(statuses[aid][1])
        self.assertEqual(statuses[3][0], "failed")
        self.assertIsNone(statuses[3][1])
        for aid in (6, 7):
            self.assertEqual(statuses[aid][0], "pending")

        health = conn.execute(
            "SELECT status, detail FROM system_health WHERE check_name = 'telegram_bot' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(health["status"], "warn")
        self.assertIn("处理 5", health["detail"])

        fake2 = FakeTelegramClient()
        res2 = flush_alerts(conn, cfg, max_batch=5, client=fake2)
        self.assertEqual(res2["status"], "ok")
        self.assertEqual(res2["ids"], [6, 7])
        self.assertEqual(res2["sent"], 2)
        self.assertEqual(res2["failed"], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM alerts WHERE sent_status='pending'").fetchone()[0], 0)
        health2 = conn.execute(
            "SELECT status FROM system_health WHERE check_name = 'telegram_bot' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(health2["status"], "ok")

        # 未配置时安全跳过且不写 telegram_bot 健康记录
        cfg_no = make_config(self.root, {})
        cfg_no.ensure_dirs()
        conn2 = dbmod.init_db(self.root / "other.db")
        self.addCleanup(conn2.close)
        dbmod.enqueue_alert(conn2, "pending-only", title="待发", cooldown_sec=0)
        skipped = flush_alerts(conn2, cfg_no, max_batch=5)
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual(skipped["reason"], "telegram_not_configured")
        self.assertEqual(skipped["processed"], 0)
        self.assertEqual(
            conn2.execute("SELECT COUNT(*) FROM alerts WHERE sent_status='pending'").fetchone()[0], 1
        )
        self.assertEqual(
            conn2.execute(
                "SELECT COUNT(*) FROM system_health WHERE check_name='telegram_bot'"
            ).fetchone()[0],
            0,
        )

    def test_format_alert_message(self):
        msg = format_alert_message({
            "id": 5,
            "level": "error",
            "title": "帖子审核被拒",
            "body": "reviewState=3",
            "created_at": "2026-12-24T15:00:00+08:00",
        })
        self.assertIn("【告警】[error] 帖子审核被拒", msg)
        self.assertIn("reviewState=3", msg)
        self.assertIn("#5", msg)


class FakeTelegramBotClient:
    """tg_bot 测试用假客户端：模拟 getUpdates 的 offset 语义。"""

    def __init__(self, updates=None):
        self.updates = list(updates or [])
        self.sent = []
        self.update_calls = []
        self.configured = True

    def is_configured(self):
        return self.configured

    def get_updates(self, offset=None, timeout=25):
        self.update_calls.append({"offset": offset, "timeout": timeout})
        if offset is None:
            return list(self.updates)
        return [u for u in self.updates if int(u.get("update_id", 0)) >= int(offset)]

    def send_message(self, text, chat_id=None, **kwargs):
        self.sent.append({"text": text, "chat_id": chat_id, **kwargs})
        return {"message_id": len(self.sent)}


def make_update(update_id, chat_id, text):
    return {
        "update_id": update_id,
        "message": {
            "chat": {"id": chat_id},
            "from": {"id": chat_id},
            "text": text,
        },
    }


class FakeLLM:
    def __init__(self):
        self.calls = []

    def generate_text(self, prompt, system="", **kwargs):
        self.calls.append({"prompt": prompt, "system": system})
        return LLMResult(
            text="当前未暂停，今日有 1 篇待发。",
            backend="claude_cli",
            effort="max",
            duration_ms=5,
        )


class TestTgBot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = make_config(
            self.root,
            {
                "TG_BOT_TOKEN": "123:TOKEN",
                "TG_CHAT_ID": "999",
                "TG_POLL_TIMEOUT_SEC": "3",
            },
        )
        self.cfg.ensure_dirs()
        self.conn = dbmod.init_db(self.cfg.db_path)
        self.addCleanup(self.conn.close)
        self.today = datetime.now(get_tz(self.cfg.tz)).strftime("%Y-%m-%d")

    def _insert_post(self, status, summary, *, post_date=None, target_at=None,
                     actual_at=None, content_id=None):
        now = now_iso(self.cfg.tz)
        cur = self.conn.execute(
            "INSERT INTO posts(post_date, status, target_at, actual_at, summary, content_id, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (post_date, status, target_at, actual_at, summary, content_id, now, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def _insert_comment(self, comment_id, text, *, action="new", content_id="cid-1", author="网友A"):
        now = now_iso(self.cfg.tz)
        cur = self.conn.execute(
            "INSERT INTO comments(content_id, comment_id, author_name, text, action, "
            "classification, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'normal', ?, ?)",
            (content_id, comment_id, author, text, action, now, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def test_whitelist_update_id_persistence_and_no_replay(self):
        self._insert_post(
            "ready", "待发帖子 A",
            post_date=self.today,
            target_at=f"{self.today}T14:00:00+08:00",
        )
        fake = FakeTelegramBotClient([
            make_update(100, 111, "/pause"),
            make_update(101, 999, "/help"),
        ])
        with self.assertLogs("automation.tg_bot", level="WARNING") as logs:
            res = tg_bot.run_once(self.conn, self.cfg, client=fake)

        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["processed"], 2)
        self.assertEqual(res["handled"], 1)
        self.assertEqual(res["ignored"], 1)
        self.assertEqual(res["replies_sent"], 1)
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(fake.sent[0]["chat_id"], 999)
        self.assertIn("/status", fake.sent[0]["text"])
        self.assertTrue(any("111" in m for m in logs.output))

        # 陌生人 /pause 不应生效
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "0")
        self.assertEqual(dbmod.get_setting(self.conn, "tg_last_update_id"), "101")
        self.assertEqual(fake.update_calls[0]["offset"], None)
        self.assertEqual(fake.update_calls[0]["timeout"], 3)

        # 重启后不重放历史命令
        res2 = tg_bot.run_once(self.conn, self.cfg, client=fake)
        self.assertEqual(fake.update_calls[-1]["offset"], 102)
        self.assertEqual(res2["processed"], 0)
        self.assertEqual(len(fake.sent), 1)

    def test_status_today_and_health_commands(self):
        # 目标时间取“当前 + 1 小时”，保证任何时刻跑测试都还是待发（不会因已过计划时间被判未发出）
        future_target = (
            datetime.now(get_tz(self.cfg.tz)) + timedelta(hours=1)
        ).strftime("%Y-%m-%dT%H:%M:%S")
        ready_id = self._insert_post(
            "ready", "待发标题",
            post_date=self.today,
            target_at=future_target,
        )
        published_id = self._insert_post(
            "published", "已发标题",
            post_date=self.today,
            actual_at=f"{self.today}T10:30:00+08:00",
            content_id="cid-1",
        )
        self._insert_comment("c-abc", "写得不错，请教止损")
        dbmod.enqueue_alert(self.conn, "pending-key", title="待发告警", body="详情", cooldown_sec=0)
        dbmod.record_health(self.conn, "proxy_api", "warn", "代理响应慢")
        dbmod.record_health(self.conn, "orbit_login", "ok", "已登录")

        fake = FakeTelegramBotClient([
            make_update(1, 999, "/status"),
            make_update(2, 999, "/today"),
        ])
        tg_bot.run_once(self.conn, self.cfg, client=fake)
        self.assertEqual(len(fake.sent), 2)
        status_text = fake.sent[0]["text"]
        self.assertIn("暂停：否", status_text)
        self.assertIn("publish_mode=draft_only", status_text)
        self.assertIn("auto_reply_enabled=0", status_text)
        self.assertIn(f"今日（{self.today}）", status_text)
        self.assertIn("ready=1", status_text)
        self.assertIn("published=1", status_text)
        self.assertIn("代理 / 接口", status_text)
        self.assertIn("代理响应慢", status_text)
        self.assertNotIn("proxy_api", status_text)
        self.assertIn("待人工评论：1 条", status_text)
        self.assertIn("待发告警：1 条", status_text)

        today_text = fake.sent[1]["text"]
        self.assertIn("已排期（1）", today_text)
        self.assertIn(f"#{ready_id}", today_text)
        self.assertIn("待发标题", today_text)
        self.assertIn("已发布（1）", today_text)
        self.assertIn(f"#{published_id}", today_text)
        self.assertIn("已发标题", today_text)
        self.assertIn("contentId=cid-1", today_text)
        # 每条都带发帖时间与成功/失败结果
        self.assertIn("⏳ 待发", today_text)
        self.assertIn("发帖时间：待发（计划", today_text)
        self.assertIn("✅ 成功", today_text)
        self.assertIn("已发出（成功", today_text)

        health_runner = MagicMock(return_value={
            "status": "warn",
            "checks": [
                {"name": "proxy_api", "status": "ok", "detail": "正常"},
                {"name": "chrome_cdp", "status": "warn", "detail": "CDP 不可达"},
            ],
        })
        fake2 = FakeTelegramBotClient([
            make_update(10, 999, "/health"),
            make_update(11, 999, "健康"),
        ])
        tg_bot.run_once(self.conn, self.cfg, client=fake2, health_runner=health_runner)
        self.assertEqual(health_runner.call_count, 2)
        self.assertIn("健康检查结果：warn", fake2.sent[0]["text"])
        self.assertIn("自动化 Chrome：没在运行，连不上（CDP 不可达）", fake2.sent[0]["text"])
        self.assertIn("chrome:start", str(fake2.sent[0].get("reply_markup")))
        self.assertEqual(fake2.sent[1]["text"], fake2.sent[0]["text"])

    def test_toggle_commands(self):
        fake = FakeTelegramBotClient([
            make_update(1, 999, "/pause"),
            make_update(2, 999, "/resume"),
            make_update(3, 999, "暂停"),
            make_update(4, 999, "恢复"),
            make_update(5, 999, "/mode auto"),
            make_update(6, 999, "/mode draft"),
            make_update(7, 999, "/mode bad"),
            make_update(8, 999, "/autoreply on"),
            make_update(9, 999, "/autoreply off"),
            make_update(10, 999, "/autoreply maybe"),
        ])
        tg_bot.run_once(self.conn, self.cfg, client=fake)
        self.assertEqual(len(fake.sent), 10)
        replies = [s["text"] for s in fake.sent]
        self.assertIn("已暂停自动执行", replies[0])
        self.assertIn("已恢复自动执行", replies[1])
        self.assertIn("已暂停自动执行", replies[2])
        self.assertIn("已恢复自动执行", replies[3])
        self.assertIn("自动发帖", replies[4])
        self.assertIn("仅草稿", replies[5])
        self.assertIn("用法：/mode", replies[6])
        self.assertIn("自动回复已开启", replies[7])
        self.assertIn("自动回复已关闭", replies[8])
        self.assertIn("用法：/autoreply", replies[9])

        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "0")
        self.assertEqual(dbmod.get_setting(self.conn, "publish_mode"), "draft_only")
        self.assertEqual(dbmod.get_setting(self.conn, "auto_reply_enabled"), "0")

    def test_post_and_comment_actions(self):
        post_ready = self._insert_post("ready", "待处理帖子")
        post_planned = self._insert_post("planned", "计划帖子")
        post_skip = self._insert_post("ready", "将跳过")
        self._insert_comment("c-ignore", "垃圾广告")
        self._insert_comment("c-reply", "写得不错，请教下止损")

        fake = FakeTelegramBotClient([
            make_update(1, 999, f"/skip {post_skip}"),
            make_update(2, 999, f"/ready {post_planned}"),
            make_update(3, 999, "/skip 99999"),
            make_update(4, 999, "/comments"),
            make_update(5, 999, "/ignore c-ignore"),
            make_update(6, 999, "/reply c-reply 谢谢支持，止损放在前低下方。"),
        ])
        tg_bot.run_once(self.conn, self.cfg, client=fake)
        replies = [s["text"] for s in fake.sent]
        self.assertIn("已跳过帖子", replies[0])
        self.assertIn("skipped", replies[0])
        self.assertIn("已标记就绪", replies[1])
        self.assertIn("ready", replies[1])
        self.assertIn("未找到帖子 #99999", replies[2])
        self.assertIn("待人工处理的评论", replies[3])
        self.assertIn("c-ignore", replies[3])
        self.assertIn("c-reply", replies[3])
        self.assertIn("已忽略评论 c-ignore", replies[4])
        self.assertIn("已保存回复并加入发送队列", replies[5])
        self.assertIn("c-reply", replies[5])

        statuses = {
            int(r["id"]): r["status"]
            for r in self.conn.execute("SELECT id, status FROM posts").fetchall()
        }
        self.assertEqual(statuses[post_skip], "skipped")
        self.assertEqual(statuses[post_planned], "ready")
        self.assertEqual(statuses[post_ready], "ready")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM posts WHERE status='published'").fetchone()[0], 0
        )

        ignored = self.conn.execute(
            "SELECT action FROM comments WHERE comment_id='c-ignore'"
        ).fetchone()
        self.assertEqual(ignored["action"], "ignored")
        replied = self.conn.execute(
            "SELECT action, reply_text, reply_status, planned_reply_at FROM comments "
            "WHERE comment_id='c-reply'"
        ).fetchone()
        self.assertEqual(replied["action"], "pending_reply")
        self.assertEqual(replied["reply_text"], "谢谢支持，止损放在前低下方。")
        self.assertEqual(replied["reply_status"], "queued")
        self.assertIsNotNone(replied["planned_reply_at"])

    def test_free_text_llm_and_fallback(self):
        self._insert_post(
            "ready", "待发帖子",
            post_date=self.today,
            target_at=f"{self.today}T14:00:00+08:00",
        )
        llm = FakeLLM()
        fake = FakeTelegramBotClient([
            make_update(1, 999, "今天有什么安排？"),
            make_update(2, 1000, "陌生人提问"),
        ])
        with self.assertLogs("automation.tg_bot", level="WARNING"):
            tg_bot.run_once(self.conn, self.cfg, client=fake, llm=llm)
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(fake.sent[0]["text"], "当前未暂停，今日有 1 篇待发。")
        self.assertEqual(len(llm.calls), 1)
        prompt = llm.calls[0]["prompt"]
        self.assertIn("今天有什么安排？", prompt)
        self.assertIn("状态计数", prompt)
        self.assertIn("暂停：否", prompt)
        self.assertIn("只依据", llm.calls[0]["system"])

        # 未提供 llm 时回退提示可用命令
        fake2 = FakeTelegramBotClient([make_update(3, 999, "在吗")])
        tg_bot.run_once(self.conn, self.cfg, client=fake2, llm=None)
        self.assertIn("/help", fake2.sent[0]["text"])

        # 未知命令
        fake3 = FakeTelegramBotClient([make_update(4, 999, "/unknown")])
        tg_bot.run_once(self.conn, self.cfg, client=fake3)
        self.assertIn("未知命令", fake3.sent[0]["text"])

    def test_run_once_skipped_when_unconfigured(self):
        cfg_no = make_config(self.root, {"OKX_PROXY": "direct"})
        fake = FakeTelegramBotClient()
        fake.configured = False
        res = tg_bot.run_once(self.conn, cfg_no, client=fake)
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "telegram_not_configured")
        self.assertEqual(fake.update_calls, [])

    def test_run_forever_single_iteration(self):
        fake = FakeTelegramBotClient([])
        with patch.object(tg_bot.TelegramClient, "from_config", return_value=fake):
            rc = tg_bot.run_forever(self.cfg, llm=object(), max_iterations=1, sleep_sec=0.0)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.update_calls), 1)


if __name__ == "__main__":
    unittest.main()
