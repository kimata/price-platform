"""価格データ永続化ストアの共通基底 (fleama アプリ向け)。

pt-fleama (variant_id)・hp-fleama (color_id)・lens-fleama (variant なし) の
price_store が重複させていた、「variant 列の有無と列名のみが異なる」クエリ群を
提供する。variant 列名はサブクラスの VARIANT_COLUMN で与える (持たない場合は None)。

現在価格テーブル (current_prices) は「いま販売されている価格」だけを保持する。
この不変条件は書き込み側で守る:

- save_observations(): 取得結果を反映する唯一の入口。価格を UPSERT し、
  販売していないことを確認できた範囲の現在価格を削除する。
- expire_current_prices(): 取得に失敗し続けた・巡回対象から外れた等で
  更新されなくなった現在価格を、一定期間後に削除する。

参照側 (API・イベント検出・統計) は鮮度を気にせず current_prices を読んでよい。

移動対象は「VARIANT_COLUMN と _row_to_record / _variant_of フックだけで
表現できる」メソッドに限定する。統計・フリマ・売却済みなどアプリ固有モデルの
生成を伴うメソッドや、API シグネチャがアプリ間で異なるメソッド
(get_current_prices の include_unassigned/include_unknown 等) はアプリ側に残す。
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

import my_lib.platform.time

from price_platform.sqlite_store import SQLiteStoreBase
from price_platform.store.selection import append_selection_filter

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from price_platform.store.observation import PriceObservation

logger = logging.getLogger(__name__)


class BasePriceStore(SQLiteStoreBase):
    """価格ストアの共通基底。

    サブクラスは以下を定義する:
    - VARIANT_COLUMN: variant 列名 ("variant_id" / "color_id")。持たない場合は None
    - EXPIRING_TABLES: expire_current_prices() が掃除する「現在の状態」テーブル
    - _row_to_record(row): 行を PriceRecord へ変換
    - _variant_of(record): PriceRecord から variant 値を取り出す (variant を持つ場合)
    - __init__ で self._local = threading.local() を設定し super().__init__(...) を呼ぶ

    注意: VARIANT_COLUMN / EXPIRING_TABLES はサブクラス定義のクラス定数であり、
    外部入力ではないため f-string での SQL 埋め込みは安全 (S608 は該当しない)。
    """

    VARIANT_COLUMN: ClassVar[str | None]

    #: updated_at 列を持ち、更新が止まった行を失効させるテーブル。
    #: フリマ出品 (current_flea_prices) を持つアプリはサブクラスで追加する。
    EXPIRING_TABLES: ClassVar[tuple[str, ...]] = ("current_prices",)

    _local: Any

    # --- サブクラスが提供するフック -----------------------------------------

    def _row_to_record(self, row: sqlite3.Row) -> Any:
        """DB 行を PriceRecord に変換する (アプリ固有)。"""
        raise NotImplementedError

    def _variant_of(self, record: Any) -> str | None:
        """PriceRecord から variant 値 (variant_id / color_id) を取り出す。

        variant を持たないアプリ (VARIANT_COLUMN が None) では実装不要。
        """
        if self.VARIANT_COLUMN is None:
            return None
        raise NotImplementedError

    # --- variant 列の有無を吸収するヘルパー ----------------------------------

    def _price_columns(self, tail: tuple[str, ...]) -> tuple[str, ...]:
        """product_id, [variant], store に tail を続けた列名の並び。"""
        vc = self.VARIANT_COLUMN
        head = ("product_id", vc, "store") if vc is not None else ("product_id", "store")
        return (*head, *tail)

    def _price_key_values(self, record: Any) -> tuple[Any, ...]:
        """_price_columns() の先頭 (product_id, [variant], store) に対応する値。"""
        if self.VARIANT_COLUMN is not None:
            return (record.product_id, self._variant_of(record), record.store.value)
        return (record.product_id, record.store.value)

    def _history_row(self, record: Any) -> tuple[Any, ...]:
        return (
            *self._price_key_values(record),
            record.price,
            record.url,
            record.title,
            record.is_used,
            record.recorded_at.isoformat(),
        )

    def _current_row(self, record: Any) -> tuple[Any, ...]:
        return (
            *self._price_key_values(record),
            record.is_used,
            record.price,
            record.url,
            record.title,
            record.recorded_at.isoformat(),
        )

    def _insert_history_sql(self) -> str:
        columns = self._price_columns(("price", "url", "title", "is_used", "recorded_at"))
        placeholders = ", ".join("?" for _ in columns)
        return f"INSERT INTO prices ({', '.join(columns)}) VALUES ({placeholders})"  # noqa: S608

    def _upsert_current_sql(self) -> str:
        columns = self._price_columns(("is_used", "price", "url", "title", "updated_at"))
        key_columns = self._price_columns(("is_used",))
        placeholders = ", ".join("?" for _ in columns)
        return f"""
            INSERT INTO current_prices ({", ".join(columns)})
            VALUES ({placeholders})
            ON CONFLICT({", ".join(key_columns)}) DO UPDATE SET
                price = excluded.price,
                url = excluded.url,
                title = excluded.title,
                updated_at = excluded.updated_at
            """  # noqa: S608

    # --- 接続管理 -----------------------------------------------------------

    @contextmanager
    def _get_connection(self) -> Generator[sqlite3.Connection, None, None]:
        """リクエストスコープの共有接続があれば再利用し、なければ新規接続する。"""
        shared: sqlite3.Connection | None = getattr(self._local, "shared_conn", None)
        if shared is not None:
            yield shared
        else:
            with self.connection() as conn:
                conn.row_factory = sqlite3.Row
                yield conn

    @contextmanager
    def request_connection(self) -> Generator[None, None, None]:
        """リクエストライフサイクル中、1つの DB 接続を共有する。"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            self._local.shared_conn = conn
            try:
                yield
            finally:
                self._local.shared_conn = None

    # --- 現在価格の UPSERT --------------------------------------------------

    def _upsert_current_price(self, conn: sqlite3.Connection, record: Any) -> None:
        """current_prices テーブルを UPSERT する。"""
        self._upsert_current_prices_batch(conn, [record])

    def _upsert_current_prices_batch(self, conn: sqlite3.Connection, records: Sequence[Any]) -> None:
        """複数レコードで current_prices を UPSERT する。"""
        vc = self.VARIANT_COLUMN
        if vc is not None:
            # SQLite の UNIQUE 制約は NULL を distinct 扱いするため、
            # variant=NULL のレコードは ON CONFLICT が発火しない。事前 DELETE で重複を防ぐ。
            null_variant_keys = [
                (r.product_id, r.store.value, r.is_used) for r in records if self._variant_of(r) is None
            ]
            if null_variant_keys:
                conn.executemany(
                    f"DELETE FROM current_prices "  # noqa: S608 - VARIANT_COLUMN はクラス定数
                    f"WHERE product_id = ? AND {vc} IS NULL AND store = ? AND is_used = ?",
                    null_variant_keys,
                )
        conn.executemany(self._upsert_current_sql(), [self._current_row(r) for r in records])

    # --- 価格の保存 ---------------------------------------------------------

    def save_price(self, record: Any) -> None:
        """単一の価格レコードを保存する。"""
        self.save_prices([record])

    def save_prices(self, records: list[Any]) -> None:
        """複数の価格レコードを履歴に追加し、現在価格を更新する。

        取得結果の反映には save_observations() を使う。このメソッドは
        「販売していない」ことを伝えられないため、現在価格を削除できない。
        """
        if not records:
            return

        with self._get_connection() as conn:
            conn.executemany(self._insert_history_sql(), [self._history_row(r) for r in records])
            self._upsert_current_prices_batch(conn, records)
            conn.commit()
        logger.info(f"Saved {len(records)} price records")

    def save_observations(self, observations: Sequence[PriceObservation]) -> int:
        """取得結果を反映する: 価格を保存し、販売していない現在価格を削除する。

        同じ製品×ストアの結果が複数あるとき (API と個別スクレイプ等) は、
        渡された順に反映する。後の結果が前の結果を上書きする。

        Returns:
            削除した現在価格の行数
        """
        if not observations:
            return 0

        saved = 0
        removed = 0
        with self._get_connection() as conn:
            for observation in observations:
                if observation.records:
                    conn.executemany(
                        self._insert_history_sql(), [self._history_row(r) for r in observation.records]
                    )
                    self._upsert_current_prices_batch(conn, observation.records)
                    saved += len(observation.records)
                removed += self._delete_absent_current_prices(conn, observation)
            conn.commit()

        if saved or removed:
            logger.info(f"Saved {saved} price records, removed {removed} current prices no longer on sale")
        return removed

    def _delete_absent_current_prices(self, conn: sqlite3.Connection, observation: PriceObservation) -> int:
        """販売していないことを確認できた範囲の現在価格を削除する。"""
        if not observation.absence:
            return 0

        vc = self.VARIANT_COLUMN
        variant_expr = vc if vc is not None else "NULL"
        kept = {(self._variant_of(r), bool(r.is_used)) for r in observation.records}
        rows = conn.execute(
            f"SELECT rowid AS row_id, {variant_expr} AS variant, is_used "  # noqa: S608
            "FROM current_prices WHERE product_id = ? AND store = ?",
            (observation.product_id, observation.store.value),
        ).fetchall()
        stale_row_ids = [
            (row["row_id"],)
            for row in rows
            if observation.absence.covers(row["variant"])
            and (row["variant"], bool(row["is_used"])) not in kept
        ]
        if stale_row_ids:
            conn.executemany("DELETE FROM current_prices WHERE rowid = ?", stale_row_ids)
        return len(stale_row_ids)

    def expire_current_prices(self, max_age: timedelta) -> int:
        """max_age より長く更新されていない「現在の状態」の行を削除する。

        取得に失敗し続けている・巡回対象から外れた (カタログから削除、ストア無効化) 等、
        save_observations() では消せない行の安全網。全製品を巡回し終えたタイミングで呼ぶ。
        max_age は巡回 1 周の所要時間より十分長くすること。

        Returns:
            削除した行数 (EXPIRING_TABLES の合計)
        """
        cutoff = (my_lib.platform.time.now() - max_age).isoformat()
        expired = 0
        with self._get_connection() as conn:
            for table in self.EXPIRING_TABLES:
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE updated_at < ?",  # noqa: S608 - クラス定数
                    (cutoff,),
                )
                if cursor.rowcount:
                    logger.info(f"Expired {cursor.rowcount} rows not updated since {cutoff} in {table}")
                expired += cursor.rowcount
            conn.commit()
        return expired

    # --- 価格の取得 ---------------------------------------------------------

    def get_price_history(
        self,
        product_id: str,
        days: int = 30,
        store: Any = None,
        selection_key: Any = None,
    ) -> list[Any]:
        """製品の価格履歴を取得する。"""
        since = my_lib.platform.time.now() - timedelta(days=days)
        resolved_selection = str(selection_key) if selection_key is not None else None
        with self._get_connection() as conn:
            query = """
                SELECT * FROM prices
                WHERE product_id = ? AND recorded_at >= ?
            """
            params: list[object] = [product_id, since.isoformat()]

            if store:
                query += " AND store = ?"
                params.append(store.value)

            if self.VARIANT_COLUMN is not None:
                query, params = append_selection_filter(
                    query=query,
                    params=params,
                    column_name=self.VARIANT_COLUMN,
                    selection_value=resolved_selection,
                )

            query += " ORDER BY recorded_at ASC"
            cursor = conn.execute(query, params)
            return [self._row_to_record(row) for row in cursor.fetchall()]

    def get_lowest_price(
        self,
        product_id: str,
        is_used: bool | None = None,
        days: int | None = None,
        selection_key: Any = None,
    ) -> Any:
        """製品の最安値レコードを取得する。"""
        since = None
        if days:
            since = my_lib.platform.time.now() - timedelta(days=days)
        resolved_selection = str(selection_key) if selection_key is not None else None

        with self._get_connection() as conn:
            query = "SELECT * FROM prices WHERE product_id = ?"
            params: list[object] = [product_id]

            if is_used is not None:
                query += " AND is_used = ?"
                params.append(is_used)

            if since:
                query += " AND recorded_at >= ?"
                params.append(since.isoformat())

            if self.VARIANT_COLUMN is not None:
                query, params = append_selection_filter(
                    query=query,
                    params=params,
                    column_name=self.VARIANT_COLUMN,
                    selection_value=resolved_selection,
                )

            query += " ORDER BY price ASC LIMIT 1"
            cursor = conn.execute(query, params)
            row = cursor.fetchone()
            return self._row_to_record(row) if row else None

    def get_last_known_price_by_stores(
        self,
        product_id: str,
        stores: list[Any],
        is_used: bool = False,
    ) -> int | None:
        """指定ストア群で最後に取得できた価格のうち、最安値を取得する。

        基準価格の補完用。いまは販売していない (現在価格が無い) ストアについても、
        履歴に残っている最後の価格を使う。variant を持つ場合は variant ごとの
        最後の価格を対象にする。
        """
        if not stores:
            return None

        vc = self.VARIANT_COLUMN
        group_by = f"{vc}, store" if vc is not None else "store"
        with self._get_connection() as conn:
            placeholders = ",".join("?" for _ in stores)
            # SQLite は MAX() と並べた非集約列を、最大値を持つ行から取る
            cursor = conn.execute(
                f"""
                SELECT MIN(price) as min_price
                FROM (
                    SELECT price, MAX(recorded_at)
                    FROM prices
                    WHERE product_id = ?
                      AND store IN ({placeholders})
                      AND is_used = ?
                    GROUP BY {group_by}
                )
                """,  # noqa: S608 - placeholders は ? のみ、group_by はクラス定数
                [product_id, *[s.value for s in stores], is_used],
            )
            row = cursor.fetchone()
            if row and row["min_price"] is not None:
                return row["min_price"]
            return None

    def get_current_prices_batch(self, product_ids: list[str]) -> dict[str, list[Any]]:
        """複数製品の現在価格を一括取得する。"""
        if not product_ids:
            return {}

        columns = ", ".join(self._price_columns(("is_used", "price", "url", "title")))
        result: dict[str, list[Any]] = {pid: [] for pid in product_ids}
        with self._get_connection() as conn:
            placeholders = ",".join("?" for _ in product_ids)
            cursor = conn.execute(
                f"""
                SELECT {columns}, updated_at as recorded_at
                FROM current_prices
                WHERE product_id IN ({placeholders})
                """,  # noqa: S608
                product_ids,
            )
            for row in cursor.fetchall():
                record = self._row_to_record(row)
                result[record.product_id].append(record)
        return result

    # --- 更新時刻 -----------------------------------------------------------

    def get_last_update_time(self) -> datetime | None:
        """DB 中で最も新しい recorded_at を取得する。"""
        with self._get_connection() as conn:
            cursor = conn.execute("SELECT MAX(recorded_at) as last_update FROM prices")
            row = cursor.fetchone()
            if row and row["last_update"]:
                return datetime.fromisoformat(row["last_update"])
            return None

    def get_product_last_updates(self) -> dict[str, datetime]:
        """製品ごとの最新更新時刻を取得する。"""
        with self._get_connection() as conn:
            cursor = conn.execute(
                "SELECT product_id, MAX(recorded_at) as last_update FROM prices GROUP BY product_id"
            )
            result: dict[str, datetime] = {}
            for row in cursor:
                if row["last_update"]:
                    result[row["product_id"]] = datetime.fromisoformat(row["last_update"])
            return result

    # --- クリーンアップ -----------------------------------------------------

    def cleanup_old_records(self, days: int = 365) -> int:
        """指定日数より古いレコードを削除する。"""
        cutoff = my_lib.platform.time.now() - timedelta(days=days)
        with self._get_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM prices WHERE recorded_at < ?",
                (cutoff.isoformat(),),
            )
            deleted_count = cursor.rowcount
            conn.commit()
            logger.info(f"Deleted {deleted_count} old price records")
            return deleted_count
