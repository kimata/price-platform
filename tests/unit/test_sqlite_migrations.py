from __future__ import annotations

import pathlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from price_platform.notification.webpush_store import BaseWebPushStore
from price_platform.schema_registry import bundled_schema_dir, resolve_schema_path
from price_platform.sqlite_store import SQLiteStoreBase
from price_platform.store.price_event_store import BasePriceEventStore


class _EventType(StrEnum):
    STATISTICAL_LOW = "STATISTICAL_LOW"


@dataclass(frozen=True)
class _StoredEvent:
    event_type: _EventType
    priority: int
    product_id: str
    store: str
    price: int
    url: str | None
    previous_price: int | None
    reference_price: int | None
    change_percent: float | None
    period_days: int | None
    percentile_rank: float | None
    rarity_tier: str | None
    baseline_price: int | None
    sample_days: int | None
    sample_count: int | None
    rarity_window_days: int | None
    detector_version: str | None
    canonical_variant_key: str | None
    event_family: str | None
    comparison_basis: str | None
    severity: str | None
    recorded_at: datetime
    suppressed: bool = False
    superseded_by: int | None = None
    twitter_posted: bool = False
    twitter_enabled: bool = True


def _write_schema(path: pathlib.Path, sql: str) -> None:
    path.write_text(sql, encoding="utf-8")


def test_price_event_store_uses_canonical_schema_without_compat_migrations(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "events.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE price_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT,
                priority INTEGER,
                product_id TEXT,
                store TEXT,
                price INTEGER,
                url TEXT,
                previous_price INTEGER,
                reference_price INTEGER,
                change_percent REAL,
                period_days INTEGER,
                selection_key TEXT,
                recorded_at TEXT,
                suppressed INTEGER DEFAULT 0,
                superseded_by INTEGER,
                twitter_posted INTEGER DEFAULT 0,
                twitter_enabled INTEGER DEFAULT 1
            );
            """
        )

    BasePriceEventStore(
        db_path=db_path,
        selection_column="variant_id",
        event_factory=lambda row, selection: {"row": row, "selection": selection},
    )
    BasePriceEventStore(
        db_path=db_path,
        selection_column="variant_id",
        event_factory=lambda row, selection: {"row": row, "selection": selection},
    )

    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(price_events)").fetchall()}
        migrations = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        metadata = dict(conn.execute("SELECT key, value FROM schema_metadata").fetchall())

    assert "selection_key" in columns
    assert "percentile_rank" in columns
    assert "rarity_tier" in columns
    assert "baseline_price" in columns
    assert "detector_version" in columns
    assert "add-price-event-stat-columns" in migrations
    assert metadata["schema_name"] == "sqlite_price_events.schema"
    assert metadata["schema_sha256"]


def test_price_event_store_persists_stat_fields(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "events.db"
    store = BasePriceEventStore(
        db_path=db_path,
        selection_column=None,
        event_factory=lambda row, selection: {"row": row, "selection": selection},
    )
    event = _StoredEvent(
        event_type=_EventType.STATISTICAL_LOW,
        priority=3,
        product_id="p1",
        store="shop",
        price=9800,
        url="https://example.com/p1",
        previous_price=None,
        reference_price=None,
        change_percent=-12.5,
        period_days=None,
        percentile_rank=1.2,
        rarity_tier="VERY_HIGH",
        baseline_price=11200,
        sample_days=90,
        sample_count=90,
        rarity_window_days=365,
        detector_version="v2",
        canonical_variant_key="variant-1",
        event_family="statistical_low",
        comparison_basis="historical_distribution",
        severity="very_high",
        recorded_at=datetime(2026, 4, 6, 12, 0, 0),
    )

    store.save_event(event)

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT percentile_rank, rarity_tier, baseline_price, sample_days, sample_count,
                   rarity_window_days, detector_version, canonical_variant_key,
                   event_family, comparison_basis, severity
            FROM price_events
            """
        ).fetchone()

    assert row == (
        1.2,
        "VERY_HIGH",
        11200,
        90,
        90,
        365,
        "v2",
        "variant-1",
        "statistical_low",
        "historical_distribution",
        "very_high",
    )


def test_webpush_store_uses_canonical_schema_without_compat_migrations(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "webpush.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE webpush_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                endpoint TEXT UNIQUE,
                p256dh_key TEXT,
                auth_key TEXT,
                group_filter TEXT,
                product_filter TEXT,
                event_type_filter TEXT,
                created_at TEXT,
                last_used_at TEXT,
                is_active INTEGER DEFAULT 1
            );
            CREATE TABLE webpush_delivery_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subscription_id INTEGER,
                endpoint TEXT,
                status TEXT,
                event_type TEXT,
                product_id TEXT,
                sent_at TEXT,
                detail TEXT
            );
            """
        )

    BaseWebPushStore(db_path=db_path)

    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(webpush_subscriptions)").fetchall()}
        migrations = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        metadata = dict(conn.execute("SELECT key, value FROM schema_metadata").fetchall())

    assert "group_filter" in columns
    assert "product_filter" in columns
    assert "canonicalize-webpush-filters" not in migrations
    assert metadata["schema_name"] == "sqlite_webpush.schema"
    assert metadata["schema_sha256"]


def test_schema_registry_resolves_bundled_schema() -> None:
    assert (
        resolve_schema_path("sqlite_notification.schema")
        == bundled_schema_dir() / "sqlite_notification.schema"
    )


def test_sqlite_store_base_can_delay_initialization(tmp_path: pathlib.Path) -> None:
    schema_path = tmp_path / "dummy.schema"
    _write_schema(schema_path, "CREATE TABLE IF NOT EXISTS demo (id INTEGER PRIMARY KEY);")
    db_path = tmp_path / "dummy.db"

    class _DummyStore(SQLiteStoreBase):
        pass

    store = _DummyStore(
        db_path=db_path,
        schema_path=schema_path,
        auto_initialize=False,
    )

    assert not db_path.exists()

    store.initialize()

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }

    assert "demo" in tables
    assert "schema_metadata" in tables


def test_metrics_db_migrates_old_crawl_sessions_table(tmp_path: pathlib.Path) -> None:
    """B7 回帰: round_count 等の列が無い旧 DB でも書き込みが失敗しない."""
    import price_platform.metrics.server.db

    db_path = tmp_path / "metrics.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE crawl_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                duration_sec REAL,
                total_items INTEGER DEFAULT 0,
                success_items INTEGER DEFAULT 0,
                failed_items INTEGER DEFAULT 0,
                total_products INTEGER DEFAULT 0,
                success_products INTEGER DEFAULT 0
            );
            """
        )
        conn.execute("INSERT INTO crawl_sessions (started_at) VALUES ('2026-07-01T00:00:00')")

    db = price_platform.metrics.server.db.MetricsDB(db_path)

    # 旧 DB に列が追加されている
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(crawl_sessions)").fetchall()}
    assert "round_count" in columns
    assert "exit_reason" in columns

    # 書き込み側 API が OperationalError にならない
    assert db.increment_round_count(1) == 1


def test_migration_runner_applies_each_migration_once_under_concurrency(tmp_path: pathlib.Path) -> None:
    """同時に起動した複数の実行主体が、同じマイグレーションを二重適用・衝突させない。"""
    import threading
    import time

    from price_platform.sqlite_store import Migration, MigrationRunner

    db_path = tmp_path / "concurrent.db"
    with sqlite3.connect(db_path) as setup_conn:
        setup_conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT)")

    def _slow_migration(conn: sqlite3.Connection) -> None:
        # 適用済み確認から記録までの間に他方が割り込める時間を作る
        conn.execute("INSERT INTO runs DEFAULT VALUES")
        conn.commit()
        time.sleep(0.3)

    runner = MigrationRunner((Migration(name="slow-data-migration", apply=_slow_migration),))
    barrier = threading.Barrier(2)
    results: list[tuple[str, ...]] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        conn = sqlite3.connect(db_path, timeout=30)
        try:
            barrier.wait()
            results.append(runner.apply(conn))
            # 呼び出し側が後続処理（スキーマメタデータの記録等）を終えてからコミットする状況を再現する
            time.sleep(0.3)
            conn.commit()
        except BaseException as exc:
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    with sqlite3.connect(db_path) as conn:
        run_count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        applied = [row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()]

    assert errors == []
    assert run_count == 1
    assert applied == ["slow-data-migration"]
    assert sorted(results) == [(), ("slow-data-migration",)]
