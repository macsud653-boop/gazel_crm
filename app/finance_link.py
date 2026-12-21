"""Автоматическое списание закупок «не со склада» в ДДС.

При сохранении заказ-наряда позиции с part_source='manual' и непустым
spend_account превращаются в расход-транзакции в ДДС. Правки ЗН пересчитывают
эти расходы без дублей; ручные транзакции и прочие ЗН не затрагиваются.
"""

from datetime import date

from sqlalchemy import text

from app import models

MARK = "[авто закупка]"


def ensure_columns(db):
    """Мягкая миграция order_items: добавляет part_source и spend_account, если их нет."""
    try:
        conn = db.connection()
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(order_items)"))}
        changed = False
        if cols and "part_source" not in cols:
            conn.execute(text("ALTER TABLE order_items ADD COLUMN part_source VARCHAR(10) DEFAULT 'warehouse'"))
            changed = True
        if cols and "spend_account" not in cols:
            conn.execute(text("ALTER TABLE order_items ADD COLUMN spend_account VARCHAR(60) DEFAULT ''"))
            changed = True
        if changed:
            db.commit()
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        print("[ЗАКУПКИ] ensure_columns:", e)


def collect_order_spend(db, order_id):
    """Сумма закупок не со склада по счетам: {счёт: сумма}.

    Учитываются только позиции part_source='manual' с непустым счётом
    и положительными ценой и количеством.
    """
    rows = db.execute(
        text(
            "SELECT spend_account, SUM(part_buy_price * part_qty) AS total "
            "FROM order_items "
            "WHERE order_id = :oid AND part_source = 'manual' "
            "AND spend_account <> '' AND part_buy_price > 0 AND part_qty > 0 "
            "GROUP BY spend_account"
        ),
        {"oid": order_id},
    ).fetchall()
    return {r[0]: round(float(r[1] or 0.0), 2) for r in rows}


def sync_order_spend(db, order):
    """Пересоздаёт авто-расходы ЗН. Возвращает {счёт: сумма}. Ручные транзакции не трогает."""
    ensure_columns(db)
    spends = collect_order_spend(db, order.id)
    db.query(models.Transaction).filter(
        models.Transaction.order_id == order.id,
        models.Transaction.description.like(MARK + "%"),
    ).delete(synchronize_session=False)
    for account, amount in spends.items():
        if amount <= 0:
            continue
        db.add(models.Transaction(
            tx_date=date.today(),
            account=account,
            tx_type="Расход",
            amount=amount,
            category="Запчасти",
            description=f"{MARK} ЗН-{order.id}: закупка не со склада",
            car_number=order.car_number,
            order_id=order.id,
        ))
    return spends
