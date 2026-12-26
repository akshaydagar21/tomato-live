"""Durable persistence, spatial index and transactional dispatch queue."""
import sqlite3
from pathlib import Path
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS actors (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('customer','restaurant','rider','admin')),
    username TEXT UNIQUE, password_hash TEXT,
    lat REAL, lng REAL, capacity INTEGER NOT NULL DEFAULT 0 CHECK(capacity >= 0),
    last_seen REAL, offline_notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS actor_online ON actors(role,offline_notified,last_seen);
CREATE VIRTUAL TABLE IF NOT EXISTS rider_geo USING rtree(seq, min_lat, max_lat, min_lng, max_lng);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES actors(id),
    restaurant_id TEXT NOT NULL REFERENCES actors(id), status TEXT NOT NULL
       CHECK(status IN ('PLACED','ACCEPTED','READY','PICKED_UP','DELIVERED','CANCELLED')),
    total_cents INTEGER NOT NULL CHECK(total_cents > 0), paid INTEGER NOT NULL DEFAULT 0 CHECK(paid IN (0,1)),
    items TEXT NOT NULL, delivery_lat REAL NOT NULL, delivery_lng REAL NOT NULL,
    pickup_lat REAL NOT NULL, pickup_lng REAL NOT NULL,
    rider_id TEXT REFERENCES actors(id), created_at REAL NOT NULL, updated_at REAL NOT NULL,
    ready_at REAL, picked_up_at REAL, delivered_at REAL, assigned_at REAL,
    idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL,
    UNIQUE(customer_id,idempotency_key)
);
CREATE INDEX IF NOT EXISTS orders_rider ON orders(rider_id,status);
CREATE INDEX IF NOT EXISTS orders_customer ON orders(customer_id,created_at);
CREATE TABLE IF NOT EXISTS offers (
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
    rider_id TEXT NOT NULL REFERENCES actors(id),
    status TEXT NOT NULL CHECK(status IN ('PENDING','ACCEPTED','EXPIRED','CANCELLED')),
    created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_offer ON offers(order_id) WHERE status='PENDING';
CREATE UNIQUE INDEX IF NOT EXISTS one_accepted_offer ON offers(order_id) WHERE status='ACCEPTED';
CREATE INDEX IF NOT EXISTS offers_rider ON offers(rider_id,status,expires_at);
CREATE INDEX IF NOT EXISTS offers_order ON offers(order_id,created_at);
CREATE TABLE IF NOT EXISTS dispatch_jobs (
    order_id TEXT PRIMARY KEY REFERENCES orders(id), due_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS dispatch_due ON dispatch_jobs(due_at);
CREATE TABLE IF NOT EXISTS payment_events (
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
    body_hash TEXT NOT NULL, received_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tracking_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL REFERENCES orders(id),
    event_type TEXT NOT NULL, payload TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS event_order ON tracking_events(order_id,seq);
"""

class Database:
    def __init__(self, path):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def init(self):
        with self.read() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def read(self):
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
