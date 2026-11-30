"""
Persistence layer for the Water Flow Monitor.

SQLite via SQLAlchemy — plenty for a handful of locations reporting
once a second. Three tables:

  locations  one row per apartment/property, identified by a slug
             that each ESP32 is hardcoded to send.
  readings   one row per second per location (flow rate + the exact
             volume added that tick). This is the source of truth for
             consumption over any arbitrary time window — it is kept
             independent of the live dashboard's running totals, so a
             manual "reset" on the dashboard never touches history.
  stays      a check-in/check-out booking for a location. A background
             loop (see scheduler.py) watches for stays whose check-out
             time has passed and emails a consumption report for
             exactly that window.
"""

from __future__ import annotations

import enum
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, create_engine, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

DB_PATH = Path(__file__).parent / "water_flow.db"
engine = create_engine(f"sqlite:///{DB_PATH}", future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Location(Base):
    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Reading(Base):
    __tablename__ = "readings"

    id: Mapped[int] = mapped_column(primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    flow_rate_lpm: Mapped[float] = mapped_column(Float, default=0.0)
    tick_liters: Mapped[float] = mapped_column(Float, default=0.0)
    pulses: Mapped[int] = mapped_column(Integer, default=0)


class StayStatus(str, enum.Enum):
    scheduled = "scheduled"
    sent = "sent"
    failed = "failed"


class Stay(Base):
    __tablename__ = "stays"

    id: Mapped[int] = mapped_column(primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"), index=True)
    recipient_email: Mapped[str] = mapped_column(String(256))
    check_in: Mapped[datetime] = mapped_column(DateTime)
    check_out: Mapped[datetime] = mapped_column(DateTime, index=True)
    status: Mapped[str] = mapped_column(String(16), default=StayStatus.scheduled.value, index=True)
    total_liters: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


def init_db() -> None:
    Base.metadata.create_all(engine)


# ---------------------------------------------------------------- locations

def get_or_create_location(slug: str, name: Optional[str] = None) -> Location:
    with SessionLocal() as session:
        loc = session.scalar(select(Location).where(Location.slug == slug))
        if loc:
            return loc
        loc = Location(slug=slug, name=name or slug)
        session.add(loc)
        session.commit()
        session.refresh(loc)
        return loc


def get_location_by_slug(slug: str) -> Optional[Location]:
    with SessionLocal() as session:
        return session.scalar(select(Location).where(Location.slug == slug))


def get_location_by_id(location_id: int) -> Optional[Location]:
    with SessionLocal() as session:
        return session.get(Location, location_id)


def list_locations() -> Sequence[Location]:
    with SessionLocal() as session:
        return session.scalars(select(Location).order_by(Location.name)).all()


# ----------------------------------------------------------------- readings

def add_reading(location_id: int, flow_rate_lpm: float, tick_liters: float, pulses: int) -> None:
    with SessionLocal() as session:
        session.add(
            Reading(
                location_id=location_id,
                flow_rate_lpm=flow_rate_lpm,
                tick_liters=tick_liters,
                pulses=pulses,
            )
        )
        session.commit()


def sum_consumption(location_id: int, start: datetime, end: datetime) -> float:
    with SessionLocal() as session:
        total = session.scalar(
            select(func.coalesce(func.sum(Reading.tick_liters), 0.0)).where(
                Reading.location_id == location_id,
                Reading.ts >= start,
                Reading.ts <= end,
            )
        )
        return float(total or 0.0)


# -------------------------------------------------------------------- stays

def create_stay(location_id: int, recipient_email: str, check_in: datetime, check_out: datetime) -> Stay:
    with SessionLocal() as session:
        stay = Stay(
            location_id=location_id,
            recipient_email=recipient_email,
            check_in=check_in,
            check_out=check_out,
        )
        session.add(stay)
        session.commit()
        session.refresh(stay)
        return stay


def list_stays(location_id: Optional[int] = None) -> Sequence[Stay]:
    with SessionLocal() as session:
        stmt = select(Stay).order_by(Stay.check_out.desc())
        if location_id is not None:
            stmt = stmt.where(Stay.location_id == location_id)
        return session.scalars(stmt).all()


def due_stays(now: datetime) -> Sequence[Stay]:
    with SessionLocal() as session:
        stmt = select(Stay).where(Stay.status == StayStatus.scheduled.value, Stay.check_out <= now)
        return session.scalars(stmt).all()


def get_stay(stay_id: int) -> Optional[Stay]:
    with SessionLocal() as session:
        return session.get(Stay, stay_id)


def delete_stay(stay_id: int) -> bool:
    with SessionLocal() as session:
        stay = session.get(Stay, stay_id)
        if not stay:
            return False
        session.delete(stay)
        session.commit()
        return True


def mark_stay_sent(stay_id: int, total_liters: float) -> None:
    with SessionLocal() as session:
        stay = session.get(Stay, stay_id)
        if stay:
            stay.status = StayStatus.sent.value
            stay.total_liters = total_liters
            stay.sent_at = datetime.now()
            session.commit()


def mark_stay_failed(stay_id: int, error: str) -> None:
    with SessionLocal() as session:
        stay = session.get(Stay, stay_id)
        if stay:
            stay.status = StayStatus.failed.value
            stay.error = error[:500]
            session.commit()
