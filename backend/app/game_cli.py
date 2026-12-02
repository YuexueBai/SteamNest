"""游戏赠送运维命令行。

下单按服务账号钱包余额预扣；支付成功但还没有库存礼物副本的订单会保持 ``paid``
并等待自动购买或运维人工在 Steam 用钱包采购。本工具用于查看待履约订单、手动重试赠送，
以及在人工核对扣款结果后重置购买状态：

    python -m app.game_cli list-paid
    python -m app.game_cli retry <order_id>
    python -m app.game_cli clear-unconfirmed <order_id>
    python -m app.game_cli reset-purchase <order_id>

``retry`` 只处理 ``paid`` 订单，赠送对象仍是订单创建时绑定的 Steam 账号，
不会改变收款或预扣状态。
"""

import argparse
import sys

from sqlalchemy import select

from app.database import Base, SessionLocal, engine, ensure_schema_updates
from app.domain_types import GameOrderStatus, GamePurchaseStatus
from app.game_orders import deliver_order
from app.models import GameOrder
from app.security import utc_now
from app.steam_service import SteamServiceError


def _prepare_database() -> None:
    Base.metadata.create_all(bind=engine)
    ensure_schema_updates()


def list_paid() -> int:
    """列出已支付但尚未送出的订单，按服务账号分组提示需要采购的游戏。"""

    with SessionLocal() as db:
        orders = list(
            db.scalars(
                select(GameOrder)
                .where(GameOrder.status == GameOrderStatus.PAID)
                .order_by(GameOrder.service_steam_id, GameOrder.id)
            ).all()
        )
        if not orders:
            print("No paid orders waiting for purchase.")
            return 0

        for order in orders:
            reserved = (
                f"{order.reserved_cents} {order.reserved_currency or ''}".strip()
                if order.reserved_cents
                else "-"
            )
            print(
                f"{order.id}\tapp_id={order.app_id}\t{order.game_name}\t"
                f"price={order.price_formatted or order.price_cents}\t"
                f"provider={order.service_steam_id or '-'}\treserved={reserved}\t"
                f"purchase={order.purchase_status or GamePurchaseStatus.NONE.value}:"
                f"{order.purchase_reference or '-'}:"
                f"attempts={order.purchase_attempts or 0}\t"
                f"error={order.error or order.purchase_error or '-'}"
            )
    return 0


def retry(order_id: int) -> int:
    """采购完成后手动触发一次赠送；失败时打印原因并保留订单状态。"""

    with SessionLocal() as db:
        order = db.get(GameOrder, order_id)
        if order is None:
            print(f"Order {order_id} does not exist.", file=sys.stderr)
            return 1
        if order.status != GameOrderStatus.PAID:
            print(
                f"Order {order_id} is {order.status}; only paid orders can be retried.",
                file=sys.stderr,
            )
            return 1
        try:
            delivered = deliver_order(db, order)
        except SteamServiceError as exc:
            print(f"Delivery failed: {exc.detail}", file=sys.stderr)
            return 1

    print(f"Order {order_id} is now {delivered.status}.")
    return 0


def _reset_order_purchase_state(
    order_id: int,
    *,
    allowed_purchase_statuses: tuple[GamePurchaseStatus, ...],
    ineligible_message_prefix: str,
) -> int:
    with SessionLocal() as db:
        order = db.get(GameOrder, order_id)
        if order is None:
            print(f"Order {order_id} does not exist.", file=sys.stderr)
            return 1
        if (
            order.status != GameOrderStatus.PAID
            or order.purchase_status not in allowed_purchase_statuses
        ):
            print(
                f"Order {order_id} {ineligible_message_prefix} "
                f"(status={order.status}, purchase={order.purchase_status}).",
                file=sys.stderr,
            )
            return 1
        order.purchase_status = GamePurchaseStatus.FAILED.value
        order.purchase_attempts = 0
        order.purchase_error = "Manually reset after operator verification"
        order.updated_at = utc_now()
        db.commit()
    print(f"Order {order_id} is reset to retryable (purchase=failed).")
    return 0


def clear_unconfirmed(order_id: int) -> int:
    """人工核对扣款后，把 unconfirmed 订单放回可重试状态。

    仅在运维确认「Steam 没有扣款」后使用；若确认已扣款，应等待礼物副本出现后
    直接使用 retry，而不是清除状态。
    """

    return _reset_order_purchase_state(
        order_id,
        allowed_purchase_statuses=(GamePurchaseStatus.UNCONFIRMED,),
        ineligible_message_prefix="is not an unconfirmed paid order",
    )


def reset_purchase(order_id: int) -> int:
    """人工核对后重置 purchased / unconfirmed / failed 订单，允许重新自动购买。

    仅在确认 Steam 没有扣款、或礼物副本确实不存在时使用；若已经扣款，
    应等待副本出现后直接 retry，避免重复扣款。
    """

    return _reset_order_purchase_state(
        order_id,
        allowed_purchase_statuses=(
            GamePurchaseStatus.PURCHASED,
            GamePurchaseStatus.UNCONFIRMED,
            GamePurchaseStatus.FAILED,
        ),
        ineligible_message_prefix="cannot be reset",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.game_cli",
        description="Inspect paid game orders and retry gift delivery.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("list-paid", help="List paid orders waiting for purchase")
    retry_parser = subparsers.add_parser("retry", help="Retry delivery for one order")
    retry_parser.add_argument("order_id", type=int)
    clear_parser = subparsers.add_parser(
        "clear-unconfirmed",
        help="Reset an unconfirmed purchase after the operator verified Steam did not charge",
    )
    clear_parser.add_argument("order_id", type=int)
    reset_parser = subparsers.add_parser(
        "reset-purchase",
        help="Reset purchased/unconfirmed/failed purchase state after manual verification",
    )
    reset_parser.add_argument("order_id", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _prepare_database()

    if args.command == "list-paid":
        return list_paid()
    if args.command == "retry":
        return retry(args.order_id)
    if args.command == "clear-unconfirmed":
        return clear_unconfirmed(args.order_id)
    if args.command == "reset-purchase":
        return reset_purchase(args.order_id)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
