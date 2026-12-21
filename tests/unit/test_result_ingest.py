"""price_platform.store.result_ingest のユニットテスト."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from price_platform.store.observation import AbsenceScope, PriceObservation
from price_platform.store.result_ingest import ScrapeResultIngestor
from price_platform.store.scrape_engine_base import ScrapeResult


class Store(enum.Enum):
    SHOP = "shop"
    FLEA = "flea"


@dataclass(frozen=True)
class Price:
    price: int


@dataclass(frozen=True)
class Rec:
    product_id: str
    store: Store
    price: int
    recorded_at: datetime


@dataclass
class FakePriceStore:
    saved: list[list[PriceObservation]] = field(default_factory=list)
    sold: list[list[Any]] = field(default_factory=list)
    flea: list[tuple[str, Store, list[Any], Any]] = field(default_factory=list)

    def save_observations(self, observations):
        self.saved.append(list(observations))
        return sum(1 for o in observations if o.absence and not o.records)

    def save_sold_records(self, records):
        self.sold.append(list(records))
        return len(records)

    def save_flea_prices(self, product_id, store, prices, *, thumb_dir=None):
        self.flea.append((product_id, store, list(prices), thumb_dir))


class SampleIngestor(ScrapeResultIngestor):
    def _price_records(self, result, recorded_at):
        if not result.prices:
            return []
        cheapest = min(result.prices, key=lambda p: p.price)
        return [Rec(result.product_id, result.store, cheapest.price, recorded_at)]

    def _sold_records_of(self, result, recorded_at):
        return [Rec(result.product_id, result.store, p.price, recorded_at) for p in result.prices]


def _result(pid="p1", store=Store.SHOP, prices=(), *, success=True, last=False, sold=False, absence=None):
    return ScrapeResult(
        product_id=pid,
        store=store,
        prices=[Price(p) for p in prices],
        success=success,
        is_last_store_for_product=last,
        is_sold=sold,
        absence=absence if absence is not None else AbsenceScope.unknown(),
    )


def _ingestor(price_store, **kwargs):
    kwargs.setdefault("batch_size", 1)
    return SampleIngestor(price_store, flea_market_stores={Store.FLEA}, **kwargs)


class TestObservations:
    def test_priced_result_saves_cheapest(self):
        ps = FakePriceStore()
        ingestor = _ingestor(ps)
        ingestor.ingest(_result(prices=[300, 100, 200], last=True))
        [[obs]] = ps.saved
        assert [r.price for r in obs.records] == [100]
        assert not obs.absence
        assert ingestor.saved_price_count == 1

    def test_unknown_empty_result_is_not_saved(self):
        ps = FakePriceStore()
        _ingestor(ps).ingest(_result(last=True))
        assert ps.saved == []

    def test_confirmed_absence_is_passed_to_store(self):
        ps = FakePriceStore()
        _ingestor(ps).ingest(_result(absence=AbsenceScope.whole(), last=True))
        [[obs]] = ps.saved
        assert obs.records == []
        assert obs.absence == AbsenceScope.whole()

    def test_failed_result_never_reports_absence(self):
        ps = FakePriceStore()
        _ingestor(ps).ingest(_result(success=False, absence=AbsenceScope.whole(), last=True))
        assert ps.saved == []

    def test_results_keep_their_order(self):
        ps = FakePriceStore()
        ingestor = _ingestor(ps)
        ingestor.ingest(_result(absence=AbsenceScope.whole()))
        ingestor.ingest(_result(prices=[500], last=True))
        [[first, second]] = ps.saved
        assert first.absence
        assert [r.price for r in second.records] == [500]


class TestFleaListings:
    def test_successful_flea_result_replaces_listings_even_if_empty(self, tmp_path):
        ps = FakePriceStore()
        _ingestor(ps, thumb_dir=tmp_path).ingest(_result(store=Store.FLEA, last=True))
        assert ps.flea == [("p1", Store.FLEA, [], tmp_path)]

    def test_failed_flea_result_keeps_listings(self):
        ps = FakePriceStore()
        _ingestor(ps).ingest(_result(store=Store.FLEA, success=False, last=True))
        assert ps.flea == []

    def test_sold_result_does_not_touch_listings(self):
        ps = FakePriceStore()
        ingestor = _ingestor(ps)
        ingestor.ingest(_result(store=Store.FLEA, prices=[100, 200], sold=True, last=True))
        assert ps.flea == []
        assert ps.saved == []
        assert [[r.price for r in batch] for batch in ps.sold] == [[100, 200]]
        assert ingestor.saved_sold_count == 2


class TestBatching:
    def test_saves_after_batch_size_products(self):
        ps = FakePriceStore()
        ingestor = _ingestor(ps, batch_size=2)
        ingestor.ingest(_result(pid="p1", prices=[100], last=True))
        assert ps.saved == []
        ingestor.ingest(_result(pid="p2", prices=[200]))
        assert ps.saved == []
        ingestor.ingest(_result(pid="p2", store=Store.FLEA, prices=[150], last=True))
        assert [len(batch) for batch in ps.saved] == [3]

    def test_flush_saves_remaining(self):
        ps = FakePriceStore()
        ingestor = _ingestor(ps, batch_size=10)
        ingestor.ingest(_result(prices=[100], last=True))
        ingestor.flush()
        assert len(ps.saved) == 1
        ingestor.flush()  # 2 回目は何もしない
        assert len(ps.saved) == 1

    def test_callbacks(self):
        ps = FakePriceStore()
        saved_batches: list[set[str]] = []
        updated: list[str] = []
        ingestor = _ingestor(
            ps,
            batch_size=2,
            on_prices_saved=saved_batches.append,
            on_product_updated=updated.append,
        )
        ingestor.ingest(_result(pid="p1", prices=[100], last=True))
        ingestor.ingest(_result(pid="p2", last=True))  # 価格なし・不明
        assert saved_batches == [{"p1", "p2"}]
        assert updated == ["p1"]

    def test_absence_only_batch_notifies_update_but_not_events(self):
        ps = FakePriceStore()
        saved_batches: list[set[str]] = []
        updated: list[str] = []
        ingestor = _ingestor(ps, on_prices_saved=saved_batches.append, on_product_updated=updated.append)
        ingestor.ingest(_result(absence=AbsenceScope.whole(), last=True))
        assert saved_batches == []
        assert updated == ["p1"]
