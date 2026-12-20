import asyncio
import html
import json
import logging
from datetime import datetime, time, timedelta

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

from config import BOT_TOKEN, ADMIN_CHAT_ID, LEAGUES_CONFIG, TZ, ROLLING_DAYS
from database import init_db, SessionLocal, Match, Prediction
from fetchers import sync_all_data, run_diagnostics
from engine import analyze_match, analyze_football_scorers, analyze_basketball_players

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


def format_match_card(match: Match, analysis: dict) -> str:
    dt_local = match.kickoff_utc.strftime("%d/%m %H:%M") if match.kickoff_utc else match.match_date
    lines = [
        f"🏆 <b>{html.escape(match.league_name)}</b>",
        f"🆚 <b>{html.escape(match.home_team)}</b> vs <b>{html.escape(match.away_team)}</b>",
        f"🗓 <code>{dt_local}</code> (UTC) | Stato: <code>{match.status}</code>",
        "",
        analysis["summary"],
    ]

    if match.home_record or match.away_record:
        lines.append(f"📋 <b>Bilancio:</b> <code>{match.home_record or '-'}</code> vs <code>{match.away_record or '-'}</code>")
    if match.home_form or match.away_form:
        lines.append(f"🔥 <b>Forma:</b> <code>{match.home_form or '-'}</code> vs <code>{match.away_form or '-'}</code>")

    try:
        leaders = json.loads(match.leaders_json or "{}")
        h_l = html.escape(", ".join(leaders.get("home", [])[:2]))
        a_l = html.escape(", ".join(leaders.get("away", [])[:2]))
        if h_l or a_l:
            lines.append(f"⭐ <b>Top Player Casa:</b> {h_l or '-'}")
            lines.append(f"⭐ <b>Top Player Trasf.:</b> {a_l or '-'}")
    except Exception:
        pass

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
    return InlineKeyboardMarkup(buttons)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "👋 <b>Benvenuto nel tuo Bet Stats Bot!</b>\n\n"
        "Calendario rolling sui <b>prossimi 7 giorni</b>:\n"
        "• ⚽ <b>Calcio</b>: 18 paesi (campionati + coppe), Coppe Europee, FIFA + <i>Probabili Marcatori</i>\n"
        "• 🏀 <b>Basket</b>: NBA, Italia, Coppe Europee + <i>Giocatori (Punti/Rimbalzi/Stoppate)</i>\n"
        "• 🎾 <b>Tennis</b>: Grand Slam, ATP, WTA, Challenger\n\n"
        "Scegli uno sport:"
    )
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=main_menu_kb())


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Sincronizzazione completa 7 giorni in corso... (~40 secondi)")
    counts = await asyncio.to_thread(sync_all_data)
    await msg.edit_text(
        f"✅ Dati aggiornati!\n"
        f"⚽ Calcio: <b>{counts.get('football', 0)}</b> | 🏀 Basket: <b>{counts.get('basketball', 0)}</b> | 🎾 Tennis: <b>{counts.get('tennis', 0)}</b>\n\n"
        f"Usa /start per navigare o /top per le migliori gare di oggi.",
        parse_mode="HTML",
    )

async def cmd_debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Eseguo test live sulle API...")
    report = await asyncio.to_thread(run_diagnostics)
    await msg.edit_text(report, parse_mode="HTML")

def _build_top_message() -> str:
    db = SessionLocal()
    try:
        today_str = datetime.now(TZ).strftime("%Y-%m-%d")
        matches = db.query(Match).filter_by(match_date=today_str, status="SCHEDULED").all()
        if not matches:
            return "📭 Nessuna partita in programma oggi nel database. Lancia /sync per aggiornare."

        scored = []
        for m in matches:
            res = analyze_match(db, m, save_predictions=True)
            scored.append((res["edge_score"], m, res))

        scored.sort(key=lambda x: x[0], reverse=True)
        top3 = scored[:3]

        lines = [f"🔥 <b>TOP 3 PARTITE DI OGGI ({today_str})</b>\n<i>Gli scarti statistici più netti tra Calcio, Basket e Tennis:</i>\n"]
        for idx, (_, m, res) in enumerate(top3, start=1):
            easy = res["picks"]["easy"]
            med = res["picks"]["medium"]
            lines.append(
                f"<b>{idx}. {html.escape(m.home_team)} vs {html.escape(m.away_team)}</b> ({html.escape(m.league_name)})\n"
                f"   🟢 <code>{html.escape(easy['market'])}</code> ({easy['prob']*100:.0f}% | @{easy['odds']:.2f})\n"
                f"   🟡 <code>{html.escape(med['market'])}</code> ({med['prob']*100:.0f}% | @{med['odds']:.2f})\n"
            )
        return "\n".join(lines)
    finally:
        db.close()


async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = _build_top_message()
    if update.message:
        await update.message.reply_text(txt, parse_mode="HTML")
    else:
        await update.callback_query.edit_message_text(txt, parse_mode="HTML", reply_markup=main_menu_kb())


def _build_roi_message() -> str:
    db = SessionLocal()
    try:
        graded = db.query(Prediction).filter(Prediction.outcome.in_(["WON", "LOST"])).all()
        if not graded:
            return "📊 <b>Tracker ROI</b>\n\nAncora nessun pronostico concluso e verificato. Apri le partite di oggi: domani alle 06:00 il bot calcolerà automaticamente vincite e ROI!"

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
        await update.message.reply_text(txt, parse_mode="HTML")
    else:
        await update.callback_query.edit_message_text(txt, parse_mode="HTML", reply_markup=main_menu_kb())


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
        await q.edit_message_text("🏟 Scegli uno sport:", reply_markup=main_menu_kb())
        return

    if action == "cmd":
        if parts[1] == "top":
            await cmd_top(update, context)
        elif parts[1] == "roi":
            await cmd_roi(update, context)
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
        await q.edit_message_text(
            f"{LEAGUES_CONFIG[sport]['label']} — Seleziona Paese / Competizione:",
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
        await q.edit_message_text(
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
                label = f"📅 {d.strftime('%a %d/%m')} ({cnt} gare)"
                kb.append([InlineKeyboardButton(label, callback_data=f"dy|{sport}|{c_code}|{league_code}|{d_str}")])
            kb.append([InlineKeyboardButton("⬅️ Indietro", callback_data=f"ct|{sport}|{c_code}")])
            await q.edit_message_text("Seleziona il giorno (prossimi 7 giorni):", reply_markup=InlineKeyboardMarkup(kb))
        finally:
            db.close()
        return

    if action == "dy":
        sport, c_code, league_code, d_str = parts[1], parts[2], parts[3], parts[4]
        db = SessionLocal()
        try:
            if league_code == "slam":
                matches = db.query(Match).filter_by(sport="tennis", is_slam=True, match_date=d_str).order_by(Match.kickoff_utc.asc()).all()
            else:
                matches = db.query(Match).filter_by(sport=sport, league_code=league_code, match_date=d_str).order_by(Match.kickoff_utc.asc()).all()

            if not matches:
                kb = [[InlineKeyboardButton("⬅️ Cambia Giorno", callback_data=f"lg|{sport}|{c_code}|{league_code}")]]
                api_leagues = ("lba", "ita_a2", "euroleague", "eurocup", "bcl", "ita_c", "ger_3")
                note = "\n\n<i>Nota: per questa lega assicurati di aver inserito API_SPORTS_KEY su Railway.</i>" if league_code in api_leagues else ""
                await q.edit_message_text(
                    f"Nessuna partita in programma il <code>{d_str}</code>.{note}",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(kb),
                )
                return

            kb = [
                [InlineKeyboardButton(f"{m.home_team} vs {m.away_team}", callback_data=f"mt|{m.id}|{c_code}")]
                for m in matches[:25]
            ]
            kb.append([InlineKeyboardButton("⬅️ Cambia Giorno", callback_data=f"lg|{sport}|{c_code}|{league_code}")])
            await q.edit_message_text(
                f"📅 Partite del <b>{d_str}</b> — clicca per statistiche e 3 scommesse:",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(kb),
            )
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
                await q.edit_message_text("Partita non più disponibile.", reply_markup=main_menu_kb())
                return
            analysis = analyze_match(db, m, save_predictions=True)
            card = format_match_card(m, analysis)
            back_league = "slam" if (m.sport == "tennis" and c_code == "slam") else m.league_code

            kb = []
            if m.sport == "football":
                kb.append([InlineKeyboardButton("⚽ Probabili Marcatori", callback_data=f"sc|{m.id}|{c_code}")])
            elif m.sport == "basketball":
                kb.append([InlineKeyboardButton("🏀 Giocatori (Punti · Rimbalzi · Stoppate)", callback_data=f"pl|{m.id}|{c_code}")])

            kb.append([InlineKeyboardButton("⬅️ Torna alle partite", callback_data=f"dy|{m.sport}|{c_code}|{back_league}|{m.match_date}")])
            kb.append([InlineKeyboardButton("🏠 Menu Principale", callback_data="home")])
            await q.edit_message_text(card, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))
        finally:
            db.close()
        return

    if action == "sc":
        match_id = int(parts[1])
        c_code = parts[2] if len(parts) > 2 else "it"
        await q.edit_message_text("⏳ Analisi probabili marcatori in corso...")
        txt = await asyncio.to_thread(_run_scorers_sync, match_id)
        kb = [
            [InlineKeyboardButton("⬅️ Torna alla Scheda Partita", callback_data=f"mt|{match_id}|{c_code}")],
            [InlineKeyboardButton("🏠 Menu Principale", callback_data="home")],
        ]
        await q.edit_message_text(txt, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))
        return

    if action == "pl":
        match_id = int(parts[1])
        c_code = parts[2] if len(parts) > 2 else "us"
        await q.edit_message_text("⏳ Calcolo proiezioni Punti, Rimbalzi e Stoppate in corso...")
        txt = await asyncio.to_thread(_run_bask_players_sync, match_id)
        kb = [
            [InlineKeyboardButton("⬅️ Torna alla Scheda Partita", callback_data=f"mt|{match_id}|{c_code}")],
            [InlineKeyboardButton("🏠 Menu Principale", callback_data="home")],
        ]
        await q.edit_message_text(txt, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))


async def job_daily_sync(context: ContextTypes.DEFAULT_TYPE):
    await asyncio.to_thread(sync_all_data)


async def job_morning_top(context: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_CHAT_ID:
        return
    txt = _build_top_message()
    await context.bot.send_message(chat_id=int(ADMIN_CHAT_ID), text=txt, parse_mode="HTML")


def main():
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN mancante! Inseriscilo nelle Variables di Railway.")
        return

    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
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
