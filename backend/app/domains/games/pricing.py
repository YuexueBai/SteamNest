"""Steam 游戏定价与折扣系数计算。

一期采用固定折扣系数（环境变量 ``STEAM_GAME_DISCOUNT_RATE``，默认 0.81 = 8.1 折），
实收金额按 0.01（最小货币单位「分」）向下取整；所有定价读写收敛在本模块内，
后续切换数据库配置或成本动态调控算法时无需改动下单与路由层。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from app.core import config

BPS_SCALE = 10_000


@dataclass(frozen=True)
class GamePricingSnapshot:
    rate_bps: int
    rate: float
    label: str
    mode: Literal["fixed", "dynamic"] = "fixed"


def format_discount_label(rate_bps: int) -> str:
    """将万分比折扣系数换算为百分比文本，例如 8100 -> '81.00%'，8125 -> '81.25%'。"""

    return f"{Decimal(rate_bps) / Decimal(100):.2f}%"


def get_game_pricing() -> GamePricingSnapshot:
    """返回当前生效的游戏折扣配置快照。"""

    rate_bps = config.STEAM_GAME_DISCOUNT_RATE_BPS
    return GamePricingSnapshot(
        rate_bps=rate_bps,
        rate=float(Decimal(rate_bps) / Decimal(BPS_SCALE)),
        label=format_discount_label(rate_bps),
        mode="fixed",
    )


def compute_payable_cents(steam_price_cents: int, rate_bps: int | None = None) -> int:
    """按折扣系数计算客户实付金额（分），按 0.01 向下取整。

    对正价格游戏保底 1 分（¥0.01），避免极低价商品取整为 0 导致无法唤起支付。
    """

    if steam_price_cents <= 0:
        return 0
    effective_bps = config.STEAM_GAME_DISCOUNT_RATE_BPS if rate_bps is None else int(rate_bps)
    if effective_bps <= 0:
        raise ValueError("rate_bps must be positive")
    floored = (int(steam_price_cents) * effective_bps) // BPS_SCALE
    return max(1, floored)


def _currency_symbol(currency: str | None) -> str:
    code = (currency or "").strip().upper()
    if not code:
        return ""
    return {
        "CNY": "¥",
        "RMB": "¥",
        "USD": "$",
        "EUR": "€",
        "GBP": "£",
        "JPY": "¥",
    }.get(code, f"{code} ")


def format_price_cents(
    cents: int,
    currency: str | None,
    *,
    thousands: bool = False,
) -> str:
    """将最小货币单位（分）格式化为展示文本，例如 (8100, 'CNY') -> '¥81.00'。"""

    symbol = _currency_symbol(currency)
    amount = f"{int(cents) / 100:,.2f}" if thousands else f"{int(cents) / 100:.2f}"
    return f"{symbol}{amount}".strip()


def enrich_game_price(
    price: dict | None,
    *,
    rate_bps: int | None = None,
) -> dict | None:
    """在不改动 Steam 原始价格字段的前提下，附加折后实付价与折扣系数。"""

    if not price:
        return None
    enriched = dict(price)
    final_cents = enriched.get("final_cents")
    if final_cents is None:
        return enriched
    pricing = get_game_pricing()
    effective_bps = pricing.rate_bps if rate_bps is None else int(rate_bps)
    payable_cents = compute_payable_cents(int(final_cents), effective_bps)
    enriched["payable_cents"] = payable_cents
    enriched["payable_formatted"] = format_price_cents(
        payable_cents, enriched.get("currency")
    )
    enriched["discount_rate_bps"] = effective_bps
    return enriched
