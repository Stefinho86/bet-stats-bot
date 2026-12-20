import os
from zoneinfo import ZoneInfo

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///local_betbot.db")

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

ODDS_API_KEY = os.getenv("ODDS_API_KEY", "")      # Quote reali (500 req/mese gratis)
API_SPORTS_KEY = os.getenv("API_SPORTS_KEY", "")  # Basket Italia/Europa e Serie C (100 req/gg gratis)

TZ = ZoneInfo("Europe/Rome")
ROLLING_DAYS = 7

# Sport -> Paese/Categoria (chiave breve) -> Campionati + Coppe Nazionali / Internazionali
LEAGUES_CONFIG = {
    "football": {
        "label": "⚽ Calcio",
        "countries": {
            "it": {
                "label": "🇮🇹 Italia",
                "leagues": [
                    {"code": "ita.1", "name": "Serie A", "odds_key": "soccer_italy_serie_a"},
                    {"code": "ita.2", "name": "Serie B", "odds_key": "soccer_italy_serie_b"},
                    {"code": "ita.coppa_italia", "name": "Coppa Italia"},
                    {"code": "ita_c", "name": "Serie C (API-Sports)", "source": "apisports_fb", "api_id": 138},
                ],
            },
            "es": {
                "label": "🇪🇸 Spagna",
                "leagues": [
                    {"code": "esp.1", "name": "La Liga", "odds_key": "soccer_spain_la_liga"},
                    {"code": "esp.2", "name": "La Liga 2", "odds_key": "soccer_spain_segunda_division"},
                    {"code": "esp.copa_del_rey", "name": "Copa del Rey"},
                ],
            },
            "en": {
                "label": "🇬🇧 Inghilterra",
                "leagues": [
                    {"code": "eng.1", "name": "Premier League", "odds_key": "soccer_epl"},
                    {"code": "eng.2", "name": "Championship", "odds_key": "soccer_efl_champ"},
                    {"code": "eng.3", "name": "League One", "odds_key": "soccer_england_league1"},
                    {"code": "eng.4", "name": "League Two", "odds_key": "soccer_england_league2"},
                    {"code": "eng.5", "name": "National League"},
                    {"code": "eng.fa", "name": "FA Cup", "odds_key": "soccer_fa_cup"},
                    {"code": "eng.league_cup", "name": "EFL Cup (Carabao)", "odds_key": "soccer_england_efl_cup"},
                ],
            },
            "fr": {
                "label": "🇫🇷 Francia",
                "leagues": [
                    {"code": "fra.1", "name": "Ligue 1", "odds_key": "soccer_france_ligue_one"},
                    {"code": "fra.2", "name": "Ligue 2", "odds_key": "soccer_france_ligue_two"},
                    {"code": "fra.coupe_de_france", "name": "Coupe de France"},
                ],
            },
            "de": {
                "label": "🇩🇪 Germania",
                "leagues": [
                    {"code": "ger.1", "name": "Bundesliga", "odds_key": "soccer_germany_bundesliga"},
                    {"code": "ger.2", "name": "2. Bundesliga", "odds_key": "soccer_germany_bundesliga2"},
                    {"code": "ger.dfb_pokal", "name": "DFB-Pokal (Coppa)"},
                    {"code": "ger_3", "name": "3. Liga (API-Sports)", "source": "apisports_fb", "api_id": 80},
                ],
            },
            "be": {
                "label": "🇧🇪 Belgio",
                "leagues": [
                    {"code": "bel.1", "name": "Pro League", "odds_key": "soccer_belgium_first_div"},
                    {"code": "bel.2", "name": "Challenger Pro League"},
                    {"code": "bel.cup", "name": "Coppa del Belgio"},
                ],
            },
            "nl": {
                "label": "🇳🇱 Olanda",
                "leagues": [
                    {"code": "ned.1", "name": "Eredivisie", "odds_key": "soccer_netherlands_eredivisie"},
                    {"code": "ned.2", "name": "Eerste Divisie"},
                    {"code": "ned.cup", "name": "KNVB Beker (Coppa)"},
                ],
            },
            "sc": {
                "label": "🏴󠁧󠁢󠁳󠁣󠁴󠁿 Scozia",
                "leagues": [
                    {"code": "sco.1", "name": "Premiership", "odds_key": "soccer_spl"},
                    {"code": "sco.2", "name": "Championship"},
                    {"code": "sco.3", "name": "League One"},
                    {"code": "sco.4", "name": "League Two"},
                    {"code": "sco.fa", "name": "Scottish Cup"},
                    {"code": "sco.cis", "name": "Scottish League Cup"},
                ],
            },
            "tr": {
                "label": "🇹🇷 Turchia",
                "leagues": [
                    {"code": "tur.1", "name": "Süper Lig", "odds_key": "soccer_turkey_super_league"},
                    {"code": "tur.2", "name": "1. Lig"},
                    {"code": "tur.cup", "name": "Coppa di Turchia"},
                ],
            },
            "dk": {
                "label": "🇩🇰 Danimarca",
                "leagues": [
                    {"code": "den.1", "name": "Superliga", "odds_key": "soccer_denmark_superliga"},
                    {"code": "den.2", "name": "1. Division"},
                    {"code": "den.cup", "name": "Coppa di Danimarca"},
                ],
            },
            "pt": {
                "label": "🇵🇹 Portogallo",
                "leagues": [
                    {"code": "por.1", "name": "Primeira Liga", "odds_key": "soccer_portugal_primeira_liga"},
                    {"code": "por.2", "name": "Liga Portugal 2"},
                    {"code": "por.taca.portugal", "name": "Taça de Portugal"},
                ],
            },
            "no": {
                "label": "🇳🇴 Norvegia",
                "leagues": [
                    {"code": "nor.1", "name": "Eliteserien", "odds_key": "soccer_norway_eliteserien"},
                    {"code": "nor.2", "name": "OBOS-ligaen"},
                    {"code": "nor.cup", "name": "Coppa di Norvegia"},
                ],
            },
            "se": {
                "label": "🇸🇪 Svezia",
                "leagues": [
                    {"code": "swe.1", "name": "Allsvenskan", "odds_key": "soccer_sweden_allsvenskan"},
                    {"code": "swe.2", "name": "Superettan", "odds_key": "soccer_sweden_superettan"},
                    {"code": "swe.cup", "name": "Svenska Cupen"},
                ],
            },
            "ro": {
                "label": "🇷🇴 Romania",
                "leagues": [
                    {"code": "rou.1", "name": "SuperLiga"},
                    {"code": "rou.2", "name": "Liga 2"},
                    {"code": "rou.cup", "name": "Cupa României"},
                ],
            },
            "ch": {
                "label": "🇨🇭 Svizzera",
                "leagues": [
                    {"code": "sui.1", "name": "Super League", "odds_key": "soccer_switzerland_superleague"},
                    {"code": "sui.2", "name": "Challenge League"},
                    {"code": "sui.cup", "name": "Coppa Svizzera"},
                ],
            },
            "us": {
                "label": "🇺🇸 USA",
                "leagues": [
                    {"code": "usa.1", "name": "MLS", "odds_key": "soccer_usa_mls"},
                    {"code": "usa.usl.1", "name": "USL Championship"},
                    {"code": "usa.usl.l1", "name": "USL League One"},
                    {"code": "usa.open", "name": "US Open Cup"},
                ],
            },
            "hu": {
                "label": "🇭🇺 Ungheria",
                "leagues": [
                    {"code": "hun.1", "name": "NB I (OTP Bank Liga)"},
                    {"code": "hun.2", "name": "NB II"},
                    {"code": "hun.cup", "name": "Magyar Kupa (Coppa)"},
                ],
            },
            "at": {
                "label": "🇦🇹 Austria",
                "leagues": [
                    {"code": "aut.1", "name": "Bundesliga", "odds_key": "soccer_austria_bundesliga"},
                    {"code": "aut.2", "name": "2. Liga"},
                    {"code": "aut.cup", "name": "ÖFB-Cup (Coppa)"},
                ],
            },
            "eu": {
                "label": "🇪🇺 Coppe Europee",
                "leagues": [
                    {"code": "uefa.champions", "name": "Champions League", "odds_key": "soccer_uefa_champs_league"},
                    {"code": "uefa.europa", "name": "Europa League", "odds_key": "soccer_uefa_europa_league"},
                    {"code": "uefa.europa.conf", "name": "Conference League", "odds_key": "soccer_uefa_europa_conference_league"},
                    {"code": "uefa.super_cup", "name": "Supercoppa Europea"},
                ],
            },
            "fifa": {
                "label": "🌍 FIFA / Nazionali",
                "leagues": [
                    {"code": "fifa.world", "name": "Coppa del Mondo FIFA", "odds_key": "soccer_fifa_world_cup"},
                    {"code": "fifa.cwc", "name": "Mondiale per Club FIFA"},
                    {"code": "fifa.worldq.uefa", "name": "Qualificazioni Mondiali UEFA"},
                    {"code": "uefa.nations", "name": "UEFA Nations League", "odds_key": "soccer_uefa_nations_league"},
                    {"code": "fifa.friendly", "name": "Amichevoli Internazionali"},
                ],
            },
        },
    },
    "basketball": {
        "label": "🏀 Basket",
        "countries": {
            "us": {
                "label": "🇺🇸 USA (NBA)",
                "leagues": [
                    {"code": "nba", "name": "NBA", "odds_key": "basketball_nba"},
                ],
            },
            "it": {
                "label": "🇮🇹 Italia",
                "leagues": [
                    {"code": "lba", "name": "Serie A LBA", "source": "apisports_bk", "api_id": 52},
                    {"code": "ita_a2", "name": "Serie A2", "source": "apisports_bk", "api_id": 53},
                ],
            },
            "eu": {
                "label": "🇪🇺 Coppe Europee",
                "leagues": [
                    {"code": "euroleague", "name": "Eurolega", "odds_key": "basketball_euroleague", "source": "apisports_bk", "api_id": 120},
                    {"code": "eurocup", "name": "EuroCup", "source": "apisports_bk", "api_id": 194},
                    {"code": "bcl", "name": "FIBA Champions League", "source": "apisports_bk", "api_id": 202},
                ],
            },
        },
    },
    "tennis": {
        "label": "🎾 Tennis",
        "countries": {
            "slam": {
                "label": "🏆 Grand Slam",
                "leagues": [
                    {"code": "slam", "name": "Australian / RG / Wimbledon / US Open", "source": "virtual_slam"},
                ],
            },
            "atp": {
                "label": "🎾 ATP Tour",
                "leagues": [
                    {"code": "atp", "name": "ATP Singolare Maschile"},
                ],
            },
            "wta": {
                "label": "🎾 WTA Tour",
                "leagues": [
                    {"code": "wta", "name": "WTA Singolare Femminile"},
                ],
            },
            "chal": {
                "label": "⚡ Challenger",
                "leagues": [
                    {"code": "challenger", "name": "ATP Challenger Tour", "source": "challenger"},
                ],
            },
        },
    },
}
