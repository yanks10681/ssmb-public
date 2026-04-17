import os
import logging
import requests
from datetime import datetime, timedelta

from config import ET, NEWS_WINDOW_MINUTES

log = logging.getLogger(__name__)

_news_cache: dict = {
    "events":     [],
    "fetched_at": None,
}


def fetch_economic_calendar() -> list:
    """
    Fetch today's high-impact economic events.
    Uses RapidAPI Economic Calendar if RAPIDAPI_KEY is set,
    otherwise falls back to hardcoded recurring high-impact times.
    Returns list of dicts: {time: datetime, title: str, forecast: str, previous: str}
    """
    now   = datetime.now(tz=ET)
    today = now.date()

    if _news_cache["fetched_at"] and _news_cache["fetched_at"].date() == today:
        return _news_cache["events"]

    events = []
    api_key = os.getenv("RAPIDAPI_KEY")

    if api_key:
        try:
            resp = requests.get(
                "https://ultimate-economic-calendar.p.rapidapi.com/economic-events/tradingview",
                headers={
                    "Content-Type":    "application/json",
                    "X-RapidAPI-Key":  api_key,
                    "X-RapidAPI-Host": "ultimate-economic-calendar.p.rapidapi.com",
                },
                params={"countries": "US"},
                timeout=5,
            )
            if resp.ok:
                result = resp.json().get("result", [])
                log.info(f"RapidAPI returned {len(result)} total US events")
                for event in result:
                    try:
                        dt         = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(ET)
                        title      = event.get("title", event.get("indicator", "High Impact Event"))
                        forecast   = str(event.get("forecast", "—")) if event.get("forecast") is not None else "—"
                        previous   = str(event.get("previous", "—")) if event.get("previous") is not None else "—"
                        importance = int(event.get("importance", -1))
                        if importance >= 1 and dt.date() == today:
                            events.append({
                                "time":       dt,
                                "title":      title,
                                "forecast":   forecast,
                                "previous":   previous,
                                "importance": importance,
                            })
                    except Exception:
                        pass
                log.info(f"Loaded {len(events)} high-impact events from RapidAPI")
                _news_cache["events"]     = events
                _news_cache["fetched_at"] = now
                return events
            else:
                log.warning(f"RapidAPI returned {resp.status_code} — using hardcoded times")
        except Exception as e:
            log.warning(f"RapidAPI calendar failed: {e} — using hardcoded times")
    else:
        log.info("No RAPIDAPI_KEY set — using hardcoded high-impact times")

    # Fallback — only reached when no API key or API call failed
    for hour, minute, title in [
        (8,  30, "Major Economic Release (8:30am ET)"),
        (10,  0, "Major Economic Release (10:00am ET)"),
        (14,  0, "Fed Rate Decision / FOMC"),
        (14, 30, "Fed Press Conference"),
    ]:
        events.append({
            "time":     datetime(today.year, today.month, today.day, hour, minute, tzinfo=ET),
            "title":    title,
            "forecast": "—",
            "previous": "—",
        })

    _news_cache["events"]     = events
    _news_cache["fetched_at"] = now
    log.info(f"Economic calendar loaded: {len(events)} events today (hardcoded fallback)")
    return events


def is_near_news(signal_time: datetime) -> tuple[bool, str]:
    """Return (True, reason) if signal_time is within NEWS_WINDOW_MINUTES of a high-impact event."""
    window = timedelta(minutes=NEWS_WINDOW_MINUTES)
    for event in fetch_economic_calendar():
        if abs(signal_time - event["time"]) <= window:
            return True, f"Near {event['title']} at {event['time'].strftime('%H:%M ET')}"
    return False, ""
