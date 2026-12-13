"""System watchdog (GitHub Actions cron, watchdog.yml).

두 가지를 본다.
1. 수집기 생존: 수집 워크플로(news_collector_v2_active.yml)의 마지막 성공 실행이
   COLLECTOR_MAX_GAP_HOURS 안에 있는지. 수집기는 30분마다 돌므로 시간대와 무관하게 판단한다.
2. 데이터 신선도: 가장 최근 기사의 created_at. 기관은 평일 낮에만 보도자료를 내므로
   평일 FRESHNESS_WINDOW_KST 시간대에만 STALE_HOURS를 넘으면 이상으로 본다
   (밤·주말에 새 글이 없는 것은 정상).

이상이면 텔레그램으로 알리고 exit 1로 run을 실패시킨다.
"""

import logging
import os
import sys
from datetime import datetime
from typing import Any, Optional

import pytz
import requests
from dateutil.parser import isoparse
from dotenv import load_dotenv
from supabase import create_client

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Load envs (for local testing, GitHub Actions injects these)
load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_ANON_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY")

KST = pytz.timezone('Asia/Seoul')
COLLECTOR_WORKFLOW = "news_collector_v2_active.yml"
COLLECTOR_MAX_GAP_HOURS = 2.0
STALE_HOURS = 6.0
FRESHNESS_WINDOW_KST = (13, 20)  # 평일 13:00 <= 시각 < 20:00
DAILY_REPORT_HOURS_KST = (9, 18)


def send_telegram_alert(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("Telegram credentials missing. Cannot send alert.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "Markdown"
    }
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        logger.error(f"Failed to send Telegram message: {e}")


def in_freshness_window(now_utc: datetime) -> bool:
    """평일 낮(기관이 보도자료를 내는 시간)이면 True."""
    now_kst = now_utc.astimezone(KST)
    start, end = FRESHNESS_WINDOW_KST
    return now_kst.weekday() < 5 and start <= now_kst.hour < end


def latest_collector_success() -> Optional[datetime]:
    """수집 워크플로의 마지막 성공 실행 시각(UTC). 성공 기록이 없으면 None."""
    url = (
        f"https://api.github.com/repos/{GITHUB_REPOSITORY}"
        f"/actions/workflows/{COLLECTOR_WORKFLOW}/runs"
    )
    res = requests.get(
        url,
        params={"status": "success", "per_page": "1"},
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
        },
        timeout=10,
    )
    res.raise_for_status()
    runs = res.json().get("workflow_runs", [])
    if not runs:
        return None
    return isoparse(runs[0]["updated_at"])


def check_collector(now_utc: datetime) -> bool:
    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        logger.info("GITHUB_TOKEN/GITHUB_REPOSITORY not set; skipping collector check.")
        return True

    last = latest_collector_success()
    if last is None:
        msg = f"🚨 **CRITICAL**: No successful `{COLLECTOR_WORKFLOW}` run found."
        logger.error(msg)
        send_telegram_alert(msg)
        return False

    gap = (now_utc - last).total_seconds() / 3600
    logger.info(f"Last successful collector run: {last.isoformat()} ({gap:.1f} hours ago)")
    if gap > COLLECTOR_MAX_GAP_HOURS:
        msg = (
            f"⚠️ **Alert**: Collector has not succeeded for {gap:.1f} hours "
            f"(expected every 30 min). Check cron-job.org trigger and `{COLLECTOR_WORKFLOW}` runs."
        )
        logger.warning(msg)
        send_telegram_alert(msg)
        return False
    return True


def check_freshness(supabase: Any, now_utc: datetime) -> bool:
    res = supabase.table("articles") \
        .select("created_at, title, agency") \
        .order("created_at", desc=True) \
        .limit(1) \
        .execute()

    if not res.data:
        send_telegram_alert("🚨 **CRITICAL**: Database is empty!")
        return False

    latest_article = res.data[0]
    latest_created_at = isoparse(latest_article['created_at'])
    hours_diff = (now_utc - latest_created_at).total_seconds() / 3600
    logger.info(f"Latest article: {latest_article['title']} ({hours_diff:.1f} hours ago)")

    if hours_diff > STALE_HOURS:
        if not in_freshness_window(now_utc):
            logger.info("No new articles recently, but outside weekday business hours (KST): not an alert.")
            return True
        msg = f"⚠️ **Alert**: No new articles collected for {hours_diff:.1f} hours.\n" \
              f"Last: {latest_article['title']} ({latest_article['agency']})"
        logger.warning(msg)
        send_telegram_alert(msg)
        return False

    logger.info("✅ Data collected recently.")
    return True


def send_daily_report(supabase: Any, now_utc: datetime) -> None:
    now_kst = now_utc.astimezone(KST)
    if now_kst.hour not in DAILY_REPORT_HOURS_KST:
        return
    today_start = now_kst.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(pytz.utc)
    count_res = (
        supabase.table("articles")
        .select("id", count="exact")
        .gte("created_at", today_start.isoformat())
        .execute()
    )
    count = count_res.count if count_res.count is not None else 0
    send_telegram_alert(
        f"✅ **Daily Health Report**\nTime: {now_kst.strftime('%H:%M')}\n"
        f"Articles Today: {count}\nStatus: Operational"
    )


def check_system_health(now_utc: Optional[datetime] = None) -> bool:
    """정상이면 True. 이상(자격 증명 없음, 오류, 빈 DB, 수집기 정지, 평일 낮 신선도 초과)이면 False."""
    now_utc = now_utc or datetime.now(pytz.utc)

    if not SUPABASE_URL or not SUPABASE_KEY:
        logger.error("Supabase credentials missing.")
        return False

    try:
        collector_ok = check_collector(now_utc)
        supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
        data_ok = check_freshness(supabase, now_utc)
        if collector_ok and data_ok:
            logger.info("✅ System is healthy.")
            send_daily_report(supabase, now_utc)
        return collector_ok and data_ok
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        send_telegram_alert(f"🚨 **WATCHDOG ERROR**: Health check script failed!\nError: {str(e)}")
        return False


if __name__ == "__main__":
    # 실패를 run 결과(빨간색)로도 드러낸다
    sys.exit(0 if check_system_health() else 1)
