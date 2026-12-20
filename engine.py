import html
import json
import math
from database import Match, TeamStat, Prediction
from fetchers import get_football_team_scorers, get_basketball_team_players


def _poisson(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam ** k)) / math.factorial(k)


def _form_bonus(form_str: str) -> float:
    if not form_str:
        return 1.0
    pts = sum(3 if c == "W" else (1 if c == "D" else 0) for c in form_str[-5:].upper())
    max_pts = len(form_str[-5:]) * 3
    ratio = pts / max_pts if max_pts > 0 else 0.5
    return 0.90 + (ratio * 0.20)


def _check_value(prob: float, odds_dict: dict, lookup_keys: list[str]) -> tuple[float, bool, float]:
    real_odds = None
    for k in lookup_keys:
        if k in odds_dict and odds_dict[k] > 1.01:
            real_odds = float(odds_dict[k])
            break

    if real_odds:
        ev = round((prob * real_odds) - 1.0, 3)
        return round(real_odds, 2), (prob * real_odds) > 1.05, ev

    fair_odds = round(max(1.08, (1.0 / max(prob, 0.05)) * 0.95), 2)
    return fair_odds, False, 0.0


def _pick_three_tiers(candidates: list[dict]) -> dict:
    easy = [c for c in candidates if c["prob"] >= 0.70]
    medium = [c for c in candidates if 0.50 <= c["prob"] < 0.70]
    hard = [c for c in candidates if 0.25 <= c["prob"] < 0.50]

    sorter = lambda x: (1 if x["is_value"] else 0, x["prob"])
    best_easy = sorted(easy, key=sorter, reverse=True)[0] if easy else sorted(candidates, key=lambda x: x["prob"], reverse=True)[0]
    best_med = sorted(medium, key=sorter, reverse=True)[0] if medium else sorted(candidates, key=lambda x: abs(x["prob"] - 0.60))[0]
    best_hard = sorted(hard, key=sorter, reverse=True)[0] if hard else sorted(candidates, key=lambda x: abs(x["prob"] - 0.36))[0]
    return {"easy": best_easy, "medium": best_med, "hard": best_hard}


def _football_lambdas(match: Match, h_stat: TeamStat | None, a_stat: TeamStat | None):
    h_gf = h_stat.points_for_avg if (h_stat and h_stat.points_for_avg > 0) else 1.45
    h_ga = h_stat.points_against_avg if (h_stat and h_stat.points_against_avg > 0) else 1.15
    a_gf = a_stat.points_for_avg if (a_stat and a_stat.points_for_avg > 0) else 1.20
    a_ga = a_stat.points_against_avg if (a_stat and a_stat.points_against_avg > 0) else 1.35

    lam_h = ((h_gf + a_ga) / 2.0) * 1.10 * _form_bonus(match.home_form)
    lam_a = ((a_gf + h_ga) / 2.0) * 0.92 * _form_bonus(match.away_form)
    return lam_h, lam_a, h_gf, h_ga, a_gf, a_ga


def analyze_football(match: Match, h_stat: TeamStat | None, a_stat: TeamStat | None) -> dict:
    lam_h, lam_a, h_gf, h_ga, a_gf, a_ga = _football_lambdas(match, h_stat, a_stat)

    p_home = p_draw = p_away = p_o15 = p_o25 = p_btts = p_1_o25 = p_2_o25 = 0.0
    for i in range(7):
        for j in range(7):
            p = _poisson(i, lam_h) * _poisson(j, lam_a)
            if i > j:
                p_home += p
            elif i == j:
                p_draw += p
            else:
                p_away += p
            if i + j >= 2:
                p_o15 += p
            if i + j >= 3:
                p_o25 += p
            if i > 0 and j > 0:
                p_btts += p
            if i > j and (i + j) >= 3:
                p_1_o25 += p
            if j > i and (i + j) >= 3:
                p_2_o25 += p

    odds_dict = json.loads(match.odds_json or "{}")
    candidates = [
        {"market": f"Doppia Chance 1X ({match.home_team})", "code": "DC_1X", "prob": p_home + p_draw, "keys": []},
        {"market": f"Doppia Chance X2 ({match.away_team})", "code": "DC_X2", "prob": p_away + p_draw, "keys": []},
        {"market": "Over 1.5 Gol", "code": "OVER_1_5", "prob": p_o15, "keys": ["totals_Over_1.5"]},
        {"market": "Over 2.5 Gol", "code": "OVER_2_5", "prob": p_o25, "keys": ["totals_Over_2.5"]},
        {"market": "Under 2.5 Gol", "code": "UNDER_2_5", "prob": 1.0 - p_o25, "keys": ["totals_Under_2.5"]},
        {"market": "Gol (Entrambe Segnano)", "code": "BTTS_YES", "prob": p_btts, "keys": []},
        {"market": f"Vittoria 1 ({match.home_team})", "code": "HOME_WIN", "prob": p_home, "keys": [f"h2h_{match.home_team}"]},
        {"market": f"Vittoria 2 ({match.away_team})", "code": "AWAY_WIN", "prob": p_away, "keys": [f"h2h_{match.away_team}"]},
        {"market": "Combo 1 + Over 2.5", "code": "COMBO_1_O25", "prob": p_1_o25, "keys": []},
        {"market": "Combo 2 + Over 2.5", "code": "COMBO_2_O25", "prob": p_2_o25, "keys": []},
    ]
    for c in candidates:
        c["odds"], c["is_value"], c["ev"] = _check_value(c["prob"], odds_dict, c["keys"])

    picks = _pick_three_tiers(candidates)
    h_esc, a_esc = html.escape(match.home_team), html.escape(match.away_team)
    summary = (
        f"📊 <b>Gol Attesi (Poisson):</b> {h_esc} <code>{lam_h:.2f}</code> - <code>{lam_a:.2f}</code> {a_esc}\n"
        f"📈 <b>Medie Stagionali:</b> Casa <code>{h_gf:.2f}</code>/<code>{h_ga:.2f}</code> | Trasf. <code>{a_gf:.2f}</code>/<code>{a_ga:.2f}</code>"
    )
    edge = max(abs(p_home - p_away), abs(p_o25 - 0.5))
    return {"picks": picks, "summary": summary, "edge_score": edge}


def analyze_football_scorers(db, match: Match) -> str:
    """Sezione dedicata Probabili Marcatori: incrocia gol attesi squadra (Poisson) con stats rosa."""
    h_stat = db.query(TeamStat).filter_by(sport="football", league_code=match.league_code, team_name=match.home_team).first()
    a_stat = db.query(TeamStat).filter_by(sport="football", league_code=match.league_code, team_name=match.away_team).first()
    lam_h, lam_a, _, _, _, _ = _football_lambdas(match, h_stat, a_stat)

    h_players = get_football_team_scorers(db, match.league_code, match.home_team_id)
    a_players = get_football_team_scorers(db, match.league_code, match.away_team_id)

    def _format_team_scorers(team_name: str, players: list[dict], team_lam: float) -> list[str]:
        block = [f"\n👕 <b>{html.escape(team_name)}</b> (Gol attesi: <code>{team_lam:.2f}</code>)"]
        if not players:
            block.append("   <i>Statistiche rosa non disponibili per questa competizione.</i>")
            return block

        total_g = sum(p["goals"] for p in players)
        scored_list = []
        for p in players:
            if total_g > 0 and p["goals"] > 0:
                share = (p["goals"] / total_g) * 0.85  # 85% dei gol concentrati sui top 8
            elif p["pos"] in ("F", "FW", "ST", "CF"):
                share = 0.22
            else:
                share = 0.10

            # Probabilità di segnare almeno 1 gol: P(X >= 1) = 1 - e^(-lambda_giocatore)
            lam_p = min(1.1, team_lam * share)
            prob_score = 1.0 - math.exp(-lam_p)
            fair_q = round(max(1.30, (1.0 / max(prob_score, 0.05)) * 0.92), 2)
            scored_list.append((prob_score, fair_q, p))

        scored_list.sort(key=lambda x: x[0], reverse=True)
        for prob_score, fair_q, p in scored_list[:4]:
            stats_lbl = f"{p['goals']}G/{p['apps']}P" if p["apps"] > 0 else p["pos"]
            block.append(
                f"   ⚽ <b>{html.escape(p['name'])}</b> ({stats_lbl}) — Prob: <b>{prob_score*100:.0f}%</b> | Quota fair: <code>{fair_q:.2f}</code>"
            )
        return block

    lines = [
        f"🎯 <b>PROBABILI MARCATORI</b>",
        f"🆚 {html.escape(match.home_team)} vs {html.escape(match.away_team)}",
    ]
    lines.extend(_format_team_scorers(match.home_team, h_players, lam_h))
    lines.extend(_format_team_scorers(match.away_team, a_players, lam_a))
    lines.append("\n<i>Calcolo basato su quota gol stagionale del giocatore incrociata con i gol attesi (Poisson) del match.</i>")
    return "\n".join(lines)


def analyze_basketball(match: Match, h_stat: TeamStat | None, a_stat: TeamStat | None) -> dict:
    is_nba = match.league_code == "nba"
    def_pts = 112.0 if is_nba else 81.0

    h_pf = h_stat.points_for_avg if (h_stat and h_stat.points_for_avg > 0) else def_pts
    h_pa = h_stat.points_against_avg if (h_stat and h_stat.points_against_avg > 0) else def_pts
    a_pf = a_stat.points_for_avg if (a_stat and a_stat.points_for_avg > 0) else def_pts - 1.5
    a_pa = a_stat.points_against_avg if (a_stat and a_stat.points_against_avg > 0) else def_pts

    proj_h = ((h_pf + a_pa) / 2.0) + 2.8 - (3.5 if match.home_b2b else 0.0)
    proj_a = ((a_pf + h_pa) / 2.0) - (3.5 if match.away_b2b else 0.0)
    diff = proj_h - proj_a
    proj_total = proj_h + proj_a

    p_home = 1.0 / (1.0 + math.exp(-diff / 6.5))
    p_away = 1.0 - p_home
    line_total = round(proj_total) - 0.5
    line_safe = round(proj_total - 8.5) + 0.5
    line_tight = round(proj_total + 4.5) + 0.5

    odds_dict = json.loads(match.odds_json or "{}")
    candidates = [
        {"market": f"Testa a Testa {match.home_team}", "code": "HOME_WIN", "prob": p_home, "keys": [f"h2h_{match.home_team}"]},
        {"market": f"Testa a Testa {match.away_team}", "code": "AWAY_WIN", "prob": p_away, "keys": [f"h2h_{match.away_team}"]},
        {"market": f"Over {line_safe} Punti Totali", "code": f"BASK_OVER_{line_safe}", "prob": 0.76, "keys": []},
        {"market": f"Over {line_total} Punti Totali", "code": f"BASK_OVER_{line_total}", "prob": 0.56, "keys": []},
        {"market": f"Over {line_tight} Punti (Ritmo Alto)", "code": f"BASK_OVER_{line_tight}", "prob": 0.37, "keys": []},
    ]
    for c in candidates:
        c["odds"], c["is_value"], c["ev"] = _check_value(c["prob"], odds_dict, c["keys"])

    picks = _pick_three_tiers(candidates)
    b2b_notes = []
    if match.home_b2b:
        b2b_notes.append(f"⚠️ <b>{html.escape(match.home_team)}</b> in Back-to-Back (malus applicato)")
    if match.away_b2b:
        b2b_notes.append(f"⚠️ <b>{html.escape(match.away_team)}</b> in Back-to-Back (malus applicato)")
    b2b_txt = ("\n" + "\n".join(b2b_notes)) if b2b_notes else ""

    summary = (
        f"📊 <b>Proiezione Punti:</b> {html.escape(match.home_team)} <code>{proj_h:.1f}</code> - <code>{proj_a:.1f}</code> {html.escape(match.away_team)} (Tot: <code>{proj_total:.1f}</code>)\n"
        f"📈 <b>Medie:</b> Casa <code>{h_pf:.1f}</code>/<code>{h_pa:.1f}</code> | Trasf. <code>{a_pf:.1f}</code>/<code>{a_pa:.1f}</code>{b2b_txt}"
    )
    return {"picks": picks, "summary": summary, "edge_score": abs(p_home - 0.5)}


def analyze_basketball_players(db, match: Match) -> str:
    """Sezione dedicata Giocatori Basket: proiezioni Punti, Rimbalzi e Stoppate per la partita."""
    h_stat = db.query(TeamStat).filter_by(sport="basketball", league_code=match.league_code, team_name=match.home_team).first()
    a_stat = db.query(TeamStat).filter_by(sport="basketball", league_code=match.league_code, team_name=match.away_team).first()

    # Fattore ritmo/difesa avversaria rispetto alla media NBA (112 pt)
    h_opp_def = (a_stat.points_against_avg / 112.0) if (a_stat and a_stat.points_against_avg > 0) else 1.0
    a_opp_def = (h_stat.points_against_avg / 112.0) if (h_stat and h_stat.points_against_avg > 0) else 1.0
    h_mult = h_opp_def * (0.94 if match.home_b2b else 1.02)
    a_mult = a_opp_def * (0.94 if match.away_b2b else 0.99)

    h_players = get_basketball_team_players(db, match.league_code, match.home_team_id)
    a_players = get_basketball_team_players(db, match.league_code, match.away_team_id)

    def _format_team_props(team_name: str, players: list[dict], mult: float) -> list[str]:
        block = [f"\n🏀 <b>{html.escape(team_name)}</b>"]
        if not players:
            block.append("   <i>Proiezioni dettagliate giocatori disponibili su NBA (per LBA/Europa consulta i leader nella scheda match).</i>")
            return block

        for p in players[:4]:
            proj_pts = round(p["ppg"] * mult, 1)
            proj_reb = round(p["rpg"] * (0.98 if mult < 1 else 1.02), 1)
            proj_blk = round(p["bpg"], 2)

            # Suggerimento linea prudente
            pts_line = max(4.5, math.floor(proj_pts - 2.0) + 0.5)
            reb_line = max(2.5, math.floor(proj_reb - 1.0) + 0.5)
            blk_tip = " | <b>Over 0.5 Stop.</b>" if proj_blk >= 0.85 else ""

            block.append(
                f"   ⭐ <b>{html.escape(p['name'])}</b> ({p['pos']})\n"
                f"      • Punti: <code>{proj_pts}</code> (Consiglio: <b>Over {pts_line}</b>)\n"
                f"      • Rimbalzi: <code>{proj_reb}</code> (Over {reb_line}) | Stoppate: <code>{proj_blk}</code>{blk_tip}"
            )
        return block

    lines = [
        f"🏀 <b>PROIEZIONI GIOCATORI (Punti · Rimbalzi · Stoppate)</b>",
        f"🆚 {html.escape(match.home_team)} vs {html.escape(match.away_team)}",
    ]
    lines.extend(_format_team_props(match.home_team, h_players, h_mult))
    lines.extend(_format_team_props(match.away_team, a_players, a_mult))
    lines.append("\n<i>Medie stagionali corrette per difesa avversaria e fattore stanchezza Back-to-Back.</i>")
    return "\n".join(lines)


def analyze_tennis(match: Match) -> dict:
    r1 = match.home_rank or 100
    r2 = match.away_rank or 100

    rank_diff = math.log(max(r2, 1) + 1) - math.log(max(r1, 1) + 1)
    p1 = 1.0 / (1.0 + math.exp(-rank_diff * 1.15))
    p2 = 1.0 - p1

    fav_name = match.home_team if p1 >= p2 else match.away_team
    dog_name = match.away_team if p1 >= p2 else match.home_team
    fav_code = "HOME_WIN" if p1 >= p2 else "AWAY_WIN"
    dog_code = "AWAY_WIN" if p1 >= p2 else "HOME_WIN"
    fav_20_code = "TENNIS_2_0_HOME" if p1 >= p2 else "TENNIS_2_0_AWAY"
    fav_p = max(p1, p2)

    p_2_0 = round(min(0.65, fav_p * 0.68), 3)
    p_over_games = round(0.72 - abs(p1 - p2) * 0.45, 3)

    odds_dict = json.loads(match.odds_json or "{}")
    candidates = [
        {"market": f"Vittoria {fav_name}", "code": fav_code, "prob": fav_p, "keys": [f"h2h_{fav_name}"]},
        {"market": f"Vince almeno 1 set: {fav_name}", "code": fav_code, "prob": min(0.88, fav_p + 0.14), "keys": []},
        {"market": "Match equilibrato (Over 21.5 Game)", "code": "TENNIS_OVER_21_5", "prob": p_over_games, "keys": []},
        {"market": f"Set Betting 2-0 {fav_name}", "code": fav_20_code, "prob": p_2_0, "keys": []},
        {"market": f"Sorpresa {dog_name}", "code": dog_code, "prob": min(p1, p2), "keys": []},
    ]
    for c in candidates:
        c["odds"], c["is_value"], c["ev"] = _check_value(c["prob"], odds_dict, c["keys"])

    picks = _pick_three_tiers(candidates)
    slam_tag = " 🏆 <b>GRAND SLAM</b>" if match.is_slam else ""
    summary = (
        f"🎾 <b>Superficie:</b> <code>{match.surface or 'Hard'}</code>{slam_tag}\n"
        f"🏅 <b>Ranking:</b> {html.escape(match.home_team)} (<code>#{r1}</code>) vs {html.escape(match.away_team)} (<code>#{r2}</code>)"
    )
    return {"picks": picks, "summary": summary, "edge_score": abs(p1 - 0.5)}


def analyze_match(db, match: Match, save_predictions: bool = True) -> dict:
    if match.sport == "football":
        h_stat = db.query(TeamStat).filter_by(sport="football", league_code=match.league_code, team_name=match.home_team).first()
        a_stat = db.query(TeamStat).filter_by(sport="football", league_code=match.league_code, team_name=match.away_team).first()
        result = analyze_football(match, h_stat, a_stat)
    elif match.sport == "basketball":
        h_stat = db.query(TeamStat).filter_by(sport="basketball", league_code=match.league_code, team_name=match.home_team).first()
        a_stat = db.query(TeamStat).filter_by(sport="basketball", league_code=match.league_code, team_name=match.away_team).first()
        result = analyze_basketball(match, h_stat, a_stat)
    else:
        result = analyze_tennis(match)

    if save_predictions and match.status == "SCHEDULED":
        for tier in ("easy", "medium", "hard"):
            pick = result["picks"][tier]
            existing = db.query(Prediction).filter_by(match_id=match.id, tier=tier).first()
            if not existing:
                db.add(Prediction(
                    match_id=match.id,
                    sport=match.sport,
                    tier=tier,
                    market=pick["market"],
                    selection_code=pick["code"],
                    probability=round(pick["prob"], 3),
                    odds=pick["odds"],
                    is_value=pick["is_value"],
                    ev=pick["ev"],
                ))
        db.commit()

    return result
