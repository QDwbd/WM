import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

TOPLIST_ID = "3778678"
DATA_FILE = "data.json"
README_FILE = "README.md"
REQUEST_TIMEOUT_SECONDS = 10
SONG_LIMIT = 50
TG_SONG_LIMIT = 30
MAX_HISTORY_DAYS = 90
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = (1, 2)
TG_MAX_LENGTH = 4096

try:
    SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    from datetime import timezone

    SHANGHAI_TZ = timezone(timedelta(hours=8))

WIND_DIRS = [
    "北风",
    "东北风",
    "东风",
    "东南风",
    "南风",
    "西南风",
    "西风",
    "西北风",
]


def _now_shanghai():
    return datetime.now(SHANGHAI_TZ)


def _text(value, default="未知"):
    if value is None or value == "":
        return default
    return str(value)


def _celsius(value):
    if value is None or value == "":
        return "未知"
    return f"{value}°C"


def wind_direction(deg):
    if deg is None or deg == "":
        return "未知风向"
    try:
        deg = float(deg) % 360
    except (TypeError, ValueError):
        return "未知风向"
    return WIND_DIRS[round(deg / 45) % 8]


def _request_with_retry(session, method, url, **kwargs):
    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.request(
                method, url, timeout=REQUEST_TIMEOUT_SECONDS, **kwargs
            )
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            last_error = e
            logger.warning("%s %s 第 %d 次失败: %s", method, url, attempt, e)
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS[attempt - 1])
    raise last_error


def fetch_songs(session):
    url = f"https://music.163.com/api/playlist/detail?id={TOPLIST_ID}"
    try:
        resp = _request_with_retry(session, "GET", url)
        data = resp.json()
    except requests.RequestException as e:
        logger.error("fetch_songs request error: %s", e)
        return []
    except ValueError as e:
        logger.error("fetch_songs json error: %s", e)
        return []
    if not isinstance(data, dict):
        logger.error("fetch_songs: 返回不是 JSON 对象")
        return []
    result = data.get("result")
    if not isinstance(result, dict):
        logger.error("fetch_songs: result 缺失或不是对象")
        return []
    tracks = result.get("tracks")
    if not isinstance(tracks, list):
        logger.error("fetch_songs: tracks 缺失或不是列表")
        return []
    songs = []
    for track in tracks[:SONG_LIMIT]:
        if not isinstance(track, dict):
            continue
        song_id = track.get("id")
        name = _text(track.get("name"), "未知歌曲")
        artists = track.get("ar") or track.get("artists") or []
        if not isinstance(artists, list):
            artists = []
        artist = (
            " / ".join(
                str(a.get("name"))
                for a in artists
                if isinstance(a, dict) and a.get("name")
            )
            or "未知歌手"
        )
        songs.append({"id": song_id, "name": name, "artist": artist})
    return songs


def get_qweather(session, key, location):
    base = "https://k26hf28ja4.re.qweatherapi.com/v7/weather"
    common = {"location": location, "key": key, "lang": "zh"}

    now_resp = _request_with_retry(session, "GET", f"{base}/now", params=common)
    now_data = now_resp.json()
    if not isinstance(now_data, dict) or now_data.get("code") != "200":
        raise ValueError(f"QWeather now code {now_data.get('code') if isinstance(now_data, dict) else 'invalid'}")

    daily_resp = _request_with_retry(session, "GET", f"{base}/7d", params=common)
    daily_data = daily_resp.json()
    if not isinstance(daily_data, dict) or daily_data.get("code") != "200":
        raise ValueError(f"QWeather daily code {daily_data.get('code') if isinstance(daily_data, dict) else 'invalid'}")

    now = now_data.get("now")
    if not isinstance(now, dict):
        raise ValueError("QWeather now 缺失")
    daily = daily_data.get("daily") or []
    if not isinstance(daily, list):
        raise ValueError("QWeather daily 不是列表")

    temp = now.get("temp")
    feel = now.get("feelsLike")
    weather_text = _text(now.get("text"))
    wind = now.get("windSpeed")
    wind_str = f"{wind}km/h" if wind not in (None, "") else "未知"
    hum = now.get("humidity")
    pressure = now.get("pressure")

    forecast_lines = []
    for i, day in enumerate(daily[:3], start=1):
        if not isinstance(day, dict):
            continue
        temp_min = day.get("tempMin")
        temp_max = day.get("tempMax")
        temp_range = (
            f"{temp_min}-{temp_max}°C"
            if temp_min not in (None, "") and temp_max not in (None, "")
            else "未知"
        )
        forecast_lines.append(
            f"D{i} {_text(day.get('textDay'))} {temp_range}"
        )
    forecast_text = "\n".join(forecast_lines) or "暂无预报"

    return (
        f"🌤 天气：{weather_text}\n"
        f"🌡 温度：{_celsius(temp)}（体感 {_celsius(feel)}）\n"
        f"💧 湿度：{_text(hum)}%\n"
        f"🌬 风速：{wind_str} {wind_direction(now.get('wind360'))}\n"
        f"🌪 气压：{_text(pressure)}hPa\n\n"
        f"📅 未来3天\n"
        f"{forecast_text}"
    )


def get_weather(session):
    key = os.environ.get("WEATHER_API_KEY")
    location = os.environ.get("WEATHER_LOCATION")
    if not key or not location:
        logger.error("缺少天气环境变量: WEATHER_API_KEY/WEATHER_LOCATION")
        return None
    try:
        return get_qweather(session, key, location)
    except Exception as e:
        logger.error("qweather error: %s", e)
        return None


def extract_weather_from_readme(path=README_FILE):
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return None
    header = "# 🎵 网易云热歌榜\n\n"
    if header not in content:
        return None
    rest = content.split(header, 1)[1]
    marker = "<br><br>更新时间："
    if marker not in rest:
        return None
    segment = rest.split(marker, 1)[0]
    weather = html.unescape(segment.replace("<br>", "\n")).strip()
    return weather or None


def _empty_history():
    return {"songs": {}, "days": {}}


def _convert_old_history(data):
    history = _empty_history()
    for date in sorted(data.keys()):
        entries = data.get(date)
        if not isinstance(entries, list):
            continue
        day_entries = []
        for song in entries:
            if isinstance(song, dict):
                song_id = song.get("id")
                name = song.get("name") or "未知歌曲"
                artist = song.get("artist") or "未知歌手"
                if song_id is not None:
                    history["songs"][str(song_id)] = {"name": name, "artist": artist}
                    day_entries.append(song_id)
                else:
                    day_entries.append(f"title:{name} - {artist}")
            else:
                day_entries.append(f"legacy:{song}")
        history["days"][date] = day_entries
    return history


def load_history():
    if not os.path.exists(DATA_FILE):
        return _empty_history()
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        logger.error("load_history error: %s", e)
        return _empty_history()
    if not isinstance(data, dict):
        return _empty_history()
    if "days" in data and "songs" in data:
        days = data.get("days")
        songs = data.get("songs")
        if not isinstance(days, dict) or not isinstance(songs, dict):
            return _empty_history()
        return {
            "songs": {str(k): v for k, v in songs.items() if isinstance(v, dict)},
            "days": {k: v for k, v in days.items() if isinstance(v, list)},
        }
    return _convert_old_history(data)


def save_history(data):
    days = dict(sorted(data.get("days", {}).items())[-MAX_HISTORY_DAYS:])
    referenced = set()
    for entries in days.values():
        for entry in entries:
            if isinstance(entry, int) or (isinstance(entry, str) and entry.isdigit()):
                referenced.add(str(entry))
    songs = {
        k: v
        for k, v in sorted(data.get("songs", {}).items())
        if k in referenced
    }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump({"days": days, "songs": songs}, f, ensure_ascii=False, indent=2)
        f.write("\n")


def song_key(song):
    if not isinstance(song, dict):
        return f"legacy:{song}"
    song_id = song.get("id")
    if song_id is not None:
        return f"id:{song_id}"
    return f"title:{song.get('name', '')} - {song.get('artist', '')}"


def day_entry(song):
    if not isinstance(song, dict):
        return f"legacy:{song}"
    song_id = song.get("id")
    if song_id is not None:
        return song_id
    name = song.get("name") or "未知歌曲"
    artist = song.get("artist") or "未知歌手"
    return f"title:{name} - {artist}"


def normalize_history_keys(entries, songs=None):
    if not isinstance(entries, list):
        return {}
    ranks = {}
    for rank, entry in enumerate(entries, 1):
        if isinstance(entry, dict):
            ranks[song_key(entry)] = rank
        elif isinstance(entry, int):
            ranks[f"id:{entry}"] = rank
            if songs:
                meta = songs.get(str(entry))
                if isinstance(meta, dict):
                    ranks[f"title:{meta.get('name', '')} - {meta.get('artist', '')}"] = rank
        elif isinstance(entry, str):
            if entry.startswith("id:") or entry.startswith("title:") or entry.startswith("legacy:"):
                ranks[entry] = rank
            elif entry.isdigit():
                ranks[f"id:{entry}"] = rank
                if songs:
                    meta = songs.get(entry)
                    if isinstance(meta, dict):
                        ranks[f"title:{meta.get('name', '')} - {meta.get('artist', '')}"] = rank
            else:
                ranks[f"legacy:{entry}"] = rank
    return ranks


def compare(today, yesterday_keys):
    result = []
    if isinstance(yesterday_keys, dict):
        previous_rank = yesterday_keys
    else:
        previous_rank = {key: rank for rank, key in enumerate(yesterday_keys, 1)}
    for rank, song in enumerate(today, 1):
        if not isinstance(song, dict):
            continue
        name = song.get("name") or "未知歌曲"
        artist = song.get("artist") or "未知歌手"
        key = song_key(song)
        old_index = previous_rank.get(key)
        if old_index is None:
            old_index = previous_rank.get(f"title:{name} - {artist}")
        if old_index is None:
            old_index = previous_rank.get(f"legacy:{name} - {artist}")
        if old_index is None:
            trend = "🆕"
        elif rank < old_index:
            trend = "🔼"
        elif rank > old_index:
            trend = "🔽"
        else:
            trend = "➖"
        result.append(
            {
                "rank": rank,
                "trend": trend,
                "name": name,
                "artist": artist,
                "id": song.get("id"),
            }
        )
    return result


def song_link(song_id):
    if song_id is None:
        return f"https://music.163.com/#/playlist?id={TOPLIST_ID}"
    return f"https://music.163.com/#/song?id={song_id}"


def song_anchor(song_id, name, artist):
    text = html.escape(f"{name} - {artist}")
    if song_id is None:
        return text
    url = html.escape(song_link(song_id), quote=True)
    return f"<a href='{url}'>{text}</a>"


def build_readme(items, weather, now):
    html_items = [
        f"<li>{item['rank']} {item['trend']} "
        f"{song_anchor(item.get('id'), item['name'], item['artist'])}</li>"
        for item in items
    ]
    escaped_weather = html.escape(weather).replace("\n", "<br>")
    return (
        "# 🎵 网易云热歌榜\n\n"
        f"{escaped_weather}<br><br>"
        f"更新时间：{now.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        "<ul>\n"
        f"{chr(10).join(html_items)}"
        "\n</ul>\n"
    )


def write_readme_content(content, path=README_FILE):
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _strip_update_time(content):
    return re.sub(r"更新时间：\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", "更新时间：", content)


def readme_changed(new_content, path=README_FILE):
    if not os.path.exists(path):
        return True
    try:
        with open(path, "r", encoding="utf-8") as f:
            old = f.read()
    except OSError:
        return True
    return _strip_update_time(old) != _strip_update_time(new_content)


def send_tg(session, songs, weather):
    token = os.environ.get("TG_TOKEN")
    chat_id = os.environ.get("TG_CHAT_ID")
    if not token or not chat_id:
        logger.warning("TG env missing, skip")
        return True
    msg = f"{html.escape(weather)}\n\n🎵 网易云热歌榜\n\n"
    for i, song in enumerate(songs[:TG_SONG_LIMIT], 1):
        if not isinstance(song, dict):
            continue
        line = (
            f"{i}. {song_anchor(song.get('id'), song.get('name') or '未知歌曲', song.get('artist') or '未知歌手')}\n"
        )
        if len(msg) + len(line) > TG_MAX_LENGTH - 100:
            logger.warning("TG 消息接近 4096 字符上限，截断到 %d 首", i - 1)
            break
        msg += line
    try:
        response = _request_with_retry(
            session,
            "POST",
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": msg,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        payload = response.json()
    except requests.RequestException as e:
        logger.error("tg error: %s", e)
        return False
    except ValueError as e:
        logger.error("tg json error: %s", e)
        return False
    if not isinstance(payload, dict) or not payload.get("ok"):
        logger.error("tg api error: %s", payload)
        return False
    return True


def main():
    now = _now_shanghai()
    today_key = now.strftime("%Y-%m-%d")
    yesterday_key = (now - timedelta(days=1)).strftime("%Y-%m-%d")

    with requests.Session() as session:
        session.headers.update({"User-Agent": "Mozilla/5.0"})

        today = fetch_songs(session)
        if not today:
            logger.error("no data: 榜单抓取失败，不写 README、不发 TG")
            return 1

        weather = get_weather(session)
        if weather is None:
            weather = extract_weather_from_readme()
            if weather is None:
                logger.error("天气获取失败且无旧天气可沿用，不写 README")
                return 1
            logger.warning("天气获取失败，沿用旧 README 的天气")

        history = load_history()
        yesterday = history.get("days", {}).get(yesterday_key, [])
        ranked = compare(today, normalize_history_keys(yesterday, history.get("songs", {})))

        previous_today = history.get("days", {}).get(today_key, [])
        songs_changed = [day_entry(song) for song in today] != list(previous_today)

        new_readme = build_readme(ranked, weather, now)
        content_changed = readme_changed(new_readme)
        if not songs_changed and not content_changed:
            logger.info("歌单和天气都没变，跳过写文件和 TG")
            return 0

        if songs_changed:
            for song in today:
                if song.get("id") is not None:
                    history["songs"][str(song["id"])] = {"name": song["name"], "artist": song["artist"]}
            history["days"][today_key] = [day_entry(song) for song in today]
            save_history(history)
        if content_changed:
            write_readme_content(new_readme)

        if songs_changed:
            if not send_tg(session, today, weather):
                logger.error("TG 发送失败，但数据已保存，不阻塞本次提交")
        return 0


if __name__ == "__main__":
    sys.exit(main())
