"""游戏赠送运维命令行。

下单按服务账号钱包余额预扣；支付成功但还没有库存礼物副本的订单会保持 ``paid``
并等待自动购买或运维人工在 Steam 用钱包采购。本工具用于查看待履约订单、手动重试赠送，
以及在人工核对扣款结果后重置购买状态：

    python -m app.cli.game_cli list-paid
    python -m app.cli.game_cli retry <order_id>
    python -m app.cli.game_cli refund <order_id> [--reason ...] [--offline] [--force]
    python -m app.cli.game_cli clear-unconfirmed <order_id>
    python -m app.cli.game_cli reset-purchase <order_id>

``retry`` 只处理 ``paid`` 订单，赠送对象仍是订单创建时绑定的 Steam 账号，
不会改变收款或预扣状态。
"""

import argparse
import getpass
import logging
import sys

from sqlalchemy import select, update

from app.domains.payments import lifecycle as payment_lifecycle
from app.core.database import SessionLocal, upgrade_database_schema
from app.core.domain_types import GameOrderStatus, GamePurchaseStatus
from app.framework.contracts import AppError
from app.domains.games.orders import deliver_order
from app.core.models import GameOrder
from app.core.security import utc_now
from app.integrations.steam.http import SteamServiceError

logger = logging.getLogger(__name__)


def _prepare_database() -> None:
    upgrade_database_schema()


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


def _current_operator() -> str:
    try:
        return getpass.getuser() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def _reset_order_purchase_state(
    order_id: int,
    *,
    command_name: str,
    allowed_purchase_statuses: tuple[GamePurchaseStatus, ...],
    ineligible_message_prefix: str,
    reason: str | None = None,
) -> int:
    allowed_values = tuple(item.value for item in allowed_purchase_statuses)
    operator = _current_operator()
    clean_reason = (reason or "Manually reset after operator verification").strip()
    audit_note = f"{clean_reason} (by={operator}, cmd={command_name})"[:500]

    with SessionLocal() as db:
        order = db.get(GameOrder, order_id)
        if order is None:
            print(f"Order {order_id} does not exist.", file=sys.stderr)
            return 1
        previous_purchase = order.purchase_status
        previous_status = order.status
        previous_reference = order.purchase_reference

        # 原子条件 UPDATE：绝不覆盖并发进入 purchasing / purchased / refunding 的订单，杜绝重复扣款。
        # 仅在运维确认未扣款并经本命令显式重置时，才一并清空 purchase_reference（旧值写入审计日志）。
        updated = db.execute(
            update(GameOrder)
            .where(
                GameOrder.id == order_id,
                GameOrder.status == GameOrderStatus.PAID.value,
                GameOrder.purchase_status.in_(allowed_values),
            )
            .values(
                purchase_status=GamePurchaseStatus.FAILED.value,
                purchase_attempts=0,
                purchase_reference=None,
                purchase_error=audit_note,
                updated_at=utc_now(),
            )
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount != 1:
            db.rollback()
            db.refresh(order)
            print(
                f"Order {order_id} {ineligible_message_prefix} "
                f"(status={order.status}, purchase={order.purchase_status}).",
                file=sys.stderr,
            )
            return 1
        payment_lifecycle.record_payment_audit(
            db,
            event_type=f"cli:{command_name}",
            order_type="game",
            order_id=order_id,
            operator=operator,
            voucher=previous_reference,
            detail=(
                f"prev_status={previous_status}; prev_purchase={previous_purchase}; "
                f"prev_reference={previous_reference or '-'}; reason={clean_reason}"
            ),
            commit=False,
        )
        db.commit()
    logger.warning(
        "CLI audit: command=%s order_id=%s operator=%s prev_status=%s prev_purchase=%s reason=%s",
        command_name,
        order_id,
        operator,
        previous_status,
        previous_purchase,
        clean_reason,
    )
    print(f"Order {order_id} is reset to retryable (purchase=failed).")
    return 0


def clear_unconfirmed(
    order_id: int,
    *,
    confirm_not_charged: bool = False,
    reason: str | None = None,
) -> int:
    """人工核对扣款后，把 unconfirmed 订单放回可重试状态。

    必须显式传 ``confirm_not_charged=True``（CLI ``--confirm-not-charged``），
    仅在运维确认「Steam 没有扣款」后使用；若确认已扣款，应等待礼物副本出现后
    直接使用 retry，而不是清除状态。
    """

    if not confirm_not_charged:
        print(
            "Refusing to clear unconfirmed purchase without --confirm-not-charged "
            "after operator verification that Steam did not charge.",
            file=sys.stderr,
        )
        return 1

    return _reset_order_purchase_state(
        order_id,
        command_name="clear-unconfirmed",
        allowed_purchase_statuses=(GamePurchaseStatus.UNCONFIRMED,),
        ineligible_message_prefix="is not an unconfirmed paid order",
        reason=reason or "Operator confirmed Steam did not charge",
    )


def reset_purchase(order_id: int, *, reason: str | None = None) -> int:
    """重置 failed / dry_run 订单的自动购买重试计数。

    严禁重置 ``purchased`` 或 ``purchasing`` 订单以防重复扣款；
    ``unconfirmed`` 订单必须经人工核对后使用 ``clear-unconfirmed --confirm-not-charged``。
    """

    return _reset_order_purchase_state(
        order_id,
        command_name="reset-purchase",
        allowed_purchase_statuses=(
            GamePurchaseStatus.FAILED,
            GamePurchaseStatus.DRY_RUN,
        ),
        ineligible_message_prefix="cannot be reset (only failed/dry_run paid orders are eligible)",
        reason=reason,
    )


def refund(
    order_id: int,
    *,
    reason: str | None = None,
    offline: bool = False,
    force: bool = False,
    voucher: str | None = None,
    refund_amount_cents: int | None = None,
) -> int:
    """对未送出的已支付订单发起支付宝原路退款或线下人工退款记账，并释放余额预扣。"""

    operator = _current_operator()
    with SessionLocal() as db:
        order = db.get(GameOrder, order_id)
        if order is None:
            print(f"Order {order_id} does not exist.", file=sys.stderr)
            return 1
        try:
            outcome = payment_lifecycle.refund_order(
                db,
                "game",
                order,
                reason=reason,
                offline=offline,
                force=force,
                refund_amount_cents=refund_amount_cents,
                operator=f"cli:{operator}",
                voucher=voucher,
            )
        except AppError as exc:
            print(f"Refund failed: {exc.detail}", file=sys.stderr)
            return 1

    print(
        f"Order {order_id} is now {outcome.order_status} "
        f"(cents={outcome.refunded_cents}, ref={outcome.refund_reference}, "
        f"alipay={outcome.alipay_refunded})."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.game_cli",
        description="Inspect paid game orders, retry gift delivery, or refund failed orders.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("list-paid", help="List paid orders waiting for purchase")
    retry_parser = subparsers.add_parser("retry", help="Retry delivery for one order")
    retry_parser.add_argument("order_id", type=int)
    refund_parser = subparsers.add_parser(
        "refund",
        help="Refund an undelivered paid order via Alipay (or mark offline refund) and release reservation",
    )
    refund_parser.add_argument("order_id", type=int)
    refund_parser.add_argument("--reason", default=None, help="Refund reason recorded on order")
    refund_parser.add_argument(
        "--offline",
        action="store_true",
        help="Mark refunded locally after manual refund in Alipay portal (skip Alipay API call)",
    )
    refund_parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass purchase_status guard after operator verified Steam wallet was not charged",
    )
    refund_parser.add_argument(
        "--voucher",
        default=None,
        help="Offline refund voucher/receipt reference (e.g. Alipay portal refund serial)",
    )
    refund_parser.add_argument(
        "--amount-cents",
        type=int,
        default=None,
        help="Optional partial refund amount in cents",
    )
    clear_parser = subparsers.add_parser(
        "clear-unconfirmed",
        help="Reset an unconfirmed purchase after the operator verified Steam did not charge",
    )
    clear_parser.add_argument("order_id", type=int)
    clear_parser.add_argument(
        "--confirm-not-charged",
        action="store_true",
        help="Required acknowledgment that Steam wallet was verified not charged",
    )
    clear_parser.add_argument("--reason", default=None, help="Audit reason for clearing unconfirmed state")
    reset_parser = subparsers.add_parser(
        "reset-purchase",
        help="Reset failed/dry_run purchase retry counter (never resets purchased/purchasing)",
    )
    reset_parser.add_argument("order_id", type=int)
    reset_parser.add_argument("--reason", default=None, help="Audit reason for resetting purchase attempts")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _prepare_database()

    if args.command == "list-paid":
        return list_paid()
    if args.command == "retry":
        return retry(args.order_id)
    if args.command == "refund":
        return refund(
            args.order_id,
            reason=args.reason,
            offline=args.offline,
            force=args.force,
            voucher=args.voucher,
            refund_amount_cents=args.amount_cents,
        )
    if args.command == "clear-unconfirmed":
        return clear_unconfirmed(
            args.order_id,
            confirm_not_charged=bool(args.confirm_not_charged),
            reason=args.reason,
        )
    if args.command == "reset-purchase":
        return reset_purchase(args.order_id, reason=args.reason)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
