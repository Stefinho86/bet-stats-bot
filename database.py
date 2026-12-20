from datetime import datetime
from sqlalchemy import (
    create_engine, Column, Integer, String, Float, Boolean, DateTime, Text, UniqueConstraint
)
from sqlalchemy.orm import declarative_base, sessionmaker
from config import DATABASE_URL

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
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
    home_team_id = Column(String(60), default="")    # ID squadra per scaricare rose/marcatori/giocatori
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


class PlayerCache(Base):
    """Cache 24h delle statistiche giocatori (marcatori calcio / punti-rimbalzi-stoppate basket)."""
    __tablename__ = "player_cache"
    __table_args__ = (UniqueConstraint("sport", "league_code", "team_id", name="uix_player_cache"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    sport = Column(String(30), index=True)
    league_code = Column(String(50), index=True)
    team_id = Column(String(60), index=True)
    players_json = Column(Text, default="[]")
    updated_at = Column(DateTime, default=datetime.utcnow)


class Prediction(Base):
    __tablename__ = "predictions"
    __table_args__ = (UniqueConstraint("match_id", "tier", name="uix_match_tier"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Integer, index=True, nullable=False)
    sport = Column(String(30), index=True)
    tier = Column(String(20))
    market = Column(String(100))
    selection_code = Column(String(50))
    probability = Column(Float)
    odds = Column(Float)
    is_value = Column(Boolean, default=False)
    ev = Column(Float, default=0.0)
    outcome = Column(String(20), default="PENDING")
    profit = Column(Float, default=0.0)
    created_at = Column(DateTime, default=datetime.utcnow)


def init_db():
    Base.metadata.create_all(bind=engine)
