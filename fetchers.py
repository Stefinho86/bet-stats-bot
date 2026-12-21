import csv
import html
import io
import json
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import requests as std_requests

try:
    from curl_cffi import requests as cffi_requests
    HTTP = cffi_requests.Session(impersonate="chrome")
    USING_CFFI = True
except Exception:
    HTTP = std_requests.Session()
    HTTP.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    USING_CFFI = False

from config import LEAGUES_CONFIG, ROLLING_DAYS, TZ, ODDS_API_KEY, FOOTBALL_DATA_KEY
from database import (
    SessionLocal, Match, TeamStat, ExternalScorer,
    MatchHistory, InternalTeamStat, InternalPlayerStat, PlayerCache, Prediction
)

logger = logging.getLogger(__name__)
TSDB_KEY = "123"
WIKI_API_HEADERS = {
    "User-Agent": "BetStatsTelegramBot/9.0 (https://railway.app; contact: admin@betstats.it)",
    "Accept": "application/json",
}
WIKI_SPARQL_HEADERS = {
    "User-Agent": "BetStatsTelegramBot/9.0 (https://railway.app; contact: admin@betstats.it)",
    "Accept": "application/sparql-results+json",
}

_SYNC_LOCK = threading.Lock()
SYNC_STATUS = {
    "running": False,
    "started_at": None,
    "last_finished": None,
    "last_counts": {},
}

_THESCORE_DISCOVERED_SLUGS: dict[str, str] = {}

# Tutte le varianti possibili per riconoscere ed ESCLUDERE i portieri ovunque
GK_CODES = {"g", "gk", "por", "pt", "goalkeeper", "portiere", "goalie", "torwart", "gardien", "portero"}


def window_dates() -> list[str]:
    """7 giorni di calendario di Roma: oggi compreso, il giorno già passato non c'è."""
    today = datetime.now(TZ).date()
    return [(today + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(ROLLING_DAYS)]


def now_utc_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def apply_upcoming(query):
    """Solo partite della finestra il cui calcio d'inizio non è ancora passato."""
    dates = window_dates()
    now = now_utc_naive()
    return query.filter(
        Match.match_date >= dates[0],
        Match.match_date <= dates[-1],
        Match.status == "SCHEDULED",
        (Match.kickoff_utc.is_(None)) | (Match.kickoff_utc > now),
    )


def purge_outside_window(db):
    """Toglie i giorni fuori dai 7 e ogni evento il cui orario di inizio è già passato."""
    dates = window_dates()
    now = now_utc_naive()
    db.query(Match).filter(Match.match_date < dates[0]).delete(synchronize_session=False)
    db.query(Match).filter(Match.match_date > dates[-1]).delete(synchronize_session=False)
    db.query(Match).filter(Match.kickoff_utc.isnot(None), Match.kickoff_utc <= now).delete(synchronize_session=False)
    db.commit()


def is_goalkeeper(pos_str: str) -> bool:
    if not pos_str:
        return False
    p = pos_str.strip().lower()
    if p in GK_CODES:
        return True
    return any(w in p for w in ("goalkeep", "portier", "goalie", "portero", "gardien", "torwart"))


THESCORE_LEAGUES = {
    "football": {
        "ita.1": ("it", "Serie A", ["seri", "serie_a", "ita"]),
        "esp.1": ("es", "La Liga", ["spa"]),
        "eng.1": ("en", "Premier League", ["epl"]),
        "eng.2": ("en", "Championship", ["ech", "efl_championship"]),
        "eng.fa": ("en", "FA Cup", ["eng_fed"]),
        "eng.league_cup": ("en", "EFL Cup", ["eng_lg_cup"]),
        "fra.1": ("fr", "Ligue 1", ["fran"]),
        "ger.1": ("de", "Bundesliga", ["bund"]),
        "ned.1": ("nl", "Eredivisie", ["ned"]),
        "por.1": ("pt", "Primeira Liga", ["por"]),
        "tur.1": ("tr", "Süper Lig", ["tur"]),
        "sco.1": ("sc", "Premiership", ["sco"]),
        "usa.1": ("us", "MLS", ["mls"]),
        "uefa.champions": ("eu", "Champions League", ["chlg"]),
        "uefa.europa": ("eu", "Europa League", ["uefa"]),
        "fifa.world": ("fifa", "Coppa del Mondo FIFA", ["wcup"]),
    },
    "basketball": {
        "nba": ("us", "NBA", ["nba"]),
    },
    "tennis": {
        "atp": ("atp", "ATP Tour", ["atp"]),
        "wta": ("wta", "WTA Tour", ["wta"]),
    },
}

FD_UK_MAIN = {
    "ita.1": ("I1", "Serie A"),
    "ita.2": ("I2", "Serie B"),
    "eng.1": ("E0", "Premier League"),
    "eng.2": ("E1", "Championship"),
    "eng.3": ("E2", "League One"),
    "eng.4": ("E3", "League Two"),
    "eng.5": ("EC", "National League"),
    "esp.1": ("SP1", "La Liga"),
    "esp.2": ("SP2", "La Liga 2"),
    "ger.1": ("D1", "Bundesliga"),
    "ger.2": ("D2", "2. Bundesliga"),
    "fra.1": ("F1", "Ligue 1"),
    "fra.2": ("F2", "Ligue 2"),
    "ned.1": ("N1", "Eredivisie"),
    "bel.1": ("B1", "Pro League"),
    "por.1": ("P1", "Primeira Liga"),
    "tur.1": ("T1", "Süper Lig"),
    "sco.1": ("SC0", "Premiership"),
    "sco.2": ("SC1", "Championship"),
    "sco.3": ("SC2", "League One"),
    "sco.4": ("SC3", "League Two"),
}

FD_UK_EXTRA = {
    "den.1": ("DNK", "Superliga"),
    "nor.1": ("NOR", "Eliteserien"),
    "swe.1": ("SWE", "Allsvenskan"),
    "rou.1": ("ROU", "SuperLiga"),
    "sui.1": ("SWZ", "Super League"),
    "usa.1": ("USA", "MLS"),
    "aut.1": ("AUT", "Bundesliga"),
}

TSDB_LEAGUES = {
    "football": {
        "ita.1": ("it", "Serie A", "4332"),
        "ita.2": ("it", "Serie B", "4394"),
        "ita.coppa_italia": ("it", "Coppa Italia", "4506"),
        "esp.1": ("es", "La Liga", "4335"),
        "esp.2": ("es", "La Liga 2", "4400"),
        "eng.1": ("en", "Premier League", "4328"),
        "eng.2": ("en", "Championship", "4329"),
        "eng.3": ("en", "League One", "4396"),
        "eng.4": ("en", "League Two", "4397"),
        "eng.fa": ("en", "FA Cup", "4482"),
        "fra.1": ("fr", "Ligue 1", "4334"),
        "fra.2": ("fr", "Ligue 2", "4401"),
        "ger.1": ("de", "Bundesliga", "4331"),
        "ger.2": ("de", "2. Bundesliga", "4399"),
        "bel.1": ("be", "Pro League", "4338"),
        "ned.1": ("nl", "Eredivisie", "4337"),
        "sco.1": ("sc", "Premiership", "4330"),
        "tur.1": ("tr", "Süper Lig", "4339"),
        "den.1": ("dk", "Superliga", "4340"),
        "por.1": ("pt", "Primeira Liga", "4344"),
        "nor.1": ("no", "Eliteserien", "4358"),
        "swe.1": ("se", "Allsvenskan", "4347"),
        "rou.1": ("ro", "SuperLiga", "4691"),
        "sui.1": ("ch", "Super League", "4675"),
        "usa.1": ("us", "MLS", "4346"),
        "hun.1": ("hu", "NB I", "4690"),
        "aut.1": ("at", "Bundesliga", "4621"),
        "uefa.champions": ("eu", "Champions League", "4480"),
        "uefa.europa": ("eu", "Europa League", "4481"),
        "uefa.europa.conf": ("eu", "Conference League", "5071"),
    },
    "basketball": {
        "nba": ("us", "NBA", "4387"),
        "lba": ("it", "Serie A LBA", "4408"),
        "ita_a2": ("it", "Serie A2", "4979"),
        "euroleague": ("eu", "Eurolega", "4546"),
        "eurocup": ("eu", "EuroCup", "4831"),
        "bcl": ("eu", "FIBA Champions League", "4888"),
    },
}

SLAM_KEYWORDS = ("australian open", "french open", "roland garros", "wimbledon", "us open")

TEAM_ALIASES = {
    "man united": "manchester united",
    "man utd": "manchester united",
    "man city": "manchester city",
    "nott m forest": "nottingham forest",
    "nottm forest": "nottingham forest",
    "wolves": "wolverhampton",
    "wolverhampton wanderers": "wolverhampton",
    "spurs": "tottenham",
    "tottenham hotspur": "tottenham",
    "newcastle united": "newcastle",
    "west ham united": "west ham",
    "brighton and hove albion": "brighton",
    "inter milan": "inter",
    "internazionale": "inter",
    "fc internazionale": "inter",
    "ac milan": "milan",
    "hellas verona": "verona",
    "ath madrid": "atletico madrid",
    "atletico de madrid": "atletico madrid",
    "ath bilbao": "athletic bilbao",
    "athletic club": "athletic bilbao",
    "sociedad": "real sociedad",
    "betis": "real betis",
    "celta": "celta vigo",
    "vallecano": "rayo vallecano",
    "espanyol": "rcd espanyol",
    "ein frankfurt": "eintracht frankfurt",
    "m gladbach": "borussia monchengladbach",
    "borussia m gladbach": "borussia monchengladbach",
    "leverkusen": "bayer leverkusen",
    "dortmund": "borussia dortmund",
    "bayern munchen": "bayern munich",
    "paris sg": "paris saint germain",
    "psg": "paris saint germain",
    "st etienne": "saint etienne",
    "olympique marseille": "marseille",
    "olympique lyonnais": "lyon",
    "olympique lyon": "lyon",
    "sp lisbon": "sporting",
    "sporting cp": "sporting",
    "sporting lisbon": "sporting",
    "psv eindhoven": "psv",
    "az alkmaar": "az",
    "la clippers": "los angeles clippers",
    "la lakers": "los angeles lakers",
    "ea7 emporio armani milano": "olimpia milano",
    "armani milano": "olimpia milano",
    "olimpia milan": "olimpia milano",
    "pallacanestro olimpia milano": "olimpia milano",
    "virtus segafredo bologna": "virtus bologna",
}


def normalize_team_key(name: str) -> str:
    if not name:
        return ""
    s = name.lower().strip()
    for a, b in (("à", "a"), ("á", "a"), ("è", "e"), ("é", "e"), ("ì", "i"), ("í", "i"),
                 ("ò", "o"), ("ó", "o"), ("ù", "u"), ("ú", "u"), ("ü", "u"), ("ö", "o"), ("ä", "a"), ("ñ", "n"), ("ç", "c")):
        s = s.replace(a, b)
    tokens = re.sub(r"[^a-z0-9\s]", " ", s).split()
    noise = {
        "fc", "bc", "cf", "ac", "as", "ssc", "sc", "us", "ss", "afc", "rc", "cd", "ud", "sd",
        "fk", "sk", "bk", "if", "sv", "tsg", "vfb", "vfl", "fsv", "rb", "bsc", "calcio",
        "1907", "1909", "1919", "1899", "04", "05", "98", "1893", "de", "del", "la", "basket", "pallacanestro",
    }
    cleaned = [t for t in tokens if t not in noise]
    base = " ".join(cleaned) if cleaned else " ".join(tokens)
    return TEAM_ALIASES.get(base, base)


def teams_match(name_a: str, name_b: str) -> bool:
    ka, kb = normalize_team_key(name_a), normalize_team_key(name_b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    if (len(ka) >= 4 and ka in kb) or (len(kb) >= 4 and kb in ka):
        return True
    ta, tb = set(ka.split()), set(kb.split())
    stop_cities = {"new", "los", "san", "real", "city", "united", "club", "sporting", "dinamo", "steaua"}
    common = [t for t in (ta & tb) if len(t) >= 4 and t not in stop_cities]
    return len(common) > 0


def _safe_get(url: str, params=None, headers=None, timeout=12, log_err=False, use_std=True):
    client = std_requests if use_std else HTTP
    req_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }
    if headers:
        req_headers.update(headers)
    try:
        r = client.get(url, params=params, headers=req_headers, timeout=timeout)
        if r.status_code == 200:
            txt = (r.text or "").strip()
            if not txt or txt[0] not in ("{", "["):
                return None
            return r.json()
        if log_err:
            logger.warning("HTTP %s su %s (params=%s)", r.status_code, url, params)
    except Exception as e:
        if log_err:
            logger.warning("Eccezione fetch su %s: %s", url, e)
    return None


def _safe_get_text(url: str, params=None, headers=None, timeout=15, use_std=True) -> str | None:
    client = std_requests if use_std else HTTP
    req_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
    if headers:
        req_headers.update(headers)
    try:
        r = client.get(url, params=params, headers=req_headers, timeout=timeout)
        if r.status_code == 200:
            return r.text
    except Exception:
        pass
    return None


def _parse_datetime(iso_str: str):
    if not iso_str:
        now_utc = datetime.now(timezone.utc)
        return now_utc.replace(tzinfo=None), now_utc.astimezone(TZ).strftime("%Y-%m-%d")
    clean = iso_str.strip().replace("Z", "+00:00")
    if " " in clean and "T" not in clean and len(clean) >= 19:
        clean = clean[:19].replace(" ", "T") + "+00:00"
    if "+" not in clean and len(clean) == 19:
        clean += "+00:00"
    dt_utc = datetime.fromisoformat(clean)
    dt_local = dt_utc.astimezone(TZ)
    return dt_utc.replace(tzinfo=None), dt_local.strftime("%Y-%m-%d")


def _parse_fduk_date(date_str: str) -> str | None:
    for fmt in ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_str.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _opt_int(val) -> int | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.lstrip("-").isdigit():
        return int(s)
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return None


def _match_already_exists(db, sport: str, league_code: str, match_date: str, home: str, away: str) -> Match | None:
    existing = db.query(Match).filter_by(sport=sport, league_code=league_code, match_date=match_date).all()
    for m in existing:
        if teams_match(home, m.home_team) and teams_match(away, m.away_team):
            return m
    return None


def _classify_tennis_tournament(title: str, category_name: str = "") -> tuple[str, str, bool, str] | None:
    """Include ATP, WTA, Grand Slam e Challenger/ITF (così anche a fine dicembre mostra i tornei reali in corso!)."""
    full = f"{category_name} {title}".lower()
    if any(x in full for x in ("doubles", "doppio", "junior", "wheelchair")):
        return None

    is_slam = any(k in full for k in SLAM_KEYWORDS)
    if any(k in full for k in ("roland", "french", "clay", "monte", "rome", "roma", "madrid", "barcelona", "buenos", "rio", "bastad", "umag", "kitzbuhel", "antalya")):
        surface = "Clay"
    elif any(k in full for k in ("wimbledon", "grass", "halle", "queen", "mallorca", "stuttgart", "eastbourne")):
        surface = "Grass"
    else:
        surface = "Hard"

    if any(k in full for k in ("challenger", "125", "itf", "m15", "m25", "w15", "w25", "w35", "w50", "w75", "w100", "futures", "utr")):
        return "chal", "challenger", False, surface
    if "wta" in full or "women" in full or "billie jean" in full:
        return "wta", "wta", is_slam, surface
    return "atp", "atp", is_slam, surface


# =====================================================================
# AUTO-DISCOVERY SLUG THESCORE
# =====================================================================
def _discover_thescore_leagues() -> dict[str, str]:
    if _THESCORE_DISCOVERED_SLUGS:
        return _THESCORE_DISCOVERED_SLUGS
    data = _safe_get("https://api.thescore.com/leagues", use_std=True)
    if isinstance(data, list):
        for lg in data:
            slug = (lg.get("slug") or "").strip()
            name = (lg.get("name") or lg.get("short_name") or "").lower()
            sport_name = (lg.get("sport_name") or "").lower()
            if not slug:
                continue
            _THESCORE_DISCOVERED_SLUGS[slug] = name
            if "serie a" in name and ("soccer" in sport_name or "italy" in name or slug == "seri"):
                _THESCORE_DISCOVERED_SLUGS["__SERIE_A__"] = slug
            elif "championship" in name and "eng" in slug:
                _THESCORE_DISCOVERED_SLUGS["__ENG_2__"] = slug
    return _THESCORE_DISCOVERED_SLUGS


def _resolve_working_thescore_slug(league_code: str, slug_candidates: list[str]) -> tuple[str | None, dict[str, dict]]:
    disc = _discover_thescore_leagues()
    ordered = list(slug_candidates)
    if league_code == "ita.1" and disc.get("__SERIE_A__"):
        ordered.insert(0, disc["__SERIE_A__"])
    elif league_code == "eng.2" and disc.get("__ENG_2__"):
        ordered.insert(0, disc["__ENG_2__"])

    for slug in dict.fromkeys(ordered):
        teams = _safe_get(f"https://api.thescore.com/{slug}/teams", use_std=True)
        if isinstance(teams, list) and len(teams) > 0:
            t_map = {}
            for t in teams:
                uri = t.get("api_uri") or f"/{slug}/teams/{t.get('id')}"
                full = (t.get("full_name") or t.get("name") or "").strip()
                abbr = (t.get("abbreviation") or "").strip()
                tid = str(t.get("id") or "")
                info = {"id": tid, "full_name": full, "abbr": abbr}
                t_map[uri] = info
                if tid:
                    t_map[tid] = info
                if abbr:
                    t_map[abbr.upper()] = info
            return slug, t_map
        evs = _safe_get(f"https://api.thescore.com/{slug}/events", use_std=True)
        if isinstance(evs, list):
            return slug, {}
        sched = _safe_get(f"https://api.thescore.com/{slug}/schedule", use_std=True)
        if isinstance(sched, dict) and sched:
            return slug, {}
    return None, {}


# =====================================================================
# =====================================================================
# TENNIS: TenniStack (TennisExplorer è una shell vuota) + TSDB + Odds API
# =====================================================================
def _html_text(fragment: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", fragment or "")
    return re.sub(r"\s+", " ", html.unescape(txt)).strip()


def _name_key(name: str) -> str:
    raw = unicodedata.normalize("NFD", name or "")
    raw = "".join(ch for ch in raw if unicodedata.category(ch) != "Mn").lower()
    parts = re.sub(r"[^a-z\s]", " ", raw).split()
    parts = [p for p in parts if len(p) > 2]
    parts.sort(key=len, reverse=True)
    return parts[0] if parts else ""


def _surface_key(surface: str) -> str:
    s = (surface or "").lower()
    if "grass" in s or "erba" in s:
        return "grass"
    if "clay" in s or "terra" in s:
        return "clay"
    if "indoor" in s or "sintet" in s or "carpet" in s:
        return "indoor"
    return "hard"


def _stack_circuit(badge: str, tournament: str) -> tuple[str, str, bool] | None:
    full = f"{badge} {tournament}".lower()
    if any(k in full for k in ("double", "doppio", "doubles")):
        return None
    is_slam = any(k in full for k in ("australian open", "roland garros", "french open", "wimbledon", "us open"))
    women = any(k in full for k in ("wta", "women", "womens", "femmin")) or bool(re.search(r"\bw\d{2}\b", full))
    if women:
        return "wta", "wta", is_slam
    if "atp" in full and "challenger" not in full and "itf" not in full:
        return "atp", "atp", is_slam
    return "chal", "challenger", False


def _is_stack_match_row(attrs: str) -> bool:
    return bool(
        re.search(r'\bclass="[^"]*\bm\b', attrs)
        or 'class="m ' in attrs
        or 'class="m"' in attrs
    )


def _parse_tennistack_day(html_txt: str, fallback_day: str) -> list[dict]:
    if not html_txt or "data-href" not in html_txt:
        return []
    rows = re.findall(r"<tr\b([^>]*)>([\s\S]*?)</tr>", html_txt, flags=re.I)
    tournament, badge, surface = "Tennis", "", ""
    parsed, pending = [], None
    for attrs, body in rows:
        if "t-head" in attrs:
            surface = ""
            tournament_title = ""
            m_title = re.search(r'class="t-title"[^>]*title="([^"]+)"', body)
            if m_title:
                tournament_title = html.unescape(m_title.group(1))
                if "·" in tournament_title:
                    surface = tournament_title.split("·")[-1].strip()
            if not surface:
                sm = re.search(r'title="(clay|hard|grass|indoor|carpet)"', body, flags=re.I)
                if sm:
                    surface = sm.group(1)
            b_m = re.search(r'tbadge[^>]*>([\s\S]*?)</span>', body, flags=re.I)
            n_m = re.search(r'tname[^>]*>([\s\S]*?)</a>', body, flags=re.I)
            if b_m:
                badge = _html_text(b_m.group(1))
            if n_m:
                tournament = _html_text(n_m.group(1)) or tournament
            pending = None
            continue
        if not _is_stack_match_row(attrs):
            continue
        dead = bool(re.search(r"\b(lose|win|is-live|retired|walkover)\b", attrs))
        href_m = re.search(r'data-href="([^"]+)"', attrs)
        href = html.unescape(href_m.group(1)) if href_m else ""
        name_m = re.search(r'class="nf">([\s\S]*?)</span>', body, flags=re.I)
        name = _html_text(name_m.group(1)) if name_m else ""
        time_m = re.search(r'datetime="([^"]+)"', body)
        kick = time_m.group(1) if time_m else ""
        rnd_m = re.search(r'class="rnd">([\s\S]*?)</span>', body, flags=re.I)
        rnd = _html_text(rnd_m.group(1)) if rnd_m else ""
        if not name or "/" in name:
            pending = None
            continue
        if pending is None:
            if not href:
                continue
            pending = {"href": href, "kick": kick, "name": name, "round": rnd, "dead": dead,
                       "tournament": tournament, "badge": badge, "surface": surface}
            continue
        if href and href != pending["href"]:
            pending = {"href": href, "kick": kick, "name": name, "round": rnd, "dead": dead,
                       "tournament": tournament, "badge": badge, "surface": surface}
            continue
        if pending["dead"] or dead or not pending["kick"]:
            pending = None
            continue
        circuit = _stack_circuit(pending["badge"], pending["tournament"])
        if not circuit:
            pending = None
            continue
        try:
            kickoff_utc, local_date = _parse_datetime(pending["kick"])
        except Exception:
            pending = None
            continue
        c_code, l_code, is_slam = circuit
        parsed.append({
            "href": pending["href"],
            "kickoff_utc": kickoff_utc,
            "local_date": local_date or fallback_day,
            "p1": pending["name"],
            "p2": name,
            "round": pending["round"] or rnd,
            "tournament": pending["tournament"],
            "badge": pending["badge"],
            "surface": pending["surface"] or "",
            "c_code": c_code,
            "l_code": l_code,
            "is_slam": is_slam,
        })
        pending = None
    return parsed


def _cell_wl(cell_html: str):
    m = re.search(r"(\d+)\s*/\s*(\d+)", _html_text(cell_html))
    if not m:
        return None
    return [int(m.group(1)), int(m.group(2))]


def _add_wl(bucket: dict, key: str, pair):
    if not pair:
        return
    prev = bucket.get(key) or [0, 0]
    bucket[key] = [prev[0] + pair[0], prev[1] + pair[1]]


def _parse_tennistack_splits(html_txt: str) -> dict:
    a_s, b_s, a_c, b_c = {}, {}, {}, {}
    season = re.search(r'id="wl-season"[\s\S]*?<table class="t wl-t">([\s\S]*?)</table>', html_txt or "", flags=re.I)
    if season:
        for chunk in re.findall(r"<tr[\s\S]*?</tr>", season.group(1), flags=re.I):
            surf = re.search(r'title="(clay|hard|grass|indoor|carpet)"', chunk, flags=re.I)
            if surf:
                key = surf.group(1).lower()
            elif re.search(r"<td>\s*Total\s*</td>", chunk, flags=re.I):
                key = "total"
            else:
                continue
            cells = re.findall(r'<td class="c">([\s\S]*?)</td>', chunk, flags=re.I)
            if cells:
                a_s[key] = _cell_wl(cells[0]) or [0, 0]
            if len(cells) > 1:
                b_s[key] = _cell_wl(cells[1]) or [0, 0]
    names = [_html_text(x) for x in re.findall(r'class="vs-name">([\s\S]*?)</a>', html_txt or "", flags=re.I)]
    for panel_id, dest in (("wl-career-a", a_c), ("wl-career-b", b_c)):
        panel = re.search(rf'id="{panel_id}"[\s\S]*?<table class="t wl-t">([\s\S]*?)</table>', html_txt or "", flags=re.I)
        if not panel:
            continue
        for chunk in re.findall(r"<tr[\s\S]*?</tr>", panel.group(1), flags=re.I):
            cells = re.findall(r'<td class="c">([\s\S]*?)</td>', chunk, flags=re.I)
            if not cells or not re.search(r"20\d{2}|19\d{2}", _html_text(cells[0])):
                continue
            keys = ("total", "clay", "hard", "indoor", "grass", "carpet")
            for idx, key in enumerate(keys):
                if idx + 1 < len(cells):
                    _add_wl(dest, key, _cell_wl(cells[idx + 1]))
    return {"order": names, "a": {"season": a_s, "career": a_c}, "b": {"season": b_s, "career": b_c}}


def _align_splits(splits: dict, home: str, away: str) -> dict:
    left, right = splits.get("a") or {}, splits.get("b") or {}
    order = splits.get("order") or []
    if order:
        if _name_key(order[0]) and _name_key(home) and _name_key(order[0]) != _name_key(home):
            left, right = right, left
    return {"home": left, "away": right}


def _upsert_tennis_match(db, item: dict) -> bool:
    now = now_utc_naive()
    if item["local_date"] not in set(window_dates()):
        return False
    if item["kickoff_utc"] <= now:
        return False
    ext_id = f"tnstk_{item['href'].strip('/')}"[:120]
    league = item["tournament"][:110]
    if item["round"]:
        league = f"{league} ({item['round']})"[:140]
    else:
        league = league[:140]
    match = db.query(Match).filter_by(external_id=ext_id).first()
    created = False
    if not match:
        dup = _match_already_exists(db, "tennis", item["l_code"], item["local_date"], item["p1"], item["p2"])
        match = dup if dup else Match(external_id=ext_id)
        if not dup:
            db.add(match)
            created = True
    match.sport = "tennis"
    match.country_code = item["c_code"]
    match.league_code = item["l_code"]
    match.league_name = league
    match.match_date = item["local_date"]
    match.kickoff_utc = item["kickoff_utc"]
    match.home_team = item["p1"][:120]
    match.away_team = item["p2"][:120]
    raw_surface = (item.get("surface") or "").strip()
    sk = _surface_key(raw_surface) if raw_surface else ""
    match.surface = {"clay": "Clay", "grass": "Grass", "indoor": "Indoor", "hard": "Hard"}.get(sk, "")
    match.is_slam = item["is_slam"]
    match.status = "SCHEDULED"
    match.updated_at = datetime.utcnow()
    return created


def _enrich_tennis_splits(db, limit: int = 70):
    now = now_utc_naive()
    rows = []
    for m in db.query(Match).filter(Match.sport == "tennis", Match.status == "SCHEDULED").all():
        if not (m.external_id or "").startswith("tnstk_"):
            continue
        if not m.kickoff_utc or m.kickoff_utc <= now:
            continue
        if m.leaders_json and '"home"' in m.leaders_json:
            continue
        rows.append(m)
    rows.sort(key=lambda m: m.kickoff_utc)
    done = 0
    for m in rows[:limit]:
        path = "/" + m.external_id[len("tnstk_"):]
        page = _safe_get_text("https://tennistack.com" + path, timeout=8, use_std=True)
        if not page or "wl-season" not in page:
            continue
        aligned = _align_splits(_parse_tennistack_splits(page), m.home_team, m.away_team)
        aligned["surface"] = _surface_key(m.surface or "")
        m.leaders_json = json.dumps(aligned, ensure_ascii=False)
        done += 1
    if done:
        db.commit()
    return done


def fetch_tennis_7d_all_sources(db, dates_iso: list[str]) -> tuple[int, str]:
    valid_dates = set(dates_iso)
    added = 0
    parsed_total = 0
    now = now_utc_naive()

    for d_iso in dates_iso:
        html_txt = _safe_get_text("https://tennistack.com/", params={"date": d_iso}, timeout=18, use_std=True)
        found = _parse_tennistack_day(html_txt or "", d_iso)
        parsed_total += len(found)
        for item in found:
            if item["local_date"] not in valid_dates or item["kickoff_utc"] <= now:
                continue
            if _upsert_tennis_match(db, item):
                added += 1
        db.commit()

    enriched = _enrich_tennis_splits(db, limit=40)

    for d_iso in dates_iso:
        data = _safe_get(
            f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventsday.php",
            params={"d": d_iso, "s": "Tennis"},
            use_std=True,
        )
        for ev in (data or {}).get("events") or []:
            h_name = (ev.get("strHomeTeam") or "").strip()
            a_name = (ev.get("strAwayTeam") or "").strip()
            if not h_name or not a_name:
                ev_title = (ev.get("strEvent") or "").strip()
                if " vs " in ev_title.lower():
                    pts = re.split(r"\s+vs\.?\s+", ev_title, flags=re.I)
                    if len(pts) == 2:
                        h_name, a_name = pts[0].strip(), pts[1].strip()
            if not h_name or not a_name or "/" in h_name:
                continue
            l_str = ev.get("strLeague") or "Tennis Tour"
            classified = _classify_tennis_tournament(l_str)
            c_code, l_code, is_slam, surface = classified if classified else ("atp", "atp", False, "Hard")
            dt_str = ev.get("strTimestamp") or f"{ev.get('dateEvent', d_iso)}T{ev.get('strTime') or '12:00:00'}Z"
            try:
                kickoff_utc, local_date = _parse_datetime(dt_str)
            except Exception:
                continue
            if local_date not in valid_dates or kickoff_utc <= now:
                continue
            ext_id = f"tsdb_ten_{ev.get('idEvent')}"[:120]
            if db.query(Match).filter_by(external_id=ext_id).first() or _match_already_exists(db, "tennis", l_code, local_date, h_name, a_name):
                continue
            db.add(Match(
                external_id=ext_id, sport="tennis", country_code=c_code, league_code=l_code,
                league_name=l_str[:140], match_date=local_date, kickoff_utc=kickoff_utc,
                home_team=h_name[:120], away_team=a_name[:120], is_slam=is_slam, surface=surface,
                status="SCHEDULED", updated_at=datetime.utcnow(),
            ))
            added += 1
        db.commit()
        time.sleep(0.15)

    if ODDS_API_KEY:
        sports_list = _safe_get("https://api.the-odds-api.com/v4/sports", params={"apiKey": ODDS_API_KEY}, use_std=True)
        if isinstance(sports_list, list):
            for tk in sports_list:
                if not tk.get("active"):
                    continue
                s_key = tk.get("key") or ""
                if not (s_key.startswith("tennis_") or "tennis" in (tk.get("group") or "").lower()):
                    continue
                s_title = tk.get("title") or tk.get("description") or "Tennis"
                classified = _classify_tennis_tournament(s_title, s_key)
                c_code, l_code, is_slam, surface = classified if classified else ("atp", "atp", False, "Hard")
                evs = _safe_get(f"https://api.the-odds-api.com/v4/sports/{s_key}/events", params={"apiKey": ODDS_API_KEY}, use_std=True)
                for ev in (evs if isinstance(evs, list) else []):
                    try:
                        kickoff_utc, local_date = _parse_datetime(ev.get("commence_time"))
                    except Exception:
                        continue
                    if local_date not in valid_dates or kickoff_utc <= now:
                        continue
                    h_name, a_name = (ev.get("home_team") or "").strip(), (ev.get("away_team") or "").strip()
                    if not h_name or not a_name or "/" in h_name:
                        continue
                    ext_id = f"odds_ten_{ev.get('id')}"[:120]
                    if db.query(Match).filter_by(external_id=ext_id).first() or _match_already_exists(db, "tennis", l_code, local_date, h_name, a_name):
                        continue
                    db.add(Match(
                        external_id=ext_id, sport="tennis", country_code=c_code, league_code=l_code,
                        league_name=s_title[:140], match_date=local_date, kickoff_utc=kickoff_utc,
                        home_team=h_name[:120], away_team=a_name[:120], is_slam=is_slam, surface=surface,
                        status="SCHEDULED", updated_at=datetime.utcnow(),
                    ))
                    added += 1
                db.commit()

    return added, f"tennistack_parsed={parsed_total}, nuovi={added}, schede={enriched}"


ESPN_BASKET = {
    "nba": ("us", "NBA", "nba"),
    "lba": ("it", "Serie A LBA", "lba"),
    "euroleague": ("eu", "Eurolega", "euroleague"),
}


def _espn_walk_entries(node, acc: list):
    if isinstance(node, dict):
        entries = node.get("entries")
        if isinstance(entries, list):
            acc.extend(entries)
        standings = node.get("standings")
        if isinstance(standings, dict) and isinstance(standings.get("entries"), list):
            acc.extend(standings["entries"])
        for child in node.get("children") or []:
            _espn_walk_entries(child, acc)
    elif isinstance(node, list):
        for child in node:
            _espn_walk_entries(child, acc)


def _espn_stat_map(entry: dict) -> dict:
    bag = {}
    for raw in entry.get("stats") or []:
        if not isinstance(raw, dict):
            continue
        name = raw.get("name") or raw.get("abbreviation") or ""
        if name:
            bag[name] = raw
    return bag


def _espn_stat_num(bag: dict, *names: str):
    for name in names:
        raw = bag.get(name) or {}
        val = raw.get("value")
        if isinstance(val, (int, float)):
            return float(val)
        disp = str(raw.get("displayValue") or "").strip()
        try:
            return float(disp)
        except ValueError:
            continue
    return None


def _save_espn_standings(db, league_code: str, slug: str):
    data = _safe_get(f"https://site.api.espn.com/apis/v2/sports/basketball/{slug}/standings", use_std=True)
    entries = []
    _espn_walk_entries(data, entries)
    saved = 0
    seen = set()
    for entry in entries:
        team = entry.get("team") if isinstance(entry, dict) else None
        if not isinstance(team, dict):
            continue
        name = (team.get("displayName") or team.get("name") or "").strip()
        if not name or name in seen:
            continue
        bag = _espn_stat_map(entry)
        gf = _espn_stat_num(bag, "avgPointsFor")
        ga = _espn_stat_num(bag, "avgPointsAgainst")
        wins = _espn_stat_num(bag, "wins")
        losses = _espn_stat_num(bag, "losses")
        if gf is None or ga is None:
            continue
        seen.add(name)
        row = db.query(TeamStat).filter_by(sport="basketball", league_code=league_code, team_name=name[:120]).first()
        if not row:
            row = TeamStat(sport="basketball", league_code=league_code, team_name=name[:120])
            db.add(row)
        row.games_played = int((wins or 0) + (losses or 0))
        row.wins = int(wins or 0)
        row.losses = int(losses or 0)
        row.draws = 0
        row.points_for_avg = round(gf, 2)
        row.points_against_avg = round(ga, 2)
        row.updated_at = datetime.utcnow()
        saved += 1
    if saved:
        db.commit()
    return saved


def fetch_espn_basketball(db, dates_iso: list[str]) -> int:
    """NBA / Eurolega / LBA da ESPN. La data della partita è quella di Roma, non quella USA."""
    valid = set(dates_iso)
    today = datetime.now(TZ).date()
    stamps = [(today + timedelta(days=i)).strftime("%Y%m%d") for i in range(-1, ROLLING_DAYS + 2)]
    now = now_utc_naive()
    added = 0
    for l_code, (c_code, l_name, slug) in ESPN_BASKET.items():
        try:
            _save_espn_standings(db, l_code, slug)
        except Exception as exc:
            db.rollback()
            logger.warning("Classifica ESPN %s: %s", slug, exc)
        seen_ids = set()
        for ds in stamps:
            data = _safe_get(
                f"https://site.api.espn.com/apis/site/v2/sports/basketball/{slug}/scoreboard",
                params={"dates": ds, "limit": 300},
                use_std=True,
            )
            for ev in (data or {}).get("events") or []:
                ev_id = str(ev.get("id") or "")
                if not ev_id or ev_id in seen_ids:
                    continue
                comps = ev.get("competitions") or []
                comp = comps[0] if comps else {}
                status = ((comp.get("status") or {}).get("type") or {})
                state = (status.get("state") or "").lower()
                try:
                    kickoff_utc, local_date = _parse_datetime(ev.get("date") or comp.get("date"))
                except Exception:
                    continue
                if local_date not in valid or kickoff_utc <= now or state not in ("pre", ""):
                    continue
                home = away = None
                for side in comp.get("competitors") or []:
                    team = side.get("team") or {}
                    item = {
                        "name": (team.get("displayName") or team.get("name") or "").strip(),
                        "id": str(team.get("id") or ""),
                    }
                    if side.get("homeAway") == "home":
                        home = item
                    elif side.get("homeAway") == "away":
                        away = item
                if not home or not away or not home["name"] or not away["name"]:
                    continue
                seen_ids.add(ev_id)
                ext_id = f"espn_bk_{slug}_{ev_id}"[:120]
                match = db.query(Match).filter_by(external_id=ext_id).first()
                created = False
                if not match:
                    dup = _match_already_exists(db, "basketball", l_code, local_date, home["name"], away["name"])
                    match = dup if dup else Match(external_id=ext_id)
                    if not dup:
                        db.add(match)
                        created = True
                match.sport = "basketball"
                match.country_code = c_code
                match.league_code = l_code
                match.league_name = l_name
                match.match_date = local_date
                match.kickoff_utc = kickoff_utc
                match.home_team = home["name"][:120]
                match.away_team = away["name"][:120]
                if home["id"]:
                    match.home_team_id = home["id"][:60]
                if away["id"]:
                    match.away_team_id = away["id"][:60]
                match.espn_event_id = ev_id[:60]
                match.status = "SCHEDULED"
                match.updated_at = datetime.utcnow()
                if created:
                    added += 1
            db.commit()
    return added


# Campionati del menu che ESPN pubblica davvero. Senza questo il Portogallo
# (e quasi tutte le altre leghe) restano vuoti: TheSportsDB gratis dà solo
# la prossima partita, theScore non ha lo slug.
ESPN_SOCCER = {
    "ita.1": ("it", "Serie A", "ita.1"),
    "ita.2": ("it", "Serie B", "ita.2"),
    "ita.coppa_italia": ("it", "Coppa Italia", "ita.coppa_italia"),
    "esp.1": ("es", "La Liga", "esp.1"),
    "esp.2": ("es", "La Liga 2", "esp.2"),
    "esp.copa_del_rey": ("es", "Copa del Rey", "esp.copa_del_rey"),
    "eng.1": ("en", "Premier League", "eng.1"),
    "eng.2": ("en", "Championship", "eng.2"),
    "eng.3": ("en", "League One", "eng.3"),
    "eng.4": ("en", "League Two", "eng.4"),
    "eng.5": ("en", "National League", "eng.5"),
    "eng.fa": ("en", "FA Cup", "eng.fa"),
    "eng.league_cup": ("en", "EFL Cup (Carabao)", "eng.league_cup"),
    "fra.1": ("fr", "Ligue 1", "fra.1"),
    "fra.2": ("fr", "Ligue 2", "fra.2"),
    "fra.coupe_de_france": ("fr", "Coupe de France", "fra.coupe_de_france"),
    "ger.1": ("de", "Bundesliga", "ger.1"),
    "ger.2": ("de", "2. Bundesliga", "ger.2"),
    "ger.dfb_pokal": ("de", "DFB-Pokal (Coppa)", "ger.dfb_pokal"),
    "bel.1": ("be", "Pro League", "bel.1"),
    "ned.1": ("nl", "Eredivisie", "ned.1"),
    "ned.2": ("nl", "Eerste Divisie", "ned.2"),
    "ned.cup": ("nl", "KNVB Beker (Coppa)", "ned.cup"),
    "sco.1": ("sc", "Premiership", "sco.1"),
    "sco.2": ("sc", "Championship", "sco.2"),
    "sco.cis": ("sc", "Scottish League Cup", "sco.cis"),
    "tur.1": ("tr", "Süper Lig", "tur.1"),
    "den.1": ("dk", "Superliga", "den.1"),
    "por.1": ("pt", "Primeira Liga", "por.1"),
    "por.taca.portugal": ("pt", "Taça de Portugal", "por.taca.portugal"),
    "nor.1": ("no", "Eliteserien", "nor.1"),
    "swe.1": ("se", "Allsvenskan", "swe.1"),
    "usa.1": ("us", "MLS", "usa.1"),
    "usa.usl.1": ("us", "USL Championship", "usa.usl.1"),
    "usa.usl.l1": ("us", "USL League One", "usa.usl.l1"),
    "usa.open": ("us", "US Open Cup", "usa.open"),
    "aut.1": ("at", "Bundesliga", "aut.1"),
    "uefa.champions": ("eu", "Champions League", "uefa.champions"),
    "uefa.europa": ("eu", "Europa League", "uefa.europa"),
    "uefa.europa.conf": ("eu", "Conference League", "uefa.europa.conf"),
    "uefa.super_cup": ("eu", "Supercoppa Europea", "uefa.super_cup"),
    "fifa.world": ("fifa", "Coppa del Mondo FIFA", "fifa.world"),
    "fifa.cwc": ("fifa", "Mondiale per Club FIFA", "fifa.cwc"),
    "fifa.worldq.uefa": ("fifa", "Qualificazioni Mondiali UEFA", "fifa.worldq.uefa"),
    "uefa.nations": ("fifa", "UEFA Nations League", "uefa.nations"),
    "fifa.friendly": ("fifa", "Amichevoli Internazionali", "fifa.friendly"),
}


def _save_espn_soccer_standings(db, league_code: str, data: dict) -> int:
    entries = []
    _espn_walk_entries(data, entries)
    saved = 0
    seen = set()
    for entry in entries:
        team = entry.get("team") if isinstance(entry, dict) else None
        if not isinstance(team, dict):
            continue
        name = (team.get("displayName") or team.get("name") or "").strip()
        if not name or name in seen:
            continue
        bag = _espn_stat_map(entry)
        gp = _espn_stat_num(bag, "gamesPlayed") or 0
        pf = _espn_stat_num(bag, "pointsFor")
        pa = _espn_stat_num(bag, "pointsAgainst")
        if gp <= 0 or pf is None or pa is None:
            continue
        seen.add(name)
        row = db.query(TeamStat).filter_by(sport="football", league_code=league_code, team_name=name[:120]).first()
        if not row:
            row = TeamStat(sport="football", league_code=league_code, team_name=name[:120])
            db.add(row)
        row.games_played = int(gp)
        row.wins = int(_espn_stat_num(bag, "wins") or 0)
        row.draws = int(_espn_stat_num(bag, "ties") or 0)
        row.losses = int(_espn_stat_num(bag, "losses") or 0)
        row.points_for_avg = round(pf / gp, 2)
        row.points_against_avg = round(pa / gp, 2)
        rank = _espn_stat_num(bag, "rank")
        row.rank = int(rank) if rank else None
        row.updated_at = datetime.utcnow()
        saved += 1
    return saved


def _espn_soccer_job(job: tuple):
    kind, _code, slug, ds = job
    if kind == "standings":
        data = _safe_get(f"https://site.api.espn.com/apis/v2/sports/soccer/{slug}/standings", use_std=True)
        return job, data
    data = _safe_get(
        f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard",
        params={"dates": ds, "limit": 300},
        use_std=True,
    )
    return job, data


def fetch_espn_soccer(db, dates_iso: list[str]) -> int:
    """Calendario calcio dei prossimi 7 giorni da ESPN, data di Roma, kickoff già passato escluso."""
    valid = set(dates_iso)
    today = datetime.now(TZ).date()
    stamps = [(today + timedelta(days=i)).strftime("%Y%m%d") for i in range(-1, ROLLING_DAYS + 1)]
    now = now_utc_naive()
    jobs = []
    for l_code, (_c, _n, slug) in ESPN_SOCCER.items():
        jobs.append(("standings", l_code, slug, None))
        for ds in stamps:
            jobs.append(("score", l_code, slug, ds))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_espn_soccer_job, jobs))

    added = 0
    per_league: dict[str, int] = {}
    seen_ids = set()
    for job, data in results:
        kind, l_code, slug, _ds = job
        c_code, l_name, _slug = ESPN_SOCCER[l_code]
        if not data:
            continue
        if kind == "standings":
            try:
                _save_espn_soccer_standings(db, l_code, data)
            except Exception as exc:
                db.rollback()
                logger.warning("Classifica calcio ESPN %s: %s", slug, exc)
            continue
        for ev in data.get("events") or []:
            ev_id = str(ev.get("id") or "")
            if not ev_id or ev_id in seen_ids:
                continue
            comps = ev.get("competitions") or []
            comp = comps[0] if comps else {}
            status = ((comp.get("status") or {}).get("type") or {})
            state = (status.get("state") or "").lower()
            try:
                kickoff_utc, local_date = _parse_datetime(ev.get("date") or comp.get("date"))
            except Exception:
                continue
            if local_date not in valid or kickoff_utc <= now or state not in ("pre", ""):
                continue
            home = away = None
            for side in comp.get("competitors") or []:
                team = side.get("team") or {}
                item = {
                    "name": (team.get("displayName") or team.get("name") or "").strip(),
                    "id": str(team.get("id") or ""),
                }
                if side.get("homeAway") == "home":
                    home = item
                elif side.get("homeAway") == "away":
                    away = item
            if not home or not away or not home["name"] or not away["name"]:
                continue
            seen_ids.add(ev_id)
            ext_id = f"espn_soc_{slug}_{ev_id}"[:120]
            match = db.query(Match).filter_by(external_id=ext_id).first()
            created = False
            if not match:
                dup = _match_already_exists(db, "football", l_code, local_date, home["name"], away["name"])
                match = dup if dup else Match(external_id=ext_id)
                if not dup:
                    db.add(match)
                    created = True
            match.sport = "football"
            match.country_code = c_code
            match.league_code = l_code
            match.league_name = l_name
            match.match_date = local_date
            match.kickoff_utc = kickoff_utc
            match.home_team = home["name"][:120]
            match.away_team = away["name"][:120]
            if home["id"]:
                match.home_team_id = home["id"][:60]
            if away["id"]:
                match.away_team_id = away["id"][:60]
            match.espn_event_id = ev_id[:60]
            match.status = "SCHEDULED"
            match.updated_at = datetime.utcnow()
            per_league[l_code] = per_league.get(l_code, 0) + 1
            if created:
                added += 1
    db.commit()
    filled = ", ".join(f"{k}={v}" for k, v in sorted(per_league.items()) if v)
    logger.info("Calcio ESPN finestra Roma: %d partite nuove. In calendario: %s", added, filled or "nessuna")
    return added


# =====================================================================
# MOTORE 2: THESCORE PUBLIC API (TUTTI I 7 GIORNI NBA/CALCIO + ZERO PORTIERI!)
# =====================================================================
# =====================================================================
def _extract_schedule_event_ids_7d(sched: dict, dates_iso: list[str]) -> list:
    """
    FIX BASKET 22/12: su theScore `current_group` copre solo 1-2 giorni!
    Questa funzione scorre l'intero array `season` / `groups` della schedule e prende tutti i gruppi
    che cadono nella finestra dei prossimi 7 giorni (es. 20/12, 21/12, 22/12, 23/12, 24/12, 25/12, 26/12!).
    """
    event_ids = []
    if not isinstance(sched, dict):
        return event_ids

    d_min, d_max = dates_iso[0], dates_iso[-1]

    # 1. Aggiunge sempre current_group
    cg = sched.get("current_group")
    curr_gid = None
    if isinstance(cg, dict):
        curr_gid = cg.get("id")
        event_ids.extend(cg.get("event_ids") or [])
    elif isinstance(cg, list):
        for g in cg:
            if isinstance(g, dict):
                event_ids.extend(g.get("event_ids") or [])

    # 2. Scorre current_season / groups per prendere anche i 7-10 giorni successivi a current_group!
    all_groups = []
    for key in ("current_season", "Current", "groups", "regular_season"):
        val = sched.get(key)
        if isinstance(val, list):
            all_groups.extend(val)

    found_current = False
    extra_taken = 0
    for g in all_groups:
        if not isinstance(g, dict):
            continue
        gid = g.get("id")
        start_d = (g.get("start_date") or g.get("date") or "")[:10]
        end_d = (g.get("end_date") or start_d)[:10]

        if curr_gid and gid == curr_gid:
            found_current = True
            event_ids.extend(g.get("event_ids") or [])
            continue

        # Se il gruppo ha date esplicite che si sovrappongono alla finestra 7 giorni
        if start_d and end_d and (start_d <= d_max and end_d >= d_min):
            event_ids.extend(g.get("event_ids") or [])
            continue

        # Se siamo subito dopo current_group, prendi i prossimi 8 blocchi giornalieri/settimanali
        if found_current and extra_taken < 8:
            event_ids.extend(g.get("event_ids") or [])
            extra_taken += 1

    return list(dict.fromkeys(event_ids))


def fetch_thescore_all(db, dates_iso: list[str]):
    _discover_thescore_leagues()
    valid_dates = set(dates_iso)
    d_min, d_max = dates_iso[0], dates_iso[-1]

    for sport, l_map in THESCORE_LEAGUES.items():
        for l_code, (c_code, l_name, slug_list) in l_map.items():
            try:
                ts_slug, teams_map = _resolve_working_thescore_slug(l_code, slug_list)
                if not ts_slug:
                    continue

                url_ev = f"https://api.thescore.com/{ts_slug}/events"
                all_events = []

                # 1. Prova filtro data diretto
                ev_by_date = _safe_get(
                    url_ev,
                    params={"game_date.in": f"{d_min}T00:00:00.000Z..{d_max}T23:59:59.000Z"},
                    use_std=True,
                )
                if isinstance(ev_by_date, list) and ev_by_date:
                    all_events.extend(ev_by_date)

                # 2. Scarica SEMPRE anche dalla schedule completa 7 giorni (fondamentale per NBA 22/12..26/12!)
                sched = _safe_get(f"https://api.thescore.com/{ts_slug}/schedule", use_std=True)
                event_ids = _extract_schedule_event_ids_7d(sched, dates_iso)
                if event_ids:
                    # Scarica a blocchi di 50 ID per non superare limiti URL
                    for idx in range(0, min(len(event_ids), 200), 50):
                        chunk = ",".join(str(x) for x in event_ids[idx:idx + 50])
                        ev_chunk = _safe_get(url_ev, params={"id.in": chunk}, use_std=True)
                        if isinstance(ev_chunk, list):
                            all_events.extend(ev_chunk)

                for ev in all_events:
                    _upsert_thescore_event(db, sport, c_code, l_code, l_name, ts_slug, ev, valid_dates)
                db.commit()

                if sport == "football":
                    _fetch_thescore_soccer_scorers(db, l_code, ts_slug, teams_map)
                    db.commit()
            except Exception as league_err:
                db.rollback()
                logger.warning("Errore theScore lega %s: %s", l_code, league_err)


def _upsert_thescore_event(db, sport: str, c_code: str, l_code: str, l_name: str, ts_slug: str, ev: dict, valid_dates: set[str]):
    game_date = ev.get("game_date")
    if not game_date:
        return
    try:
        kickoff_utc, local_date = _parse_datetime(game_date)
    except Exception:
        return

    if sport == "tennis":
        h_obj = ev.get("home_team") or ev.get("away_player") or {}
        a_obj = ev.get("away_team") or ev.get("home_player") or {}
        h_name = (h_obj.get("full_name") or h_obj.get("name") or "").strip()
        a_name = (a_obj.get("full_name") or a_obj.get("name") or "").strip()
        if not h_name or not a_name or "TBD" in (h_name, a_name) or "/" in h_name:
            return
        tourn_title = ev.get("tournament_name") or ev.get("season_name") or l_name
        classified = _classify_tennis_tournament(tourn_title, l_code)
        c_code, l_code, is_slam, surface = classified if classified else (l_code, l_code, False, "Hard")
        display_league = f"{l_code.upper()} - {tourn_title[:38]}"
    else:
        h_obj = ev.get("home_team") or {}
        a_obj = ev.get("away_team") or {}
        h_name = (h_obj.get("full_name") or h_obj.get("name") or "").strip()
        a_name = (a_obj.get("full_name") or a_obj.get("name") or "").strip()
        if not h_name or not a_name or "TBD" in (h_name, a_name):
            return
        is_slam, surface = False, ""
        display_league = l_name

    st_raw = (ev.get("status") or ev.get("event_status") or "").lower()
    is_final = st_raw in ("final", "post_game", "completed", "ended")
    is_live = st_raw in ("in_progress", "live", "halftime")
    status = "FINAL" if is_final else ("LIVE" if is_live else "SCHEDULED")

    box = ev.get("box_score") or {}
    hs = box.get("score", {}).get("home", {}).get("score") if isinstance(box.get("score"), dict) else ev.get("home_score")
    as_ = box.get("score", {}).get("away", {}).get("score") if isinstance(box.get("score"), dict) else ev.get("away_score")
    hs_i, as_i = _opt_int(hs), _opt_int(as_)
    ext_id = f"tscore_{ts_slug}_{ev.get('id')}"[:120]

    if is_final and hs_i is not None and as_i is not None:
        _archive_finished_match(db, ext_id, sport, l_code, display_league, local_date, h_name, a_name, hs_i, as_i)

    if local_date not in valid_dates:
        return

    match = db.query(Match).filter_by(external_id=ext_id).first()
    if not match:
        dup = _match_already_exists(db, sport, l_code, local_date, h_name, a_name)
        match = dup if dup else Match(external_id=ext_id)
        if not dup:
            db.add(match)

    match.sport = sport
    match.country_code = c_code[:20]
    match.league_code = l_code[:50]
    match.league_name = display_league[:140]
    match.match_date = local_date
    match.kickoff_utc = kickoff_utc
    match.home_team = h_name[:120]
    match.away_team = a_name[:120]
    if h_obj.get("id"):
        match.home_team_id = f"ts:{ts_slug}:{h_obj.get('id')}"[:60]
    elif h_obj.get("api_uri"):
        tid_extr = str(h_obj["api_uri"]).rstrip("/").split("/")[-1]
        match.home_team_id = f"ts:{ts_slug}:{tid_extr}"[:60]
    if a_obj.get("id"):
        match.away_team_id = f"ts:{ts_slug}:{a_obj.get('id')}"[:60]
    elif a_obj.get("api_uri"):
        tid_extr = str(a_obj["api_uri"]).rstrip("/").split("/")[-1]
        match.away_team_id = f"ts:{ts_slug}:{tid_extr}"[:60]

    if sport == "tennis":
        match.is_slam = is_slam
        match.surface = surface
        match.home_rank = _opt_int(h_obj.get("seed") or h_obj.get("ranking")) or match.home_rank or 65
        match.away_rank = _opt_int(a_obj.get("seed") or a_obj.get("ranking")) or match.away_rank or 75
    match.status = status
    if status in ("LIVE", "FINAL") and hs_i is not None and as_i is not None:
        match.home_score = hs_i
        match.away_score = as_i
    match.updated_at = datetime.utcnow()


def _resolve_thescore_team_name(item: dict, pl: dict, teams_map: dict[str, dict]) -> str:
    tm = item.get("team") or pl.get("team") or {}
    for uri_cand in (
        tm.get("api_uri") if isinstance(tm, dict) else None,
        item.get("team_api_uri"),
        pl.get("current_team_api_uri"),
        (pl.get("current_team") or {}).get("api_uri") if isinstance(pl.get("current_team"), dict) else pl.get("current_team"),
    ):
        if uri_cand and uri_cand in teams_map:
            return teams_map[uri_cand]["full_name"]
        if uri_cand:
            tid_only = str(uri_cand).rstrip("/").split("/")[-1]
            if tid_only in teams_map:
                return teams_map[tid_only]["full_name"]

    p_teams = pl.get("teams") or []
    if isinstance(p_teams, list) and len(p_teams) == 1 and isinstance(p_teams[0], dict):
        u0 = p_teams[0].get("api_uri") or str(p_teams[0].get("id") or "")
        if u0 in teams_map:
            return teams_map[u0]["full_name"]

    if isinstance(tm, dict):
        fn = (tm.get("full_name") or "").strip()
        if len(fn) > 3:
            return fn
        ab = (tm.get("abbreviation") or tm.get("name") or "").strip().upper()
        if ab in teams_map:
            return teams_map[ab]["full_name"]

    raw = (item.get("team_name") or item.get("team_abbreviation") or "").strip()
    if raw.upper() in teams_map:
        return teams_map[raw.upper()]["full_name"]
    return raw


def _fetch_thescore_soccer_scorers(db, league_code: str, ts_slug: str, teams_map: dict[str, dict]):
    """
    FIX ANTI-PORTIERI:
    Su theScore `/leaders` restituisce anche `clean_sheets` e `saves` (dove in cima ci sono i PORTIERI!).
    Ora controlla SEMPRE `stat_category` == 'goals' e verifica `is_goalkeeper(pos)` prima di salvare!
    """
    saved = 0

    # 1. Prima scelta: /player_records (ha il dizionario esplicito `stats.goals` e la posizione del giocatore!)
    pr_data = _safe_get(f"https://api.thescore.com/{ts_slug}/player_records", use_std=True)
    pr_items = pr_data if isinstance(pr_data, list) else ((pr_data or {}).get("player_records") or [])
    for it in pr_items:
        pl = it.get("player") or it
        pos = (pl.get("position_abbreviation") or pl.get("position") or it.get("position") or "").strip()
        if is_goalkeeper(pos):
            continue
        st = it.get("stats") or {}
        if not isinstance(st, dict):
            continue
        goals = _opt_int(st.get("goals")) or 0
        if goals <= 0 or goals > 65:
            continue
        p_name = (pl.get("full_name") or it.get("player_name") or pl.get("name") or "").strip()[:120]
        t_name = _resolve_thescore_team_name(it, pl, teams_map)[:120]
        if not p_name or not t_name or len(t_name) <= 3:
            continue
        ex = db.query(ExternalScorer).filter_by(league_code=league_code, team_name=t_name, player_name=p_name).first()
        if not ex:
            ex = ExternalScorer(league_code=league_code, team_name=t_name, player_name=p_name)
            db.add(ex)
        ex.goals = goals
        ex.assists = _opt_int(st.get("assists")) or 0
        ex.played_matches = _opt_int(st.get("games_played") or st.get("appearances")) or 0
        ex.updated_at = datetime.utcnow()
        saved += 1

    if saved > 0:
        return

    # 2. Seconda scelta: /leaders ma SOLO se la categoria del record è ESATTAMENTE 'goals' (MAI saves/clean_sheets/shutouts!)
    ldata = _safe_get(f"https://api.thescore.com/{ts_slug}/leaders", params={"stat_category": "goals", "limit": 60}, use_std=True)
    l_items = ldata if isinstance(ldata, list) else ((ldata or {}).get("leaders") or [])
    for it in l_items:
        cat = (it.get("stat_category") or it.get("category") or it.get("stat_type") or "").strip().lower()
        # Se il campo categoria esiste e NON è esattamente goals/total_goals, SCARTA SUBITO (evita parate e clean sheet dei portieri!)
        if cat and cat not in ("goals", "total_goals", "goal"):
            continue
        pl = it.get("player") or it
        pos = (pl.get("position_abbreviation") or pl.get("position") or it.get("position") or "").strip()
        if is_goalkeeper(pos):
            continue
        p_name = (pl.get("full_name") or pl.get("player_name") or pl.get("name") or "").strip()[:120]
        t_name = _resolve_thescore_team_name(it, pl, teams_map)[:120]
        goals = _opt_int(it.get("value") or it.get("stat") or it.get("goals")) or 0
        if not p_name or not t_name or len(t_name) <= 3 or goals <= 0 or goals > 65:
            continue
        ex = db.query(ExternalScorer).filter_by(league_code=league_code, team_name=t_name, player_name=p_name).first()
        if not ex:
            ex = ExternalScorer(league_code=league_code, team_name=t_name, player_name=p_name)
            db.add(ex)
        ex.goals = goals
        ex.updated_at = datetime.utcnow()


# =====================================================================
# MOTORE 3: FOOTBALL-DATA.CO.UK CSV & FOOTBALL-DATA.ORG
# =====================================================================
def fetch_football_data_uk_history(db):
    existing_map = {
        (h.sport, h.match_date, normalize_team_key(h.home_team), normalize_team_key(h.away_team)): h
        for h in db.query(MatchHistory).filter_by(sport="football").all()
    }
    added = 0

    for league_code, (csv_code, league_name) in FD_UK_MAIN.items():
        text = _safe_get_text(f"https://www.football-data.co.uk/mmz4281/2627/{csv_code}.csv", use_std=True)
        if not text:
            continue
        reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
        for row in reader:
            h_team = (row.get("HomeTeam") or "").strip()
            a_team = (row.get("AwayTeam") or "").strip()
            hs = _opt_int(row.get("FTHG"))
            as_ = _opt_int(row.get("FTAG"))
            d_iso = _parse_fduk_date(row.get("Date") or "")
            if not h_team or not a_team or not d_iso or hs is None or as_ is None:
                continue
            ht_h, ht_a = _opt_int(row.get("HTHG")), _opt_int(row.get("HTAG"))
            hc, ac = _opt_int(row.get("HC")), _opt_int(row.get("AC"))
            hy, ay = _opt_int(row.get("HY")), _opt_int(row.get("AY"))
            hr, ar = _opt_int(row.get("HR")), _opt_int(row.get("AR"))

            hk, ak = normalize_team_key(h_team), normalize_team_key(a_team)
            sig = ("football", d_iso, hk, ak)
            if sig in existing_map:
                ex_row = existing_map[sig]
                if ex_row.home_corners is None and hc is not None:
                    ex_row.ht_home_score, ex_row.ht_away_score = ht_h, ht_a
                    ex_row.home_corners, ex_row.away_corners = hc, ac
                    ex_row.home_yellow, ex_row.away_yellow = hy, ay
                    ex_row.home_red, ex_row.away_red = hr, ar
                continue

            ext_id = f"fduk_{csv_code}_{d_iso}_{hk[:15]}_{ak[:15]}"[:120]
            if db.query(MatchHistory).filter_by(external_id=ext_id).first():
                continue
            new_h = MatchHistory(
                external_id=ext_id, sport="football", league_code=league_code, league_name=league_name,
                match_date=d_iso, home_team=h_team[:120], away_team=a_team[:120],
                home_score=hs, away_score=as_, ht_home_score=ht_h, ht_away_score=ht_a,
                home_corners=hc, away_corners=ac, home_yellow=hy, away_yellow=ay,
                home_red=hr, away_red=ar, timeline_checked=True,
            )
            db.add(new_h)
            existing_map[sig] = new_h
            added += 1
        db.commit()

    for league_code, (csv_code, league_name) in FD_UK_EXTRA.items():
        text = _safe_get_text(f"https://www.football-data.co.uk/new/{csv_code}.csv", use_std=True)
        if not text:
            continue
        reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
        for row in reader:
            if "2026" not in (row.get("Season") or ""):
                continue
            h_team, a_team = (row.get("Home") or "").strip(), (row.get("Away") or "").strip()
            hs, as_ = _opt_int(row.get("HG")), _opt_int(row.get("AG"))
            d_iso = _parse_fduk_date(row.get("Date") or "")
            if not h_team or not a_team or not d_iso or hs is None or as_ is None:
                continue
            hk, ak = normalize_team_key(h_team), normalize_team_key(a_team)
            sig = ("football", d_iso, hk, ak)
            if sig in existing_map:
                continue
            ext_id = f"fduk_{csv_code}_{d_iso}_{hk[:15]}_{ak[:15]}"[:120]
            if db.query(MatchHistory).filter_by(external_id=ext_id).first():
                continue
            new_h = MatchHistory(
                external_id=ext_id, sport="football", league_code=league_code, league_name=league_name,
                match_date=d_iso, home_team=h_team[:120], away_team=a_team[:120],
                home_score=hs, away_score=as_, timeline_checked=True,
            )
            db.add(new_h)
            existing_map[sig] = new_h
            added += 1
        db.commit()


def fetch_football_data_org(db, dates_iso: list[str]):
    if not FOOTBALL_DATA_KEY:
        return
    headers = {"X-Auth-Token": FOOTBALL_DATA_KEY}
    d_from, d_to = dates_iso[0], dates_iso[-1]

    for c_code, c_cfg in LEAGUES_CONFIG["football"]["countries"].items():
        for l_cfg in c_cfg["leagues"]:
            fd_code = l_cfg.get("fd_code")
            if not fd_code:
                continue
            sc_data = _safe_get(f"https://api.football-data.org/v4/competitions/{fd_code}/scorers", params={"limit": 40}, headers=headers, use_std=True)
            if sc_data:
                for item in sc_data.get("scorers", []):
                    pl_obj = item.get("player") or {}
                    if is_goalkeeper(pl_obj.get("position") or ""):
                        continue
                    p_name = (pl_obj.get("name") or "").strip()[:120]
                    t_name = (item.get("team", {}).get("name") or "").strip()[:120]
                    if not p_name or not t_name:
                        continue
                    ex_sc = db.query(ExternalScorer).filter_by(league_code=l_cfg["code"], team_name=t_name, player_name=p_name).first()
                    if not ex_sc:
                        ex_sc = ExternalScorer(league_code=l_cfg["code"], team_name=t_name, player_name=p_name)
                        db.add(ex_sc)
                    ex_sc.goals = int(item.get("goals") or 0)
                    ex_sc.assists = int(item.get("assists") or 0)
                    ex_sc.played_matches = int(item.get("playedMatches") or 0)
                    ex_sc.updated_at = datetime.utcnow()
            db.commit()
            time.sleep(6.2)

            m_data = _safe_get(f"https://api.football-data.org/v4/competitions/{fd_code}/matches", params={"dateFrom": d_from, "dateTo": d_to}, headers=headers, use_std=True)
            if m_data:
                for ev in m_data.get("matches", []):
                    h_team = (ev.get("homeTeam", {}).get("name") or "").strip()
                    a_team = (ev.get("awayTeam", {}).get("name") or "").strip()
                    if not h_team or not a_team:
                        continue
                    kickoff_utc, local_date = _parse_datetime(ev.get("utcDate"))
                    st_raw = ev.get("status", "SCHEDULED")
                    status = "FINAL" if st_raw == "FINISHED" else ("LIVE" if st_raw in ("IN_PLAY", "PAUSED") else "SCHEDULED")
                    ft = ev.get("score", {}).get("fullTime", {})
                    ext_id = f"fd_{ev.get('id')}"[:120]
                    match = db.query(Match).filter_by(external_id=ext_id).first()
                    if not match:
                        dup = _match_already_exists(db, "football", l_cfg["code"], local_date, h_team, a_team)
                        match = dup if dup else Match(external_id=ext_id)
                        if not dup:
                            db.add(match)
                    match.sport = "football"
                    match.country_code = c_code
                    match.league_code = l_cfg["code"]
                    match.league_name = l_cfg["name"]
                    match.match_date = local_date
                    match.kickoff_utc = kickoff_utc
                    match.home_team = h_team[:120]
                    match.away_team = a_team[:120]
                    match.status = status
                    if status in ("LIVE", "FINAL") and ft.get("home") is not None:
                        match.home_score = int(ft["home"])
                        match.away_score = int(ft["away"])
                    match.updated_at = datetime.utcnow()
            db.commit()
            time.sleep(6.2)


# =====================================================================
# MOTORE 4: THESPORTSDB (CON GIORNI COMPLETI 7GG PER BASKET!) & ODDS API
# =====================================================================
def _record_goal_details(db, team_name: str, details_str: str, opponent: str = "", event_id: str = ""):
    if not details_str:
        return
    t_key = normalize_team_key(team_name)
    if not t_key:
        return
    parts = [p.strip() for p in details_str.split(";") if p.strip()]
    seen_match = set()
    for part in parts:
        if "own goal" in part.lower() or "(og)" in part.lower():
            continue
        name = re.sub(r"^\d+[\+\d]*'?:\s*", "", part)
        name = re.sub(r"\([^)]*\)", "", name).strip()
        if not name or len(name) < 3:
            continue
        rec = db.query(InternalPlayerStat).filter_by(sport="football", team_key=t_key, player_name=name[:120]).first()
        if not rec:
            rec = InternalPlayerStat(sport="football", team_key=t_key, team_name=team_name[:120], player_name=name[:120], goals=0, assists=0, matches_recorded=0)
            db.add(rec)
        rec.goals += 1
        if name not in seen_match:
            rec.matches_recorded += 1
            seen_match.add(name)
        rec.updated_at = datetime.utcnow()
        if opponent:
            _remember_victim(db, name, opponent, event_id)


def _remember_victim(db, player_name: str, opponent: str, event_id: str = ""):
    """Gol contro un club, senza contarli due volte se lo stesso tabellino viene riletto."""
    p_key = normalize_team_key(player_name)[:100]
    opp = (opponent or "").strip()[:80]
    if not p_key or not opp:
        return
    row = db.query(PlayerCache).filter_by(sport="football", league_code="victims", team_id=p_key).first()
    data = {}
    if row and row.players_json:
        try:
            data = json.loads(row.players_json)
        except Exception:
            data = {}
    seen = data.get("seen") or []
    marker = f"{event_id}:{p_key}:{normalize_team_key(opp)}"[:140]
    if event_id and marker in seen:
        return
    clubs = data.get("clubs") or {}
    clubs[opp] = int(clubs.get(opp) or 0) + 1
    if event_id:
        seen.append(marker)
    if not row:
        row = PlayerCache(sport="football", league_code="victims", team_id=p_key, players_json="{}")
        db.add(row)
    row.players_json = json.dumps({"clubs": clubs, "seen": seen[-300:]}, ensure_ascii=False)
    row.updated_at = datetime.utcnow()


def get_player_victims(db, player_name: str) -> list[tuple[str, int]]:
    p_key = normalize_team_key(player_name)[:100]
    row = db.query(PlayerCache).filter_by(sport="football", league_code="victims", team_id=p_key).first()
    if not row or not row.players_json:
        return []
    try:
        clubs = json.loads(row.players_json).get("clubs") or {}
    except Exception:
        return []
    pairs = [(name, int(n)) for name, n in clubs.items() if int(n) > 0]
    pairs.sort(key=lambda x: x[1], reverse=True)
    return pairs[:5]


def goals_against_team(victims: list[tuple[str, int]], opponent: str) -> int:
    for name, n in victims:
        if teams_match(name, opponent):
            return n
    return 0


def fetch_tsdb_league(db, sport: str, league_code: str, country_code: str, league_name: str, tsdb_id: str, dates_iso: list[str]):
    valid_dates = set(dates_iso)
    next_data = _safe_get(f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventsnextleague.php", params={"id": tsdb_id}, use_std=True)
    if next_data and next_data.get("events"):
        for ev in next_data["events"]:
            _upsert_tsdb_event(db, sport, league_code, country_code, league_name, ev, valid_dates, is_past=False)
    time.sleep(0.2)

    past_data = _safe_get(f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventspastleague.php", params={"id": tsdb_id}, use_std=True)
    if past_data and past_data.get("events"):
        for ev in past_data["events"]:
            _upsert_tsdb_event(db, sport, league_code, country_code, league_name, ev, valid_dates, is_past=True)
    time.sleep(0.2)

    # Per il BASKET (NBA, LBA, A2, Eurolega, EuroCup, BCL): `eventsnextleague` sul piano free restituisce solo 5 gare!
    # Chiamando `eventsday.php?d=YYYY-MM-DD&s=Basketball` copriamo TUTTE le partite del 22/12 e di tutti i 7 giorni!
    if sport == "basketball" and league_code == "nba":
        tsdb_bask_map = {v[2]: (k, v[0], v[1]) for k, v in TSDB_LEAGUES["basketball"].items()}
        for d_iso in dates_iso:
            day_data = _safe_get(
                f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventsday.php",
                params={"d": d_iso, "s": "Basketball"},
                use_std=True,
            )
            for ev in (day_data or {}).get("events") or []:
                lid = str(ev.get("idLeague") or "")
                if lid in tsdb_bask_map:
                    lc, cc, ln = tsdb_bask_map[lid]
                    _upsert_tsdb_event(db, "basketball", lc, cc, ln, ev, valid_dates, is_past=False)
            time.sleep(0.2)


def _upsert_tsdb_event(db, sport: str, league_code: str, country_code: str, league_name: str, ev: dict, valid_dates: set[str], is_past: bool):
    dt_str = ev.get("strTimestamp") or f"{ev.get('dateEvent', '')}T{ev.get('strTime') or '12:00:00'}Z"
    try:
        kickoff_utc, local_date = _parse_datetime(dt_str)
    except Exception:
        return
    h_team, a_team = (ev.get("strHomeTeam") or "").strip(), (ev.get("strAwayTeam") or "").strip()
    if not h_team or not a_team:
        return

    ev_id = str(ev.get("idEvent") or "")
    ext_id = f"tsdb_{ev_id}"[:120]
    hs, as_ = _opt_int(ev.get("intHomeScore")), _opt_int(ev.get("intAwayScore"))
    st_txt = (ev.get("strStatus") or "").upper()
    is_final = hs is not None and as_ is not None and (is_past or st_txt in ("FT", "MATCH FINISHED", "FINAL", "AOT"))

    if is_final:
        is_new_archive = _archive_finished_match(db, ext_id, sport, league_code, league_name, local_date, h_team, a_team, hs, as_)
        if is_new_archive and sport == "football":
            _record_goal_details(db, h_team, ev.get("strHomeGoalDetails") or "", a_team, ev_id)
            _record_goal_details(db, a_team, ev.get("strAwayGoalDetails") or "", h_team, ev_id)

    if local_date not in valid_dates:
        return

    match = db.query(Match).filter_by(external_id=ext_id).first()
    if not match:
        dup = _match_already_exists(db, sport, league_code, local_date, h_team, a_team)
        match = dup if dup else Match(external_id=ext_id)
        if not dup:
            db.add(match)

    match.sport = sport
    match.country_code = country_code[:20]
    match.league_code = league_code[:50]
    match.league_name = league_name[:140]
    match.match_date = local_date
    match.kickoff_utc = kickoff_utc
    match.home_team = h_team[:120]
    match.away_team = a_team[:120]
    if ev.get("idHomeTeam") and not str(match.home_team_id).startswith("ts:"):
        match.home_team_id = str(ev.get("idHomeTeam"))[:60]
    if ev.get("idAwayTeam") and not str(match.away_team_id).startswith("ts:"):
        match.away_team_id = str(ev.get("idAwayTeam"))[:60]
    match.status = "FINAL" if is_final else "SCHEDULED"
    if is_final:
        match.home_score = hs
        match.away_score = as_
    match.updated_at = datetime.utcnow()


def fetch_odds_api_events_complete(db, valid_dates: set[str]):
    if not ODDS_API_KEY:
        return
    for sport, s_cfg in LEAGUES_CONFIG.items():
        if sport == "tennis":
            continue
        for c_code, c_cfg in s_cfg["countries"].items():
            for l_cfg in c_cfg["leagues"]:
                odds_key = l_cfg.get("odds_key")
                if not odds_key:
                    continue
                data = _safe_get(f"https://api.the-odds-api.com/v4/sports/{odds_key}/events", params={"apiKey": ODDS_API_KEY}, use_std=True)
                if not data or not isinstance(data, list):
                    continue
                for ev in data:
                    try:
                        kickoff_utc, local_date = _parse_datetime(ev.get("commence_time"))
                    except Exception:
                        continue
                    if local_date not in valid_dates:
                        continue
                    h_team, a_team = (ev.get("home_team") or "").strip(), (ev.get("away_team") or "").strip()
                    if not h_team or not a_team:
                        continue
                    ext_id = f"odds_{ev.get('id')}"[:120]
                    if db.query(Match).filter_by(external_id=ext_id).first() or _match_already_exists(db, sport, l_cfg["code"], local_date, h_team, a_team):
                        continue
                    db.add(Match(
                        external_id=ext_id, sport=sport, country_code=c_code[:20],
                        league_code=l_cfg["code"][:50], league_name=l_cfg["name"][:140],
                        match_date=local_date, kickoff_utc=kickoff_utc,
                        home_team=h_team[:120], away_team=a_team[:120],
                        status="SCHEDULED", updated_at=datetime.utcnow(),
                    ))


# =====================================================================
# ROSE & STATISTICHE GIOCATORI (ZERO PORTIERI ASSOLUTO!)
# =====================================================================
def _belongs_to_current_thescore_team(p: dict, team_uri: str, ts_tid: str) -> bool:
    ct = p.get("current_team")
    if isinstance(ct, dict):
        u = ct.get("api_uri") or str(ct.get("id") or "")
        return u == team_uri or u == ts_tid
    if isinstance(ct, str) and ct:
        return ct == team_uri or ct.rstrip("/").split("/")[-1] == ts_tid
    for field in ("current_team_api_uri", "team_api_uri"):
        val = p.get(field)
        if isinstance(val, str) and val:
            return val == team_uri or val.rstrip("/").split("/")[-1] == ts_tid
    tm = p.get("team")
    if isinstance(tm, dict) and (tm.get("api_uri") or tm.get("id")):
        u = tm.get("api_uri") or str(tm.get("id") or "")
        return u == team_uri or u == ts_tid
    return True


def _find_thescore_team_roster(sport: str, league_code: str, team_name: str, team_id: str = "") -> tuple[list[dict], set[str]]:
    """Restituisce (giocatori_di_movimento, nomi_portieri_da_bannare)."""
    slug_candidates = []
    ts_tid = None
    gk_names = set()

    if team_id and team_id.startswith("ts:"):
        parts = team_id.split(":")
        if len(parts) == 3:
            slug_candidates.append(parts[1])
            ts_tid = parts[2]

    l_entry = THESCORE_LEAGUES.get(sport, {}).get(league_code)
    if l_entry:
        for s in l_entry[2]:
            if s not in slug_candidates:
                slug_candidates.append(s)

    if not slug_candidates:
        return [], gk_names

    ts_slug, _ = _resolve_working_thescore_slug(league_code, slug_candidates)
    if not ts_slug:
        return [], gk_names

    teams = _safe_get(f"https://api.thescore.com/{ts_slug}/teams", use_std=True)
    if isinstance(teams, list):
        for t in teams:
            full = t.get("full_name") or t.get("name") or ""
            short = t.get("medium_name") or t.get("short_name") or ""
            if teams_match(full, team_name) or (short and teams_match(short, team_name)):
                ts_tid = str(t.get("id"))
                break

    if not ts_tid:
        return [], gk_names

    team_uri = f"/{ts_slug}/teams/{ts_tid}"
    players_by_name = {}

    for ep_url, is_strict_roster in (
        (f"https://api.thescore.com/{ts_slug}/teams/{ts_tid}/rosters", True),
        (f"https://api.thescore.com/{ts_slug}/teams/{ts_tid}/players", False),
    ):
        r_data = _safe_get(ep_url, use_std=True)
        r_list = r_data if isinstance(r_data, list) else ((r_data or {}).get("rosters") or (r_data or {}).get("players") or [])
        for item in r_list:
            p = item.get("player") if isinstance(item, dict) and item.get("player") else item
            if not isinstance(p, dict):
                continue
            if p.get("status") in ("inactive", "retired") or p.get("active") is False:
                continue
            if not is_strict_roster and not _belongs_to_current_thescore_team(p, team_uri, ts_tid):
                continue

            pname = (p.get("full_name") or p.get("player_name") or p.get("name") or "").strip()
            pos = (p.get("position_abbreviation") or p.get("position") or item.get("position") or "").strip()
            if not pname:
                continue

            # Se è un portiere, lo registra nella blacklist `gk_names` e lo salta!
            if sport == "football" and is_goalkeeper(pos):
                gk_names.add(pname.lower())
                continue

            st = p.get("season_stats") or p.get("stats") or {}
            gp = max(1, _opt_int(st.get("games_played") or st.get("appearances") or 1) or 1) if isinstance(st, dict) else 1
            ppg = float(st.get("points_per_game") or st.get("points_average") or st.get("ppg") or 0.0) if isinstance(st, dict) else 0.0
            if ppg > 48.0 and gp > 1:
                ppg = round(ppg / gp, 1)
            rpg = float(st.get("rebounds_per_game") or st.get("rebounds_average") or st.get("rpg") or 0.0) if isinstance(st, dict) else 0.0
            if rpg > 22.0 and gp > 1:
                rpg = round(rpg / gp, 1)
            bpg = float(st.get("blocks_per_game") or st.get("blocks_average") or st.get("bpg") or 0.0) if isinstance(st, dict) else 0.0
            if bpg > 6.0 and gp > 1:
                bpg = round(bpg / gp, 2)
            goals = (_opt_int(st.get("goals")) or 0) if isinstance(st, dict) else 0

            players_by_name[pname.lower()] = {
                "name": pname,
                "pos": pos or ("F" if sport == "football" else "G/F"),
                "goals": goals,
                "ppg": round(ppg, 1),
                "rpg": round(rpg, 1),
                "bpg": round(bpg, 2),
            }
        if len(players_by_name) >= 6:
            break

    if sport == "basketball" and ts_slug == "nba":
        pr_data = _safe_get("https://api.thescore.com/nba/player_records", use_std=True)
        pr_list = pr_data if isinstance(pr_data, list) else ((pr_data or {}).get("player_records") or [])
        valid_current_from_pr = set()
        for it in pr_list:
            pl = it.get("player") or {}
            rec_t_uri = (it.get("team") or {}).get("api_uri") or it.get("team_api_uri") or ""
            pname = (pl.get("full_name") or it.get("player_name") or pl.get("name") or "").strip()
            if not pname:
                continue
            k = pname.lower()
            if rec_t_uri != team_uri:
                if rec_t_uri and k in players_by_name:
                    del players_by_name[k]
                continue

            valid_current_from_pr.add(k)
            st = it.get("stats") or it
            gp = max(1, _opt_int(st.get("games_played") or 1) or 1)
            ppg = float(st.get("points_per_game") or st.get("points_average") or 0.0) or (float(st.get("points") or 0) / gp)
            if ppg > 48.0 and gp > 1:
                ppg = ppg / gp
            rpg = float(st.get("rebounds_per_game") or st.get("rebounds_average") or 0.0) or (float(st.get("rebounds") or st.get("total_rebounds") or 0) / gp)
            if rpg > 22.0 and gp > 1:
                rpg = rpg / gp
            bpg = float(st.get("blocks_per_game") or st.get("blocks_average") or 0.0) or (float(st.get("blocks") or 0) / gp)
            if bpg > 6.0 and gp > 1:
                bpg = bpg / gp

            if k not in players_by_name:
                players_by_name[k] = {
                    "name": pname,
                    "pos": (pl.get("position_abbreviation") or pl.get("position") or "G/F").strip(),
                    "goals": 0, "ppg": 0.0, "rpg": 0.0, "bpg": 0.0,
                }
            if 0 < ppg <= 45.0:
                players_by_name[k]["ppg"] = round(ppg, 1)
            if 0 < rpg <= 20.0:
                players_by_name[k]["rpg"] = round(rpg, 1)
            if 0 <= bpg <= 5.0:
                players_by_name[k]["bpg"] = round(bpg, 2)

        if len(valid_current_from_pr) >= 5:
            players_by_name = {k: v for k, v in players_by_name.items() if k in valid_current_from_pr}

    return list(players_by_name.values()), gk_names


def _fetch_wikidata_club_roster(sport: str, team_name: str) -> tuple[list[dict], set[str]]:
    clean_q = normalize_team_key(team_name)
    gk_names = set()
    hits = []
    for q, lang in ((team_name, "it"), (clean_q, "it"), (clean_q, "en")):
        if not q or len(q) < 3:
            continue
        search_data = _safe_get(
            "https://www.wikidata.org/w/api.php",
            params={"action": "wbsearchentities", "search": q, "language": lang, "format": "json", "limit": 6},
            headers=WIKI_API_HEADERS,
            use_std=True,
        )
        hits = (search_data or {}).get("search") or []
        if hits:
            break

    sport_words = ("calcio", "football", "soccer") if sport == "football" else ("pallacanestro", "basket", "basketball")
    qid = None
    for h in hits:
        desc = (h.get("description") or "").lower()
        if any(w in desc for w in sport_words):
            qid = h.get("id")
            break
    if not qid and hits:
        qid = hits[0].get("id")
    if not qid:
        return [], gk_names

    sparql = f"""
    SELECT DISTINCT ?playerLabel ?posLabel ?start WHERE {{
      ?player p:P54 ?stmt .
      ?stmt ps:P54 wd:{qid} .
      FILTER NOT EXISTS {{ ?stmt pq:P582 ?end . }}
      OPTIONAL {{ ?stmt pq:P580 ?start . }}
      FILTER(!BOUND(?start) || YEAR(?start) >= 2022)
      OPTIONAL {{ ?player wdt:P569 ?dob . }}
      FILTER(!BOUND(?dob) || YEAR(?dob) >= 1988)
      OPTIONAL {{ ?player wdt:P413 ?pos . }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "it,en". }}
    }}
    ORDER BY DESC(?start)
    LIMIT 28
    """
    res = _safe_get("https://query.wikidata.org/sparql", params={"query": sparql}, headers=WIKI_SPARQL_HEADERS, use_std=True)
    bindings = ((res or {}).get("results") or {}).get("bindings") or []
    out = []
    seen = set()
    for b in bindings:
        pname = (b.get("playerLabel", {}).get("value") or "").strip()
        pos = (b.get("posLabel", {}).get("value") or "").strip()
        if not pname or re.match(r"^Q\d+$", pname):
            continue
        if sport == "football" and is_goalkeeper(pos):
            gk_names.add(pname.lower())
            continue
        if pname.lower() in seen or pname.lower() in gk_names:
            continue
        seen.add(pname.lower())
        out.append({"name": pname, "pos": pos or ("Forward" if sport == "football" else "G/F"), "goals": 0, "ppg": 0.0, "rpg": 0.0, "bpg": 0.0})
    return out, gk_names


def _fetch_tsdb_searchplayers_direct(sport: str, team_name: str) -> tuple[list[dict], set[str]]:
    clean_name = normalize_team_key(team_name)
    expected = "soccer" if sport == "football" else "basketball"
    out = []
    gk_names = set()
    for q in dict.fromkeys([team_name, clean_name, clean_name.title()]):
        if not q or len(q) < 3:
            continue
        d = _safe_get(f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/searchplayers.php", params={"t": q}, use_std=True)
        for p in (d or {}).get("player") or []:
            sp = (p.get("strSport") or "").lower()
            if sp and expected not in sp:
                continue
            name = (p.get("strPlayer") or "").strip()
            pos = (p.get("strPosition") or "").strip()
            if not name or any(w in pos.lower() for w in ("manager", "coach")):
                continue
            if sport == "football" and is_goalkeeper(pos):
                gk_names.add(name.lower())
                continue
            if not any(x["name"].lower() == name.lower() for x in out):
                out.append({"name": name, "pos": pos or "Player", "goals": 0, "ppg": 0.0, "rpg": 0.0, "bpg": 0.0})
        if len(out) >= 4:
            break
    return out, gk_names


def _fetch_squad_multi_source(db, sport: str, league_code: str, team_name: str, team_id: str = "") -> tuple[list[dict], set[str]]:
    cache_key = f"v9_{normalize_team_key(team_name)}"[:120]
    cached = db.query(PlayerCache).filter_by(sport=sport, league_code=league_code, team_id=cache_key).first()
    if cached and (datetime.utcnow() - cached.updated_at) < timedelta(hours=24):
        payload = json.loads(cached.players_json or "{}")
        if isinstance(payload, dict) and payload.get("players"):
            return payload["players"], set(payload.get("gks") or [])

    out = []
    all_gks = set()

    try:
        ts_roster, gks1 = _find_thescore_team_roster(sport, league_code, team_name, team_id)
        all_gks.update(gks1)
        out.extend(ts_roster)
    except Exception:
        pass

    if len(out) < 5 or sport == "football":
        try:
            tsdb_p, gks2 = _fetch_tsdb_searchplayers_direct(sport, team_name)
            all_gks.update(gks2)
            for tp in tsdb_p:
                if tp["name"].lower() not in all_gks and not any(x["name"].lower() == tp["name"].lower() for x in out):
                    out.append(tp)
        except Exception:
            pass

    if len(out) < 4:
        try:
            wd_roster, gks3 = _fetch_wikidata_club_roster(sport, team_name)
            all_gks.update(gks3)
            for wp in wd_roster:
                if wp["name"].lower() not in all_gks and not any(x["name"].lower() == wp["name"].lower() for x in out):
                    out.append(wp)
        except Exception:
            pass

    # Filtro finale: rimuove chiunque sia nella lista portieri `all_gks` o abbia ruolo portiere
    out = [p for p in out if p["name"].lower() not in all_gks and not (sport == "football" and is_goalkeeper(p.get("pos") or ""))]

    if out:
        if not cached:
            cached = PlayerCache(sport=sport, league_code=league_code, team_id=cache_key)
            db.add(cached)
        cached.players_json = json.dumps({"players": out[:30], "gks": list(all_gks)}, ensure_ascii=False)
        cached.updated_at = datetime.utcnow()
        db.commit()

    return out[:30], all_gks


def get_football_team_scorers(db, league_code: str, team_name: str, team_id: str = "") -> list[dict]:
    # Carica prima la rosa e la blacklist di TUTTI i portieri della squadra!
    squad, gk_blacklist = _fetch_squad_multi_source(db, "football", league_code, team_name, team_id)
    merged = {}

    # 1. Marcatori ESTERNI: i gol contano, il ruolo no. Niente etichetta finta da attaccante.
    for r in db.query(ExternalScorer).all():
        if len(r.team_name) > 3 and teams_match(r.team_name, team_name):
            k = r.player_name.lower()
            if k in gk_blacklist:
                continue
            if k not in merged or r.goals > merged[k]["ext_goals"]:
                merged[k] = {
                    "name": r.player_name,
                    "pos": "",
                    "ext_goals": r.goals,
                    "int_goals": 0,
                    "apps": r.played_matches,
                    "source": "Esterno",
                }

    # 2. Marcatori INTERNI (tabellini archiviati dal bot)
    t_key = normalize_team_key(team_name)
    for r in db.query(InternalPlayerStat).filter_by(sport="football").all():
        if teams_match(r.team_name, team_name) or r.team_key == t_key:
            k = r.player_name.lower()
            if k in gk_blacklist:
                continue
            if k in merged:
                merged[k]["int_goals"] = r.goals
            else:
                merged[k] = {
                    "name": r.player_name,
                    "pos": "",
                    "ext_goals": 0,
                    "int_goals": r.goals,
                    "apps": r.matches_recorded,
                    "source": "Archivio Bot",
                }

    # 3. Ruolo vero dalla rosa. I difensori restano se hanno gol. Chi ha 0 gol non scavalca chi segna.
    for p in squad:
        k = p["name"].lower()
        pos_raw = (p.get("pos") or "").strip()
        if k in gk_blacklist or is_goalkeeper(pos_raw):
            merged.pop(k, None)
            continue
        p_goals = int(p.get("goals") or 0)
        if k in merged:
            if pos_raw:
                merged[k]["pos"] = pos_raw
            if p_goals > merged[k]["ext_goals"]:
                merged[k]["ext_goals"] = p_goals
        elif p_goals > 0:
            merged[k] = {
                "name": p["name"],
                "pos": pos_raw,
                "ext_goals": p_goals,
                "int_goals": 0,
                "apps": 0,
                "source": "Rosa Reale",
            }

    ranked = sorted(merged.values(), key=lambda item: (item["ext_goals"] + item["int_goals"], item["ext_goals"]), reverse=True)
    scored = [p for p in ranked if p["ext_goals"] + p["int_goals"] > 0]
    return (scored or ranked)[:6]


def get_basketball_team_players(db, league_code: str, team_name: str, team_id: str = "") -> list[dict]:
    squad, _ = _fetch_squad_multi_source(db, "basketball", league_code, team_name, team_id)
    if not squad:
        return []

    out = []
    for p in squad:
        pos_u = (p.get("pos") or "").upper()
        pos_l = pos_u.lower()
        if pos_u in ("C", "FC", "F-C", "C-F") or any(w in pos_l for w in ("center", "centro", "pivot")):
            role = "Centro"
        elif pos_u == "PF" or "power" in pos_l or "ala grande" in pos_l:
            role = "Ala Grande"
        elif pos_u in ("SF", "F") or any(w in pos_l for w in ("forward", "ala")):
            role = "Ala"
        elif pos_u == "PG" or any(w in pos_l for w in ("point", "playmaker")):
            role = "Playmaker"
        elif pos_u in ("SG", "G", "GF", "G-F") or any(w in pos_l for w in ("guard", "guardia")):
            role = "Guardia"
        else:
            role = "Esterno"
        out.append({
            "name": p["name"],
            "pos": role,
            "ppg": float(p.get("ppg") or 0.0),
            "rpg": float(p.get("rpg") or 0.0),
            "bpg": float(p.get("bpg") or 0.0),
        })

    out.sort(key=lambda x: (x["ppg"], x["rpg"]), reverse=True)
    return out[:6]


# =====================================================================
# ARCHIVIO INTERNO, QUOTE & ROI
# =====================================================================
def _archive_finished_match(db, external_id: str, sport: str, league_code: str, league_name: str, match_date: str, home: str, away: str, hs: int, as_: int) -> bool:
    existing = db.query(MatchHistory).filter_by(external_id=external_id).first()
    if existing:
        existing.home_score = hs
        existing.away_score = as_
        return False
    same_day = db.query(MatchHistory).filter_by(sport=sport, match_date=match_date).all()
    for s in same_day:
        if teams_match(s.home_team, home) and teams_match(s.away_team, away):
            return False
    db.add(MatchHistory(
        external_id=external_id, sport=sport, league_code=league_code[:50], league_name=league_name[:140],
        match_date=match_date, home_team=home[:120], away_team=away[:120],
        home_score=hs, away_score=as_, timeline_checked=True,
    ))
    return True


def rebuild_internal_team_stats(db):
    finals = db.query(Match).filter_by(status="FINAL").all()
    for m in finals:
        if m.home_score is not None and m.away_score is not None:
            _archive_finished_match(db, m.external_id, m.sport, m.league_code, m.league_name, m.match_date, m.home_team, m.away_team, m.home_score, m.away_score)
    db.flush()

    history = db.query(MatchHistory).order_by(MatchHistory.match_date.asc(), MatchHistory.id.asc()).all()
    agg = {}

    for h in history:
        for side in ("home", "away"):
            t_name = h.home_team if side == "home" else h.away_team
            t_key = normalize_team_key(t_name)
            if not t_key:
                continue
            gf = h.home_score if side == "home" else h.away_score
            ga = h.away_score if side == "home" else h.home_score
            ht_gf = h.ht_home_score if side == "home" else h.ht_away_score
            ht_ga = h.ht_away_score if side == "home" else h.ht_home_score
            cf = h.home_corners if side == "home" else h.away_corners
            ca = h.away_corners if side == "home" else h.home_corners
            yf = h.home_yellow if side == "home" else h.away_yellow
            ya = h.away_yellow if side == "home" else h.home_yellow
            rf = h.home_red if side == "home" else h.away_red
            ra = h.away_red if side == "home" else h.home_red

            key = (h.sport, t_key)
            if key not in agg:
                agg[key] = {
                    "team_name": t_name, "league_name": h.league_name,
                    "gp": 0, "w": 0, "d": 0, "l": 0,
                    "gf": 0, "ga": 0, "h_gp": 0, "h_gf": 0, "a_gp": 0, "a_gf": 0,
                    "ht_gp": 0, "ht_gf": 0, "ht_ga": 0,
                    "c_gp": 0, "cf": 0, "ca": 0,
                    "k_gp": 0, "kf": 0, "ka": 0, "red_matches": 0,
                    "o25": 0, "btts": 0, "form": [],
                }
            st = agg[key]
            st["team_name"] = t_name
            st["league_name"] = h.league_name
            st["gp"] += 1
            st["gf"] += gf
            st["ga"] += ga
            if side == "home":
                st["h_gp"] += 1
                st["h_gf"] += gf
            else:
                st["a_gp"] += 1
                st["a_gf"] += gf

            if ht_gf is not None and ht_ga is not None:
                st["ht_gp"] += 1
                st["ht_gf"] += ht_gf
                st["ht_ga"] += ht_ga
            if cf is not None and ca is not None:
                st["c_gp"] += 1
                st["cf"] += cf
                st["ca"] += ca
            if yf is not None and ya is not None:
                st["k_gp"] += 1
                rf_v, ra_v = (rf or 0), (ra or 0)
                st["kf"] += yf + rf_v
                st["ka"] += ya + ra_v
                if (rf_v + ra_v) > 0:
                    st["red_matches"] += 1

            if gf > ga:
                st["w"] += 1
                st["form"].append("W")
            elif gf == ga:
                st["d"] += 1
                st["form"].append("D")
            else:
                st["l"] += 1
                st["form"].append("L")

            if (gf + ga) >= 3:
                st["o25"] += 1
            if gf > 0 and ga > 0:
                st["btts"] += 1

    for (sport, t_key), st in agg.items():
        rec = db.query(InternalTeamStat).filter_by(sport=sport, team_key=t_key).first()
        if not rec:
            rec = InternalTeamStat(sport=sport, team_key=t_key)
            db.add(rec)
        gp = st["gp"]
        rec.team_name = st["team_name"][:120]
        rec.league_name = st["league_name"][:140]
        rec.games_played = gp
        rec.wins, rec.draws, rec.losses = st["w"], st["d"], st["l"]
        rec.home_games, rec.away_games = st["h_gp"], st["a_gp"]
        rec.gf_avg = round(st["gf"] / gp, 2)
        rec.ga_avg = round(st["ga"] / gp, 2)
        rec.home_gf_avg = round(st["h_gf"] / st["h_gp"], 2) if st["h_gp"] > 0 else rec.gf_avg
        rec.away_gf_avg = round(st["a_gf"] / st["a_gp"], 2) if st["a_gp"] > 0 else rec.gf_avg
        rec.ht_gf_avg = round(st["ht_gf"] / st["ht_gp"], 2) if st["ht_gp"] >= 3 else round(rec.gf_avg * 0.44, 2)
        rec.ht_ga_avg = round(st["ht_ga"] / st["ht_gp"], 2) if st["ht_gp"] >= 3 else round(rec.ga_avg * 0.44, 2)
        rec.corners_for_avg = round(st["cf"] / st["c_gp"], 2) if st["c_gp"] >= 3 else 5.1
        rec.corners_against_avg = round(st["ca"] / st["c_gp"], 2) if st["c_gp"] >= 3 else 4.9
        rec.cards_for_avg = round(st["kf"] / st["k_gp"], 2) if st["k_gp"] >= 3 else 2.1
        rec.cards_against_avg = round(st["ka"] / st["k_gp"], 2) if st["k_gp"] >= 3 else 2.1
        rec.red_rate = round(st["red_matches"] / st["k_gp"], 3) if st["k_gp"] >= 3 else 0.14
        rec.over_25_pct = round((st["o25"] / gp) * 100, 1)
        rec.btts_pct = round((st["btts"] / gp) * 100, 1)
        rec.recent_form = "".join(st["form"][-5:])
        rec.updated_at = datetime.utcnow()


def fetch_real_odds(db):
    if not ODDS_API_KEY:
        return
    for sport, s_cfg in LEAGUES_CONFIG.items():
        if sport == "tennis":
            continue
        for _, c_cfg in s_cfg["countries"].items():
            for l_cfg in c_cfg["leagues"]:
                odds_key = l_cfg.get("odds_key")
                if not odds_key:
                    continue
                data = _safe_get(
                    f"https://api.the-odds-api.com/v4/sports/{odds_key}/odds",
                    params={"apiKey": ODDS_API_KEY, "regions": "eu", "markets": "h2h,totals", "oddsFormat": "decimal"},
                    use_std=True,
                )
                if not data or not isinstance(data, list):
                    continue
                candidates = db.query(Match).filter_by(sport=sport, league_code=l_cfg["code"], status="SCHEDULED").all()
                for ev in data:
                    target = next(
                        (m for m in candidates if teams_match(ev.get("home_team", ""), m.home_team) and teams_match(ev.get("away_team", ""), m.away_team)),
                        None,
                    )
                    if not target or not ev.get("bookmakers"):
                        continue
                    best_odds = {}
                    for bm in ev["bookmakers"][:5]:
                        for mkt in bm.get("markets", []):
                            m_key = mkt["key"]
                            for out in mkt.get("outcomes", []):
                                name, price, point = out["name"], float(out["price"]), out.get("point")
                                key = f"{m_key}_{name}_{point}" if point is not None else f"{m_key}_{name}"
                                best_odds[key] = max(best_odds.get(key, 0.0), price)
                    target.odds_json = json.dumps(best_odds)


def detect_basketball_b2b(db):
    matches = db.query(Match).filter_by(sport="basketball").all()
    team_dates = {}
    for m in matches:
        team_dates.setdefault(m.home_team, set()).add(m.match_date)
        team_dates.setdefault(m.away_team, set()).add(m.match_date)
    for m in matches:
        try:
            prev_day = (datetime.strptime(m.match_date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
            m.home_b2b = prev_day in team_dates.get(m.home_team, set())
            m.away_b2b = prev_day in team_dates.get(m.away_team, set())
        except Exception:
            pass


def grade_past_predictions(db):
    for pred in db.query(Prediction).filter_by(outcome="PENDING").all():
        m = db.query(Match).filter_by(id=pred.match_id).first()
        if not m or m.status != "FINAL" or m.home_score is None or m.away_score is None:
            continue
        hs, as_ = m.home_score, m.away_score
        total, diff, code, won = hs + as_, hs - as_, pred.selection_code, None

        if code == "HOME_WIN":
            won = hs > as_
        elif code == "DRAW":
            won = hs == as_
        elif code == "AWAY_WIN":
            won = as_ > hs
        elif code == "DC_1X":
            won = hs >= as_
        elif code == "DC_X2":
            won = as_ >= hs
        elif code == "DC_12":
            won = hs != as_
        elif code.startswith("OVER_"):
            won = total > float(code.replace("OVER_", "").replace("_", "."))
        elif code.startswith("UNDER_"):
            won = total < float(code.replace("UNDER_", "").replace("_", "."))
        elif code == "BTTS_YES":
            won = hs > 0 and as_ > 0
        elif code == "BTTS_NO":
            won = hs == 0 or as_ == 0
        elif code.startswith("MG_"):
            lo, hi = [int(x) for x in code.split("_")[1:3]]
            won = lo <= total <= hi
        elif code.startswith("H_MG_"):
            lo, hi = [int(x) for x in code.split("_")[2:4]]
            won = lo <= hs <= hi
        elif code.startswith("A_MG_"):
            lo, hi = [int(x) for x in code.split("_")[2:4]]
            won = lo <= as_ <= hi
        elif code == "HOME_SCORE_YES":
            won = hs >= 1
        elif code == "AWAY_SCORE_YES":
            won = as_ >= 1
        elif code == "HOME_OVER_1_5":
            won = hs >= 2
        elif code == "AWAY_OVER_1_5":
            won = as_ >= 2
        elif code == "WIN_NIL_1":
            won = hs > 0 and as_ == 0
        elif code == "WIN_NIL_2":
            won = as_ > 0 and hs == 0
        elif code == "HCP_1_M1":
            won = diff >= 2
        elif code == "HCP_2_M1":
            won = (-diff) >= 2
        elif code.startswith("COMBO_1_O15"):
            won = hs > as_ and total >= 2
        elif code.startswith("COMBO_2_O15"):
            won = as_ > hs and total >= 2
        elif code.startswith("COMBO_1_O25"):
            won = hs > as_ and total >= 3
        elif code.startswith("COMBO_2_O25"):
            won = as_ > hs and total >= 3
        elif code.startswith("COMBO_1X_O15"):
            won = hs >= as_ and total >= 2
        elif code.startswith("COMBO_X2_O15"):
            won = as_ >= hs and total >= 2
        elif code.startswith("BASK_OVER_"):
            won = total > float(code.split("_")[-1])
        elif code.startswith("BASK_UNDER_"):
            won = total < float(code.split("_")[-1])
        elif code.startswith("BASK_COVER_H_"):
            won = diff > float(code.split("_")[-1])
        elif code.startswith("BASK_COVER_A_"):
            won = (-diff) > float(code.split("_")[-1])
        elif code.startswith("BASK_PLUS_H_"):
            won = (-diff) < float(code.split("_")[-1])
        elif code.startswith("BASK_PLUS_A_"):
            won = diff < float(code.split("_")[-1])
        elif code == "TENNIS_2_0_HOME":
            won = hs == 2 and as_ == 0
        elif code == "TENNIS_2_0_AWAY":
            won = as_ == 2 and hs == 0
        elif code == "TENNIS_3_SETS":
            won = (hs + as_) == 3
        elif code == "TENNIS_SET_HOME":
            won = hs >= 1
        elif code == "TENNIS_SET_AWAY":
            won = as_ >= 1

        if won is True:
            pred.outcome, pred.profit = "WON", round(pred.odds - 1.0, 2)
        elif won is False:
            pred.outcome, pred.profit = "LOST", -1.0
        elif won is None and m.sport == "football":
            pred.outcome, pred.profit = "VOID", 0.0


def run_diagnostics() -> str:
    now_it = datetime.now(TZ)
    today_it = now_it.strftime("%d/%m/%Y %H:%M")

    db = SessionLocal()
    try:
        fb_cnt = apply_upcoming(db.query(Match).filter_by(sport="football")).count()
        bk_cnt = apply_upcoming(db.query(Match).filter_by(sport="basketball")).count()
        tn_cnt = apply_upcoming(db.query(Match).filter_by(sport="tennis")).count()
        day_bits = []
        for d in window_dates():
            n_bk = apply_upcoming(db.query(Match).filter_by(sport="basketball", match_date=d)).count()
            n_tn = apply_upcoming(db.query(Match).filter_by(sport="tennis", match_date=d)).count()
            day_bits.append(f"{d[8:10]}/{d[5:7]} bk {n_bk} tn {n_tn}")
        days_lbl = " | ".join(day_bits)
        h_cnt = db.query(MatchHistory).count()
        hc_cnt = db.query(MatchHistory).filter(MatchHistory.home_corners.isnot(None)).count()
        it_cnt = db.query(InternalTeamStat).count()
        es_cnt = db.query(ExternalScorer).count()

        ata_test = get_football_team_scorers(db, "ita.1", "Atalanta BC")
        nba_test = get_basketball_team_players(db, "nba", "Boston Celtics")
    finally:
        db.close()

    ata_sample = ", ".join(f"{x['name']} ({x['pos']}, {x['ext_goals']}G)" for x in ata_test[:3]) or "nessuno"
    nba_sample = ", ".join(f"{x['name']} [{x['ppg']}pt]" for x in nba_test[:3]) or "nessuno"
    sync_lbl = "⏳ IN CORSO" if SYNC_STATUS["running"] else f"✅ Pronto (ultimo: {SYNC_STATUS['last_finished'] or 'mai'})"

    return (
        f"🛠 <b>DIAGNOSTICA LIVE BOT v9</b>\n"
        f"• Ora Italiana: <code>{today_it}</code> | Sync: <b>{sync_lbl}</b>\n"
        f"• Calendario ancora da giocare: ⚽ <code>{fb_cnt}</code> | 🏀 <code>{bk_cnt}</code> | 🎾 <code>{tn_cnt}</code>\n"
        f"• Giorni (ora Roma): <code>{days_lbl}</code>\n"
        f"• Marcatori DB (senza portieri): <code>{es_cnt}</code>\n"
        f"• Test Atalanta: <code>{len(ata_test)}</code> ({ata_sample})\n"
        f"• Test NBA Celtics: <code>{len(nba_test)}</code> ({nba_sample})\n"
        f"• Archivio: <code>{h_cnt}</code> gare (<code>{hc_cnt}</code> con Corner/Cart./1°T) | <code>{it_cnt}</code> squadre"
    )


def sync_all_data() -> dict:
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"already_running": True}

    SYNC_STATUS["running"] = True
    SYNC_STATUS["started_at"] = datetime.now(TZ).strftime("%d/%m/%Y %H:%M:%S")
    logger.info("Avvio sincronizzazione completa v9 (Zero Portieri + NBA 7gg completi + Tennis All Tours)...")
    db = SessionLocal()
    try:
        today_local = datetime.now(TZ).date()
        dates_iso = window_dates()
        valid_dates = set(dates_iso)

        try:
            grade_past_predictions(db)
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("Errore chiusura pronostici prima della pulizia: %s", e)
        purge_outside_window(db)

        db.query(PlayerCache).filter(~PlayerCache.team_id.like("v9_%")).delete(synchronize_session=False)
        # Svuota e ricarica ExternalScorer pulito al 100% per eliminare eventuali portieri salvati dalle versioni precedenti!
        db.query(ExternalScorer).delete()
        db.commit()

        try:
            fetch_football_data_uk_history(db)
        except Exception as e:
            db.rollback()
            logger.warning("Errore Football-Data.co.uk: %s", e)

        try:
            fetch_thescore_all(db, dates_iso)
        except Exception as e:
            db.rollback()
            logger.warning("Errore theScore: %s", e)

        try:
            bk_added = fetch_espn_basketball(db, dates_iso)
            logger.info("Basket ESPN (finestra Roma): +%d partite", bk_added)
        except Exception as e:
            db.rollback()
            logger.warning("Errore basket ESPN: %s", e)

        try:
            soc_added = fetch_espn_soccer(db, dates_iso)
            logger.info("Calcio ESPN (finestra Roma): +%d partite", soc_added)
        except Exception as e:
            db.rollback()
            logger.warning("Errore calcio ESPN: %s", e)

        try:
            tn_added, tn_diag = fetch_tennis_7d_all_sources(db, dates_iso)
            logger.info("Tennis totale 7gg: +%d match (%s)", tn_added, tn_diag)
        except Exception as e:
            db.rollback()
            logger.warning("Errore Tennis 7d: %s", e)

        try:
            fetch_football_data_org(db, dates_iso)
        except Exception as e:
            db.rollback()
            logger.warning("Errore Football-Data.org: %s", e)

        for sport, leagues_map in TSDB_LEAGUES.items():
            for l_code, (c_code, l_name, tsdb_id) in leagues_map.items():
                try:
                    fetch_tsdb_league(db, sport, l_code, c_code, l_name, tsdb_id, dates_iso)
                    db.commit()
                except Exception as e:
                    db.rollback()
                    logger.warning("Errore TSDB %s: %s", l_code, e)

        try:
            fetch_odds_api_events_complete(db, valid_dates)
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("Errore Odds Events: %s", e)

        try:
            rebuild_internal_team_stats(db)
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("Errore ricostruzione stats interne: %s", e)

        try:
            detect_basketball_b2b(db)
            fetch_real_odds(db)
            grade_past_predictions(db)
            db.commit()
            purge_outside_window(db)
        except Exception as post_err:
            db.rollback()
            logger.warning("Errore post-sync: %s", post_err)

        counts = {
            "football": apply_upcoming(db.query(Match).filter_by(sport="football")).count(),
            "basketball": apply_upcoming(db.query(Match).filter_by(sport="basketball")).count(),
            "tennis": apply_upcoming(db.query(Match).filter_by(sport="tennis")).count(),
            "history": db.query(MatchHistory).count(),
            "int_teams": db.query(InternalTeamStat).count(),
            "ext_scorers": db.query(ExternalScorer).count(),
            "int_players": db.query(InternalPlayerStat).count(),
        }
        SYNC_STATUS["last_counts"] = counts
        SYNC_STATUS["last_finished"] = datetime.now(TZ).strftime("%d/%m/%Y %H:%M:%S")
        logger.info("Sincronizzazione completata! %s", counts)
        return counts
    finally:
        SYNC_STATUS["running"] = False
        _SYNC_LOCK.release()
        db.close()
