from datetime import date, datetime
import openpyxl
from app.database import Base, engine, SessionLocal
from app import models
from app.main import sync_order_payment_tx


def to_date(val, fallback=None):
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str) and val.strip():
        for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
            try:
                return datetime.strptime(val.strip()[:10], fmt).date()
            except ValueError:
                pass
    return fallback or date.today()


def to_float(val, default=0.0):
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def normalize_status(val):
    s = str(val or "").strip()
    if s == "Оплачено":
        return "Оплачено"
    if "Ожида" in s:
        return "Ожидает оплаты"
    return "В работе"


def run_import(filepath="import.xlsx"):
    wb = openpyxl.load_workbook(filepath, data_only=True)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()

    try:
        # Очищаем тестовые данные перед импортом
        db.query(models.Transaction).delete()
        db.query(models.OrderItem).delete()
        db.query(models.Order).delete()
        db.commit()

        # 1. Мастера
        masters_map = {}
        for m in db.query(models.Master).all():
            masters_map[m.name] = m
        for name in ("Александр", "Сергей"):
            if name not in masters_map:
                m = models.Master(name=name, default_percent=40.0)
                db.add(m)
                db.flush()
                masters_map[name] = m

        # 2. Собираем работы и запчасти с листов мастеров: ключ (мастер, госномер)
        items_by_key = {}
        for master_name in ("Александр", "Сергей"):
            if master_name not in wb.sheetnames:
                continue
            ws = wb[master_name]
            for row in ws.iter_rows(min_row=2, values_only=True):
                row_date, car_num, work, part, work_price, buy_price, sell_price = (list(row) + [None] * 7)[:7]
                if not car_num or not str(car_num).strip():
                    continue
                key = (master_name, str(car_num).strip().upper())
                items_by_key.setdefault(key, []).append({
                    "date": to_date(row_date),
                    "work_name": str(work or "").strip(),
                    "part_name": str(part or "").strip(),
                    "work_price": to_float(work_price),
                    "part_buy_price": to_float(buy_price),
                    "part_sell_price": to_float(sell_price),
                })

        # 3. Заказ-наряды с листа «Расчет»
        ws_calc = wb["Расчет"]
        orders_count = 0
        for row in ws_calc.iter_rows(min_row=2, values_only=True):
            cols = (list(row) + [None] * 13)[:13]
            master_name, car_num, m_pct, _, discount, _, _, _, status, account, _, paid_date, comment = cols
            if not master_name or not car_num:
                continue

            master_name = str(master_name).strip()
            car_num = str(car_num).strip().upper()
            if master_name not in masters_map:
                m = models.Master(name=master_name, default_percent=40.0)
                db.add(m)
                db.flush()
                masters_map[master_name] = m

            master = masters_map[master_name]
            pct = to_float(m_pct, master.default_percent)
            if 0 < pct <= 1:
                pct *= 100

            disc = to_float(discount, 0.0)
            if 0 < disc <= 1:
                disc *= 100

            order_items = items_by_key.get((master_name, car_num), [])
            created = order_items[0]["date"] if order_items else to_date(paid_date)
            st = normalize_status(status)

            order = models.Order(
                created_date=created,
                car_number=car_num,
                master_id=master.id,
                master_percent=pct,
                discount_percent=disc,
                status=st,
                payment_account=str(account or "Расчетный счет").strip(),
                paid_date=to_date(paid_date, created) if st == "Оплачено" else None,
                comment=str(comment or "").strip(),
            )
            db.add(order)
            db.flush()

            for it in order_items:
                db.add(models.OrderItem(
                    order_id=order.id,
                    work_name=it["work_name"],
                    part_name=it["part_name"],
                    work_price=it["work_price"],
                    part_buy_price=it["part_buy_price"],
                    part_sell_price=it["part_sell_price"],
                ))

            db.flush()
            db.refresh(order)
            sync_order_payment_tx(db, order)
            orders_count += 1

        # 4. ДДС: перемещения (колонки O-S / 15-19) и ручной ввод (колонки U-AD / 21-30)
        ws_dds = wb["Движение денежных средств"]
        transfers_count = 0
        manual_count = 0

        for r in range(7, ws_dds.max_row + 1):
            # Перемещения
            t_date = ws_dds.cell(r, 15).value
            t_from = ws_dds.cell(r, 16).value
            t_to = ws_dds.cell(r, 17).value
            t_amt = to_float(ws_dds.cell(r, 18).value)
            t_comm = ws_dds.cell(r, 19).value
            if t_from and t_to and t_amt > 0:
                dt = to_date(t_date)
                desc = str(t_comm or f"Перемещение ДС ({t_from} → {t_to})").strip()
                db.add(models.Transaction(tx_date=dt, account=str(t_from).strip(), tx_type="Расход", amount=round(t_amt, 2), category="Перемещение ДС", description=desc))
                db.add(models.Transaction(tx_date=dt, account=str(t_to).strip(), tx_type="Приход", amount=round(t_amt, 2), category="Перемещение ДС", description=desc))
                transfers_count += 1

            # Ручной ввод
            m_date = ws_dds.cell(r, 21).value
            m_acc = ws_dds.cell(r, 22).value
            m_type = ws_dds.cell(r, 23).value
            m_amt = to_float(ws_dds.cell(r, 24).value)
            m_cat = ws_dds.cell(r, 25).value
            m_car = ws_dds.cell(r, 27).value
            m_desc = ws_dds.cell(r, 28).value
            if m_acc and m_type and m_amt > 0:
                db.add(models.Transaction(
                    tx_date=to_date(m_date),
                    account=str(m_acc).strip(),
                    tx_type=str(m_type).strip(),
                    amount=round(m_amt, 2),
                    category=str(m_cat or "Прочее").strip(),
                    description=str(m_desc or "").strip(),
                    car_number=str(m_car or "").strip(),
                ))
                manual_count += 1

        db.commit()
        print(f"Импорт завершён! Заказов: {orders_count}, ручных ДДС: {manual_count}, перемещений: {transfers_count}")
    finally:
        db.close()


if __name__ == "__main__":
    run_import()