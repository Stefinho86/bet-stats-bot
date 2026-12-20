import html
import json
import math
from database import Match, TeamStat, InternalTeamStat, Prediction
from fetchers import normalize_team_key, teams_match, is_goalkeeper, get_football_team_scorers, get_basketball_team_players


def _poisson(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam ** k)) / math.factorial(k)


def _poisson_cdf(max_k: int, lam: float) -> float:
    return sum(_poisson(k, lam) for k in range(max_k + 1))


def format_form_it(form_str: str) -> str:
    """Converte WWDLW in icone chiarissime in italiano: 🟢V 🟢V 🟡P 🔴S 🟢V."""
    if not form_str:
        return "n.d."
    mapping = {"W": "🟢V", "D": "🟡P", "L": "🔴S"}
    return " ".join(mapping.get(c, c) for c in form_str[-5:].upper())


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


def _check_value(prob: float, odds_dict: dict, lookup_keys: list[str]) -> tuple[float, bool, float, bool]:
    """Restituisce (quota, is_value, ev, has_real_odds)."""
    prob_c = min(0.96, max(0.03, prob))
    real_odds = None
    for k in lookup_keys:
        if k in odds_dict and odds_dict[k] > 1.01:
            real_odds = float(odds_dict[k])
            break
    if real_odds:
        ev = round((prob_c * real_odds) - 1.0, 3)
        return round(real_odds, 2), (prob_c * real_odds) > 1.05, ev, True
    fair_odds = round(max(1.12, (1.0 / prob_c) * 0.94), 2)
    return fair_odds, False, 0.0, False


def _pick_diverse_three_tiers(candidates: list[dict], match_seed: int = 0) -> dict:
    valid = [c for c in candidates if 0.16 <= c["prob"] <= 0.91]
    if len(valid) < 3:
        valid = candidates

    easy_pool = [c for c in valid if 0.71 <= c["prob"] <= 0.88]
    if not easy_pool:
        easy_pool = sorted(valid, key=lambda x: abs(x["prob"] - 0.76))[:8]
    easy_pool.sort(key=lambda c: (1 if c["is_value"] else 0, round((1.0 - abs(c["prob"] - 0.77)) + c.get("spec_bonus", 0.0), 2)), reverse=True)
    best_easy = easy_pool[match_seed % min(3, len(easy_pool))] if len(easy_pool) >= 2 and not easy_pool[0]["is_value"] else easy_pool[0]
    used_families = {best_easy.get("family", "main")}

    med_pool = [c for c in valid if 0.52 <= c["prob"] < 0.70 and c.get("family") not in used_families]
    if not med_pool:
        med_pool = [c for c in valid if c["code"] != best_easy["code"]]
    med_pool.sort(key=lambda c: (1 if c["is_value"] else 0, round((1.0 - abs(c["prob"] - 0.59)) + c.get("spec_bonus", 0.0), 2)), reverse=True)
    best_med = med_pool[(match_seed // 2) % min(3, len(med_pool))] if len(med_pool) >= 2 and not med_pool[0]["is_value"] else med_pool[0]
    used_families.add(best_med.get("family", "med"))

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

    lam_h = max(0.35, ((h_gf + a_ga) / 2.0) * 1.08 * _form_bonus(h_form))
    lam_a = max(0.30, ((a_gf + h_ga) / 2.0) * 0.94 * _form_bonus(a_form))

    if h_int and a_int and h_int.games_played >= 3 and a_int.games_played >= 3:
        raw_ht_h = (h_int.ht_gf_avg + a_int.ht_ga_avg) / 2.0
        raw_ht_a = (a_int.ht_gf_avg + h_int.ht_ga_avg) / 2.0
        ht_ratio_h = min(0.55, max(0.35, raw_ht_h / max(0.5, (h_gf + a_ga) / 2.0)))
        ht_ratio_a = min(0.55, max(0.35, raw_ht_a / max(0.5, (a_gf + h_ga) / 2.0)))
    else:
        ht_ratio_h, ht_ratio_a = 0.44, 0.44

    lam_h1, lam_a1 = lam_h * ht_ratio_h, lam_a * ht_ratio_a
    lam_h2, lam_a2 = lam_h - lam_h1, lam_a - lam_a1

    h_cf = h_int.corners_for_avg if (h_int and h_int.games_played >= 3) else 5.3
    h_ca = h_int.corners_against_avg if (h_int and h_int.games_played >= 3) else 4.7
    a_cf = a_int.corners_for_avg if (a_int and a_int.games_played >= 3) else 4.7
    a_ca = a_int.corners_against_avg if (a_int and a_int.games_played >= 3) else 5.2
    lam_corn_h = max(2.5, ((h_cf + a_ca) / 2.0) * 1.05)
    lam_corn_a = max(2.2, ((a_cf + h_ca) / 2.0) * 0.96)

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

    ft = [[_poisson(i, lam_h) * _poisson(j, lam_a) for j in range(8)] for i in range(8)]
    ht1 = [[_poisson(i, lam_h1) * _poisson(j, lam_a1) for j in range(6)] for i in range(6)]
    ht2 = [[_poisson(i, lam_h2) * _poisson(j, lam_a2) for j in range(6)] for i in range(6)]

    def _sum_ft(cond):
        return sum(ft[i][j] for i in range(8) for j in range(8) if cond(i, j))

    def _sum_ht1(cond):
        return sum(ht1[i][j] for i in range(6) for j in range(6) if cond(i, j))

    def _sum_ht2(cond):
        return sum(ht2[i][j] for i in range(6) for j in range(6) if cond(i, j))

    p_1 = _sum_ft(lambda i, j: i > j)
    p_x = _sum_ft(lambda i, j: i == j)
    p_2 = _sum_ft(lambda i, j: i < j)
    p_o15 = _sum_ft(lambda i, j: i + j >= 2)
    p_o25 = _sum_ft(lambda i, j: i + j >= 3)
    p_u25 = 1.0 - p_o25
    p_o35 = _sum_ft(lambda i, j: i + j >= 4)
    p_u35 = 1.0 - p_o35
    p_gg = _sum_ft(lambda i, j: i > 0 and j > 0)
    p_ng = 1.0 - p_gg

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

    p_1_1 = sum(ht1[i1][j1] * ht2[i2][j2] for i1 in range(6) for j1 in range(6) if i1 > j1 for i2 in range(6) for j2 in range(6) if (i1 + i2) > (j1 + j2))
    p_x_1 = sum(ht1[i1][j1] * ht2[i2][j2] for i1 in range(6) for j1 in range(6) if i1 == j1 for i2 in range(6) for j2 in range(6) if (i1 + i2) > (j1 + j2))
    p_2_2 = sum(ht1[i1][j1] * ht2[i2][j2] for i1 in range(6) for j1 in range(6) if i1 < j1 for i2 in range(6) for j2 in range(6) if (i1 + i2) < (j1 + j2))
    p_x_2 = sum(ht1[i1][j1] * ht2[i2][j2] for i1 in range(6) for j1 in range(6) if i1 == j1 for i2 in range(6) for j2 in range(6) if (i1 + i2) < (j1 + j2))

    H, A = match.home_team, match.away_team

    # Ogni scommessa include `desc`: spiegazione chiara e immediata in italiano!
    candidates = [
        {"market": f"1 ({H} Vince)", "desc": f"Vince la partita {H}.", "code": "HOME_WIN", "prob": p_1, "family": "1x2", "keys": [f"h2h_{H}"]},
        {"market": "X (Pareggio)", "desc": "La partita finisce in pareggio.", "code": "DRAW", "prob": p_x, "family": "1x2", "keys": ["h2h_Draw"]},
        {"market": f"2 ({A} Vince)", "desc": f"Vince la partita {A}.", "code": "AWAY_WIN", "prob": p_2, "family": "1x2", "keys": [f"h2h_{A}"]},
        {"market": f"Doppia Chance 1X", "desc": f"{H} vince oppure pareggia (non perde).", "code": "DC_1X", "prob": p_1 + p_x, "family": "dc", "keys": []},
        {"market": f"Doppia Chance X2", "desc": f"{A} vince oppure pareggia (non perde).", "code": "DC_X2", "prob": p_2 + p_x, "family": "dc", "keys": []},
        {"market": f"Rimborso in caso di Parità 1 (DNB {H})", "desc": f"Vince {H}; se finisce pari la puntata viene rimborsata.", "code": "DNB_1", "prob": p_1 / max(0.05, 1.0 - p_x), "family": "dnb", "spec_bonus": 0.02, "keys": []},
        {"market": f"Rimborso in caso di Parità 2 (DNB {A})", "desc": f"Vince {A}; se finisce pari la puntata viene rimborsata.", "code": "DNB_2", "prob": p_2 / max(0.05, 1.0 - p_x), "family": "dnb", "spec_bonus": 0.02, "keys": []},

        {"market": "Over 1.5 Gol", "desc": "Almeno 2 gol totali nella partita.", "code": "OVER_1_5", "prob": p_o15, "family": "uo", "keys": ["totals_Over_1.5"]},
        {"market": "Over 2.5 Gol", "desc": "Almeno 3 gol totali nella partita.", "code": "OVER_2_5", "prob": p_o25, "family": "uo", "keys": ["totals_Over_2.5"]},
        {"market": "Under 2.5 Gol", "desc": "Massimo 2 gol totali nella partita (0, 1 o 2 gol).", "code": "UNDER_2_5", "prob": p_u25, "family": "uo", "keys": ["totals_Under_2.5"]},
        {"market": "Over 3.5 Gol", "desc": "Partita spettacolare con almeno 4 gol totali.", "code": "OVER_3_5", "prob": p_o35, "family": "uo", "keys": ["totals_Over_3.5"]},
        {"market": "Under 3.5 Gol", "desc": "Massimo 3 gol totali nella partita.", "code": "UNDER_3_5", "prob": p_u35, "family": "uo", "keys": ["totals_Under_3.5"]},
        {"market": "Gol (Entrambe Segnano)", "desc": f"Sia {H} che {A} fanno almeno 1 gol a testa.", "code": "BTTS_YES", "prob": p_gg, "family": "btts", "spec_bonus": 0.02, "keys": []},
        {"market": "NoGol", "desc": "Almeno una delle due squadre resta a 0 gol.", "code": "BTTS_NO", "prob": p_ng, "family": "btts", "spec_bonus": 0.02, "keys": []},

        {"market": f"Segna Casa Sì ({H})", "desc": f"{H} segna almeno 1 gol.", "code": "HOME_SCORE_YES", "prob": _sum_ft(lambda i, j: i >= 1), "family": "team_g", "spec_bonus": 0.02, "keys": []},
        {"market": f"Segna Ospite Sì ({A})", "desc": f"{A} segna almeno 1 gol.", "code": "AWAY_SCORE_YES", "prob": _sum_ft(lambda i, j: j >= 1), "family": "team_g", "spec_bonus": 0.02, "keys": []},
        {"market": f"Over 1.5 Gol {H}", "desc": f"{H} segna almeno 2 gol da sola.", "code": "HOME_OVER_1_5", "prob": _sum_ft(lambda i, j: i >= 2), "family": "team_g", "spec_bonus": 0.03, "keys": []},
        {"market": f"Over 1.5 Gol {A}", "desc": f"{A} segna almeno 2 gol da sola.", "code": "AWAY_OVER_1_5", "prob": _sum_ft(lambda i, j: j >= 2), "family": "team_g", "spec_bonus": 0.03, "keys": []},

        {"market": "MultiGol 1-3", "desc": "Nella partita si segnano da 1 a 3 gol totali.", "code": "MG_1_3", "prob": _sum_ft(lambda i, j: 1 <= i + j <= 3), "family": "mg", "spec_bonus": 0.03, "keys": []},
        {"market": "MultiGol 2-3", "desc": "Nella partita si segnano esattamente 2 oppure 3 gol totali.", "code": "MG_2_3", "prob": _sum_ft(lambda i, j: 2 <= i + j <= 3), "family": "mg", "spec_bonus": 0.04, "keys": []},
        {"market": "MultiGol 2-4", "desc": "Nella partita si segnano da 2 a 4 gol totali.", "code": "MG_2_4", "prob": _sum_ft(lambda i, j: 2 <= i + j <= 4), "family": "mg", "spec_bonus": 0.03, "keys": []},
        {"market": "MultiGol 3-5", "desc": "Gara aperta: da 3 a 5 gol complessivi.", "code": "MG_3_5", "prob": _sum_ft(lambda i, j: 3 <= i + j <= 5), "family": "mg", "spec_bonus": 0.03, "keys": []},
        {"market": f"MultiGol Casa 1-2 ({H})", "desc": f"{H} segna 1 oppure 2 gol.", "code": "H_MG_1_2", "prob": _sum_ft(lambda i, j: 1 <= i <= 2), "family": "mg_sq", "spec_bonus": 0.04, "keys": []},
        {"market": f"MultiGol Ospite 1-2 ({A})", "desc": f"{A} segna 1 oppure 2 gol.", "code": "A_MG_1_2", "prob": _sum_ft(lambda i, j: 1 <= j <= 2), "family": "mg_sq", "spec_bonus": 0.04, "keys": []},

        {"market": "Combo 1 + Over 1.5", "desc": f"Vince {H} e ci sono almeno 2 gol nel match.", "code": "COMBO_1_O15", "prob": _sum_ft(lambda i, j: i > j and i + j >= 2), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 2 + Over 1.5", "desc": f"Vince {A} e ci sono almeno 2 gol nel match.", "code": "COMBO_2_O15", "prob": _sum_ft(lambda i, j: j > i and i + j >= 2), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1 + Over 2.5", "desc": f"Vince {H} con almeno 3 gol totali nel match.", "code": "COMBO_1_O25", "prob": _sum_ft(lambda i, j: i > j and i + j >= 3), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 2 + Over 2.5", "desc": f"Vince {A} con almeno 3 gol totali nel match.", "code": "COMBO_2_O25", "prob": _sum_ft(lambda i, j: j > i and i + j >= 3), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1 + Gol", "desc": f"Vince {H} ma anche {A} segna almeno un gol (es. 2-1, 3-1).", "code": "COMBO_1_BTTS", "prob": _sum_ft(lambda i, j: i > j and i > 0 and j > 0), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 2 + Gol", "desc": f"Vince {A} ma anche {H} segna almeno un gol (es. 1-2, 1-3).", "code": "COMBO_2_BTTS", "prob": _sum_ft(lambda i, j: j > i and i > 0 and j > 0), "family": "combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1X + Over 1.5", "desc": f"{H} non perde e ci sono almeno 2 gol totali.", "code": "COMBO_1X_O15", "prob": _sum_ft(lambda i, j: i >= j and i + j >= 2), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo X2 + Over 1.5", "desc": f"{A} non perde e ci sono almeno 2 gol totali.", "code": "COMBO_X2_O15", "prob": _sum_ft(lambda i, j: j >= i and i + j >= 2), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1X + Under 3.5", "desc": f"{H} non perde in una gara da massimo 3 gol.", "code": "COMBO_1X_U35", "prob": _sum_ft(lambda i, j: i >= j and i + j <= 3), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo X2 + Under 3.5", "desc": f"{A} non perde in una gara da massimo 3 gol.", "code": "COMBO_X2_U35", "prob": _sum_ft(lambda i, j: j >= i and i + j <= 3), "family": "dc_combo", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1X + MultiGol 1-3", "desc": f"{H} vince o pareggia con 1, 2 o 3 gol totali (es. 1-0, 2-0, 1-1, 2-1).", "code": "COMBO_1X_MG13", "prob": _sum_ft(lambda i, j: i >= j and 1 <= i + j <= 3), "family": "dc_mg", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo X2 + MultiGol 1-3", "desc": f"{A} vince o pareggia con 1, 2 o 3 gol totali (es. 0-1, 0-2, 1-1, 1-2).", "code": "COMBO_X2_MG13", "prob": _sum_ft(lambda i, j: j >= i and 1 <= i + j <= 3), "family": "dc_mg", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo 1X + MultiGol 2-4", "desc": f"{H} non perde e nel match si vedono da 2 a 4 gol.", "code": "COMBO_1X_MG24", "prob": _sum_ft(lambda i, j: i >= j and 2 <= i + j <= 4), "family": "dc_mg", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo X2 + MultiGol 2-4", "desc": f"{A} non perde e nel match si vedono da 2 a 4 gol.", "code": "COMBO_X2_MG24", "prob": _sum_ft(lambda i, j: j >= i and 2 <= i + j <= 4), "family": "dc_mg", "spec_bonus": 0.04, "keys": []},
        {"market": "Combo Over 2.5 + Gol", "desc": "Entrambe segnano e la partita finisce con almeno 3 gol.", "code": "COMBO_O25_BTTS", "prob": _sum_ft(lambda i, j: i + j >= 3 and i > 0 and j > 0), "family": "uo_gg", "spec_bonus": 0.04, "keys": []},

        {"market": "Chance Mix: 1 oppure Over 2.5", "desc": f"Vinci se vince {H} OPPURE se ci sono almeno 3 gol nel match.", "code": "MIX_1_OR_O25", "prob": _sum_ft(lambda i, j: i > j or i + j >= 3), "family": "mix", "spec_bonus": 0.03, "keys": []},
        {"market": "Chance Mix: 2 oppure Over 2.5", "desc": f"Vinci se vince {A} OPPURE se ci sono almeno 3 gol nel match.", "code": "MIX_2_OR_O25", "prob": _sum_ft(lambda i, j: j > i or i + j >= 3), "family": "mix", "spec_bonus": 0.03, "keys": []},
        {"market": "Chance Mix: Gol oppure Over 2.5", "desc": "Vinci se segnano entrambe OPPURE se finisce con 3+ gol (es. anche 3-0).", "code": "MIX_GG_OR_O25", "prob": _sum_ft(lambda i, j: (i > 0 and j > 0) or i + j >= 3), "family": "mix", "spec_bonus": 0.03, "keys": []},
        {"market": "Gol 1° Tempo o Gol 2° Tempo", "desc": "Entrambe le squadre segnano nello stesso tempo (nel 1° o nel 2°).", "code": "GG_1T2T", "prob": 1.0 - ((1.0 - p_gg_ht1) * (1.0 - p_gg_ht2)), "family": "ht_mix", "spec_bonus": 0.04, "keys": []},

        {"market": "Over 0.5 1° Tempo", "desc": "Si sblocca il risultato già nel 1° tempo (almeno 1 gol nei primi 45').", "code": "HT_O05", "prob": p_o05_ht1, "family": "ht", "spec_bonus": 0.03, "keys": []},
        {"market": "Over 1.5 1° Tempo", "desc": "Almeno 2 gol già entro la fine del 1° tempo.", "code": "HT_O15", "prob": p_o15_ht1, "family": "ht", "spec_bonus": 0.04, "keys": []},
        {"market": "1° Tempo Pareggio (X 1°T)", "desc": "Le squadre vanno all'intervallo in parità.", "code": "HT_X", "prob": p_x_ht1, "family": "ht", "spec_bonus": 0.03, "keys": []},
        {"market": "Gol in Entrambi i Tempi", "desc": "Si segna almeno 1 gol nel 1° tempo e almeno 1 gol nel 2° tempo.", "code": "BOTH_H_GOALS", "prob": p_o05_ht1 * p_o05_ht2, "family": "ht_both", "spec_bonus": 0.04, "keys": []},
        {"market": f"Vince Almeno un Tempo: {H}", "desc": f"{H} vince il parziale del 1° tempo oppure quello del 2° tempo.", "code": "WIN_EITHER_H_1", "prob": 1.0 - ((1.0 - p_1_ht1) * (1.0 - p_1_ht2)), "family": "ht_both", "spec_bonus": 0.03, "keys": []},
        {"market": f"Vince Almeno un Tempo: {A}", "desc": f"{A} vince il parziale del 1° tempo oppure quello del 2° tempo.", "code": "WIN_EITHER_H_2", "prob": 1.0 - ((1.0 - p_2_ht1) * (1.0 - p_2_ht2)), "family": "ht_both", "spec_bonus": 0.03, "keys": []},

        {"market": f"Parziale/Finale 1/1 ({H})", "desc": f"{H} chiude in vantaggio il 1° tempo e vince la partita.", "code": "HTFT_1_1", "prob": p_1_1, "family": "htft", "spec_bonus": 0.04, "keys": []},
        {"market": f"Parziale/Finale X/1 ({H})", "desc": f"1° tempo in pareggio, poi {H} la vince nella ripresa.", "code": "HTFT_X_1", "prob": p_x_1, "family": "htft", "spec_bonus": 0.04, "keys": []},
        {"market": f"Parziale/Finale 2/2 ({A})", "desc": f"{A} avanti già a fine 1° tempo e vincente al 90'.", "code": "HTFT_2_2", "prob": p_2_2, "family": "htft", "spec_bonus": 0.04, "keys": []},
        {"market": f"Parziale/Finale X/2 ({A})", "desc": f"1° tempo in pareggio, poi {A} la vince nel 2° tempo.", "code": "HTFT_X_2", "prob": p_x_2, "family": "htft", "spec_bonus": 0.04, "keys": []},

        {"market": f"Handicap -1 {H}", "desc": f"{H} vince con almeno 2 gol di scarto (es. 2-0, 3-1).", "code": "HCP_1_M1", "prob": _sum_ft(lambda i, j: i - j >= 2), "family": "hcp", "spec_bonus": 0.04, "keys": []},
        {"market": f"Handicap -1 {A}", "desc": f"{A} vince con almeno 2 gol di scarto (es. 0-2, 1-3).", "code": "HCP_2_M1", "prob": _sum_ft(lambda i, j: j - i >= 2), "family": "hcp", "spec_bonus": 0.04, "keys": []},
        {"market": f"Vince a Zero {H}", "desc": f"{H} vince senza subire nemmeno un gol.", "code": "WIN_NIL_1", "prob": _sum_ft(lambda i, j: i > 0 and j == 0), "family": "winnil", "spec_bonus": 0.04, "keys": []},
        {"market": "Risultato Multiplo 1-0 / 2-0 / 2-1", "desc": f"Vittoria classica di misura per {H} (1-0, 2-0 o 2-1).", "code": "RM_HOME_CL", "prob": ft[1][0] + ft[2][0] + ft[2][1], "family": "rm", "spec_bonus": 0.05, "keys": []},
        {"market": "Risultato Multiplo 0-1 / 0-2 / 1-2", "desc": f"Colpo esterno di misura per {A} (0-1, 0-2 o 1-2).", "code": "RM_AWAY_CL", "prob": ft[0][1] + ft[0][2] + ft[1][2], "family": "rm", "spec_bonus": 0.05, "keys": []},
        {"market": "Risultato Multiplo 1-1 / 2-2", "desc": "Pareggio con gol (finisce esattamente 1-1 oppure 2-2).", "code": "RM_DRAWS", "prob": ft[1][1] + ft[2][2], "family": "rm", "spec_bonus": 0.04, "keys": []},

        {"market": "Over 8.5 Calci d'Angolo", "desc": f"Almeno 9 corner totali nella gara (media squadre: {corn_tot:.1f}).", "code": "CORN_O85", "prob": 1.0 - _poisson_cdf(8, corn_tot), "family": "corners", "spec_bonus": 0.04, "keys": []},
        {"market": "Over 9.5 Calci d'Angolo", "desc": f"Almeno 10 corner totali nella gara (media squadre: {corn_tot:.1f}).", "code": "CORN_O95", "prob": 1.0 - _poisson_cdf(9, corn_tot), "family": "corners", "spec_bonus": 0.05, "keys": []},
        {"market": "Under 9.5 Calci d'Angolo", "desc": f"Massimo 9 corner totali nella gara (media squadre: {corn_tot:.1f}).", "code": "CORN_U95", "prob": _poisson_cdf(9, corn_tot), "family": "corners", "spec_bonus": 0.04, "keys": []},
        {"market": f"Over 4.5 Corner {H}", "desc": f"{H} batte almeno 5 calci d'angolo (media: {P['lam_corn_h']:.1f}).", "code": "CORN_H_O45", "prob": 1.0 - _poisson_cdf(4, P["lam_corn_h"]), "family": "corners_sq", "spec_bonus": 0.04, "keys": []},

        {"market": "Over 3.5 Cartellini", "desc": f"Almeno 4 cartellini totali nel match (media squadre: {card_tot:.1f}).", "code": "CARD_O35", "prob": 1.0 - _poisson_cdf(3, card_tot), "family": "cards", "spec_bonus": 0.04, "keys": []},
        {"market": "Over 4.5 Cartellini", "desc": f"Gara intensa con almeno 5 cartellini totali (media: {card_tot:.1f}).", "code": "CARD_O45", "prob": 1.0 - _poisson_cdf(4, card_tot), "family": "cards", "spec_bonus": 0.05, "keys": []},
        {"market": "Under 4.5 Cartellini", "desc": f"Gara corretta con massimo 4 cartellini totali (media: {card_tot:.1f}).", "code": "CARD_U45", "prob": _poisson_cdf(4, card_tot), "family": "cards", "spec_bonus": 0.04, "keys": []},
    ]

    odds_dict = json.loads(match.odds_json or "{}")
    for c in candidates:
        c["odds"], c["is_value"], c["ev"], c["real_q"] = _check_value(c["prob"], odds_dict, c["keys"])

    picks = _pick_diverse_three_tiers(candidates, match_seed=match.id or 0)
    h_esc, a_esc = html.escape(H), html.escape(A)
    n_h = P["h_int"].games_played if P["h_int"] else 0
    n_a = P["a_int"].games_played if P["a_int"] else 0

    summary = (
        "📊 <b>QUADRO STATISTICO IN BREVE</b>\n"
        f"• <b>Stima Gol Partita:</b> {h_esc} <code>{lam_h:.2f}</code> — <code>{lam_a:.2f}</code> {a_esc} (Totale atteso: <code>{lam_h+lam_a:.2f}</code> gol)\n"
        f"• <b>{h_esc} (Casa):</b> segna <code>{P['h_gf']:.2f}</code> e subisce <code>{P['h_ga']:.2f}</code> gol a partita\n"
        f"• <b>{a_esc} (Ospite):</b> segna <code>{P['a_gf']:.2f}</code> e subisce <code>{P['a_ga']:.2f}</code> gol a partita\n"
        f"• <b>Ultime 5 gare:</b> Casa {format_form_it(P['h_form'])} | Ospite {format_form_it(P['a_form'])}\n"
        f"• <b>Medie Extra:</b> 🚩 <code>{corn_tot:.1f}</code> angoli previsti | 🟨 <code>{card_tot:.1f}</code> cartellini previsti\n"
        f"• <i>Analisi basata su {n_h} gare registrate per {h_esc} e {n_a} per {a_esc}.</i>"
    )
    edge = max(abs(p_1 - p_2), abs(p_o25 - 0.5), abs(corn_tot - 9.8) / 10.0)
    return {"picks": picks, "summary": summary, "edge_score": edge}


def analyze_football_scorers(db, match: Match) -> str:
    P = _football_parameters(db, match)
    lam_h, lam_a = P["lam_h"], P["lam_a"]

    h_players = [p for p in get_football_team_scorers(db, match.league_code, match.home_team, match.home_team_id) if not is_goalkeeper(p.get("pos") or "")]
    a_players = [p for p in get_football_team_scorers(db, match.league_code, match.away_team, match.away_team_id) if not is_goalkeeper(p.get("pos") or "")]

    def _role_it(pos_raw: str) -> str:
        pu = (pos_raw or "").upper()
        pl = pu.lower()
        if pu in ("F", "FW", "ST", "CF") or any(w in pl for w in ("forward", "striker", "attaccante", "punta")):
            return "Attaccante"
        if pu in ("LW", "RW", "AM", "CAM") or any(w in pl for w in ("wing", "attack", "ala", "trequartista")):
            return "Ala/Treq."
        if pu in ("M", "MF", "CM") or any(w in pl for w in ("mid", "centrocampista")):
            return "Centrocampista"
        return "Giocatore mov."

    def _format_team(team_name: str, players: list[dict], team_lam: float) -> list[str]:
        block = [f"\n👕 <b>{html.escape(team_name)}</b> (Gol previsti squadra: <code>{team_lam:.2f}</code>)"]
        if not players:
            block.append("   <i>Giocatori offensivi non disponibili nei feed gratuiti per questo club.</i>")
            return block

        total_g = sum(p["ext_goals"] + p["int_goals"] for p in players)
        scored_list = []
        for idx, p in enumerate(players):
            g_tot = p["ext_goals"] + p["int_goals"]
            r_it = _role_it(p.get("pos") or "")
            if total_g > 0 and g_tot > 0:
                share = max(0.12, min(0.45, (g_tot / total_g) * 0.78))
            elif r_it == "Attaccante":
                share = max(0.15, 0.29 - idx * 0.03)
            elif r_it == "Ala/Treq.":
                share = max(0.12, 0.21 - idx * 0.02)
            else:
                share = max(0.08, 0.14 - idx * 0.01)

            lam_p = min(1.15, team_lam * share)
            prob_score = 1.0 - math.exp(-lam_p)
            fair_q = round(max(1.35, (1.0 / max(prob_score, 0.05)) * 0.92), 2)
            scored_list.append((prob_score, fair_q, p, r_it))

        scored_list.sort(key=lambda x: x[0], reverse=True)
        for prob_score, fair_q, p, r_it in scored_list[:4]:
            g_tot = p["ext_goals"] + p["int_goals"]
            gol_txt = f"{g_tot} gol in stagione" if g_tot > 0 else r_it
            block.append(
                f"   ⚽ <b>{html.escape(p['name'])}</b> ({gol_txt})\n"
                f"      ➔ Probabilità di segnare: <b>{prob_score*100:.0f}%</b> | Quota minima consigliata: <code>{fair_q:.2f}</code>"
            )
        return block

    lines = [
        "🎯 <b>PROBABILI MARCATORI DELLA PARTITA</b>",
        f"🆚 {html.escape(match.home_team)} vs {html.escape(match.away_team)}",
    ]
    lines.extend(_format_team(match.home_team, h_players, lam_h))
    lines.extend(_format_team(match.away_team, a_players, lam_a))
    lines.append("\n<i>💡 Gioca il marcatore solo se il tuo bookmaker lo offre a una quota uguale o superiore alla 'Quota minima consigliata' (portieri esclusi automaticamente).</i>")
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

    p_home = 1.0 / (1.0 + math.exp(-diff / (std_dev * 0.58)))
    p_away = 1.0 - p_home
    fav_team = match.home_team if p_home >= p_away else match.away_team
    dog_team = match.away_team if p_home >= p_away else match.home_team
    abs_diff = abs(diff)

    line_total = round(proj_total) - 0.5
    line_safe_o = round(proj_total - 8.5) + 0.5
    line_tight_o = round(proj_total + 5.5) + 0.5
    h_team_line = round(proj_h - 3.5) + 0.5
    hcp_main = round(max(2.5, abs_diff)) - 0.5
    hcp_safe_dog = round(hcp_main + 6.5) - 0.5
    hcp_big = hcp_main + 5.0

    odds_dict = json.loads(match.odds_json or "{}")
    candidates = [
        {"market": f"Testa a Testa: Vince {match.home_team}", "desc": f"Vince {match.home_team} (inclusi eventuali supplementari).", "code": "HOME_WIN", "prob": p_home, "family": "ml", "keys": [f"h2h_{match.home_team}"]},
        {"market": f"Testa a Testa: Vince {match.away_team}", "desc": f"Vince {match.away_team} (inclusi eventuali supplementari).", "code": "AWAY_WIN", "prob": p_away, "family": "ml", "keys": [f"h2h_{match.away_team}"]},
        {"market": f"Handicap +{hcp_safe_dog} {dog_team}", "desc": f"{dog_team} vince oppure perde con massimo {int(hcp_safe_dog)} punti di scarto.", "code": "BASK_DOG_SAFE", "prob": 0.77, "family": "hcp_safe", "spec_bonus": 0.02, "keys": []},
        {"market": f"Handicap -{hcp_main} {fav_team}", "desc": f"{fav_team} vince con almeno {int(hcp_main)+1} punti di vantaggio.", "code": "BASK_HCP_MAIN", "prob": 0.56, "family": "hcp", "spec_bonus": 0.03, "keys": []},
        {"market": f"Handicap -{hcp_big} {fav_team}", "desc": f"Vittoria larga: {fav_team} vince di almeno {int(hcp_big)+1} punti.", "code": "BASK_HCP_BIG", "prob": 0.33, "family": "hcp_big", "spec_bonus": 0.03, "keys": []},
        {"market": f"Over {line_safe_o} Punti Totali", "desc": f"Le due squadre segnano almeno {int(line_safe_o)+1} punti complessivi.", "code": f"BASK_OVER_{line_safe_o}", "prob": 0.78, "family": "tot", "keys": []},
        {"market": f"Over {line_total} Punti Totali", "desc": f"Punteggio totale della gara di almeno {int(line_total)+1} punti.", "code": f"BASK_OVER_{line_total}", "prob": 0.57, "family": "tot", "spec_bonus": 0.02, "keys": []},
        {"market": f"Over {line_tight_o} Punti Totali", "desc": f"Partita ad altissimo ritmo: almeno {int(line_tight_o)+1} punti in due.", "code": f"BASK_OVER_{line_tight_o}", "prob": 0.35, "family": "tot_hi", "keys": []},
        {"market": f"Over {h_team_line} Punti {match.home_team}", "desc": f"{match.home_team} realizza almeno {int(h_team_line)+1} punti.", "code": "BASK_H_TT", "prob": 0.63, "family": "team_tot", "spec_bonus": 0.03, "keys": []},
    ]
    for c in candidates:
        c["odds"], c["is_value"], c["ev"], c["real_q"] = _check_value(c["prob"], odds_dict, c["keys"])

    picks = _pick_diverse_three_tiers(candidates, match_seed=match.id or 0)
    b2b_notes = []
    if match.home_b2b:
        b2b_notes.append(f"⚠️ <b>Stanchezza:</b> {html.escape(match.home_team)} ha giocato anche ieri (Back-to-Back)")
    if match.away_b2b:
        b2b_notes.append(f"⚠️ <b>Stanchezza:</b> {html.escape(match.away_team)} ha giocato anche ieri (Back-to-Back)")
    b2b_txt = ("\n• " + "\n• ".join(b2b_notes)) if b2b_notes else ""

    summary = (
        "📊 <b>QUADRO STATISTICO BASKET</b>\n"
        f"• <b>Punteggio Stimato:</b> {html.escape(match.home_team)} <code>{proj_h:.0f}</code> — <code>{proj_a:.0f}</code> {html.escape(match.away_team)} (Totale: <code>{proj_total:.0f}</code> pt)\n"
        f"• <b>{html.escape(match.home_team)}:</b> segna <code>{h_pf:.1f}</code> pt e ne concede <code>{h_pa:.1f}</code> a gara\n"
        f"• <b>{html.escape(match.away_team)}:</b> segna <code>{a_pf:.1f}</code> pt e ne concede <code>{a_pa:.1f}</code> a gara\n"
        f"• <b>Ultime 5 gare:</b> Casa {format_form_it(h_form)} | Ospite {format_form_it(a_form)}{b2b_txt}"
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
        "Playmaker": (0.19, 4.4, 0.3),
        "Guardia": (0.20, 4.2, 0.4),
        "Ala": (0.18, 5.8, 0.6),
        "Ala Grande": (0.17, 7.6, 1.0),
        "Centro": (0.16, 9.8, 1.5),
        "Esterno": (0.16, 4.8, 0.5),
    }

    def _format_team(team_name: str, players: list[dict], team_pts: float, def_mult: float, is_b2b: bool) -> list[str]:
        block = [f"\n🏀 <b>{html.escape(team_name)}</b> (Punti squadra attesi: <code>{team_pts:.0f}</code>)"]
        if not players:
            block.append("   <i>Giocatori non disponibili nei feed gratuiti per questa squadra.</i>")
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
            blk_tip = "➔ Consigliato <b>Over 0.5 Stoppate</b>" if proj_blk >= 0.80 else "stoppate basse"
            block.append(
                f"   ⭐ <b>{html.escape(p['name'])}</b> ({p['pos']})\n"
                f"      • <b>Punti attesi:</b> <code>{proj_pts}</code> ➔ Giocata prudente: <b>Over {pts_line} punti</b>\n"
                f"      • <b>Rimbalzi attesi:</b> <code>{proj_reb}</code> (Over {reb_line}) | <b>Stoppate:</b> <code>{proj_blk}</code> ({blk_tip})"
            )
        return block

    lines = [
        "🏀 <b>STATISTICHE E GIOCATE GIOCATORI BASKET</b>",
        f"🆚 {html.escape(match.home_team)} vs {html.escape(match.away_team)}",
    ]
    lines.extend(_format_team(match.home_team, h_players, h_pts_team, h_def_mult, match.home_b2b))
    lines.extend(_format_team(match.away_team, a_players, a_pts_team, a_def_mult, match.away_b2b))
    lines.append("\n<i>💡 Le linee 'Over' suggerite sono già scontate di un margine di sicurezza rispetto alla media del giocatore.</i>")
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
    surf_it = {"Hard": "Cemento", "Clay": "Terra Battuta", "Grass": "Erba"}.get(match.surface or "Hard", match.surface or "Cemento")

    candidates = [
        {"market": f"Vince {fav_name}", "desc": f"{fav_name} vince l'incontro.", "code": fav_code, "prob": fav_p, "family": "ml", "keys": [f"h2h_{fav_name}"]},
        {"market": f"{fav_name} Vince almeno 1 Set", "desc": f"Basta che {fav_name} vinca un solo set nell'incontro.", "code": fav_code, "prob": min(0.89, fav_p + 0.15), "family": "set_safe", "keys": []},
        {"market": "Over 20.5 Game Totali", "desc": "Match combattuto con almeno 21 game complessivi (es. 6-4 6-4 fa 20, 7-5 6-4 fa 22).", "code": "TENNIS_O205", "prob": min(0.80, 0.50 + balance * 0.28), "family": "games", "spec_bonus": 0.02, "keys": []},
        {"market": "Over 22.5 Game Totali", "desc": "Incontro lungo da almeno 23 game totali (tie-break o 3° set molto probabile).", "code": "TENNIS_O225", "prob": min(0.68, 0.36 + balance * 0.28), "family": "games", "spec_bonus": 0.03, "keys": []},
        {"market": "Over 2.5 Set (Si va al 3° Set)", "desc": "Entrambi vincono un set a testa e si decide al terzo set.", "code": "TENNIS_3_SETS", "prob": min(0.46, 0.22 + balance * 0.22), "family": "sets_tot", "spec_bonus": 0.04, "keys": []},
        {"market": f"Risultato Esatto Set 2-0 {fav_name}", "desc": f"{fav_name} chiude la pratica vincendo due set a zero.", "code": fav_20_code, "prob": round(min(0.66, fav_p * 0.68), 3), "family": "cs", "spec_bonus": 0.03, "keys": []},
        {"market": f"Sorpresa: Vince {dog_name}", "desc": f"Vittoria a sorpresa dello sfavorito {dog_name}.", "code": dog_code, "prob": min(p1, p2), "family": "ml_dog", "keys": [f"h2h_{dog_name}"]},
    ]
    for c in candidates:
        c["odds"], c["is_value"], c["ev"], c["real_q"] = _check_value(c["prob"], odds_dict, c["keys"])

    picks = _pick_diverse_three_tiers(candidates, match_seed=match.id or 0)
    slam_tag = " 🏆 <b>TORNEO DEL GRANDE SLAM</b>" if match.is_slam else ""
    summary = (
        "📊 <b>QUADRO STATISTICO TENNIS</b>\n"
        f"• <b>Superficie:</b> <code>{surf_it}</code>{slam_tag}\n"
        f"• <b>Favorito statistico:</b> <b>{html.escape(fav_name)}</b> (Probabilità vittoria: <code>{fav_p*100:.0f}%</code>)"
    )
    return {"picks": picks, "summary": summary, "edge_score": abs(p1 - 0.5)}


def format_match_stats_comparison(db, match: Match) -> str:
    lines = [
        "📊 <b>SCHEDA STATISTICA COMPLETA DELLA PARTITA</b>",
        f"🆚 <b>{html.escape(match.home_team)}</b> vs <b>{html.escape(match.away_team)}</b>\n",
    ]
    for side_lbl, t_name in (("🏠 SQUADRA DI CASA", match.home_team), ("✈️ SQUADRA OSPITE", match.away_team)):
        ext = _find_ext_stat(db, match.sport, match.league_code, t_name)
        internal = _find_int_stat(db, match.sport, t_name)
        lines.append(f"{side_lbl}: <b>{html.escape(t_name)}</b>")

        if internal and internal.games_played > 0:
            lines.append(
                f"  • <b>Bilancio stagionale:</b> {internal.games_played} gare ({internal.wins} Vittorie, {internal.draws} Pareggi, {internal.losses} Sconfitte)\n"
                f"  • <b>Ultime 5 partite:</b> {format_form_it(internal.recent_form)}\n"
                f"  • <b>Media realizzativa:</b> <code>{internal.gf_avg:.2f}</code> fatti / <code>{internal.ga_avg:.2f}</code> subiti a gara"
            )
            if match.sport == "football":
                lines.append(
                    f"  • <b>Rendimento 1° Tempo:</b> <code>{internal.ht_gf_avg:.2f}</code> gol fatti / <code>{internal.ht_ga_avg:.2f}</code> subiti\n"
                    f"  • <b>Tendenze Gol:</b> Over 2.5 nel <code>{internal.over_25_pct:.0f}%</code> delle gare | Entrambe segnano nel <code>{internal.btts_pct:.0f}%</code>\n"
                    f"  • <b>Corner &amp; Cartellini:</b> 🚩 <code>{internal.corners_for_avg:.1f}</code> angoli a favore | 🟨 <code>{internal.cards_for_avg:.1f}</code> cartellini a gara"
                )
        elif ext and ext.games_played > 0:
            lines.append(
                f"  • <b>Classifica esterna:</b> Posizione <code>#{ext.rank or '-'}</code> ({ext.wins}V - {ext.draws}P - {ext.losses}S)\n"
                f"  • <b>Media:</b> <code>{ext.points_for_avg:.2f}</code> fatti / <code>{ext.points_against_avg:.2f}</code> subiti"
            )
        else:
            lines.append("  • <i>Squadra di coppa/torneo senza storico sufficiente in campionato: usate stime medie della competizione.</i>")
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
