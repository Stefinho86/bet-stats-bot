from datetime import datetime
from sqlalchemy import (
    create_engine, Column, Integer, String, Float, Boolean, DateTime, Text, UniqueConstraint, text
)
from sqlalchemy.orm import declarative_base, sessionmaker
from config import DATABASE_URL

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=True, bind=engine)
Base = declarative_base()


class Match(Base):
    __tablename__ = "matches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    external_id = Column(String(120), unique=True, index=True, nullable=False)
    espn_event_id = Column(String(60), default="")
    sport = Column(String(30), index=True)
    country_code = Column(String(20), index=True)
    league_code = Column(String(50), index=True)
    league_name = Column(String(140))
    match_date = Column(String(10), index=True)
    kickoff_utc = Column(DateTime, index=True)

    home_team = Column(String(120))
    away_team = Column(String(120))
    home_team_id = Column(String(60), default="")
    away_team_id = Column(String(60), default="")
    home_record = Column(String(40), default="")
    away_record = Column(String(40), default="")
    home_form = Column(String(20), default="")
    away_form = Column(String(20), default="")
    home_rank = Column(Integer, nullable=True)
    away_rank = Column(Integer, nullable=True)

    home_b2b = Column(Boolean, default=False)
    away_b2b = Column(Boolean, default=False)
    surface = Column(String(30), default="")
    is_slam = Column(Boolean, default=False)
    leaders_json = Column(Text, default="{}")
    odds_json = Column(Text, default="{}")

    status = Column(String(30), default="SCHEDULED")
    home_score = Column(Integer, nullable=True)
    away_score = Column(Integer, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow)


class TeamStat(Base):
    __tablename__ = "team_stats"
    __table_args__ = (UniqueConstraint("sport", "league_code", "team_name", name="uix_team_stat"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    sport = Column(String(30), index=True)
    league_code = Column(String(50), index=True)
    team_name = Column(String(120), index=True)
    games_played = Column(Integer, default=0)
    wins = Column(Integer, default=0)
    draws = Column(Integer, default=0)
    losses = Column(Integer, default=0)
    points_for_avg = Column(Float, default=0.0)
    points_against_avg = Column(Float, default=0.0)
    rank = Column(Integer, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow)


class ExternalScorer(Base):
    __tablename__ = "external_scorers"
    __table_args__ = (UniqueConstraint("league_code", "team_name", "player_name", name="uix_ext_scorer"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    league_code = Column(String(50), index=True)
    team_name = Column(String(120), index=True)
    player_name = Column(String(120), index=True)
    goals = Column(Integer, default=0)
    assists = Column(Integer, default=0)
    played_matches = Column(Integer, default=0)
    updated_at = Column(DateTime, default=datetime.utcnow)


class MatchHistory(Base):
    """Archivio Permanente con risultati finali, 1° tempo, corner e cartellini."""
    __tablename__ = "match_history"

    id = Column(Integer, primary_key=True, autoincrement=True)
    external_id = Column(String(120), unique=True, index=True, nullable=False)
    sport = Column(String(30), index=True)
    league_code = Column(String(50), index=True)
    league_name = Column(String(140))
    match_date = Column(String(10), index=True)
    home_team = Column(String(120), index=True)
    away_team = Column(String(120), index=True)
    home_score = Column(Integer, nullable=False)
    away_score = Column(Integer, nullable=False)
    ht_home_score = Column(Integer, nullable=True)
    ht_away_score = Column(Integer, nullable=True)
    home_corners = Column(Integer, nullable=True)
    away_corners = Column(Integer, nullable=True)
    home_yellow = Column(Integer, nullable=True)
    away_yellow = Column(Integer, nullable=True)
    home_red = Column(Integer, nullable=True)
    away_red = Column(Integer, nullable=True)
    timeline_checked = Column(Boolean, default=False)
    recorded_at = Column(DateTime, default=datetime.utcnow)


class InternalTeamStat(Base):
    """Statistiche Interne complete (Gol FT, 1°T, Corner, Cartellini, Espulsioni)."""
    __tablename__ = "internal_team_stats"
    __table_args__ = (UniqueConstraint("sport", "team_key", name="uix_int_team_stat"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    sport = Column(String(30), index=True)
    team_key = Column(String(120), index=True)
    team_name = Column(String(120))
    league_name = Column(String(140), default="")
    games_played = Column(Integer, default=0)
    wins = Column(Integer, default=0)
    draws = Column(Integer, default=0)
    losses = Column(Integer, default=0)
    home_games = Column(Integer, default=0)
    away_games = Column(Integer, default=0)
    gf_avg = Column(Float, default=0.0)
    ga_avg = Column(Float, default=0.0)
    home_gf_avg = Column(Float, default=0.0)
    away_gf_avg = Column(Float, default=0.0)
    ht_gf_avg = Column(Float, default=0.60)
    ht_ga_avg = Column(Float, default=0.55)
    corners_for_avg = Column(Float, default=5.1)
    corners_against_avg = Column(Float, default=4.9)
    cards_for_avg = Column(Float, default=2.1)
    cards_against_avg = Column(Float, default=2.1)
    red_rate = Column(Float, default=0.14)
    over_25_pct = Column(Float, default=0.0)
    btts_pct = Column(Float, default=0.0)
    recent_form = Column(String(10), default="")
    updated_at = Column(DateTime, default=datetime.utcnow)


class InternalPlayerStat(Base):
    __tablename__ = "internal_player_stats"
    __table_args__ = (UniqueConstraint("sport", "team_key", "player_name", name="uix_int_player"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    sport = Column(String(30), index=True)
    team_key = Column(String(120), index=True)
    team_name = Column(String(120))
    player_name = Column(String(120), index=True)
    goals = Column(Integer, default=0)
    assists = Column(Integer, default=0)
    matches_recorded = Column(Integer, default=0)
    updated_at = Column(DateTime, default=datetime.utcnow)


class PlayerCache(Base):
    __tablename__ = "player_cache"
    __table_args__ = (UniqueConstraint("sport", "league_code", "team_id", name="uix_player_cache"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    sport = Column(String(30), index=True)
    league_code = Column(String(50), index=True)
    team_id = Column(String(120), index=True)
    players_json = Column(Text, default="[]")
    updated_at = Column(DateTime, default=datetime.utcnow)


class Prediction(Base):
    __tablename__ = "predictions"
    __table_args__ = (UniqueConstraint("match_id", "tier", name="uix_match_tier"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Integer, index=True, nullable=False)
    sport = Column(String(30), index=True)
    tier = Column(String(20))
    market = Column(String(120))
    selection_code = Column(String(60))
    probability = Column(Float)
    odds = Column(Float)
    is_value = Column(Boolean, default=False)
    ev = Column(Float, default=0.0)
    outcome = Column(String(20), default="PENDING")
    profit = Column(Float, default=0.0)
    created_at = Column(DateTime, default=datetime.utcnow)


def init_db():
    Base.metadata.create_all(bind=engine)
    # Auto-migrazione sicura delle nuove colonne su PostgreSQL / SQLite
    migrations = [
        ("match_history", "ht_home_score", "INTEGER"),
        ("match_history", "ht_away_score", "INTEGER"),
        ("match_history", "home_corners", "INTEGER"),
        ("match_history", "away_corners", "INTEGER"),
        ("match_history", "home_yellow", "INTEGER"),
        ("match_history", "away_yellow", "INTEGER"),
        ("match_history", "home_red", "INTEGER"),
        ("match_history", "away_red", "INTEGER"),
        ("internal_team_stats", "ht_gf_avg", "FLOAT DEFAULT 0.60"),
        ("internal_team_stats", "ht_ga_avg", "FLOAT DEFAULT 0.55"),
        ("internal_team_stats", "corners_for_avg", "FLOAT DEFAULT 5.1"),
        ("internal_team_stats", "corners_against_avg", "FLOAT DEFAULT 4.9"),
        ("internal_team_stats", "cards_for_avg", "FLOAT DEFAULT 2.1"),
        ("internal_team_stats", "cards_against_avg", "FLOAT DEFAULT 2.1"),
        ("internal_team_stats", "red_rate", "FLOAT DEFAULT 0.14"),
    ]
    for tbl, col, col_type in migrations:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN {col} {col_type}"))
        except Exception:
            pass
