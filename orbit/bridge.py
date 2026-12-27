# -*- coding: utf-8 -*-
"""通过 browser-harness 在 Agent Chrome 的 OKX 页面上下文里调用写接口。

为什么必须走页面上下文（而不是纯 HTTP）：
  OKX 发帖接口除了登录 Cookie 之外，还要求站点 SDK 动态生成的一组安全头：
    * x-sec-token      —— 页面 JS ``generateSecToken({method,url})`` 生成（含浏览器指纹 + 时间）
    * Ok-Verify-Token / Ok-Timestamp / Ok-Verify-Sign —— ont SDK 的 needSign 签名（见 signing.py）
    * X-Client-Signature / X-Request-Timestamp / X-Client-Signature-Version
                       —— 登录后 ont SDK 用设备密钥对请求做的签名
    * Authorization    —— 登录 token（Cookie ``token``）
    * Devid / X-FpToken / X-Site-Info / X-Id-Group / Platform ...
  这些全部由页面里的 ``window.utils.ont`` SDK 自动完成；在已登录的页面上下文里直接调用它最稳。

前提：
  1. Agent Chrome 已启动（CDP 9333，browser-harness 默认 BU_CDP_URL=http://127.0.0.1:9333）。
  2. 已在 Agent Chrome 里登录 OKX（见 README 的“登录”一节）。

本模块通过 ``browser-harness`` 命令行（stdin 传入一段 Python 脚本）驱动页面 JS。
所有调用都带 ``customToLogin`` 拦截，未登录时只会报错而不会把页面跳到登录页。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import time
from typing import Any, Optional

ORBIT_URL = "https://www.okx.com/zh-hans/orbit"
BH_OWNER = os.environ.get("OKX_BH_OWNER", "okx")

# 需要 x-sec-token 的接口（来自 Orbit 前端 chunk 47993 的 jn 集合）
_SEC_TOKEN_PREFIX = "/priapi/v5/content"
SEC_TOKEN_PATHS = {
    f"{_SEC_TOKEN_PREFIX}/ugc/publish",
    f"{_SEC_TOKEN_PREFIX}/article/publish",
    f"{_SEC_TOKEN_PREFIX}/ugc/draft",
    f"{_SEC_TOKEN_PREFIX}/ugc/articleDraft",
    f"{_SEC_TOKEN_PREFIX}/user/comment",
    f"{_SEC_TOKEN_PREFIX}/follower/like",
    f"{_SEC_TOKEN_PREFIX}/user/follow-batch",
    f"{_SEC_TOKEN_PREFIX}/ugc/deleteDraft",
    f"{_SEC_TOKEN_PREFIX}/ugc/deleteScheduled",
}
# 需要 needSign（Ok-Verify-* 三个头）的接口（来自 Orbit 前端 chunk 47993 的 Qn 集合）
NEED_SIGN_PATHS = {
    f"{_SEC_TOKEN_PREFIX}/ugc/publish",
    f"{_SEC_TOKEN_PREFIX}/article/publish",
    f"{_SEC_TOKEN_PREFIX}/ugc/draft",
    f"{_SEC_TOKEN_PREFIX}/ugc/articleDraft",
}


class BridgeError(RuntimeError):
    """browser-harness / 页面上下文调用失败。"""


def needs_sec_token(path: str) -> bool:
    p = path.split("?", 1)[0]
    return p in SEC_TOKEN_PATHS or p.startswith(f"{_SEC_TOKEN_PREFIX}/ugc/deleteDraft/")


def needs_sign(path: str) -> bool:
    return path.split("?", 1)[0] in NEED_SIGN_PATHS


def _bh_exe() -> str:
    exe = shutil.which("browser-harness")
    if exe:
        return exe
    for cand in (
        os.path.expanduser("~/.local/bin/browser-harness.exe"),
        os.path.expanduser("~/.local/bin/browser-harness"),
    ):
        if os.path.exists(cand):
            return cand
    raise BridgeError("找不到 browser-harness 可执行文件（~/.local/bin/browser-harness.exe）")


def _run_harness(script: str, timeout: int = 180) -> str:
    """把一段 Python 脚本喂给 browser-harness 执行，返回 stdout。"""
    env = dict(os.environ)
    env["BH_OWNER"] = BH_OWNER
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        p = subprocess.run(
            [_bh_exe()],
            input=script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise BridgeError(f"browser-harness 超时（{timeout}s）") from None
    if p.returncode != 0:
        raise BridgeError(
            f"browser-harness 退出码 {p.returncode}: {(p.stderr or p.stdout or '')[-600:]}"
        )
    return p.stdout


# 星球页面是重图片的信息流：慢代理下几百张图会把到 www.okx.com 的连接占满，
# 页面里的接口请求排队超过 OKX 前端 SDK 自带的 10 秒超时（ERR_TIMEOUT）。
# 自动化只用页面里的 ont SDK 调接口，不需要图片/视频 → 用 CDP 拦截掉，页面秒开。
_BLOCKED_RESOURCE_URLS = (
    "*.jpg*", "*.jpeg*", "*.png*", "*.webp*", "*.gif*", "*.avif*", "*.mp4*",
)


def _blocked_urls_literal() -> str:
    return repr(list(_BLOCKED_RESOURCE_URLS))


def _block_resources_snippet(indent: str) -> str:
    """生成在 browser-harness 脚本里应用「拦截图片/视频资源」的 Python 代码片段。"""
    return (
        f"{indent}try:\n"
        f"{indent}    cdp('Network.enable')\n"
        f"{indent}    cdp('Network.setBlockedURLs', urls={_blocked_urls_literal()})\n"
        f"{indent}except Exception:\n"
        f"{indent}    pass\n"
    )


def page_eval(js_expr: str, *, ensure_orbit_page: bool = True, timeout: int = 180) -> Any:
    """在 Agent Chrome 当前 tab 的页面上下文求值（支持 Promise），返回值按 JSON 解析。

    js_expr 里应 ``return JSON.stringify(...)``，以便结果能无损传回。
    打开星球页前会先在标签上拦截图片/视频资源，避免慢代理下页面加载拖死接口请求。
    """
    b64 = base64.b64encode(js_expr.encode("utf-8")).decode("ascii")
    prelude = ""
    if ensure_orbit_page:
        prelude = (
            "info = page_info()\n"
            "if '/orbit' not in (info.get('url') or ''):\n"
            "    new_tab('about:blank')\n"
            + _block_resources_snippet("    ")
            + f"    goto_url({ORBIT_URL!r})\n"
            "    wait_for_load()\n"
            "    time.sleep(2.5)\n"
            "else:\n"
            + _block_resources_snippet("    ")
        )
    script = (
        "import time, json, base64\n"
        + prelude
        + f"_expr = base64.b64decode({b64!r}).decode('utf-8')\n"
        "_r = js(_expr)\n"
        "print('__ORBIT_JSON__' + json.dumps(_r, ensure_ascii=False))\n"
    )
    out = _run_harness(script, timeout=timeout)
    marker = "__ORBIT_JSON__"
    for line in reversed(out.splitlines()):
        if line.startswith(marker):
            val = json.loads(line[len(marker):])
            # js() 返回的通常是 JS 里 JSON.stringify 出来的字符串，这里再解一层
            if isinstance(val, str):
                try:
                    val = json.loads(val)
                except json.JSONDecodeError:
                    pass
            return val
    raise BridgeError("未从 browser-harness 输出中拿到结果：" + out[-500:])


# --------------------------------------------------------------------------
# 基础能力：登录态 / sec-token / ont 调用
# --------------------------------------------------------------------------

def login_state() -> bool:
    """当前页面是否已登录 OKX（window.utils.ont.isLogin()）。"""
    js = (
        "(async () => { try { const o = window.utils && window.utils.ont; "
        "if (!o) return JSON.stringify({ok:false, error:'ont 不可用'}); "
        "const v = await o.isLogin(); return JSON.stringify({ok:true, isLogin: !!v}); "
        "} catch (e) { return JSON.stringify({ok:false, error:String(e)}); } })()"
    )
    r = page_eval(js)
    if not r.get("ok"):
        raise BridgeError(f"查询登录态失败: {r.get('error')}")
    return bool(r.get("isLogin"))


_JS_SEC_TOKEN = r"""
(async () => {
  try {
    if (!window.__orbitSecChunkUrl) {
      const urls = performance.getEntriesByType('resource').map(e => e.name)
        .filter(u => /trade-pages\/assets\/.*\.js/.test(u));
      for (const u of urls) {
        let t = '';
        try { t = await (await fetch(u)).text(); } catch (e) { continue; }
        let m = t.match(/import\(\s*["']\.\/([A-Za-z0-9_.\-]+\.js)["']\s*\)[^;]{0,200}?generateSecToken/);
        if (!m) m = t.match(/generateSecToken[^;]{0,200}?import\(\s*["']\.\/([A-Za-z0-9_.\-]+\.js)["']\s*\)/);
        if (m) { window.__orbitSecChunkUrl = new URL('./' + m[1], u).href; break; }
      }
    }
    if (!window.__orbitSecChunkUrl) {
      return JSON.stringify({ok:false, error:'未找到 generateSecToken 所在 chunk（站点 JS 可能已更新）'});
    }
    const mod = await import(window.__orbitSecChunkUrl);
    const tok = await mod.generateSecToken({method: __METHOD__, url: __PATH__});
    return JSON.stringify({ok:true, token: tok, chunk: window.__orbitSecChunkUrl});
  } catch (e) {
    return JSON.stringify({ok:false, error: String((e && e.stack) || e)});
  }
})()
"""


def sec_token(method: str, path: str) -> str:
    """在页面上下文调用站点自带的 generateSecToken 生成 x-sec-token。"""
    js = _JS_SEC_TOKEN.replace("__METHOD__", json.dumps(method.upper())).replace(
        "__PATH__", json.dumps(path)
    )
    r = page_eval(js)
    if not r.get("ok"):
        raise BridgeError(f"生成 x-sec-token 失败: {r.get('error')}")
    return r["token"]


_JS_ONT_CALL = r"""
(async () => {
  try {
    const o = window.utils && window.utils.ont;
    if (!o) return JSON.stringify({ok:false, error:'window.utils.ont 不可用：页面可能未加载完成'});
    const cfg = {
      headers: __HEADERS__,
      customToLogin: () => Promise.reject({code: 'LOGIN_REQUIRED', msg: 'OKX 未登录（请在 Agent Chrome 里登录）'})
    };
    if (__NEED_SIGN__) cfg.needSign = true;
    const PATH = __PATH__;
    const PAYLOAD = __PAYLOAD__;
    let res;
    if (__METHOD__ === 'GET') res = await o.get(PATH, PAYLOAD, cfg);
    else if (__METHOD__ === 'POST') res = await o.post(PATH, PAYLOAD, cfg);
    else if (__METHOD__ === 'PUT') res = await o.put(PATH, PAYLOAD, cfg);
    else if (__METHOD__ === 'DELETE') res = await o.delete(PATH, PAYLOAD, cfg);
    else return JSON.stringify({ok:false, error:'unsupported method: ' + __METHOD__});
    return JSON.stringify({ok:true, res});
  } catch (e) {
    let d = e;
    if (e && e.data) d = e.data;
    if (d instanceof Error) d = {message: d.message};
    return JSON.stringify({ok:false, error: d});
  }
})()
"""


def unwrap_ont_result(res: Any) -> dict:
    """把 ont SDK 的返回统一成 {code, msg, data}。

    ont.post 成功时 resolve 的结构是 {data: <响应体 {code,data,msg}>, ...}
    （或偶尔直接就是响应体），这里两种都兼容。
    """
    if isinstance(res, dict):
        inner = res.get("data")
        if isinstance(inner, dict) and "code" in inner:
            return {"code": str(inner.get("code")), "msg": inner.get("msg") or "", "data": inner.get("data")}
        if "code" in res:
            return {"code": str(res.get("code")), "msg": res.get("msg") or "", "data": res.get("data")}
    return {"code": "UNKNOWN", "msg": "", "data": res}


def ont_call(
    method: str,
    path: str,
    payload: Optional[dict] = None,
    *,
    need_sign: Optional[bool] = None,
    extra_headers: Optional[dict] = None,
    auto_sec_token: bool = True,
) -> dict:
    """在页面上下文通过 window.utils.ont 调用 OKX 接口。

    返回 {"ok": True, "code": "0", "msg": "", "data": ...}（接口业务成功）
    或   {"ok": False, "code": "...", "msg": "...", "data": ...}（业务失败 / 未登录）。
    """
    method = method.upper()
    if need_sign is None:
        need_sign = needs_sign(path)
    headers = dict(extra_headers or {})
    if auto_sec_token and needs_sec_token(path) and "x-sec-token" not in headers:
        headers["x-sec-token"] = sec_token(method, path.split("?", 1)[0])

    js = (
        _JS_ONT_CALL
        .replace("__HEADERS__", json.dumps(headers))
        .replace("__NEED_SIGN__", "true" if need_sign else "false")
        .replace("__PATH__", json.dumps(path))
        .replace("__PAYLOAD__", json.dumps(payload if payload is not None else {}))
        .replace("__METHOD__", json.dumps(method))
    )
    # 只对幂等的 GET 做暂时性网络错误重试（ERR_TIMEOUT / 超时）：
    # 写接口（POST/PUT/DELETE）超时时服务端可能已执行，盲目重试会重复发帖/重复评论。
    attempts = 3 if method == "GET" else 1
    out: dict = {"ok": False, "code": "ERROR", "msg": "", "data": None}
    for attempt in range(attempts):
        r = page_eval(js)
        if not r.get("ok"):
            err = r.get("error")
            if isinstance(err, dict):
                out = {"ok": False, "code": str(err.get("code", "ERROR")), "msg": err.get("msg") or "", "data": err.get("data")}
            else:
                out = {"ok": False, "code": "ERROR", "msg": str(err), "data": None}
        else:
            out = unwrap_ont_result(r.get("res"))
            out["ok"] = out["code"] == "0"
        if out.get("ok") or attempt >= attempts - 1:
            break
        if not is_transient_ont_error(out):
            break
        time.sleep(1.0 + attempt)  # 1s、2s 退避
    return out


def is_transient_ont_error(result: Any) -> bool:
    """判断一次 ont 接口调用失败是否属于暂时性网络问题（超时等，可重试）。"""
    if not isinstance(result, dict):
        return False
    code = str(result.get("code") or "")
    msg = str(result.get("msg") or result.get("error") or "")
    if code.upper() == "ERR_TIMEOUT":
        return True
    low = msg.lower()
    return "timeout" in low or "timed out" in low or "超时" in msg


# --------------------------------------------------------------------------
# 账号 / 星球居民状态（只读）
# --------------------------------------------------------------------------

# OrbitGuard（chunk 52592 的 Fe()/Pe 类）判断发帖资格时读取的真实数据源：
#   1) 页面缓存的 profile（uid = profile.uuid、kycLevel、currentIsSub）—— 来自 vendor chunk 的账号 store；
#   2) GET /priapi/v5/content/public/user-info?uid=<uid> —— 其中的 orbitLevel（0=非居民 1=ORBITER 2=ORBITER_PLUS）、
#      nickName / isDefaultGeneratedNickname / bio / bioUnderEdit；
#   3) GET /priapi/v5/content/ugc/publishPermission —— agreeTnc / permission；
#   4) GET /priapi/v5/content/public/author/detail?authorId=<uid> —— 仅看 status 是否为 "banned"。
# 注意：GET /priapi/v5/content/modify-info 返回的 orbitLevel/authorId 不参与门禁判断（实测与 user-info 不一致，勿用）。
_JS_PROFILE = r"""
(async () => {
  try {
    const urls = [...new Set(performance.getEntriesByType('resource').map(e => e.name)
      .filter(u => /okx\.com.*\/vendor-[^/]+\.js(\?|$)/.test(u)))];
    for (const u of urls) {
      try {
        const m = await import(u);
        for (const k of Object.keys(m)) {
          const v = m[k];
          if (v && v.g && typeof v.g.get === 'function') {
            const p = v.g.get('profile');
            if (p && p.uuid) {
              return JSON.stringify({ok: true, uid: String(p.uuid),
                kycLevel: p.kycLevel ?? 0, currentIsSub: !!p.currentIsSub});
            }
          }
        }
      } catch (e) {}
    }
    return JSON.stringify({ok:false, error:'未找到页面 profile store（页面可能还没加载完）'});
  } catch (e) { return JSON.stringify({ok:false, error:String(e)}); }
})()
"""


def profile_state() -> dict:
    """读取页面缓存的账号 profile：{ok, uid, kycLevel, currentIsSub}。"""
    r = page_eval(_JS_PROFILE)
    if not r.get("ok"):
        raise BridgeError(f"读取账号 profile 失败: {r.get('error')}")
    return r


def orbit_account_state() -> dict:
    """按 OrbitGuard 的真实口径汇总发帖资格（全部只读 GET）。

    返回 dict，字段：
      ok, uid, kycLevel, isSubAccount, agreeTnc, permission, minTimeInterval,
      orbitLevel, authorId, nickName, isDefaultGeneratedNickname, bioLen, isBanned,
      canPost (bool), blockReason (None 或 reason 字符串)
    """
    prof = profile_state()
    uid = prof["uid"]
    out: dict = {
        "ok": True,
        "uid": uid,
        "kycLevel": prof.get("kycLevel", 0),
        "isSubAccount": bool(prof.get("currentIsSub")),
        "agreeTnc": None,
        "permission": None,
        "minTimeInterval": None,
        "orbitLevel": None,
        "authorId": "",
        "nickName": "",
        "isDefaultGeneratedNickname": True,
        "bioLen": 0,
        "isBanned": False,
        "canPost": False,
        "blockReason": None,
    }
    perm = ont_call("GET", "/priapi/v5/content/ugc/publishPermission", {})
    if perm.get("ok") and isinstance(perm.get("data"), dict):
        pd = perm["data"]
        out["agreeTnc"] = pd.get("agreeTnc")
        out["permission"] = pd.get("permission")
        out["minTimeInterval"] = pd.get("minTimeInterval")
    ui = ont_call("GET", "/priapi/v5/content/public/user-info", {"uid": uid})
    if ui.get("ok") and isinstance(ui.get("data"), dict):
        u = ui["data"]
        out["orbitLevel"] = u.get("orbitLevel")
        out["authorId"] = str(u.get("authorId") or "")
        out["nickName"] = u.get("nickName") or ""
        out["isDefaultGeneratedNickname"] = bool(u.get("isDefaultGeneratedNickname"))
        out["bioLen"] = len(u.get("bio") or u.get("bioUnderEdit") or "")
    else:
        out["ok"] = False
        out["error"] = ui
        return out
    ban = ont_call("GET", "/priapi/v5/content/public/author/detail", {"authorId": uid})
    if ban.get("ok") and isinstance(ban.get("data"), dict):
        out["isBanned"] = ban["data"].get("status") == "banned"
    # 复刻 52592 chunk 的 Fe() 判断顺序（isLoggedIn 由调用方先用 login_state() 确认）
    reason = None
    if out["isSubAccount"]:
        reason = "sub_account"
    elif out["kycLevel"] < 1:
        reason = "kyc_incomplete"
    elif out["agreeTnc"] is False:
        reason = "tnc_not_agreed"
    elif out["orbitLevel"] not in (1, 2):
        reason = "not_orbiter"
    elif not (out["nickName"] and not out["isDefaultGeneratedNickname"] and out["bioLen"] > 0):
        reason = "profile_incomplete"
    elif out["isBanned"]:
        reason = "banned"
    out["blockReason"] = reason
    out["canPost"] = reason is None
    return out


# --------------------------------------------------------------------------
# 写接口：发帖 / 发文章 / 草稿 / 图片
# --------------------------------------------------------------------------

def publish_post(payload: dict) -> dict:
    """POST /priapi/v5/content/ugc/publish —— 短帖。payload 见 cli.build_post_payload。"""
    return ont_call("POST", "/priapi/v5/content/ugc/publish", payload)


def publish_article(payload: dict) -> dict:
    """POST /priapi/v5/content/article/publish —— 长文。payload 见 cli.build_article_payload。"""
    return ont_call("POST", "/priapi/v5/content/article/publish", payload)


def save_draft(payload: dict) -> dict:
    """POST /priapi/v5/content/ugc/draft —— 保存短帖草稿。"""
    return ont_call("POST", "/priapi/v5/content/ugc/draft", payload)


def publish_permission() -> dict:
    """GET /priapi/v5/content/ugc/publishPermission —— 发帖权限（需登录）。"""
    return ont_call("GET", "/priapi/v5/content/ugc/publishPermission", {})


def delete_post(payload: dict) -> dict:
    """POST /priapi/v5/content/ugc/delete {contentId} —— 删除自己的帖子（不可逆；无额外安全头）。"""
    return ont_call("POST", "/priapi/v5/content/ugc/delete", payload)


def post_comment(payload: dict) -> dict:
    """POST /priapi/v5/content/user/comment —— 评论 / 回复（字段：contentId, comment, replayTo?, hashTagList?）。"""
    return ont_call("POST", "/priapi/v5/content/user/comment", payload)


def delete_comment(payload: dict) -> dict:
    """POST /priapi/v5/content/user/comment-del {commentId, contentId} —— 删除评论（帖主/本人）。"""
    return ont_call("POST", "/priapi/v5/content/user/comment-del", payload)


def scheduled_list() -> dict:
    """GET /priapi/v5/content/ugc/scheduled/list —— 定时帖列表。"""
    return ont_call("GET", "/priapi/v5/content/ugc/scheduled/list", {})


def delete_scheduled(payload: dict) -> dict:
    """POST /priapi/v5/content/ugc/deleteScheduled {contentIdList} —— 取消定时帖。"""
    return ont_call("POST", "/priapi/v5/content/ugc/deleteScheduled", payload)


def image_presign(request_id: str) -> dict:
    """POST /priapi/v5/content/image/presign —— 取图片上传预签名。"""
    return ont_call("POST", "/priapi/v5/content/image/presign", {"requestId": request_id}, need_sign=False)


def upload_image_via_page(presign_url: str, data_b64: str, content_type: str = "") -> bool:
    """在页面上下文把图片二进制 PUT 到 OSS 预签名地址。

    注意：不要带 Content-Type 头 —— OSS 预签名把 Content-Type 也算进了签名，
    多带一个头会导致签名不匹配（实测：带 image/png 失败，不带则 200）。
    content_type 参数仅为兼容旧调用保留，实际不使用。
    """
    js = r"""
(async () => {
  try {
    const bin = atob(__B64__);
    const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    const r = await fetch(__URL__, {method: 'PUT', body: arr});
    let text = '';
    try { text = (await r.text()).slice(0, 300); } catch (e) {}
    return JSON.stringify({ok: r.ok, status: r.status, body: text});
  } catch (e) { return JSON.stringify({ok:false, error:String(e)}); }
})()
"""
    js = js.replace("__B64__", json.dumps(data_b64)).replace("__URL__", json.dumps(presign_url))
    r = page_eval(js, ensure_orbit_page=False)
    if not r.get("ok"):
        last_err["msg"] = f"PUT 失败: {r.get('error') or r.get('status')} {r.get('body') or ''}"[:300]
    return bool(r.get("ok"))


# 最近一次 upload_image_via_page 的失败原因（供调用方显示）
last_err: dict = {}
