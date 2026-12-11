import requests
from datetime import datetime, timedelta, timezone
import logging
import time

logger = logging.getLogger(__name__)

def parse_weibo_time(time_str):
    if not time_str:
        logger.warning("时间字符串为空，使用当前时间代替")
        return datetime.now(timezone.utc)
    formats = [
        '%a %b %d %H:%M:%S %z %Y',
        '%a %b %d %H:%M:%S %z %Y',
        '%a %b  %d %H:%M:%S %z %Y',
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(time_str, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
            return dt
        except ValueError:
            continue
    logger.warning(f"无法解析时间字符串: {time_str}，使用当前时间代替")
    return datetime.now(timezone.utc)


def get_live_info(uid, session):
    url = f"https://weibo.com/ajax/statuses/mymblog?uid={uid}&page=1&feature=0"
    try:
        resp = session.get(url, timeout=15)
        if resp.status_code in (403, 418, 429):
            return {'is_live': False, 'rate_limited': True, 'http_status': resp.status_code}
        if resp.status_code != 200:
            return {'is_live': False, 'http_status': resp.status_code}
        data = resp.json()
        if data.get('ok') != 1 or 'data' not in data:
            return {'is_live': False, 'rate_limited': data.get('ok') == -100, 'http_status': resp.status_code}
        list_data = data['data'].get('list', [])
        if not list_data:
            return {'is_live': False}

        for item in list_data:
            page_info = item.get('page_info')
            if not page_info:
                continue
            if page_info.get('object_type') != 'live':
                continue
            media = page_info.get('media_info', {})
            live_status = media.get('live_status', 0)
            if live_status not in (1, 2):
                continue
            live_id = media.get('live_id')
            live_url = (
                media.get('live_origin_url') or
                media.get('live_hd') or
                media.get('live_ld')
            )
            if not live_url and live_id:
                try:
                    r_live = session.get(f'https://weibo.com/l/pc/anchor/live?live_id={live_id}', timeout=10)
                    if r_live.status_code == 200:
                        d_live = r_live.json()
                        pull = d_live.get('data', {}).get('item', {}).get('stream_info', {}).get('pull', {})
                        live_url = pull.get('live_origin_hls_url') or pull.get('live_origin_flv_url')
                except Exception:
                    pass
            if not live_url:
                live_url = media.get('stream_url')
            if live_url:
                # 提取开播时间戳
                live_start_timestamp = media.get('live_start_time', 0)  # 秒级时间戳
                return {
                    'is_live': True,
                    'm3u8': live_url,
                    'object_id': page_info.get('object_id'),
                    'live_id': live_id,
                    'status_id': item.get('idstr') or item.get('id'),
                    'live_start_timestamp': live_start_timestamp,
                }
        return {'is_live': False}
    except Exception as e:
        logger.error(f"获取直播状态异常: {e}")
        return {'is_live': False}


def get_replay_url_by_live_id(live_id, session, max_retries=5, retry_delay=10):
    for attempt in range(max_retries):
        try:
            url = f'https://weibo.com/l/pc/anchor/live?live_id={live_id}'
            resp = session.get(url, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                if data.get('error_code') == 0 and data.get('result'):
                    stream_info = data['data']['item'].get('stream_info', {})
                    replay = stream_info.get('replay_url', {})
                    replay_url = replay.get('ld') or replay.get('hd') or replay.get('origin')
                    if replay_url:
                        return replay_url
            if attempt < max_retries - 1:
                print(f"    通过 live_id 获取回放未就绪，{retry_delay}秒后重试 ({attempt+1}/{max_retries})...")
                time.sleep(retry_delay)
        except Exception as e:
            logger.error(f"live_id 查询回放异常: {e}")
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
    return None


def get_replay_url_by_status_id(status_id, session, max_retries=5, retry_delay=10):
    for attempt in range(max_retries):
        try:
            url = f"https://weibo.com/ajax/statuses/show?id={status_id}"
            resp = session.get(url, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                if data.get('ok') == 1:
                    page_info = data.get('page_info', {})
                    obj_type = page_info.get('object_type')
                    media = page_info.get('media_info', {})
                    replay_url = None
                    if obj_type == 'live':
                        replay_url = media.get('replay_ld') or media.get('replay_hd')
                    elif obj_type == 'video':
                        replay_url = (media.get('stream_url') or
                                      media.get('stream_url_hd') or
                                      media.get('mp4_hd_url') or
                                      media.get('mp4_sd_url') or
                                      media.get('h265_mp4_hd') or
                                      media.get('mp4_720p_mp4'))
                    if replay_url:
                        return replay_url
            if attempt < max_retries - 1:
                print(f"    通过 status_id 获取回放未就绪，{retry_delay}秒后重试 ({attempt+1}/{max_retries})...")
                time.sleep(retry_delay)
        except Exception as e:
            logger.error(f"status_id 查询回放异常: {e}")
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
    return None


def get_replay_url_from_mblog(uid, session, max_retries=5, retry_delay=10):
    for attempt in range(max_retries):
        try:
            url = f"https://weibo.com/ajax/statuses/mymblog?uid={uid}&page=1&feature=0"
            resp = session.get(url, timeout=15)
            data = resp.json()
            if data.get('ok') == 1 and 'data' in data:
                list_data = data['data'].get('list', [])
                for item in list_data[:10]:
                    page_info = item.get('page_info', {})
                    obj_type = page_info.get('object_type')
                    if obj_type not in ('live', 'video'):
                        continue
                    media = page_info.get('media_info', {})
                    replay_url = None
                    if obj_type == 'live':
                        replay_url = media.get('replay_ld') or media.get('replay_hd')
                    elif obj_type == 'video':
                        replay_url = (media.get('stream_url') or
                                      media.get('stream_url_hd') or
                                      media.get('mp4_hd_url') or
                                      media.get('mp4_sd_url') or
                                      media.get('h265_mp4_hd') or
                                      media.get('mp4_720p_mp4'))
                    if replay_url:
                        return replay_url
            if attempt < max_retries - 1:
                print(f"    mymblog 搜索未找到回放，{retry_delay}秒后重试 ({attempt+1}/{max_retries})...")
                time.sleep(retry_delay)
        except Exception as e:
            logger.error(f"mymblog 搜索回放异常: {e}")
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
    return None


def get_recent_live_replays(uid, session, hours=24):
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    replays = []
    page = 1
    found_old = False
    while page <= 10:
        url = f"https://weibo.com/ajax/statuses/mymblog?uid={uid}&page={page}&feature=0"
        try:
            resp = session.get(url, timeout=15)
            data = resp.json()
        except Exception as e:
            logger.error(f"获取用户微博失败 (page={page}): {e}")
            break
        if data.get('ok') != 1 or 'data' not in data:
            break
        list_data = data['data'].get('list', [])
        if not list_data:
            break
        for status in list_data:
            created_str = status.get('created_at')
            created = parse_weibo_time(created_str)
            if created < cutoff:
                found_old = True
                continue
            page_info = status.get('page_info')
            if not page_info:
                continue
            obj_type = page_info.get('object_type')
            if obj_type not in ('live', 'video'):
                continue
            media = page_info.get('media_info', {})
            replay_url = None
            if obj_type == 'live':
                replay_url = media.get('replay_ld') or media.get('replay_hd')
            elif obj_type == 'video':
                replay_url = (media.get('stream_url') or
                              media.get('stream_url_hd') or
                              media.get('mp4_hd_url') or
                              media.get('mp4_sd_url') or
                              media.get('h265_mp4_hd') or
                              media.get('mp4_720p_mp4'))
            if replay_url:
                replays.append({
                    'status_id': status.get('idstr') or status.get('id'),
                    'object_id': page_info.get('object_id'),
                    'live_id': media.get('live_id'),
                    'created_at': created_str,
                    'replay_url': replay_url,
                })
        if found_old:
            if list_data and parse_weibo_time(list_data[0].get('created_at')) < cutoff:
                break
        page += 1
    return replays


def get_user_nickname(uid, session):
    try:
        resp = session.get('https://weibo.com/ajax/profile/info?uid=' + uid, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if 'data' in data and 'user' in data['data']:
                return data['data']['user'].get('screen_name', uid)
    except:
        pass
    return uid


def check_following(uid, session):
    try:
        resp = session.get('https://weibo.com/ajax/profile/info?uid=' + uid, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if 'data' in data and 'user' in data['data']:
                return data['data']['user'].get('following', False)
        return None
    except:
        return None