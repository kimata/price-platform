"""商品別取得クラスで共有する基底機能。"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import pathlib
import re
import time
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar, Protocol, TypeVar

import my_lib.browser
import requests
from bs4 import BeautifulSoup

from .price_quarantine import QuarantinedPrice

if TYPE_CHECKING:
    from collections.abc import Generator

    from my_lib.browser import Page

logger = logging.getLogger(__name__)


class _HasName(Protocol):
    @property
    def name(self) -> str: ...


class _HasPrice(Protocol):
    @property
    def price(self) -> int: ...


ProductT = TypeVar("ProductT", bound=_HasName)
ScrapedPriceT = TypeVar("ScrapedPriceT", bound=_HasPrice)
StoreT = TypeVar("StoreT")


class _SeleniumConfigLike(Protocol):
    @property
    def data_path(self) -> pathlib.Path: ...
    @property
    def headless(self) -> bool: ...


class FetcherConfigProtocol(Protocol):
    """`SharedBaseFetcher` が必要とする最小限の設定インターフェース。"""

    @property
    def selenium(self) -> _SeleniumConfigLike: ...


ConfigT = TypeVar("ConfigT", bound=FetcherConfigProtocol)


@dataclass(frozen=True)
class ProductNameRule:
    required_keywords: tuple[str, ...] = ()
    anchor_keywords: tuple[str, ...] = ()
    flea_market_ng_words: tuple[str, ...] = ()
    condition_ng_words: tuple[str, ...] = ()
    partial_item_ng_words: tuple[str, ...] = ()
    parts_ng_words: tuple[str, ...] = ()
    parts_ng_price_threshold: int | None = None
    exclude_product_names: tuple[str, ...] = ()
    exclude_yo_titles: bool = False
    exclude_empty_box_titles: bool = False


@dataclass(frozen=True)
class ColorLabelFilterConfig:
    color_family_keywords: dict[str, tuple[str, ...]]


class FilterReason(StrEnum):
    EXCLUDE_PRODUCT_NAME = "exclude_product_name"
    MISSING_KEYWORDS = "missing_keywords"
    FLEA_MARKET_NG_WORD = "flea_market_ng_word"
    CONDITION_NG_WORD = "condition_ng_word"
    PARTIAL_ITEM_NG_WORD = "partial_item_ng_word"
    PARTS_NG_WORD_BELOW_THRESHOLD = "parts_ng_word_below_threshold"
    POLICY_EXCLUDED = "policy_excluded"


@dataclass(frozen=True)
class TitleExclusion:
    reason: FilterReason
    matched_words: tuple[str, ...] = ()


@dataclass(frozen=True)
class FilterDecision[ScrapedPriceT: _HasPrice]:
    listing: ScrapedPriceT
    admitted: bool
    reason: FilterReason | None = None
    missing_keywords: tuple[str, ...] = ()
    matched_ng_words: tuple[str, ...] = ()
    matched_partial_item_words: tuple[str, ...] = ()
    matched_parts_words: tuple[str, ...] = ()
    matched_exclude_product_name: str | None = None


@dataclass(frozen=True)
class FilterResult[ScrapedPriceT: _HasPrice]:
    rule: ProductNameRule
    admitted: list[ScrapedPriceT]
    decisions: list[FilterDecision[ScrapedPriceT]]

    def __iter__(self):
        return iter(self.admitted)

    def __len__(self) -> int:
        return len(self.admitted)

    def __getitem__(self, index):
        return self.admitted[index]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, list):
            return self.admitted == other
        return super().__eq__(other)


class ProductNameMatchingPolicy(Protocol):
    """製品名一致判定の差し替えポリシー。"""

    def build_rule(self, *, product_name: str, base_rule: ProductNameRule) -> ProductNameRule: ...

    def keyword_in_title(self, keyword: str, title_upper: str) -> bool: ...

    def normalize_title(self, title: str) -> str: ...

    def get_title_exclusion(
        self,
        *,
        title: str,
        title_upper: str,
        title_normalized: str,
        rule: ProductNameRule,
    ) -> TitleExclusion | None: ...


@dataclass(frozen=True)
class FetcherProfile:
    """取得処理の共通プロファイル。"""

    product_name_rule: ProductNameRule
    color_label_filter: ColorLabelFilterConfig
    webdriver_profile_name: str
    matching_policy: ProductNameMatchingPolicy


@dataclass
class ReferencePrices:
    """参照価格を優先順位つきで保持するコンテナ。"""

    yodobashi: dict[str, int] = field(default_factory=dict)
    yahoo: dict[str, int] = field(default_factory=dict)
    amazon: dict[str, int] = field(default_factory=dict)

    def get_reference_price(self, product_name: str) -> int | None:
        if product_name in self.yodobashi:
            return self.yodobashi[product_name]
        if product_name in self.yahoo:
            return self.yahoo[product_name]
        if product_name in self.amazon:
            return self.amazon[product_name]
        return None


class DefaultProductNameMatchingPolicy:
    """標準的な製品名一致判定ポリシー。"""

    def build_rule(self, *, product_name: str, base_rule: ProductNameRule) -> ProductNameRule:
        required_keywords = base_rule.required_keywords or tuple(product_name.split())
        return dataclasses.replace(base_rule, required_keywords=tuple(required_keywords))

    def keyword_in_title(self, keyword: str, title_upper: str) -> bool:
        return _keyword_in_title(keyword, title_upper)

    def normalize_title(self, title: str) -> str:
        return unicodedata.normalize("NFKC", title).upper()

    def get_title_exclusion(
        self,
        *,
        title: str,
        title_upper: str,
        title_normalized: str,
        rule: ProductNameRule,
    ) -> TitleExclusion | None:
        _ = title_upper
        if rule.exclude_yo_titles and "用" in title and "専用" not in title:
            return TitleExclusion(reason=FilterReason.POLICY_EXCLUDED)
        if rule.exclude_empty_box_titles and "空箱" in title:
            return TitleExclusion(reason=FilterReason.POLICY_EXCLUDED)

        matched_flea_market = tuple(ng for ng in rule.flea_market_ng_words if ng in title_normalized)
        if matched_flea_market:
            return TitleExclusion(
                reason=FilterReason.FLEA_MARKET_NG_WORD,
                matched_words=matched_flea_market,
            )

        matched_condition = tuple(ng for ng in rule.condition_ng_words if ng in title)
        if matched_condition:
            return TitleExclusion(
                reason=FilterReason.CONDITION_NG_WORD,
                matched_words=matched_condition,
            )

        matched_partial = tuple(ng for ng in rule.partial_item_ng_words if ng in title)
        if matched_partial:
            return TitleExclusion(
                reason=FilterReason.PARTIAL_ITEM_NG_WORD,
                matched_words=matched_partial,
            )

        return None


DEFAULT_PRODUCT_NAME_MATCHING_POLICY = DefaultProductNameMatchingPolicy()


def _keyword_in_title(keyword: str, title_upper: str) -> bool:
    kw_upper = keyword.upper()
    pattern = re.escape(kw_upper)
    if re.search(rf"(?<![A-Z0-9]){pattern}(?![A-Z0-9])", title_upper):
        return True

    kw_no_hyphen = kw_upper.replace("-", "")
    title_no_hyphen = title_upper.replace("-", "")
    if kw_no_hyphen != kw_upper or title_no_hyphen != title_upper:
        pattern_no_hyphen = re.escape(kw_no_hyphen)
        if re.search(rf"(?<![A-Z0-9]){pattern_no_hyphen}(?![A-Z0-9])", title_no_hyphen):
            return True

    return False


def default_keyword_in_title(keyword: str, title_upper: str) -> bool:
    return _keyword_in_title(keyword, title_upper)


def filter_by_product_name_match[ScrapedPriceT: _HasPrice](
    prices: list[ScrapedPriceT],
    product_name: str,
    store_name: str,
    *,
    rule: ProductNameRule,
    matching_policy: ProductNameMatchingPolicy = DEFAULT_PRODUCT_NAME_MATCHING_POLICY,
) -> FilterResult[ScrapedPriceT]:
    """対象製品名に合わない出品を除外する。"""
    decisions: list[FilterDecision[ScrapedPriceT]] = []
    if not rule.required_keywords:
        return FilterResult(
            rule=rule,
            admitted=list(prices),
            decisions=[FilterDecision(listing=price, admitted=True) for price in prices],
        )

    filtered: list[ScrapedPriceT] = []
    exclude_name_keywords = {
        exclude_name: matching_policy.build_rule(
            product_name=exclude_name,
            base_rule=ProductNameRule(
                flea_market_ng_words=(),
                condition_ng_words=(),
            ),
        ).required_keywords
        for exclude_name in rule.exclude_product_names
    }

    for price in prices:
        title = getattr(price, "title", "") or ""
        title_normalized = matching_policy.normalize_title(title)
        title_upper = title_normalized

        matched_exclude = None
        for exclude_name, exclude_keywords in exclude_name_keywords.items():
            if all(matching_policy.keyword_in_title(kw, title_upper) for kw in exclude_keywords):
                matched_exclude = exclude_name
                break

        if matched_exclude:
            logger.debug(
                "%s: %s - 別製品「%s」にマッチするため除外 「%s」",
                store_name,
                product_name,
                matched_exclude,
                f"{title[:50]}..." if len(title) > 50 else title,
            )
            decisions.append(
                FilterDecision(
                    listing=price,
                    admitted=False,
                    reason=FilterReason.EXCLUDE_PRODUCT_NAME,
                    matched_exclude_product_name=matched_exclude,
                )
            )
            continue

        missing_keywords = [
            kw for kw in rule.required_keywords if not matching_policy.keyword_in_title(kw, title_upper)
        ]
        if missing_keywords:
            logger.debug(
                "%s: %s - タイトル不一致で除外 「%s」（不足: %s）",
                store_name,
                product_name,
                f"{title[:50]}..." if len(title) > 50 else title,
                ", ".join(missing_keywords),
            )
            decisions.append(
                FilterDecision(
                    listing=price,
                    admitted=False,
                    reason=FilterReason.MISSING_KEYWORDS,
                    missing_keywords=tuple(missing_keywords),
                )
            )
            continue

        title_exclusion = matching_policy.get_title_exclusion(
            title=title,
            title_upper=title_upper,
            title_normalized=title_normalized,
            rule=rule,
        )
        if title_exclusion is not None:
            decision = FilterDecision(
                listing=price,
                admitted=False,
                reason=title_exclusion.reason,
            )
            if title_exclusion.reason in (FilterReason.FLEA_MARKET_NG_WORD, FilterReason.CONDITION_NG_WORD):
                decision = FilterDecision(
                    listing=price,
                    admitted=False,
                    reason=title_exclusion.reason,
                    matched_ng_words=title_exclusion.matched_words,
                )
            elif title_exclusion.reason is FilterReason.PARTIAL_ITEM_NG_WORD:
                decision = FilterDecision(
                    listing=price,
                    admitted=False,
                    reason=title_exclusion.reason,
                    matched_partial_item_words=title_exclusion.matched_words,
                )
            decisions.append(decision)
            continue

        if (
            rule.parts_ng_words
            and rule.parts_ng_price_threshold is not None
            and price.price < rule.parts_ng_price_threshold
        ):
            matched_parts = tuple(ng for ng in rule.parts_ng_words if ng in title_normalized)
            if matched_parts:
                decisions.append(
                    FilterDecision(
                        listing=price,
                        admitted=False,
                        reason=FilterReason.PARTS_NG_WORD_BELOW_THRESHOLD,
                        matched_parts_words=matched_parts,
                    )
                )
                continue

        filtered.append(price)
        decisions.append(FilterDecision(listing=price, admitted=True))

    return FilterResult(rule=rule, admitted=filtered, decisions=decisions)


def exclude_suspicious_prices[ScrapedPriceT: _HasPrice](
    prices: list[ScrapedPriceT],
    reference_price: int,
    threshold_ratio_min: float,
    threshold_ratio_max: float,
    store_name: str,
    product_name: str,
    *,
    quarantine_recorder: Callable[[QuarantinedPrice], None] | None = None,
) -> list[ScrapedPriceT]:
    """参照価格から大きく外れた観測を除外する。

    quarantine_recorder を渡すと、除外した観測が理由付きで検疫に記録される (F4)。
    除外の事実を残すことで、ストア側の HTML 構造変化によるスクレイパー劣化や
    誤除外を後から検証できる。
    """
    threshold_min = reference_price * threshold_ratio_min
    threshold_max = reference_price * threshold_ratio_max
    filtered: list[ScrapedPriceT] = []
    excluded_count = 0

    for price in prices:
        if price.price < threshold_min or price.price > threshold_max:
            excluded_count += 1
            if quarantine_recorder is not None:
                reason = "below_min_threshold" if price.price < threshold_min else "above_max_threshold"
                quarantine_recorder(
                    QuarantinedPrice(
                        product_name=product_name,
                        store_name=store_name,
                        price=price.price,
                        reference_price=reference_price,
                        reason=reason,
                        title=getattr(price, "title", None),
                        url=getattr(price, "url", None),
                    )
                )
            continue
        filtered.append(price)

    if excluded_count > 0:
        logger.info(
            "%s: %s - 異常価格を %d 件除外 (参照価格 %s 円の %s〜%s 倍の範囲外)",
            store_name,
            product_name,
            excluded_count,
            f"{reference_price:,}",
            threshold_ratio_min,
            threshold_ratio_max,
        )

    return filtered


def filter_by_color_label[ScrapedPriceT: _HasPrice](
    prices: list[ScrapedPriceT],
    color_label: str,
    color_family: str,
    product_name: str,
    *,
    filter_config: ColorLabelFilterConfig,
    store_name: str = "フリマ",
    has_multiple_black_variants: bool = False,
) -> list[ScrapedPriceT]:
    if color_family == "black" and not has_multiple_black_variants:
        return prices

    color_keywords = {unicodedata.normalize("NFKC", color_label).upper()}
    for kw in filter_config.color_family_keywords.get(color_family, ()):
        color_keywords.add(unicodedata.normalize("NFKC", kw).upper())

    filtered: list[ScrapedPriceT] = []
    for price in prices:
        title = getattr(price, "title", "") or ""
        title_normalized = unicodedata.normalize("NFKC", title).upper()
        if any(kw in title_normalized for kw in color_keywords):
            filtered.append(price)
        else:
            logger.debug(
                "%s: %s (%s) - 色名なしで除外 「%s」",
                store_name,
                product_name,
                color_label,
                f"{title[:50]}..." if len(title) > 50 else title,
            )
    return filtered


def filter_by_product_name_profile[ScrapedPriceT: _HasPrice](
    prices: list[ScrapedPriceT],
    product_name: str,
    store_name: str,
    *,
    profile: FetcherProfile,
    exclude_product_names: list[str] | None = None,
) -> FilterResult[ScrapedPriceT]:
    """プロファイル定義を使って製品名フィルタを適用する。"""
    base_rule = profile.matching_policy.build_rule(
        product_name=product_name,
        base_rule=profile.product_name_rule,
    )
    effective_rule = dataclasses.replace(
        base_rule,
        exclude_product_names=(*base_rule.exclude_product_names, *(exclude_product_names or [])),
    )
    return filter_by_product_name_match(
        prices,
        product_name,
        store_name,
        rule=effective_rule,
        matching_policy=profile.matching_policy,
    )


def filter_by_color_label_profile[ScrapedPriceT: _HasPrice](
    prices: list[ScrapedPriceT],
    color_label: str,
    color_family: str,
    product_name: str,
    *,
    profile: FetcherProfile,
    store_name: str = "フリマ",
    has_multiple_black_variants: bool = False,
) -> list[ScrapedPriceT]:
    """プロファイル定義を使って色ラベルフィルタを適用する。"""
    return filter_by_color_label(
        prices,
        color_label,
        color_family,
        product_name,
        filter_config=profile.color_label_filter,
        store_name=store_name,
        has_multiple_black_variants=has_multiple_black_variants,
    )


class SharedBaseFetcher[ProductT: _HasName, ScrapedPriceT: _HasPrice, ConfigT: FetcherConfigProtocol, StoreT](
    ABC
):
    """HTTP / WebDriver を併用する取得基底クラス。"""

    store_type: StoreT
    MAX_SEARCH_RESULTS = 20

    #: scrape() が例外なく返した結果が、その製品×ストアの出品すべてを表すか。
    #: True のフェッチャーが返さなかった価格は「販売していない」と確認できたものとして
    #: 現在価格から削除される (空リストなら製品×ストアの現在価格がすべて消える)。
    #: True にするフェッチャーは、取得に失敗した・判定できなかった場合に空リストを
    #: 返してはならない (例外を送出する)。既定の False では現在価格を保持する。
    RESULT_IS_EXHAUSTIVE: ClassVar[bool] = False

    def __init__(self, config: ConfigT, *, webdriver_profile_name: str) -> None:
        self.config: ConfigT = config
        self._webdriver_profile_name = webdriver_profile_name
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            }
        )
        self._last_request_time = 0.0

    def _wait_for_rate_limit(self, delay: float = 1.0) -> None:
        elapsed = time.time() - self._last_request_time
        if elapsed < delay:
            time.sleep(delay - elapsed)

    def _make_request(
        self,
        url: str,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
        max_retries: int = 3,
    ) -> requests.Response | None:
        self._wait_for_rate_limit()
        request_headers = dict(headers or {})

        for attempt in range(max_retries):
            try:
                self._last_request_time = time.time()
                response = self.session.get(url, params=params, headers=request_headers, timeout=timeout)
                response.raise_for_status()
                return response
            except requests.RequestException:
                if attempt < max_retries - 1:
                    time.sleep(2**attempt)
        return None

    def _parse_html(self, html: str) -> BeautifulSoup:
        return BeautifulSoup(html, "lxml")

    def _parse_price(self, price_text: str) -> int | None:
        try:
            cleaned = price_text.replace(",", "").replace("¥", "").replace("円", "")
            cleaned = "".join(c for c in cleaned if c.isdigit())
            if cleaned:
                return int(cleaned)
        except (ValueError, AttributeError):
            pass
        return None

    @contextlib.contextmanager
    def browser_session(self) -> Generator[my_lib.browser.BrowserManager, None, None]:
        """このフェッチャー専用のブラウザを起動し、with を抜けると終了する。

        複数商品を続けて処理するときは、この中で商品ごとに `manager.page()` を開く。
        """
        from price_platform.platform import browser

        data_path = pathlib.Path(self.config.selenium.data_path)
        manager = browser.create_browser_manager(
            profile_name=self._webdriver_profile_name,
            data_dir=data_path,
            headless=self.config.selenium.headless,
        )
        try:
            yield manager
        finally:
            manager.quit()

    @contextlib.contextmanager
    def get_webdriver(self) -> Generator[Page, None, None]:
        """専用ブラウザを起動してタブを 1 つ開き、with を抜けるとタブとブラウザを閉じる。"""
        with self.browser_session() as manager, manager.page() as page:
            yield page

    @abstractmethod
    def scrape(self, product: ProductT) -> list[ScrapedPriceT]:
        """商品ごとの価格情報を取得する。"""

    def scrape_with_webdriver(
        self,
        product: ProductT,
        page: Page,
    ) -> list[ScrapedPriceT]:
        _ = page
        return self.scrape(product)

    def scrape_sold_with_webdriver(
        self,
        product: ProductT,
        page: Page,
    ) -> list[ScrapedPriceT]:
        _ = product, page
        return []

    def scrape_all(self, products: list[ProductT]) -> dict[str, list[ScrapedPriceT]]:
        results: dict[str, list[ScrapedPriceT]] = {}
        for product in products:
            try:
                prices = self.scrape(product)
                results[product.name] = prices
            except (requests.RequestException, OSError, ValueError):
                results[product.name] = []
        return results


class ProfiledSharedBaseFetcher(SharedBaseFetcher[ProductT, ScrapedPriceT, ConfigT, StoreT]):
    """取得プロファイルを静的属性として持つ共通取得基底クラス。"""

    FETCHER_PROFILE: ClassVar[FetcherProfile]

    def __init__(self, config: ConfigT) -> None:
        super().__init__(
            config,
            webdriver_profile_name=self.FETCHER_PROFILE.webdriver_profile_name,
        )
