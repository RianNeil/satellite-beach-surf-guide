#!/usr/bin/env python3
"""Fetch Hightower Beach Park conditions and write data.json.

Deterministic rules only. No language model.

Wind class (meteorological degrees, the direction the wind comes FROM)
on an east-facing beach:

  offshore       225 <= deg <= 315     SW through NW
  onshore         45 <= deg <= 135     NE through SE
  cross-onshore  the rest of the eastern half:
                 (0, 45) and (135, 180)
  cross          everything else (N, S, and cross-offshore)

An hour is RED (AVOID) if rip risk is high, or if onshore or
cross-onshore wind is over 10 knots (strictly greater than 10).

An hour is GREEN (GO on the header chip, GO on the bar) only when all
of these are true:

  * significant wave height is from 1 to 4 feet inclusive
  * wind is offshore, or wind is under 8 knots (strictly less than 8)
  * the hour is not dead low tide

Otherwise the hour is BLUE. The header chip says CAUTION. The hourly
bar says OK.

Dead low tide: a predicted low at CO-OPS 8721604 falls within 60
minutes of that hour's midpoint.

Missing inputs never invent a green hour. Missing wind or rip does not
by itself make an hour red. A missing tide record blocks green because
"not dead low" cannot be confirmed.

Wave height is the latest NDBC significant wave height, rounded half-up
to the nearest tenth of a foot, and that same value is used for every
hour. It is not an hourly wave forecast. The displayed height range is
a one-foot bracket around that reading (a reading on a whole foot, such
as 2.0, is shown as 1-2). Size words (knee, knee-thigh, waist, chest,
shoulder, overhead) describe the wave only.

Wind thresholds are applied in knots after rounding half-up to 0.01 kt.
The board shows miles per hour because that is the NWS forecast unit.

The NWS hourly forecast starts at the current hour, so earlier hours
today are filled from the same MLB gridpoint's quantitative wind, then
from the previous data.json. A failed source keeps the last good value
and is marked stale.

Spot lines and the insight sentence are chosen from the templates in
build_insight() and build_spots().
"""

from __future__ import annotations

import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data.json"
NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")

UA = (
    "satellite-beach-surf-guide/1.0 "
    "(Hightower conditions board; +https://github.com/RianNeil/satellite-beach-surf-guide)"
)

LAT = 28.1944
LON = -80.5944
BUOYS = ("41113", "41009")
TIDE_STATION = "8721604"
HOURLY_FALLBACK = "https://api.weather.gov/gridpoints/MLB/58,56/forecast/hourly"
GRID_FALLBACK = "https://api.weather.gov/gridpoints/MLB/58,56"
SRF_LIST = "https://api.weather.gov/products/types/SRF/locations/MLB"

FT_PER_M = 3.280839895
KT_PER_MPH = 0.868976252
KT_PER_KMH = 0.539956803
MPH_PER_KMH = 0.621371192

COMPASS = {
    "N": 0.0,
    "NNE": 22.5,
    "NE": 45.0,
    "ENE": 67.5,
    "E": 90.0,
    "ESE": 112.5,
    "SE": 135.0,
    "SSE": 157.5,
    "S": 180.0,
    "SSW": 202.5,
    "SW": 225.0,
    "WSW": 247.5,
    "W": 270.0,
    "WNW": 292.5,
    "NW": 315.0,
    "NNW": 337.5,
}
POINTS = list(COMPASS)
WEEKDAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
BANNED = re.compile(
    r"\b(beginners?|novices?|intermediates?|advanced|experienced|experts?|"
    r"groms?|kooks?|learners?|skills?|levels?)\b",
    re.I,
)

CHIP = {"green": "GO", "blue": "CAUTION", "red": "AVOID"}
BAR = {"green": "GO", "blue": "OK", "red": "AVOID"}


def round_half_up(value, places):
    factor = 10 ** places
    if value >= 0:
        return math.floor(value * factor + 0.5) / factor
    return math.ceil(value * factor - 0.5) / factor


def wind_class(deg):
    """Return offshore, onshore, cross-onshore, or cross."""
    deg = deg % 360
    if 225 <= deg <= 315:
        return "offshore"
    if 45 <= deg <= 135:
        return "onshore"
    if 0 < deg < 45 or 135 < deg < 180:
        return "cross-onshore"
    return "cross"


def nearest_compass(deg):
    return POINTS[int((deg % 360) / 22.5 + 0.5) % 16]


def direction_degrees(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) % 360
    text = str(value).strip().upper()
    if text in COMPASS:
        return COMPASS[text]
    try:
        return float(text) % 360
    except ValueError:
        return None


def parse_wind_mph(text):
    if not text:
        return None
    head = re.split(r"\bgust", str(text), maxsplit=1, flags=re.I)[0]
    if re.search(r"\bcalm\b", head, re.I):
        return 0.0
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", head)]
    if not nums:
        return None
    return sum(nums) / len(nums)


def rate_hour(wave_ft, wind_kt, wind_class_name, rip, dead_low):
    """Return (color, reasons)."""
    reasons = []
    red_wind = (
        wind_kt is not None
        and wind_kt > 10
        and wind_class_name in ("onshore", "cross-onshore")
    )
    if rip == "high":
        reasons.append("rip risk high")
    if red_wind:
        reasons.append(f"{wind_class_name} wind over 10 kt")
    if reasons:
        return "red", reasons

    green_ok = (
        wave_ft is not None
        and 1 <= wave_ft <= 4
        and wind_kt is not None
        and (wind_class_name == "offshore" or wind_kt < 8)
        and dead_low is False
    )
    if green_ok:
        if wind_class_name == "offshore":
            reasons.append("offshore wind")
        else:
            reasons.append("wind under 8 kt")
        reasons.append(f"waves {wave_ft:.1f} ft")
        reasons.append("tide off the low")
        return "green", reasons

    if wave_ft is None:
        reasons.append("wave height missing")
    elif wave_ft < 1 or wave_ft > 4:
        reasons.append("waves outside 1-4 ft")
    if wind_kt is None:
        reasons.append("wind missing")
    elif not (wind_class_name == "offshore" or wind_kt < 8):
        reasons.append(f"wind is {wind_class_name or 'unclassified'} and not under 8 kt")
    if dead_low is None:
        reasons.append("tide missing")
    elif dead_low:
        reasons.append("near low tide")
    if not reasons:
        reasons.append("mixed window")
    return "blue", reasons


def is_dead_low(hour_start, lows):
    if not lows:
        return None
    mid = hour_start + timedelta(minutes=30)
    for low in lows:
        if abs((mid - low).total_seconds()) <= 3600:
            return True
    return False


def size_label(ft):
    if ft < 1.5:
        return "knee"
    if ft < 2.5:
        return "knee-thigh"
    if ft < 3.5:
        return "waist"
    if ft < 4.5:
        return "chest"
    if ft < 6:
        return "shoulder"
    return "overhead"


def height_range(ft):
    """One-foot display bracket. A whole-foot reading shows the bracket below it."""
    nearest = int(round_half_up(ft, 0))
    if ft >= 1 and abs(ft - nearest) < 0.15:
        high = nearest
        low = max(0, high - 1)
    else:
        low = max(0, int(math.floor(ft)))
        high = low + 1
    if low == high:
        high = low + 1
    return low, high


def hour_label(hour):
    suffix = "AM" if hour < 12 else "PM"
    return f"{hour % 12 or 12} {suffix}"


def format_clock(dt, with_day=False, today=None):
    suffix = "AM" if dt.hour < 12 else "PM"
    text = f"{dt.hour % 12 or 12}:{dt.minute:02d} {suffix}"
    if with_day and today is not None and dt.date() != today:
        text += " " + dt.strftime("%a").upper()
    return text


def format_date_label(dt):
    return dt.strftime("%a").upper() + " · " + dt.strftime("%b").upper() + f" {dt.day}"


def tz_abbrev(dt):
    return dt.tzname() or "ET"


def local_hour(day, hour):
    try:
        return datetime(day.year, day.month, day.day, hour, 0, tzinfo=NY)
    except Exception:
        return None


def parse_duration(spec):
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", spec or "")
    if not match:
        return timedelta(hours=1)
    return timedelta(
        days=int(match.group(1) or 0),
        hours=int(match.group(2) or 0),
        minutes=int(match.group(3) or 0),
    )


def expand_grid(values):
    """Map each UTC hour start to the grid value that covers it."""
    out = {}
    for item in values or []:
        valid = item.get("validTime") or ""
        stamp, _, dur = valid.partition("/")
        try:
            start = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        end = start + parse_duration(dur)
        cursor = start
        while cursor < end:
            key = cursor.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
            out[key] = item.get("value")
            cursor += timedelta(hours=1)
    return out


def http_get(url, accept="*/*", timeout=30):
    last = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": UA, "Accept": accept},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last = exc
            if attempt == 0:
                time.sleep(1.2)
    raise last


def fetch_json(url, accept="application/geo+json, application/json"):
    raw = http_get(url, accept=accept)
    return json.loads(raw.decode("utf-8", errors="replace"))


def short_error(exc):
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
    return text[:180]


def load_previous():
    try:
        data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def parse_ndbc(text):
    header = None
    rows = []
    for line in text.splitlines():
        if line.startswith("#YY"):
            header = line.lstrip("#").split()
            continue
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split()
        if not header or len(parts) < 10:
            continue
        rows.append(dict(zip(header, parts)))
    return rows


def ndbc_float(row, key):
    raw = row.get(key, "MM")
    if raw in ("MM", "N/A", ""):
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def ndbc_time(row):
    try:
        year = int(row["YY"])
        if year < 100:
            year += 2000
        return datetime(year, int(row["MM"]), int(row["DD"]), int(row["hh"]), int(row["mm"]), tzinfo=UTC)
    except Exception:
        return None


def observation_from_rows(rows):
    parsed = []
    for row in rows:
        when = ndbc_time(row)
        if when is None:
            continue
        parsed.append(
            {
                "time": when,
                "wave_m": ndbc_float(row, "WVHT"),
                "dpd": ndbc_float(row, "DPD"),
                "apd": ndbc_float(row, "APD"),
                "mwd": ndbc_float(row, "MWD"),
                "wtmp_c": ndbc_float(row, "WTMP"),
            }
        )
    parsed.sort(key=lambda item: item["time"], reverse=True)
    wave = next((item for item in parsed if item["wave_m"] is not None and item["wave_m"] >= 0), None)
    if wave is None:
        return None
    water = wave["wtmp_c"]
    if water is None:
        for item in parsed:
            if item["wtmp_c"] is not None and abs((item["time"] - wave["time"]).total_seconds()) <= 6 * 3600:
                water = item["wtmp_c"]
                break
    period = wave["dpd"] if wave["dpd"] and wave["dpd"] > 0 else wave["apd"]
    return {
        "time": wave["time"],
        "wave_ft": round_half_up(wave["wave_m"] * FT_PER_M, 1),
        "period_s": None if not period or period <= 0 else round_half_up(period, 1),
        "direction_deg": None if wave["mwd"] is None else int(round_half_up(wave["mwd"], 0)) % 360,
        "water_f": None if water is None else int(round_half_up(water * 9 / 5 + 32, 0)),
    }


def fetch_buoy(station):
    url = f"https://www.ndbc.noaa.gov/data/realtime2/{station}.txt"
    text = http_get(url, accept="text/plain").decode("utf-8", errors="replace")
    if "WVHT" not in text:
        raise RuntimeError(f"buoy {station} returned no wave table")
    obs = observation_from_rows(parse_ndbc(text))
    if obs is None:
        raise RuntimeError(f"buoy {station} has no wave height")
    obs["station"] = station
    return obs


def normalize_rip(text):
    lowered = text.strip().lower().rstrip(".")
    if "high" in lowered:
        return "high"
    if "moderate" in lowered:
        return "moderate"
    if "low" in lowered:
        return "low"
    return None


def parse_srf(text, issue_dt):
    section = None
    for part in text.split("$$"):
        if "Satellite Beach" in part:
            section = part
            break
    if section is None:
        raise RuntimeError("SRF has no Satellite Beach section")
    section = section.split("&&", 1)[0]
    matches = list(re.finditer(r"\.([A-Z][A-Z \-]{2,40}?)\.\.\.", section))
    periods = []
    for index, match in enumerate(matches):
        name = " ".join(match.group(1).split())
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section)
        body = section[match.end() : end]
        risk_match = re.search(r"Rip Current Risk\*?\s*\.*\s*([A-Za-z][A-Za-z \-]*)", body)
        risk = normalize_rip(risk_match.group(1)) if risk_match else None
        periods.append({"name": name, "risk": risk})
    return rip_spans(periods, issue_dt.astimezone(NY))


def rip_spans(periods, issue_local):
    issue_date = issue_local.date()
    spans = []
    for period in periods:
        if not period["risk"]:
            continue
        name = period["name"].upper()
        weekday = next((index for index, day in enumerate(WEEKDAYS) if day in name), None)
        if "TONIGHT" in name or "OVERNIGHT" in name or ("NIGHT" in name and weekday is not None):
            day = issue_date
            if weekday is not None:
                day = issue_date + timedelta(days=(weekday - issue_date.weekday()) % 7)
            start = datetime(day.year, day.month, day.day, 18, 0, tzinfo=NY)
            end = start + timedelta(hours=12)
        elif weekday is not None and "TODAY" not in name:
            day = issue_date + timedelta(days=(weekday - issue_date.weekday()) % 7)
            start = datetime(day.year, day.month, day.day, 0, 0, tzinfo=NY)
            end = start + timedelta(days=1)
        elif "MORNING" in name and "TODAY" not in name:
            start = datetime(issue_date.year, issue_date.month, issue_date.day, 0, 0, tzinfo=NY)
            end = start + timedelta(hours=12)
        elif "AFTERNOON" in name and "REST OF" not in name and name != "TODAY":
            start = datetime(issue_date.year, issue_date.month, issue_date.day, 12, 0, tzinfo=NY)
            end = start + timedelta(hours=6)
        else:
            start = datetime(issue_date.year, issue_date.month, issue_date.day, 0, 0, tzinfo=NY)
            end = start + timedelta(days=1)
        spans.append(
            {
                "name": period["name"],
                "risk": period["risk"],
                "start": start.isoformat(timespec="seconds"),
                "end": end.isoformat(timespec="seconds"),
            }
        )
    return spans


def rip_at(spans, moment):
    hits = []
    for span in spans or []:
        try:
            start = datetime.fromisoformat(span["start"])
            end = datetime.fromisoformat(span["end"])
        except (TypeError, ValueError):
            continue
        if start <= moment < end:
            hits.append((start, span["risk"]))
    if not hits:
        return None
    hits.sort(key=lambda item: item[0])
    return hits[-1][1]


def parse_tide_time(text):
    naive = datetime.strptime(text, "%Y-%m-%d %H:%M")
    return naive.replace(tzinfo=NY)


def tide_url(interval, begin, end):
    query = urllib.parse.urlencode(
        {
            "station": TIDE_STATION,
            "product": "predictions",
            "datum": "MLLW",
            "time_zone": "lst_ldt",
            "interval": interval,
            "units": "english",
            "format": "json",
            "begin_date": begin.strftime("%Y%m%d"),
            "end_date": end.strftime("%Y%m%d"),
            "application": "satellite-beach-surf-guide",
        }
    )
    return "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter?" + query


def build_insight(color, wave_ft, wind_phrase, rip, dead_low):
    wave = f"{wave_ft:.1f} ft" if wave_ft is not None else "an unknown height"
    wind_bit = f" with {wind_phrase}" if wind_phrase else ""
    if color == "red":
        headline = "Scout, don't paddle out"
        if rip == "high" and wind_phrase:
            sentence = f"Rip current risk is high and wind is {wind_phrase}, so stay on the sand."
        elif rip == "high":
            sentence = "Rip current risk is high, so stay on the sand and watch the water."
        elif wind_phrase:
            sentence = f"Wind is {wind_phrase} and over 10 knots, so watch from the dune."
        else:
            sentence = "Conditions are unfavorable, so stay off the water and watch a few sets."
    elif color == "green":
        headline = "Window is open"
        sentence = f"Waves are {wave}{wind_bit}, and the tide is off the low, so look before you paddle."
    else:
        headline = "Check it, then decide"
        if dead_low:
            sentence = f"The tide is near low, waves are {wave}{wind_bit}, and the window is mixed."
        elif wave_ft is not None and (wave_ft < 1 or wave_ft > 4):
            sentence = f"Surf is {wave}, outside the 1 to 4 foot window{wind_bit}."
        elif wind_phrase:
            sentence = f"Wind is {wind_phrase}, so the face is less clean, with waves about {wave}."
        else:
            sentence = "The window is mixed, so check the wind and the tide before you paddle."
    return {"headline": headline, "sentence": sentence}


def build_spots(color, wave_ft, rip, dead_low):
    reef_warn = (
        color == "red"
        or dead_low is True
        or (wave_ft is not None and wave_ft >= 2.5)
        or rip in ("moderate", "high")
    )
    if rip == "high":
        reef_third = "High rip risk, so scout and don't paddle out"
    elif color == "red":
        reef_third = "Scout, don't paddle out"
    elif dead_low:
        reef_third = "Very shallow near this low tide"
    elif wave_ft is not None and wave_ft >= 3:
        reef_third = "More power on the reef at this size"
    elif rip == "moderate":
        reef_third = "Moderate rip risk, more consequence"
    else:
        reef_third = "Powerful reef, more consequence"
    if wave_ft is not None and wave_ft < 2:
        beach_second = "Smaller, peaky waves on this swell"
    elif wave_ft is not None and wave_ft >= 4:
        beach_second = "Peaks can stack up on a solid swell"
    else:
        beach_second = "Can produce smaller, peaky waves"
    if color == "red":
        beach_third = "Scout, don't paddle out"
    elif dead_low:
        beach_third = "Low tide can expose coquina, so check first"
    else:
        beach_third = "Sandier peaks, check for coquina"
    return {
        "rc_reef": {
            "name": "RC's Reef",
            "tag": "More consequence" if reef_warn else "Scout first",
            "tone": "avoid" if reef_warn else "go",
            "bullets": [
                "Coquina reef with shallow, rocky sections",
                "Faster, more powerful lefts",
                reef_third,
            ],
        },
        "hightower": {
            "name": "Hightower",
            "tag": "More consequence" if color == "red" else "Scout first",
            "tone": "avoid" if color == "red" else "go",
            "bullets": [
                "Sandier beach-break sections",
                beach_second,
                beach_third,
            ],
        },
    }


def wind_phrase(speed_mph, compass, wind_class_name):
    if speed_mph is None or not compass or not wind_class_name:
        return None
    shown = int(round_half_up(speed_mph, 0))
    if shown == 0:
        return "calm"
    return f"{compass} at {shown} mph ({wind_class_name})"


def source_block(name, ok, stale, fetched_at, error, detail=None):
    block = {
        "name": name,
        "ok": ok,
        "stale": stale,
        "fetched_at": fetched_at,
        "error": error,
    }
    if detail:
        block["detail"] = detail
    return block


def previous_source_time(previous, key):
    try:
        return previous["sources"][key]["fetched_at"]
    except Exception:
        return None


def assert_clean(text):
    match = BANNED.search(text or "")
    if match:
        raise AssertionError(f"banned wording {match.group(0)!r} in {text!r}")


def self_test():
    assert wind_class(270) == "offshore"
    assert wind_class(225) == "offshore"
    assert wind_class(315) == "offshore"
    assert wind_class(90) == "onshore"
    assert wind_class(45) == "onshore"
    assert wind_class(135) == "onshore"
    assert wind_class(157.5) == "cross-onshore"
    assert wind_class(22.5) == "cross-onshore"
    assert wind_class(202.5) == "cross"
    assert wind_class(337.5) == "cross"
    assert wind_class(0) == "cross"
    assert wind_class(180) == "cross"
    assert nearest_compass(100) == "E"
    assert nearest_compass(157.5) == "SSE"

    assert rate_hour(2, 11, "onshore", "low", False)[0] == "red"
    assert rate_hour(2, 11, "cross-onshore", "low", False)[0] == "red"
    assert rate_hour(2, 11, "cross", "low", False)[0] == "blue"
    assert rate_hour(2, 10, "onshore", "low", False)[0] == "blue"
    assert rate_hour(2, 7.9, "onshore", "low", False)[0] == "green"
    assert rate_hour(2, 8, "onshore", "low", False)[0] == "blue"
    assert rate_hour(2, 12, "offshore", "low", False)[0] == "green"
    assert rate_hour(2, 12, "offshore", "high", False)[0] == "red"
    assert rate_hour(0.5, 3, "offshore", "low", False)[0] == "blue"
    assert rate_hour(4, 3, "onshore", "low", False)[0] == "green"
    assert rate_hour(4.1, 3, "offshore", "low", False)[0] == "blue"
    assert rate_hour(1, 3, "cross", "low", False)[0] == "green"
    assert rate_hour(2, 3, "offshore", "low", True)[0] == "blue"
    assert rate_hour(None, 3, "offshore", "low", False)[0] == "blue"
    assert rate_hour(2, None, None, "low", False)[0] == "blue"
    assert rate_hour(2, 3, "offshore", "low", None)[0] == "blue"
    assert rate_hour(2, 20, "offshore", None, False)[0] == "green"

    low = datetime(2026, 11, 29, 17, 58, tzinfo=NY)
    assert is_dead_low(datetime(2026, 11, 29, 17, 0, tzinfo=NY), [low]) is True
    assert is_dead_low(datetime(2026, 11, 29, 16, 0, tzinfo=NY), [low]) is False
    assert is_dead_low(datetime(2026, 11, 29, 18, 0, tzinfo=NY), [low]) is True
    assert height_range(2.0) == (1, 2)
    assert size_label(2.0) == "knee-thigh"
    assert parse_wind_mph("10 mph") == 10
    assert parse_wind_mph("5 to 10 mph") == 7.5
    assert parse_wind_mph("10 to 15 mph with gusts to 25 mph") == 12.5
    assert parse_wind_mph("Calm") == 0

    issue = datetime(2026, 11, 29, 11, 0, tzinfo=NY)
    spans = rip_spans(
        [
            {"name": "REST OF TODAY", "risk": "moderate"},
            {"name": "MONDAY", "risk": "high"},
            {"name": "TUESDAY", "risk": None},
        ],
        issue,
    )
    assert rip_at(spans, datetime(2026, 11, 29, 15, 0, tzinfo=NY)) == "moderate"
    assert rip_at(spans, datetime(2026, 11, 30, 12, 0, tzinfo=NY)) == "high"
    assert rip_at(spans, datetime(2026, 12, 1, 12, 0, tzinfo=NY)) is None

    sample = (
        "$$\nFLZ\nIncluding the beaches of Satellite Beach\n"
        ".REST OF TODAY...\nRip Current Risk*...........Moderate.\n"
        ".MONDAY...\nRip Current Risk*...........High.\n"
        "&&\n* High Risk - ignore this legend\n"
    )
    parsed = parse_srf(sample, datetime(2026, 11, 29, 16, 0, tzinfo=UTC))
    assert rip_at(parsed, datetime(2026, 11, 29, 15, 0, tzinfo=NY)) == "moderate"
    assert rip_at(parsed, datetime(2026, 11, 30, 9, 0, tzinfo=NY)) == "high"

    rows = parse_ndbc(
        "#YY  MM DD hh mm WDIR WSPD GST  WVHT   DPD   APD MWD   PRES  ATMP  WTMP  DEWP  VIS PTDY  TIDE\n"
        "2026 11 29 19 26 MM MM MM 0.6 9 3.8 100 MM MM 22.8 MM MM MM MM\n"
    )
    obs = observation_from_rows(rows)
    assert obs["wave_ft"] == 2.0
    assert obs["period_s"] == 9
    assert obs["direction_deg"] == 100
    assert obs["water_f"] == 73

    for color in ("green", "blue", "red"):
        for rip in ("low", "moderate", "high", None):
            for dead in (True, False, None):
                for wave in (0.5, 2.0, 5.0, None):
                    insight = build_insight(color, wave, "SSE at 10 mph (cross-onshore)", rip, dead)
                    spots = build_spots(color, wave, rip, dead)
                    assert_clean(insight["headline"])
                    assert_clean(insight["sentence"])
                    assert ". " not in insight["sentence"].rstrip(".")
                    for spot in spots.values():
                        assert spot["tag"] in ("More consequence", "Scout first")
                        assert len(spot["bullets"]) == 3
                        assert_clean(spot["tag"])
                        for bullet in spot["bullets"]:
                            assert_clean(bullet)
    print("self-test ok")


def blank_source(name):
    return source_block(name, False, True, None, "not loaded")


def fetch_waves(previous, now):
    errors = []
    obs = None
    for station in BUOYS:
        try:
            obs = fetch_buoy(station)
            break
        except Exception as exc:
            errors.append(f"{station}: {short_error(exc)}")
    if obs:
        age = now.astimezone(UTC) - obs["time"]
        stale = age > timedelta(hours=3)
        detail = obs["station"]
        if stale:
            detail += " observation older than 3 hours"
        return obs, source_block(
            f"NDBC {obs['station']}",
            True,
            stale,
            obs["time"].astimezone(NY).isoformat(timespec="seconds"),
            None,
            detail,
        )
    prev = (previous or {}).get("surf") or {}
    temps = (previous or {}).get("temps") or {}
    if prev.get("height_ft") is None and temps.get("water_f") is None:
        return None, source_block("NDBC 41113", False, True, None, "; ".join(errors) or "no buoy data")
    kept = {
        "time": None,
        "wave_ft": prev.get("height_ft"),
        "period_s": prev.get("period_s"),
        "direction_deg": prev.get("direction_deg"),
        "water_f": temps.get("water_f"),
        "station": "previous",
    }
    return kept, source_block(
        "NDBC 41113",
        False,
        True,
        previous_source_time(previous, "waves"),
        "; ".join(errors) or "kept last waves",
        "previous",
    )


def fetch_forecast_urls():
    try:
        points = fetch_json(f"https://api.weather.gov/points/{LAT},{LON}")
        props = points["properties"]
        return props["forecastHourly"], props["forecastGridData"], f"{props['gridId']} {props['gridX']},{props['gridY']}"
    except Exception:
        return HOURLY_FALLBACK, GRID_FALLBACK, "MLB 58,56"


def fetch_wind(previous, now):
    hourly_url, grid_url, grid_label = fetch_forecast_urls()
    forecast_hours = {}
    air_hours = {}
    error = None
    fetched_at = None
    try:
        payload = fetch_json(hourly_url)
        fetched_at = now.astimezone(NY).isoformat(timespec="seconds")
        for period in payload.get("properties", {}).get("periods") or []:
            try:
                start = datetime.fromisoformat(period["startTime"]).astimezone(NY).replace(
                    minute=0, second=0, microsecond=0
                )
            except (TypeError, ValueError):
                continue
            mph = parse_wind_mph(period.get("windSpeed"))
            deg = direction_degrees(period.get("windDirection"))
            if mph is None:
                continue
            compass = str(period.get("windDirection") or "").strip().upper() or (
                nearest_compass(deg) if deg is not None else None
            )
            forecast_hours[start] = {
                "mph": mph,
                "deg": deg if deg is not None else direction_degrees(compass),
                "compass": compass if compass in COMPASS else nearest_compass(deg) if deg is not None else None,
                "source": "hourly-forecast",
            }
            if period.get("temperature") is not None:
                air_hours[start] = period.get("temperature")
    except Exception as exc:
        error = short_error(exc)

    grid_wind = {}
    grid_dir = {}
    grid_air = {}
    try:
        grid = fetch_json(grid_url)
        props = grid.get("properties") or {}
        grid_wind = expand_grid((props.get("windSpeed") or {}).get("values"))
        grid_dir = expand_grid((props.get("windDirection") or {}).get("values"))
        grid_air = expand_grid((props.get("temperature") or {}).get("values"))
    except Exception as exc:
        if error is None:
            error = None
        grid_error = short_error(exc)
        if not forecast_hours:
            error = error or grid_error

    previous_hours = {}
    for hour in (previous or {}).get("hourly") or []:
        try:
            start = datetime.fromisoformat(hour["start"])
        except (KeyError, TypeError, ValueError):
            continue
        if hour.get("wind_speed_kt") is not None:
            previous_hours[start] = hour

    def wind_for(start):
        if start in forecast_hours:
            item = forecast_hours[start]
            kt = round_half_up(item["mph"] * KT_PER_MPH, 2)
            return item["mph"], kt, item["deg"], item["compass"], item["source"]
        utc_key = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        if utc_key in grid_wind and utc_key in grid_dir and grid_dir[utc_key] is not None:
            mph = float(grid_wind[utc_key]) * MPH_PER_KMH
            deg = float(grid_dir[utc_key]) % 360
            kt = round_half_up(mph * KT_PER_MPH, 2)
            return mph, kt, deg, nearest_compass(deg), "gridpoint"
        prev = previous_hours.get(start)
        if prev:
            return (
                prev.get("wind_speed_mph"),
                prev.get("wind_speed_kt"),
                prev.get("wind_direction_deg"),
                prev.get("wind_direction_compass"),
                "previous",
            )
        return None, None, None, None, None

    def air_for(start):
        if start in air_hours and air_hours[start] is not None:
            return int(round_half_up(float(air_hours[start]), 0)), False
        utc_key = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        if utc_key in grid_air and grid_air[utc_key] is not None:
            return int(round_half_up(float(grid_air[utc_key]) * 9 / 5 + 32, 0)), False
        prev = previous_hours.get(start)
        if prev and prev.get("air_f") is not None:
            return prev["air_f"], True
        temps = (previous or {}).get("temps") or {}
        if temps.get("air_f") is not None:
            return temps["air_f"], True
        return None, True

    fresh = bool(forecast_hours) or bool(grid_wind)
    stale = not fresh
    if fresh:
        fetched_at = fetched_at or now.astimezone(NY).isoformat(timespec="seconds")
    else:
        fetched_at = previous_source_time(previous, "wind")
    block = source_block(
        f"NWS MLB hourly {grid_label}",
        fresh,
        stale,
        fetched_at,
        None if fresh else (error or "no wind forecast"),
        None if fresh else "previous" if previous_hours else None,
    )
    return wind_for, air_for, block


def fetch_tides(previous, now):
    begin = (now - timedelta(days=1)).date()
    end = (now + timedelta(days=2)).date()
    try:
        curve_payload = fetch_json(tide_url("30", begin, end), accept="application/json")
        hilo_payload = fetch_json(tide_url("hilo", begin, end), accept="application/json")
        if curve_payload.get("error"):
            raise RuntimeError(curve_payload["error"].get("message") or "tide curve failed")
        if hilo_payload.get("error"):
            raise RuntimeError(hilo_payload["error"].get("message") or "tide extremes failed")
        points = []
        for item in curve_payload.get("predictions") or []:
            points.append(
                {
                    "dt": parse_tide_time(item["t"]),
                    "ft": round_half_up(float(item["v"]), 2),
                }
            )
        extremes = []
        for item in hilo_payload.get("predictions") or []:
            kind = item.get("type")
            if kind not in ("H", "L"):
                continue
            extremes.append(
                {
                    "dt": parse_tide_time(item["t"]),
                    "ft": round_half_up(float(item["v"]), 2),
                    "type": kind,
                }
            )
        points.sort(key=lambda item: item["dt"])
        extremes.sort(key=lambda item: item["dt"])
        if not points or not extremes:
            raise RuntimeError("tide response was empty")
        return points, extremes, source_block(
            "CO-OPS 8721604",
            True,
            False,
            now.astimezone(NY).isoformat(timespec="seconds"),
            None,
            "MLLW, Port Canaveral Trident Pier",
        )
    except Exception as exc:
        prev_curve = []
        prev_extremes = []
        tide = (previous or {}).get("tide") or {}
        for item in tide.get("curve") or []:
            try:
                prev_curve.append(
                    {"dt": datetime.fromisoformat(item["time"]), "ft": item["ft"]}
                )
            except (KeyError, TypeError, ValueError):
                continue
        for key, kind in (("next_high", "H"), ("next_low", "L")):
            item = tide.get(key) or {}
            if item.get("time"):
                try:
                    prev_extremes.append(
                        {
                            "dt": datetime.fromisoformat(item["time"]),
                            "ft": item.get("height_ft"),
                            "type": kind,
                        }
                    )
                except ValueError:
                    continue
        for item in tide.get("extremes") or []:
            try:
                prev_extremes.append(
                    {
                        "dt": datetime.fromisoformat(item["time"]),
                        "ft": item.get("height_ft"),
                        "type": item.get("type"),
                    }
                )
            except (TypeError, ValueError):
                continue
        stale = bool(prev_curve or prev_extremes)
        return prev_curve, prev_extremes, source_block(
            "CO-OPS 8721604",
            False,
            True,
            previous_source_time(previous, "tides"),
            short_error(exc),
            "previous" if stale else None,
        )


def fetch_rip(previous, now):
    try:
        listing = fetch_json(SRF_LIST, accept="application/ld+json, application/geo+json")
        graph = listing.get("@graph") or []
        graph.sort(key=lambda item: item.get("issuanceTime") or "", reverse=True)
        if not graph:
            raise RuntimeError("no SRF products")
        product = fetch_json(graph[0]["@id"])
        text = product.get("productText") or ""
        issued = datetime.fromisoformat(product.get("issuanceTime") or graph[0]["issuanceTime"])
        spans = parse_srf(text, issued)
        if not spans:
            raise RuntimeError("SRF had no rip risk for Satellite Beach")
        return spans, source_block(
            "NWS Melbourne SRF",
            True,
            False,
            issued.astimezone(NY).isoformat(timespec="seconds"),
            None,
            "Southern Brevard Barrier Islands",
        )
    except Exception as exc:
        spans = (previous or {}).get("rip_spans") or []
        return spans, source_block(
            "NWS Melbourne SRF",
            False,
            True,
            previous_source_time(previous, "rip"),
            short_error(exc),
            "previous" if spans else None,
        )


def tide_state(moment, extremes):
    future = [item for item in extremes if item["dt"] > moment]
    if not future:
        return None
    return "falling" if future[0]["type"] == "L" else "rising"


def next_extreme(extremes, moment, kind):
    future = [item for item in extremes if item["type"] == kind and item["dt"] >= moment]
    return future[0] if future else None


def extreme_json(item, today):
    if item is None:
        return None
    return {
        "time": item["dt"].isoformat(timespec="seconds"),
        "time_label": format_clock(item["dt"], with_day=True, today=today),
        "height_ft": item["ft"],
    }


def build_document(now, waves, wind_for, air_for, curve, extremes, rip_spans_list, sources):
    today = now.astimezone(NY)
    today_date = today.date()
    wave_ft = None if not waves else waves.get("wave_ft")
    period_s = None if not waves else waves.get("period_s")
    direction = None if not waves else waves.get("direction_deg")
    water_f = None if not waves else waves.get("water_f")
    compass = nearest_compass(direction) if direction is not None else None
    low_ft, high_ft = (None, None) if wave_ft is None else height_range(wave_ft)
    range_label = None if low_ft is None else f"{low_ft}-{high_ft} ft"
    size = None if wave_ft is None else size_label(wave_ft)
    lows = [item["dt"] for item in extremes if item["type"] == "L"]

    # Cover today 6 AM-6 PM and tomorrow through 6 PM so the board
    # still has an hour after midnight, until the next morning run.
    hours = []
    for day_offset, last_hour in ((0, 23), (1, 18)):
        day = today_date + timedelta(days=day_offset)
        for hour in range(0, last_hour + 1):
            start = local_hour(day, hour)
            if start is None:
                continue
            mph, kt, deg, wind_compass, wind_source = wind_for(start)
            klass = wind_class(deg) if deg is not None else None
            if kt is not None:
                kt = round_half_up(float(kt), 2)
            dead = is_dead_low(start, lows)
            rip = rip_at(rip_spans_list, start + timedelta(minutes=30))
            color, reasons = rate_hour(wave_ft, kt, klass, rip, dead)
            phrase = wind_phrase(mph, wind_compass, klass)
            air_f, _air_stale = air_for(start)
            entry = {
                "start": start.isoformat(timespec="seconds"),
                "date": day.isoformat(),
                "hour": hour,
                "label": hour_label(hour),
                "color": color,
                "label_status": BAR[color],
                "chip_status": CHIP[color],
                "reasons": reasons,
                "wind_speed_mph": None if mph is None else round_half_up(float(mph), 1),
                "wind_speed_kt": kt,
                "wind_direction_deg": None if deg is None else int(round_half_up(deg, 0)) % 360,
                "wind_direction_compass": wind_compass,
                "wind_class": klass,
                "wind_source": wind_source,
                "air_f": air_f,
                "rip_risk": rip,
                "dead_low": dead,
                "insight": build_insight(color, wave_ft, phrase, rip, dead),
                "spots": build_spots(color, wave_ft, rip, dead),
            }
            hours.append(entry)

    bar_hours = [
        hour for hour in hours if hour["date"] == today_date.isoformat() and 6 <= hour["hour"] <= 18
    ]
    current = None
    for hour in hours:
        start = datetime.fromisoformat(hour["start"])
        if start <= today < start + timedelta(hours=1):
            current = hour
            break
    if current is None and bar_hours:
        current = bar_hours[-1]

    current_color = current["color"] if current else "blue"
    current_phrase = None
    current_wind = {
        "speed_mph": None,
        "speed_kt": None,
        "direction_deg": None,
        "direction_compass": None,
        "class": None,
    }
    current_air = None
    current_rip = rip_at(rip_spans_list, today)
    current_dead = None
    if current:
        current_wind = {
            "speed_mph": current["wind_speed_mph"],
            "speed_kt": current["wind_speed_kt"],
            "direction_deg": current["wind_direction_deg"],
            "direction_compass": current["wind_direction_compass"],
            "class": current["wind_class"],
        }
        current_phrase = wind_phrase(
            current["wind_speed_mph"], current["wind_direction_compass"], current["wind_class"]
        )
        current_air = current["air_f"]
        current_rip = current["rip_risk"]
        current_dead = current["dead_low"]

    state = tide_state(today, extremes)
    high = next_extreme(extremes, today, "H")
    low = next_extreme(extremes, today, "L")
    window_end = today + timedelta(hours=18)
    for item in (high, low):
        if item and item["dt"] + timedelta(hours=2) > window_end:
            window_end = item["dt"] + timedelta(hours=2)
    window_start = datetime(today_date.year, today_date.month, today_date.day, tzinfo=NY)
    curve_out = [
        {"time": item["dt"].isoformat(timespec="seconds"), "ft": item["ft"]}
        for item in curve
        if window_start <= item["dt"] <= window_end
    ]
    chip_label = range_label or "height unavailable"
    if size and range_label:
        chip_label = f"{range_label} ({size})"

    insight = (
        current["insight"]
        if current
        else build_insight(current_color, wave_ft, current_phrase, current_rip, current_dead)
    )
    spots = (
        current["spots"]
        if current
        else build_spots(current_color, wave_ft, current_rip, current_dead)
    )

    # The published hourly bar is 6 AM through 6 PM local. Keep the extra
    # hours so the page can follow the clock, but the bar field is the
    # 13 displayed hours.
    public_hourly = []
    for hour in bar_hours:
        public_hourly.append(
            {
                "hour": hour["hour"],
                "label": hour["label"],
                "start": hour["start"],
                "color": hour["color"],
                "label_status": hour["label_status"],
                "reasons": hour["reasons"],
                "wind_speed_mph": hour["wind_speed_mph"],
                "wind_speed_kt": hour["wind_speed_kt"],
                "wind_direction_deg": hour["wind_direction_deg"],
                "wind_direction_compass": hour["wind_direction_compass"],
                "wind_class": hour["wind_class"],
                "wind_source": hour["wind_source"],
                "air_f": hour["air_f"],
                "rip_risk": hour["rip_risk"],
                "dead_low": hour["dead_low"],
                "insight": hour["insight"],
                "spots": hour["spots"],
            }
        )

    updated = today.isoformat(timespec="seconds")
    document = {
        "generated_at": updated,
        "timezone": "America/New_York",
        "header": {
            "location": "Hightower Beach Park",
            "area": "Satellite Beach, Brevard County, FL",
            "date": today_date.isoformat(),
            "date_label": format_date_label(today),
            "updated": updated,
            "updated_label": f"{format_clock(today)} {tz_abbrev(today)}",
        },
        "chip": {
            "status": CHIP[current_color],
            "label": chip_label,
            "rating": current_color,
        },
        "surf": {
            "height_ft": wave_ft,
            "range_low_ft": low_ft,
            "range_high_ft": high_ft,
            "range_label": range_label,
            "size_label": size,
            "period_s": period_s,
            "direction_deg": direction,
            "direction_compass": compass,
        },
        "wind": current_wind,
        "tide": {
            "state": state,
            "datum": "MLLW",
            "station": TIDE_STATION,
            "next_high": extreme_json(high, today_date),
            "next_low": extreme_json(low, today_date),
            "curve": curve_out,
            "extremes": [
                {
                    "time": item["dt"].isoformat(timespec="seconds"),
                    "height_ft": item["ft"],
                    "type": item["type"],
                }
                for item in extremes
                if window_start - timedelta(hours=6) <= item["dt"] <= window_end
            ],
        },
        "rip": {
            "risk": current_rip,
            "source": "NWS Melbourne surf zone forecast, Southern Brevard Barrier Islands",
        },
        "temps": {"air_f": current_air, "water_f": water_f},
        "hourly": public_hourly,
        "insight": insight,
        "spots": spots,
        "sources": sources,
        "rip_spans": rip_spans_list,
    }
    for spot in document["spots"].values():
        assert_clean(spot["tag"])
        for bullet in spot["bullets"]:
            assert_clean(bullet)
    assert_clean(document["insight"]["headline"])
    assert_clean(document["insight"]["sentence"])
    assert_clean(document["chip"]["label"])
    return document


def comparable(document):
    """Drop clocks so a rerun with the same conditions does not rewrite the file."""
    copy = json.loads(json.dumps(document))
    copy.pop("generated_at", None)
    header = copy.get("header") or {}
    header.pop("updated", None)
    header.pop("updated_label", None)
    for source in (copy.get("sources") or {}).values():
        if isinstance(source, dict):
            source.pop("fetched_at", None)
    return copy


def write_data(document):
    tmp = DATA_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    tmp.replace(DATA_PATH)


def print_summary(document):
    surf = document["surf"]
    wind = document["wind"]
    print(
        "chip {status} {label} waves {height} ft {period}s {compass} wind {mph} mph {wcompass} {klass}".format(
            status=document["chip"]["status"],
            label=document["chip"]["label"],
            height=surf.get("height_ft"),
            period=surf.get("period_s"),
            compass=surf.get("direction_compass"),
            mph=wind.get("speed_mph"),
            wcompass=wind.get("direction_compass"),
            klass=wind.get("class"),
        )
    )
    for key, source in document["sources"].items():
        state = "stale" if source.get("stale") else "live"
        print(f"source {key}: {state} {source.get('name')} {source.get('error') or ''}".rstrip())
    colors = {}
    for hour in document["hourly"]:
        colors[hour["label"]] = hour["color"][0]
    print("bar " + " ".join(f"{label}:{color}" for label, color in colors.items()))


def main():
    self_test()
    if "--self-test" in sys.argv:
        return 0
    now = datetime.now(NY)
    previous = load_previous()
    waves, wave_source = fetch_waves(previous, now)
    wind_for, air_for, wind_source = fetch_wind(previous, now)
    curve, extremes, tide_source = fetch_tides(previous, now)
    spans, rip_source = fetch_rip(previous, now)
    sources = {
        "waves": wave_source,
        "wind": wind_source,
        "tides": tide_source,
        "rip": rip_source,
    }
    fresh = any(not source.get("stale") for source in sources.values())
    usable = waves or curve or previous
    if not fresh and not usable:
        print("all sources failed and no previous data.json", file=sys.stderr)
        return 1
    document = build_document(now, waves, wind_for, air_for, curve, extremes, spans, sources)
    if previous and comparable(previous) == comparable(document):
        print("conditions unchanged")
        print_summary(previous)
        return 0
    write_data(document)
    print_summary(document)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"rule check failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
