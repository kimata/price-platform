"""price_platform.store.price_store_base のユニットテスト.

variant 列名を "vc_id" として具象化し、共通クエリ群の挙動を検証する。
"""

from __future__ import annotations

import enum
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

import my_lib.time
import pytest

from price_platform.store.observation import AbsenceScope, PriceObservation
from price_platform.store.price_store_base import BasePriceStore


class Store(enum.Enum):
    A = "a"
    B = "b"


@dataclass
class Rec:
    product_id: str
    vc_id: str | None
    store: Store
    price: int
    recorded_at: datetime
    is_used: bool = False
    url: str | None = None
    title: str | None = None


SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    vc_id TEXT,
    store TEXT NOT NULL,
    price INTEGER NOT NULL,
    url TEXT,
    title TEXT,
    is_used INTEGER NOT NULL DEFAULT 0,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS current_prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    vc_id TEXT,
    store TEXT NOT NULL,
    is_used INTEGER NOT NULL DEFAULT 0,
    price INTEGER NOT NULL,
    url TEXT,
    title TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(product_id, vc_id, store, is_used)
);
"""


class SampleStore(BasePriceStore):
    VARIANT_COLUMN = "vc_id"

    def __init__(self, db_path, schema_path):
        self._local = threading.local()
        super().__init__(db_path=db_path, schema_path=schema_path)

    def _row_to_record(self, row):
        return Rec(
            product_id=row["product_id"],
            vc_id=row["vc_id"] if "vc_id" in row.keys() else None,  # noqa: SIM118 - sqlite3.Row は in が値検索
            store=Store(row["store"]),
            price=row["price"],
            recorded_at=datetime.fromisoformat(row["recorded_at"]),
            is_used=bool(row["is_used"]),
            url=row["url"] if "url" in row.keys() else None,  # noqa: SIM118 - sqlite3.Row は in が値検索
            title=row["title"] if "title" in row.keys() else None,  # noqa: SIM118 - sqlite3.Row は in が値検索
        )

    def _variant_of(self, record):
        return record.vc_id


@pytest.fixture
def store(tmp_path):
    schema = tmp_path / "price.schema"
    schema.write_text(SCHEMA)
    return SampleStore(db_path=tmp_path / "data" / "price.db", schema_path=schema)


def _rec(pid="p1", vc: str | None = "V1", store=Store.A, price=1000, days_ago=0, is_used=False):
    return Rec(
        product_id=pid,
        vc_id=vc,
        store=store,
        price=price,
        recorded_at=my_lib.time.now() - timedelta(days=days_ago),
        is_used=is_used,
    )


class TestSaveAndGet:
    def test_save_price_and_current_batch(self, store):
        store.save_price(_rec(price=1000))
        batch = store.get_current_prices_batch(["p1"])
        assert len(batch["p1"]) == 1
        assert batch["p1"][0].price == 1000
        assert batch["p1"][0].vc_id == "V1"

    def test_upsert_replaces_current(self, store):
        store.save_price(_rec(price=1000))
        store.save_price(_rec(price=900))  # 同一 (product, vc, store, is_used)
        batch = store.get_current_prices_batch(["p1"])
        assert len(batch["p1"]) == 1
        assert batch["p1"][0].price == 900

    def test_null_variant_no_duplicate(self, store):
        store.save_prices([_rec(vc=None, price=1000)])
        store.save_prices([_rec(vc=None, price=800)])
        batch = store.get_current_prices_batch(["p1"])
        assert len(batch["p1"]) == 1
        assert batch["p1"][0].price == 800

    def test_save_prices_empty(self, store):
        store.save_prices([])  # 例外なし
        assert store.get_current_prices_batch(["p1"]) == {"p1": []}


class TestHistoryAndLowest:
    def _seed(self, store):
        store.save_prices(
            [
                _rec(price=1200, days_ago=20),
                _rec(price=1100, days_ago=10),
                _rec(price=1000, days_ago=1),
                _rec(vc="V2", store=Store.B, price=1500, days_ago=1),
            ]
        )

    def test_history_ordered(self, store):
        self._seed(store)
        hist = store.get_price_history("p1", days=90)
        assert [h.price for h in hist] == [1200, 1100, 1000, 1500]

    def test_history_store_filter(self, store):
        self._seed(store)
        hist = store.get_price_history("p1", days=90, store=Store.B)
        assert [h.price for h in hist] == [1500]

    def test_history_selection_filter(self, store):
        self._seed(store)
        hist = store.get_price_history("p1", days=90, selection_key="V2")
        assert [h.price for h in hist] == [1500]

    def test_lowest_price(self, store):
        self._seed(store)
        low = store.get_lowest_price("p1", days=90)
        assert low is not None
        assert low.price == 1000

    def test_last_known_price_by_stores(self, store):
        self._seed(store)
        assert store.get_last_known_price_by_stores("p1", [Store.A, Store.B]) == 1000
        assert store.get_last_known_price_by_stores("p1", [Store.B]) == 1500
        assert store.get_last_known_price_by_stores("nope", [Store.A]) is None
        assert store.get_last_known_price_by_stores("p1", []) is None

    def test_last_known_price_uses_latest_per_variant_and_store(self, store):
        store.save_prices([_rec(vc="V1", price=500, days_ago=10)])  # 過去の安値は使わない
        store.save_prices([_rec(vc="V1", price=1200, days_ago=1)])
        store.save_prices([_rec(vc="V2", price=1100, days_ago=3)])
        store.save_prices([_rec(vc="V1", store=Store.B, price=900, is_used=True)])  # 中古は対象外
        assert store.get_last_known_price_by_stores("p1", [Store.A, Store.B]) == 1100

    def test_last_known_price_survives_removal_from_current(self, store):
        store.save_prices([_rec(price=1000)])
        store.save_observations(
            [PriceObservation(product_id="p1", store=Store.A, records=[], absence=AbsenceScope.whole())]
        )
        assert store.get_current_prices_batch(["p1"]) == {"p1": []}
        assert store.get_last_known_price_by_stores("p1", [Store.A]) == 1000


class TestMisc:
    def test_last_update_times(self, store):
        assert store.get_last_update_time() is None
        store.save_prices([_rec(pid="p1", days_ago=1), _rec(pid="p2", days_ago=0)])
        assert store.get_last_update_time() is not None
        updates = store.get_product_last_updates()
        assert set(updates.keys()) == {"p1", "p2"}

    def test_cleanup_old_records(self, store):
        store.save_prices([_rec(days_ago=400), _rec(days_ago=1)])
        deleted = store.cleanup_old_records(days=365)
        assert deleted == 1
        assert store.get_last_update_time() is not None

    def test_request_connection_shares(self, store):
        with store.request_connection():
            store.save_price(_rec(price=1000))
            batch = store.get_current_prices_batch(["p1"])
        assert batch["p1"][0].price == 1000


def _current(store, pid="p1"):
    """現在価格を (variant, store, is_used) -> price の辞書で返す。"""
    return {(r.vc_id, r.store, r.is_used): r.price for r in store.get_current_prices_batch([pid])[pid]}


def _obs(records, *, absence=None, pid="p1", store=Store.A):
    return PriceObservation(
        product_id=pid,
        store=store,
        records=records,
        absence=absence if absence is not None else AbsenceScope.unknown(),
    )


class TestSaveObservations:
    """取得結果の反映: 価格あり → 更新、販売なし → 削除、不明 → 保持。"""

    def test_priced_observation_saves_history_and_current(self, store):
        removed = store.save_observations([_obs([_rec(price=1000)])])
        assert removed == 0
        assert _current(store) == {("V1", Store.A, False): 1000}
        assert len(store.get_price_history("p1")) == 1

    def test_unknown_empty_observation_keeps_current(self, store):
        store.save_prices([_rec(price=1000)])
        assert store.save_observations([_obs([])]) == 0
        assert _current(store) == {("V1", Store.A, False): 1000}

    def test_whole_absence_removes_everything_not_observed(self, store):
        store.save_prices([_rec(vc="V1", price=1000), _rec(vc="V2", price=2000), _rec(vc=None, price=3000)])
        store.save_prices([_rec(vc="V1", price=500, is_used=True)])
        removed = store.save_observations([_obs([_rec(vc="V2", price=1900)], absence=AbsenceScope.whole())])
        assert removed == 3
        assert _current(store) == {("V2", Store.A, False): 1900}

    def test_whole_absence_with_no_prices_clears_product_store(self, store):
        store.save_prices([_rec(price=1000), _rec(store=Store.B, price=1100)])
        store.save_prices([_rec(pid="p2", price=1200)])
        assert store.save_observations([_obs([], absence=AbsenceScope.whole())]) == 1
        # 別ストア・別製品には触れない
        assert _current(store) == {("V1", Store.B, False): 1100}
        assert _current(store, "p2") == {("V1", Store.A, False): 1200}

    def test_variant_absence_removes_only_those_variants(self, store):
        store.save_prices([_rec(vc="V1", price=1000), _rec(vc="V2", price=2000), _rec(vc="V3", price=3000)])
        removed = store.save_observations(
            [_obs([_rec(vc="V1", price=900)], absence=AbsenceScope.of_variants({"V2"}))]
        )
        assert removed == 1
        # V3 は確認できていないので保持する
        assert _current(store) == {("V1", Store.A, False): 900, ("V3", Store.A, False): 3000}

    def test_null_variant_can_be_named_absent(self, store):
        store.save_prices([_rec(vc=None, price=1000), _rec(vc="V1", price=2000)])
        assert store.save_observations([_obs([], absence=AbsenceScope.of_variants({None}))]) == 1
        assert _current(store) == {("V1", Store.A, False): 2000}

    def test_absence_does_not_delete_history(self, store):
        store.save_prices([_rec(price=1000)])
        store.save_observations([_obs([], absence=AbsenceScope.whole())])
        assert _current(store) == {}
        assert len(store.get_price_history("p1")) == 1

    def test_later_observation_wins_within_a_batch(self, store):
        """API で「販売なし」→ 個別スクレイプで価格あり、の順なら価格が残る。"""
        store.save_observations(
            [
                _obs([], absence=AbsenceScope.whole()),
                _obs([_rec(price=1000)]),
            ]
        )
        assert _current(store) == {("V1", Store.A, False): 1000}

    def test_empty_list_is_noop(self, store):
        assert store.save_observations([]) == 0


class TestExpireCurrentPrices:
    def test_removes_only_rows_older_than_max_age(self, store):
        store.save_prices([_rec(vc="old", price=1000, days_ago=8), _rec(vc="new", price=2000, days_ago=6)])
        assert store.expire_current_prices(timedelta(days=7)) == 1
        assert _current(store) == {("new", Store.A, False): 2000}
        # 履歴は残す
        assert len(store.get_price_history("p1", days=30)) == 2

    def test_expires_additional_tables(self, tmp_path):
        class FleaStore(SampleStore):
            EXPIRING_TABLES = ("current_prices", "current_flea_prices")

        schema = tmp_path / "price.schema"
        schema.write_text(
            SCHEMA
            + """
CREATE TABLE IF NOT EXISTS current_flea_prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""
        )
        flea_store = FleaStore(db_path=tmp_path / "data" / "price.db", schema_path=schema)
        now = my_lib.time.now()
        with flea_store._get_connection() as conn:
            conn.executemany(
                "INSERT INTO current_flea_prices (product_id, updated_at) VALUES (?, ?)",
                [("p1", (now - timedelta(days=10)).isoformat()), ("p2", now.isoformat())],
            )
            conn.commit()

        assert flea_store.expire_current_prices(timedelta(days=7)) == 1
        with flea_store._get_connection() as conn:
            rows = conn.execute("SELECT product_id FROM current_flea_prices").fetchall()
        assert [r["product_id"] for r in rows] == ["p2"]


# --- variant を持たないアプリ (lens-fleama) ---------------------------------

PLAIN_SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    store TEXT NOT NULL,
    price INTEGER NOT NULL,
    url TEXT,
    title TEXT,
    is_used BOOLEAN NOT NULL DEFAULT FALSE,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS current_prices (
    product_id TEXT NOT NULL,
    store TEXT NOT NULL,
    is_used BOOLEAN NOT NULL DEFAULT FALSE,
    price INTEGER NOT NULL,
    url TEXT,
    title TEXT,
    updated_at TEXT,
    PRIMARY KEY (product_id, store, is_used)
);
"""


class PlainStore(SampleStore):
    VARIANT_COLUMN = None

    def _variant_of(self, record):
        return None


@pytest.fixture
def plain_store(tmp_path):
    schema = tmp_path / "price.schema"
    schema.write_text(PLAIN_SCHEMA)
    return PlainStore(db_path=tmp_path / "data" / "price.db", schema_path=schema)


class TestWithoutVariantColumn:
    def test_save_and_upsert(self, plain_store):
        plain_store.save_prices([_rec(vc=None, price=1000)])
        plain_store.save_price(_rec(vc=None, price=900))
        assert _current(plain_store) == {(None, Store.A, False): 900}
        assert len(plain_store.get_price_history("p1")) == 2
        assert plain_store.get_lowest_price("p1").price == 900

    def test_whole_absence_removes_new_and_used(self, plain_store):
        plain_store.save_prices([_rec(vc=None, price=1000), _rec(vc=None, price=700, is_used=True)])
        plain_store.save_prices([_rec(vc=None, store=Store.B, price=1100)])
        removed = plain_store.save_observations(
            [_obs([_rec(vc=None, price=950)], absence=AbsenceScope.whole())]
        )
        assert removed == 1
        assert _current(plain_store) == {(None, Store.A, False): 950, (None, Store.B, False): 1100}

    def test_unknown_keeps_current(self, plain_store):
        plain_store.save_prices([_rec(vc=None, price=1000)])
        assert plain_store.save_observations([_obs([])]) == 0
        assert _current(plain_store) == {(None, Store.A, False): 1000}

    def test_expire(self, plain_store):
        plain_store.save_prices([_rec(vc=None, price=1000, days_ago=8)])
        plain_store.save_prices([_rec(vc=None, store=Store.B, price=1100)])
        assert plain_store.expire_current_prices(timedelta(days=7)) == 1
        assert _current(plain_store) == {(None, Store.B, False): 1100}
