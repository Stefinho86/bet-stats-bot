import json
import logging
from datetime import datetime, timedelta, timezone
import requests

from config import LEAGUES_CONFIG, ROLLING_DAYS, TZ, ODDS_API_KEY, API_SPORTS_KEY
from database import SessionLocal, Match, TeamStat, PlayerCache, Prediction

logger = logging.getLogger(__name__)
HTTP = requests.Session()
HTTP.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
})

SLAM_KEYWORDS = ("australian open", "french open", "roland garros", "wimbledon", "us open")


def _safe_get(url: str, params=None, headers=None, timeout=10, log_err=False):
    try:
        r = HTTP.get(url, params=params, headers=headers, timeout=timeout)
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
    dt_utc = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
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
        entries = grp.get("standings", {}).get("entries", [])
        for idx, entry in enumerate(entries, start=1):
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

            existing = db.query(TeamStat).filter_by(
                sport=sport, league_code=league_code, team_name=team_name
            ).first()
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
    log_main = league_code in ("ita.1", "eng.1", "nba", "atp")

    if sport == "football":
        date_range = f"{dates[0]}-{dates[-1]}"
        url = f"https://site.api.espn.com/apis/site/v2/sports/{espn_sport}/{league_code}/scoreboard"
        data = _safe_get(url, params={"dates": date_range, "limit": 250}, log_err=log_main)
        if data:
            for event in data.get("events", []):
                _upsert_team_event(db, sport, country_code, league_code, league_name, event)
        return

    for d_str in dates:
        url = f"https://site.api.espn.com/apis/site/v2/sports/{espn_sport}/{league_code}/scoreboard"
        data = _safe_get(url, params={"dates": d_str}, log_err=log_main)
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

    home_rec = (home.get("records", [{}])[0].get("summary") or "")[:40] if home.get("records") else ""
    away_rec = (away.get("records", [{}])[0].get("summary") or "")[:40] if away.get("records") else ""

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
    match.home_record = home_rec
    match.away_record = away_rec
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

        def _sets_won(c):
            return sum(1 for ls in c.get("linescores", []) if ls.get("winner"))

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
            match.home_score = _sets_won(p1)
            match.away_score = _sets_won(p2)
        match.updated_at = datetime.utcnow()


def fetch_apisports_basketball(db, country_code: str, league_cfg: dict, dates_iso: list[str]):
    if not API_SPORTS_KEY:
        return
    headers = {"x-apisports-key": API_SPORTS_KEY}
    season = "2026-2027"
    valid_dates = set(dates_iso)

    data = _safe_get(
        "https://v1.basketball.api-sports.io/games",
        params={"league": league_cfg["api_id"], "season": season},
        headers=headers,
        timeout=15,
        log_err=True,
    )
    if not data:
        return
    if data.get("errors"):
        logger.warning("API-Sports Basket (%s) error: %s", league_cfg["code"], data["errors"])
        return

    for g in data.get("response", []):
        kickoff_utc, local_date = _parse_datetime(g.get("date"))
        if local_date not in valid_dates:
            continue

        ext_id = f"bask_as_{g['id']}"[:120]
        st_short = g.get("status", {}).get("short", "NS")
        status = "FINAL" if st_short in ("FT", "AOT") else ("LIVE" if st_short.startswith("Q") else "SCHEDULED")

        match = db.query(Match).filter_by(external_id=ext_id).first()
        if not match:
            match = Match(external_id=ext_id)
            db.add(match)

        match.sport = "basketball"
        match.country_code = country_code[:20]
        match.league_code = league_cfg["code"][:50]
        match.league_name = league_cfg["name"][:140]
        match.match_date = local_date
        match.kickoff_utc = kickoff_utc
        match.home_team = g["teams"]["home"]["name"][:120]
        match.away_team = g["teams"]["away"]["name"][:120]
        match.home_team_id = str(g["teams"]["home"]["id"])[:60]
        match.away_team_id = str(g["teams"]["away"]["id"])[:60]
        match.status = status
        if status in ("LIVE", "FINAL"):
            match.home_score = g["scores"]["home"].get("total")
            match.away_score = g["scores"]["away"].get("total")
        match.updated_at = datetime.utcnow()


def fetch_apisports_football(db, country_code: str, league_cfg: dict, dates_iso: list[str]):
    if not API_SPORTS_KEY:
        return
    headers = {"x-apisports-key": API_SPORTS_KEY}
    data = _safe_get(
        "https://v3.football.api-sports.io/fixtures",
        params={"league": league_cfg["api_id"], "season": 2026, "from": dates_iso[0], "to": dates_iso[-1]},
        headers=headers,
        log_err=True,
    )
    if not data:
        return
    if data.get("errors"):
        logger.warning("API-Sports Calcio (%s) error: %s", league_cfg["code"], data["errors"])
        return

    for item in data.get("response", []):
        fix = item["fixture"]
        teams = item["teams"]
        goals = item["goals"]
        ext_id = f"fb_as_{fix['id']}"[:120]
        kickoff_utc, local_date = _parse_datetime(fix.get("date"))
        st = fix.get("status", {}).get("short", "NS")
        status = "FINAL" if st in ("FT", "AET", "PEN") else ("LIVE" if st in ("1H", "HT", "2H") else "SCHEDULED")

        match = db.query(Match).filter_by(external_id=ext_id).first()
        if not match:
            match = Match(external_id=ext_id)
            db.add(match)

        match.sport = "football"
        match.country_code = country_code[:20]
        match.league_code = league_cfg["code"][:50]
        match.league_name = league_cfg["name"][:140]
        match.match_date = local_date
        match.kickoff_utc = kickoff_utc
        match.home_team = teams["home"]["name"][:120]
        match.away_team = teams["away"]["name"][:120]
        match.home_team_id = str(teams["home"]["id"])[:60]
        match.away_team_id = str(teams["away"]["id"])[:60]
        match.status = status
        if status in ("LIVE", "FINAL"):
            match.home_score = goals.get("home")
            match.away_score = goals.get("away")
        match.updated_at = datetime.utcnow()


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

            apps = int(s_map.get("appearances", 0) or s_map.get("gamesPlayed", 0) or 0)
            goals = int(s_map.get("totalGoals", 0) or s_map.get("goals", 0) or 0)
            assists = int(s_map.get("goalAssists", 0) or s_map.get("assists", 0) or 0)
            shots = int(s_map.get("shotsOnTarget", 0) or s_map.get("totalShots", 0) or 0)

            players.append({
                "name": name,
                "pos": pos or "ATT",
                "apps": apps,
                "goals": goals,
                "assists": assists,
                "shots": shots,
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
    athletes = roster_data.get("athletes", []) if roster_data else []

    for ath in athletes[:10]:
        ath_id = ath.get("id")
        name = ath.get("displayName")
        pos = ath.get("position", {}).get("abbreviation", "")
        if not ath_id or not name:
            continue

        st_data = _safe_get(f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{ath_id}/overview")
        if not st_data:
            continue

        ppg = rpg = bpg = mpg = 0.0
        stats_block = st_data.get("statistics", {})
        names = stats_block.get("names", [])
        splits = stats_block.get("splits", [])
        if names and splits:
            row = splits[0].get("stats", [])
            stat_dict = dict(zip(names, row))
            try:
                ppg = float(stat_dict.get("avgPoints", 0) or 0)
                rpg = float(stat_dict.get("avgRebounds", 0) or 0)
                bpg = float(stat_dict.get("avgBlocks", 0) or 0)
                mpg = float(stat_dict.get("avgMinutes", 0) or 0)
            except (TypeError, ValueError):
                pass

        if ppg > 0 or rpg > 0:
            players.append({
                "name": name,
                "pos": pos,
                "ppg": round(ppg, 1),
                "rpg": round(rpg, 1),
                "bpg": round(bpg, 2),
                "mpg": round(mpg, 1),
            })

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
                )
                if not data or not isinstance(data, list):
                    continue
                candidates = db.query(Match).filter_by(sport=sport, league_code=l_cfg["code"], status="SCHEDULED").all()
                for ev in data:
                    h_name = ev.get("home_team", "").lower()
                    a_name = ev.get("away_team", "").lower()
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
                                name = out["name"]
                                price = float(out["price"])
                                point = out.get("point")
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
            d = datetime.strptime(m.match_date, "%Y-%m-%d")
            prev_day = (d - timedelta(days=1)).strftime("%Y-%m-%d")
            m.home_b2b = prev_day in team_dates.get(m.home_team, set())
            m.away_b2b = prev_day in team_dates.get(m.away_team, set())
        except Exception:
            pass


def grade_past_predictions(db):
    pending = db.query(Prediction).filter_by(outcome="PENDING").all()
    for pred in pending:
        m = db.query(Match).filter_by(id=pred.match_id).first()
        if not m or m.status != "FINAL" or m.home_score is None or m.away_score is None:
            continue

        hs, as_ = m.home_score, m.away_score
        total = hs + as_
        code = pred.selection_code
        won = None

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
            line = float(code.split("_")[-1])
            won = total > line
        elif code == "TENNIS_2_0_HOME":
            won = hs == 2 and as_ == 0
        elif code == "TENNIS_2_0_AWAY":
            won = as_ == 2 and hs == 0

        if won is True:
            pred.outcome = "WON"
            pred.profit = round(pred.odds - 1.0, 2)
        elif won is False:
            pred.outcome = "LOST"
            pred.profit = -1.0
        else:
            pred.outcome = "VOID"
            pred.profit = 0.0


def run_diagnostics() -> str:
    """Test rapido in tempo reale sulle API per capire subito cosa risponde ESPN / API-Sports."""
    today = datetime.now(TZ).date()
    d_start = today.strftime("%Y%m%d")
    d_end = (today + timedelta(days=6)).strftime("%Y%m%d")
    lines = [f"🛠 <b>DIAGNOSTICA API</b> (Data server: <code>{today}</code>)\n"]

    tests = [
        ("ESPN Serie A", "https://site.api.espn.com/apis/site/v2/sports/soccer/ita.1/scoreboard", {"dates": f"{d_start}-{d_end}"}),
        ("ESPN NBA", "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard", {"dates": d_start}),
        ("ESPN ATP", "https://site.api.espn.com/apis/site/v2/sports/tennis/atp/scoreboard", {"dates": d_start}),
    ]
    for label, url, params in tests:
        try:
            r = HTTP.get(url, params=params, timeout=10)
            if r.status_code == 200:
                ev_cnt = len(r.json().get("events", []))
                lines.append(f"• {label}: <b>HTTP 200</b> — <code>{ev_cnt}</code> eventi")
            else:
                lines.append(f"• {label}: <b>HTTP {r.status_code}</b> — <code>{r.text[:80]}</code>")
        except Exception as e:
            lines.append(f"• {label}: <b>ERRORE</b> — <code>{e}</code>")

    if API_SPORTS_KEY:
        try:
            r = HTTP.get(
                "https://v1.basketball.api-sports.io/games",
                params={"league": 52, "season": "2026-2027"},
                headers={"x-apisports-key": API_SPORTS_KEY},
                timeout=10,
            )
            j = r.json() if r.status_code == 200 else {}
            lines.append(f"• API-Sports LBA: <b>HTTP {r.status_code}</b> — resp: <code>{len(j.get('response', []))}</code> | err: <code>{j.get('errors')}</code>")
        except Exception as e:
            lines.append(f"• API-Sports LBA: <b>ERRORE</b> — <code>{e}</code>")
    else:
        lines.append("• API-Sports: <i>chiave non impostata</i>")

    return "\n".join(lines)


def sync_all_data() -> dict:
    logger.info("Avvio sincronizzazione completa 7 giorni rolling...")
    db = SessionLocal()
    try:
        today_local = datetime.now(TZ).date()
        dates_espn = [(today_local + timedelta(days=i)).strftime("%Y%m%d") for i in range(-1, ROLLING_DAYS)]
        dates_iso = [(today_local + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(-1, ROLLING_DAYS)]

        cutoff_str = (today_local - timedelta(days=3)).strftime("%Y-%m-%d")
        db.query(Match).filter(Match.match_date < cutoff_str).delete()
        db.commit()

        for sport, s_cfg in LEAGUES_CONFIG.items():
            for c_code, c_cfg in s_cfg["countries"].items():
                for l_cfg in c_cfg["leagues"]:
                    src = l_cfg.get("source")
                    if src in ("virtual_slam", "challenger"):
                        continue
                    try:
                        if src == "apisports_bk":
                            fetch_apisports_basketball(db, c_code, l_cfg, dates_iso)
                        elif src == "apisports_fb":
                            fetch_apisports_football(db, c_code, l_cfg, dates_iso)
                        else:
                            if sport in ("football", "basketball") and not any(
                                k in l_cfg["code"] for k in ("cup", "coppa", "copa", "fa", "pokal", "open", "taca", "friendly")
                            ):
                                fetch_espn_standings(db, sport, l_cfg["code"])
                            fetch_espn_matches(db, sport, c_code, l_cfg, dates_espn)
                        db.commit()
                    except Exception as league_err:
                        db.rollback()
                        logger.warning("Errore lega %s (%s): %s", l_cfg["code"], sport, league_err)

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
