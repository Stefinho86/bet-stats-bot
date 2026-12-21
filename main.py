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
from fetchers import sync_all_data, run_diagnostics, SYNC_STATUS, apply_upcoming
from engine import (
    analyze_match, analyze_football_scorers, analyze_basketball_players,
    format_match_stats_comparison, format_form_it
)

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

GIORNI_IT = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]
STATO_IT = {
    "SCHEDULED": "In programma",
    "LIVE": "🔴 IN CORSO",
    "FINAL": "Terminata",
}


def format_date_it(iso_date_str: str) -> str:
    try:
        d = datetime.strptime(iso_date_str, "%Y-%m-%d").date()
        return f"{GIORNI_IT[d.weekday()]} {d.strftime('%d/%m/%Y')}"
    except Exception:
        return iso_date_str


def format_kickoff_it(kickoff_utc: datetime | None, fallback_date: str) -> tuple[str, str]:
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
        return f"⏳ <b>SCARICAMENTO DATI IN CORSO</b> (avviato il {SYNC_STATUS['started_at']})... Attendi il messaggio di fine!\n\n"
    if SYNC_STATUS["last_finished"]:
        return f"✅ <i>Dati aggiornati al {SYNC_STATUS['last_finished']}</i>\n\n"
    return ""


def _format_sync_done(counts: dict) -> str:
    now_it = datetime.now(TZ).strftime("%d/%m/%Y %H:%M:%S")
    return (
        f"✅ <b>Scaricamento completato! ({now_it})</b>\n"
        "Il bot è aggiornato e pronto all'uso.\n\n"
        f"📅 <b>Partite nei prossimi 7 giorni:</b>\n"
        f"   • ⚽ Calcio: <b>{counts.get('football', 0)}</b> | 🏀 Basket: <b>{counts.get('basketball', 0)}</b> | 🎾 Tennis: <b>{counts.get('tennis', 0)}</b>\n"
        f"🧠 <b>Database Statistiche:</b>\n"
        f"   • Partite storiche analizzate: <b>{counts.get('history', 0)}</b> ({counts.get('int_teams', 0)} squadre)\n"
        f"   • Marcatori stagionali (senza portieri): <b>{counts.get('ext_scorers', 0)}</b>"
    )


def format_match_card(match: Match, analysis: dict) -> str:
    d_it, t_it = format_kickoff_it(match.kickoff_utc, match.match_date)
    st_lbl = STATO_IT.get(match.status, match.status)
    score_str = f" — Risultato: <b>{match.home_score}-{match.away_score}</b>" if (match.home_score is not None and match.away_score is not None) else ""

    lines = [
        f"🏆 <b>{html.escape(match.league_name)}</b>",
        f"🆚 <b>{html.escape(match.home_team)}</b> vs <b>{html.escape(match.away_team)}</b>",
        f"🗓 <code>{d_it}</code> ore <code>{t_it}</code> | {st_lbl}{score_str}",
        "",
        analysis["summary"],
        "\n🎯 <b>LE 3 SCOMMESSE CONSIGLIATE DALLE STATISTICHE</b>",
    ]

    tier_meta = [
        ("easy", "🟢 <b>1. GIOCATA PRUDENTE (Alta Probabilità)</b>"),
        ("medium", "🟡 <b>2. GIOCATA EQUILIBRATA (Rischio Medio)</b>"),
        ("hard", "🔴 <b>3. GIOCATA AMBIZIOSA (Quota Alta)</b>"),
    ]
    for key, title in tier_meta:
        p = analysis["picks"][key]
        q_lbl = "Quota bookmaker" if p.get("real_q") else "Quota stimata"
        badge = f"\n   🔥 <b>OCCASIONE VALUE BET (+{p['ev']*100:.0f}% vantaggio sulla quota!)</b>" if p["is_value"] else ""
        desc_line = f"\n   💡 <i>Cosa significa: {html.escape(p['desc'])}</i>" if p.get("desc") else ""
        why_line = f"\n   🧠 <i>Perché: {html.escape(p.get('why') or '')}</i>" if p.get("why") else ""
        lines.append(
            f"\n{title}\n"
            f"   👉 <b>{html.escape(p['market'])}</b>\n"
            f"   📈 Probabilità stimata: <b>{p['prob']*100:.0f}%</b> | {q_lbl}: <code>{p['odds']:.2f}</code>"
            f"{desc_line}{why_line}{badge}"
        )

    return "\n".join(lines)


def main_menu_kb():
    buttons = [
        [InlineKeyboardButton(cfg["label"], callback_data=f"sp|{code}")]
        for code, cfg in LEAGUES_CONFIG.items()
    ]
    buttons.append([
        InlineKeyboardButton("🔥 Top 3 Partite Oggi", callback_data="cmd|top"),
        InlineKeyboardButton("📈 Rendimento ROI", callback_data="cmd|roi"),
    ])
    buttons.append([
        InlineKeyboardButton("📊 Consulta Statistiche Squadre & Marcatori", callback_data="st|menu"),
    ])
    buttons.append([
        InlineKeyboardButton("🔄 Aggiorna Dati (Sync)", callback_data="cmd|sync"),
        InlineKeyboardButton("🛠 Diagnostica", callback_data="cmd|debug"),
    ])
    return InlineKeyboardMarkup(buttons)


def stats_hub_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🧠 INTERNE — Squadre Calcio", callback_data="st|int|football")],
        [InlineKeyboardButton("📡 ESTERNE — Squadre Calcio", callback_data="st|ext|football")],
        [InlineKeyboardButton("🧠 INTERNE — Squadre Basket", callback_data="st|int|basketball")],
        [InlineKeyboardButton("📡 ESTERNE — Squadre Basket", callback_data="st|ext|basketball")],
        [InlineKeyboardButton("📡 ESTERNI — Capocannonieri stagionali", callback_data="st|ext_sc|football")],
        [InlineKeyboardButton("🧠 INTERNI — Marcatori dai tabellini", callback_data="st|int_pl|football")],
        [InlineKeyboardButton("🏠 Menu Principale", callback_data="home")],
    ])


def _build_stats_hub_text() -> str:
    db = SessionLocal()
    try:
        h_cnt = db.query(MatchHistory).count()
        it_cnt = db.query(InternalTeamStat).count()
        ip_cnt = db.query(InternalPlayerStat).count()
        es_cnt = db.query(ExternalScorer).count()
    finally:
        db.close()

    return (
        f"{_sync_banner()}"
        "📊 <b>ARCHIVIO STATISTICHE DEL BOT</b>\n\n"
        f"Il bot conserva in memoria tutte le partite concluse per calcolare medie gol, calci d'angolo, cartellini e stato di forma:\n\n"
        f"• 🧠 <b>Interne:</b> <code>{h_cnt}</code> partite archiviate, <code>{it_cnt}</code> squadre, <code>{ip_cnt}</code> marcatori dai tabellini\n"
        f"• 📡 <b>Esterne:</b> <code>{es_cnt}</code> capocannonieri dai feed di stagione\n\n"
        "Interne e esterne sono due elenchi separati. Non vengono mischiate."
    )


def _home_text() -> str:
    now_it = datetime.now(TZ).strftime("%d/%m/%Y %H:%M")
    return (
        f"{_sync_banner()}"
        f"👋 <b>Bet Stats Bot — Menu Principale</b>\n"
        f"🕒 Ora italiana: <code>{now_it}</code>\n\n"
        "• ⚽ <b>Calcio</b>: 18 paesi, Coppe, UEFA e FIFA + <i>Probabili Marcatori</i>\n"
        "• 🏀 <b>Basket</b>: NBA, Serie A LBA e Coppe Europee + <i>Punti/Rimbalzi/Stoppate Giocatori</i>\n"
        "• 🎾 <b>Tennis</b>: Slam, ATP, WTA, Challenger/ITF\n\n"
        "Seleziona uno sport per vedere il calendario dei prossimi 7 giorni:"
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

    wait_txt = "⏳ <b>Scaricamento dati in corso...</b>\nSto aggiornando calendario 7 giorni (Calcio, Basket, Tennis), statistiche e marcatori. Ti avviso appena ho finito!"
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
        matches = apply_upcoming(db.query(Match).filter_by(match_date=today_iso)).all()
        if not matches:
            return f"{_sync_banner()}📭 Nessuna partita ancora da iniziare per oggi (<code>{today_it}</code>). Esplora le gare di domani dal menu sport!"

        scored = []
        for m in matches:
            res = analyze_match(db, m, save_predictions=True)
            scored.append((res["edge_score"], m, res))

        scored.sort(key=lambda x: x[0], reverse=True)
        top3 = scored[:3]

        lines = [f"{_sync_banner()}🔥 <b>LE 3 PARTITE PIÙ INTERESSANTI DI OGGI ({today_it})</b>\n"]
        for idx, (_, m, res) in enumerate(top3, start=1):
            _, t_it = format_kickoff_it(m.kickoff_utc, m.match_date)
            easy = res["picks"]["easy"]
            med = res["picks"]["medium"]
            lines.append(
                f"<b>{idx}. {html.escape(m.home_team)} vs {html.escape(m.away_team)}</b> (ore {t_it} — {html.escape(m.league_name)})\n"
                f"   🟢 Prudente: <b>{html.escape(easy['market'])}</b> ({easy['prob']*100:.0f}% | Quota {easy['odds']:.2f})\n"
                f"   <i>{html.escape((easy.get('why') or '')[:240])}</i>\n"
                f"   🟡 Media: <b>{html.escape(med['market'])}</b> ({med['prob']*100:.0f}% | Quota {med['odds']:.2f})\n"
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
            return "📊 <b>Rendimento Storico (ROI)</b>\n\nAncora nessun pronostico concluso e verificato. Ogni mattina alle 06:00 il bot controlla i risultati finali delle partite che hai consultato e calcola automaticamente percentuale di vincita e profitto!"

        lines = ["📈 <b>RENDIMENTO REALE DEI CONSIGLI DEL BOT</b>\n"]
        for tier, label in [("easy", "🟢 Giocate Prudenti"), ("medium", "🟡 Giocate Equilibrate"), ("hard", "🔴 Giocate Ambiziose")]:
            sub = [p for p in graded if p.tier == tier]
            if not sub:
                continue
            wins = sum(1 for p in sub if p.outcome == "WON")
            profit = sum(p.profit for p in sub)
            roi = (profit / len(sub)) * 100
            lines.append(
                f"{label}: <b>{wins} vinte su {len(sub)}</b> ({wins/len(sub)*100:.0f}%)\n"
                f"   ➔ Bilancio: <code>{profit:+.2f} unità</code> | Resa (ROI): <code>{roi:+.1f}%</code>\n"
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
        back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Torna al Centro Statistiche", callback_data="st|menu")]])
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
                title = "CALCIO" if sport == "football" else "BASKET"
                unit_lbl = "gol" if sport == "football" else "pt"
                if not rows:
                    txt = f"🧠 <b>STATISTICHE INTERNE — {title}</b>\n\nAncora nessuna partita nell'archivio del bot."
                else:
                    lines = [f"🧠 <b>STATISTICHE INTERNE — {title}</b>", "<i>Solo partite finite archiviate dal bot.</i>\n"]
                    for r in rows:
                        extra = f" | Angoli: <code>{r.corners_for_avg:.1f}</code> | Over 2.5: <code>{r.over_25_pct:.0f}%</code>" if sport == "football" else ""
                        lines.append(
                            f"• <b>{html.escape(r.team_name)}</b> ({r.games_played} gare: {r.wins}V-{r.draws}P-{r.losses}S)\n"
                            f"   Media interna: <code>{r.gf_avg:.2f}</code> {unit_lbl} fatti / <code>{r.ga_avg:.2f}</code> subiti{extra}"
                        )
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
                title = "CALCIO" if sport == "football" else "BASKET"
                unit_lbl = "gol" if sport == "football" else "pt"
                if not rows:
                    txt = f"📡 <b>STATISTICHE ESTERNE — {title}</b>\n\nNessuna classifica dai feed. Premi Aggiorna Dati."
                else:
                    lines = [f"📡 <b>STATISTICHE ESTERNE — {title}</b>", "<i>Classifiche e medie scaricate dai feed, non dall'archivio del bot.</i>\n"]
                    for r in rows:
                        lines.append(
                            f"• <b>{html.escape(r.team_name)}</b> (#{r.rank or '-'}, {r.games_played} gare: {r.wins}V-{r.draws}P-{r.losses}S)\n"
                            f"   Media esterna: <code>{r.points_for_avg:.2f}</code> {unit_lbl} fatti / <code>{r.points_against_avg:.2f}</code> subiti"
                        )
                    txt = "\n".join(lines)
                await _safe_edit(q, txt, reply_markup=back_kb)
                return

            if sub == "int_pl":
                rows = db.query(InternalPlayerStat).filter_by(sport="football").order_by(InternalPlayerStat.goals.desc()).limit(20).all()
                if not rows:
                    txt = "🧠 <b>MARCATORI INTERNI</b>\n\nQuesta lista si riempie con i gol letti nei tabellini che il bot archivia. È separata dai capocannonieri esterni."
                else:
                    lines = ["🧠 <b>MARCATORI INTERNI — tabellini archiviati</b>\n"]
                    for idx, r in enumerate(rows, start=1):
                        lines.append(f"{idx}. <b>{html.escape(r.player_name)}</b> ({html.escape(r.team_name)}) — <b>{r.goals} gol</b>")
                    txt = "\n".join(lines)
                await _safe_edit(q, txt, reply_markup=back_kb)
                return

            if sub == "ext_sc":
                rows = db.query(ExternalScorer).order_by(ExternalScorer.goals.desc()).limit(20).all()
                if not rows:
                    txt = "📡 <b>CAPOCANNONIERI ESTERNI</b>\n\nPremi Aggiorna Dati per caricare i gol di stagione dai feed. Non include l'archivio interno."
                else:
                    lines = ["📡 <b>CAPOCANNONIERI ESTERNI — stagione dai feed</b>\n"]
                    for idx, r in enumerate(rows, start=1):
                        lines.append(f"{idx}. <b>{html.escape(r.player_name)}</b> ({html.escape(r.team_name)}) — <b>{r.goals} gol</b>")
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
        await _safe_edit(q, f"{_sync_banner()}{LEAGUES_CONFIG[sport]['label']} — Seleziona Nazione o Circuito:", reply_markup=InlineKeyboardMarkup(kb))
        return

    if action == "ct":
        sport, c_code = parts[1], parts[2]
        c_cfg = LEAGUES_CONFIG[sport]["countries"][c_code]
        kb = [[InlineKeyboardButton(f"🏆 {l['name']}", callback_data=f"lg|{sport}|{c_code}|{l['code']}")] for l in c_cfg["leagues"]]
        kb.append([InlineKeyboardButton("⬅️ Indietro", callback_data=f"sp|{sport}")])
        await _safe_edit(q, f"{c_cfg['label']} — Seleziona Competizione:", reply_markup=InlineKeyboardMarkup(kb))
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
                    cnt = apply_upcoming(db.query(Match).filter_by(sport="tennis", is_slam=True, match_date=d_str)).count()
                else:
                    cnt = apply_upcoming(db.query(Match).filter_by(sport=sport, league_code=league_code, match_date=d_str)).count()
                giorno_it = f"{GIORNI_IT[d.weekday()]} {d.strftime('%d/%m/%Y')}"
                kb.append([InlineKeyboardButton(f"📅 {giorno_it} ({cnt} partite)", callback_data=f"dy|{sport}|{c_code}|{league_code}|{d_str}")])
            kb.append([InlineKeyboardButton("⬅️ Indietro", callback_data=f"ct|{sport}|{c_code}")])
            note = ""
            if sport == "tennis" and league_code in ("atp", "slam"):
                note = "\n\nSe i conteggi sono 0, ATP e Slam sono in pausa. I match veri sono in <b>Challenger</b> (include ITF e UTR) e nel tabellone <b>WTA</b>."
            elif sport == "tennis" and league_code == "challenger":
                note = "\n\nQui entrano Challenger, ITF e UTR maschili: a fine dicembre è il circuito che gioca davvero."
            elif sport == "tennis" and league_code == "wta":
                note = "\n\nQui entrano WTA e i tabelloni ITF/UTR femminili."
            await _safe_edit(q, "Seleziona il giorno (da oggi, ora italiana, 7 giorni). Il giorno passato sparisce da solo. Una partita sparisce appena è iniziata." + note, reply_markup=InlineKeyboardMarkup(kb))
        finally:
            db.close()
        return

    if action == "dy":
        sport, c_code, league_code, d_str = parts[1], parts[2], parts[3], parts[4]
        d_it = format_date_it(d_str)
        db = SessionLocal()
        try:
            if league_code == "slam":
                matches = apply_upcoming(db.query(Match).filter_by(sport="tennis", is_slam=True, match_date=d_str)).order_by(Match.kickoff_utc.asc()).all()
            else:
                matches = apply_upcoming(db.query(Match).filter_by(sport=sport, league_code=league_code, match_date=d_str)).order_by(Match.kickoff_utc.asc()).all()

            if not matches:
                kb = [[InlineKeyboardButton("⬅️ Scegli un altro giorno", callback_data=f"lg|{sport}|{c_code}|{league_code}")]]
                await _safe_edit(q, f"Nessuna partita in calendario per <b>{d_it}</b> in questa competizione.", reply_markup=InlineKeyboardMarkup(kb))
                return

            kb = []
            for m in matches[:30]:
                _, t_it = format_kickoff_it(m.kickoff_utc, m.match_date)
                kb.append([InlineKeyboardButton(f"🕒 {t_it} | {m.home_team} - {m.away_team}", callback_data=f"mt|{m.id}|{c_code}")])
            kb.append([InlineKeyboardButton("⬅️ Cambia Giorno", callback_data=f"lg|{sport}|{c_code}|{league_code}")])
            await _safe_edit(q, f"📅 Partite di <b>{d_it}</b> — tocca una gara per l'analisi completa:", reply_markup=InlineKeyboardMarkup(kb))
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
            now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
            if m.kickoff_utc and m.kickoff_utc <= now_naive:
                await _safe_edit(q, "Questa partita è già iniziata e non è più tra gli eventi.", reply_markup=main_menu_kb())
                return
            analysis = analyze_match(db, m, save_predictions=True)
            card = format_match_card(m, analysis)
            back_league = "slam" if (m.sport == "tennis" and c_code == "slam") else m.league_code

            kb = []
            if m.sport == "football":
                kb.append([InlineKeyboardButton("⚽ Vedi Probabili Marcatori", callback_data=f"sc|{m.id}|{c_code}")])
            elif m.sport == "basketball":
                kb.append([InlineKeyboardButton("🏀 Vedi Punti · Rimbalzi · Stoppate Giocatori", callback_data=f"pl|{m.id}|{c_code}")])
            kb.append([InlineKeyboardButton("📊 Scheda Statistica Dettagliata Squadre", callback_data=f"ms|{m.id}|{c_code}")])
            kb.append([InlineKeyboardButton("⬅️ Torna alla lista partite", callback_data=f"dy|{m.sport}|{c_code}|{back_league}|{m.match_date}")])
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
            [InlineKeyboardButton("⬅️ Torna ai 3 Pronostici", callback_data=f"mt|{match_id}|{c_code}")],
            [InlineKeyboardButton("🏠 Menu Principale", callback_data="home")],
        ]
        await _safe_edit(q, txt, reply_markup=InlineKeyboardMarkup(kb))
        return

    if action == "sc":
        match_id = int(parts[1])
        c_code = parts[2] if len(parts) > 2 else "it"
        await _safe_edit(q, "⏳ Calcolo marcatori dai gol reali (portieri esclusi, ruolo non conta)...")
        txt = await asyncio.to_thread(_run_scorers_sync, match_id)
        kb = [
            [InlineKeyboardButton("⬅️ Torna ai 3 Pronostici", callback_data=f"mt|{match_id}|{c_code}")],
            [InlineKeyboardButton("🏠 Menu Principale", callback_data="home")],
        ]
        await _safe_edit(q, txt, reply_markup=InlineKeyboardMarkup(kb))
        return

    if action == "pl":
        match_id = int(parts[1])
        c_code = parts[2] if len(parts) > 2 else "us"
        await _safe_edit(q, "⏳ Calcolo proiezioni Punti, Rimbalzi e Stoppate dei giocatori...")
        txt = await asyncio.to_thread(_run_bask_players_sync, match_id)
        kb = [
            [InlineKeyboardButton("⬅️ Torna ai 3 Pronostici", callback_data=f"mt|{match_id}|{c_code}")],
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
        BotCommand("top", "Le 3 partite migliori di oggi"),
        BotCommand("stats", "Archivio Statistiche Squadre e Marcatori"),
        BotCommand("roi", "Rendimento storico del bot (ROI)"),
        BotCommand("sync", "Aggiorna subito tutti i dati"),
        BotCommand("debug", "Diagnostica API e database"),
    ])
    if ADMIN_CHAT_ID:
        try:
            now_it = datetime.now(TZ).strftime("%d/%m/%Y %H:%M:%S")
            await app.bot.send_message(
                chat_id=int(ADMIN_CHAT_ID),
                text=(
                    f"🟢 <b>Bot aggiornato — nuovo deploy</b>\n"
                    f"Riavvio completato alle <code>{now_it}</code> (ora italiana).\n"
                    "Tra pochi secondi parte lo scaricamento dei dati."
                ),
                parse_mode="HTML",
            )
        except Exception as e:
            logger.warning("Avviso di deploy non inviato: %s", e)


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
