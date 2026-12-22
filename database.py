import datetime
import logging
from pathlib import Path

from sqlalchemy import create_engine, event, UniqueConstraint, text
from sqlalchemy.orm import declarative_base, sessionmaker, Mapped, mapped_column

from typing import Optional

logger = logging.getLogger("paffloat")

# Chemin absolu : la base est la même quel que soit le dossier de lancement.
DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(exist_ok=True)

SQLALCHEMY_DATABASE_URL = f"sqlite:///{(DATA_DIR / 'paffloat.db').as_posix()}"

engine = create_engine(
    SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False, "timeout": 30}
)

@event.listens_for(engine, "connect")
def _sqlite_pragmas(connection, _record):
    # Sans risque avec le mode WAL, et évite une synchronisation disque par écriture.
    connection.execute("PRAGMA synchronous=NORMAL")

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def utcnow() -> datetime.datetime:
    """Date UTC sans fuseau, telle que stockée en base."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

class Skin(Base):
    __tablename__ = "skins"
    __table_args__ = (
        UniqueConstraint("steam_id", "asset_id", name="uq_user_asset"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    steam_id: Mapped[str] = mapped_column(index=True)
    asset_id: Mapped[str] = mapped_column(index=True)
    name: Mapped[str] = mapped_column()
    image_url: Mapped[str] = mapped_column(nullable=True)
    float_value: Mapped[Optional[float]] = mapped_column(nullable=True)
    float_category: Mapped[Optional[str]] = mapped_column(nullable=True)
    seed: Mapped[Optional[int]] = mapped_column(nullable=True)
    purchase_price: Mapped[float] = mapped_column(default=0.0)
    batches: Mapped[Optional[str]] = mapped_column(nullable=True)

    estimated_price: Mapped[Optional[float]] = mapped_column(nullable=True)
    lowest_price: Mapped[Optional[float]] = mapped_column(nullable=True)
    sample_count: Mapped[int] = mapped_column(default=0)
    confidence_score: Mapped[str] = mapped_column(default="NONE")
    price_updated_at: Mapped[Optional[datetime.datetime]] = mapped_column(nullable=True)

class APICache(Base):
    __tablename__ = "api_cache"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    endpoint: Mapped[str] = mapped_column(unique=True, index=True)
    last_called: Mapped[datetime.datetime] = mapped_column(default=utcnow)
    response_data: Mapped[str] = mapped_column()

class SteamAccount(Base):
    __tablename__ = "steam_accounts"

    steam_id: Mapped[str] = mapped_column(primary_key=True)
    added_at: Mapped[datetime.datetime] = mapped_column(default=utcnow)

class SharedState(Base):
    """État partagé entre les processus de l'application (Passenger peut en lancer plusieurs)."""
    __tablename__ = "shared_state"

    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str] = mapped_column(default="")
    expires_at: Mapped[float] = mapped_column(default=0.0)

def init_db():
    Base.metadata.create_all(bind=engine)
    # Migration SQLite : Suppression de l'ancien index unique sur asset_id s'il existe + activation du mode WAL et ajout des nouvelles colonnes
    with engine.begin() as conn:
        try:
            conn.execute(text("PRAGMA journal_mode=WAL;"))
            res = conn.execute(text("SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_skins_asset_id'")).fetchone()
            if res and res[0] and "UNIQUE" in res[0]:
                conn.execute(text("DROP INDEX ix_skins_asset_id"))
                conn.execute(text("CREATE INDEX ix_skins_asset_id ON skins (asset_id)"))

            columns = [r[1] for r in conn.execute(text("PRAGMA table_info(skins)")).fetchall()]
            if "estimated_price" not in columns:
                conn.execute(text("ALTER TABLE skins ADD COLUMN estimated_price FLOAT"))
            if "lowest_price" not in columns:
                conn.execute(text("ALTER TABLE skins ADD COLUMN lowest_price FLOAT"))
            if "sample_count" not in columns:
                conn.execute(text("ALTER TABLE skins ADD COLUMN sample_count INTEGER DEFAULT 0"))
            if "confidence_score" not in columns:
                conn.execute(text("ALTER TABLE skins ADD COLUMN confidence_score VARCHAR DEFAULT 'NONE'"))
            if "price_updated_at" not in columns:
                conn.execute(text("ALTER TABLE skins ADD COLUMN price_updated_at DATETIME"))

            # Les plus anciennes bases n'ont pas la contrainte d'unicité du modèle.
            duplicates = conn.execute(text("SELECT 1 FROM skins GROUP BY steam_id, asset_id HAVING COUNT(*) > 1 LIMIT 1")).fetchone()
            if not duplicates:
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_skins_user_asset ON skins (steam_id, asset_id)"))

            # Les annonces CSFloat brutes ne sont plus conservées : seul le prix calculé l'est.
            conn.execute(text("DELETE FROM api_cache WHERE endpoint LIKE 'csfloat\\_%' ESCAPE '\\'"))
        except Exception as e:
            logger.warning(f"Notice migration database: {e}")
