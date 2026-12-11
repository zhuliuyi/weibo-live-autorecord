import hashlib
import base64
import hmac
import time
import json
import requests
import smtplib
from email.mime.text import MIMEText
from email.header import Header

# ---------- 钉钉 ----------
def send_dingtalk(webhook_url, secret, message):
    """
    发送钉钉机器人消息（支持签名）
    message: dict 符合钉钉消息格式
    """
    try:
        if secret:
            timestamp = str(round(time.time() * 1000))
            secret_enc = secret.encode('utf-8')
            string_to_sign = '{}\n{}'.format(timestamp, secret)
            string_to_sign_enc = string_to_sign.encode('utf-8')
            hmac_code = hmac.new(secret_enc, string_to_sign_enc, digestmod=hashlib.sha256).digest()
            sign = base64.b64encode(hmac_code).decode('utf-8')
            url = f"{webhook_url}&timestamp={timestamp}&sign={sign}"
        else:
            url = webhook_url
        resp = requests.post(url, json=message, timeout=10)
        return resp.json()
    except Exception as e:
        print(f"钉钉通知失败: {e}")
        return None

def send_dingtalk_text(webhook_url, secret, content):
    """发送钉钉文本消息"""
    msg = {
        "msgtype": "text",
        "text": {"content": content}
    }
    return send_dingtalk(webhook_url, secret, msg)

# ---------- 飞书 ----------
def send_feishu(webhook_url, secret, message):
    """
    发送飞书机器人消息（支持签名）
    message: dict 符合飞书消息格式
    """
    try:
        if secret:
            timestamp = int(time.time())
            string_to_sign = f"{timestamp}\n{secret}"
            hmac_code = hmac.new(string_to_sign.encode('utf-8'), digestmod=hashlib.sha256).digest()
            sign = base64.b64encode(hmac_code).decode('utf-8')
            msg_with_sign = {
                "timestamp": str(timestamp),
                "sign": sign,
                "msg_type": message.get("msg_type", "text"),
                "content": message.get("content", {})
            }
            payload = msg_with_sign
        else:
            payload = message
        resp = requests.post(webhook_url, json=payload, timeout=10)
        return resp.json()
    except Exception as e:
        print(f"飞书通知失败: {e}")
        return None

def send_feishu_text(webhook_url, secret, content):
    """发送飞书文本消息"""
    msg = {
        "msg_type": "text",
        "content": {
            "text": content
        }
    }
    return send_feishu(webhook_url, secret, msg)

# ---------- 邮件 ----------
def send_email(smtp_server, smtp_port, username, password, to_addr, subject, body):
    """发送邮件"""
    try:
        msg = MIMEText(body, 'plain', 'utf-8')
        msg['Subject'] = Header(subject, 'utf-8')
        msg['From'] = username
        msg['To'] = to_addr

        if smtp_port == 465:
            server = smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=10)
        else:
            server = smtplib.SMTP(smtp_server, smtp_port, timeout=10)
            server.starttls()
        server.login(username, password)
        server.sendmail(username, [to_addr], msg.as_string())
        server.quit()
        print("邮件发送成功")
        return True
    except Exception as e:
        print(f"邮件发送失败: {e}")
        return False