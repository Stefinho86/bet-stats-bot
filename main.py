import asyncio
import html
import logging
from datetime import datetime, time, timedelta, timezone

from telegram import Update, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

from config import BOT_TOKEN, ADMIN_CHAT_ID, LEAGUES_CONFIG, TZ, ROLLING_DAYS
from database import (
    init_db, SessionLocal, Match, TeamStat, ExternalScorer,
    MatchHistory, InternalTeamStat, InternalPlayerStat, Prediction
)
from fetchers import sync_all_data, run_diagnostics, SYNC_STATUS
from engine import (
    analyze_match, analyze_football_scorers, analyze_basketball_players, format_match_stats_comparison
)

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

GIORNI_IT = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]
STATO_IT = {
    "SCHEDULED": "In programma",
    "LIVE": "🔴 LIVE",
    "FINAL": "Terminata",
}


def format_date_it(iso_date_str: str) -> str:
    """Converte YYYY-MM-DD in formato italiano 'Dom 20/12/2026'."""
    try:
        d = datetime.strptime(iso_date_str, "%Y-%m-%d").date()
        return f"{GIORNI_IT[d.weekday()]} {d.strftime('%d/%m/%Y')}"
    except Exception:
        return iso_date_str


def format_kickoff_it(kickoff_utc: datetime | None, fallback_date: str) -> tuple[str, str]:
    """Converte kickoff_utc (naive UTC) in Ora Italiana (Europe/Rome) -> ('Dom 20/12/2026', '20:45')."""
    if not kickoff_utc:
        return format_date_it(fallback_date), "--:--"
    dt_it = kickoff_utc.replace(tzinfo=timezone.utc).astimezone(TZ)
    d_lbl = f"{GIORNI_IT[dt_it.weekday()]} {dt_it.strftime('%d/%m/%Y')}"
    t_lbl = dt_it.strftime("%H:%M")
    return d_lbl, t_lbl


async def _safe_edit(q, text: str, reply_markup=None, parse_mode="HTML"):
    try:
        await q.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
    except BadRequest as e:
        if "Message is not modified" not in str(e):
            raise


def _sync_banner() -> str:
    if SYNC_STATUS["running"]:
        return f"⏳ <b>SCARICAMENTO DATI IN CORSO</b> (avviato il {SYNC_STATUS['started_at']})... Attendi il completamento!\n\n"
    if SYNC_STATUS["last_finished"]:
        return f"✅ <i>Dati aggiornati: {SYNC_STATUS['last_finished']} (ora italiana)</i>\n\n"
    return ""


def _format_sync_done(counts: dict) -> str:
    now_it = datetime.now(TZ).strftime("%d/%m/%Y %H:%M:%S")
    return (
        f"✅ <b>Scaricamento completato! ({now_it})</b>\n"
        "Il bot è pronto all'uso.\n\n"
        f"📅 <b>Calendario prossimi 7 giorni:</b>\n"
        f"   • ⚽ Calcio: <b>{counts.get('football', 0)}</b> | 🏀 Basket: <b>{counts.get('basketball', 0)}</b> | 🎾 Tennis: <b>{counts.get('tennis', 0)}</b>\n"
        f"🧠 <b>Archivio &amp; Giocatori:</b>\n"
        f"   • Gare archiviate: <b>{counts.get('history', 0)}</b> | Squadre: <b>{counts.get('int_teams', 0)}</b>\n"
        f"   • Marcatori Esterni: <b>{counts.get('ext_scorers', 0)}</b> | Interni: <b>{counts.get('int_players', 0)}</b>"
    )


def format_match_card(match: Match, analysis: dict) -> str:
    d_it, t_it = format_kickoff_it(match.kickoff_utc, match.match_date)
    st_lbl = STATO_IT.get(match.status, match.status)
    score_str = f" (Ris: <b>{match.home_score}-{match.away_score}</b>)" if (match.home_score is not None and match.away_score is not None) else ""

    lines = [
        f"🏆 <b>{html.escape(match.league_name)}</b>",
        f"🆚 <b>{html.escape(match.home_team)}</b> vs <b>{html.escape(match.away_team)}</b>",
        f"🗓 <code>{d_it}</code> ore <code>{t_it}</code> (IT) | Stato: <code>{st_lbl}</code>{score_str}",
        "",
        analysis["summary"],
    ]

    if match.home_record or match.away_record:
        lines.append(f"📋 <b>Bilancio:</b> <code>{match.home_record or '-'}</code> vs <code>{match.away_record or '-'}</code>")

    lines.append("\n🎯 <b>LE 3 SCOMMESSE CONSIGLIATE</b>")
    tier_meta = [
        ("easy", "🟢 <b>FACILE (Basso Rischio)</b>"),
        ("medium", "🟡 <b>MEDIA (Equilibrata)</b>"),
        ("hard", "🔴 <b>DIFFICILE (Quota Alta)</b>"),
    ]
    for key, title in tier_meta:
        p = analysis["picks"][key]
        badge = f" 🔥 <b>VALUE BET (+{p['ev']*100:.1f}% EV)</b>" if p["is_value"] else ""
        lines.append(
            f"{title}\n"
            f"   ➔ <code>{html.escape(p['market'])}</code> | Prob: <b>{p['prob']*100:.0f}%</b> | Quota: <code>{p['odds']:.2f}</code>{badge}"
        )

    return "\n".join(lines)


def main_menu_kb():
    buttons = [
        [InlineKeyboardButton(cfg["label"], callback_data=f"sp|{code}")]
        for code, cfg in LEAGUES_CONFIG.items()
    ]
    buttons.append([
        InlineKeyboardButton("🔥 Top 3 Oggi", callback_data="cmd|top"),
        InlineKeyboardButton("📈 ROI Bot", callback_data="cmd|roi"),
    ])
    buttons.append([
        InlineKeyboardButton("📊 Stats (Esterne & Interne)", callback_data="st|menu"),
    ])
    buttons.append([
        InlineKeyboardButton("🔄 Sync Dati", callback_data="cmd|sync"),
        InlineKeyboardButton("🛠 Debug", callback_data="cmd|debug"),
    ])
    return InlineKeyboardMarkup(buttons)


def stats_hub_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🧠 Archivio Interno — Calcio", callback_data="st|int|football")],
        [InlineKeyboardButton("🧠 Archivio Interno — Basket", callback_data="st|int|basketball")],
        [InlineKeyboardButton("⚽ Marcatori Interni (Archivio Bot)", callback_data="st|int_pl|football")],
        [InlineKeyboardButton("🌐 Statistiche Esterne — Calcio", callback_data="st|ext|football")],
        [InlineKeyboardButton("🌐 Capocannonieri Esterni — Calcio", callback_data="st|ext_sc|football")],
        [InlineKeyboardButton("🏠 Menu Principale", callback_data="home")],
    ])


def _build_stats_hub_text() -> str:
    db = SessionLocal()
    try:
        h_cnt = db.query(MatchHistory).count()
        it_cnt = db.query(InternalTeamStat).count()
        ip_cnt = db.query(InternalPlayerStat).count()
        et_cnt = db.query(TeamStat).count()
        es_cnt = db.query(ExternalScorer).count()
    finally:
        db.close()

    return (
        f"{_sync_banner()}"
        "📊 <b>CENTRO STATISTICHE (Esterne &amp; Interne)</b>\n\n"
        f"🧠 <b>Database Interno (registrato dal bot):</b>\n"
        f"   • Partite concluse archiviate: <code>{h_cnt}</code>\n"
        f"   • Squadre profilate: <code>{it_cnt}</code> | Marcatori registrati: <code>{ip_cnt}</code>\n\n"
        f"🌐 <b>Database Esterno (API):</b>\n"
        f"   • Squadre con medie stagionali: <code>{et_cnt}</code>\n"
        f"   • Capocannonieri esterni: <code>{es_cnt}</code>"
    )


def _home_text() -> str:
    now_it = datetime.now(TZ).strftime("%d/%m/%Y %H:%M")
    return (
        f"{_sync_banner()}"
        f"👋 <b>Bet Stats Bot — Menu Principale</b>\n"
        f"🕒 Ora italiana: <code>{now_it}</code>\n\n"
        "• ⚽ <b>Calcio</b>: 18 paesi, coppe, UEFA, FIFA + <i>Probabili Marcatori</i>\n"
        "• 🏀 <b>Basket</b>: NBA, Italia, Coppe Europee + <i>Giocatori (Punti/Rimbalzi/Stoppate)</i>\n"
        "• 🎾 <b>Tennis</b>: Grand Slam, ATP, WTA, Challenger\n\n"
        "Scegli una sezione:"
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(_home_text(), parse_mode="HTML", reply_markup=main_menu_kb())


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(_build_stats_hub_text(), parse_mode="HTML", reply_markup=stats_hub_kb())


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if SYNC_STATUS["running"]:
        txt = f"⏳ <b>Scaricamento già in corso</b> (avviato il {SYNC_STATUS['started_at']}).\nAttendi il messaggio di completamento!"
        if update.message:
            await update.message.reply_text(txt, parse_mode="HTML", reply_markup=main_menu_kb())
        else:
            await _safe_edit(update.callback_query, txt, reply_markup=main_menu_kb())
        return

    wait_txt = "⏳ <b>Scaricamento dati in corso...</b>\nSto aggiornando calendario 7 giorni, Archivio Interno e Giocatori. Ti avviso appena ho finito!"
    if update.message:
        msg = await update.message.reply_text(wait_txt, parse_mode="HTML")
        counts = await asyncio.to_thread(sync_all_data)
        await msg.edit_text(_format_sync_done(counts), parse_mode="HTML", reply_markup=main_menu_kb())
    else:
        await _safe_edit(update.callback_query, wait_txt)
        counts = await asyncio.to_thread(sync_all_data)
        await _safe_edit(update.callback_query, _format_sync_done(counts), reply_markup=main_menu_kb())


async def cmd_debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message:
        msg = await update.message.reply_text("⏳ Eseguo diagnostica live...")
        report = await asyncio.to_thread(run_diagnostics)
        await msg.edit_text(report, parse_mode="HTML", reply_markup=main_menu_kb())
    else:
        await _safe_edit(update.callback_query, "⏳ Eseguo diagnostica live...")
        report = await asyncio.to_thread(run_diagnostics)
        await _safe_edit(update.callback_query, report, reply_markup=main_menu_kb())


def _build_top_message() -> str:
    db = SessionLocal()
    try:
        today_iso = datetime.now(TZ).strftime("%Y-%m-%d")
        today_it = format_date_it(today_iso)
        matches = db.query(Match).filter_by(match_date=today_iso, status="SCHEDULED").all()
        if not matches:
            return f"{_sync_banner()}📭 Nessuna partita ancora da iniziare per oggi (<code>{today_it}</code>). Premi <b>🔄 Sync Dati</b> o esplora i prossimi giorni."

        scored = []
        for m in matches:
            res = analyze_match(db, m, save_predictions=True)
            scored.append((res["edge_score"], m, res))

        scored.sort(key=lambda x: x[0], reverse=True)
        top3 = scored[:3]

        lines = [f"{_sync_banner()}🔥 <b>TOP 3 PARTITE DI OGGI ({today_it})</b>\n<i>Gli scarti statistici più netti:</i>\n"]
        for idx, (_, m, res) in enumerate(top3, start=1):
            _, t_it = format_kickoff_it(m.kickoff_utc, m.match_date)
            easy = res["picks"]["easy"]
            med = res["picks"]["medium"]
            lines.append(
                f"<b>{idx}. {html.escape(m.home_team)} vs {html.escape(m.away_team)}</b> (ore {t_it} - {html.escape(m.league_name)})\n"
                f"   🟢 <code>{html.escape(easy['market'])}</code> ({easy['prob']*100:.0f}% | @{easy['odds']:.2f})\n"
                f"   🟡 <code>{html.escape(med['market'])}</code> ({med['prob']*100:.0f}% | @{med['odds']:.2f})\n"
            )
        return "\n".join(lines)
    finally:
        db.close()


async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = _build_top_message()
    if update.message:
        await update.message.reply_text(txt, parse_mode="HTML", reply_markup=main_menu_kb())
    else:
        await _safe_edit(update.callback_query, txt, reply_markup=main_menu_kb())


def _build_roi_message() -> str:
    db = SessionLocal()
    try:
        graded = db.query(Prediction).filter(Prediction.outcome.in_(["WON", "LOST"])).all()
        if not graded:
            return "📊 <b>Tracker ROI</b>\n\nAncora nessun pronostico concluso e verificato. Apri le partite di oggi: domani alle 06:00 (ora italiana) il bot calcolerà automaticamente vincite e ROI!"

        lines = ["📈 <b>RENDIMENTO STORICO DEL BOT (Paper Trading)</b>\n"]
        for tier, label in [("easy", "🟢 Facili"), ("medium", "🟡 Medie"), ("hard", "🔴 Difficili")]:
            sub = [p for p in graded if p.tier == tier]
            if not sub:
                continue
            wins = sum(1 for p in sub if p.outcome == "WON")
            profit = sum(p.profit for p in sub)
            roi = (profit / len(sub)) * 100
            lines.append(
                f"{label}: <b>{wins}/{len(sub)}</b> vinte ({wins/len(sub)*100:.0f}%) | Profit: <code>{profit:+.2f}u</code> | ROI: <code>{roi:+.1f}%</code>"
            )
        return "\n".join(lines)
    finally:
        db.close()


async def cmd_roi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = _build_roi_message()
    if update.message:
        await update.message.reply_text(txt, parse_mode="HTML", reply_markup=main_menu_kb())
    else:
        await _safe_edit(update.callback_query, txt, reply_markup=main_menu_kb())


def _run_scorers_sync(match_id: int) -> str:
    db = SessionLocal()
    try:
        m = db.query(Match).filter_by(id=match_id).first()
        return analyze_football_scorers(db, m) if m else "Partita non trovata."
    finally:
        db.close()


def _run_bask_players_sync(match_id: int) -> str:
    db = SessionLocal()
    try:
        m = db.query(Match).filter_by(id=match_id).first()
        return analyze_basketball_players(db, m) if m else "Partita non trovata."
    finally:
        db.close()


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    parts = q.data.split("|")
    action = parts[0]

    if action == "home":
        await _safe_edit(q, _home_text(), reply_markup=main_menu_kb())
        return

    if action == "cmd":
        if parts[1] == "top":
            await cmd_top(update, context)
        elif parts[1] == "roi":
            await cmd_roi(update, context)
        elif parts[1] == "sync":
            await cmd_sync(update, context)
        elif parts[1] == "debug":
            await cmd_debug(update, context)
        return

    if action == "st":
        sub = parts[1]
        back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Centro Statistiche", callback_data="st|menu")]])
        if sub == "menu":
            await _safe_edit(q, _build_stats_hub_text(), reply_markup=stats_hub_kb())
            return

        db = SessionLocal()
        try:
            if sub == "int":
                sport = parts[2]
                rows = (
                    db.query(InternalTeamStat)
                    .filter_by(sport=sport)
                    .order_by(InternalTeamStat.games_played.desc(), InternalTeamStat.gf_avg.desc())
                    .limit(15)
                    .all()
                )
                title = "⚽ CALCIO" if sport == "football" else "🏀 BASKET"
                if not rows:
                    txt = f"🧠 <b>ARCHIVIO INTERNO — {title}</b>\n\nAncora nessuna partita conclusa archiviata. Premi 🔄 Sync Dati."
                else:
                    lines = [f"🧠 <b>ARCHIVIO INTERNO — {title} (Top 15 Squadre)</b>\n"]
                    for r in rows:
                        extra = f" | Corner: <code>{r.corners_for_avg:.1f}</code> | O2.5: <code>{r.over_25_pct:.0f}%</code>" if sport == "football" else ""
                        lines.append(
                            f"• <b>{html.escape(r.team_name)}</b> ({r.games_played}G: {r.wins}V-{r.draws}P-{r.losses}S) — "
                            f"Media <code>{r.gf_avg:.2f}</code>/<code>{r.ga_avg:.2f}</code> | <code>{r.recent_form}</code>{extra}"
                        )
                    txt = "\n".join(lines)
                await _safe_edit(q, txt, reply_markup=back_kb)
                return

            if sub == "int_pl":
                rows = (
                    db.query(InternalPlayerStat)
                    .filter_by(sport="football")
                    .order_by(InternalPlayerStat.goals.desc())
                    .limit(20)
                    .all()
                )
                if not rows:
                    txt = "⚽ <b>MARCATORI INTERNI (Archivio Bot)</b>\n\nNessun gol ancora registrato nei tabellini archiviati."
                else:
                    lines = ["⚽ <b>TOP MARCATORI REGISTRATI DAL BOT</b>\n"]
                    for idx, r in enumerate(rows, start=1):
                        lines.append(f"{idx}. <b>{html.escape(r.player_name)}</b> ({html.escape(r.team_name)}) — <code>{r.goals}</code> gol")
                    txt = "\n".join(lines)
                await _safe_edit(q, txt, reply_markup=back_kb)
                return

            if sub == "ext":
                sport = parts[2]
                rows = (
                    db.query(TeamStat)
                    .filter_by(sport=sport)
                    .order_by(TeamStat.points_for_avg.desc())
                    .limit(15)
                    .all()
                )
                if not rows:
                    txt = "🌐 <b>STATISTICHE ESTERNE</b>\n\nLe statistiche stagionali complete sono attive nell'Archivio Interno!"
                else:
                    lines = ["🌐 <b>TOP ATTACCHI (Statistiche Esterne)</b>\n"]
                    for r in rows:
                        lines.append(
                            f"• <b>{html.escape(r.team_name)}</b> ({r.league_code}) — <code>{r.points_for_avg:.2f}</code> fatti / <code>{r.points_against_avg:.2f}</code> subiti ({r.games_played}G)"
                        )
                    txt = "\n".join(lines)
                await _safe_edit(q, txt, reply_markup=back_kb)
                return

            if sub == "ext_sc":
                rows = db.query(ExternalScorer).order_by(ExternalScorer.goals.desc()).limit(20).all()
                if not rows:
                    txt = "🌐 <b>CAPOCANNONIERI ESTERNI</b>\n\nAncora vuoti. Premi 🔄 Sync Dati."
                else:
                    lines = ["🌐 <b>TOP CAPOCANNONIERI ESTERNI</b>\n"]
                    for idx, r in enumerate(rows, start=1):
                        lines.append(
                            f"{idx}. <b>{html.escape(r.player_name)}</b> ({html.escape(r.team_name)}) — <code>{r.goals}</code> gol"
                        )
                    txt = "\n".join(lines)
                await _safe_edit(q, txt, reply_markup=back_kb)
                return
        finally:
            db.close()
        return

    if action == "sp":
        sport = parts[1]
        countries = LEAGUES_CONFIG[sport]["countries"]
        items = list(countries.items())
        kb = []
        for i in range(0, len(items), 2):
            row = [InlineKeyboardButton(items[i][1]["label"], callback_data=f"ct|{sport}|{items[i][0]}")]
            if i + 1 < len(items):
                row.append(InlineKeyboardButton(items[i + 1][1]["label"], callback_data=f"ct|{sport}|{items[i + 1][0]}"))
            kb.append(row)
        kb.append([InlineKeyboardButton("⬅️ Menu Principale", callback_data="home")])
        await _safe_edit(
            q,
            f"{_sync_banner()}{LEAGUES_CONFIG[sport]['label']} — Seleziona Paese / Competizione:",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return

    if action == "ct":
        sport, c_code = parts[1], parts[2]
        c_cfg = LEAGUES_CONFIG[sport]["countries"][c_code]
        kb = [
            [InlineKeyboardButton(f"🏆 {l['name']}", callback_data=f"lg|{sport}|{c_code}|{l['code']}")]
            for l in c_cfg["leagues"]
        ]
        kb.append([InlineKeyboardButton("⬅️ Indietro", callback_data=f"sp|{sport}")])
        await _safe_edit(
            q,
            f"{c_cfg['label']} — Seleziona Campionato / Coppa:",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return

    if action == "lg":
        sport, c_code, league_code = parts[1], parts[2], parts[3]
        today = datetime.now(TZ).date()
        db = SessionLocal()
        try:
            kb = []
            for i in range(ROLLING_DAYS):
                d = today + timedelta(days=i)
                d_str = d.strftime("%Y-%m-%d")
                if league_code == "slam":
                    cnt = db.query(Match).filter_by(sport="tennis", is_slam=True, match_date=d_str).count()
                else:
                    cnt = db.query(Match).filter_by(sport=sport, league_code=league_code, match_date=d_str).count()
                giorno_it = f"{GIORNI_IT[d.weekday()]} {d.strftime('%d/%m/%Y')}"
                label = f"📅 {giorno_it} ({cnt} gare)"
                kb.append([InlineKeyboardButton(label, callback_data=f"dy|{sport}|{c_code}|{league_code}|{d_str}")])
            kb.append([InlineKeyboardButton("⬅️ Indietro", callback_data=f"ct|{sport}|{c_code}")])
            await _safe_edit(q, "Seleziona il giorno (prossimi 7 giorni — ora italiana):", reply_markup=InlineKeyboardMarkup(kb))
        finally:
            db.close()
        return

    if action == "dy":
        sport, c_code, league_code, d_str = parts[1], parts[2], parts[3], parts[4]
        d_it = format_date_it(d_str)
        db = SessionLocal()
        try:
            if league_code == "slam":
                matches = db.query(Match).filter_by(sport="tennis", is_slam=True, match_date=d_str).order_by(Match.kickoff_utc.asc()).all()
            else:
                matches = db.query(Match).filter_by(sport=sport, league_code=league_code, match_date=d_str).order_by(Match.kickoff_utc.asc()).all()

            if not matches:
                kb = [[InlineKeyboardButton("⬅️ Cambia Giorno", callback_data=f"lg|{sport}|{c_code}|{league_code}")]]
                await _safe_edit(q, f"Nessuna partita in programma per <code>{d_it}</code>.", reply_markup=InlineKeyboardMarkup(kb))
                return

            kb = []
            for m in matches[:25]:
                _, t_it = format_kickoff_it(m.kickoff_utc, m.match_date)
                btn_lbl = f"🕒 {t_it} | {m.home_team} vs {m.away_team}"
                kb.append([InlineKeyboardButton(btn_lbl, callback_data=f"mt|{m.id}|{c_code}")])
            kb.append([InlineKeyboardButton("⬅️ Cambia Giorno", callback_data=f"lg|{sport}|{c_code}|{league_code}")])
            await _safe_edit(q, f"📅 Partite di <b>{d_it}</b> (ora italiana) — clicca per statistiche e 3 scommesse:", reply_markup=InlineKeyboardMarkup(kb))
        finally:
            db.close()
        return

    if action == "mt":
        match_id = int(parts[1])
        c_code = parts[2] if len(parts) > 2 else "it"
        db = SessionLocal()
        try:
            m = db.query(Match).filter_by(id=match_id).first()
            if not m:
                await _safe_edit(q, "Partita non più disponibile.", reply_markup=main_menu_kb())
                return
            analysis = analyze_match(db, m, save_predictions=True)
            card = format_match_card(m, analysis)
            back_league = "slam" if (m.sport == "tennis" and c_code == "slam") else m.league_code

            kb = []
            if m.sport == "football":
                kb.append([InlineKeyboardButton("⚽ Probabili Marcatori", callback_data=f"sc|{m.id}|{c_code}")])
            elif m.sport == "basketball":
                kb.append([InlineKeyboardButton("🏀 Giocatori (Punti · Rimbalzi · Stoppate)", callback_data=f"pl|{m.id}|{c_code}")])
            kb.append([InlineKeyboardButton("📊 Stats Esterne vs Interne", callback_data=f"ms|{m.id}|{c_code}")])
            kb.append([InlineKeyboardButton("⬅️ Torna alle partite", callback_data=f"dy|{m.sport}|{c_code}|{back_league}|{m.match_date}")])
            kb.append([InlineKeyboardButton("🏠 Menu Principale", callback_data="home")])
            await _safe_edit(q, card, reply_markup=InlineKeyboardMarkup(kb))
        finally:
            db.close()
        return

    if action == "ms":
        match_id = int(parts[1])
        c_code = parts[2] if len(parts) > 2 else "it"
        db = SessionLocal()
        try:
            m = db.query(Match).filter_by(id=match_id).first()
            txt = format_match_stats_comparison(db, m) if m else "Partita non trovata."
        finally:
            db.close()
        kb = [
            [InlineKeyboardButton("⬅️ Torna alla Scheda Partita", callback_data=f"mt|{match_id}|{c_code}")],
            [InlineKeyboardButton("🏠 Menu Principale", callback_data="home")],
        ]
        await _safe_edit(q, txt, reply_markup=InlineKeyboardMarkup(kb))
        return

    if action == "sc":
        match_id = int(parts[1])
        c_code = parts[2] if len(parts) > 2 else "it"
        await _safe_edit(q, "⏳ Analisi probabili marcatori in corso...")
        txt = await asyncio.to_thread(_run_scorers_sync, match_id)
        kb = [
            [InlineKeyboardButton("⬅️ Torna alla Scheda Partita", callback_data=f"mt|{match_id}|{c_code}")],
            [InlineKeyboardButton("🏠 Menu Principale", callback_data="home")],
        ]
        await _safe_edit(q, txt, reply_markup=InlineKeyboardMarkup(kb))
        return

    if action == "pl":
        match_id = int(parts[1])
        c_code = parts[2] if len(parts) > 2 else "us"
        await _safe_edit(q, "⏳ Calcolo proiezioni Punti, Rimbalzi e Stoppate in corso...")
        txt = await asyncio.to_thread(_run_bask_players_sync, match_id)
        kb = [
            [InlineKeyboardButton("⬅️ Torna alla Scheda Partita", callback_data=f"mt|{match_id}|{c_code}")],
            [InlineKeyboardButton("🏠 Menu Principale", callback_data="home")],
        ]
        await _safe_edit(q, txt, reply_markup=InlineKeyboardMarkup(kb))


async def job_daily_sync(context: ContextTypes.DEFAULT_TYPE):
    notify_msg = None
    if ADMIN_CHAT_ID:
        try:
            now_it = datetime.now(TZ).strftime("%d/%m/%Y %H:%M:%S")
            notify_msg = await context.bot.send_message(
                chat_id=int(ADMIN_CHAT_ID),
                text=f"⏳ <b>Scaricamento dati in corso...</b> ({now_it})\nAttendi il messaggio di conferma prima di usare il bot.",
                parse_mode="HTML",
            )
        except Exception as e:
            logger.warning("Impossibile inviare avvio sync a ADMIN_CHAT_ID: %s", e)

    counts = await asyncio.to_thread(sync_all_data)
    if counts.get("already_running"):
        return

    done_txt = _format_sync_done(counts)
    if notify_msg:
        try:
            await notify_msg.edit_text(done_txt, parse_mode="HTML", reply_markup=main_menu_kb())
        except Exception:
            pass
    elif ADMIN_CHAT_ID:
        try:
            await context.bot.send_message(chat_id=int(ADMIN_CHAT_ID), text=done_txt, parse_mode="HTML", reply_markup=main_menu_kb())
        except Exception:
            pass


async def job_morning_top(context: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_CHAT_ID:
        return
    txt = _build_top_message()
    await context.bot.send_message(chat_id=int(ADMIN_CHAT_ID), text=txt, parse_mode="HTML", reply_markup=main_menu_kb())


async def post_init(app: Application):
    await app.bot.set_my_commands([
        BotCommand("start", "Menu principale (Sport e Campionati)"),
        BotCommand("top", "Top 3 partite migliori di oggi"),
        BotCommand("stats", "Centro Statistiche (Esterne & Interne)"),
        BotCommand("roi", "Rendimento storico del bot (ROI)"),
        BotCommand("sync", "Aggiorna subito tutti i dati"),
        BotCommand("debug", "Diagnostica API e stato database"),
    ])


def main():
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN mancante! Inseriscilo nelle Variables di Railway.")
        return

    init_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("sync", cmd_sync))
    app.add_handler(CommandHandler("top", cmd_top))
    app.add_handler(CommandHandler("roi", cmd_roi))
    app.add_handler(CommandHandler("debug", cmd_debug))
    app.add_handler(CallbackQueryHandler(handle_callback))

    app.job_queue.run_once(job_daily_sync, when=5)
    app.job_queue.run_daily(job_daily_sync, time=time(hour=6, minute=0, tzinfo=TZ))
    app.job_queue.run_daily(job_morning_top, time=time(hour=9, minute=0, tzinfo=TZ))

    logger.info("Bot avviato e in ascolto...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
