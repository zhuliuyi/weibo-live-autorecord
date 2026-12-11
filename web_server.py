import asyncio
import os
import re
import shutil
import signal
import sys
from collections import deque
from datetime import datetime
from pathlib import Path

import yaml
from aiohttp import web

from cookie_manager import (
    DATA_DIR,
    WeiboQRLoginSession,
    check_cookie_status,
    load_cookies,
    parse_cookie_string,
    save_cookies,
)
from main import WeiboMonitor, configure_console
from notifier import send_dingtalk_text, send_feishu_text

PORT = int(os.environ.get("PORT", "8080"))
HOST = os.environ.get("HOST", "0.0.0.0")
AUTO_START = os.environ.get("AUTO_START", "true").lower() in ("1", "true", "yes")
RECORD_DIR_ENV = os.environ.get("RECORD_DIR", "/app/recordings")
CONFIG_PATH = DATA_DIR / "config.yaml"

DEFAULT_CONFIG = {
    "uids": [],
    "monitor_interval": 30,
    "live_check_interval": 15,
    "cookie_refresh_days": 6,
    "jitter_enabled": True,
    "backoff_enabled": True,
    "record_dir": RECORD_DIR_ENV,
    "enable_replay": True,
    "record_live": True,
    "record_format": "flv",
    "download_replay": True,
    "check_recent_live": False,
    "replay_save_list": "replay_urls.txt",
    "notify": {
        "dingtalk": {"enabled": False, "webhook_url": "", "secret": ""},
        "feishu": {"enabled": False, "webhook_url": "", "secret": ""},
        "email": {
            "enabled": False,
            "smtp_server": "smtp.qq.com",
            "smtp_port": 465,
            "username": "",
            "password": "",
            "to_addr": "",
        },
    },
}


def deep_merge(base: dict, override: dict) -> dict:
    res = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(res.get(k), dict):
            res[k] = deep_merge(res[k], v)
        else:
            res[k] = v
    return res


def extract_uid(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.isdigit() and len(text) >= 5:
        return text
    for pat in (
        r"(?:weibo\.com|weibo\.cn)/(?:u|profile)/(\d{5,})",
        r"[?&]uid=(\d{5,})",
        r"(\d{6,})",
    ):
        m = re.search(pat, text)
        if m:
            return m.group(1)
    return ""


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


class AppState:
    def __init__(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.config = self.load_config()
        self.logs = deque(maxlen=500)
        self.uid_states = {}
        self.account_valid = False
        self.account_name = "未登录"
        self.monitor: WeiboMonitor | None = None
        self.monitor_task: asyncio.Task | None = None
        self.qr_session: WeiboQRLoginSession | None = None
        self.log("WeiboLiveAutoRecord Docker Web 服务已初始化")

    def log(self, msg: str):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        self.logs.append(line)
        print(line, flush=True)

    def load_config(self) -> dict:
        if CONFIG_PATH.exists():
            try:
                loaded = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
                cfg = deep_merge(DEFAULT_CONFIG, loaded)
                cfg.pop("s3", None)
                return cfg
            except Exception:
                pass
        cfg = deep_merge(DEFAULT_CONFIG, {})
        # Allow seeding initial UIDs via env var UIDS="123456,789012"
        env_uids = os.environ.get("UIDS", "").strip()
        if env_uids:
            cfg["uids"] = [int(u) if u.isdigit() else u for u in (extract_uid(x) for x in env_uids.split(",")) if u]
        self.save_config(cfg)
        return cfg

    def save_config(self, cfg: dict):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        cfg.pop("s3", None)
        self.config = cfg
        CONFIG_PATH.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    def record_dir(self) -> Path:
        raw = Path(self.config.get("record_dir", RECORD_DIR_ENV))
        p = raw if raw.is_absolute() else (DATA_DIR / raw).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def is_running(self) -> bool:
        return self.monitor_task is not None and not self.monitor_task.done()

    async def refresh_account_status(self):
        cookies = load_cookies()
        if not cookies:
            self.account_valid = False
            self.account_name = "未登录"
            return
        valid, name = await asyncio.to_thread(check_cookie_status, cookies)
        self.account_valid = valid
        self.account_name = name if valid else "Cookie 已失效"

    def _on_uid_update(self, uid: str, info: dict):
        self.uid_states[uid] = dict(info)

    def _on_account_update(self, valid: bool, name):
        self.account_valid = valid
        self.account_name = name if valid else "Cookie 已失效"

    async def start_monitor(self) -> tuple[bool, str]:
        if self.is_running:
            return False, "监控已在运行中"
        if not (self.config.get("uids") or []):
            return False, "请先添加至少一个微博博主 UID"
        cookies = load_cookies()
        if not cookies:
            return False, "请先扫码登录或设置微博 Cookie"

        self.save_config(self.config)
        self.monitor = WeiboMonitor(
            config_path=str(CONFIG_PATH),
            on_log=self.log,
            on_uid_update=self._on_uid_update,
            on_account_update=self._on_account_update,
        )

        async def _runner():
            try:
                await self.monitor.run()
            except Exception as e:
                self.log(f"❌ 监控异常退出: {e}")
            finally:
                for uid in list(self.uid_states.keys()):
                    self.uid_states[uid]["status"] = "待机"
                    self.uid_states[uid]["output"] = ""

        self.monitor_task = asyncio.create_task(_runner())
        return True, "监控已启动"

    async def stop_monitor(self) -> tuple[bool, str]:
        if not self.is_running or not self.monitor:
            return False, "监控未运行"
        self.log("收到停止指令，正在优雅关闭录制进程...")
        self.monitor.request_stop()
        try:
            await asyncio.wait_for(self.monitor_task, timeout=12)
        except Exception:
            self.monitor_task.cancel()
        self.monitor_task = None
        return True, "监控已安全停止"


state = AppState()


# ---------------- API Handlers ----------------

async def api_status(request: web.Request):
    uids_list = []
    for raw_uid in state.config.get("uids") or []:
        uid = str(raw_uid).strip()
        st = dict(state.uid_states.get(uid, {
            "uid": uid,
            "nickname": "-",
            "following": None,
            "status": "待机",
            "output": "",
            "last_check": "-",
        }))
        out_str = st.get("output") or ""
        st["file_name"] = ""
        st["file_size"] = ""
        if out_str:
            p = Path(out_str)
            st["file_name"] = p.name
            if p.exists():
                st["file_size"] = format_size(p.stat().st_size)
        uids_list.append(st)

    rec_count = sum(1 for u in uids_list if "录制中" in str(u.get("status", "")))
    return web.json_response({
        "running": state.is_running,
        "recording_count": rec_count,
        "account_valid": state.account_valid,
        "account_name": state.account_name,
        "ffmpeg": shutil.which("ffmpeg") or "",
        "uids": uids_list,
        "logs": list(state.logs)[-200:],
    })


async def api_start(request: web.Request):
    ok, msg = await state.start_monitor()
    return web.json_response({"ok": ok, "message": msg})


async def api_stop(request: web.Request):
    ok, msg = await state.stop_monitor()
    return web.json_response({"ok": ok, "message": msg})


async def api_add_uid(request: web.Request):
    body = await request.json()
    uid = extract_uid(body.get("uid", ""))
    if not uid:
        return web.json_response({"ok": False, "message": "请输入有效的数字 UID 或微博主页链接"}, status=400)
    uids = [str(x).strip() for x in (state.config.get("uids") or [])]
    if uid in uids:
        return web.json_response({"ok": False, "message": f"UID {uid} 已存在"}, status=400)
    uids.append(uid)
    state.config["uids"] = [int(u) if u.isdigit() else u for u in uids]
    state.save_config(state.config)
    state.log(f"已添加监控博主 UID: {uid}")
    if state.is_running and state.monitor:
        state.monitor.add_uid_runtime(uid)
    return web.json_response({"ok": True, "uid": uid, "message": f"已添加 UID {uid}"})


async def api_remove_uid(request: web.Request):
    uid = request.match_info["uid"].strip()
    if state.is_running and state.monitor:
        state.monitor.remove_uid_runtime(uid)
    uids = [str(x).strip() for x in (state.config.get("uids") or []) if str(x).strip() != uid]
    state.config["uids"] = [int(u) if u.isdigit() else u for u in uids]
    state.save_config(state.config)
    state.uid_states.pop(uid, None)
    state.log(f"已移除监控博主 UID: {uid}")
    return web.json_response({"ok": True, "message": f"已移除 UID {uid}"})


async def api_get_config(request: web.Request):
    return web.json_response(state.config)


async def api_save_config(request: web.Request):
    body = await request.json()
    merged = deep_merge(state.config, body)
    merged["uids"] = state.config.get("uids", [])
    merged.pop("s3", None)
    state.save_config(merged)
    state.log("✓ 配置已更新并保存到 config.yaml")
    return web.json_response({
        "ok": True,
        "message": "配置已保存" + ("（重启监控后完全生效）" if state.is_running else ""),
    })


async def api_qr_start(request: web.Request):
    try:
        qr = WeiboQRLoginSession()
        info = await asyncio.to_thread(qr.create_qr)
        state.qr_session = qr
        return web.json_response({"ok": True, **info})
    except Exception as e:
        return web.json_response({"ok": False, "message": str(e)}, status=500)


async def api_qr_poll(request: web.Request):
    if not state.qr_session:
        return web.json_response({"ok": False, "status": "expired", "message": "请先生成二维码"})
    try:
        res = await asyncio.to_thread(state.qr_session.check_status)
        if res.get("status") == "success":
            state.account_valid = True
            state.account_name = res.get("screen_name", "已登录")
            state.log(f"✓ 网页扫码登录成功，当前账号: {state.account_name}")
            state.qr_session = None
        return web.json_response({"ok": True, **res})
    except Exception as e:
        return web.json_response({"ok": False, "status": "error", "message": str(e)})


async def api_cookie_paste(request: web.Request):
    body = await request.json()
    raw = str(body.get("cookie", "")).strip()
    if not raw:
        return web.json_response({"ok": False, "message": "Cookie 不能为空"}, status=400)
    cookies = parse_cookie_string(raw)
    if not cookies:
        return web.json_response({"ok": False, "message": "未能解析出有效 Cookie 键值对"}, status=400)
    valid, name = await asyncio.to_thread(check_cookie_status, cookies)
    if not valid:
        return web.json_response({"ok": False, "message": "Cookie 验证失败，请确认包含有效的 SUB 字段且未过期"}, status=400)
    save_cookies(cookies)
    state.account_valid = True
    state.account_name = name
    state.log(f"✓ 手动导入 Cookie 成功，当前账号: {name}")
    return web.json_response({"ok": True, "account_name": name, "message": f"导入成功 ({name})"})


async def api_test_notify(request: web.Request):
    body = await request.json()
    platform = body.get("platform")
    webhook = str(body.get("webhook_url", "")).strip()
    secret = str(body.get("secret", "")).strip()
    if not webhook:
        return web.json_response({"ok": False, "message": "Webhook 地址不能为空"}, status=400)
    content = "【测试通知】WeiboLiveAutoRecord Docker 版通知配置正常 ✓"
    if platform == "dingtalk":
        res = await asyncio.to_thread(send_dingtalk_text, webhook, secret, content)
    else:
        res = await asyncio.to_thread(send_feishu_text, webhook, secret, content)
    if res is not None:
        return web.json_response({"ok": True, "message": f"发送成功: {res}"})
    return web.json_response({"ok": False, "message": "发送失败，请检查 Webhook 与网络"})


async def api_list_recordings(request: web.Request):
    root = state.record_dir()
    items = []
    total_bytes = 0
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in (".flv", ".mp4", ".ts", ".mkv"):
            st = p.stat()
            total_bytes += st.st_size
            rel = p.relative_to(root).as_posix()
            items.append({
                "rel_path": rel,
                "name": p.name,
                "uid": p.parent.name if p.parent != root else "-",
                "kind": "直播" if p.name.startswith("[Live]") else ("回放" if p.name.startswith("[Replay]") else "视频"),
                "size": st.st_size,
                "size_text": format_size(st.st_size),
                "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                "mtime_ts": st.st_mtime,
            })
    items.sort(key=lambda x: x["mtime_ts"], reverse=True)
    return web.json_response({
        "count": len(items),
        "total_size": format_size(total_bytes),
        "files": items,
    })


def _safe_recording_path(rel_path: str) -> Path | None:
    root = state.record_dir().resolve()
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


async def api_download_recording(request: web.Request):
    rel = request.query.get("path", "")
    target = _safe_recording_path(rel)
    if not target or not target.is_file():
        raise web.HTTPNotFound(text="File not found")
    return web.FileResponse(
        target,
        headers={"Content-Disposition": f'attachment; filename="{target.name}"'},
    )


async def api_delete_recording(request: web.Request):
    body = await request.json()
    rel = body.get("path", "")
    target = _safe_recording_path(rel)
    if not target or not target.is_file():
        return web.json_response({"ok": False, "message": "文件不存在"}, status=404)
    try:
        target.unlink()
        log_file = target.with_suffix(".log")
        if log_file.exists():
            log_file.unlink()
        return web.json_response({"ok": True, "message": "已删除"})
    except Exception as e:
        return web.json_response({"ok": False, "message": str(e)}, status=500)


async def api_clear_logs(request: web.Request):
    state.logs.clear()
    return web.json_response({"ok": True})


async def index_page(request: web.Request):
    return web.Response(text=INDEX_HTML, content_type="text/html", charset="utf-8")


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>微博直播自动录制 - Docker 管理台</title>
<style>
  :root { --primary:#2563eb; --danger:#dc2626; --success:#15803d; --warn:#d97706; --bg:#f3f4f6; --card:#fff; --border:#e5e7eb; --text:#111827; --muted:#6b7280; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); }
  header { background:var(--card); border-bottom:1px solid var(--border); padding:14px 24px; display:flex; flex-wrap:wrap; gap:12px; align-items:center; justify-content:space-between; position:sticky; top:0; z-index:10; }
  .brand { display:flex; align-items:center; gap:10px; font-size:18px; font-weight:700; }
  .badge { font-size:12px; font-weight:600; padding:4px 10px; border-radius:999px; background:#e5e7eb; color:#374151; }
  .badge.run { background:#dcfce7; color:#15803d; }
  .badge.rec { background:#fee2e2; color:#b91c1c; }
  .badge.acc-ok { background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; }
  .badge.acc-warn { background:#fef3c7; color:#b45309; border:1px solid #fde68a; }
  .actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
  button { border:1px solid #d1d5db; background:#fff; color:var(--text); padding:7px 14px; border-radius:7px; font-size:13px; font-weight:600; cursor:pointer; }
  button:hover { background:#f9fafb; }
  button.primary { background:var(--primary); color:#fff; border:none; }
  button.primary:hover { background:#1d4ed8; }
  button.danger { background:var(--danger); color:#fff; border:none; }
  button.danger:hover { background:#b91c1c; }
  button.sm { padding:4px 10px; font-size:12px; }
  .tabs { display:flex; gap:4px; padding:0 24px; background:var(--card); border-bottom:1px solid var(--border); }
  .tab { padding:11px 18px; cursor:pointer; font-weight:600; color:var(--muted); border-bottom:2px solid transparent; }
  .tab.active { color:var(--primary); border-bottom-color:var(--primary); }
  main { max-width:1160px; margin:18px auto; padding:0 16px 40px; }
  .panel { display:none; }
  .panel.active { display:block; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; margin-bottom:14px; }
  .card h3 { margin:0 0 12px; font-size:15px; }
  .row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  input[type=text], input[type=number], input[type=password], select, textarea {
    border:1px solid #d1d5db; border-radius:7px; padding:8px 10px; font-size:13px; background:#fff; color:var(--text);
  }
  input[type=text]:focus, input[type=number]:focus, textarea:focus { outline:none; border-color:var(--primary); }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:10px 8px; border-bottom:1px solid #f3f4f6; }
  th { background:#f9fafb; color:#374151; font-weight:600; }
  .logbox { background:#111827; color:#e5e7eb; font-family:Consolas,monospace; font-size:12px; padding:12px; border-radius:8px; height:280px; overflow-y:auto; white-space:pre-wrap; word-break:break-all; }
  .grid2 { display:grid; grid-template-columns:repeat(auto-fit, minmax(280px, 1fr)); gap:12px; }
  label.field { display:flex; flex-direction:column; gap:5px; font-size:13px; font-weight:500; }
  label.chk { display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer; margin:6px 0; }
  .muted { color:var(--muted); font-size:12px; font-weight:400; }
  .modal-bg { position:fixed; inset:0; background:rgba(0,0,0,.45); display:none; align-items:center; justify-content:center; z-index:100; }
  .modal-bg.open { display:flex; }
  .modal { background:#fff; border-radius:12px; width:min(460px, 92vw); padding:20px; box-shadow:0 20px 50px rgba(0,0,0,.25); }
  .qr-wrap { text-align:center; padding:14px 0; }
  .qr-wrap img { width:200px; height:200px; border:1px solid var(--border); border-radius:8px; }
  .status-rec { color:var(--danger); font-weight:700; }
  .status-ok { color:var(--success); font-weight:600; }
  .status-warn { color:var(--warn); font-weight:600; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>微博直播自动录制</span>
    <span id="statusBadge" class="badge">● 待机</span>
    <span id="accountBadge" class="badge acc-warn">账号: 检测中...</span>
  </div>
  <div class="actions">
    <button onclick="openLoginModal()">扫码 / Cookie 登录</button>
    <button id="btnToggle" class="primary" onclick="toggleMonitor()">▶ 开始监控</button>
  </div>
</header>

<div class="tabs">
  <div class="tab active" onclick="switchTab('monitor', this)">监控看板</div>
  <div class="tab" onclick="switchTab('files', this)">录制文件</div>
  <div class="tab" onclick="switchTab('settings', this)">参数设置</div>
</div>

<main>
  <!-- Monitor Panel -->
  <section id="panel-monitor" class="panel active">
    <div class="card">
      <div class="row">
        <input id="uidInput" type="text" style="flex:1; min-width:240px" placeholder="输入微博 UID 或粘贴博主主页链接（如 https://weibo.com/u/5912106762）" onkeydown="if(event.key==='Enter')addUid()" />
        <button class="primary" onclick="addUid()">+ 添加博主</button>
      </div>
    </div>

    <div class="card">
      <h3>监控列表</h3>
      <div style="overflow-x:auto">
        <table>
          <thead>
            <tr><th>UID</th><th>博主昵称</th><th>关注状态</th><th>当前状态</th><th>实时录制文件</th><th>最近检测</th><th>操作</th></tr>
          </thead>
          <tbody id="uidTbody"></tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between; margin-bottom:8px">
        <h3 style="margin:0">实时日志</h3>
        <button class="sm" onclick="clearLogs()">清空日志</button>
      </div>
      <div id="logBox" class="logbox"></div>
    </div>
  </section>

  <!-- Files Panel -->
  <section id="panel-files" class="panel">
    <div class="card">
      <div class="row" style="justify-content:space-between; margin-bottom:12px">
        <div>
          <h3 style="margin:0">录制与回放文件</h3>
          <span id="filesSummary" class="muted">加载中...</span>
        </div>
        <button class="sm" onclick="loadFiles()">刷新列表</button>
      </div>
      <div style="overflow-x:auto">
        <table>
          <thead><tr><th>类型</th><th>UID</th><th>文件名</th><th>大小</th><th>修改时间</th><th>操作</th></tr></thead>
          <tbody id="filesTbody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- Settings Panel -->
  <section id="panel-settings" class="panel">
    <div class="card">
      <h3>监控频率与防风控</h3>
      <div class="grid2">
        <label class="field">未开播检测间隔（秒，推荐 30~60）<input id="cfgMonitorInterval" type="number" min="5" max="600" /></label>
        <label class="field">直播中检测间隔（秒，推荐 15~30）<input id="cfgLiveInterval" type="number" min="3" max="300" /></label>
        <label class="field">Cookie 检查周期（天）<input id="cfgCookieDays" type="number" min="1" max="30" /></label>
        <label class="field">直播录制格式
          <select id="cfgRecordFormat">
            <option value="flv">FLV（推荐，断流不损坏）</option>
            <option value="mp4">MP4（分段流式）</option>
          </select>
        </label>
      </div>
      <label class="chk"><input id="cfgJitter" type="checkbox" /> 启用随机请求抖动（±20%，模拟真人节奏，降低微博风控）</label>
      <label class="chk"><input id="cfgBackoff" type="checkbox" /> 遇限流（403/418）自动退避降频</label>
      <label class="chk"><input id="cfgRecordLive" type="checkbox" /> 开启直播流实时录制</label>
      <label class="chk"><input id="cfgEnableReplay" type="checkbox" /> 下播后自动抓取回放链接</label>
      <label class="chk"><input id="cfgDownloadReplay" type="checkbox" /> 获取到回放后自动下载视频</label>
      <label class="chk"><input id="cfgCheckRecent" type="checkbox" /> 启动监控时扫描 24 小时内回放</label>
    </div>

    <div class="card">
      <h3>消息通知（可选）</h3>
      <label class="chk"><input id="cfgDingEnabled" type="checkbox" /> 启用钉钉机器人通知</label>
      <div class="grid2" style="margin-bottom:10px">
        <label class="field">钉钉 Webhook<input id="cfgDingUrl" type="text" placeholder="https://oapi.dingtalk.com/robot/send?access_token=..." /></label>
        <label class="field">钉钉 Secret<input id="cfgDingSecret" type="text" placeholder="可选" /></label>
      </div>
      <button class="sm" onclick="testNotify('dingtalk')">测试钉钉</button>
      <hr style="border:none;border-top:1px solid var(--border);margin:14px 0" />

      <label class="chk"><input id="cfgFeishuEnabled" type="checkbox" /> 启用飞书机器人通知</label>
      <div class="grid2" style="margin-bottom:10px">
        <label class="field">飞书 Webhook<input id="cfgFeishuUrl" type="text" placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..." /></label>
        <label class="field">飞书 Secret<input id="cfgFeishuSecret" type="text" placeholder="可选" /></label>
      </div>
      <button class="sm" onclick="testNotify('feishu')">测试飞书</button>
      <hr style="border:none;border-top:1px solid var(--border);margin:14px 0" />

      <label class="chk"><input id="cfgEmailEnabled" type="checkbox" /> 启用邮件通知（仅发送回放链接）</label>
      <div class="grid2">
        <label class="field">SMTP 服务器<input id="cfgSmtpServer" type="text" /></label>
        <label class="field">SMTP 端口<input id="cfgSmtpPort" type="number" /></label>
        <label class="field">发件邮箱<input id="cfgEmailUser" type="text" /></label>
        <label class="field">授权码<input id="cfgEmailPass" type="password" /></label>
        <label class="field">收件邮箱<input id="cfgEmailTo" type="text" /></label>
      </div>
    </div>

    <div class="row" style="justify-content:flex-end">
      <button class="primary" onclick="saveConfig()">保存配置</button>
    </div>
  </section>
</main>

<!-- Login Modal -->
<div id="loginModal" class="modal-bg">
  <div class="modal">
    <div class="row" style="justify-content:space-between; margin-bottom:10px">
      <h3 style="margin:0">登录微博账号（建议使用小号）</h3>
      <button class="sm" onclick="closeLoginModal()">关闭</button>
    </div>
    <div class="qr-wrap">
      <img id="qrImg" src="" alt="二维码加载中" style="display:none" />
      <div id="qrStatus" class="muted" style="margin-top:8px">点击下方刷新二维码</div>
      <button class="sm" style="margin-top:8px" onclick="startQrLogin()">刷新二维码</button>
    </div>
    <hr style="border:none;border-top:1px solid var(--border);margin:14px 0" />
    <label class="field">
      或手动粘贴浏览器 Cookie（需包含 SUB=...）
      <textarea id="cookiePasteInput" rows="3" placeholder="SUB=_2A25...; SUBP=..."></textarea>
    </label>
    <div class="row" style="justify-content:flex-end; margin-top:10px">
      <button class="primary sm" onclick="submitCookiePaste()">保存并验证 Cookie</button>
    </div>
  </div>
</div>

<script>
let isRunning = false;
let qrTimer = null;

function switchTab(name, el) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  el.classList.add('active');
  document.getElementById('panel-' + name).classList.add('active');
  if (name === 'files') loadFiles();
  if (name === 'settings') loadConfig();
}

async function pollStatus() {
  try {
    const res = await fetch('/api/status');
    const data = await res.json();
    isRunning = data.running;

    const sb = document.getElementById('statusBadge');
    const btn = document.getElementById('btnToggle');
    if (isRunning) {
      btn.textContent = '■ 停止监控';
      btn.className = 'danger';
      if (data.recording_count > 0) {
        sb.textContent = `● 录制中 (${data.recording_count})`;
        sb.className = 'badge rec';
      } else {
        sb.textContent = '● 监控中';
        sb.className = 'badge run';
      }
    } else {
      btn.textContent = '▶ 开始监控';
      btn.className = 'primary';
      sb.textContent = '● 待机';
      sb.className = 'badge';
    }

    const ab = document.getElementById('accountBadge');
    ab.textContent = data.account_valid ? `已登录: ${data.account_name}` : `未登录 (${data.account_name})`;
    ab.className = data.account_valid ? 'badge acc-ok' : 'badge acc-warn';

    const tbody = document.getElementById('uidTbody');
    tbody.innerHTML = (data.uids || []).map(u => {
      const f = u.following === true ? '<span class="status-ok">已关注 ✓</span>'
              : u.following === false ? '<span class="status-warn">未关注 ⚠️</span>' : '-';
      const stCls = (u.status || '').includes('录制中') ? 'status-rec'
                  : (u.status || '').includes('监控中') ? 'status-ok'
                  : (u.status || '').includes('退避') ? 'status-warn' : '';
      const fileTxt = u.file_name ? `${u.file_name}${u.file_size ? ' (' + u.file_size + ')' : ''}` : '-';
      return `<tr>
        <td>${u.uid}</td>
        <td>${escapeHtml(u.nickname || '-')}</td>
        <td>${f}</td>
        <td class="${stCls}">${escapeHtml(u.status || '待机')}</td>
        <td>${escapeHtml(fileTxt)}</td>
        <td>${escapeHtml(u.last_check || '-')}</td>
        <td><button class="sm" style="color:#dc2626" onclick="removeUid('${u.uid}')">移除</button></td>
      </tr>`;
    }).join('') || '<tr><td colspan="7" class="muted" style="text-align:center;padding:18px">暂无监控博主，请在上方输入 UID 添加</td></tr>';

    const logBox = document.getElementById('logBox');
    const atBottom = logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 40;
    logBox.textContent = (data.logs || []).join('\n');
    if (atBottom) logBox.scrollTop = logBox.scrollHeight;
  } catch (e) {}
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function toggleMonitor() {
  const url = isRunning ? '/api/stop' : '/api/start';
  const res = await fetch(url, { method: 'POST' });
  const data = await res.json();
  if (!data.ok) alert(data.message);
  pollStatus();
}

async function addUid() {
  const input = document.getElementById('uidInput');
  const res = await fetch('/api/uids', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ uid: input.value })
  });
  const data = await res.json();
  if (!data.ok) { alert(data.message); return; }
  input.value = '';
  pollStatus();
}

async function removeUid(uid) {
  if (!confirm(`确定移除博主 UID ${uid} 吗？`)) return;
  await fetch(`/api/uids/${encodeURIComponent(uid)}`, { method: 'DELETE' });
  pollStatus();
}

async function clearLogs() {
  await fetch('/api/logs/clear', { method: 'POST' });
  pollStatus();
}

function openLoginModal() {
  document.getElementById('loginModal').classList.add('open');
  startQrLogin();
}

function closeLoginModal() {
  document.getElementById('loginModal').classList.remove('open');
  if (qrTimer) { clearInterval(qrTimer); qrTimer = null; }
}

async function startQrLogin() {
  if (qrTimer) { clearInterval(qrTimer); qrTimer = null; }
  const img = document.getElementById('qrImg');
  const st = document.getElementById('qrStatus');
  img.style.display = 'none';
  st.textContent = '正在获取微博登录二维码...';
  const res = await fetch('/api/login/qr/start', { method: 'POST' });
  const data = await res.json();
  if (!data.ok) { st.textContent = '获取失败: ' + data.message; return; }
  img.src = data.image_data_uri;
  img.style.display = 'inline-block';
  st.textContent = '请打开手机微博 App 扫码登录';
  qrTimer = setInterval(async () => {
    const r = await fetch('/api/login/qr/poll');
    const d = await r.json();
    st.textContent = d.message || d.status;
    if (d.status === 'success') {
      clearInterval(qrTimer); qrTimer = null;
      pollStatus();
      setTimeout(closeLoginModal, 1000);
    } else if (d.status === 'expired' || d.status === 'error') {
      clearInterval(qrTimer); qrTimer = null;
    }
  }, 2000);
}

async function submitCookiePaste() {
  const val = document.getElementById('cookiePasteInput').value;
  const res = await fetch('/api/login/cookie', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ cookie: val })
  });
  const data = await res.json();
  alert(data.message);
  if (data.ok) {
    document.getElementById('cookiePasteInput').value = '';
    pollStatus();
    closeLoginModal();
  }
}

async function loadFiles() {
  const res = await fetch('/api/recordings');
  const data = await res.json();
  document.getElementById('filesSummary').textContent = `共 ${data.count} 个文件，总计 ${data.total_size}`;
  document.getElementById('filesTbody').innerHTML = (data.files || []).map(f => `
    <tr>
      <td>${escapeHtml(f.kind)}</td>
      <td>${escapeHtml(f.uid)}</td>
      <td>${escapeHtml(f.name)}</td>
      <td>${escapeHtml(f.size_text)}</td>
      <td>${escapeHtml(f.mtime)}</td>
      <td>
        <a href="/api/recordings/download?path=${encodeURIComponent(f.rel_path)}" style="margin-right:10px;color:#2563eb;text-decoration:none;font-weight:600">下载</a>
        <button class="sm" style="color:#dc2626" onclick="deleteFile('${escapeHtml(f.rel_path)}')">删除</button>
      </td>
    </tr>
  `).join('') || '<tr><td colspan="6" class="muted" style="text-align:center;padding:18px">暂无录制文件</td></tr>';
}

async function deleteFile(relPath) {
  if (!confirm(`确定删除 ${relPath} 吗？`)) return;
  const res = await fetch('/api/recordings/delete', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ path: relPath })
  });
  const d = await res.json();
  if (!d.ok) alert(d.message);
  loadFiles();
}

async function loadConfig() {
  const res = await fetch('/api/config');
  const c = await res.json();
  document.getElementById('cfgMonitorInterval').value = c.monitor_interval ?? 30;
  document.getElementById('cfgLiveInterval').value = c.live_check_interval ?? 15;
  document.getElementById('cfgCookieDays').value = c.cookie_refresh_days ?? 6;
  document.getElementById('cfgRecordFormat').value = c.record_format || 'flv';
  document.getElementById('cfgJitter').checked = !!c.jitter_enabled;
  document.getElementById('cfgBackoff').checked = !!c.backoff_enabled;
  document.getElementById('cfgRecordLive').checked = !!c.record_live;
  document.getElementById('cfgEnableReplay').checked = c.enable_replay !== false;
  document.getElementById('cfgDownloadReplay').checked = !!c.download_replay;
  document.getElementById('cfgCheckRecent').checked = !!c.check_recent_live;

  const n = c.notify || {};
  document.getElementById('cfgDingEnabled').checked = !!(n.dingtalk && n.dingtalk.enabled);
  document.getElementById('cfgDingUrl').value = (n.dingtalk && n.dingtalk.webhook_url) || '';
  document.getElementById('cfgDingSecret').value = (n.dingtalk && n.dingtalk.secret) || '';
  document.getElementById('cfgFeishuEnabled').checked = !!(n.feishu && n.feishu.enabled);
  document.getElementById('cfgFeishuUrl').value = (n.feishu && n.feishu.webhook_url) || '';
  document.getElementById('cfgFeishuSecret').value = (n.feishu && n.feishu.secret) || '';
  document.getElementById('cfgEmailEnabled').checked = !!(n.email && n.email.enabled);
  document.getElementById('cfgSmtpServer').value = (n.email && n.email.smtp_server) || 'smtp.qq.com';
  document.getElementById('cfgSmtpPort').value = (n.email && n.email.smtp_port) || 465;
  document.getElementById('cfgEmailUser').value = (n.email && n.email.username) || '';
  document.getElementById('cfgEmailPass').value = (n.email && n.email.password) || '';
  document.getElementById('cfgEmailTo').value = (n.email && n.email.to_addr) || '';
}

async function saveConfig() {
  const payload = {
    monitor_interval: parseInt(document.getElementById('cfgMonitorInterval').value, 10) || 30,
    live_check_interval: parseInt(document.getElementById('cfgLiveInterval').value, 10) || 15,
    cookie_refresh_days: parseInt(document.getElementById('cfgCookieDays').value, 10) || 6,
    record_format: document.getElementById('cfgRecordFormat').value,
    jitter_enabled: document.getElementById('cfgJitter').checked,
    backoff_enabled: document.getElementById('cfgBackoff').checked,
    record_live: document.getElementById('cfgRecordLive').checked,
    enable_replay: document.getElementById('cfgEnableReplay').checked,
    download_replay: document.getElementById('cfgDownloadReplay').checked,
    check_recent_live: document.getElementById('cfgCheckRecent').checked,
    notify: {
      dingtalk: {
        enabled: document.getElementById('cfgDingEnabled').checked,
        webhook_url: document.getElementById('cfgDingUrl').value.trim(),
        secret: document.getElementById('cfgDingSecret').value.trim(),
      },
      feishu: {
        enabled: document.getElementById('cfgFeishuEnabled').checked,
        webhook_url: document.getElementById('cfgFeishuUrl').value.trim(),
        secret: document.getElementById('cfgFeishuSecret').value.trim(),
      },
      email: {
        enabled: document.getElementById('cfgEmailEnabled').checked,
        smtp_server: document.getElementById('cfgSmtpServer').value.trim(),
        smtp_port: parseInt(document.getElementById('cfgSmtpPort').value, 10) || 465,
        username: document.getElementById('cfgEmailUser').value.trim(),
        password: document.getElementById('cfgEmailPass').value.trim(),
        to_addr: document.getElementById('cfgEmailTo').value.trim(),
      }
    }
  };
  const res = await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify(payload)
  });
  const d = await res.json();
  alert(d.message);
}

async function testNotify(platform) {
  const url = platform === 'dingtalk' ? document.getElementById('cfgDingUrl').value : document.getElementById('cfgFeishuUrl').value;
  const secret = platform === 'dingtalk' ? document.getElementById('cfgDingSecret').value : document.getElementById('cfgFeishuSecret').value;
  const res = await fetch('/api/notify/test', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ platform, webhook_url: url, secret })
  });
  const d = await res.json();
  alert(d.message);
}

pollStatus();
setInterval(pollStatus, 2500);
</script>
</body>
</html>
"""


async def on_startup(app: web.Application):
    await state.refresh_account_status()
    if AUTO_START and state.account_valid and (state.config.get("uids") or []):
        ok, msg = await state.start_monitor()
        state.log(f"自动启动监控: {msg}")


async def on_cleanup(app: web.Application):
    if state.is_running:
        await state.stop_monitor()


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", index_page)
    app.router.add_get("/api/status", api_status)
    app.router.add_post("/api/start", api_start)
    app.router.add_post("/api/stop", api_stop)
    app.router.add_post("/api/uids", api_add_uid)
    app.router.add_delete("/api/uids/{uid}", api_remove_uid)
    app.router.add_get("/api/config", api_get_config)
    app.router.add_post("/api/config", api_save_config)
    app.router.add_post("/api/login/qr/start", api_qr_start)
    app.router.add_get("/api/login/qr/poll", api_qr_poll)
    app.router.add_post("/api/login/cookie", api_cookie_paste)
    app.router.add_post("/api/notify/test", api_test_notify)
    app.router.add_get("/api/recordings", api_list_recordings)
    app.router.add_get("/api/recordings/download", api_download_recording)
    app.router.add_post("/api/recordings/delete", api_delete_recording)
    app.router.add_post("/api/logs/clear", api_clear_logs)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    configure_console()
    print(f"WeiboLiveAutoRecord Web 管理台启动于 http://{HOST}:{PORT}", flush=True)
    web.run_app(create_app(), host=HOST, port=PORT, print=None)
