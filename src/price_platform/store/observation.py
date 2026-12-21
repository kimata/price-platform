"""1 回の取得で分かった「現在の販売状況」を表すモデル。

現在価格テーブル (current_prices) は「いま販売されている価格」だけを保持する。
そのために、取得結果は次の 3 通りを区別して価格ストアへ渡す:

- 価格あり: 取得できた価格で現在価格を更新する
- 販売なし: 販売していないことを確認できたので、現在価格を削除する
- 不明: 取得に失敗した・判定できなかったので、前回の現在価格を保持する

「販売なし」は :class:`AbsenceScope` で範囲を明示したときだけ成立する。
何も指定しなければ「不明」として扱われ、現在価格は消えない (安全側)。
不明のまま更新されない現在価格は、``BasePriceStore.expire_current_prices`` が
一定期間後に削除する。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ScrapeInconclusiveError(Exception):
    """ページは取得できたが、販売しているかどうかを判定できなかった。

    結果が出品すべてを表すと宣言したフェッチャー (RESULT_IS_EXHAUSTIVE) が、
    判定できないときに空リストの代わりに送出する。取得失敗として扱われ、
    前回の現在価格は保持される。
    """


@dataclass(frozen=True)
class AbsenceScope:
    """製品×ストアのうち、販売していないことを確認できた範囲。

    - ``whole_product``: 取得結果が製品×ストアの出品すべてを表す (検索型ストア、
      variant を持たないアプリの個別ページ)。結果に含まれない現在価格はすべて削除する。
    - ``variants``: 個別に確認できた variant (色・型番)。variant ごとに商品ページを
      引くストアで、在庫切れ・販売終了を確認できたものだけを挙げる。
    """

    whole_product: bool = False
    variants: frozenset[str | None] = field(default_factory=frozenset)

    @classmethod
    def unknown(cls) -> AbsenceScope:
        """販売していないことは確認できていない (現在価格を保持する)。"""
        return cls()

    @classmethod
    def whole(cls) -> AbsenceScope:
        """取得結果に含まれないものは、製品×ストア全体で販売していない。"""
        return cls(whole_product=True)

    @classmethod
    def of_variants(cls, variants: frozenset[str | None] | set[str | None]) -> AbsenceScope:
        """指定した variant は販売していない。"""
        return cls(variants=frozenset(variants))

    def covers(self, variant: str | None) -> bool:
        """variant がこの範囲に含まれるか。"""
        return self.whole_product or variant in self.variants

    def __bool__(self) -> bool:
        return self.whole_product or bool(self.variants)


@dataclass(frozen=True)
class PriceObservation:
    """1 回の取得で分かった、製品×ストアの現在価格。

    ``records`` は各アプリの PriceRecord (variant×新品/中古ごとの最安値)。
    ``absence`` の範囲にあり ``records`` に含まれない現在価格は削除される。
    """

    product_id: str
    store: Any
    records: list[Any]
    absence: AbsenceScope = field(default_factory=AbsenceScope.unknown)
