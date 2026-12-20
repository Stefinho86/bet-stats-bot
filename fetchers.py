import json
import logging
import re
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
SLAM_KEYWORDS = ("australian open", "french open", "roland garros", "wimbledon", "us open")
TSDB_KEY = "123"  # Chiave pubblica ufficiale gratuita TheSportsDB v1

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


def normalize_team_key(name: str) -> str:
    """Normalizza il nome squadra (es. 'Atalanta BC' -> 'atalanta', 'SSC Napoli' -> 'napoli')."""
    if not name:
        return ""
    s = name.lower().strip()
    tokens = re.sub(r"[^a-z0-9\s]", " ", s).split()
    noise = {"fc", "bc", "cf", "ac", "as", "ssc", "sc", "us", "ss", "afc", "rc", "cd", "ud", "sd", "fk", "sk", "bk", "if", "calcio", "1907", "1909", "1919", "1899", "04", "05"}
    cleaned = [t for t in tokens if t not in noise]
    return " ".join(cleaned) if cleaned else s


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


def _match_already_exists(db, sport: str, league_code: str, match_date: str, home: str, away: str) -> Match | None:
    existing = db.query(Match).filter_by(sport=sport, league_code=league_code, match_date=match_date).all()
    hk, ak = normalize_team_key(home), normalize_team_key(away)
    for m in existing:
        mhk, mak = normalize_team_key(m.home_team), normalize_team_key(m.away_team)
        if (hk[:4] in mhk or mhk[:4] in hk) and (ak[:4] in mak or mak[:4] in ak):
            return m
    return None


# --- MOTORE A: FOOTBALL-DATA.ORG (Ufficiale gratis, zero 403 — Classifiche, Calendario, Marcatori reali) ---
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

            # 1. Classifiche e medie gol reali
            st_data = _safe_get(
                f"https://api.football-data.org/v4/competitions/{fd_code}/standings",
                headers=headers,
                use_std=True,
            )
            if st_data:
                for st in st_data.get("standings", []):
                    if st.get("type") != "TOTAL":
                        continue
                    for row in st.get("table", []):
                        t_name = (row.get("team", {}).get("name") or "").strip()[:120]
                        if not t_name:
                            continue
                        gp = int(row.get("playedGames") or 0)
                        gf = float(row.get("goalsFor") or 0)
                        ga = float(row.get("goalsAgainst") or 0)
                        existing = db.query(TeamStat).filter_by(
                            sport="football", league_code=l_cfg["code"], team_name=t_name
                        ).first()
                        if not existing:
                            existing = TeamStat(sport="football", league_code=l_cfg["code"], team_name=t_name)
                            db.add(existing)
                        existing.games_played = gp
                        existing.wins = int(row.get("won") or 0)
                        existing.draws = int(row.get("draw") or 0)
                        existing.losses = int(row.get("lost") or 0)
                        existing.points_for_avg = round(gf / gp, 2) if gp > 0 else 1.35
                        existing.points_against_avg = round(ga / gp, 2) if gp > 0 else 1.25
                        existing.rank = int(row.get("position") or 0) or None
                        existing.updated_at = datetime.utcnow()

            # 2. Capocannonieri reali della competizione (top 40)
            sc_data = _safe_get(
                f"https://api.football-data.org/v4/competitions/{fd_code}/scorers",
                params={"limit": 40},
                headers=headers,
                use_std=True,
            )
            if sc_data:
                for item in sc_data.get("scorers", []):
                    p_name = (item.get("player", {}).get("name") or "").strip()[:120]
                    t_name = (item.get("team", {}).get("name") or "").strip()[:120]
                    if not p_name or not t_name:
                        continue
                    ex_sc = db.query(ExternalScorer).filter_by(
                        league_code=l_cfg["code"], team_name=t_name, player_name=p_name
                    ).first()
                    if not ex_sc:
                        ex_sc = ExternalScorer(league_code=l_cfg["code"], team_name=t_name, player_name=p_name)
                        db.add(ex_sc)
                    ex_sc.goals = int(item.get("goals") or 0)
                    ex_sc.assists = int(item.get("assists") or 0)
                    ex_sc.played_matches = int(item.get("playedMatches") or 0)
                    ex_sc.updated_at = datetime.utcnow()

            # 3. Partite della finestra (ieri + 7 giorni)
            m_data = _safe_get(
                f"https://api.football-data.org/v4/competitions/{fd_code}/matches",
                params={"dateFrom": d_from, "dateTo": d_to},
                headers=headers,
                use_std=True,
            )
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


# --- MOTORE B: THESPORTSDB (Ufficiale free key "123", zero blocchi Railway) ---
def fetch_tsdb_standings(db, sport: str, league_code: str, tsdb_id: str):
    if sport != "football":
        return
    data = _safe_get(
        f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/lookuptable.php",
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
        existing = db.query(TeamStat).filter_by(sport=sport, league_code=league_code, team_name=team_name).first()
        if not existing:
            existing = TeamStat(sport=sport, league_code=league_code, team_name=team_name)
            db.add(existing)
        existing.games_played = gp
        existing.wins = int(row.get("intWin") or 0)
        existing.draws = int(row.get("intDraw") or 0)
        existing.losses = int(row.get("intLoss") or 0)
        existing.points_for_avg = round(gf / gp, 2) if gp > 0 else 1.35
        existing.points_against_avg = round(ga / gp, 2) if gp > 0 else 1.25
        existing.rank = int(row.get("intRank") or 0) or None
        existing.updated_at = datetime.utcnow()


def fetch_tsdb_league(db, sport: str, league_code: str, country_code: str, league_name: str, tsdb_id: str, valid_dates: set[str]):
    # 1. Prossime partite (rolling 7 giorni)
    next_data = _safe_get(
        f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventsnextleague.php",
        params={"id": tsdb_id},
        use_std=True,
    )
    if next_data and next_data.get("events"):
        for ev in next_data["events"]:
            _upsert_tsdb_event(db, sport, league_code, country_code, league_name, ev, valid_dates, is_past=False)

    # 2. Partite concluse recenti (salvate SEMPRE nell'Archivio Permanente per costruire le stats interne!)
    past_data = _safe_get(
        f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventspastleague.php",
        params={"id": tsdb_id},
        use_std=True,
    )
    if past_data and past_data.get("events"):
        for ev in past_data["events"]:
            _upsert_tsdb_event(db, sport, league_code, country_code, league_name, ev, valid_dates, is_past=True)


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

    # Registra SEMPRE i match conclusi nell'Archivio Permanente (anche se più vecchi di ieri!)
    if is_final:
        _archive_finished_match(db, ext_id, sport, league_code, league_name, local_date, h_team, a_team, int(hs), int(as_))

    # Aggiorna il calendario rolling 7 giorni solo se la data è nella finestra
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
    match.home_team_id = str(ev.get("idHomeTeam") or match.home_team_id or "")[:60]
    match.away_team_id = str(ev.get("idAwayTeam") or match.away_team_id or "")[:60]
    match.status = "FINAL" if is_final else "SCHEDULED"
    if is_final:
        match.home_score = int(hs)
        match.away_score = int(as_)
    match.updated_at = datetime.utcnow()


# --- MOTORE C: THE ODDS API /events (0 CREDITI — completa TUTTI i 7 giorni) ---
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


# --- ARCHIVIO PERMANENTE & MOTORE STATISTICHE INTERNE (SQUADRE + GIOCATORI) ---
def _archive_finished_match(db, external_id: str, sport: str, league_code: str, league_name: str, match_date: str, home: str, away: str, hs: int, as_: int):
    existing = db.query(MatchHistory).filter_by(external_id=external_id).first()
    if existing:
        existing.home_score = hs
        existing.away_score = as_
        return
    # Evita duplicati tra fonti diverse nello stesso giorno
    hk, ak = normalize_team_key(home), normalize_team_key(away)
    same_day = db.query(MatchHistory).filter_by(sport=sport, match_date=match_date).all()
    for s in same_day:
        if normalize_team_key(s.home_team) == hk and normalize_team_key(s.away_team) == ak:
            return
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
        timeline_checked=False,
    ))


def harvest_internal_scorers_from_history(db):
    """Estrae i veri marcatori dalle partite di calcio appena archiviate (via TheSportsDB lookuptimeline)."""
    unchecked = (
        db.query(MatchHistory)
        .filter_by(sport="football", timeline_checked=False)
        .order_by(MatchHistory.match_date.desc())
        .limit(25)  # Max 25 per ciclo per restare veloci e dentro i limiti free
        .all()
    )
    for mh in unchecked:
        mh.timeline_checked = True
        if not mh.external_id.startswith("tsdb_"):
            continue
        tsdb_ev_id = mh.external_id.replace("tsdb_", "")
        data = _safe_get(
            f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/lookuptimeline.php",
            params={"id": tsdb_ev_id},
            use_std=True,
        )
        if not data or not data.get("timeline"):
            continue

        scored_in_match = set()
        for item in data["timeline"]:
            ev_type = (item.get("strTimeline") or "").lower()
            detail = (item.get("strTimelineDetail") or "").lower()
            if "goal" not in ev_type or "own goal" in detail:
                continue
            p_name = (item.get("strPlayer") or "").strip()[:120]
            t_name = (item.get("strTeam") or "").strip()[:120]
            if not p_name or not t_name:
                continue
            t_key = normalize_team_key(t_name)
            rec = db.query(InternalPlayerStat).filter_by(sport="football", team_key=t_key, player_name=p_name).first()
            if not rec:
                rec = InternalPlayerStat(sport="football", team_key=t_key, team_name=t_name, player_name=p_name, goals=0, assists=0, matches_recorded=0)
                db.add(rec)
            rec.goals += 1
            if (t_key, p_name) not in scored_in_match:
                rec.matches_recorded += 1
                scored_in_match.add((t_key, p_name))
            rec.updated_at = datetime.utcnow()


def rebuild_internal_team_stats(db):
    """Ricalcola le statistiche interne di tutte le squadre partendo dall'Archivio Permanente."""
    # Prima archivia eventuali Match marcati FINAL nel calendario rolling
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


# --- GIOCATORI CALCIO & BASKET (MULTI-FONTE REALE: Football-Data + Archivio Interno + TheSportsDB) ---
def _fetch_tsdb_squad(db, sport: str, league_code: str, team_name: str, team_id: str = "") -> list[dict]:
    """Scarica la rosa reale da TheSportsDB usando nome pulito (es. 'Atalanta BC' -> 'Atalanta')."""
    cache_key = f"{normalize_team_key(team_name)}"[:120]
    cached = db.query(PlayerCache).filter_by(sport=sport, league_code=league_code, team_id=cache_key).first()
    if cached and (datetime.utcnow() - cached.updated_at) < timedelta(hours=24):
        return json.loads(cached.players_json or "[]")

    players_raw = []
    # 1. Prova per ID squadra TheSportsDB se disponibile
    if team_id and team_id.isdigit():
        d = _safe_get(f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/lookup_all_players.php", params={"id": team_id}, use_std=True)
        if d and d.get("player"):
            players_raw = d["player"]

    # 2. Altrimenti cerca per nome pulito (funziona per Atalanta BC, Napoli, ecc.)
    if not players_raw:
        clean_name = normalize_team_key(team_name)
        for query_name in (team_name, clean_name, clean_name.split()[0] if clean_name else ""):
            if not query_name or len(query_name) < 3:
                continue
            d = _safe_get(f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/searchplayers.php", params={"t": query_name}, use_std=True)
            if d and d.get("player"):
                players_raw = d["player"]
                break

    out = []
    for p in players_raw:
        p_sport = (p.get("strSport") or "").lower()
        if sport == "football" and p_sport and "soccer" not in p_sport:
            continue
        if sport == "basketball" and p_sport and "basketball" not in p_sport:
            continue
        name = (p.get("strPlayer") or "").strip()
        pos = (p.get("strPosition") or "").strip()
        if not name or "goalkeeper" in pos.lower() or "manager" in pos.lower():
            continue
        out.append({"name": name, "pos": pos or "Player"})

    if not cached:
        cached = PlayerCache(sport=sport, league_code=league_code, team_id=cache_key)
        db.add(cached)
    cached.players_json = json.dumps(out[:25], ensure_ascii=False)
    cached.updated_at = datetime.utcnow()
    db.commit()
    return out[:25]


def get_football_team_scorers(db, league_code: str, team_name: str, team_id: str = "") -> list[dict]:
    """Combina: 1) Football-Data marcatori reali, 2) Marcatori interni registrati, 3) Rosa reale TheSportsDB."""
    t_key = normalize_team_key(team_name)
    merged = {}

    # 1. Marcatori ESTERNI reali (Football-Data.org)
    ext_rows = db.query(ExternalScorer).filter_by(league_code=league_code).all()
    for r in ext_rows:
        rk = normalize_team_key(r.team_name)
        if t_key in rk or rk in t_key:
            merged[r.player_name.lower()] = {
                "name": r.player_name,
                "pos": "ATT",
                "ext_goals": r.goals,
                "int_goals": 0,
                "apps": r.played_matches,
                "source": "Esterno (FD)",
            }

    # 2. Marcatori INTERNI registrati dal bot
    int_rows = db.query(InternalPlayerStat).filter_by(sport="football", team_key=t_key).all()
    for r in int_rows:
        k = r.player_name.lower()
        if k in merged:
            merged[k]["int_goals"] = r.goals
            merged[k]["source"] = "Esterno + Interno"
        else:
            merged[k] = {
                "name": r.player_name,
                "pos": "ATT",
                "ext_goals": 0,
                "int_goals": r.goals,
                "apps": r.matches_recorded,
                "source": "Archivio Bot",
            }

    # 3. Rosa reale TheSportsDB (garantisce sempre giocatori reali anche per serie minori/coppe)
    squad = _fetch_tsdb_squad(db, "football", league_code, team_name, team_id)
    for p in squad:
        k = p["name"].lower()
        pos_l = p["pos"].lower()
        if k in merged:
            merged[k]["pos"] = p["pos"]
        else:
            # Priorità ad attaccanti, ali e trequartisti
            if any(w in pos_l for w in ("forward", "striker", "wing", "attack", "midfield")):
                merged[k] = {
                    "name": p["name"],
                    "pos": p["pos"],
                    "ext_goals": 0,
                    "int_goals": 0,
                    "apps": 0,
                    "source": "Rosa Reale",
                }

    def _rank_key(item):
        pos_l = item["pos"].lower()
        pos_score = 3 if any(w in pos_l for w in ("forward", "striker", "centre-forward")) else (
            2 if any(w in pos_l for w in ("wing", "attack")) else (1 if "midfield" in pos_l else 0)
        )
        return (item["ext_goals"] * 2 + item["int_goals"] * 3, pos_score)

    result = sorted(merged.values(), key=_rank_key, reverse=True)
    return result[:6]


def get_basketball_team_players(db, league_code: str, team_name: str, team_id: str = "") -> list[dict]:
    """Recupera i giocatori reali della squadra (TheSportsDB) con stima per ruolo + stats squadra."""
    squad = _fetch_tsdb_squad(db, "basketball", league_code, team_name, team_id)
    if not squad:
        return []
    # Ordina dando priorità a Guardie, Ali e Centri
    out = []
    for p in squad[:6]:
        pos_l = p["pos"].lower()
        if "center" in pos_l:
            role = "C"
        elif "power forward" in pos_l:
            role = "PF"
        elif "forward" in pos_l:
            role = "SF"
        elif "point guard" in pos_l:
            role = "PG"
        elif "guard" in pos_l:
            role = "SG"
        else:
            role = "G/F"
        out.append({"name": p["name"], "pos": role})
    return out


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
                    hk, ak = normalize_team_key(ev.get("home_team", "")), normalize_team_key(ev.get("away_team", ""))
                    target = next(
                        (m for m in candidates if hk[:4] in normalize_team_key(m.home_team) and ak[:4] in normalize_team_key(m.away_team)),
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
        h_cnt = db.query(MatchHistory).count()
        it_cnt = db.query(InternalTeamStat).count()
        ip_cnt = db.query(InternalPlayerStat).count()
        es_cnt = db.query(ExternalScorer).count()
    finally:
        db.close()

    lines = [
        f"🛠 <b>DIAGNOSTICA BOT &amp; ARCHIVIO</b> (Data: <code>{today}</code>)",
        f"• Chiave Odds API: <code>{'ATTIVA' if ODDS_API_KEY else 'NO'}</code>",
        f"• Chiave Football-Data: <code>{'ATTIVA' if FOOTBALL_DATA_KEY else 'NO'}</code>",
        f"• Archivio Interno: <code>{h_cnt}</code> gare | <code>{it_cnt}</code> squadre | <code>{ip_cnt}</code> marcatori interni",
        f"• Capocannonieri Esterni: <code>{es_cnt}</code> giocatori\n",
    ]
    tests = [
        ("TheSportsDB Serie A", f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/eventsnextleague.php", {"id": "4332"}),
        ("TheSportsDB Rosa Atalanta", f"https://www.thesportsdb.com/api/v1/json/{TSDB_KEY}/searchplayers.php", {"t": "Atalanta"}),
    ]
    for label, url, params in tests:
        d = _safe_get(url, params=params, use_std=True)
        cnt = len((d or {}).get("events") or (d or {}).get("player") or [])
        lines.append(f"• {label}: <code>{cnt}</code> elementi")
    return "\n".join(lines)


def sync_all_data() -> dict:
    logger.info("Avvio sincronizzazione completa + aggiornamento Archivio Interno...")
    db = SessionLocal()
    try:
        today_local = datetime.now(TZ).date()
        dates_iso = [(today_local + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(-1, ROLLING_DAYS)]
        valid_dates = set(dates_iso)

        # Pulisce solo il calendario rolling vecchio (>3 gg); MatchHistory resta PERMANENTE
        cutoff_str = (today_local - timedelta(days=3)).strftime("%Y-%m-%d")
        db.query(Match).filter(Match.match_date < cutoff_str).delete()
        db.commit()

        # 1. Football-Data.org (classifiche, marcatori reali e calendario top leghe)
        try:
            fetch_football_data_org(db, dates_iso)
        except Exception as e:
            db.rollback()
            logger.warning("Errore Football-Data.org: %s", e)

        # 2. TheSportsDB (partite future + partite passate da archiviare + classifiche)
        for sport, leagues_map in TSDB_LEAGUES.items():
            for l_code, (c_code, l_name, tsdb_id) in leagues_map.items():
                try:
                    fetch_tsdb_standings(db, sport, l_code, tsdb_id)
                    fetch_tsdb_league(db, sport, l_code, c_code, l_name, tsdb_id, valid_dates)
                    db.commit()
                except Exception as e:
                    db.rollback()
                    logger.warning("Errore TSDB %s: %s", l_code, e)

        # 3. The Odds API /events (0 crediti) per completare i 7 giorni
        try:
            fetch_odds_api_events_complete(db, valid_dates)
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("Errore Odds Events: %s", e)

        # 4. Ricostruzione Statistiche Interne (Squadre + Marcatori) dall'Archivio Permanente
        try:
            rebuild_internal_team_stats(db)
            harvest_internal_scorers_from_history(db)
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("Errore ricostruzione stats interne: %s", e)

        # 5. Post-sync: Back-to-Back, Quote Reali, Verifica ROI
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
            "int_players": db.query(InternalPlayerStat).count(),
        }
        logger.info("Sincronizzazione completata! %s", counts)
        return counts
    finally:
        db.close()
