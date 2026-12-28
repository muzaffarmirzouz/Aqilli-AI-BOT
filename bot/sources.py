"""Ma'lumot manbalari: namoz vaqtlari, ob-havo, valyuta kursi."""
import asyncio
import logging
import os
import re
import time
from datetime import date, datetime, timedelta

import aiohttp

from . import db
from .regions import REGIONS

log = logging.getLogger(__name__)
_TIMEOUT = aiohttp.ClientTimeout(total=20)
_HEADERS = {"User-Agent": "Mozilla/5.0 (NamozVaqtiBot)"}

from .config import PRAYER_KEYS  # noqa: E402
# islomapi.uz maydon nomlari -> bizning nomlar
_API_KEYS = {
    "tong_saharlik": "bomdod", "quyosh": "quyosh", "peshin": "peshin",
    "asr": "asr", "shom_iftor": "shom", "hufton": "xufton",
}
_HHMM = re.compile(r"^\d{1,2}:\d{2}$")


async def _get_json(url: str, params: dict | None = None, tries: int = 3):
    last = None
    for i in range(tries):
        try:
            async with aiohttp.ClientSession(timeout=_TIMEOUT, headers=_HEADERS) as s:
                async with s.get(url, params=params) as r:
                    r.raise_for_status()
                    return await r.json(content_type=None)
        except Exception as e:  # tarmoq xatosi — qayta urinamiz
            last = e
            await asyncio.sleep(2 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


# ======================= NAMOZ VAQTLARI =======================
def valid_times(t: dict) -> bool:
    """Barcha 6 vaqt bor, HH:MM formatda va ketma-ket o'sib boradi."""
    try:
        vals = [t[k] for k in PRAYER_KEYS]
    except KeyError:
        return False
    if not all(_HHMM.match(v or "") for v in vals):
        return False
    mins = [int(v.split(":")[0]) * 60 + int(v.split(":")[1]) for v in vals]
    return all(a < b for a, b in zip(mins, mins[1:]))


def _norm_time(v: str) -> str:
    h, m = v.strip()[:5].split(":")
    return f"{int(h):02d}:{int(m):02d}"


def parse_islomapi_item(item: dict) -> tuple[int | None, dict]:
    """Bitta kun yozuvini {'times':{...}, 'hijri': '...'} ko'rinishiga keltiradi."""
    raw = item.get("times") or {}
    times = {}
    for api_k, our_k in _API_KEYS.items():
        if raw.get(api_k):
            times[our_k] = _norm_time(raw[api_k])
    day = item.get("day")
    if not isinstance(day, int):
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(item.get("date", "")))
        day = int(m.group(3)) if m else None
    h = item.get("hijri_date") or {}
    hijri = ""
    if h.get("day") and h.get("month"):
        hijri = f"{h['day']}-{str(h['month']).capitalize()}"
    return day, {"times": times, "hijri": hijri}


async def fetch_month(region: str, year: int, month: int) -> int:
    """islomapi.uz dan oylik taqvimni olib, bazaga yozadi. Saqlangan kunlar sonini qaytaradi."""
    api_name = REGIONS[region][1]
    data = await _get_json("https://islomapi.uz/api/monthly", {"region": api_name, "month": month})
    saved = 0
    for item in data if isinstance(data, list) else []:
        day, rec = parse_islomapi_item(item)
        if day and valid_times(rec["times"]):
            db.save_prayer(region, date(year, month, day).isoformat(), rec, "islomapi")
            saved += 1
    return saved


async def fetch_day(region: str, d: date) -> bool:
    api_name = REGIONS[region][1]
    item = await _get_json(
        "https://islomapi.uz/api/daily", {"region": api_name, "month": d.month, "day": d.day}
    )
    if isinstance(item, list):
        item = item[0] if item else {}
    _, rec = parse_islomapi_item(item)
    if valid_times(rec["times"]):
        db.save_prayer(region, d.isoformat(), rec, "islomapi")
        return True
    return False


async def get_prayer(region: str, d: date) -> dict | None:
    """Faqat bazadagi jadvaldan (prayer_data/*.csv yoki /oylik orqali kiritilgan). Topilmasa None.
    PRAYER_ONLINE=1 bo'lsa, jadvalda yo'q kunlar islomapi.uz dan olinadi."""
    rec = db.load_prayer(region, d.isoformat())
    if rec or os.getenv("PRAYER_ONLINE", "0") != "1":
        return rec
    try:
        await fetch_month(region, d.year, d.month)
    except Exception as e:
        log.warning("oylik olinmadi %s %s: %s", region, d, e)
    return db.load_prayer(region, d.isoformat())


# ======================= OB-HAVO (Open-Meteo, kalitsiz) =======================
WMO = {
    0: ("☀️", "Ochiq osmon"), 1: ("🌤", "Asosan ochiq"), 2: ("⛅", "Qisman bulutli"),
    3: ("☁️", "Bulutli"), 45: ("🌫", "Tuman"), 48: ("🌫", "Qirovli tuman"),
    51: ("🌦", "Yengil shivalama"), 53: ("🌦", "Shivalama"), 55: ("🌧", "Kuchli shivalama"),
    56: ("🌧", "Muzli shivalama"), 57: ("🌧", "Muzli shivalama"),
    61: ("🌦", "Yengil yomg'ir"), 63: ("🌧", "Yomg'ir"), 65: ("🌧", "Kuchli yomg'ir"),
    66: ("🌧", "Muzli yomg'ir"), 67: ("🌧", "Muzli yomg'ir"),
    71: ("🌨", "Yengil qor"), 73: ("🌨", "Qor"), 75: ("❄️", "Kuchli qor"), 77: ("🌨", "Qor donachalari"),
    80: ("🌦", "Jala"), 81: ("🌧", "Kuchli jala"), 82: ("⛈", "Juda kuchli jala"),
    85: ("🌨", "Qor jala"), 86: ("❄️", "Kuchli qor jala"),
    95: ("⛈", "Momaqaldiroq"), 96: ("⛈", "Do'lli momaqaldiroq"), 99: ("⛈", "Kuchli do'l"),
}
_cache: dict[str, tuple[float, object]] = {}


def wmo(code) -> tuple[str, str]:
    return WMO.get(int(code or 0), ("🌡", "—"))


def _r(v):
    return None if v is None else round(v)


async def get_weather(region: str) -> dict:
    """{'now': {...}, 'days': {'YYYY-MM-DD': {...}}}"""
    key = f"w:{region}"
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 1200:
        return hit[1]
    _, _, lat, lon = REGIONS[region]
    j = await _get_json(
        "https://api.open-meteo.com/v1/forecast",
        {
            "latitude": lat, "longitude": lon, "timezone": "Asia/Tashkent", "forecast_days": 5,
            "wind_speed_unit": "ms",
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                     "precipitation_probability_max,wind_speed_10m_max,apparent_temperature_max",
        },
    )
    res = {"now": j.get("current", {}), "days": {}}
    d = j.get("daily", {})
    for i, day in enumerate(d.get("time", [])):
        res["days"][day] = {
            "code": d["weather_code"][i],
            "tmax": round(d["temperature_2m_max"][i]),
            "tmin": round(d["temperature_2m_min"][i]),
            "rain": d.get("precipitation_probability_max", [None] * 9)[i],
            "wind": d.get("wind_speed_10m_max", [None] * 9)[i],
            "feels": _r(d.get("apparent_temperature_max", [None] * 9)[i]),
        }
    _cache[key] = (time.time(), res)
    return res


# ======================= VALYUTA (Markaziy bank) =======================
CCYS = ("USD", "RUB", "EUR", "CNY", "KZT")  # ko'rsatiladigan valyutalar (tartibi bilan)
_RATE_TIMEOUT = aiohttp.ClientTimeout(total=8)


async def _fetch_json(url: str):
    """Bitta qisqa urinish (qayta urinish va uzoq kutish yo'q)."""
    async with aiohttp.ClientSession(timeout=_RATE_TIMEOUT, headers=_HEADERS) as s:
        async with s.get(url) as r:
            r.raise_for_status()
            return await r.json(content_type=None)


async def _cbu_rate(ccy: str, ds: str):
    try:
        j = await _fetch_json(f"https://cbu.uz/uz/arkhiv-kursov-valyut/json/{ccy}/{ds}/")
        it = j[0] if isinstance(j, list) else j
        return ccy, {
            "rate": float(it["Rate"]),
            "diff": float(it.get("Diff") or 0),
            "date": it.get("Date", ""),  # "07.10.2026" — kurs amal qiladigan sana
        }
    except Exception as e:
        log.warning("kurs olinmadi %s: %s %r", ccy, ds, e)
        return ccy, None


async def _nbu_rates() -> dict:
    """Zaxira: nbu.uz ro'yxatidagi Markaziy bank kursi (cb_price) — faqat bugungi kun uchun."""
    out = {}
    try:
        j = await _fetch_json("https://nbu.uz/en/exchange-rates/json/")
        for it in j:
            ccy = str(it.get("code", "")).upper()
            if ccy in CCYS and it.get("cb_price"):
                out[ccy] = {"rate": float(it["cb_price"]), "diff": 0.0,
                            "date": str(it.get("date", ""))[:10]}
    except Exception as e:
        log.warning("zaxira kurs (nbu.uz) olinmadi: %r", e)
    return out


async def _cbu_all() -> dict:
    """Zaxira: cbu.uz'ning sanasiz umumiy ro'yxati (eng so'nggi kurslar)."""
    out = {}
    try:
        j = await _fetch_json("https://cbu.uz/uz/arkhiv-kursov-valyut/json/")
        for it in j:
            ccy = str(it.get("Ccy", "")).upper()
            if ccy in CCYS:
                out[ccy] = {"rate": float(it["Rate"]), "diff": float(it.get("Diff") or 0),
                            "date": it.get("Date", "")}
    except Exception as e:
        log.warning("zaxira kurs (cbu.uz umumiy) olinmadi: %r", e)
    return out


_INTL = (
    ("open.er-api.com", "https://open.er-api.com/v6/latest/USD"),
    ("jsdelivr (fawazahmed0)", "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json"),
)


def _intl_parse(j: dict) -> dict:
    """USD asosidagi kurslardan so'mdagi USD/EUR/RUB ni hisoblaydi."""
    r = j.get("rates") or j.get("usd") or {}
    r = {k.upper(): float(v) for k, v in r.items() if isinstance(v, (int, float))}
    uzs = r.get("UZS")
    if not uzs:
        return {}
    ds = _today_tz().strftime("%d.%m.%Y")
    out = {"USD": {"rate": round(uzs, 2), "diff": 0.0, "date": ds, "src": "xalqaro"}}
    for c in CCYS[1:]:
        if r.get(c):
            out[c] = {"rate": round(uzs / r[c], 2), "diff": 0.0, "date": ds, "src": "xalqaro"}
    return out


async def _intl_rates() -> dict:
    """Oxirgi zaxira: xalqaro manbalar (O'zbekiston saytlari server uchun yopiq bo'lsa).
    Markaziy bank kursiga yaqin, lekin aynan bir xil emas — matnda «xalqaro kurs» deb ko'rsatiladi."""
    for name, url in _INTL:
        try:
            out = _intl_parse(await _fetch_json(url))
            if out:
                return out
        except Exception as e:
            log.warning("zaxira kurs (%s) olinmadi: %r", name, e)
    return {}


def _today_tz() -> date:
    from .config import TZ
    from datetime import datetime
    return datetime.now(TZ).date()


def _remember(out: dict):
    """Oxirgi muvaffaqiyatli olingan kursni bazaga yozamiz (manbalar ishlamay qolsa — shu ishlatiladi)."""
    try:
        import json
        db.kv_set("rates_last", json.dumps(out, ensure_ascii=False))
    except Exception:
        pass


def last_known_rates() -> dict:
    try:
        import json
        v = db.kv_get("rates_last")
        out = json.loads(v) if v else {}
        return out if _is_cbu(out) else {}
    except Exception:
        return {}


def _is_cbu(out: dict) -> bool:
    """Faqat Markaziy bank kursi: xalqaro/boshqa manbadan kelgani rad etiladi."""
    return bool(out) and "USD" in out and all(not v.get("src") for v in out.values())


async def get_rates(d: date | None = None, fallback_last: bool = False) -> dict:
    """FAQAT O'zR Markaziy banki kursi. Boshqa manba (nbu.uz, xalqaro saytlar) ISHLATILMAYDI.
    Manbalar: 1) O'zbekistondagi kompyuter cbu.uz'dan olib yuborgan kurs, 2) cbu.uz to'g'ridan-to'g'ri.
    MB yangi kurs e'lon qilmagan kunlarda (dam olish) — MB'ning oxirgi e'lon qilgan kursi (3 kungacha).
    Hech biri bo'lmasa — {} qaytadi: kurs HECH KIMGA ko'rsatilmaydi."""
    from . import kurs_push
    today = _today_tz()
    dd = d or today
    ds = dd.isoformat()
    key = f"r:{ds}"
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < (600 if hit[1] else 90) and (not hit[1] or _is_cbu(hit[1])):
        return hit[1]
    out = kurs_push.get(ds)                       # kompyuterdan kelgan, aynan shu sana uchun MB kursi
    if not _is_cbu(out) and dd <= today:
        got = {c: v for c, v in await asyncio.gather(*(_cbu_rate(c, ds) for c in CCYS)) if v}
        out = got if _is_cbu(got) else {}
        if not out:
            allr = await _cbu_all()               # cbu.uz umumiy ro'yxati (eng so'nggi MB kursi)
            try:
                okd = datetime.strptime(allr.get("USD", {}).get("date", ""), "%d.%m.%Y").date() <= dd
            except Exception:
                okd = False
            out = allr if (_is_cbu(allr) and okd) else {}
    if not _is_cbu(out):
        out = kurs_push.latest(ds)                # MB'ning shu sanagacha oxirgi e'lon qilgan kursi
    if not _is_cbu(out):
        out = {}
    _cache[key] = (time.time(), out)
    if out and dd == today:
        _remember(out)
    return out


async def diagnose_rates() -> str:
    """Har bir kurs manbasini alohida tekshiradi (admin uchun)."""
    ds = _today_tz().isoformat()
    lines = [f"💵 <b>Kurs manbalarini tekshirish</b> ({ds})"]
    checks = (
        ("cbu.uz (sana bo'yicha)", f"https://cbu.uz/uz/arkhiv-kursov-valyut/json/USD/{ds}/"),
        ("cbu.uz (umumiy)", "https://cbu.uz/uz/arkhiv-kursov-valyut/json/"),
    )
    for name, url in checks:
        t = time.time()
        try:
            j = await _fetch_json(url)
            n = len(j) if isinstance(j, list) else 1
            lines.append(f"✅ {name} — {time.time() - t:.1f} s, {n} ta yozuv")
        except Exception as e:
            lines.append(f"❌ {name} — {type(e).__name__}: {str(e)[:120]}")
    from . import kurs_push
    lines.append(kurs_push.status())
    cur = await get_rates()
    lines.append("\n✅ Botdagi bugungi MB kursi: " + (f"1 USD = {cur['USD']['rate']} ({cur['USD'].get('date', '')})"
                 if cur.get("USD") else "YO'Q — kurs hech kimga yuborilmayapti"))
    last = last_known_rates().get("USD")
    lines.append(f"\n🗂 Oxirgi saqlangan kurs: " + (f"1 USD = {last['rate']} ({last.get('date', '')})" if last else "yo'q"))
    return "\n".join(lines)


def tomorrow(today: date) -> date:
    return today + timedelta(days=1)
