import base64
import json
import os
import re
import time
from pathlib import Path

import requests
from cryptography.fernet import Fernet

DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data"))
COOKIE_FILE = DATA_DIR / "weibo_cookies.enc"
KEY_FILE = DATA_DIR / "key.key"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"


def _ensure_data_dir():
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def get_cipher():
    _ensure_data_dir()
    if not KEY_FILE.exists():
        key = Fernet.generate_key()
        KEY_FILE.write_bytes(key)
    else:
        key = KEY_FILE.read_bytes()
    return Fernet(key)


def save_cookies(cookies):
    _ensure_data_dir()
    cipher = get_cipher()
    data = cipher.encrypt(json.dumps(cookies).encode("utf-8"))
    COOKIE_FILE.write_bytes(data)


def parse_cookie_string(cookie_str: str):
    """将浏览器复制的 'k1=v1; k2=v2' 字符串解析为标准 Cookie 列表"""
    cookies = []
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        for domain in (".weibo.com", ".weibo.cn"):
            cookies.append({"name": name, "value": value, "domain": domain, "path": "/"})
    return cookies


def load_cookies():
    env_cookie = os.environ.get("WEIBO_COOKIE", "").strip()
    if COOKIE_FILE.exists():
        cipher = get_cipher()
        try:
            return json.loads(cipher.decrypt(COOKIE_FILE.read_bytes()).decode("utf-8"))
        except Exception:
            pass
    if env_cookie:
        cookies = parse_cookie_string(env_cookie)
        if cookies:
            return cookies
    return None


def _get_current_uid(session):
    try:
        r = session.get("https://weibo.com/ajax/profile/info", timeout=10)
        if r.status_code == 200:
            user = r.json().get("data", {}).get("user", {})
            uid = user.get("idstr") or user.get("id")
            if uid:
                return str(uid)
    except Exception:
        pass
    try:
        r = session.get("https://m.weibo.cn/api/config", timeout=10)
        if r.status_code == 200:
            uid = r.json().get("data", {}).get("user", {}).get("id")
            if uid:
                return str(uid)
    except Exception:
        pass
    return None


def _get_screen_name_from_session(session):
    uid = _get_current_uid(session)
    if uid:
        try:
            r = session.get(f"https://weibo.com/ajax/profile/info?uid={uid}", timeout=10)
            if r.status_code == 200:
                name = r.json().get("data", {}).get("user", {}).get("screen_name")
                if name:
                    return name
        except Exception:
            pass
    try:
        r = session.get("https://m.weibo.cn/api/config", timeout=10)
        if r.status_code == 200:
            name = r.json().get("data", {}).get("user", {}).get("screen_name")
            if name:
                return name
    except Exception:
        pass
    return None


def get_requests_session(cookies):
    s = requests.Session()
    for c in cookies or []:
        domain = c.get("domain", "")
        s.cookies.set(c["name"], c["value"], domain=domain)
    s.headers.update({
        "User-Agent": UA,
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://weibo.com/",
    })
    return s


def check_cookie_status(cookies):
    """验证 Cookie 有效性，返回 (is_valid, screen_name)"""
    if not cookies:
        return False, None
    try:
        s = requests.Session()
        for c in cookies:
            s.cookies.set(c["name"], c["value"], domain=c.get("domain", ""))
        headers = {
            "User-Agent": UA,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://m.weibo.cn/",
        }
        r = s.get("https://m.weibo.cn/api/config", headers=headers, timeout=15)
        if r.status_code != 200:
            return False, None
        data = r.json()
        if not data.get("data", {}).get("login", False):
            return False, None
        screen_name = _get_screen_name_from_session(s)
        return True, screen_name or "已登录用户"
    except Exception:
        return False, None


def get_valid_cookies():
    cookies = load_cookies()
    if cookies:
        ok, _ = check_cookie_status(cookies)
        if ok:
            return cookies
    raise RuntimeError("未找到有效微博 Cookie，请在 Web 界面扫码登录或粘贴 Cookie 后再启动监控。")


# ---------------- Pure-HTTP Weibo QR Login (Zero Playwright/Chromium) ----------------

def _parse_jsonp(text: str) -> dict:
    m = re.search(r"\((\{.*\})\)", text, re.S)
    if not m:
        return json.loads(text)
    return json.loads(m.group(1))


class WeiboQRLoginSession:
    """无头环境纯 HTTP 微博扫码登录会话"""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": UA,
            "Referer": "https://weibo.com/",
        })
        self.qrid = None
        self.created_at = 0.0

    def create_qr(self) -> dict:
        cb = f"STK_{int(time.time() * 1000)}"
        url = f"https://login.sina.com.cn/sso/qrcode/image?entry=weibo&size=200&callback={cb}"
        r = self.session.get(url, timeout=15)
        data = _parse_jsonp(r.text)
        if data.get("retcode") != 20000000:
            raise RuntimeError(f"获取二维码失败: {data.get('msg', '未知错误')}")
        self.qrid = data["data"]["qrid"]
        self.created_at = time.time()
        img_url = data["data"]["image"]
        if img_url.startswith("//"):
            img_url = "https:" + img_url

        # Proxy QR image as base64 data URI to avoid browser Referer/CORS blocking
        img_resp = self.session.get(img_url, timeout=15)
        b64 = base64.b64encode(img_resp.content).decode("ascii")
        content_type = img_resp.headers.get("Content-Type", "image/png").split(";")[0]
        return {
            "qrid": self.qrid,
            "image_data_uri": f"data:{content_type};base64,{b64}",
        }

    def check_status(self) -> dict:
        if not self.qrid:
            return {"status": "expired", "message": "二维码未初始化"}
        cb = f"STK_{int(time.time() * 1000)}"
        url = f"https://login.sina.com.cn/sso/qrcode/check?entry=weibo&qrid={self.qrid}&callback={cb}"
        r = self.session.get(url, timeout=15)
        data = _parse_jsonp(r.text)
        code = data.get("retcode")

        if code == 50114001:
            return {"status": "waiting", "message": "请使用微博 App 扫描二维码"}
        if code == 50114002:
            return {"status": "scanned", "message": "已扫码，请在手机上点击确认登录"}
        if code == 50114003:
            return {"status": "expired", "message": "二维码已过期，请刷新"}
        if code == 20000000:
            alt = data.get("data", {}).get("alt")
            if not alt:
                return {"status": "error", "message": "未获取到登录票据 alt"}
            cookies, screen_name = self._complete_login(alt)
            return {
                "status": "success",
                "message": f"登录成功 ({screen_name})",
                "screen_name": screen_name,
                "cookie_count": len(cookies),
            }
        return {"status": "error", "message": data.get("msg") or f"状态码 {code}"}

    def _complete_login(self, alt: str):
        cb = f"STK_{int(time.time() * 1000)}"
        login_url = (
            f"https://login.sina.com.cn/sso/login.php?entry=weibo&returntype=TEXT"
            f"&crossdomain=1&cdult=3&domain=weibo.com&alt={alt}&savestate=30&callback={cb}"
        )
        r = self.session.get(login_url, timeout=15)
        data = _parse_jsonp(r.text)
        for cross_url in data.get("crossDomainUrlList") or []:
            try:
                self.session.get(cross_url, timeout=10)
            except Exception:
                pass
        # Touch both weibo.com and m.weibo.cn to populate domain cookies
        for touch in ("https://weibo.com/", "https://m.weibo.cn/api/config"):
            try:
                self.session.get(touch, timeout=10)
            except Exception:
                pass

        cookies = []
        for c in self.session.cookies:
            cookies.append({
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
            })
        valid, screen_name = check_cookie_status(cookies)
        if not valid:
            raise RuntimeError("扫码已完成，但 Cookie 验证未通过，请重试")
        save_cookies(cookies)
        return cookies, screen_name or "已登录用户"
