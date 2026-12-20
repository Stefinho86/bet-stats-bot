import csv
import io
import json
import logging
import re
import threading
import time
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
TSDB_KEY = "123"  # Chiave pubblica ufficiale v1 TheSportsDB (abilita searchteams + lookup_all_players + eventsday)

_SYNC_LOCK = threading.Lock()
SYNC_STATUS = {
    "running": False,
    "started_at": None,
    "last_finished": None,
    "last_counts": {},
}

# Mapping leghe su theScore Public API (zero key, zero blocchi datacenter, include stats giocatori reali!)
THESCORE_LEAGUES = {
    "football": {
        "ita.1": ("it", "Serie A", "serie_a"),
        "esp.1": ("es", "La Liga", "spa"),
        "eng.1": ("en", "Premier League", "epl"),
        "eng.2": ("en", "Championship", "efl_championship"),
        "eng.fa": ("en", "FA Cup", "eng_fed"),
        "eng.league_cup": ("en", "EFL Cup", "eng_lg_cup"),
        "fra.1": ("fr", "Ligue 1", "fran"),
        "ger.1": ("de", "Bundesliga", "bund"),
        "ned.1": ("nl", "Eredivisie", "ned"),
        "por.1": ("pt", "Primeira Liga", "por"),
        "tur.1": ("tr", "Süper Lig", "tur"),
        "sco.1": ("sc", "Premiership", "sco"),
        "usa.1": ("us", "MLS", "mls"),
        "uefa.champions": ("eu", "Champions League", "chlg"),
        "uefa.europa": ("eu", "Europa League", "uefa"),
        "uefa.europa.conf": ("eu", "Conference League", "uefa_conf"),
        "fifa.world": ("fifa", "Coppa del Mondo FIFA", "wcup"),
    },
    "basketball": {
        "nba": ("us", "NBA", "nba"),
    },
    "tennis": {
        "atp": ("atp", "ATP Tour", "atp"),
        "wta": ("wta", "WTA Tour", "wta"),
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
        "1907", "1909", "1919", "1899", "04", "05", "98", "1893", "de", "del", "la",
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
    common = [t for t in (ta & tb) if len(t) >= 4]
    return len(common) > 0


def _safe_get(url: str, params=None, headers=None, timeout=12, log_err=False, use_std=True):
    client = std_requests if use_std else HTTP
    req_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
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


def _safe_get_text(url: str, headers=None, timeout=15, use_std=True) -> str | None:
    client = std_requests if use_std else HTTP
    try:
        r = client.get(url, headers=headers, timeout=timeout)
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
    # Gestisce anche formati RFC2822 o ISO con millisecondi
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


def _match_already_exists(db, sport: str, league_code: str, match_date: str, home: str, away: str) -> Match | None:
    existing = db.query(Match).filter_by(sport=sport, league_code=league_code, match_date=match_date).all()
    for m in existing:
        if teams_match(home, m.home_team) and teams_match(away, m.away_team):
            return m
    return None


def _classify_tennis_tournament(title: str) -> tuple[str, str, bool, str]:
    """Classifica qualsiasi torneo di tennis in (country_code, league_code, is_slam, surface)."""
    t_low = (title or "").lower()
    is_slam = any(k in t_low for k in SLAM_KEYWORDS)

    if any(k in t_low for k in ("roland", "french", "clay", "monte", "rome", "roma", "madrid", "barcelona", "buenos", "rio", "bastad", "umag", "kitzbuhel")):
        surface = "Clay"
    elif any(k in t_low for k in ("wimbledon", "grass", "halle", "queen", "mallorca", "stuttgart", "s-hertogenbosch", "eastbourne")):
        surface = "Grass"
    else:
        surface = "Hard"

    if "challenger" in t_low or "125" in t_low:
        return "chal", "challenger", False, surface
    if "wta" in t_low or "women" in t_low or "billie jean" in t_low:
        return "wta", "wta", is_slam, surface
    return "atp", "atp", is_slam, surface


# =====================================================================
# MOTORE 1: THESCORE PUBLIC API (Calendario Calcio/NBA/Tennis + Marcatori Reali + NBA Player Props!)
# =====================================================================
def fetch_thescore_all(db, dates_iso: list[str]):
    """Scarica partite (Calcio, NBA, Tennis ATP/WTA) e Marcatori reali da api.thescore.com."""
    valid_dates = set(dates_iso)
    d_min, d_max = dates_iso[0], dates_iso[-1]

    for sport, l_map in THESCORE_LEAGUES.items():
        for l_code, (c_code, l_name, ts_slug) in l_map.items():
            # 1. Eventi nei prossimi 7 giorni (filtro game_date.in o lista eventi)
            url_ev = f"https://api.thescore.com/{ts_slug}/events"
            events = _safe_get(
                url_ev,
                params={"game_date.in": f"{d_min}T00:00:00.000Z..{d_max}T23:59:59.000Z"},
                use_std=True,
            )
            if not events or not isinstance(events, list):
                # Fallback schedule corrente
                sched = _safe_get(f"https://api.thescore.com/{ts_slug}/schedule", use_std=True)
                event_ids = []
                if isinstance(sched, dict):
                    for grp in sched.get("current_group", []) if isinstance(sched.get("current_group"), list) else []:
                        event_ids.extend(grp.get("event_ids", []))
                    for grp in sched.get("Current", []) if isinstance(sched.get("Current"), list) else []:
                        event_ids.extend(grp.get("event_ids", []))
                if event_ids:
                    chunk = ",".join(str(x) for x in event_ids[:60])
                    events = _safe_get(url_ev, params={"id.in": chunk}, use_std=True) or []

            if isinstance(events, list):
                for ev in events:
                    _upsert_thescore_event(db, sport, c_code, l_code, l_name, ts_slug, ev, valid_dates)
            db.commit()

            # 2. Capocannonieri reali Calcio da theScore (player_records / leaders)
            if sport == "football":
                _fetch_thescore_soccer_scorers(db, l_code, ts_slug)
                db.commit()


def _upsert_thescore_event(db, sport: str, c_code: str, l_code: str, l_name: str, ts_slug: str, ev: dict, valid_dates: set[str]):
    game_date = ev.get("game_date")
    if not game_date:
        return
    try:
        kickoff_utc, local_date = _parse_datetime(game_date)
    except Exception:
        return

    if sport == "tennis":
        # Nel tennis theScore usa home_team / away_team o player_1 / player_2
        h_obj = ev.get("home_team") or ev.get("away_player") or {}
        a_obj = ev.get("away_team") or ev.get("home_player") or {}
        h_name = (h_obj.get("full_name") or h_obj.get("name") or "").strip()
        a_name = (a_obj.get("full_name") or a_obj.get("name") or "").strip()
        if not h_name or not a_name or "TBD" in (h_name, a_name):
            return
        tourn_title = ev.get("tournament_name") or ev.get("season_name") or l_name
        tc_code, tl_code, is_slam, surface = _classify_tennis_tournament(f"{l_code} {tourn_title}")
        c_code, l_code = tc_code, tl_code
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

    def _to_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    hs_i, as_i = _to_int(hs), _to_int(as_)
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
    # Salva il riferimento theScore (es. "tscore:serie_a:14") se non c'è già
    if h_obj.get("id"):
        match.home_team_id = f"ts:{ts_slug}:{h_obj.get('id')}"[:60]
    if a_obj.get("id"):
        match.away_team_id = f"ts:{ts_slug}:{a_obj.get('id')}"[:60]
    if sport == "tennis":
        match.is_slam = is_slam
        match.surface = surface
        match.home_rank = _to_int(h_obj.get("seed") or h_obj.get("ranking")) or match.home_rank or 65
        match.away_rank = _to_int(a_obj.get("seed") or a_obj.get("ranking")) or match.away_rank or 75
    match.status = status
    if status in ("LIVE", "FINAL") and hs_i is not None and as_i is not None:
        match.home_score = hs_i
        match.away_score = as_i
    match.updated_at = datetime.utcnow()


def _fetch_thescore_soccer_scorers(db, league_code: str, ts_slug: str):
    """Estrae i capocannonieri reali con il loro VERO club da api.thescore.com/{slug}/leaders."""
    for ep in (f"https://api.thescore.com/{ts_slug}/leaders", f"https://api.thescore.com/{ts_slug}/player_records"):
        data = _safe_get(ep, params={"stat_category": "goals", "limit": 50}, use_std=True)
        if not data:
            continue
        items = data if isinstance(data, list) else (data.get("leaders") or data.get("player_records") or [])
        saved = 0
        for it in items:
            pl = it.get("player") or it
            tm = it.get("team") or pl.get("team") or {}
            p_name = (pl.get("full_name") or pl.get("player_name") or pl.get("name") or "").strip()[:120]
            t_name = (tm.get("full_name") or tm.get("name") or it.get("team_name") or "").strip()[:120]
            goals_raw = it.get("value") or it.get("stat") or it.get("goals") or (it.get("stats") or {}).get("goals") or 0
            try:
                goals = int(float(goals_raw))
            except (TypeError, ValueError):
                goals = 0
            if not p_name or not t_name or goals <= 0:
                continue
            ex = db.query(ExternalScorer).filter_by(league_code=league_code, team_name=t_name, player_name=p_name).first()
            if not ex:
                ex = ExternalScorer(league_code=league_code, team_name=t_name, player_name=p_name)
                db.add(ex)
            ex.goals = goals
            ex.updated_at = datetime.utcnow()
            saved += 1
        if saved > 0:
            break


# =====================================================================
# MOTORE 2: TENNIS DINAMICO (ATP, WTA, SLAM, CHALLENGER — Oggi + 7 Giorni!)
# =====================================================================
def fetch_dynamic_tennis_7d(db, dates_iso: list[str]):
    """
    Cattura TUTTI i tornei di tennis attivi questa settimana (ATP, WTA, Slam, Challenger, Next Gen, Finals):
    1) TheSportsDB eventsday.php?d=YYYY-MM-DD&s=Tennis (copre ATP, WTA, Challenger, ITF/Esibizioni)
    2) The Odds API /v4/sports -> scopre tutte le chiavi 'tennis_*' attive (0 crediti!) e scarica /events (0 crediti!)
    """
    valid_dates = set(dates_iso)

    # A) TheSportsDB giorno per giorno per lo sport Tennis (chiave "123")
    for d_iso in dates_iso:
        data = _safe_get(
            f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventsday.php",
            params={"d": d_iso, "s": "Tennis"},
            use_std=True,
        )
        events = (data or {}).get("events") or []
        for ev in events:
            h_name = (ev.get("strHomeTeam") or "").strip()
            a_name = (ev.get("strAwayTeam") or "").strip()
            if not h_name or not a_name:
                # Alcuni eventi tennis TSDB mettono "Giocatore A vs Giocatore B" in strEvent
                ev_title = (ev.get("strEvent") or "").strip()
                if " vs " in ev_title.lower():
                    parts = re.split(r"\s+vs\.?\s+", ev_title, flags=re.IGNORECASE)
                    if len(parts) == 2:
                        h_name, a_name = parts[0].strip(), parts[1].strip()
            if not h_name or not a_name:
                continue

            league_str = ev.get("strLeague") or "Tennis Tour"
            c_code, l_code, is_slam, surface = _classify_tennis_tournament(league_str)
            dt_str = ev.get("strTimestamp") or f"{ev.get('dateEvent', d_iso)}T{ev.get('strTime') or '12:00:00'}Z"
            try:
                kickoff_utc, local_date = _parse_datetime(dt_str)
            except Exception:
                kickoff_utc, local_date = datetime.utcnow(), d_iso

            hs, as_ = ev.get("intHomeScore"), ev.get("intAwayScore")
            has_score = hs is not None and as_ is not None and str(hs).isdigit() and str(as_).isdigit()
            st_txt = (ev.get("strStatus") or "").upper()
            is_final = has_score and st_txt in ("FT", "MATCH FINISHED", "FINAL", "ENDED")

            ext_id = f"tsdb_ten_{ev.get('idEvent')}"[:120]
            if is_final:
                _archive_finished_match(db, ext_id, "tennis", l_code, league_str, local_date, h_name, a_name, int(hs), int(as_))

            if local_date not in valid_dates:
                continue

            match = db.query(Match).filter_by(external_id=ext_id).first()
            if not match:
                dup = _match_already_exists(db, "tennis", l_code, local_date, h_name, a_name)
                match = dup if dup else Match(external_id=ext_id)
                if not dup:
                    db.add(match)

            match.sport = "tennis"
            match.country_code = c_code
            match.league_code = l_code
            match.league_name = league_str[:140]
            match.match_date = local_date
            match.kickoff_utc = kickoff_utc
            match.home_team = h_name[:120]
            match.away_team = a_name[:120]
            match.is_slam = is_slam
            match.surface = surface
            match.status = "FINAL" if is_final else "SCHEDULED"
            if is_final:
                match.home_score = int(hs)
                match.away_score = int(as_)
            match.updated_at = datetime.utcnow()
        db.commit()
        time.sleep(0.25)

    # B) Scoperta dinamica tornei Tennis attivi su The Odds API (0 CREDITI!)
    if ODDS_API_KEY:
        sports_list = _safe_get(
            "https://api.the-odds-api.com/v4/sports",
            params={"apiKey": ODDS_API_KEY},
            use_std=True,
        )
        if isinstance(sports_list, list):
            tennis_keys = [
                s for s in sports_list
                if s.get("active") and (s.get("key", "").startswith("tennis_") or "tennis" in (s.get("group") or "").lower())
            ]
            for tk in tennis_keys:
                s_key = tk["key"]
                s_title = tk.get("title") or tk.get("description") or "Tennis"
                c_code, l_code, is_slam, surface = _classify_tennis_tournament(f"{s_key} {s_title}")

                evs = _safe_get(
                    f"https://api.the-odds-api.com/v4/sports/{s_key}/events",
                    params={"apiKey": ODDS_API_KEY},
                    use_std=True,
                )
                if not isinstance(evs, list):
                    continue
                for ev in evs:
                    try:
                        kickoff_utc, local_date = _parse_datetime(ev.get("commence_time"))
                    except Exception:
                        continue
                    if local_date not in valid_dates:
                        continue
                    h_name = (ev.get("home_team") or "").strip()
                    a_name = (ev.get("away_team") or "").strip()
                    if not h_name or not a_name:
                        continue
                    ext_id = f"odds_ten_{ev.get('id')}"[:120]
                    if db.query(Match).filter_by(external_id=ext_id).first():
                        continue
                    if _match_already_exists(db, "tennis", l_code, local_date, h_name, a_name):
                        continue
                    db.add(Match(
                        external_id=ext_id,
                        sport="tennis",
                        country_code=c_code,
                        league_code=l_code,
                        league_name=s_title[:140],
                        match_date=local_date,
                        kickoff_utc=kickoff_utc,
                        home_team=h_name[:120],
                        away_team=a_name[:120],
                        is_slam=is_slam,
                        surface=surface,
                        status="SCHEDULED",
                        updated_at=datetime.utcnow(),
                    ))
                db.commit()


# =====================================================================
# MOTORE 3: FOOTBALL-DATA.CO.UK (CSV GRATUITI -> ARCHIVIO INTERNO)
# =====================================================================
def fetch_football_data_uk_history(db):
    existing_keys = {
        (h.sport, h.match_date, normalize_team_key(h.home_team), normalize_team_key(h.away_team))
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
            hs_raw = (row.get("FTHG") or "").strip()
            as_raw = (row.get("FTAG") or "").strip()
            d_iso = _parse_fduk_date(row.get("Date") or "")
            if not h_team or not a_team or not d_iso or not hs_raw.isdigit() or not as_raw.isdigit():
                continue

            hk, ak = normalize_team_key(h_team), normalize_team_key(a_team)
            sig = ("football", d_iso, hk, ak)
            if sig in existing_keys:
                continue
            existing_keys.add(sig)

            ext_id = f"fduk_{csv_code}_{d_iso}_{hk[:15]}_{ak[:15]}"[:120]
            if db.query(MatchHistory).filter_by(external_id=ext_id).first():
                continue
            db.add(MatchHistory(
                external_id=ext_id,
                sport="football",
                league_code=league_code,
                league_name=league_name,
                match_date=d_iso,
                home_team=h_team[:120],
                away_team=a_team[:120],
                home_score=int(hs_raw),
                away_score=int(as_raw),
                timeline_checked=True,
            ))
            added += 1
        db.commit()

    for league_code, (csv_code, league_name) in FD_UK_EXTRA.items():
        text = _safe_get_text(f"https://www.football-data.co.uk/new/{csv_code}.csv", use_std=True)
        if not text:
            continue
        reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
        for row in reader:
            season = (row.get("Season") or "").strip()
            if "2026" not in season:
                continue
            h_team = (row.get("Home") or "").strip()
            a_team = (row.get("Away") or "").strip()
            hs_raw = (row.get("HG") or "").strip()
            as_raw = (row.get("AG") or "").strip()
            d_iso = _parse_fduk_date(row.get("Date") or "")
            if not h_team or not a_team or not d_iso or not hs_raw.isdigit() or not as_raw.isdigit():
                continue

            hk, ak = normalize_team_key(h_team), normalize_team_key(a_team)
            sig = ("football", d_iso, hk, ak)
            if sig in existing_keys:
                continue
            existing_keys.add(sig)

            ext_id = f"fduk_{csv_code}_{d_iso}_{hk[:15]}_{ak[:15]}"[:120]
            if db.query(MatchHistory).filter_by(external_id=ext_id).first():
                continue
            db.add(MatchHistory(
                external_id=ext_id,
                sport="football",
                league_code=league_code,
                league_name=league_name,
                match_date=d_iso,
                home_team=h_team[:120],
                away_team=a_team[:120],
                home_score=int(hs_raw),
                away_score=int(as_raw),
                timeline_checked=True,
            ))
            added += 1
        db.commit()

    logger.info("Football-Data.co.uk: archiviate %d nuove partite reali 2026/27.", added)


# =====================================================================
# MOTORE 4: UNDERSTAT POST API + FOOTBALL-DATA.ORG
# =====================================================================
def fetch_understat_scorers_v2(db):
    """Usa il nuovo endpoint POST di Understat (/main/getPlayersStats/) per scaricare marcatori reali con club."""
    mapping = {
        "ita.1": "Serie_A",
        "eng.1": "EPL",
        "esp.1": "La_liga",
        "ger.1": "Bundesliga",
        "fra.1": "Ligue_1",
    }
    saved = 0
    for l_code, u_slug in mapping.items():
        try:
            r = HTTP.post(
                "https://understat.com/main/getPlayersStats/",
                data={"league": u_slug, "season": "2026"},
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"https://understat.com/league/{u_slug}/2026",
                },
                timeout=12,
            )
            if r.status_code != 200 or not r.text.strip().startswith("{"):
                continue
            payload = r.json()
            players = (payload.get("response") or {}).get("players") or payload.get("players") or []
            for p in players:
                goals = int(p.get("goals") or 0)
                xg = float(p.get("xG") or 0)
                if goals == 0 and xg < 0.8:
                    continue
                p_name = (p.get("player_name") or "").strip()[:120]
                t_name = (p.get("team_title") or "").split(",")[-1].strip()[:120]
                if not p_name or not t_name:
                    continue
                ex = db.query(ExternalScorer).filter_by(league_code=l_code, team_name=t_name, player_name=p_name).first()
                if not ex:
                    ex = ExternalScorer(league_code=l_code, team_name=t_name, player_name=p_name)
                    db.add(ex)
                ex.goals = goals
                ex.assists = int(p.get("assists") or 0)
                ex.played_matches = int(p.get("games") or 0)
                ex.updated_at = datetime.utcnow()
                saved += 1
            db.commit()
        except Exception:
            db.rollback()
    if saved:
        logger.info("Understat v2 POST: salvati %d marcatori reali.", saved)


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
                    p_name = (item.get("player", {}).get("name") or "").strip()[:120]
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
# MOTORE 5: THESPORTSDB (Chiave "123" + Tabellini Marcatori) & ODDS API
# =====================================================================
def _record_goal_details(db, team_name: str, details_str: str):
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


def fetch_tsdb_league(db, sport: str, league_code: str, country_code: str, league_name: str, tsdb_id: str, valid_dates: set[str]):
    next_data = _safe_get(
        f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventsnextleague.php",
        params={"id": tsdb_id},
        use_std=True,
    )
    if next_data and next_data.get("events"):
        for ev in next_data["events"]:
            _upsert_tsdb_event(db, sport, league_code, country_code, league_name, ev, valid_dates, is_past=False)
    time.sleep(0.28)

    past_data = _safe_get(
        f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventspastleague.php",
        params={"id": tsdb_id},
        use_std=True,
    )
    if past_data and past_data.get("events"):
        for ev in past_data["events"]:
            _upsert_tsdb_event(db, sport, league_code, country_code, league_name, ev, valid_dates, is_past=True)
    time.sleep(0.28)


def _upsert_tsdb_event(db, sport: str, league_code: str, country_code: str, league_name: str, ev: dict, valid_dates: set[str], is_past: bool):
    dt_str = ev.get("strTimestamp") or f"{ev.get('dateEvent', '')}T{ev.get('strTime') or '12:00:00'}Z"
    try:
        kickoff_utc, local_date = _parse_datetime(dt_str)
    except Exception:
        return
    h_team = (ev.get("strHomeTeam") or "").strip()
    a_team = (ev.get("strAwayTeam") or "").strip()
    if not h_team or not a_team:
        return

    ev_id = str(ev.get("idEvent") or "")
    ext_id = f"tsdb_{ev_id}"[:120]
    hs, as_ = ev.get("intHomeScore"), ev.get("intAwayScore")
    has_score = hs is not None and as_ is not None and str(hs).isdigit() and str(as_).isdigit()
    st_txt = (ev.get("strStatus") or "").upper()
    is_final = has_score and (is_past or st_txt in ("FT", "MATCH FINISHED", "FINAL", "AOT"))

    if is_final:
        is_new_archive = _archive_finished_match(db, ext_id, sport, league_code, league_name, local_date, h_team, a_team, int(hs), int(as_))
        if is_new_archive and sport == "football":
            _record_goal_details(db, h_team, ev.get("strHomeGoalDetails") or "")
            _record_goal_details(db, a_team, ev.get("strAwayGoalDetails") or "")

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
    if ev.get("idHomeTeam"):
        match.home_team_id = str(ev.get("idHomeTeam"))[:60]
    if ev.get("idAwayTeam"):
        match.away_team_id = str(ev.get("idAwayTeam"))[:60]
    match.status = "FINAL" if is_final else "SCHEDULED"
    if is_final:
        match.home_score = int(hs)
        match.away_score = int(as_)
    match.updated_at = datetime.utcnow()


def fetch_odds_api_events_complete(db, valid_dates: set[str]):
    if not ODDS_API_KEY:
        return
    for sport, s_cfg in LEAGUES_CONFIG.items():
        if sport == "tennis":
            continue  # Già gestito dinamicamente su TUTTI i tornei attivi da fetch_dynamic_tennis_7d!
        for c_code, c_cfg in s_cfg["countries"].items():
            for l_cfg in c_cfg["leagues"]:
                odds_key = l_cfg.get("odds_key")
                if not odds_key:
                    continue
                data = _safe_get(
                    f"https://api.the-odds-api.com/v4/sports/{odds_key}/events",
                    params={"apiKey": ODDS_API_KEY},
                    use_std=True,
                )
                if not data or not isinstance(data, list):
                    continue
                for ev in data:
                    try:
                        kickoff_utc, local_date = _parse_datetime(ev.get("commence_time"))
                    except Exception:
                        continue
                    if local_date not in valid_dates:
                        continue
                    h_team = (ev.get("home_team") or "").strip()
                    a_team = (ev.get("away_team") or "").strip()
                    if not h_team or not a_team:
                        continue
                    ext_id = f"odds_{ev.get('id')}"[:120]
                    if db.query(Match).filter_by(external_id=ext_id).first():
                        continue
                    if _match_already_exists(db, sport, l_cfg["code"], local_date, h_team, a_team):
                        continue
                    db.add(Match(
                        external_id=ext_id,
                        sport=sport,
                        country_code=c_code[:20],
                        league_code=l_cfg["code"][:50],
                        league_name=l_cfg["name"][:140],
                        match_date=local_date,
                        kickoff_utc=kickoff_utc,
                        home_team=h_team[:120],
                        away_team=a_team[:120],
                        status="SCHEDULED",
                        updated_at=datetime.utcnow(),
                    ))


# =====================================================================
# GIOCATORI CALCIO & BASKET (MULTI-FONTE GARANTITA: theScore + TheSportsDB 123 + DB)
# =====================================================================
def _find_thescore_team_roster(sport: str, league_code: str, team_name: str, team_id: str = "") -> list[dict]:
    """
    Cerca la squadra su api.thescore.com e restituisce i giocatori reali (con stats se presenti!).
    Funziona per Serie A, Premier, La Liga, Bundesliga, Ligue 1, Champions, NBA, ecc.
    """
    ts_slug = None
    ts_tid = None

    if team_id and team_id.startswith("ts:"):
        parts = team_id.split(":")
        if len(parts) == 3:
            ts_slug, ts_tid = parts[1], parts[2]

    if not ts_slug:
        l_entry = THESCORE_LEAGUES.get(sport, {}).get(league_code)
        if l_entry:
            ts_slug = l_entry[2]

    if not ts_slug:
        return []

    if not ts_tid:
        teams = _safe_get(f"https://api.thescore.com/{ts_slug}/teams", use_std=True)
        if isinstance(teams, list):
            for t in teams:
                full = t.get("full_name") or t.get("name") or ""
                short = t.get("medium_name") or t.get("short_name") or ""
                if teams_match(full, team_name) or (short and teams_match(short, team_name)):
                    ts_tid = str(t.get("id"))
                    break

    if not ts_tid:
        return []

    players_data = _safe_get(f"https://api.thescore.com/{ts_slug}/teams/{ts_tid}/players", use_std=True)
    if not isinstance(players_data, list):
        team_detail = _safe_get(f"https://api.thescore.com/{ts_slug}/teams/{ts_tid}", use_std=True)
        players_data = (team_detail or {}).get("players") or []

    out = []
    for p in players_data:
        name = (p.get("full_name") or p.get("player_name") or p.get("name") or "").strip()
        pos = (p.get("position") or p.get("position_abbreviation") or "").strip()
        if not name:
            continue
        if sport == "football" and pos.upper() in ("G", "GK", "GOALKEEPER"):
            continue
        stats = p.get("season_stats") or p.get("stats") or {}
        out.append({
            "name": name,
            "pos": pos or ("ATT" if sport == "football" else "G/F"),
            "goals": int(stats.get("goals") or 0) if isinstance(stats, dict) else 0,
            "ppg": float(stats.get("points_per_game") or stats.get("ppg") or 0) if isinstance(stats, dict) else 0.0,
            "rpg": float(stats.get("rebounds_per_game") or stats.get("rpg") or 0) if isinstance(stats, dict) else 0.0,
            "bpg": float(stats.get("blocks_per_game") or stats.get("bpg") or 0) if isinstance(stats, dict) else 0.0,
        })
    return out


def _fetch_tsdb_squad(db, sport: str, league_code: str, team_name: str, team_id: str = "") -> list[dict]:
    """
    Scarica la rosa completa usando TheSportsDB chiave "123":
    1) Usa team_id numerico se già noto, oppure cerca prima l'ID squadra via searchteams.php
    2) Chiama lookup_all_players.php?id={idTeam} (restituisce tutta la rosa reale per Calcio e Basket!)
    3) Integra con theScore se disponibile.
    """
    cache_key = f"v2_{normalize_team_key(team_name)}"[:120]
    cached = db.query(PlayerCache).filter_by(sport=sport, league_code=league_code, team_id=cache_key).first()
    if cached and (datetime.utcnow() - cached.updated_at) < timedelta(hours=24):
        data_cached = json.loads(cached.players_json or "[]")
        if data_cached:
            return data_cached

    out = []

    # Strada A: theScore Public API (velocissima e con ruoli/stats precisi)
    ts_roster = _find_thescore_team_roster(sport, league_code, team_name, team_id)
    if ts_roster:
        out.extend(ts_roster)

    # Strada B: TheSportsDB v1 chiave "123" (searchteams.php -> lookup_all_players.php)
    if len(out) < 4:
        resolved_tid = team_id if (team_id and team_id.isdigit()) else None
        if not resolved_tid:
            clean_name = normalize_team_key(team_name)
            first_word = clean_name.split()[0] if clean_name else ""
            candidates_q = [team_name, clean_name]
            if len(first_word) >= 4 and first_word not in candidates_q:
                candidates_q.append(first_word)

            expected_tsdb_sport = "Soccer" if sport == "football" else "Basketball"
            for q in candidates_q:
                if not q or len(q) < 3:
                    continue
                d = _safe_get(
                    f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/searchteams.php",
                    params={"t": q},
                    use_std=True,
                )
                teams_found = (d or {}).get("teams") or []
                for tf in teams_found:
                    if (tf.get("strSport") or "").lower() == expected_tsdb_sport.lower():
                        if teams_match(tf.get("strTeam") or "", team_name) or teams_match(tf.get("strTeamShort") or "", team_name):
                            resolved_tid = tf.get("idTeam")
                            break
                if not resolved_tid and teams_found:
                    for tf in teams_found:
                        if (tf.get("strSport") or "").lower() == expected_tsdb_sport.lower():
                            resolved_tid = tf.get("idTeam")
                            break
                if resolved_tid:
                    break

        if resolved_tid:
            dp = _safe_get(
                f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/lookup_all_players.php",
                params={"id": resolved_tid},
                use_std=True,
            )
            for p in (dp or {}).get("player") or []:
                name = (p.get("strPlayer") or "").strip()
                pos = (p.get("strPosition") or "").strip()
                if not name or "goalkeeper" in pos.lower() or "manager" in pos.lower() or "coach" in pos.lower():
                    continue
                if not any(x["name"].lower() == name.lower() for x in out):
                    out.append({"name": name, "pos": pos or "Player", "goals": 0, "ppg": 0.0, "rpg": 0.0, "bpg": 0.0})

    if out:
        if not cached:
            cached = PlayerCache(sport=sport, league_code=league_code, team_id=cache_key)
            db.add(cached)
        cached.players_json = json.dumps(out[:30], ensure_ascii=False)
        cached.updated_at = datetime.utcnow()
        db.commit()

    return out[:30]


def get_football_team_scorers(db, league_code: str, team_name: str, team_id: str = "") -> list[dict]:
    merged = {}

    # 1. Marcatori ESTERNI reali (theScore / Understat v2 / Football-Data.org — ignora record senza club valido)
    for r in db.query(ExternalScorer).all():
        if r.team_name != "Bundesliga" and teams_match(r.team_name, team_name):
            k = r.player_name.lower()
            if k not in merged or r.goals > merged[k]["ext_goals"]:
                merged[k] = {
                    "name": r.player_name,
                    "pos": "Forward",
                    "ext_goals": r.goals,
                    "int_goals": 0,
                    "apps": r.played_matches,
                    "source": "Esterno",
                }

    # 2. Marcatori INTERNI registrati dal bot
    t_key = normalize_team_key(team_name)
    for r in db.query(InternalPlayerStat).filter_by(sport="football").all():
        if teams_match(r.team_name, team_name) or r.team_key == t_key:
            k = r.player_name.lower()
            if k in merged:
                merged[k]["int_goals"] = r.goals
            else:
                merged[k] = {
                    "name": r.player_name,
                    "pos": "Forward",
                    "ext_goals": 0,
                    "int_goals": r.goals,
                    "apps": r.matches_recorded,
                    "source": "Archivio Bot",
                }

    # 3. Rosa reale (theScore + TheSportsDB chiave "123")
    squad = _fetch_tsdb_squad(db, "football", league_code, team_name, team_id)
    for p in squad:
        k = p["name"].lower()
        pos_l = (p.get("pos") or "").lower()
        p_goals = int(p.get("goals") or 0)
        if k in merged:
            if p.get("pos"):
                merged[k]["pos"] = p["pos"]
            if p_goals > merged[k]["ext_goals"]:
                merged[k]["ext_goals"] = p_goals
        else:
            # Accetta attaccanti, ali, trequartisti e centrocampisti (esclude solo difensori puri se ci sono già attaccanti)
            is_def = any(w in pos_l for w in ("back", "defender", "defence")) or pos_l in ("d", "df", "cb", "lb", "rb")
            if not is_def or len(squad) <= 6:
                merged[k] = {
                    "name": p["name"],
                    "pos": p.get("pos") or "ATT",
                    "ext_goals": p_goals,
                    "int_goals": 0,
                    "apps": 0,
                    "source": "Rosa Reale",
                }

    def _rank_key(item):
        pos_l = (item["pos"] or "").lower()
        if any(w in pos_l for w in ("forward", "striker", "centre-forward")) or pos_l in ("f", "fw", "st", "cf"):
            pos_score = 4
        elif any(w in pos_l for w in ("wing", "attack", "second")) or pos_l in ("lw", "rw", "am", "cam"):
            pos_score = 3
        elif "mid" in pos_l or pos_l in ("m", "mf", "cm"):
            pos_score = 2
        else:
            pos_score = 1
        return (item["ext_goals"] * 2 + item["int_goals"] * 3, pos_score)

    return sorted(merged.values(), key=_rank_key, reverse=True)[:6]


def get_basketball_team_players(db, league_code: str, team_name: str, team_id: str = "") -> list[dict]:
    squad = _fetch_tsdb_squad(db, "basketball", league_code, team_name, team_id)
    if not squad:
        return []

    out = []
    for p in squad:
        pos_l = (p.get("pos") or "").lower()
        if pos_l in ("c", "center") or "center" in pos_l:
            role = "C"
        elif pos_l in ("pf", "power forward") or "power" in pos_l:
            role = "PF"
        elif pos_l in ("sf", "small forward") or "forward" in pos_l or pos_l == "f":
            role = "SF"
        elif pos_l in ("pg", "point guard") or "point" in pos_l:
            role = "PG"
        elif pos_l in ("sg", "shooting guard") or "guard" in pos_l or pos_l == "g":
            role = "SG"
        else:
            role = "G/F"
        out.append({
            "name": p["name"],
            "pos": role,
            "ppg": float(p.get("ppg") or 0.0),
            "rpg": float(p.get("rpg") or 0.0),
            "bpg": float(p.get("bpg") or 0.0),
        })

    # Se theScore ha fornito le medie PPG reali, ordina per punti reali!
    out.sort(key=lambda x: (x["ppg"], 1 if x["pos"] in ("PG", "SG", "SF", "PF", "C") else 0), reverse=True)
    return out[:6]


# =====================================================================
# ARCHIVIO INTERNO, QUOTE REALI & ROI GRADING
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
        external_id=external_id,
        sport=sport,
        league_code=league_code[:50],
        league_name=league_name[:140],
        match_date=match_date,
        home_team=home[:120],
        away_team=away[:120],
        home_score=hs,
        away_score=as_,
        timeline_checked=True,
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

            key = (h.sport, t_key)
            if key not in agg:
                agg[key] = {
                    "team_name": t_name, "league_name": h.league_name,
                    "gp": 0, "w": 0, "d": 0, "l": 0,
                    "gf": 0, "ga": 0, "h_gp": 0, "h_gf": 0, "a_gp": 0, "a_gf": 0,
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
        rec.wins = st["w"]
        rec.draws = st["d"]
        rec.losses = st["l"]
        rec.home_games = st["h_gp"]
        rec.away_games = st["a_gp"]
        rec.gf_avg = round(st["gf"] / gp, 2)
        rec.ga_avg = round(st["ga"] / gp, 2)
        rec.home_gf_avg = round(st["h_gf"] / st["h_gp"], 2) if st["h_gp"] > 0 else rec.gf_avg
        rec.away_gf_avg = round(st["a_gf"] / st["a_gp"], 2) if st["a_gp"] > 0 else rec.gf_avg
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
                markets = "h2h,totals"
                data = _safe_get(
                    f"https://api.the-odds-api.com/v4/sports/{odds_key}/odds",
                    params={"apiKey": ODDS_API_KEY, "regions": "eu", "markets": markets, "oddsFormat": "decimal"},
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
        total, code, won = hs + as_, pred.selection_code, None
        if code == "HOME_WIN":
            won = hs > as_
        elif code == "AWAY_WIN":
            won = as_ > hs
        elif code == "DC_1X":
            won = hs >= as_
        elif code == "DC_X2":
            won = as_ >= hs
        elif code == "OVER_1_5":
            won = total >= 2
        elif code == "OVER_2_5":
            won = total >= 3
        elif code == "UNDER_2_5":
            won = total <= 2
        elif code == "BTTS_YES":
            won = hs > 0 and as_ > 0
        elif code == "COMBO_1_O25":
            won = hs > as_ and total >= 3
        elif code == "COMBO_2_O25":
            won = as_ > hs and total >= 3
        elif code.startswith("BASK_OVER_"):
            won = total > float(code.split("_")[-1])
        elif code == "TENNIS_2_0_HOME":
            won = hs == 2 and as_ == 0
        elif code == "TENNIS_2_0_AWAY":
            won = as_ == 2 and hs == 0

        if won is True:
            pred.outcome, pred.profit = "WON", round(pred.odds - 1.0, 2)
        elif won is False:
            pred.outcome, pred.profit = "LOST", -1.0
        else:
            pred.outcome, pred.profit = "VOID", 0.0


def run_diagnostics() -> str:
    today = datetime.now(TZ).date()
    db = SessionLocal()
    try:
        fb_cnt = db.query(Match).filter_by(sport="football").count()
        bk_cnt = db.query(Match).filter_by(sport="basketball").count()
        tn_cnt = db.query(Match).filter_by(sport="tennis").count()
        h_cnt = db.query(MatchHistory).count()
        it_cnt = db.query(InternalTeamStat).count()
        ip_cnt = db.query(InternalPlayerStat).count()
        es_cnt = db.query(ExternalScorer).filter(ExternalScorer.team_name != "Bundesliga").count()

        # Test live marcatori Atalanta & roster NBA Celtics
        ata_test = get_football_team_scorers(db, "ita.1", "Atalanta BC")
        nba_test = get_basketball_team_players(db, "nba", "Boston Celtics")
    finally:
        db.close()

    sync_lbl = "⏳ IN CORSO" if SYNC_STATUS["running"] else f"✅ Pronto (ultimo: {SYNC_STATUS['last_finished'] or 'mai'})"
    return (
        f"🛠 <b>DIAGNOSTICA LIVE BOT</b>\n"
        f"• Stato Sync: <b>{sync_lbl}</b> | Data: <code>{today}</code>\n"
        f"• Calendario 7gg: ⚽ <code>{fb_cnt}</code> | 🏀 <code>{bk_cnt}</code> | 🎾 <code>{tn_cnt}</code>\n"
        f"• Test Marcatori Atalanta: <code>{len(ata_test)}</code> trovati ({', '.join(x['name'] for x in ata_test[:2]) or 'nessuno'})\n"
        f"• Test Giocatori NBA Celtics: <code>{len(nba_test)}</code> trovati ({', '.join(x['name'] for x in nba_test[:2]) or 'nessuno'})\n"
        f"• Chiavi: OddsAPI <code>{'SI' if ODDS_API_KEY else 'NO'}</code> | FootballData <code>{'SI' if FOOTBALL_DATA_KEY else 'NO'}</code>\n\n"
        f"🧠 <b>Archivio:</b> <code>{h_cnt}</code> gare | <code>{it_cnt}</code> squadre | <code>{es_cnt}</code> marc. esterni | <code>{ip_cnt}</code> marc. interni"
    )


def sync_all_data() -> dict:
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"already_running": True}

    SYNC_STATUS["running"] = True
    SYNC_STATUS["started_at"] = datetime.now(TZ).strftime("%H:%M:%S")
    logger.info("Avvio sincronizzazione completa (theScore + Tennis 7gg + CSV 26/27 + TSDB 123)...")
    db = SessionLocal()
    try:
        today_local = datetime.now(TZ).date()
        dates_iso = [(today_local + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(-1, ROLLING_DAYS)]
        valid_dates = set(dates_iso)

        cutoff_str = (today_local - timedelta(days=3)).strftime("%Y-%m-%d")
        db.query(Match).filter(Match.match_date < cutoff_str).delete()
        db.query(PlayerCache).filter(PlayerCache.players_json == "[]").delete()
        db.query(ExternalScorer).filter(ExternalScorer.team_name == "Bundesliga").delete()
        db.commit()

        # 1. Football-Data.co.uk CSV (migliaia di partite reali 2026/27 nell'Archivio Interno)
        try:
            fetch_football_data_uk_history(db)
        except Exception as e:
            db.rollback()
            logger.warning("Errore Football-Data.co.uk: %s", e)

        # 2. theScore Public API (Calendario Calcio/NBA/Tennis + Capocannonieri con Club)
        try:
            fetch_thescore_all(db, dates_iso)
        except Exception as e:
            db.rollback()
            logger.warning("Errore theScore: %s", e)

        # 3. Tennis Dinamico 7 giorni (TheSportsDB eventsday Tennis + The Odds API active tennis_*)
        try:
            fetch_dynamic_tennis_7d(db, dates_iso)
        except Exception as e:
            db.rollback()
            logger.warning("Errore Tennis Dinamico: %s", e)

        # 4. Understat POST v2 + Football-Data.org (marcatori extra)
        try:
            fetch_understat_scorers_v2(db)
            fetch_football_data_org(db, dates_iso)
        except Exception as e:
            db.rollback()
            logger.warning("Errore marcatori extra: %s", e)

        # 5. TheSportsDB chiave "123" (Serie B, leghe minori, LBA Basket, Eurolega, tabellini gol)
        for sport, leagues_map in TSDB_LEAGUES.items():
            for l_code, (c_code, l_name, tsdb_id) in leagues_map.items():
                try:
                    fetch_tsdb_league(db, sport, l_code, c_code, l_name, tsdb_id, valid_dates)
                    db.commit()
                except Exception as e:
                    db.rollback()
                    logger.warning("Errore TSDB %s: %s", l_code, e)

        # 6. The Odds API /events (0 crediti) per completare i 7 giorni di tutte le leghe
        try:
            fetch_odds_api_events_complete(db, valid_dates)
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("Errore Odds Events: %s", e)

        # 7. Ricostruzione Statistiche Interne
        try:
            rebuild_internal_team_stats(db)
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("Errore ricostruzione stats interne: %s", e)

        # 8. Post-sync
        try:
            detect_basketball_b2b(db)
            fetch_real_odds(db)
            grade_past_predictions(db)
            db.commit()
        except Exception as post_err:
            db.rollback()
            logger.warning("Errore post-sync: %s", post_err)

        counts = {
            "football": db.query(Match).filter_by(sport="football").count(),
            "basketball": db.query(Match).filter_by(sport="basketball").count(),
            "tennis": db.query(Match).filter_by(sport="tennis").count(),
            "history": db.query(MatchHistory).count(),
            "int_teams": db.query(InternalTeamStat).count(),
            "ext_scorers": db.query(ExternalScorer).count(),
            "int_players": db.query(InternalPlayerStat).count(),
        }
        SYNC_STATUS["last_counts"] = counts
        SYNC_STATUS["last_finished"] = datetime.now(TZ).strftime("%H:%M:%S")
        logger.info("Sincronizzazione completata! %s", counts)
        return counts
    finally:
        SYNC_STATUS["running"] = False
        _SYNC_LOCK.release()
        db.close()
