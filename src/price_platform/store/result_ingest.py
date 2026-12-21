"""スクレイプ結果を価格ストアへ反映する共通の取り込み口。

fleama 3兄弟 (pt / lens / hp) の crawler.py が重複させていた
「ScrapeResult → 保存 → イベント検出」のループを提供する。
現在価格をいつ更新し、いつ削除し、いつ保持するかの規則はここだけに置く:

- 価格あり: 履歴に追加し、現在価格を更新する
- 販売なし (ScrapeResult.absence で確認できた範囲): 現在価格を削除する
- 取得失敗 (success=False)・判定できず: 前回の現在価格を保持する

フリマの出品一覧 (current_flea_prices) も同じ規則で、取得に成功したときだけ
製品×ストア単位で置き換える。

アプリ側は ScrapedPrice から PriceRecord / SoldRecord を作る部分だけを実装する
(variant の有無や最安値の選び方がアプリで異なるため)。
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Protocol

from price_platform.platform import clock

from .observation import AbsenceScope, PriceObservation

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable, Collection, Sequence
    from datetime import datetime

    from .scrape_engine_base import ScrapeResult

logger = logging.getLogger(__name__)


class PriceSinkProtocol(Protocol):
    """取り込み口が書き込む価格ストアのインターフェース。"""

    def save_observations(self, observations: Sequence[PriceObservation]) -> int: ...

    def save_sold_records(self, records: list[Any]) -> int: ...

    def save_flea_prices(
        self,
        product_id: str,
        store: Any,
        prices: list[Any],
        *,
        thumb_dir: pathlib.Path | None = None,
    ) -> None: ...


class ScrapeResultIngestor(ABC):
    """ScrapeResult を受け取り、製品 batch_size 件ごとに価格ストアへ反映する。

    Args:
        price_store: 反映先の価格ストア
        flea_market_stores: フリマストアの集合 (出品一覧を current_flea_prices に持つ)
        batch_size: 何製品ぶんの結果をまとめて保存するか
        thumb_dir: フリマ出品のサムネイル保存先
        on_prices_saved: 価格を保存した直後に、そのバッチで処理を終えた製品 ID の
            集合を受け取るコールバック (価格イベント検出用)
        on_product_updated: 現在価格が変わりうる製品 ID を受け取るコールバック
            (表示側のキャッシュ更新通知用)
    """

    def __init__(
        self,
        price_store: PriceSinkProtocol,
        *,
        flea_market_stores: Collection[Any],
        batch_size: int,
        thumb_dir: pathlib.Path | None = None,
        on_prices_saved: Callable[[set[str]], None] | None = None,
        on_product_updated: Callable[[str], None] | None = None,
    ) -> None:
        self._price_store = price_store
        self._flea_market_stores = frozenset(flea_market_stores)
        self._batch_size = batch_size
        self._thumb_dir = thumb_dir
        self._on_prices_saved = on_prices_saved
        self._on_product_updated = on_product_updated

        self._observations: list[PriceObservation] = []
        self._sold_records: list[Any] = []
        self._processed_products: set[str] = set()
        self._updated_products: set[str] = set()

        self._saved_price_count = 0
        self._saved_sold_count = 0

    # --- アプリが提供するフック ---------------------------------------------

    @abstractmethod
    def _price_records(self, result: ScrapeResult, recorded_at: datetime) -> list[Any]:
        """販売中の取得結果から、現在価格として保存する PriceRecord を作る。

        variant×新品/中古ごとに 1 件 (最安値) を返す。result.prices が空なら空リスト。
        """
        ...

    @abstractmethod
    def _sold_records_of(self, result: ScrapeResult, recorded_at: datetime) -> list[Any]:
        """売却済みの取得結果から SoldRecord を作る。"""
        ...

    # --- 集計 ---------------------------------------------------------------

    @property
    def saved_price_count(self) -> int:
        """これまでに保存した価格レコード数。"""
        return self._saved_price_count

    @property
    def saved_sold_count(self) -> int:
        """これまでに保存した売却済みレコード数。"""
        return self._saved_sold_count

    # --- 取り込み -----------------------------------------------------------

    def ingest(self, result: ScrapeResult) -> None:
        """取得結果を 1 件取り込む。製品 batch_size 件ぶんたまったら保存する。"""
        recorded_at = clock.now()

        if result.is_sold:
            self._sold_records.extend(self._sold_records_of(result, recorded_at))
        else:
            self._ingest_on_sale(result, recorded_at)

        if result.is_last_store_for_product:
            self._processed_products.add(result.product_id)
            if len(self._processed_products) >= self._batch_size:
                self.flush()

    def _ingest_on_sale(self, result: ScrapeResult, recorded_at: datetime) -> None:
        # フリマの出品一覧は、取得に成功したときだけ置き換える (失敗時は前回を保持)
        if result.success and result.store in self._flea_market_stores:
            self._price_store.save_flea_prices(
                result.product_id,
                result.store,
                result.prices,
                thumb_dir=self._thumb_dir,
            )

        records = self._price_records(result, recorded_at)
        # 取得に失敗した結果からは「販売していない」と判断しない
        absence = result.absence if result.success else AbsenceScope.unknown()
        if not records and not absence:
            return

        self._observations.append(
            PriceObservation(
                product_id=result.product_id,
                store=result.store,
                records=records,
                absence=absence,
            )
        )
        self._updated_products.add(result.product_id)

    def flush(self) -> None:
        """たまっている結果を保存し、コールバックを呼ぶ。巡回の最後にも呼ぶこと。"""
        if self._observations:
            record_count = sum(len(o.records) for o in self._observations)
            removed = self._price_store.save_observations(self._observations)
            logger.info(
                f"バッチ保存: {record_count} 件を保存、販売終了 {removed} 件を削除"
                f"（{len(self._processed_products)} 製品処理済み）"
            )
            self._saved_price_count += record_count
            self._observations = []

            if record_count and self._on_prices_saved is not None:
                self._on_prices_saved(set(self._processed_products))

        if self._sold_records:
            saved_sold = self._price_store.save_sold_records(self._sold_records)
            logger.info(f"売却済みバッチ保存: {saved_sold} 件を保存")
            self._saved_sold_count += saved_sold
            self._sold_records = []

        self._processed_products.clear()

        if self._on_product_updated is not None:
            for product_id in sorted(self._updated_products):
                self._on_product_updated(product_id)
        self._updated_products.clear()
