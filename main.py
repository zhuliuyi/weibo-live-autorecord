import asyncio
import os
import random
import re
import shutil
import sys
import yaml
import time
from pathlib import Path
from datetime import datetime
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from cookie_manager import (
    get_valid_cookies,
    save_cookies,
    get_requests_session,
    check_cookie_status,
)
from live_api import (
    get_live_info,
    get_replay_url_from_mblog,
    get_replay_url_by_status_id,
    get_replay_url_by_live_id,
    get_recent_live_replays,
    get_user_nickname,
    check_following,
    parse_weibo_time,
)
from recorder import record_stream, stop_recording
from notifier import (
    send_dingtalk_text,
    send_feishu_text,
    send_email,
)


def get_app_dir() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def sanitize_filename(name: str) -> str:
    sanitized = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(name)).strip(' .')
    return sanitized or 'unknown'


def configure_console():
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, 'reconfigure'):
            try:
                stream.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
            except Exception:
                pass


class WeiboMonitor:
    def __init__(
        self,
        config_path='config.yaml',
        on_log=None,
        on_uid_update=None,
        on_event=None,
        on_account_update=None,
    ):
        self.config_path = str(config_path)
        with open(self.config_path, 'r', encoding='utf-8') as f:
            self.config = yaml.safe_load(f) or {}

        self.on_log = on_log
        self.on_uid_update = on_uid_update
        self.on_event = on_event
        self.on_account_update = on_account_update

        self.uids = [str(uid).strip() for uid in (self.config.get('uids') or []) if str(uid).strip()]
        self.monitor_interval = int(self.config.get('monitor_interval', 30))
        self.live_check_interval = int(self.config.get('live_check_interval', 15))
        self.data_dir = Path(os.environ.get('DATA_DIR', Path(self.config_path).resolve().parent))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        default_rec = os.environ.get('RECORD_DIR', './recordings')
        self.record_dir = Path(self.config.get('record_dir', default_rec))
        self.record_live = bool(self.config.get('record_live', True))
        self.record_format = str(self.config.get('record_format', 'flv')).lower().lstrip('.')
        if self.record_format not in ('flv', 'mp4'):
            self.record_format = 'flv'
        self.download_replay = bool(self.config.get('download_replay', True))
        self.jitter_enabled = bool(self.config.get('jitter_enabled', True))
        self.backoff_enabled = bool(self.config.get('backoff_enabled', True))

        self.cookies = None
        self.recording_processes = {}
        self.sessions = {}
        self.nicknames = {}
        self.following_map = {}
        self.uid_states = {}
        self.scheduler = AsyncIOScheduler()
        self.notify_cfg = self.config.get('notify', {}) or {}

        self._stop_event = None
        self._loop = None
        self._uid_tasks = {}

    def _log(self, message: str):
        if self.on_log:
            try:
                self.on_log(message)
                return
            except Exception:
                pass
        print(message, flush=True)

    def _emit_uid_update(self, uid: str, **kwargs):
        state = self.uid_states.setdefault(uid, {
            'uid': uid,
            'nickname': self.nicknames.get(uid, uid),
            'following': self.following_map.get(uid),
            'status': '准备中',
            'output': '',
            'live_id': '',
            'last_check': '',
        })
        state.update(kwargs)
        if 'nickname' not in kwargs and uid in self.nicknames:
            state['nickname'] = self.nicknames[uid]
        if 'following' not in kwargs and uid in self.following_map:
            state['following'] = self.following_map[uid]
        if self.on_uid_update:
            try:
                self.on_uid_update(uid, dict(state))
            except Exception:
                pass

    def _emit_event(self, event_type: str, title: str, message: str):
        if self.on_event:
            try:
                self.on_event(event_type, title, message)
            except Exception:
                pass

    def _calc_sleep(self, base_seconds: float, backoff_level: int = 0) -> float:
        delay = float(max(3, base_seconds))
        if self.backoff_enabled and backoff_level > 0:
            delay = min(300.0, delay * (2 ** min(backoff_level, 4)))
        if self.jitter_enabled:
            delay = delay * random.uniform(0.85, 1.25)
        return max(2.0, delay)

    async def _sleep_or_stop(self, seconds: float) -> bool:
        if not self._stop_event:
            await asyncio.sleep(seconds)
            return False
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    def request_stop(self):
        if self._loop and self._stop_event and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop_event.set)

    def stop_all_recordings(self):
        for uid, proc_info in list(self.recording_processes.items()):
            if proc_info and proc_info.get('proc'):
                self._log(f"[{self.nicknames.get(uid, uid)}({uid})] 正在优雅停止录制进程...")
                stop_recording(proc_info['proc'])
            self.recording_processes.pop(uid, None)
            self._emit_uid_update(uid, status='已停止', output='')

    async def update_cookies(self):
        self._log("执行定时Cookie状态检查...")
        try:
            self.cookies = await asyncio.to_thread(get_valid_cookies)
            valid, screen_name = await asyncio.to_thread(check_cookie_status, self.cookies)
            if self.on_account_update:
                try:
                    self.on_account_update(valid, screen_name)
                except Exception:
                    pass
            for uid in self.sessions:
                self.sessions[uid] = get_requests_session(self.cookies)
            save_cookies(self.cookies)
        except Exception as e:
            self._log(f"⚠️ Cookie 已失效，请在 Web 界面重新扫码登录: {e}")
            self._notify("⚠️ 微博直播录制 Cookie 已失效，请打开 Web 管理页面重新扫码登录！")
            if self.on_account_update:
                try:
                    self.on_account_update(False, None)
                except Exception:
                    pass

    def _notify(self, content):
        ding = self.notify_cfg.get('dingtalk', {})
        feishu = self.notify_cfg.get('feishu', {})
        if ding.get('enabled'):
            asyncio.ensure_future(
                asyncio.to_thread(
                    send_dingtalk_text,
                    ding['webhook_url'],
                    ding.get('secret', ''),
                    content,
                )
            )
        if feishu.get('enabled'):
            asyncio.ensure_future(
                asyncio.to_thread(
                    send_feishu_text,
                    feishu['webhook_url'],
                    feishu.get('secret', ''),
                    content,
                )
            )

    def _notify_email_replay(self, subject, body):
        email_cfg = self.notify_cfg.get('email', {})
        if email_cfg.get('enabled'):
            asyncio.ensure_future(
                asyncio.to_thread(
                    send_email,
                    email_cfg['smtp_server'],
                    email_cfg['smtp_port'],
                    email_cfg['username'],
                    email_cfg['password'],
                    email_cfg['to_addr'],
                    subject,
                    body,
                )
            )

    def _download_replay_sync(self, replay_url, output, cookie_str=''):
        proc = record_stream(
            replay_url,
            output,
            cookie_header=cookie_str,
            referer='https://weibo.com',
        )
        proc.wait()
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

        path = Path(output)
        if path.exists():
            size_mb = path.stat().st_size / (1024 * 1024)
            self._log(f"    [下载完成] 文件大小: {size_mb:.2f} MB")
            if path.stat().st_size < 10 * 1024:
                try:
                    with open(proc._log_path, 'r', encoding='utf-8', errors='replace') as f:
                        lines = f.readlines()
                        self._log("    FFmpeg 错误日志（最后5行）:")
                        for line in lines[-5:]:
                            self._log(f"    {line.strip()}")
                except Exception:
                    pass
                return False, "文件过小(可能请求被拒或流已过期)"
            return True, None
        else:
            self._log("    [下载失败] 文件未生成，查看 FFmpeg 日志：")
            try:
                with open(proc._log_path, 'r', encoding='utf-8', errors='replace') as f:
                    lines = f.readlines()
                    for line in lines[-10:]:
                        self._log(f"    {line.strip()}")
            except Exception:
                pass
            return False, "文件未生成"

    async def _async_download_and_notify(
        self, replay_url, output, cookie_str, uid, nickname, live_id
    ):
        self._emit_uid_update(uid, status='下载回放中', output=str(output))
        success, reason = await asyncio.to_thread(
            self._download_replay_sync, replay_url, output, cookie_str
        )
        if success:
            self._log(f"[{nickname}({uid})] 回放已保存至 {output}")
            replay_msg = (
                f"【回放通知】\n"
                f"博主：{nickname}(UID:{uid})\n"
                f"直播ID：{live_id}\n"
                f"回放地址：{replay_url}\n"
                f"已保存至：{output}"
            )
            self._notify(replay_msg)
            self._notify_email_replay(f"微博直播回放 - {nickname}", replay_msg)
            self._emit_event('replay_done', '回放下载完成', f'{nickname} 的回放已保存')
        else:
            fail_msg = f"【回放下载失败】\n博主：{nickname}(UID:{uid})\n直播ID：{live_id}\n原因：{reason}"
            self._notify(fail_msg)
            self._log(f"[{nickname}({uid})] 回放下载失败: {reason}")
        if uid not in self.recording_processes:
            self._emit_uid_update(uid, status='监控中(未开播)', output='')

    async def _init_uid(self, uid: str):
        self.sessions[uid] = get_requests_session(self.cookies)
        nickname = await asyncio.to_thread(get_user_nickname, uid, self.sessions[uid])
        self.nicknames[uid] = nickname
        following = await asyncio.to_thread(check_following, uid, self.sessions[uid])
        self.following_map[uid] = following
        self._emit_uid_update(uid, nickname=nickname, following=following, status='监控中(未开播)')
        if following is True:
            self._log(f"[{nickname}({uid})] 已就绪 | 关注状态: 已关注 ✓")
        elif following is False:
            self._log(f"[{nickname}({uid})] 已就绪 | ⚠️ 未关注！无法检测粉丝可见直播，请手动关注！")
            self._notify(f"⚠️ 博主 {nickname}({uid}) 未被监控账号关注，无法检测粉丝可见直播，请手动关注！")
        else:
            self._log(f"[{nickname}({uid})] 已就绪 | 关注状态: 无法获取")

    def _record_live_info(self, uid, nickname, live_id, start_timestamp):
        """将 live_id 和开播时间记录到 live_records.txt"""
        try:
            if start_timestamp:
                start_dt = datetime.fromtimestamp(start_timestamp)
                start_str = start_dt.strftime('%Y-%m-%d %H:%M:%S')
            else:
                start_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            record = f"{datetime.now().isoformat()} | UID:{uid} | {nickname} | live_id:{live_id} | start_time:{start_str}\n"
            with open(self.data_dir / "live_records.txt", "a", encoding="utf-8") as f:
                f.write(record)
            self._log(f"[{nickname}({uid})] 直播记录已保存")
        except Exception as e:
            self._log(f"[{nickname}({uid})] 记录直播信息失败: {e}")

    async def handle_live_end(self, uid):
        proc_info = self.recording_processes.pop(uid, None)
        if proc_info and proc_info.get('proc'):
            await asyncio.to_thread(stop_recording, proc_info['proc'])

        nickname = self.nicknames.get(uid, uid)
        info = proc_info['info'] if proc_info else {}
        live_id = info.get('live_id', '未知')
        start_time = proc_info.get('start_time') if proc_info else None
        end_time = datetime.now()
        output_path = proc_info.get('output') if proc_info else None

        self._emit_uid_update(uid, status='获取回放中', output='')

        start_str = start_time.strftime('%Y-%m-%d %H:%M:%S') if start_time else '未知'
        end_str = end_time.strftime('%Y-%m-%d %H:%M:%S')
        down_msg = (
            f"【下播通知】\n"
            f"博主：{nickname}(UID:{uid})\n"
            f"直播ID：{live_id}\n"
            f"开播时间：{start_str}\n"
            f"下播时间：{end_str}"
        )
        self._notify(down_msg)
        self._emit_event('live_end', '博主已下播', f'{nickname} 已结束直播')
        self._log(f"[{nickname}({uid})] 录制已停止，下播通知已发送")

        session = self.sessions.get(uid)
        replay_url = None
        if session and self.config.get('enable_replay', True):
            if live_id:
                self._log(f"[{nickname}({uid})] 尝试通过 live_id 接口获取回放...")
                replay_url = await asyncio.to_thread(
                    get_replay_url_by_live_id, live_id, session
                )
            status_id = info.get('status_id')
            if not replay_url and status_id:
                self._log(f"[{nickname}({uid})] 尝试通过 status_id 获取回放...")
                replay_url = await asyncio.to_thread(
                    get_replay_url_by_status_id, status_id, session
                )
            if not replay_url:
                self._log(f"[{nickname}({uid})] 降级为 mymblog 列表搜索回放...")
                replay_url = await asyncio.to_thread(
                    get_replay_url_from_mblog, uid, session
                )

            if replay_url:
                self._log(f"[{nickname}({uid})] 获取到回放地址: {replay_url}")
                save_raw = Path(self.config.get('replay_save_list', 'replay_urls.txt'))
                save_path = save_raw if save_raw.is_absolute() else (self.data_dir / save_raw)
                with open(save_path, 'a', encoding='utf-8') as f:
                    f.write(f"{datetime.now().isoformat()} | UID:{uid} | {status_id} | {replay_url}\n")
                self._log(f"[{nickname}({uid})] 回放地址已保存至 {save_path}")

                if self.download_replay:
                    time_label = start_time.strftime('%Y-%m-%d_%H-%M') if start_time else datetime.now().strftime('%Y-%m-%d_%H-%M')
                    safe_nickname = sanitize_filename(nickname)
                    file_name = f"[Replay]{safe_nickname}_{time_label}.mp4"
                    output = self.record_dir / uid / file_name
                    cookie_str = '; '.join([f"{c['name']}={c['value']}" for c in self.cookies])
                    asyncio.create_task(
                        self._async_download_and_notify(
                            replay_url, output, cookie_str, uid, nickname, live_id
                        )
                    )
                    return
                else:
                    replay_msg = (
                        f"【回放通知】\n"
                        f"博主：{nickname}(UID:{uid})\n"
                        f"直播ID：{live_id}\n"
                        f"回放地址：{replay_url}\n"
                        f"(已记录到 {save_path})"
                    )
                    self._notify(replay_msg)
                    self._notify_email_replay(f"微博直播回放 - {nickname}", replay_msg)
            else:
                fail_msg = f"【回放获取失败】\n博主：{nickname}(UID:{uid})\n直播ID：{live_id}\n可能已被博主删除或回放暂未生成"
                self._notify(fail_msg)
                self._log(f"[{nickname}({uid})] 未能获取回放地址（已尝试所有方法）")

        self._emit_uid_update(uid, status='监控中(未开播)', output='')

    async def check_recent_replays(self):
        for uid in list(self.uids):
            if self._stop_event and self._stop_event.is_set():
                return
            session = self.sessions.get(uid)
            if not session:
                continue
            nickname = self.nicknames.get(uid, uid)
            replays = await asyncio.to_thread(get_recent_live_replays, uid, session, 24)
            if not replays:
                self._log(f"[{nickname}({uid})] 24小时内无直播微博")
                continue
            self._log(f"[{nickname}({uid})] 发现 {len(replays)} 条近期直播，正在获取回放地址...")
            for rep in replays:
                live_id = rep.get('live_id', '未知')
                replay_url = rep.get('replay_url')

                if not replay_url:
                    if live_id:
                        replay_url = await asyncio.to_thread(get_replay_url_by_live_id, live_id, session)
                    if not replay_url and rep.get('status_id'):
                        replay_url = await asyncio.to_thread(get_replay_url_by_status_id, rep['status_id'], session)
                    if not replay_url:
                        replay_url = await asyncio.to_thread(get_replay_url_from_mblog, uid, session)

                if not replay_url:
                    self._log(f"[{nickname}({uid})] 微博 {rep['status_id']} 回放获取失败（可能已删除）")
                    continue

                created_str = rep.get('created_at', '')
                try:
                    dt = parse_weibo_time(created_str)
                    time_label = dt.strftime('%Y-%m-%d_%H-%M')
                except Exception:
                    time_label = datetime.now().strftime('%Y-%m-%d_%H-%M')

                self._log(f"[{nickname}({uid})] 回放地址: {replay_url}")

                if self.download_replay:
                    safe_nickname = sanitize_filename(nickname)
                    file_name = f"[Replay]{safe_nickname}_{time_label}.mp4"
                    output = self.record_dir / uid / file_name
                    cookie_str = '; '.join([f"{c['name']}={c['value']}" for c in self.cookies])
                    asyncio.create_task(
                        self._async_download_and_notify(
                            replay_url, output, cookie_str, uid, nickname, live_id
                        )
                    )
                else:
                    save_raw = Path(self.config.get('replay_save_list', 'replay_urls.txt'))
                    save_path = save_raw if save_raw.is_absolute() else (self.data_dir / save_raw)
                    with open(save_path, 'a', encoding='utf-8') as f:
                        f.write(f"{datetime.now().isoformat()} | UID:{uid} | {rep['status_id']} | {replay_url}\n")
                    self._log(f"[{nickname}({uid})] 回放地址已记录到 {save_path}")

    async def monitor_uid(self, uid):
        session = self.sessions[uid]
        recording_active = False
        heartbeat_counter = 0
        backoff_level = 0
        nickname = self.nicknames.get(uid, uid)

        while not (self._stop_event and self._stop_event.is_set()):
            try:
                live_info = await asyncio.to_thread(get_live_info, uid, session)
                now_str = datetime.now().strftime('%H:%M:%S')

                if live_info.get('rate_limited'):
                    backoff_level += 1
                    wait_s = self._calc_sleep(self.monitor_interval, backoff_level)
                    self._log(
                        f"[{nickname}({uid})] ⚠️ 检测到接口限流/风控 (HTTP {live_info.get('http_status', '?')})，"
                        f"自动退避等待 {wait_s:.0f} 秒..."
                    )
                    self._emit_uid_update(uid, status='风控退避中', last_check=now_str)
                    if await self._sleep_or_stop(wait_s):
                        break
                    continue

                if backoff_level > 0:
                    backoff_level = 0

                if live_info['is_live']:
                    if not recording_active:
                        live_id = live_info.get('live_id', '未知')
                        start_timestamp = live_info.get('live_start_timestamp', 0)

                        self._record_live_info(uid, nickname, live_id, start_timestamp)

                        if self.record_live:
                            m3u8 = live_info['m3u8']
                            if not m3u8:
                                self._log(f"[{nickname}({uid})] 检测到直播但未获取到直播流地址，跳过录制")
                                self._notify(
                                    f"【直播流获取失败】\n"
                                    f"博主：{nickname}(UID:{uid})\n"
                                    f"直播ID：{live_id}\n"
                                    f"未能获取直播流地址"
                                )
                            else:
                                start_time = datetime.now()
                                time_label = start_time.strftime('%Y-%m-%d_%H-%M')
                                safe_nickname = sanitize_filename(nickname)
                                file_name = f"[Live]{safe_nickname}_{time_label}.{self.record_format}"
                                output = self.record_dir / uid / file_name
                                cookie_str = '; '.join([f"{c['name']}={c['value']}" for c in self.cookies])
                                proc = record_stream(m3u8, output, cookie_str, referer='https://weibo.com')
                                self.recording_processes[uid] = {
                                    'proc': proc,
                                    'info': {
                                        'object_id': live_info.get('object_id'),
                                        'live_id': live_id,
                                        'status_id': live_info.get('status_id'),
                                    },
                                    'start_time': start_time,
                                    'output': output,
                                }
                                start_str = start_time.strftime('%Y-%m-%d %H:%M:%S')
                                live_msg = (
                                    f"【开播通知】\n"
                                    f"博主：{nickname}(UID:{uid})\n"
                                    f"直播ID：{live_id}\n"
                                    f"开播时间：{start_str}\n"
                                    f"直播地址：{m3u8}"
                                )
                                self._notify(live_msg)
                                self._emit_event('live_start', '博主开播 - 开始录制', f'{nickname} 已开播，正在录制 ({self.record_format.upper()})')
                                self._emit_uid_update(
                                    uid,
                                    status='录制中',
                                    output=str(output),
                                    live_id=str(live_id),
                                    last_check=now_str,
                                )
                                self._log(f"[{nickname}({uid})] 开播通知已发送，开始录制 -> {output}")
                        else:
                            self._log(f"[{nickname}({uid})] 检测到直播，不录制（record_live=false）")
                            live_msg = (
                                f"【开播通知】\n"
                                f"博主：{nickname}(UID:{uid})\n"
                                f"直播ID：{live_id}\n"
                                f"开播时间：{datetime.fromtimestamp(start_timestamp).strftime('%Y-%m-%d %H:%M:%S') if start_timestamp else '未知'}"
                            )
                            self._notify(live_msg)
                            self._emit_event('live_start', '博主开播', f'{nickname} 已开播（仅提醒未开启录制）')
                            self.recording_processes[uid] = {
                                'proc': None,
                                'info': {
                                    'live_id': live_id,
                                    'status_id': live_info.get('status_id'),
                                },
                                'start_time': datetime.fromtimestamp(start_timestamp) if start_timestamp else datetime.now(),
                            }
                            self._emit_uid_update(uid, status='直播中(未录制)', live_id=str(live_id), last_check=now_str)
                        recording_active = True
                    else:
                        if self.record_live:
                            proc_info = self.recording_processes.get(uid)
                            if proc_info and proc_info['proc'] and proc_info['proc'].poll() is not None:
                                live_id = proc_info['info'].get('live_id', '未知')
                                start_time = proc_info.get('start_time')
                                start_str = start_time.strftime('%Y-%m-%d %H:%M:%S') if start_time else '未知'
                                error_msg = (
                                    f"【录制异常】\n"
                                    f"博主：{nickname}(UID:{uid})\n"
                                    f"直播ID：{live_id}\n"
                                    f"开播时间：{start_str}\n"
                                    f"录制进程意外退出，请检查"
                                )
                                self._notify(error_msg)
                                self._log(f"[{nickname}({uid})] 录制进程异常退出，发送告警")
                                self._emit_uid_update(uid, status='录制异常退出', last_check=now_str)
                            else:
                                self._emit_uid_update(uid, status='录制中', last_check=now_str)
                        else:
                            self._emit_uid_update(uid, status='直播中(未录制)', last_check=now_str)

                    if await self._sleep_or_stop(self._calc_sleep(self.live_check_interval)):
                        break
                else:
                    if recording_active:
                        self._log(f"[{nickname}({uid})] 检测到下播 (接口状态码变化)")
                        await self.handle_live_end(uid)
                        recording_active = False
                    else:
                        self._emit_uid_update(uid, status='监控中(未开播)', last_check=now_str)
                    heartbeat_counter += 1
                    if heartbeat_counter % 10 == 0:
                        self._log(f"[{nickname}({uid})] 监控运行中（未开播）")
                    if await self._sleep_or_stop(self._calc_sleep(self.monitor_interval)):
                        break
            except asyncio.CancelledError:
                break
            except Exception as e:
                backoff_level = min(backoff_level + 1, 4)
                wait_s = self._calc_sleep(self.monitor_interval, backoff_level)
                self._log(f"[{nickname}({uid})] 监控异常: {e}（{wait_s:.0f}秒后重试）")
                self._emit_uid_update(uid, status='网络异常重试中', last_check=datetime.now().strftime('%H:%M:%S'))
                if await self._sleep_or_stop(wait_s):
                    break

    async def _add_uid_async(self, uid: str):
        uid = str(uid).strip()
        if not uid or uid in self._uid_tasks:
            return
        if uid not in self.uids:
            self.uids.append(uid)
        await self._init_uid(uid)
        self._uid_tasks[uid] = asyncio.create_task(self.monitor_uid(uid))

    async def _remove_uid_async(self, uid: str):
        uid = str(uid).strip()
        task = self._uid_tasks.pop(uid, None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        proc_info = self.recording_processes.pop(uid, None)
        if proc_info and proc_info.get('proc'):
            await asyncio.to_thread(stop_recording, proc_info['proc'])
        if uid in self.uids:
            self.uids.remove(uid)
        self.sessions.pop(uid, None)
        self._log(f"[{self.nicknames.get(uid, uid)}({uid})] 已从实时监控移除")

    def add_uid_runtime(self, uid: str):
        if self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(self._add_uid_async(uid), self._loop)

    def remove_uid_runtime(self, uid: str):
        if self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(self._remove_uid_async(uid), self._loop)

    async def run(self):
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._uid_tasks = {}

        try:
            self._log("正在初始化Cookie...")
            self.cookies = await asyncio.to_thread(get_valid_cookies)
            valid, screen_name = await asyncio.to_thread(check_cookie_status, self.cookies)
            if self.on_account_update:
                try:
                    self.on_account_update(valid, screen_name)
                except Exception:
                    pass
            self._log("Cookie就绪")

            if self._stop_event.is_set():
                return

            self._log("\n========== 初始化博主与关注状态 ==========")
            for uid in list(self.uids):
                if self._stop_event.is_set():
                    return
                await self._init_uid(uid)
            self._log("==========================================\n")

            self.scheduler = AsyncIOScheduler()
            self.scheduler.add_job(
                self.update_cookies,
                'interval',
                days=self.config.get('cookie_refresh_days', 6),
            )
            self.scheduler.start()
            self._log(
                f"开始监控 {len(self.uids)} 个博主 | 未开播间隔 {self.monitor_interval}s | "
                f"直播中间隔 {self.live_check_interval}s | 随机抖动: {'开' if self.jitter_enabled else '关'}"
            )
            self._log(
                f"直播录制: {'开启(' + self.record_format.upper() + ')' if self.record_live else '关闭'}, "
                f"回放下载: {'开启(MP4)' if self.download_replay else '关闭'}"
            )

            if self.config.get('check_recent_live', False):
                self._log("开始启动回放检查...")
                await self.check_recent_replays()
                self._log("启动回放检查完成（后台下载中）")

            for uid in list(self.uids):
                self._uid_tasks[uid] = asyncio.create_task(self.monitor_uid(uid))

            await self._stop_event.wait()
        finally:
            for task in list(self._uid_tasks.values()):
                task.cancel()
            if self._uid_tasks:
                await asyncio.gather(*self._uid_tasks.values(), return_exceptions=True)
            self._uid_tasks.clear()
            try:
                if self.scheduler.running:
                    self.scheduler.shutdown(wait=False)
            except Exception:
                pass
            await asyncio.to_thread(self.stop_all_recordings)
            self._log("监控服务已完全停止")


if __name__ == '__main__':
    configure_console()
    app_dir = get_app_dir()
    os.chdir(app_dir)

    if '--check' in sys.argv:
        config_file = app_dir / 'config.yaml'
        ffmpeg_local = app_dir / 'ffmpeg.exe'
        ffmpeg_path = str(ffmpeg_local) if ffmpeg_local.exists() else shutil.which('ffmpeg')
        print("WeiboLiveAutoRecord OK")
        print(f"AppDir: {app_dir}")
        print(f"Config: {config_file} ({'found' if config_file.exists() else 'missing'})")
        print(f"FFmpeg: {ffmpeg_path or 'NOT FOUND'}")
        if config_file.exists():
            monitor = WeiboMonitor(str(config_file))
            print(f"Loaded {len(monitor.uids)} UID(s): {', '.join(monitor.uids)}")
        sys.exit(0)

    try:
        config_file = app_dir / 'config.yaml'
        if not config_file.exists():
            raise FileNotFoundError(f"未找到配置文件: {config_file}\n请将 config.yaml 放在程序同级目录下后重新运行。")
        monitor = WeiboMonitor(str(config_file))
        if (monitor.record_live or monitor.download_replay) and not (
            (app_dir / 'ffmpeg.exe').exists()
            or (app_dir / 'bin' / 'ffmpeg.exe').exists()
            or shutil.which('ffmpeg')
        ):
            print("⚠️ 未检测到 ffmpeg，请安装 FFmpeg 并加入系统 PATH，或将 ffmpeg.exe 放到程序同级目录。")
        asyncio.run(monitor.run())
    except KeyboardInterrupt:
        monitor.stop_all_recordings()
        print("监控已停止")
    except Exception as e:
        print(f"\n程序运行出错: {e}")
        if getattr(sys, 'frozen', False):
            try:
                input("\n按回车键退出...")
            except EOFError:
                pass
        sys.exit(1)
