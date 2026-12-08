Run once
 · PY
"""Discord 定期自動投稿(GitHub Actions版・Botアカウント方式)
 
GitHub Actions が 15分ごとにこのプログラムを1回だけ起動します。
config.json の各ジョブについて「いま投稿する時間かどうか」を判定し、
時間になっているジョブだけ、データを取得して Discord に投稿して終了します。
(Botを起動しっぱなしにする必要はありません)
"""
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
 
BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.json"
API = "https://discord.com/api/v10"
MAX_LEN = 2000  # Discordのメッセージ上限
 
 
def log(msg: str) -> None:
    print(msg, flush=True)
 
 
# ---------------------------------------------------------------- ユーティリティ
class SafeDict(dict):
    """テンプレートに無いキーがあっても落ちないようにする。"""
 
    def __missing__(self, key):
        return "{" + key + "}"
 
 
def expand_env(value: str) -> str:
    """文字列中の ${ENV_NAME} を環境変数で置換する(APIキー用)。"""
    return re.sub(r"\$\{(\w+)\}", lambda m: os.getenv(m.group(1), ""), value)
 
 
def dig(data, path: str):
    """'a.b[0].c' のようなパスでJSONの値を取り出す。"""
    for part in re.findall(r"[^.\[\]]+", path):
        data = data[int(part)] if isinstance(data, list) else data[part]
    return data
 
 
# ---------------------------------------------------------------- スケジュール判定
def _field_values(field: str, lo: int, hi: int) -> set[int]:
    """cron式の1項目(例: '*/15', '1-5', '8,18')を数字の集合にする。"""
    values: set[int] = set()
    for part in field.split(","):
        step = 1
        if "/" in part:
            part, step_s = part.split("/")
            step = int(step_s)
        if part in ("*", ""):
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-")
            start, end = int(a), int(b)
        else:
            start = int(part)
            end = hi if step != 1 else start
        values.update(range(start, end + 1, step))
    return values
 
 
def cron_matches(expr: str, dt: datetime) -> bool:
    """cron式('分 時 日 月 曜日')が、その時刻(分単位)に当てはまるか。"""
    minute, hour, dom, month, dow = expr.split()
    if dt.minute not in _field_values(minute, 0, 59):
        return False
    if dt.hour not in _field_values(hour, 0, 23):
        return False
    if dt.month not in _field_values(month, 1, 12):
        return False
 
    dom_ok = dt.day in _field_values(dom, 1, 31)
    cron_dow = (dt.weekday() + 1) % 7  # cronは 0=日曜
    dow_values = {v % 7 for v in _field_values(dow, 0, 7)}
    dow_ok = cron_dow in dow_values
    if dom != "*" and dow != "*":  # 両方指定なら「どちらか」(cronの標準動作)
        return dom_ok or dow_ok
    return dom_ok and dow_ok
 
 
def due_fire_time(schedule: dict, now: datetime, window_min: int):
    """直近 window_min 分以内に投稿時刻があれば、その時刻を返す。なければ None。"""
    now_min = now.replace(second=0, microsecond=0)
 
    if schedule["type"] == "cron":
        for i in range(window_min):
            t = now_min - timedelta(minutes=i)
            if cron_matches(schedule["expression"], t):
                return t
        return None
 
    if schedule["type"] == "interval":
        seconds = (
            schedule.get("weeks", 0) * 604800
            + schedule.get("days", 0) * 86400
            + schedule.get("hours", 0) * 3600
            + schedule.get("minutes", 0) * 60
            + schedule.get("seconds", 0)
        )
        if seconds <= 0:
            raise ValueError("interval の間隔が0です")
        boundary = int(now.timestamp() // seconds) * seconds
        fire = datetime.fromtimestamp(boundary, tz=now.tzinfo)
        return fire if fire > now - timedelta(minutes=window_min) else None
 
    raise ValueError(f"未対応のスケジュール種別: {schedule['type']}")
 
 
# ---------------------------------------------------------------- データソース
WEATHER_CODES = {
    0: "快晴 ☀️", 1: "晴れ 🌤️", 2: "薄曇り ⛅", 3: "曇り ☁️",
    45: "霧 🌫️", 48: "霧氷 🌫️",
    51: "弱い霧雨 🌦️", 53: "霧雨 🌦️", 55: "強い霧雨 🌧️",
    61: "弱い雨 🌧️", 63: "雨 🌧️", 65: "強い雨 🌧️",
    71: "弱い雪 🌨️", 73: "雪 🌨️", 75: "強い雪 ❄️",
    80: "にわか雨 🌦️", 81: "強いにわか雨 🌧️", 82: "激しいにわか雨 ⛈️",
    95: "雷雨 ⛈️", 96: "雷雨(ひょう) ⛈️", 99: "激しい雷雨 ⛈️",
}
 
 
def http_get(url: str, params=None, headers=None):
    import requests
 
    res = requests.get(url, params=params, headers=headers, timeout=20)
    res.raise_for_status()
    return res
 
 
def source_weather(job, src, fire, tz_name):
    """Open-Meteo(APIキー不要)から天気予報を取得。"""
    data = http_get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": src["latitude"],
        "longitude": src["longitude"],
        "current": "temperature_2m,apparent_temperature,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "timezone": tz_name,
        "forecast_days": 1,
    }).json()
    cur, day = data["current"], data["daily"]
    variables = {
        "location": src.get("name", "現在地"),
        "weather": WEATHER_CODES.get(cur["weather_code"], "不明"),
        "temp": round(cur["temperature_2m"]),
        "feels": round(cur["apparent_temperature"]),
        "tmax": round(day["temperature_2m_max"][0]),
        "tmin": round(day["temperature_2m_min"][0]),
        "rain": day["precipitation_probability_max"][0],
    }
    default = (
        "🌤️ **{location}の天気**\n"
        "{weather} / 現在 {temp}°C(体感 {feels}°C)\n"
        "最高 {tmax}°C / 最低 {tmin}°C / 降水確率 {rain}%"
    )
    return variables, default
 
 
def source_rss(job, src, fire, tz_name):
    """RSS/Atomフィードから最新記事を取得。"""
    import feedparser
 
    body = http_get(src["url"]).content
    feed = feedparser.parse(body)
    if not feed.entries:
        raise RuntimeError("フィードに記事がありません")
    count = src.get("count", 5)
    lines = [f"• [{e.get('title', '(無題)')}](<{e.get('link', '')}>)" for e in feed.entries[:count]]
    variables = {
        "feed_title": feed.feed.get("title", "RSS"),
        "items": "\n".join(lines),
        "latest_title": feed.entries[0].get("title", ""),
        "latest_link": feed.entries[0].get("link", ""),
    }
    return variables, "📰 **{feed_title}**\n{items}"
 
 
def source_json_api(job, src, fire, tz_name):
    """任意のJSON APIを取得し、fields で指定した値をテンプレート変数にする。"""
    headers = {k: expand_env(v) for k, v in src.get("headers", {}).items()}
    params = {k: expand_env(str(v)) for k, v in src.get("params", {}).items()}
    data = http_get(expand_env(src["url"]), params=params, headers=headers).json()
    variables = {name: dig(data, path) for name, path in src["fields"].items()}
    return variables, "\n".join(f"{k}: {{{k}}}" for k in src["fields"])
 
 
def source_static(job, src, fire, tz_name):
    """固定メッセージ。
 
    random: ランダム。
    sequential: 実行のたびに状態を保存できないため、時刻から順番を決めます。
      interval ジョブは投稿のたびに次へ進み、cron ジョブは「日替わり」で進みます。
    """
    messages = src["messages"]
    if src.get("mode", "sequential") == "random":
        text = random.choice(messages)
    else:
        sched = job["schedule"]
        if sched["type"] == "interval":
            seconds = (
                sched.get("weeks", 0) * 604800 + sched.get("days", 0) * 86400
                + sched.get("hours", 0) * 3600 + sched.get("minutes", 0) * 60
                + sched.get("seconds", 0)
            )
        else:
            seconds = 86400
        text = messages[int(fire.timestamp() // seconds) % len(messages)]
    return {"text": text}, "{text}"
 
 
SOURCES = {
    "weather": source_weather,
    "rss": source_rss,
    "json_api": source_json_api,
    "static": source_static,
}
 
 
# ---------------------------------------------------------------- Discordへ投稿
def post_message(token: str, channel_id: int, text: str, allow_mentions: bool) -> None:
    import requests
 
    payload = {"content": text}
    if not allow_mentions:
        payload["allowed_mentions"] = {"parse": []}
    headers = {
        "Authorization": f"Bot {token}",
        "User-Agent": "DiscordBot (https://github.com, 1.0)",
    }
    for attempt in range(3):
        res = requests.post(
            f"{API}/channels/{channel_id}/messages", json=payload, headers=headers, timeout=20
        )
        if res.status_code == 429:  # レート制限
            wait = float(res.json().get("retry_after", 5))
            log(f"  レート制限。{wait}秒待ちます")
            time.sleep(wait + 0.5)
            continue
        if res.status_code == 401:
            raise RuntimeError("トークンが正しくありません(401)。Secretsの DISCORD_BOT_TOKEN を確認してください")
        if res.status_code in (403, 404):
            raise RuntimeError(
                f"チャンネルに投稿できません({res.status_code})。"
                "channel_id が正しいか、Botがそのチャンネルを見られて書き込める権限があるか確認してください"
            )
        res.raise_for_status()
        return
    raise RuntimeError("レート制限で投稿できませんでした")
 
 
def run_job(job: dict, fire: datetime, tz_name: str, token: str) -> None:
    src = job["source"]
    variables, default_template = SOURCES[src["type"]](job, src, fire, tz_name)
    template = job.get("template", default_template)
    text = template.format_map(SafeDict(variables))[:MAX_LEN]
    post_message(token, job["channel_id"], text, job.get("allow_mentions", False))
 
 
# ---------------------------------------------------------------- メイン
def main() -> int:
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        log("エラー: DISCORD_BOT_TOKEN が設定されていません(GitHubのSecretsを確認)")
        return 1
 
    with open(CONFIG_PATH, encoding="utf-8") as f:
        config = json.load(f)
    tz_name = config.get("timezone", "Asia/Tokyo")
    now = datetime.now(ZoneInfo(tz_name))
    window = int(os.getenv("WINDOW_MINUTES", "15") or 15)
    force = os.getenv("FORCE_JOB", "").strip()
 
    log(f"現在時刻({tz_name}): {now:%Y-%m-%d %H:%M}")
 
    if force and force not in {j["name"] for j in config["jobs"]}:
        names = ", ".join(j["name"] for j in config["jobs"])
        log(f"エラー: ジョブ '{force}' が見つかりません。使えるジョブ名: {names}")
        return 1
 
    failures = 0
    for job in config["jobs"]:
        name = job["name"]
        if force:
            if name != force:
                continue
            fire = now  # 手動実行: 時間に関係なく今すぐ投稿
        else:
            if not job.get("enabled", True):
                continue
            fire = due_fire_time(job["schedule"], now, window)
            if fire is None:
                log(f"[{name}] まだ時間ではありません")
                continue
 
        try:
            run_job(job, fire, tz_name, token)
            log(f"[{name}] ✅ 投稿しました")
        except Exception as e:  # 1つ失敗しても他のジョブは続ける
            failures += 1
            log(f"[{name}] ❌ 失敗: {type(e).__name__}: {e}")
 
    return 1 if failures else 0
 
 
if __name__ == "__main__":
    sys.exit(main())
