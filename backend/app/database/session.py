import os
from pathlib import Path
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase


class Base(DeclarativeBase):
    pass


# 确保 sqlite 存储目录存在
db_url = os.getenv("DATABASE_URL", "sqlite:///./data/factory.db")
if db_url.startswith("sqlite:///"):
    sqlite_path = db_url.replace("sqlite:///", "")
    parent_dir = Path(sqlite_path).parent
    parent_dir.mkdir(parents=True, exist_ok=True)

engine = create_engine(
    db_url,
    connect_args={"check_same_thread": False} if "sqlite" in db_url else {},
    echo=False,
    future=True
)

# ⚠️ 修复：为 SQLite 开启 WAL 模式，解决多协程并发写 "database is locked" 问题
# WAL 模式下读操作不阻塞写操作，显著提升高并发场景下的可靠性
if "sqlite" in db_url:
    @event.listens_for(engine, "connect")
    def set_sqlite_pragmas(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")   # 开启 WAL 模式
        cursor.execute("PRAGMA synchronous=NORMAL") # WAL 下 NORMAL 足够安全且更快
        cursor.execute("PRAGMA busy_timeout=5000")  # 锁等待 5s 后再报错，而非立即失败
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, future=True)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
