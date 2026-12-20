import json
import logging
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

from config import LEAGUES_CONFIG, ROLLING_DAYS, TZ, ODDS_API_KEY
from database import SessionLocal, Match, TeamStat, PlayerCache, Prediction

logger = logging.getLogger(__name__)
SLAM_KEYWORDS = ("australian open", "french open", "roland garros", "wimbledon", "us open")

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
    "tennis": {
        "atp": ("atp", "ATP Tour", "4464"),
        "wta": ("wta", "WTA Tour", "4517"),
    },
}


def _safe_get(url: str, params=None, headers=None, timeout=12, log_err=False, use_std=False):
    client = std_requests if use_std else HTTP
    try:
        r = client.get(url, params=params, headers=headers, timeout=timeout)
        if r.status_code == 200:
            return r.json()
        if log_err:
            logger.warning("HTTP %s su %s (params=%s)", r.status_code, url, params)
    except Exception as e:
        if log_err:
            logger.warning("Eccezione fetch su %s: %s", url, e)
    return None


def _parse_datetime(iso_str: str):
    if not iso_str:
        now_utc = datetime.now(timezone.utc)
        return now_utc.replace(tzinfo=None), now_utc.astimezone(TZ).strftime("%Y-%m-%d")
    clean = iso_str.strip().replace("Z", "+00:00")
    if " " in clean and "T" not in clean:
        clean = clean.replace(" ", "T")
    if "+" not in clean and len(clean) == 19:
        clean += "+00:00"
    dt_utc = datetime.fromisoformat(clean)
    dt_local = dt_utc.astimezone(TZ)
    return dt_utc.replace(tzinfo=None), dt_local.strftime("%Y-%m-%d")


def _extract_leaders(comp: dict) -> dict:
    leaders_out = {}
    for competitor in comp.get("competitors", []):
        side = competitor.get("homeAway", "home")
        team_leaders = []
        for l_cat in competitor.get("leaders", [])[:4]:
            cat_name = l_cat.get("shortDisplayName") or l_cat.get("name", "")
            items = l_cat.get("leaders", [])
            if items:
                top = items[0]
                athlete = top.get("athlete", {}).get("shortName") or top.get("athlete", {}).get("displayName", "")
                val = top.get("displayValue", "")
                if athlete:
                    team_leaders.append(f"{cat_name}: {athlete} ({val})")
        leaders_out[side] = team_leaders
    return leaders_out


def _match_already_exists(db, sport: str, league_code: str, match_date: str, home: str, away: str) -> bool:
    """Evita duplicati quando un match arriva sia da TheSportsDB che da The Odds API."""
    existing = db.query(Match).filter_by(sport=sport, league_code=league_code, match_date=match_date).all()
    h_low, a_low = home.lower(), away.lower()
    for m in existing:
        mh, ma = m.home_team.lower(), m.away_team.lower()
        if (h_low[:4] in mh or mh[:4] in h_low) and (a_low[:4] in ma or ma[:4] in a_low):
            return True
    return False


# --- MOTORE 1: ESPN ---
def fetch_espn_standings(db, sport: str, league_code: str):
    espn_sport = "soccer" if sport == "football" else sport
    url = f"https://site.api.espn.com/apis/v2/sports/{espn_sport}/{league_code}/standings"
    data = _safe_get(url)
    if not data:
        return
    children = data.get("children", [])
    groups = children if children else [data]
    seen_teams = set()
    for grp in groups:
        for idx, entry in enumerate(grp.get("standings", {}).get("entries", []), start=1):
            team_name = (entry.get("team", {}).get("displayName") or "").strip()[:120]
            if not team_name or team_name in seen_teams:
                continue
            seen_teams.add(team_name)
            stats_map = {s.get("name"): s.get("value", 0) for s in entry.get("stats", [])}
            gp = int(stats_map.get("gamesPlayed", 0) or 0)
            wins = int(stats_map.get("wins", 0) or 0)
            draws = int(stats_map.get("ties", 0) or 0)
            losses = int(stats_map.get("losses", 0) or 0)
            rank = int(stats_map.get("rank", idx) or idx)
            if sport == "football":
                pf = float(stats_map.get("pointsFor", 0) or 0)
                pa = float(stats_map.get("pointsAgainst", 0) or 0)
                pf_avg = round(pf / gp, 2) if gp > 0 else 1.35
                pa_avg = round(pa / gp, 2) if gp > 0 else 1.25
            else:
                pf_avg = float(stats_map.get("avgPointsFor", 0) or 0)
                pa_avg = float(stats_map.get("avgPointsAgainst", 0) or 0)
                if pf_avg == 0 and gp > 0:
                    pf_avg = round(float(stats_map.get("pointsFor", 0) or 0) / gp, 1)
                    pa_avg = round(float(stats_map.get("pointsAgainst", 0) or 0) / gp, 1)

            existing = db.query(TeamStat).filter_by(sport=sport, league_code=league_code, team_name=team_name).first()
            if not existing:
                existing = TeamStat(sport=sport, league_code=league_code, team_name=team_name)
                db.add(existing)
            existing.games_played = gp
            existing.wins = wins
            existing.draws = draws
            existing.losses = losses
            existing.points_for_avg = pf_avg
            existing.points_against_avg = pa_avg
            existing.rank = rank
            existing.updated_at = datetime.utcnow()


def fetch_espn_matches(db, sport: str, country_code: str, league_cfg: dict, dates: list[str]):
    league_code = league_cfg["code"]
    league_name = league_cfg["name"]
    espn_sport = "soccer" if sport == "football" else sport
    if sport == "football":
        data = _safe_get(
            f"https://site.api.espn.com/apis/site/v2/sports/{espn_sport}/{league_code}/scoreboard",
            params={"dates": f"{dates[0]}-{dates[-1]}", "limit": 250},
        )
        if data:
            for event in data.get("events", []):
                _upsert_team_event(db, sport, country_code, league_code, league_name, event)
        return
    for d_str in dates:
        data = _safe_get(
            f"https://site.api.espn.com/apis/site/v2/sports/{espn_sport}/{league_code}/scoreboard",
            params={"dates": d_str},
        )
        if not data:
            continue
        for event in data.get("events", []):
            if sport == "tennis":
                _upsert_tennis_event(db, country_code, league_code, league_name, event)
            else:
                _upsert_team_event(db, sport, country_code, league_code, league_name, event)


def _upsert_team_event(db, sport: str, country_code: str, league_code: str, league_name: str, event: dict):
    comps = event.get("competitions", [])
    if not comps:
        return
    comp = comps[0]
    competitors = comp.get("competitors", [])
    if len(competitors) < 2:
        return
    home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
    away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
    ev_id = str(event.get("id", ""))[:60]
    ext_id = f"{sport}_{league_code}_{ev_id}"[:120]
    kickoff_utc, local_date = _parse_datetime(comp.get("date") or event.get("date"))
    status_type = comp.get("status", {}).get("type", {})
    status = "FINAL" if status_type.get("completed") else ("LIVE" if status_type.get("state") == "in" else "SCHEDULED")

    def _to_int(val):
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    match = db.query(Match).filter_by(external_id=ext_id).first()
    if not match:
        match = Match(external_id=ext_id)
        db.add(match)
    match.espn_event_id = ev_id
    match.sport = sport
    match.country_code = country_code[:20]
    match.league_code = league_code[:50]
    match.league_name = league_name[:140]
    match.match_date = local_date
    match.kickoff_utc = kickoff_utc
    match.home_team = (home.get("team", {}).get("displayName") or "TBD")[:120]
    match.away_team = (away.get("team", {}).get("displayName") or "TBD")[:120]
    match.home_team_id = str(home.get("team", {}).get("id") or "")[:60]
    match.away_team_id = str(away.get("team", {}).get("id") or "")[:60]
    match.home_record = (home.get("records", [{}])[0].get("summary") or "")[:40] if home.get("records") else ""
    match.away_record = (away.get("records", [{}])[0].get("summary") or "")[:40] if away.get("records") else ""
    match.home_form = (home.get("form") or "")[:20]
    match.away_form = (away.get("form") or "")[:20]
    match.leaders_json = json.dumps(_extract_leaders(comp), ensure_ascii=False)
    match.status = status
    if status in ("LIVE", "FINAL"):
        match.home_score = _to_int(home.get("score"))
        match.away_score = _to_int(away.get("score"))
    match.updated_at = datetime.utcnow()


def _upsert_tennis_event(db, country_code: str, league_code: str, league_name: str, event: dict):
    tournament_name = event.get("name") or league_name
    t_low = tournament_name.lower()
    is_slam = any(k in t_low for k in SLAM_KEYWORDS)
    if any(k in t_low for k in ("roland", "french", "clay", "monte", "rome", "roma", "madrid", "barcelona")):
        surface = "Clay"
    elif any(k in t_low for k in ("wimbledon", "grass", "halle", "queen", "mallorca")):
        surface = "Grass"
    else:
        surface = "Hard"

    all_comps = []
    if event.get("groupings"):
        for g in event["groupings"]:
            slug = g.get("grouping", {}).get("slug", "")
            if "singles" in slug or not slug:
                all_comps.extend(g.get("competitions", []))
    else:
        all_comps = event.get("competitions", [])

    for comp in all_comps:
        competitors = comp.get("competitors", [])
        if len(competitors) < 2:
            continue
        p1, p2 = competitors[0], competitors[1]
        p1_name = p1.get("athlete", {}).get("displayName") or p1.get("team", {}).get("displayName")
        p2_name = p2.get("athlete", {}).get("displayName") or p2.get("team", {}).get("displayName")
        if not p1_name or not p2_name or "TBD" in (p1_name, p2_name):
            continue
        ext_id = f"tennis_{league_code}_{comp.get('id')}"[:120]
        kickoff_utc, local_date = _parse_datetime(comp.get("date") or event.get("date"))
        status_type = comp.get("status", {}).get("type", {})
        status = "FINAL" if status_type.get("completed") else ("LIVE" if status_type.get("state") == "in" else "SCHEDULED")
        match = db.query(Match).filter_by(external_id=ext_id).first()
        if not match:
            match = Match(external_id=ext_id)
            db.add(match)
        match.sport = "tennis"
        match.country_code = country_code[:20]
        match.league_code = league_code[:50]
        match.league_name = f"{league_code.upper()} - {tournament_name[:38]}"[:140]
        match.match_date = local_date
        match.kickoff_utc = kickoff_utc
        match.home_team = p1_name[:120]
        match.away_team = p2_name[:120]
        match.home_rank = p1.get("curatedRank", {}).get("current") or 99
        match.away_rank = p2.get("curatedRank", {}).get("current") or 99
        match.surface = surface
        match.is_slam = is_slam
        match.status = status
        if status in ("LIVE", "FINAL"):
            match.home_score = sum(1 for ls in p1.get("linescores", []) if ls.get("winner"))
            match.away_score = sum(1 for ls in p2.get("linescores", []) if ls.get("winner"))
        match.updated_at = datetime.utcnow()


# --- MOTORE 2: NBA OFFICIAL CDN (con curl_cffi) ---
def fetch_nba_official_cdn(db, valid_dates: set[str]):
    url = "https://cdn.nba.com/static/json/staticData/scheduleLeagueV2.json"
    data = _safe_get(url, timeout=15, log_err=True, use_std=False)
    if not data:
        return
    for gd in data.get("leagueSchedule", {}).get("gameDates", []):
        for g in gd.get("games", []):
            iso_utc = g.get("gameDateTimeUTC")
            if not iso_utc:
                continue
            try:
                kickoff_utc, local_date = _parse_datetime(iso_utc)
            except Exception:
                continue
            if local_date not in valid_dates:
                continue
            h, a = g.get("homeTeam", {}), g.get("awayTeam", {})
            h_name = f"{h.get('teamCity', '')} {h.get('teamName', '')}".strip()
            a_name = f"{a.get('teamCity', '')} {a.get('teamName', '')}".strip()
            if not h_name or not a_name:
                continue
            ext_id = f"nba_cdn_{g.get('gameId')}"[:120]
            st_code = g.get("gameStatus", 1)
            status = "FINAL" if st_code == 3 else ("LIVE" if st_code == 2 else "SCHEDULED")
            match = db.query(Match).filter_by(external_id=ext_id).first()
            if not match:
                match = Match(external_id=ext_id)
                db.add(match)
            match.sport = "basketball"
            match.country_code = "us"
            match.league_code = "nba"
            match.league_name = "NBA"
            match.match_date = local_date
            match.kickoff_utc = kickoff_utc
            match.home_team = h_name[:120]
            match.away_team = a_name[:120]
            match.home_record = f"{h.get('wins', 0)}-{h.get('losses', 0)}"
            match.away_record = f"{a.get('wins', 0)}-{a.get('losses', 0)}"
            match.status = status
            if status in ("LIVE", "FINAL"):
                match.home_score = h.get("score")
                match.away_score = a.get("score")
            match.updated_at = datetime.utcnow()


# --- MOTORE 3: THESPORTSDB (Partite + Classifiche reali per Poisson) ---
def fetch_tsdb_standings(db, sport: str, league_code: str, tsdb_id: str):
    if sport != "football":
        return
    data = _safe_get(
        "https://www.thesportsdb.com/api/v1/json/3/lookuptable.php",
        params={"l": tsdb_id, "s": "2026-2027"},
        use_std=True,
    )
    if not data or not data.get("table"):
        return
    for row in data["table"]:
        team_name = (row.get("strTeam") or "").strip()[:120]
        if not team_name:
            continue
        gp = int(row.get("intPlayed") or 0)
        gf = float(row.get("intGoalsFor") or 0)
        ga = float(row.get("intGoalsAgainst") or 0)
        pf_avg = round(gf / gp, 2) if gp > 0 else 1.35
        pa_avg = round(ga / gp, 2) if gp > 0 else 1.25

        existing = db.query(TeamStat).filter_by(sport=sport, league_code=league_code, team_name=team_name).first()
        if not existing:
            existing = TeamStat(sport=sport, league_code=league_code, team_name=team_name)
            db.add(existing)
        existing.games_played = gp
        existing.wins = int(row.get("intWin") or 0)
        existing.draws = int(row.get("intDraw") or 0)
        existing.losses = int(row.get("intLoss") or 0)
        existing.points_for_avg = pf_avg
        existing.points_against_avg = pa_avg
        existing.rank = int(row.get("intRank") or 0) or None
        existing.updated_at = datetime.utcnow()


def fetch_tsdb_league(db, sport: str, league_code: str, country_code: str, league_name: str, tsdb_id: str, valid_dates: set[str]):
    for ep in ("eventsnextleague.php", "eventspastleague.php"):
        data = _safe_get(
            f"https://www.thesportsdb.com/api/v1/json/3/{ep}",
            params={"id": tsdb_id},
            use_std=True,
        )
        if not data or not data.get("events"):
            continue
        for ev in data["events"]:
            dt_str = ev.get("strTimestamp") or f"{ev.get('dateEvent', '')}T{ev.get('strTime') or '12:00:00'}Z"
            try:
                kickoff_utc, local_date = _parse_datetime(dt_str)
            except Exception:
                continue
            if local_date not in valid_dates:
                continue
            h_team = (ev.get("strHomeTeam") or "").strip()
            a_team = (ev.get("strAwayTeam") or "").strip()
            if not h_team or not a_team:
                continue

            ext_id = f"tsdb_{ev.get('idEvent')}"[:120]
            hs, as_ = ev.get("intHomeScore"), ev.get("intAwayScore")
            st_txt = (ev.get("strStatus") or "").upper()
            if hs is not None and as_ is not None and (ep == "eventspastleague.php" or st_txt in ("FT", "MATCH FINISHED", "FINAL", "AOT")):
                status = "FINAL"
            else:
                status = "SCHEDULED"

            match = db.query(Match).filter_by(external_id=ext_id).first()
            if not match:
                match = Match(external_id=ext_id)
                db.add(match)
            match.sport = sport
            match.country_code = country_code[:20]
            match.league_code = league_code[:50]
            match.league_name = league_name[:140]
            match.match_date = local_date
            match.kickoff_utc = kickoff_utc
            match.home_team = h_team[:120]
            match.away_team = a_team[:120]
            match.status = status
            if status == "FINAL" and hs is not None and as_ is not None:
                try:
                    match.home_score = int(hs)
                    match.away_score = int(as_)
                except ValueError:
                    pass
            match.updated_at = datetime.utcnow()


# --- MOTORE 4: THE ODDS API /events (0 CREDITI — completa TUTTI i 7 giorni) ---
def fetch_odds_api_events_complete(db, valid_dates: set[str]):
    if not ODDS_API_KEY:
        return
    for sport, s_cfg in LEAGUES_CONFIG.items():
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


def get_football_team_scorers(db, league_code: str, team_id: str) -> list[dict]:
    if not team_id:
        return []
    cached = db.query(PlayerCache).filter_by(sport="football", league_code=league_code, team_id=team_id).first()
    if cached and (datetime.utcnow() - cached.updated_at) < timedelta(hours=24):
        return json.loads(cached.players_json or "[]")
    players = []
    for url in (
        f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league_code}/teams/{team_id}/roster",
        f"https://site.api.espn.com/apis/site/v2/sports/soccer/all/teams/{team_id}/roster",
    ):
        data = _safe_get(url)
        if not data or not data.get("athletes"):
            continue
        for ath in data.get("athletes", []):
            name = ath.get("displayName") or ath.get("fullName")
            pos = ath.get("position", {}).get("abbreviation", "")
            if not name or pos == "G":
                continue
            stats_list = []
            for cat in ath.get("statistics", {}).get("splits", {}).get("categories", []):
                stats_list.extend(cat.get("stats", []))
            s_map = {s.get("name"): float(s.get("value") or 0) for s in stats_list}
            players.append({
                "name": name,
                "pos": pos or "ATT",
                "apps": int(s_map.get("appearances", 0) or s_map.get("gamesPlayed", 0) or 0),
                "goals": int(s_map.get("totalGoals", 0) or s_map.get("goals", 0) or 0),
                "assists": int(s_map.get("goalAssists", 0) or s_map.get("assists", 0) or 0),
                "shots": int(s_map.get("shotsOnTarget", 0) or s_map.get("totalShots", 0) or 0),
            })
        if players:
            break
    pos_weight = {"F": 3, "FW": 3, "ST": 3, "CF": 3, "M": 2, "MF": 2, "D": 1, "DF": 1}
    players.sort(key=lambda p: (p["goals"], p["shots"], pos_weight.get(p["pos"], 1)), reverse=True)
    top_players = players[:8]
    if not cached:
        cached = PlayerCache(sport="football", league_code=league_code, team_id=team_id)
        db.add(cached)
    cached.players_json = json.dumps(top_players, ensure_ascii=False)
    cached.updated_at = datetime.utcnow()
    db.commit()
    return top_players


def get_basketball_team_players(db, league_code: str, team_id: str) -> list[dict]:
    if not team_id or league_code != "nba":
        return []
    cached = db.query(PlayerCache).filter_by(sport="basketball", league_code=league_code, team_id=team_id).first()
    if cached and (datetime.utcnow() - cached.updated_at) < timedelta(hours=24):
        return json.loads(cached.players_json or "[]")
    players = []
    roster_data = _safe_get(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/roster")
    for ath in (roster_data.get("athletes", []) if roster_data else [])[:10]:
        ath_id, name = ath.get("id"), ath.get("displayName")
        pos = ath.get("position", {}).get("abbreviation", "")
        if not ath_id or not name:
            continue
        st_data = _safe_get(f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{ath_id}/overview")
        if not st_data:
            continue
        ppg = rpg = bpg = mpg = 0.0
        names = st_data.get("statistics", {}).get("names", [])
        splits = st_data.get("statistics", {}).get("splits", [])
        if names and splits:
            stat_dict = dict(zip(names, splits[0].get("stats", [])))
            try:
                ppg = float(stat_dict.get("avgPoints", 0) or 0)
                rpg = float(stat_dict.get("avgRebounds", 0) or 0)
                bpg = float(stat_dict.get("avgBlocks", 0) or 0)
                mpg = float(stat_dict.get("avgMinutes", 0) or 0)
            except (TypeError, ValueError):
                pass
        if ppg > 0 or rpg > 0:
            players.append({"name": name, "pos": pos, "ppg": round(ppg, 1), "rpg": round(rpg, 1), "bpg": round(bpg, 2), "mpg": round(mpg, 1)})
    players.sort(key=lambda p: p["ppg"] + p["rpg"] * 0.6 + p["bpg"] * 2.0, reverse=True)
    top_players = players[:6]
    if not cached:
        cached = PlayerCache(sport="basketball", league_code=league_code, team_id=team_id)
        db.add(cached)
    cached.players_json = json.dumps(top_players, ensure_ascii=False)
    cached.updated_at = datetime.utcnow()
    db.commit()
    return top_players


def fetch_real_odds(db):
    if not ODDS_API_KEY:
        return
    for sport, s_cfg in LEAGUES_CONFIG.items():
        for _, c_cfg in s_cfg["countries"].items():
            for l_cfg in c_cfg["leagues"]:
                odds_key = l_cfg.get("odds_key")
                if not odds_key:
                    continue
                markets = "h2h,totals" if sport != "tennis" else "h2h"
                data = _safe_get(
                    f"https://api.the-odds-api.com/v4/sports/{odds_key}/odds",
                    params={"apiKey": ODDS_API_KEY, "regions": "eu", "markets": markets, "oddsFormat": "decimal"},
                    use_std=True,
                )
                if not data or not isinstance(data, list):
                    continue
                candidates = db.query(Match).filter_by(sport=sport, league_code=l_cfg["code"], status="SCHEDULED").all()
                for ev in data:
                    h_name, a_name = ev.get("home_team", "").lower(), ev.get("away_team", "").lower()
                    target = next(
                        (m for m in candidates if h_name[:5] in m.home_team.lower() and a_name[:5] in m.away_team.lower()),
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
    lines = [f"🛠 <b>DIAGNOSTICA API</b> (Data: <code>{today}</code> | OddsKey: <code>{'SI' if ODDS_API_KEY else 'NO'}</code>)\n"]
    tests = [
        ("ESPN Serie A", "https://site.api.espn.com/apis/site/v2/sports/soccer/ita.1/scoreboard", None, False),
        ("NBA CDN", "https://cdn.nba.com/static/json/staticData/scheduleLeagueV2.json", None, False),
        ("TheSportsDB Serie A", "https://www.thesportsdb.com/api/v1/json/3/eventsnextleague.php", {"id": "4332"}, True),
        ("TheSportsDB LBA", "https://www.thesportsdb.com/api/v1/json/3/eventsnextleague.php", {"id": "4408"}, True),
    ]
    if ODDS_API_KEY:
        tests.append(("OddsAPI Serie A (0 crediti)", "https://api.the-odds-api.com/v4/sports/soccer_italy_serie_a/events", {"apiKey": ODDS_API_KEY}, True))
        tests.append(("OddsAPI NBA (0 crediti)", "https://api.the-odds-api.com/v4/sports/basketball_nba/events", {"apiKey": ODDS_API_KEY}, True))

    for label, url, params, use_std in tests:
        client = std_requests if use_std else HTTP
        try:
            r = client.get(url, params=params, timeout=10)
            if r.status_code == 200:
                j = r.json()
                cnt = len(j) if isinstance(j, list) else len(j.get("events", []) or j.get("leagueSchedule", {}).get("gameDates", []))
                lines.append(f"• {label}: <b>HTTP 200</b> — <code>{cnt}</code> elementi")
            else:
                lines.append(f"• {label}: <b>HTTP {r.status_code}</b>")
        except Exception as e:
            lines.append(f"• {label}: <b>ERRORE</b> — <code>{str(e)[:60]}</code>")
    return "\n".join(lines)


def sync_all_data() -> dict:
    logger.info("Avvio sincronizzazione completa 7 giorni (curl_cffi=%s)...", USING_CFFI)
    db = SessionLocal()
    try:
        today_local = datetime.now(TZ).date()
        dates_espn = [(today_local + timedelta(days=i)).strftime("%Y%m%d") for i in range(-1, ROLLING_DAYS)]
        dates_iso = [(today_local + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(-1, ROLLING_DAYS)]
        valid_dates = set(dates_iso)

        cutoff_str = (today_local - timedelta(days=3)).strftime("%Y-%m-%d")
        db.query(Match).filter(Match.match_date < cutoff_str).delete()
        db.commit()

        # 1. Prova ESPN
        espn_ok = _safe_get(
            "https://site.api.espn.com/apis/site/v2/sports/soccer/ita.1/scoreboard",
            params={"dates": f"{dates_espn[0]}-{dates_espn[-1]}"},
        ) is not None

        if espn_ok:
            for sport, s_cfg in LEAGUES_CONFIG.items():
                for c_code, c_cfg in s_cfg["countries"].items():
                    for l_cfg in c_cfg["leagues"]:
                        if l_cfg.get("source") in ("virtual_slam", "challenger", "apisports_bk", "apisports_fb"):
                            continue
                        try:
                            if sport in ("football", "basketball"):
                                fetch_espn_standings(db, sport, l_cfg["code"])
                            fetch_espn_matches(db, sport, c_code, l_cfg, dates_espn)
                            db.commit()
                        except Exception as e:
                            db.rollback()
                            logger.warning("Errore ESPN %s: %s", l_cfg["code"], e)

        # 2. NBA Official CDN
        if db.query(Match).filter_by(sport="basketball", league_code="nba").count() == 0:
            try:
                fetch_nba_official_cdn(db, valid_dates)
                db.commit()
            except Exception as e:
                db.rollback()
                logger.warning("Errore NBA CDN: %s", e)

        # 3. TheSportsDB (partite + classifiche reali per Poisson)
        for sport, leagues_map in TSDB_LEAGUES.items():
            for l_code, (c_code, l_name, tsdb_id) in leagues_map.items():
                if sport == "football" and espn_ok:
                    continue
                if sport == "basketball" and l_code == "nba" and db.query(Match).filter_by(league_code="nba").count() > 0:
                    continue
                try:
                    if not espn_ok:
                        fetch_tsdb_standings(db, sport, l_code, tsdb_id)
                    fetch_tsdb_league(db, sport, l_code, c_code, l_name, tsdb_id, valid_dates)
                    db.commit()
                except Exception as e:
                    db.rollback()
                    logger.warning("Errore TSDB %s: %s", l_code, e)

        # 4. The Odds API /events (0 crediti!) per completare TUTTE le partite dei 7 giorni
        try:
            fetch_odds_api_events_complete(db, valid_dates)
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("Errore Odds Events: %s", e)

        # 5. Post-sync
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
        }
        logger.info("Sincronizzazione completata! Match in DB: %s", counts)
        return counts
    finally:
        db.close()
