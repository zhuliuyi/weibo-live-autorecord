import shutil
import subprocess
import os
import sys
from pathlib import Path


def _find_ffmpeg():
    app_dir = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
    for candidate in (app_dir / 'ffmpeg.exe', app_dir / 'bin' / 'ffmpeg.exe'):
        if candidate.exists():
            return str(candidate)
    return shutil.which('ffmpeg') or 'ffmpeg'


def record_stream(m3u8_url, output_path, cookie_header='', referer='https://weibo.com'):
    """
    使用 FFmpeg 录制直播/回放流，返回 Popen 对象。
    cookie_header: 可选的 Cookie 字符串（回放无需登录时可为空）
    referer: 模拟浏览器 Referer，避免 CDN 拒绝请求
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # 构造 HTTP 头字符串，用 \r\n 分隔
    headers_lines = [
        f"User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        f"Referer: {referer}",
        f"Origin: https://weibo.com",
    ]
    if cookie_header:
        headers_lines.append(f"Cookie: {cookie_header}")
    headers_str = '\r\n'.join(headers_lines) + '\r\n'

    url_path = m3u8_url.split('?', 1)[0].lower()
    is_flv_output = output_path.suffix.lower() == '.flv'

    cmd = [
        _find_ffmpeg(), '-y',
        '-headers', headers_str,          # 直接传递头字符串，兼容性最好
        '-reconnect', '1',
        '-reconnect_streamed', '1',
        '-reconnect_delay_max', '5',
        '-i', m3u8_url,
        '-c', 'copy',
    ]
    if url_path.endswith('.m3u8'):
        cmd.extend(['-bsf:a', 'aac_adtstoasc'])
    if is_flv_output:
        cmd.extend(['-f', 'flv'])
    else:
        cmd.extend(['-movflags', '+frag_keyframe+empty_moov'])
    cmd.append(str(output_path))

    # 日志文件（保存 FFmpeg 输出，便于诊断）
    log_path = output_path.with_suffix('.log')
    log_fp = open(log_path, 'w', encoding='utf-8')

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=log_fp,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    )
    # 将日志文件句柄附加到进程，方便外部关闭和读取
    proc._log_fp = log_fp
    proc._log_path = log_path
    return proc


def stop_recording(proc, timeout=5):
    """优雅停止 FFmpeg 录制进程，避免 Windows 下直接强杀导致 MP4 损坏"""
    if not proc:
        return
    try:
        if proc.poll() is None:
            if proc.stdin:
                try:
                    proc.stdin.write(b'q\n')
                    proc.stdin.flush()
                except Exception:
                    pass
            try:
                proc.wait(timeout=timeout)
            except Exception:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
    finally:
        if proc.stdin:
            try:
                proc.stdin.close()
            except Exception:
                pass
        if hasattr(proc, '_log_fp'):
            try:
                proc._log_fp.close()
            except Exception:
                pass