from datetime import datetime
from sqlalchemy import (
    Column, BigInteger, Integer, String, Text, DateTime, ForeignKey, create_engine
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker
from config import DB_URL

Base = declarative_base()

class User(Base):
    __tablename__ = "users"
    telegram_id = Column(BigInteger, primary_key=True)
    username = Column(String, nullable=True)
    first_name = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

class Gift(Base):
    __tablename__ = "gifts"
    id = Column(Integer, primary_key=True)
    sender_id = Column(BigInteger, nullable=False)
    recipient_id = Column(BigInteger, nullable=False)
    recipient_username = Column(String, nullable=True)
    text = Column(Text, nullable=False, default="")
    status = Column(String, nullable=False, default="pending")  # pending/approved/rejected/opened
    kind = Column(String, nullable=False, default="envelope")   # envelope/gift
    created_at = Column(DateTime, default=datetime.utcnow)
    moderated_by = Column(BigInteger, nullable=True)
    moderated_at = Column(DateTime, nullable=True)
    opened_at = Column(DateTime, nullable=True)
    thanks_text = Column(Text, nullable=True)
    thanked_at = Column(DateTime, nullable=True)
    media = relationship("Media", back_populates="gift", cascade="all, delete-orphan")

class Media(Base):
    __tablename__ = "media"
    id = Column(Integer, primary_key=True)
    gift_id = Column(Integer, ForeignKey("gifts.id"), nullable=False)
    type = Column(String, nullable=False)   # image/video
    filename = Column(String, nullable=False)
    size = Column(Integer, nullable=False, default=0)
    gift = relationship("Gift", back_populates="media")

engine = create_engine(DB_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

def init_db():
    Base.metadata.create_all(engine)
