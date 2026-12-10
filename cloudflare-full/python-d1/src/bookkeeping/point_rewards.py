"""Date calculations and due processing for automatically earned points."""
from __future__ import annotations

import calendar
import hashlib
from datetime import date, timedelta, timezone, datetime
from typing import Any


def reward_due_date(
    purchase_date: str,
    timing: str,
    *,
    days_after: int = 0,
    monthly_day: int = 0,
) -> str:
    """Return the first eligible local calendar date for a reward."""
    try:
        purchased = date.fromisoformat(str(purchase_date))
    except (TypeError, ValueError) as exc:
        raise ValueError("积分返还对应的消费日期无效。") from exc
    if timing == "immediate":
        # “消费时” is now a next-local-day midnight rule. The caller supplies
        # the purchase date in the account's configured region.
        return (purchased + timedelta(days=1)).isoformat()
    if timing == "after_days":
        if isinstance(days_after, bool) or not 1 <= int(days_after) <= 365:
            raise ValueError("延迟返还天数必须在1至365天之间。")
        return (purchased + timedelta(days=int(days_after))).isoformat()
    if timing != "monthly_day" or isinstance(monthly_day, bool) or not 1 <= int(monthly_day) <= 31:
        raise ValueError("每月返还日期必须在1日至31日之间。")

    year, month = purchased.year, purchased.month
    for _ in range(2):
        last_day = calendar.monthrange(year, month)[1]
        candidate = date(year, month, min(int(monthly_day), last_day))
        # A fixed monthly settlement day is the next date strictly after the
        # purchase date, so same-day purchases wait for the following cycle.
        if candidate > purchased:
            return candidate.isoformat()
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    raise ValueError("无法计算积分返还日期。")


def process_due_point_rewards(database: Any, today: str, *, limit: int = 500) -> list[dict[str, Any]]:
    """Post queued rewards once their due date arrives; the source purchase remains linked."""
    try:
        today_date = date.fromisoformat(str(today)).isoformat()
    except (TypeError, ValueError) as exc:
        raise ValueError("积分返还检查日期无效。") from exc
    if not 1 <= int(limit) <= 5000:
        raise ValueError("积分返还处理条数必须在1至5000之间。")

    rows = database.connection.execute(
        """WITH schedules AS (
                SELECT purchase_transaction_id,rule_id,payment_account_id,points_account_id,amount_minor,due_date,
                       calculation_mode,rate_bps,step_jpy,points_per_step,timing,timing_value,
                       created_at,updated_at,'main' AS schedule_kind,purchase_transaction_id AS schedule_id
                FROM point_reward_schedules
                UNION ALL
                SELECT purchase_transaction_id,rule_id,payment_account_id,points_account_id,amount_minor,due_date,
                       calculation_mode,rate_bps,step_jpy,points_per_step,timing,timing_value,
                       created_at,updated_at,'extra' AS schedule_kind,id AS schedule_id
                FROM point_reward_schedule_extras
                UNION ALL
                SELECT NULL AS purchase_transaction_id,'calendar:' || id AS rule_id,
                       NULL AS payment_account_id,points_account_id,amount_minor,due_date,
                       'manual' AS calculation_mode,0 AS rate_bps,0 AS step_jpy,0 AS points_per_step,
                       'midnight' AS timing,0 AS timing_value,created_at,updated_at,
                       'manual' AS schedule_kind,id AS schedule_id
                FROM point_calendar_manual_schedules
           )
           SELECT s.*,purchase.description AS purchase_description,
                  payment.name AS payment_account_name,points.name AS points_account_name,
                  points.opening_date AS points_opening_date
           FROM schedules s
           LEFT JOIN transactions purchase ON purchase.id=s.purchase_transaction_id
           LEFT JOIN accounts payment ON payment.id=s.payment_account_id
           JOIN accounts points ON points.id=s.points_account_id
           WHERE s.due_date<=?
           ORDER BY s.due_date,COALESCE(s.purchase_transaction_id,s.schedule_id) LIMIT ?""",
        (today_date, int(limit)),
    ).fetchall()
    if not rows:
        return []

    category = database.connection.execute(
        "SELECT id FROM categories WHERE name='积分返还' AND kind='income' AND is_active=1"
    ).fetchone()
    if category is None:
        raise ValueError("找不到“积分返还”收入类别，待返积分尚未入账。")

    events: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    with database.connection:
        for row in rows:
            schedule_kind = str(row["schedule_kind"])
            purchase_id = int(row["purchase_transaction_id"]) if row["purchase_transaction_id"] is not None else None
            schedule_id = int(row["schedule_id"])
            rule_id = str(row["rule_id"] or (f"legacy:{purchase_id}" if purchase_id is not None else f"calendar:{schedule_id}"))
            if str(row["due_date"]) < str(row["points_opening_date"]):
                events.append({
                    "status": "before_account_opening",
                    "transaction_id": None,
                    "purchase_transaction_id": purchase_id,
                    "schedule_id": schedule_id,
                    "due_date": str(row["due_date"]),
                    "amount_minor": int(row["amount_minor"]),
                    "points_account_name": str(row["points_account_name"]),
                    "rule_id": rule_id,
                })
                continue
            if schedule_kind == "manual":
                prefix = f"manual_point_reward:{schedule_id}"
                existing = database.connection.execute(
                    "SELECT id FROM transactions WHERE source=? ORDER BY id LIMIT 1", (prefix,),
                ).fetchone()
            else:
                rule_key = hashlib.sha256(rule_id.encode("utf-8")).hexdigest()[:32]
                prefix = f"auto_point_reward:{purchase_id}:rule:{rule_key}"
                existing = database.connection.execute(
                    "SELECT id FROM transactions WHERE source=? OR substr(source,1,?)=? ORDER BY id LIMIT 1",
                    (prefix, len(prefix) + 1, prefix + ":"),
                ).fetchone()
            if existing is None:
                reward_source = prefix if schedule_kind == "manual" else (
                    f"{prefix}:{int(row['payment_account_id'])}:{int(row['points_account_id'])}:"
                    f"{row['calculation_mode']}:{int(row['rate_bps'])}:{int(row['step_jpy'])}:"
                    f"{int(row['points_per_step'])}:{row['timing']}:{int(row['timing_value'])}"
                )
                cursor = database.connection.execute(
                    """INSERT INTO transactions
                       (occurred_on,kind,amount_minor,currency,account_id,category_id,description,
                        balance_effect,jpy_equiv_minor,needs_review,source,created_at)
                       VALUES (?,'income',?,'JPY',?,?,?,'posted',?,0,?,?)""",
                    (
                        str(row["due_date"]), int(row["amount_minor"]), int(row["points_account_id"]),
                        int(category["id"]),
                        (f"积分日历手动设置 · {row['points_account_name']}" if schedule_kind == "manual"
                         else f"积分返还 · {row['payment_account_name']} · {row['purchase_description']}")[:300],
                        int(row["amount_minor"]), reward_source, now,
                    ),
                )
                reward_id = int(cursor.lastrowid)
                events.append({
                    "status": "posted", "transaction_id": reward_id,
                    "purchase_transaction_id": purchase_id, "schedule_id": schedule_id,
                    "due_date": str(row["due_date"]),
                    "amount_minor": int(row["amount_minor"]),
                    "points_account_name": str(row["points_account_name"]),
                    "rule_id": rule_id,
                })
            else:
                reward_id = int(existing["id"])
                events.append({
                    "status": "already_posted", "transaction_id": reward_id,
                    "purchase_transaction_id": purchase_id, "schedule_id": schedule_id,
                    "due_date": str(row["due_date"]),
                    "amount_minor": int(row["amount_minor"]),
                    "points_account_name": str(row["points_account_name"]),
                    "rule_id": rule_id,
                })
            if schedule_kind == "main":
                database.connection.execute(
                    "DELETE FROM point_reward_schedules WHERE purchase_transaction_id=?",
                    (purchase_id,),
                )
            elif schedule_kind == "extra":
                database.connection.execute(
                    "DELETE FROM point_reward_schedule_extras WHERE id=?",
                    (int(row["schedule_id"]),),
                )
            else:
                database.connection.execute(
                    "DELETE FROM point_calendar_manual_schedules WHERE id=?",
                    (schedule_id,),
                )
    return events
