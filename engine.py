import html
import json
import math
from database import Match, TeamStat, InternalTeamStat, Prediction
from fetchers import normalize_team_key, get_football_team_scorers, get_basketball_team_players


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


def _find_ext_stat(db, sport: str, league_code: str, team_name: str) -> TeamStat | None:
    t_key = normalize_team_key(team_name)
    rows = db.query(TeamStat).filter_by(sport=sport, league_code=league_code).all()
    for r in rows:
        rk = normalize_team_key(r.team_name)
        if t_key == rk or t_key[:5] in rk or rk[:5] in t_key:
            return r
    return None


def _find_int_stat(db, sport: str, team_name: str) -> InternalTeamStat | None:
    t_key = normalize_team_key(team_name)
    exact = db.query(InternalTeamStat).filter_by(sport=sport, team_key=t_key).first()
    if exact:
        return exact
    for r in db.query(InternalTeamStat).filter_by(sport=sport).all():
        if t_key[:5] in r.team_key or r.team_key[:5] in t_key:
            return r
    return None


def _blend_stats(ext: TeamStat | None, internal: InternalTeamStat | None, def_gf: float, def_ga: float) -> tuple[float, float, str, float]:
    """
    Motore Ibrido: fonde statistiche ESTERNE e INTERNE (archivio bot).
    Più partite registra il bot (n), più aumenta il peso interno: w = min(0.70, n / (n + 5)).
    """
    ext_gf = ext.points_for_avg if (ext and ext.points_for_avg > 0) else def_gf
    ext_ga = ext.points_against_avg if (ext and ext.points_against_avg > 0) else def_ga

    if internal and internal.games_played > 0:
        n = internal.games_played
        w_int = min(0.70, n / (n + 5.0)) if ext else 1.0
        gf = (internal.gf_avg * w_int) + (ext_gf * (1.0 - w_int))
        ga = (internal.ga_avg * w_int) + (ext_ga * (1.0 - w_int))
        form = internal.recent_form
        return round(gf, 2), round(ga, 2), form, w_int

    return round(ext_gf, 2), round(ext_ga, 2), "", 0.0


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


def _football_lambdas(db, match: Match):
    h_ext = _find_ext_stat(db, "football", match.league_code, match.home_team)
    a_ext = _find_ext_stat(db, "football", match.league_code, match.away_team)
    h_int = _find_int_stat(db, "football", match.home_team)
    a_int = _find_int_stat(db, "football", match.away_team)

    h_gf, h_ga, h_form_int, h_w = _blend_stats(h_ext, h_int, 1.45, 1.15)
    a_gf, a_ga, a_form_int, a_w = _blend_stats(a_ext, a_int, 1.20, 1.35)

    h_form = h_form_int or match.home_form
    a_form = a_form_int or match.away_form

    lam_h = ((h_gf + a_ga) / 2.0) * 1.10 * _form_bonus(h_form)
    lam_a = ((a_gf + h_ga) / 2.0) * 0.92 * _form_bonus(a_form)
    return lam_h, lam_a, h_gf, h_ga, a_gf, a_ga, h_form, a_form, h_int, a_int, h_w, a_w


def analyze_football(db, match: Match) -> dict:
    lam_h, lam_a, h_gf, h_ga, a_gf, a_ga, h_form, a_form, h_int, a_int, h_w, a_w = _football_lambdas(db, match)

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
    n_h = h_int.games_played if h_int else 0
    n_a = a_int.games_played if a_int else 0
    blend_lbl = f"🧠 <b>Motore Ibrido:</b> Archivio interno <code>{n_h}</code> vs <code>{n_a}</code> gare"
    form_line = f"\n🔥 <b>Forma:</b> <code>{h_form or '-'}</code> vs <code>{a_form or '-'}</code>" if (h_form or a_form) else ""

    summary = (
        f"📊 <b>Gol Attesi (Poisson):</b> {h_esc} <code>{lam_h:.2f}</code> - <code>{lam_a:.2f}</code> {a_esc}\n"
        f"📈 <b>Medie Ibride:</b> Casa <code>{h_gf:.2f}</code>/<code>{h_ga:.2f}</code> | Trasf. <code>{a_gf:.2f}</code>/<code>{a_ga:.2f}</code>\n"
        f"{blend_lbl}{form_line}"
    )
    edge = max(abs(p_home - p_away), abs(p_o25 - 0.5))
    return {"picks": picks, "summary": summary, "edge_score": edge}


def analyze_football_scorers(db, match: Match) -> str:
    """Sezione dedicata Probabili Marcatori (Football-Data + Archivio Interno + Rosa Reale TheSportsDB)."""
    lam_h, lam_a, *_ = _football_lambdas(db, match)

    h_players = get_football_team_scorers(db, match.league_code, match.home_team, match.home_team_id)
    a_players = get_football_team_scorers(db, match.league_code, match.away_team, match.away_team_id)

    def _format_team(team_name: str, players: list[dict], team_lam: float) -> list[str]:
        block = [f"\n👕 <b>{html.escape(team_name)}</b> (Gol attesi: <code>{team_lam:.2f}</code>)"]
        if not players:
            block.append("   <i>Nessun giocatore trovato nei feed gratuiti per questa squadra.</i>")
            return block

        total_g = sum(p["ext_goals"] + p["int_goals"] for p in players)
        scored_list = []
        for idx, p in enumerate(players):
            g_tot = p["ext_goals"] + p["int_goals"]
            pos_l = p["pos"].lower()
            if total_g > 0 and g_tot > 0:
                share = (g_tot / total_g) * 0.80
            elif any(w in pos_l for w in ("forward", "striker", "centre-forward")):
                share = max(0.14, 0.28 - idx * 0.03)
            elif any(w in pos_l for w in ("wing", "attack")):
                share = max(0.11, 0.20 - idx * 0.02)
            else:
                share = 0.10

            lam_p = min(1.15, team_lam * share)
            prob_score = 1.0 - math.exp(-lam_p)
            fair_q = round(max(1.35, (1.0 / max(prob_score, 0.05)) * 0.92), 2)
            scored_list.append((prob_score, fair_q, p))

        scored_list.sort(key=lambda x: x[0], reverse=True)
        for prob_score, fair_q, p in scored_list[:4]:
            g_info = []
            if p["ext_goals"] > 0:
                g_info.append(f"{p['ext_goals']}G est.")
            if p["int_goals"] > 0:
                g_info.append(f"{p['int_goals']}G bot")
            tag = " / ".join(g_info) if g_info else p["pos"][:14]
            block.append(
                f"   ⚽ <b>{html.escape(p['name'])}</b> ({html.escape(tag)}) — Prob: <b>{prob_score*100:.0f}%</b> | Fair: <code>{fair_q:.2f}</code>"
            )
        return block

    lines = [
        "🎯 <b>PROBABILI MARCATORI</b>",
        f"🆚 {html.escape(match.home_team)} vs {html.escape(match.away_team)}",
    ]
    lines.extend(_format_team(match.home_team, h_players, lam_h))
    lines.extend(_format_team(match.away_team, a_players, lam_a))
    lines.append("\n<i>Fonti combinate: Capocannonieri esterni + Archivio gol del bot + Ruolo rosa reale (Poisson).</i>")
    return "\n".join(lines)


def analyze_basketball(db, match: Match) -> dict:
    is_nba = match.league_code == "nba"
    def_pts = 112.0 if is_nba else 81.0

    h_ext = _find_ext_stat(db, "basketball", match.league_code, match.home_team)
    a_ext = _find_ext_stat(db, "basketball", match.league_code, match.away_team)
    h_int = _find_int_stat(db, "basketball", match.home_team)
    a_int = _find_int_stat(db, "basketball", match.away_team)

    h_pf, h_pa, h_form, _ = _blend_stats(h_ext, h_int, def_pts, def_pts)
    a_pf, a_pa, a_form, _ = _blend_stats(a_ext, a_int, def_pts - 1.5, def_pts)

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
    n_h = h_int.games_played if h_int else 0
    n_a = a_int.games_played if a_int else 0
    b2b_notes = []
    if match.home_b2b:
        b2b_notes.append(f"⚠️ <b>{html.escape(match.home_team)}</b> in Back-to-Back")
    if match.away_b2b:
        b2b_notes.append(f"⚠️ <b>{html.escape(match.away_team)}</b> in Back-to-Back")
    b2b_txt = ("\n" + "\n".join(b2b_notes)) if b2b_notes else ""

    summary = (
        f"📊 <b>Proiezione Punti:</b> {html.escape(match.home_team)} <code>{proj_h:.1f}</code> - <code>{proj_a:.1f}</code> {html.escape(match.away_team)} (Tot: <code>{proj_total:.1f}</code>)\n"
        f"📈 <b>Medie Ibride:</b> Casa <code>{h_pf:.1f}</code>/<code>{h_pa:.1f}</code> | Trasf. <code>{a_pf:.1f}</code>/<code>{a_pa:.1f}</code>\n"
        f"🧠 <b>Archivio Interno:</b> <code>{n_h}</code> vs <code>{n_a}</code> gare | Forma: <code>{h_form or '-'}</code> vs <code>{a_form or '-'}</code>{b2b_txt}"
    )
    return {"picks": picks, "summary": summary, "edge_score": abs(p_home - 0.5)}


def analyze_basketball_players(db, match: Match) -> str:
    """Proiezioni Punti, Rimbalzi e Stoppate basate su rosa reale, ruolo e ritmo atteso della squadra."""
    is_nba = match.league_code == "nba"
    base_team_pts = 112.0 if is_nba else 81.0

    h_int = _find_int_stat(db, "basketball", match.home_team)
    a_int = _find_int_stat(db, "basketball", match.away_team)
    h_pts_team = h_int.gf_avg if (h_int and h_int.games_played > 0) else base_team_pts
    a_pts_team = a_int.gf_avg if (a_int and a_int.games_played > 0) else base_team_pts

    h_players = get_basketball_team_players(db, match.league_code, match.home_team, match.home_team_id)
    a_players = get_basketball_team_players(db, match.league_code, match.away_team, match.away_team_id)

    # Quote di produzione per ruolo rispetto ai punti di squadra
    role_profile = {
        "PG": (0.19, 4.4, 0.3),
        "SG": (0.20, 4.2, 0.4),
        "SF": (0.18, 5.8, 0.6),
        "PF": (0.17, 7.6, 1.0),
        "C":  (0.16, 9.8, 1.5),
        "G/F": (0.16, 4.8, 0.5),
    }

    def _format_team(team_name: str, players: list[dict], team_pts: float, is_b2b: bool) -> list[str]:
        block = [f"\n🏀 <b>{html.escape(team_name)}</b> (Ritmo squadra: <code>{team_pts:.1f} pt</code>)"]
        if not players:
            block.append("   <i>Rosa non trovata nei feed gratuiti per questa squadra.</i>")
            return block
        mult = 0.94 if is_b2b else 1.0
        for idx, p in enumerate(players[:4]):
            pts_share, reb_base, blk_base = role_profile.get(p["pos"], (0.16, 4.8, 0.5))
            # Scala leggermente per gerarchia rosa (1°/2° giocatore più minutaggio)
            star_boost = max(0.85, 1.12 - idx * 0.08)
            scale_league = 1.0 if is_nba else 0.74
            proj_pts = round(team_pts * pts_share * star_boost * mult, 1)
            proj_reb = round(reb_base * scale_league * star_boost, 1)
            proj_blk = round(blk_base * scale_league, 2)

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
        "🏀 <b>PROIEZIONI GIOCATORI (Punti · Rimbalzi · Stoppate)</b>",
        f"🆚 {html.escape(match.home_team)} vs {html.escape(match.away_team)}",
    ]
    lines.extend(_format_team(match.home_team, h_players, h_pts_team, match.home_b2b))
    lines.extend(_format_team(match.away_team, a_players, a_pts_team, match.away_b2b))
    lines.append("\n<i>Stime calcolate su rosa reale, ruolo, ritmo offensivo della squadra (archivio bot) e fattore Back-to-Back.</i>")
    return "\n".join(lines)


def analyze_tennis(db, match: Match) -> dict:
    r1 = match.home_rank or 100
    r2 = match.away_rank or 100
    p1_int = _find_int_stat(db, "tennis", match.home_team)
    p2_int = _find_int_stat(db, "tennis", match.away_team)

    rank_diff = math.log(max(r2, 1) + 1) - math.log(max(r1, 1) + 1)
    # Bonus forma interna se il bot ha registrato vittorie recenti
    wr1 = (p1_int.wins / p1_int.games_played) if (p1_int and p1_int.games_played > 0) else 0.5
    wr2 = (p2_int.wins / p2_int.games_played) if (p2_int and p2_int.games_played > 0) else 0.5
    p1 = 1.0 / (1.0 + math.exp(-(rank_diff * 1.15 + (wr1 - wr2) * 1.2)))
    p2 = 1.0 - p1

    fav_name = match.home_team if p1 >= p2 else match.away_team
    dog_name = match.away_team if p1 >= p2 else match.home_team
    fav_code = "HOME_WIN" if p1 >= p2 else "AWAY_WIN"
    dog_code = "AWAY_WIN" if p1 >= p2 else "HOME_WIN"
    fav_20_code = "TENNIS_2_0_HOME" if p1 >= p2 else "TENNIS_2_0_AWAY"
    fav_p = max(p1, p2)

    odds_dict = json.loads(match.odds_json or "{}")
    candidates = [
        {"market": f"Vittoria {fav_name}", "code": fav_code, "prob": fav_p, "keys": [f"h2h_{fav_name}"]},
        {"market": f"Vince almeno 1 set: {fav_name}", "code": fav_code, "prob": min(0.88, fav_p + 0.14), "keys": []},
        {"market": "Match equilibrato (Over 21.5 Game)", "code": "TENNIS_OVER_21_5", "prob": round(0.72 - abs(p1 - p2) * 0.45, 3), "keys": []},
        {"market": f"Set Betting 2-0 {fav_name}", "code": fav_20_code, "prob": round(min(0.65, fav_p * 0.68), 3), "keys": []},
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


def format_match_stats_comparison(db, match: Match) -> str:
    """Scheda consultabile che mostra nel dettaglio le Statistiche ESTERNE vs INTERNE (Archivio Bot) per il match."""
    lines = [
        "📊 <b>CONFRONTO STATISTICHE (Esterne vs Interne)</b>",
        f"🆚 <b>{html.escape(match.home_team)}</b> vs <b>{html.escape(match.away_team)}</b>\n",
    ]
    for side_lbl, t_name in (("🏠 CASA", match.home_team), ("✈️ TRASFERTA", match.away_team)):
        ext = _find_ext_stat(db, match.sport, match.league_code, t_name)
        internal = _find_int_stat(db, match.sport, t_name)
        lines.append(f"{side_lbl}: <b>{html.escape(t_name)}</b>")

        if ext and ext.games_played > 0:
            lines.append(
                f"  🌐 <i>Esterne:</i> Pos <code>#{ext.rank or '-'}</code> | {ext.games_played}G ({ext.wins}V-{ext.draws}P-{ext.losses}S) | "
                f"Media <code>{ext.points_for_avg:.2f}</code> fatti / <code>{ext.points_against_avg:.2f}</code> subiti"
            )
        else:
            lines.append("  🌐 <i>Esterne:</i> non presenti nei feed esterni per questa lega.")

        if internal and internal.games_played > 0:
            extra = f" | O2.5: <code>{internal.over_25_pct:.0f}%</code> | Gol: <code>{internal.btts_pct:.0f}%</code>" if match.sport == "football" else ""
            lines.append(
                f"  🧠 <i>Interne (Bot):</i> {internal.games_played}G ({internal.wins}V-{internal.draws}P-{internal.losses}S) | "
                f"Media <code>{internal.gf_avg:.2f}</code>/<code>{internal.ga_avg:.2f}</code> | Forma: <code>{internal.recent_form or '-'}</code>{extra}"
            )
        else:
            lines.append("  🧠 <i>Interne (Bot):</i> ancora 0 partite concluse registrate in archivio.")
        lines.append("")

    return "\n".join(lines)


def analyze_match(db, match: Match, save_predictions: bool = True) -> dict:
    if match.sport == "football":
        result = analyze_football(db, match)
    elif match.sport == "basketball":
        result = analyze_basketball(db, match)
    else:
        result = analyze_tennis(db, match)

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
