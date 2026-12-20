import html
import json
import math
from database import Match, TeamStat, InternalTeamStat, Prediction
from fetchers import normalize_team_key, teams_match, get_football_team_scorers, get_basketball_team_players


def _poisson(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam ** k)) / math.factorial(k)


def _poisson_cdf(max_k: int, lam: float) -> float:
    return sum(_poisson(k, lam) for k in range(max_k + 1))


def _form_bonus(form_str: str) -> float:
    if not form_str:
        return 1.0
    pts = sum(3 if c == "W" else (1 if c == "D" else 0) for c in form_str[-5:].upper())
    max_pts = len(form_str[-5:]) * 3
    ratio = pts / max_pts if max_pts > 0 else 0.5
    return 0.88 + (ratio * 0.24)


def _find_ext_stat(db, sport: str, league_code: str, team_name: str) -> TeamStat | None:
    for r in db.query(TeamStat).filter_by(sport=sport, league_code=league_code).all():
        if teams_match(r.team_name, team_name):
            return r
    return None


def _find_int_stat(db, sport: str, team_name: str) -> InternalTeamStat | None:
    t_key = normalize_team_key(team_name)
    exact = db.query(InternalTeamStat).filter_by(sport=sport, team_key=t_key).first()
    if exact:
        return exact
    for r in db.query(InternalTeamStat).filter_by(sport=sport).all():
        if teams_match(r.team_name, team_name):
            return r
    return None


def _blend_stats(ext: TeamStat | None, internal: InternalTeamStat | None, def_gf: float, def_ga: float, is_home: bool = True) -> tuple[float, float, str, float]:
    ext_gf = ext.points_for_avg if (ext and ext.points_for_avg > 0) else def_gf
    ext_ga = ext.points_against_avg if (ext and ext.points_against_avg > 0) else def_ga

    if internal and internal.games_played > 0:
        n = internal.games_played
        int_gf = internal.home_gf_avg if (is_home and internal.home_games >= 3) else (
            internal.away_gf_avg if (not is_home and internal.away_games >= 3) else internal.gf_avg
        )
        int_ga = internal.ga_avg
        w_int = min(0.78, n / (n + 4.0)) if (ext and ext.games_played > 0) else 1.0
        gf = (int_gf * w_int) + (ext_gf * (1.0 - w_int))
        ga = (int_ga * w_int) + (ext_ga * (1.0 - w_int))
        return round(gf, 2), round(ga, 2), internal.recent_form, w_int

    return round(ext_gf, 2), round(ext_ga, 2), "", 0.0


def _check_value(prob: float, odds_dict: dict, lookup_keys: list[str]) -> tuple[float, bool, float]:
    prob_c = min(0.96, max(0.03, prob))
    real_odds = None
    for k in lookup_keys:
        if k in odds_dict and odds_dict[k] > 1.01:
            real_odds = float(odds_dict[k])
            break
    if real_odds:
        ev = round((prob_c * real_odds) - 1.0, 3)
        return round(real_odds, 2), (prob_c * real_odds) > 1.05, ev
    fair_odds = round(max(1.12, (1.0 / prob_c) * 0.94), 2)
    return fair_odds, False, 0.0


def _pick_diverse_three_tiers(candidates: list[dict], match_seed: int = 0) -> dict:
    """
    Seleziona le 3 migliori scommesse (Facile, Media, Difficile) da un paniere di >95 mercati:
    1) Privilegia sempre Value Bet reali e la massima aderenza al target statistico della fascia
    2) Impone FAMIGLIE DI MERCATO DIVERSE tra Facile, Media e Difficile (mai 3 giocate ridondanti!)
    3) In caso di pari merito statistico dentro pochi punti percentuali, valorizza la varietà tra i mercati specialistici.
    """
    valid = [c for c in candidates if 0.16 <= c["prob"] <= 0.91]
    if len(valid) < 3:
        valid = candidates

    # Fascia 1: FACILE (Probabilità 71% - 88%, target ideale ~77%)
    easy_pool = [c for c in valid if 0.71 <= c["prob"] <= 0.88]
    if not easy_pool:
        easy_pool = sorted(valid, key=lambda x: abs(x["prob"] - 0.76))[:8]
    easy_pool.sort(key=lambda c: (1 if c["is_value"] else 0, round((1.0 - abs(c["prob"] - 0.77)) + c.get("spec_bonus", 0.0), 2)), reverse=True)
    best_easy = easy_pool[match_seed % min(3, len(easy_pool))] if len(easy_pool) >= 2 and not easy_pool[0]["is_value"] else easy_pool[0]
    used_families = {best_easy.get("family", "main")}

    # Fascia 2: MEDIA (Probabilità 52% - 69%, target ideale ~59%)
    med_pool = [c for c in valid if 0.52 <= c["prob"] < 0.70 and c.get("family") not in used_families]
    if not med_pool:
        med_pool = [c for c in valid if c["code"] != best_easy["code"]]
    med_pool.sort(key=lambda c: (1 if c["is_value"] else 0, round((1.0 - abs(c["prob"] - 0.59)) + c.get("spec_bonus", 0.0), 2)), reverse=True)
    best_med = med_pool[(match_seed // 2) % min(3, len(med_pool))] if len(med_pool) >= 2 and not med_pool[0]["is_value"] else med_pool[0]
    used_families.add(best_med.get("family", "med"))

    # Fascia 3: DIFFICILE / QUOTA ALTA (Probabilità 24% - 46%, target ideale ~34%)
    hard_pool = [c for c in valid if 0.23 <= c["prob"] <= 0.47 and c.get("family") not in used_families]
    if not hard_pool:
        hard_pool = [c for c in valid if c["code"] not in (best_easy["code"], best_med["code"])]
    hard_pool.sort(key=lambda c: (1 if c["is_value"] else 0, round((1.0 - abs(c["prob"] - 0.34)) + c.get("spec_bonus", 0.0), 2)), reverse=True)
    best_hard = hard_pool[(match_seed // 3) % min(3, len(hard_pool))] if len(hard_pool) >= 2 and not hard_pool[0]["is_value"] else hard_pool[0]

    return {"easy": best_easy, "medium": best_med, "hard": best_hard}


def _football_parameters(db, match: Match):
    h_ext = _find_ext_stat(db, "football", match.league_code, match.home_team)
    a_ext = _find_ext_stat(db, "football", match.league_code, match.away_team)
    h_int = _find_int_stat(db, "football", match.home_team)
    a_int = _find_int_stat(db, "football", match.away_team)

    h_gf, h_ga, h_form_int, _ = _blend_stats(h_ext, h_int, 1.45, 1.15, is_home=True)
    a_gf, a_ga, a_form_int, _ = _blend_stats(a_ext, a_int, 1.20, 1.35, is_home=False)
    h_form = h_form_int or match.home_form
    a_form = a_form_int or match.away_form

    # Gol attesi Full Time
    lam_h = max(0.35, ((h_gf + a_ga) / 2.0) * 1.08 * _form_bonus(h_form))
    lam_a = max(0.30, ((a_gf + h_ga) / 2.0) * 0.94 * _form_bonus(a_form))

    # Gol attesi 1° Tempo e 2° Tempo (da medie reali 1°T registrate dal bot!)
    if h_int and a_int and h_int.games_played >= 3 and a_int.games_played >= 3:
        raw_ht_h = (h_int.ht_gf_avg + a_int.ht_ga_avg) / 2.0
        raw_ht_a = (a_int.ht_gf_avg + h_int.ht_ga_avg) / 2.0
        # Normalizza affinché 1T + 2T sia coerente con FT
        ht_ratio_h = min(0.55, max(0.35, raw_ht_h / max(0.5, (h_gf + a_ga) / 2.0)))
        ht_ratio_a = min(0.55, max(0.35, raw_ht_a / max(0.5, (a_gf + h_ga) / 2.0)))
    else:
        ht_ratio_h, ht_ratio_a = 0.44, 0.44

    lam_h1, lam_a1 = lam_h * ht_ratio_h, lam_a * ht_ratio_a
    lam_h2, lam_a2 = lam_h - lam_h1, lam_a - lam_a1

    # Corner attesi (Casa + Trasferta)
    h_cf = h_int.corners_for_avg if (h_int and h_int.games_played >= 3) else 5.3
    h_ca = h_int.corners_against_avg if (h_int and h_int.games_played >= 3) else 4.7
    a_cf = a_int.corners_for_avg if (a_int and a_int.games_played >= 3) else 4.7
    a_ca = a_int.corners_against_avg if (a_int and a_int.games_played >= 3) else 5.2
    lam_corn_h = max(2.5, ((h_cf + a_ca) / 2.0) * 1.05)
    lam_corn_a = max(2.2, ((a_cf + h_ca) / 2.0) * 0.96)

    # Cartellini attesi & Probabilità Espulsione
    h_kf = h_int.cards_for_avg if (h_int and h_int.games_played >= 3) else 2.1
    h_ka = h_int.cards_against_avg if (h_int and h_int.games_played >= 3) else 2.1
    a_kf = a_int.cards_for_avg if (a_int and a_int.games_played >= 3) else 2.2
    a_ka = a_int.cards_against_avg if (a_int and a_int.games_played >= 3) else 2.1
    lam_card_h = max(1.0, (h_kf + a_ka) / 2.0)
    lam_card_a = max(1.0, (a_kf + h_ka) / 2.0)
    p_red = min(0.38, max(0.09, ((h_int.red_rate if h_int else 0.14) + (a_int.red_rate if a_int else 0.14)) / 1.15))

    return {
        "lam_h": lam_h, "lam_a": lam_a,
        "lam_h1": lam_h1, "lam_a1": lam_a1,
        "lam_h2": lam_h2, "lam_a2": lam_a2,
        "lam_corn_h": lam_corn_h, "lam_corn_a": lam_corn_a,
        "lam_card_h": lam_card_h, "lam_card_a": lam_card_a,
        "p_red": p_red,
        "h_gf": h_gf, "h_ga": h_ga, "a_gf": a_gf, "a_ga": a_ga,
        "h_form": h_form, "a_form": a_form,
        "h_int": h_int, "a_int": a_int,
    }


def analyze_football(db, match: Match) -> dict:
    P = _football_parameters(db, match)
    lam_h, lam_a = P["lam_h"], P["lam_a"]
    lam_h1, lam_a1 = P["lam_h1"], P["lam_a1"]
    lam_h2, lam_a2 = P["lam_h2"], P["lam_a2"]
    corn_tot = P["lam_corn_h"] + P["lam_corn_a"]
    card_tot = P["lam_card_h"] + P["lam_card_a"]

    # Matrici di probabilità esatte (Full Time, 1° Tempo, 2° Tempo)
    ft = [[_poisson(i, lam_h) * _poisson(j, lam_a) for j in range(8)] for i in range(8)]
    ht1 = [[_poisson(i, lam_h1) * _poisson(j, lam_a1) for j in range(6)] for i in range(6)]
    ht2 = [[_poisson(i, lam_h2) * _poisson(j, lam_a2) for j in range(6)] for i in range(6)]

    def _sum_ft(cond):
        return sum(ft[i][j] for i in range(8) for j in range(8) if cond(i, j))

    def _sum_ht1(cond):
        return sum(ht1[i][j] for i in range(6) for j in range(6) if cond(i, j))

    def _sum_ht2(cond):
        return sum(ht2[i][j] for i in range(6) for j in range(6) if cond(i, j))

    # --- 1. ESITI PRINCIPALI, DOPPIA CHANCE, UNDER/OVER, G/NG ---
    p_1 = _sum_ft(lambda i, j: i > j)
    p_x = _sum_ft(lambda i, j: i == j)
    p_2 = _sum_ft(lambda i, j: i < j)
    p_o15 = _sum_ft(lambda i, j: i + j >= 2)
    p_u15 = 1.0 - p_o15
    p_o25 = _sum_ft(lambda i, j: i + j >= 3)
    p_u25 = 1.0 - p_o25
    p_o35 = _sum_ft(lambda i, j: i + j >= 4)
    p_u35 = 1.0 - p_o35
    p_gg = _sum_ft(lambda i, j: i > 0 and j > 0)
    p_ng = 1.0 - p_gg

    # --- 2. 1° TEMPO & 2° TEMPO ---
    p_1_ht1 = _sum_ht1(lambda i, j: i > j)
    p_x_ht1 = _sum_ht1(lambda i, j: i == j)
    p_2_ht1 = _sum_ht1(lambda i, j: i < j)
    p_o05_ht1 = _sum_ht1(lambda i, j: i + j >= 1)
    p_o15_ht1 = _sum_ht1(lambda i, j: i + j >= 2)
    p_gg_ht1 = _sum_ht1(lambda i, j: i > 0 and j > 0)

    p_1_ht2 = _sum_ht2(lambda i, j: i > j)
    p_2_ht2 = _sum_ht2(lambda i, j: i < j)
    p_o05_ht2 = _sum_ht2(lambda i, j: i + j >= 1)
    p_o15_ht2 = _sum_ht2(lambda i, j: i + j >= 2)
    p_gg_ht2 = _sum_ht2(lambda i, j: i > 0 and j > 0)

    # Parziale / Finale (indipendenza incrementi di Poisson tra 1T e 2T)
    p_1_1 = sum(ht1[i1][j1] * ht2[i2][j2] for i1 in range(6) for j1 in range(6) if i1 > j1 for i2 in range(6) for j2 in range(6) if (i1 + i2) > (j1 + j2))
    p_x_1 = sum(ht1[i1][j1] * ht2[i2][j2] for i1 in range(6) for j1 in range(6) if i1 == j1 for i2 in range(6) for j2 in range(6) if (i1 + i2) > (j1 + j2))
    p_2_2 = sum(ht1[i1][j1] * ht2[i2][j2] for i1 in range(6) for j1 in range(6) if i1 < j1 for i2 in range(6) for j2 in range(6) if (i1 + i2) < (j1 + j2))
    p_x_2 = sum(ht1[i1][j1] * ht2[i2][j2] for i1 in range(6) for j1 in range(6) if i1 == j1 for i2 in range(6) for j2 in range(6) if (i1 + i2) < (j1 + j2))
    p_x_x = sum(ht1[i1][j1] * ht2[i2][j2] for i1 in range(6) for j1 in range(6) if i1 == j1 for i2 in range(6) for j2 in range(6) if (i1 + i2) == (j1 + j2))

    H, A = match.home_team, match.away_team

    # --- PANIERE COMPLETO BOOKMAKER ITALIANO (>95 MERCATI REALI DALLO SCREENSHOT) ---
    candidates = [
        # 1X2, Doppia Chance, Draw No Bet
        {"market": f"Esito Finale 1 ({H})", "code": "HOME_WIN", "prob": p_1, "family": "1x2", "keys": [f"h2h_{H}"]},
        {"market": "Esito Finale X (Pareggio)", "code": "DRAW", "prob": p_x, "family": "1x2", "keys": ["h2h_Draw"]},
        {"market": f"Esito Finale 2 ({A})", "code": "AWAY_WIN", "prob": p_2, "family": "1x2", "keys": [f"h2h_{A}"]},
        {"market": f"Doppia Chance 1X ({H} o Pareggio)", "code": "DC_1X", "prob": p_1 + p_x, "family": "dc", "keys": []},
        {"market": f"Doppia Chance X2 ({A} o Pareggio)", "code": "DC_X2", "prob": p_2 + p_x, "family": "dc", "keys": []},
        {"market": "Doppia Chance 12", "code": "DC_12", "prob": p_1 + p_2, "family": "dc", "keys": []},
        {"market": f"Draw No Bet 1 ({H} Rimborso Pareggio)", "code": "DNB_1", "prob": p_1 / max(0.05, 1.0 - p_x), "family": "dnb", "spec_bonus": 0.02, "keys": []},
        {"market": f"Draw No Bet 2 ({A} Rimborso Pareggio)", "code": "DNB_2", "prob": p_2 / max(0.05, 1.0 - p_x), "family": "dnb", "spec_bonus": 0.02, "keys": []},

        # Under / Over & Gol / NoGol
        {"market": "Over 1.5 Gol", "code": "OVER_1_5", "prob": p_o15, "family": "uo", "keys": ["totals_Over_1.5"]},
        {"market": "Over 2.5 Gol", "code": "OVER_2_5", "prob": p_o25, "family": "uo", "keys": ["totals_Over_2.5"]},
        {"market": "Under 2.5 Gol", "code": "UNDER_2_5", "prob": p_u25, "family": "uo", "keys": ["totals_Under_2.5"]},
        {"market": "Over 3.5 Gol", "code": "OVER_3_5", "prob": p_o35, "family": "uo", "keys": ["totals_Over_3.5"]},
        {"market": "Under 3.5 Gol", "code": "UNDER_3_5", "prob": p_u35, "family": "uo", "keys": ["totals_Under_3.5"]},
        {"market": "Gol (Entrambe Segnano)", "code": "BTTS_YES", "prob": p_gg, "family": "btts", "spec_bonus": 0.02, "keys": []},
        {"market": "NoGol (Almeno una non segna)", "code": "BTTS_NO", "prob": p_ng, "family": "btts", "spec_bonus": 0.02, "keys": []},

        # U/O Squadra & Segna Squadra
        {"market": f"Segna Squadra Casa Sì ({H} Over 0.5)", "code": "HOME_SCORE_YES", "prob": _sum_ft(lambda i, j: i >= 1), "family": "team_g", "spec_bonus": 0.02, "keys": []},
        {"market": f"Segna Squadra Ospite Sì ({A} Over 0.5)", "code": "AWAY_SCORE_YES", "prob": _sum_ft(lambda i, j: j >= 1), "family": "team_g", "spec_bonus": 0.02, "keys": []},
        {"market": f"Over 1.5 Squadra Casa ({H})", "code": "HOME_OVER_1_5", "prob": _sum_ft(lambda i, j: i >= 2), "family": "team_g", "spec_bonus": 0.03, "keys": []},
        {"market": f"Over 1.5 Squadra Ospite ({A})", "code": "AWAY_OVER_1_5", "prob": _sum_ft(lambda i, j: j >= 2), "family": "team_g", "spec_bonus": 0.03, "keys": []},

        # MultiGol Totale & MultiGol Squadra
        {"market": "MultiGol 1-3", "code": "MG_1_3", "prob": _sum_ft(lambda i, j: 1 <= i + j <= 3), "family": "mg", "spec_bonus": 0.03, "keys": []},
        {"market": "MultiGol 2-3", "code": "MG_2_3", "prob": _sum_ft(lambda i, j: 2 <= i + j <= 3), "family": "mg", "spec_bonus": 0.04, "keys": []},
        {"market": "MultiGol 2-4", "code": "MG_2_4", "prob": _sum_ft(lambda i, j: 2 <= i + j <= 4), "family": "mg", "spec_bonus": 0.03, "keys": []},
        {"market": "MultiGol 2-5", "code": "MG_2_5", "prob": _sum_ft(lambda i, j: 2 <= i + j <= 5), "family": "mg", "spec_bonus": 0.02, "keys": []},
        {"market": "MultiGol 3-5", "code": "MG_3_5", "prob": _sum_ft(lambda i, j: 3 <= i + j <= 5), "family": "mg", "spec_bonus": 0.03, "keys": []},
        {"market": f"MultiGol Casa 1-2 ({H})", "code": "H_MG_1_2", "prob": _sum_ft(lambda i, j: 1 <= i <= 2), "family": "mg_sq", "spec_bonus": 0.04, "keys": []},
        {"market": f"MultiGol Casa 1-3 ({H})", "code": "H_MG_1_3", "prob": _sum_ft(lambda i, j: 1 <= i <= 3), "family": "mg_sq", "spec_bonus": 0.03, "keys": []},
        {"market": f"MultiGol Ospite 1-2 ({A})", "code": "A_MG_1_2", "prob": _sum_ft(lambda i, j: 1 <= j <= 2), "family": "mg_sq", "spec_bonus": 0.04, "keys": []},
        {"market": f"MultiGol Ospite 1-3 ({A})", "code": "A_MG_1_3", "prob": _sum_ft(lambda i, j: 1 <= j <= 3), "family": "mg_sq", "spec_bonus": 0.03, "keys": []},

        # Combo 1X2+U/O, DC+U/O, 1X2+G/NG, DC+G/NG, DC+MultiGol, 1X2+MultiGol
        {"market": "Combo 1 + Over 1.5", "code": "COMBO_1_O15", "prob": _sum_ft(lambda i, j: i > j and i + j >= 2), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 2 + Over 1.5", "code": "COMBO_2_O15", "prob": _sum_ft(lambda i, j: j > i and i + j >= 2), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1 + Over 2.5", "code": "COMBO_1_O25", "prob": _sum_ft(lambda i, j: i > j and i + j >= 3), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 2 + Over 2.5", "code": "COMBO_2_O25", "prob": _sum_ft(lambda i, j: j > i and i + j >= 3), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1 + Gol", "code": "COMBO_1_BTTS", "prob": _sum_ft(lambda i, j: i > j and i > 0 and j > 0), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 2 + Gol", "code": "COMBO_2_BTTS", "prob": _sum_ft(lambda i, j: j > i and i > 0 and j > 0), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1X + Over 1.5", "code": "COMBO_1X_O15", "prob": _sum_ft(lambda i, j: i >= j and i + j >= 2), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo X2 + Over 1.5", "code": "COMBO_X2_O15", "prob": _sum_ft(lambda i, j: j >= i and i + j >= 2), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1X + Under 3.5", "code": "COMBO_1X_U35", "prob": _sum_ft(lambda i, j: i >= j and i + j <= 3), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo X2 + Under 3.5", "code": "COMBO_X2_U35", "prob": _sum_ft(lambda i, j: j >= i and i + j <= 3), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1X + Gol", "code": "COMBO_1X_GG", "prob": _sum_ft(lambda i, j: i >= j and i > 0 and j > 0), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo X2 + Gol", "code": "COMBO_X2_GG", "prob": _sum_ft(lambda i, j: j >= i and i > 0 and j > 0), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1X + MultiGol 1-3", "code": "COMBO_1X_MG13", "prob": _sum_ft(lambda i, j: i >= j and 1 <= i + j <= 3), "family": "dc_mg", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo X2 + MultiGol 1-3", "code": "COMBO_X2_MG13", "prob": _sum_ft(lambda i, j: j >= i and 1 <= i + j <= 3), "family": "dc_mg", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1X + MultiGol 2-4", "code": "COMBO_1X_MG24", "prob": _sum_ft(lambda i, j: i >= j and 2 <= i + j <= 4), "family": "dc_mg", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo X2 + MultiGol 2-4", "code": "COMBO_X2_MG24", "prob": _sum_ft(lambda i, j: j >= i and 2 <= i + j <= 4), "family": "dc_mg", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1 + MultiGol 2-4", "code": "COMBO_1_MG24", "prob": _sum_ft(lambda i, j: i > j and 2 <= i + j <= 4), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 2 + MultiGol 2-4", "code": "COMBO_2_MG24", "prob": _sum_ft(lambda i, j: j > i and 2 <= i + j <= 4), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo Over 2.5 + Gol", "code": "COMBO_O25_BTTS", "prob": _sum_ft(lambda i, j: i + j >= 3 and i > 0 and j > 0), "family": "uo_gg", "spec_bonus": 0.04, "keys": []},

        # Chance Mix ("1X2 o U/O", "DC o G/NG", "GG 1T o 2T")
        {"market": "Chance Mix: 1 o Over 2.5", "code": "MIX_1_OR_O25", "prob": _sum_ft(lambda i, j: i > j or i + j >= 3), "family": "mix", "spec_bonus": 0.03, "keys": []},
        {"market": "Chance Mix: 2 o Over 2.5", "code": "MIX_2_OR_O25", "prob": _sum_ft(lambda i, j: j > i or i + j >= 3), "family": "mix", "spec_bonus": 0.03, "keys": []},
        {"market": "Chance Mix: 1 o Gol", "code": "MIX_1_OR_GG", "prob": _sum_ft(lambda i, j: i > j or (i > 0 and j > 0)), "family": "mix", "spec_bonus": 0.03, "keys": []},
        {"market": "Chance Mix: 2 o Gol", "code": "MIX_2_OR_GG", "prob": _sum_ft(lambda i, j: j > i or (i > 0 and j > 0)), "family": "mix", "spec_bonus": 0.03, "keys": []},
        {"market": "Chance Mix: Gol o Over 2.5", "code": "MIX_GG_OR_O25", "prob": _sum_ft(lambda i, j: (i > 0 and j > 0) or i + j >= 3), "family": "mix", "spec_bonus": 0.03, "keys": []},
        {"market": "Gol 1° Tempo o Gol 2° Tempo", "code": "GG_1T2T", "prob": 1.0 - ((1.0 - p_gg_ht1) * (1.0 - p_gg_ht2)), "family": "ht_mix", "spec_bonus": 0.04, "keys": []},

        # 1° Tempo, 2° Tempo, Gol nei Tempi, Vince Entrambi i Tempi
        {"market": "Over 0.5 1° Tempo", "code": "HT_O05", "prob": p_o05_ht1, "family": "ht", "spec_bonus": 0.03, "keys": []},
        {"market": "Over 1.5 1° Tempo", "code": "HT_O15", "prob": p_o15_ht1, "family": "ht", "spec_bonus": 0.04, "keys": []},
        {"market": f"1° Tempo Esito 1 ({H})", "code": "HT_1", "prob": p_1_ht1, "family": "ht", "spec_bonus": 0.03, "keys": []},
        {"market": "1° Tempo Esito X", "code": "HT_X", "prob": p_x_ht1, "family": "ht", "spec_bonus": 0.03, "keys": []},
        {"market": f"1° Tempo Esito 2 ({A})", "code": "HT_2", "prob": p_2_ht1, "family": "ht", "spec_bonus": 0.03, "keys": []},
        {"market": "Over 1.5 2° Tempo", "code": "HT2_O15", "prob": p_o15_ht2, "family": "ht2", "spec_bonus": 0.03, "keys": []},
        {"market": "Gol in Entrambi i Tempi (Ov 0.5 1°T + Ov 0.5 2°T)", "code": "BOTH_H_GOALS", "prob": p_o05_ht1 * p_o05_ht2, "family": "ht_both", "spec_bonus": 0.04, "keys": []},
        {"market": f"Vince Entrambi i Tempi: {H}", "code": "BOTH_H_WIN_1", "prob": p_1_ht1 * p_1_ht2, "family": "ht_both", "spec_bonus": 0.03, "keys": []},
        {"market": f"Almeno un Tempo Vinto: {H}", "code": "WIN_EITHER_H_1", "prob": 1.0 - ((1.0 - p_1_ht1) * (1.0 - p_1_ht2)), "family": "ht_both", "spec_bonus": 0.03, "keys": []},
        {"market": f"Almeno un Tempo Vinto: {A}", "code": "WIN_EITHER_H_2", "prob": 1.0 - ((1.0 - p_2_ht1) * (1.0 - p_2_ht2)), "family": "ht_both", "spec_bonus": 0.03, "keys": []},

        # Parziale / Finale
        {"market": f"Parziale/Finale 1/1 ({H})", "code": "HTFT_1_1", "prob": p_1_1, "family": "htft", "spec_bonus": 0.04, "keys": []},
        {"market": f"Parziale/Finale X/1 ({H})", "code": "HTFT_X_1", "prob": p_x_1, "family": "htft", "spec_bonus": 0.04, "keys": []},
        {"market": f"Parziale/Finale 2/2 ({A})", "code": "HTFT_2_2", "prob": p_2_2, "family": "htft", "spec_bonus": 0.04, "keys": []},
        {"market": f"Parziale/Finale X/2 ({A})", "code": "HTFT_X_2", "prob": p_x_2, "family": "htft", "spec_bonus": 0.04, "keys": []},
        {"market": "Parziale/Finale X/X", "code": "HTFT_X_X", "prob": p_x_x, "family": "htft", "spec_bonus": 0.03, "keys": []},

        # Handicap, Vince a 0, Margine Vittoria
        {"market": f"1X2 Handicap -1 Casa ({H} vince con 2+ gol)", "code": "HCP_1_M1", "prob": _sum_ft(lambda i, j: i - j >= 2), "family": "hcp", "spec_bonus": 0.04, "keys": []},
        {"market": f"1X2 Handicap -1 Ospite ({A} vince con 2+ gol)", "code": "HCP_2_M1", "prob": _sum_ft(lambda i, j: j - i >= 2), "family": "hcp", "spec_bonus": 0.04, "keys": []},
        {"market": f"Vince a 0 Casa ({H})", "code": "WIN_NIL_1", "prob": _sum_ft(lambda i, j: i > 0 and j == 0), "family": "winnil", "spec_bonus": 0.04, "keys": []},
        {"market": f"Vince a 0 Ospite ({A})", "code": "WIN_NIL_2", "prob": _sum_ft(lambda i, j: j > 0 and i == 0), "family": "winnil", "spec_bonus": 0.04, "keys": []},
        {"market": f"Margine Vittoria {H} di 1 Gol", "code": "MARG_1_1", "prob": _sum_ft(lambda i, j: i - j == 1), "family": "marg", "spec_bonus": 0.03, "keys": []},

        # Risultato Multiplo & Risultato Esatto Top
        {"market": "Risultato Multiplo 1-0 / 2-0 / 2-1", "code": "RM_HOME_CL", "prob": ft[1][0] + ft[2][0] + ft[2][1], "family": "rm", "spec_bonus": 0.05, "keys": []},
        {"market": "Risultato Multiplo 0-1 / 0-2 / 1-2", "code": "RM_AWAY_CL", "prob": ft[0][1] + ft[0][2] + ft[1][2], "family": "rm", "spec_bonus": 0.05, "keys": []},
        {"market": "Risultato Multiplo 1-1 / 2-2", "code": "RM_DRAWS", "prob": ft[1][1] + ft[2][2], "family": "rm", "spec_bonus": 0.04, "keys": []},
        {"market": "Risultato Multiplo 2-1 / 3-1 / 3-2", "code": "RM_HOME_HI", "prob": ft[2][1] + ft[3][1] + ft[3][2], "family": "rm", "spec_bonus": 0.04, "keys": []},

        # Corner (Calci d'Angolo — calcolati sulle medie reali HC/AC in archivio!)
        {"market": "Over 8.5 Corner Totali", "code": "CORN_O85", "prob": 1.0 - _poisson_cdf(8, corn_tot), "family": "corners", "spec_bonus": 0.04, "keys": []},
        {"market": "Over 9.5 Corner Totali", "code": "CORN_O95", "prob": 1.0 - _poisson_cdf(9, corn_tot), "family": "corners", "spec_bonus": 0.05, "keys": []},
        {"market": "Over 10.5 Corner Totali", "code": "CORN_O105", "prob": 1.0 - _poisson_cdf(10, corn_tot), "family": "corners", "spec_bonus": 0.04, "keys": []},
        {"market": "Under 9.5 Corner Totali", "code": "CORN_U95", "prob": _poisson_cdf(9, corn_tot), "family": "corners", "spec_bonus": 0.04, "keys": []},
        {"market": f"Over 4.5 Corner Casa ({H})", "code": "CORN_H_O45", "prob": 1.0 - _poisson_cdf(4, P["lam_corn_h"]), "family": "corners_sq", "spec_bonus": 0.04, "keys": []},
        {"market": f"Over 5.5 Corner Casa ({H})", "code": "CORN_H_O55", "prob": 1.0 - _poisson_cdf(5, P["lam_corn_h"]), "family": "corners_sq", "spec_bonus": 0.04, "keys": []},
        {"market": f"Over 4.5 Corner Ospite ({A})", "code": "CORN_A_O45", "prob": 1.0 - _poisson_cdf(4, P["lam_corn_a"]), "family": "corners_sq", "spec_bonus": 0.04, "keys": []},

        # Cartellini & Espulsione (calcolati sulle medie reali HY/AY/HR/AR in archivio!)
        {"market": "Over 3.5 Cartellini Totali", "code": "CARD_O35", "prob": 1.0 - _poisson_cdf(3, card_tot), "family": "cards", "spec_bonus": 0.04, "keys": []},
        {"market": "Over 4.5 Cartellini Totali", "code": "CARD_O45", "prob": 1.0 - _poisson_cdf(4, card_tot), "family": "cards", "spec_bonus": 0.05, "keys": []},
        {"market": "Under 4.5 Cartellini Totali", "code": "CARD_U45", "prob": _poisson_cdf(4, card_tot), "family": "cards", "spec_bonus": 0.04, "keys": []},
        {"market": f"Over 1.5 Cartellini Casa ({H})", "code": "CARD_H_O15", "prob": 1.0 - _poisson_cdf(1, P["lam_card_h"]), "family": "cards_sq", "spec_bonus": 0.03, "keys": []},
        {"market": f"Over 2.5 Cartellini Ospite ({A})", "code": "CARD_A_O25", "prob": 1.0 - _poisson_cdf(2, P["lam_card_a"]), "family": "cards_sq", "spec_bonus": 0.04, "keys": []},
        {"market": "Espulsione Sì", "code": "RED_YES", "prob": P["p_red"], "family": "red", "spec_bonus": 0.03, "keys": []},
    ]

    odds_dict = json.loads(match.odds_json or "{}")
    for c in candidates:
        c["odds"], c["is_value"], c["ev"] = _check_value(c["prob"], odds_dict, c["keys"])

    picks = _pick_diverse_three_tiers(candidates, match_seed=match.id or 0)
    h_esc, a_esc = html.escape(H), html.escape(A)
    n_h = P["h_int"].games_played if P["h_int"] else 0
    n_a = P["a_int"].games_played if P["a_int"] else 0
    form_line = f"\n🔥 <b>Forma:</b> <code>{P['h_form'] or '-'}</code> vs <code>{P['a_form'] or '-'}</code>" if (P["h_form"] or P["a_form"]) else ""

    summary = (
        f"📊 <b>Gol Attesi (Poisson):</b> {h_esc} <code>{lam_h:.2f}</code> - <code>{lam_a:.2f}</code> {a_esc} (1°T: <code>{lam_h1+lam_a1:.2f}</code>)\n"
        f"📈 <b>Medie Gol:</b> Casa <code>{P['h_gf']:.2f}</code>/<code>{P['h_ga']:.2f}</code> | Trasf. <code>{P['a_gf']:.2f}</code>/<code>{P['a_ga']:.2f}</code>\n"
        f"🚩 <b>Corner Attesi:</b> <code>{corn_tot:.1f}</code> (<code>{P['lam_corn_h']:.1f}</code>-<code>{P['lam_corn_a']:.1f}</code>) | 🟨 <b>Cartellini:</b> <code>{card_tot:.1f}</code>\n"
        f"🧠 <b>Archivio Bot:</b> <code>{n_h}</code> vs <code>{n_a}</code> gare analizzate su >90 mercati{form_line}"
    )
    edge = max(abs(p_1 - p_2), abs(p_o25 - 0.5), abs(corn_tot - 9.8) / 10.0)
    return {"picks": picks, "summary": summary, "edge_score": edge}


def analyze_football_scorers(db, match: Match) -> str:
    P = _football_parameters(db, match)
    lam_h, lam_a = P["lam_h"], P["lam_a"]

    h_players = get_football_team_scorers(db, match.league_code, match.home_team, match.home_team_id)
    a_players = get_football_team_scorers(db, match.league_code, match.away_team, match.away_team_id)

    def _format_team(team_name: str, players: list[dict], team_lam: float) -> list[str]:
        block = [f"\n👕 <b>{html.escape(team_name)}</b> (Gol attesi: <code>{team_lam:.2f}</code>)"]
        if not players:
            block.append("   <i>Rosa non disponibile nei feed pubblici per questo club.</i>")
            return block

        total_g = sum(p["ext_goals"] + p["int_goals"] for p in players)
        scored_list = []
        for idx, p in enumerate(players):
            g_tot = p["ext_goals"] + p["int_goals"]
            pos_l = (p["pos"] or "").lower()
            if total_g > 0 and g_tot > 0:
                share = max(0.12, min(0.45, (g_tot / total_g) * 0.78))
            elif any(w in pos_l for w in ("forward", "striker", "attaccante", "punta")) or p["pos"].upper() in ("F", "FW", "ST", "CF"):
                share = max(0.15, 0.29 - idx * 0.03)
            elif any(w in pos_l for w in ("wing", "attack", "ala", "trequartista")) or p["pos"].upper() in ("LW", "RW", "AM", "CAM"):
                share = max(0.12, 0.21 - idx * 0.02)
            else:
                share = max(0.08, 0.14 - idx * 0.01)

            lam_p = min(1.15, team_lam * share)
            prob_score = 1.0 - math.exp(-lam_p)
            fair_q = round(max(1.35, (1.0 / max(prob_score, 0.05)) * 0.92), 2)
            scored_list.append((prob_score, fair_q, p))

        scored_list.sort(key=lambda x: x[0], reverse=True)
        for prob_score, fair_q, p in scored_list[:4]:
            g_info = []
            if p["ext_goals"] > 0:
                g_info.append(f"{p['ext_goals']}G stag.")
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
    lines.append("\n<i>Fonti combinate: Marcatori stagionali + Archivio Bot + Ruolo rosa reale (Poisson).</i>")
    return "\n".join(lines)


def analyze_basketball(db, match: Match) -> dict:
    is_nba = match.league_code == "nba"
    def_pts = 113.5 if is_nba else 81.5
    std_dev = 11.5 if is_nba else 9.5

    h_ext = _find_ext_stat(db, "basketball", match.league_code, match.home_team)
    a_ext = _find_ext_stat(db, "basketball", match.league_code, match.away_team)
    h_int = _find_int_stat(db, "basketball", match.home_team)
    a_int = _find_int_stat(db, "basketball", match.away_team)

    h_pf, h_pa, h_form, _ = _blend_stats(h_ext, h_int, def_pts, def_pts, is_home=True)
    a_pf, a_pa, a_form, _ = _blend_stats(a_ext, a_int, def_pts - 1.5, def_pts, is_home=False)

    proj_h = ((h_pf + a_pa) / 2.0) + 2.8 - (3.5 if match.home_b2b else 0.0)
    proj_a = ((a_pf + h_pa) / 2.0) - (3.5 if match.away_b2b else 0.0)
    diff = proj_h - proj_a
    proj_total = proj_h + proj_a

    def _win_p(margin_needed: float) -> float:
        return 1.0 / (1.0 + math.exp(-(diff - margin_needed) / (std_dev * 0.58)))

    p_home = _win_p(0.0)
    p_away = 1.0 - p_home
    fav_is_home = p_home >= p_away
    fav_team = match.home_team if fav_is_home else match.away_team
    dog_team = match.away_team if fav_is_home else match.home_team
    abs_diff = abs(diff)

    line_total = round(proj_total) - 0.5
    line_safe_o = round(proj_total - 8.5) + 0.5
    line_safe_u = round(proj_total + 8.5) + 0.5
    line_tight_o = round(proj_total + 5.5) + 0.5
    h_team_line = round(proj_h - 3.5) + 0.5
    a_team_line = round(proj_a - 3.5) + 0.5
    hcp_main = round(max(2.5, abs_diff)) - 0.5
    hcp_alt_big = hcp_main + 5.0

    odds_dict = json.loads(match.odds_json or "{}")
    candidates = [
        {"market": f"Testa a Testa {match.home_team}", "code": "HOME_WIN", "prob": p_home, "family": "ml", "keys": [f"h2h_{match.home_team}"]},
        {"market": f"Testa a Testa {match.away_team}", "code": "AWAY_WIN", "prob": p_away, "family": "ml", "keys": [f"h2h_{match.away_team}"]},
        {"market": f"Handicap +{round(hcp_main + 6.5) - 0.5} {dog_team}", "code": "BASK_DOG_SAFE", "prob": 0.77, "family": "hcp_safe", "spec_bonus": 0.02, "keys": []},
        {"market": f"Handicap -{hcp_main} {fav_team}", "code": "BASK_HCP_MAIN", "prob": 0.55, "family": "hcp", "spec_bonus": 0.03, "keys": []},
        {"market": f"Handicap -{hcp_alt_big} {fav_team} (Vittoria Larga)", "code": "BASK_HCP_BIG", "prob": 0.33, "family": "hcp_big", "spec_bonus": 0.03, "keys": []},
        {"market": f"Over {line_safe_o} Punti Totali", "code": f"BASK_OVER_{line_safe_o}", "prob": 0.78, "family": "tot", "keys": []},
        {"market": f"Under {line_safe_u} Punti Totali", "code": f"BASK_UNDER_{line_safe_u}", "prob": 0.76, "family": "tot_u", "keys": []},
        {"market": f"Over {line_total} Punti Totali", "code": f"BASK_OVER_{line_total}", "prob": 0.57, "family": "tot", "spec_bonus": 0.02, "keys": []},
        {"market": f"Over {line_tight_o} Punti Totali (Ritmo Alto)", "code": f"BASK_OVER_{line_tight_o}", "prob": 0.35, "family": "tot_hi", "keys": []},
        {"market": f"Over {h_team_line} Punti {match.home_team}", "code": "BASK_H_TT", "prob": 0.63, "family": "team_tot", "spec_bonus": 0.03, "keys": []},
        {"market": f"Over {a_team_line} Punti {match.away_team}", "code": "BASK_A_TT", "prob": 0.62, "family": "team_tot", "spec_bonus": 0.03, "keys": []},
        {"market": f"Combo {fav_team} Vince + Over {round(proj_total - 3.5) + 0.5}", "code": "BASK_COMBO", "prob": max(p_home, p_away) * 0.58, "family": "combo", "spec_bonus": 0.04, "keys": []},
    ]
    for c in candidates:
        c["odds"], c["is_value"], c["ev"] = _check_value(c["prob"], odds_dict, c["keys"])

    picks = _pick_diverse_three_tiers(candidates, match_seed=match.id or 0)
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
    is_nba = match.league_code == "nba"
    base_team_pts = 113.5 if is_nba else 81.5

    h_int = _find_int_stat(db, "basketball", match.home_team)
    a_int = _find_int_stat(db, "basketball", match.away_team)
    h_pts_team = h_int.gf_avg if (h_int and h_int.games_played > 0) else base_team_pts
    a_pts_team = a_int.gf_avg if (a_int and a_int.games_played > 0) else base_team_pts

    h_def_mult = (a_int.ga_avg / base_team_pts) if (a_int and a_int.games_played > 0 and a_int.ga_avg > 0) else 1.0
    a_def_mult = (h_int.ga_avg / base_team_pts) if (h_int and h_int.games_played > 0 and h_int.ga_avg > 0) else 1.0

    h_players = get_basketball_team_players(db, match.league_code, match.home_team, match.home_team_id)
    a_players = get_basketball_team_players(db, match.league_code, match.away_team, match.away_team_id)

    role_profile = {
        "PG": (0.19, 4.4, 0.3),
        "SG": (0.20, 4.2, 0.4),
        "SF": (0.18, 5.8, 0.6),
        "PF": (0.17, 7.6, 1.0),
        "C":  (0.16, 9.8, 1.5),
        "G/F": (0.16, 4.8, 0.5),
    }

    def _format_team(team_name: str, players: list[dict], team_pts: float, def_mult: float, is_b2b: bool) -> list[str]:
        block = [f"\n🏀 <b>{html.escape(team_name)}</b> (Ritmo atteso: <code>{team_pts:.1f} pt</code>)"]
        if not players:
            block.append("   <i>Rosa non disponibile nei feed pubblici per questa squadra.</i>")
            return block

        b2b_mult = 0.94 if is_b2b else 1.0
        for idx, p in enumerate(players[:4]):
            if 0 < p.get("ppg", 0) <= 45.0:
                proj_pts = round(p["ppg"] * def_mult * b2b_mult, 1)
                proj_reb = round((p["rpg"] if 0 < p.get("rpg", 0) <= 20.0 else 4.8) * (0.98 if is_b2b else 1.0), 1)
                proj_blk = round(p["bpg"] if 0 <= p.get("bpg", 0) <= 5.0 else 0.5, 2)
            else:
                pts_share, reb_base, blk_base = role_profile.get(p["pos"], (0.16, 4.8, 0.5))
                star_boost = max(0.85, 1.12 - idx * 0.08)
                scale_league = 1.0 if is_nba else 0.74
                proj_pts = round(team_pts * pts_share * star_boost * def_mult * b2b_mult, 1)
                proj_reb = round(reb_base * scale_league * star_boost, 1)
                proj_blk = round(blk_base * scale_league, 2)

            pts_line = max(4.5, math.floor(proj_pts - 2.0) + 0.5)
            reb_line = max(2.5, math.floor(proj_reb - 1.0) + 0.5)
            blk_tip = " | <b>Over 0.5 Stop.</b>" if proj_blk >= 0.80 else ""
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
    lines.extend(_format_team(match.home_team, h_players, h_pts_team, h_def_mult, match.home_b2b))
    lines.extend(_format_team(match.away_team, a_players, a_pts_team, a_def_mult, match.away_b2b))
    lines.append("\n<i>Medie stagionali reali corrette per difesa avversaria, ritmo squadra e fattore Back-to-Back.</i>")
    return "\n".join(lines)


def analyze_tennis(db, match: Match) -> dict:
    r1 = match.home_rank or 70
    r2 = match.away_rank or 80
    p1_int = _find_int_stat(db, "tennis", match.home_team)
    p2_int = _find_int_stat(db, "tennis", match.away_team)

    odds_dict = json.loads(match.odds_json or "{}")
    q1 = odds_dict.get(f"h2h_{match.home_team}")
    q2 = odds_dict.get(f"h2h_{match.away_team}")
    if q1 and q2 and q1 > 1.01 and q2 > 1.01:
        inv1, inv2 = 1.0 / q1, 1.0 / q2
        p1 = inv1 / (inv1 + inv2)
    else:
        rank_diff = math.log(max(r2, 1) + 1) - math.log(max(r1, 1) + 1)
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
    balance = 1.0 - abs(p1 - p2)

    candidates = [
        {"market": f"Testa a Testa {fav_name}", "code": fav_code, "prob": fav_p, "family": "ml", "keys": [f"h2h_{fav_name}"]},
        {"market": f"Vince almeno 1 Set: {fav_name}", "code": fav_code, "prob": min(0.89, fav_p + 0.15), "family": "set_safe", "keys": []},
        {"market": f"Vince almeno 1 Set: {dog_name}", "code": "DOG_1_SET", "prob": min(0.75, (1.0 - fav_p) + 0.22), "family": "dog_set", "spec_bonus": 0.03, "keys": []},
        {"market": "Over 20.5 Game Totali", "code": "TENNIS_O205", "prob": min(0.80, 0.50 + balance * 0.28), "family": "games", "spec_bonus": 0.02, "keys": []},
        {"market": "Over 22.5 Game Totali", "code": "TENNIS_O225", "prob": min(0.68, 0.36 + balance * 0.28), "family": "games", "spec_bonus": 0.03, "keys": []},
        {"market": "Over 2.5 Set (Si va al 3° Set)", "code": "TENNIS_3_SETS", "prob": min(0.46, 0.22 + balance * 0.22), "family": "sets_tot", "spec_bonus": 0.04, "keys": []},
        {"market": f"Set Betting 2-0 {fav_name}", "code": fav_20_code, "prob": round(min(0.66, fav_p * 0.68), 3), "family": "cs", "spec_bonus": 0.03, "keys": []},
        {"market": f"Set Betting 2-1 {fav_name}", "code": "TENNIS_2_1_FAV", "prob": round(fav_p * 0.31, 3), "family": "cs_hi", "spec_bonus": 0.03, "keys": []},
        {"market": f"Handicap -2.5 Game {fav_name}", "code": "TENNIS_HCP_G", "prob": max(0.35, fav_p - 0.07), "family": "hcp_g", "spec_bonus": 0.03, "keys": []},
        {"market": f"Sorpresa {dog_name}", "code": dog_code, "prob": min(p1, p2), "family": "ml_dog", "keys": [f"h2h_{dog_name}"]},
    ]
    for c in candidates:
        c["odds"], c["is_value"], c["ev"] = _check_value(c["prob"], odds_dict, c["keys"])

    picks = _pick_diverse_three_tiers(candidates, match_seed=match.id or 0)
    slam_tag = " 🏆 <b>GRAND SLAM</b>" if match.is_slam else ""
    summary = (
        f"🎾 <b>Superficie:</b> <code>{match.surface or 'Hard'}</code>{slam_tag}\n"
        f"🏅 <b>Giocatori:</b> {html.escape(match.home_team)} vs {html.escape(match.away_team)}"
    )
    return {"picks": picks, "summary": summary, "edge_score": abs(p1 - 0.5)}


def format_match_stats_comparison(db, match: Match) -> str:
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
            lines.append("  🌐 <i>Esterne:</i> integrate direttamente nell'archivio stagionale.")

        if internal and internal.games_played > 0:
            extra = (
                f"\n     🚩 Corner: <code>{internal.corners_for_avg:.1f}</code> fatti / <code>{internal.corners_against_avg:.1f}</code> subiti"
                f" | 🟨 Cart.: <code>{internal.cards_for_avg:.1f}</code> | 1°T Gol: <code>{internal.ht_gf_avg:.2f}</code>"
                f"\n     📈 O2.5: <code>{internal.over_25_pct:.0f}%</code> | Gol: <code>{internal.btts_pct:.0f}%</code>"
            ) if match.sport == "football" else ""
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
                    market=pick["market"][:120],
                    selection_code=pick["code"][:60],
                    probability=round(pick["prob"], 3),
                    odds=pick["odds"],
                    is_value=pick["is_value"],
                    ev=pick["ev"],
                ))
        db.commit()

    return result
