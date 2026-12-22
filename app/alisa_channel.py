"""Канал «от Алисы»: очередь операций с Яндекс Диска для CRM ГазельСервисСпб.

Алиса пишет операции в файл /GazelCRM/alisa_queue.json в формате {"ops": [...]}.
Кнопка «Забрать от Алисы» на странице «Синхронизация» применяет их к базе
и (при полном успехе) стирает очередь. Каждое действие попадает в журнал
изменений (change_log) с автором «Алиса». При частичных ошибках транзакция
откатывается целиком, чтобы не применять очередь наполовину.

Форматы операций:
  {"type": "add_client", "name": "Иванов И.И.", "phone": "...", "client_type": "Физлицо"}
  {"type": "create_order", "car_number": "А123БВ178", "client": "Иванов",
   "car_model": "ГАЗель Next", "complaint": "...", "master": "Кутузов",
   "status": "Записан", "items": [
     {"kind": "work", "name": "Замена масла", "qty": 1, "price": 1500},
     {"kind": "part", "name": "Фильтр", "qty": 2, "buy": 600, "sell": 1000,
      "source": "manual", "spend_account": "Наличные"}]}
  {"type": "add_transaction", "tx_date": "2026-12-21", "account": "Наличные",
   "tx_type": "Расход", "amount": 3000, "category": "Запчасти", "description": "...",
   "order_ref": "z1" | "order_id": 42}          # привязка к ЗН (order_ref — ссылка на ref из create_order)
  {"type": "update_transaction", "tx_id": 147, "order_ref": "z1",
   "description": "...", "account": "...", "tx_type": "...", "tx_date": "YYYY-MM-DD"}

create_order — новые поля (все необязательные):
  created_date "YYYY-MM-DD"  — дата ЗН (по умолчанию сегодня)
  discount_percent           — скидка клиента в % (снижает итог ЗН)
  comment                    — комментарий к ЗН
  client_phone / client_inn  — клиент ищется сначала по имени, затем по телефону; создаётся с телефоном/ИНН
  pay_amount, pay_account, pay_date — оплата по ЗН: меньше итога → аванс (OrderPayment + транзакция
  «Аванс по ЗН №…»), от итога и выше → статус «Оплачено» + приход «Оплата ремонта» (order_id).
  pay_amount: 0 — явно не создавать приход (деньги уже учтены отдельно);
  pay_amount не указан при статусе «Оплачено» — приход создаётся на итог ЗН (как в интерфейсе).
  ref "z1"                   — имя ссылки: этот ЗН можно упоминать в последующих ops через order_ref.
"""

import json
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

from app import finance_link
from app import models

QUEUE_PATH = "/GazelCRM/alisa_queue.json"
API_BASE = "https://cloud-api.yandex.net/v1/disk/resources"
TIMEOUT = 25


def _token() -> str:
    """OAuth-токен из sync_config.json (тот же файл, что и у синхронизации базы)."""
    p = Path("sync_config.json")
    if not p.exists():
        return ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return (data.get("token") or "").strip()
    except Exception:
        return ""


def device_author() -> str:
    """Автор правок по умолчанию: имя устройства, иначе «Локально»."""
    try:
        p = Path("integrations_config.json")
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            name = (data.get("device_name") or "").strip()
            if name:
                return name
    except Exception:
        pass
    return "Локально"


def _download_href(token: str, path: str):
    url = API_BASE + "/download?" + urllib.parse.urlencode({"path": path})
    req = urllib.request.Request(url, headers={"Authorization": "OAuth " + token})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8")).get("href")


def _upload_href(token: str, path: str):
    url = API_BASE + "/upload?" + urllib.parse.urlencode({"path": path, "overwrite": "true"})
    req = urllib.request.Request(url, headers={"Authorization": "OAuth " + token})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8")).get("href")


def fetch_queue():
    """Читает очередь с Диска. Без токена или при ошибке — пустой список."""
    token = _token()
    if not token:
        return []
    try:
        href = _download_href(token, QUEUE_PATH)
        if not href:
            return []
        req = urllib.request.Request(href)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8"))
        return list((data or {}).get("ops") or [])
    except Exception:
        return []


def clear_queue() -> bool:
    """Очищает очередь на Диске после успешного применения."""
    token = _token()
    if not token:
        return False
    try:
        href = _upload_href(token, QUEUE_PATH)
        if not href:
            return False
        body = json.dumps({"ops": []}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(href, data=body, method="PUT")
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            r.read()
        return True
    except Exception:
        return False


def log_change(db, author, entity, entity_id, action, details):
    """Запись в журнал изменений. Ошибка журнала не роняет саму операцию."""
    try:
        db.add(models.ChangeLog(
            author=author, entity=entity, entity_id=entity_id,
            action=action, details=details,
        ))
        db.flush()
    except Exception as e:
        print("[КАНАЛ] log_change:", e)


def _parse_iso_date(value):
    """'2026-12-21' -> date; иначе None."""
    d = (value or "").strip()
    if not d:
        return None
    try:
        return date.fromisoformat(d)
    except Exception:
        return None


def _sync_order_payment_tx(db, order):
    """Приход «Оплата ремонта» по ЗН — та же логика, что sync_order_payment_tx в main.py:
    сумма = итог ЗН (со скидкой) минус авансы; description начинается с «Оплата ремонта»,
    поэтому при следующем сохранении ЗН в интерфейсе дубль не появится."""
    existing = (
        db.query(models.Transaction)
        .filter(
            models.Transaction.order_id == order.id,
            models.Transaction.description.like("Оплата ремонта%"),
        )
        .first()
    )
    if order.status == "Оплачено":
        if not order.paid_date:
            order.paid_date = date.today()
        client_label = f" — {order.client.name}" if order.client else ""
        desc = f"Оплата ремонта авто {order.car_number}{client_label} ({order.master.name})"
        rest = round(order.client_total - (order.advance_total or 0.0), 2)
        if existing:
            if rest > 0:
                existing.amount = rest
                existing.account = order.payment_account
                existing.tx_date = order.paid_date
                existing.description = desc
            else:
                db.delete(existing)
        elif rest > 0:
            db.add(models.Transaction(
                tx_date=order.paid_date,
                account=order.payment_account,
                tx_type="Приход",
                amount=rest,
                category="Оплата ремонта",
                description=desc,
                car_number=order.car_number,
                order_id=order.id,
            ))
    else:
        if existing:
            db.delete(existing)


def _find_or_make_client(db, op, author):
    name = (op.get("client") or op.get("name") or "").strip()
    phone = (op.get("client_phone") or op.get("phone") or "").strip()
    c = None
    if name:
        c = db.query(models.Client).filter(models.Client.name == name).first()
    if not c and phone:
        c = db.query(models.Client).filter(models.Client.phone == phone).first()
    if not c and (name or phone):
        c = models.Client(
            client_type=op.get("client_type") or "Физлицо",
            name=name or phone,
            phone=phone,
            inn=(op.get("client_inn") or "").strip(),
        )
        db.add(c)
        db.flush()
        c.edited_by = author
        log_change(db, author, "client", c.id, "create", "Создан клиент «%s»" % (name or phone))
    return c


def apply_ops(db, ops, author="Алиса"):
    """Применяет список операций к базе. Отчёт: сколько применилось и ошибки."""
    applied = 0
    errors = []
    refs = {}  # ref -> id созданных объектов (для order_ref в последующих операциях)
    for i, op in enumerate(ops or []):
        try:
            t = (op.get("type") or "").strip()
            if not t:
                raise ValueError("пустой тип операции")

            if t == "add_client":
                name = (op.get("name") or op.get("client") or "").strip()
                if not name:
                    raise ValueError("add_client: пустое имя")
                existing = db.query(models.Client).filter(models.Client.name == name).first()
                if existing:
                    log_change(db, author, "client", existing.id, "note", "Клиент уже существовал: «%s»" % name)
                    applied += 1
                    continue
                _find_or_make_client(db, {"client": name, "phone": op.get("phone", ""),
                                          "client_type": op.get("client_type", "Физлицо")}, author)
                applied += 1

            elif t == "create_order":
                car_number = (op.get("car_number") or "").strip().upper() or "БЕЗ НОМЕРА"
                c = _find_or_make_client(db, op, author)
                car = None
                if c:
                    car = db.query(models.ClientCar).filter(
                        models.ClientCar.client_id == c.id,
                        models.ClientCar.car_number == car_number,
                    ).first()
                if not car and car_number != "БЕЗ НОМЕРА":
                    # машина с таким номером уже есть в базе — берём её вместе с владельцем
                    other = db.query(models.ClientCar).filter(
                        models.ClientCar.car_number == car_number,
                    ).first()
                    if other and (c is None or other.client_id == c.id):
                        car = other
                        if c is None:
                            c = car.client
                if c and not car:
                        car = models.ClientCar(
                            client_id=c.id,
                            car_number=car_number,
                            car_model=(op.get("car_model") or "").strip(),
                            vin=(op.get("vin") or "").strip().upper(),
                        )
                        db.add(car)
                        db.flush()
                master = None
                master_name = (op.get("master") or "").strip()
                if master_name:
                    master = db.query(models.Master).filter(models.Master.name == master_name).first()
                    if not master:
                        raise ValueError("create_order: мастер «%s» не найден" % master_name)
                if not master:
                    master = db.query(models.Master).first()
                if not master:
                    raise ValueError("create_order: в базе нет ни одного мастера")

                items = op.get("items") or []
                order_kwargs = dict(
                    client_id=c.id if c else None,
                    car_id=car.id if car else None,
                    car_number=car_number,
                    car_model=(op.get("car_model") or "").strip(),
                    vin=(op.get("vin") or "").strip().upper(),
                    mileage=(op.get("mileage") or "").strip(),
                    complaint=(op.get("complaint") or "").strip(),
                    master_id=master.id,
                    master_percent=float(op.get("master_percent") or (master.default_percent if master else 40.0) or 40.0),
                    status=(op.get("status") or "Записан").strip() or "Записан",
                    payment_account=(op.get("payment_account") or "Расчетный счет").strip() or "Расчетный счет",
                    comment=(op.get("comment") or "").strip(),
                )
                if op.get("discount_percent") not in (None, ""):
                    order_kwargs["discount_percent"] = float(op["discount_percent"]) or 0.0
                created_d = _parse_iso_date(op.get("created_date"))
                if created_d:
                    order_kwargs["created_date"] = created_d
                paid_d = _parse_iso_date(op.get("paid_date"))
                if paid_d:
                    order_kwargs["paid_date"] = paid_d
                order = models.Order(**order_kwargs)
                db.add(order)
                db.flush()
                order.edited_by = author
                for it in items:
                    kind = (it.get("kind") or "work").strip()
                    name = (it.get("name") or "").strip()
                    qty = float(it.get("qty") or 1.0) or 1.0
                    if kind == "work":
                        db.add(models.OrderItem(
                            order_id=order.id,
                            work_name=name or "Работы по ремонту",
                            work_qty=qty,
                            work_price=float(it.get("price") or 0.0) or 0.0,
                        ))
                    else:
                        if not name:
                            continue
                        src = (it.get("source") or "manual").strip()
                        buy = float(it.get("buy") or 0.0) or 0.0
                        sell = float(it.get("sell") or 0.0) or 0.0
                        if src == "client":
                            buy = 0.0
                            sell = 0.0
                        db.add(models.OrderItem(
                            order_id=order.id,
                            part_name=name,
                            part_qty=qty,
                            part_buy_price=buy,
                            part_sell_price=sell,
                            is_client_part=(src == "client"),
                            part_source=src,
                            spend_account=(it.get("spend_account") or "").strip(),
                        ))
                db.flush()
                db.refresh(order)

                # Оплата по ЗН: аванс (меньше итога) или полная оплата (от итога и выше)
                pay_amount_raw = op.get("pay_amount")
                if pay_amount_raw not in (None, ""):
                    pay_amount = float(pay_amount_raw) or 0.0
                else:
                    pay_amount = None
                if pay_amount is not None:
                    pay_date = _parse_iso_date(op.get("pay_date")) or date.today()
                    total = round(order.client_total or 0.0, 2)
                    pay_account = (op.get("pay_account") or "").strip() or order.payment_account
                    if pay_amount <= 0:
                        pass  # явно 0 — приход не создаём (деньги учтены отдельно)
                    elif pay_amount + 0.01 < total:
                        pay = models.OrderPayment(
                            order_id=order.id,
                            pay_date=pay_date,
                            amount=round(pay_amount, 2),
                            account=pay_account,
                            comment=(op.get("pay_comment") or "").strip(),
                        )
                        db.add(pay)
                        db.flush()
                        client_label = f" — {order.client.name}" if order.client else ""
                        tx_obj = models.Transaction(
                            tx_date=pay_date,
                            account=pay_account,
                            tx_type="Приход",
                            amount=round(pay_amount, 2),
                            category="Оплата ремонта",
                            description=f"Аванс по ЗН №{order.id}{client_label}",
                            car_number=order.car_number,
                            order_id=order.id,
                        )
                        db.add(tx_obj)
                        db.flush()
                        pay.transaction_id = tx_obj.id
                        if not (op.get("status") or "").strip():
                            order.status = "Ожидает оплаты"
                        log_change(db, author, "payment", pay.id, "create",
                                   "Аванс %.2f по ЗН №%d" % (pay_amount, order.id))
                    else:
                        if not (op.get("status") or "").strip():
                            order.status = "Оплачено"
                        order.paid_date = pay_date
                        _sync_order_payment_tx(db, order)
                elif order.status == "Оплачено":
                    # статус «Оплачено» без явной суммы — приход на итог (как в интерфейсе)
                    _sync_order_payment_tx(db, order)

                ref_key = (op.get("ref") or "").strip()
                if ref_key:
                    refs[ref_key] = order.id

                db.flush()
                try:
                    finance_link.sync_order_spend(db, order)
                except Exception as e:
                    print("[КАНАЛ] закупки для ЗН-%s: %s" % (order.id, e))
                log_change(db, author, "order", order.id, "create",
                           "Создан ЗН №%s (%s): %s, позиций — %d" % (
                               order.id, car_number,
                               (op.get("complaint") or "").strip()[:60] or "без описания",
                               len(order.items)))
                applied += 1

            elif t == "add_transaction":
                amount = float(op.get("amount") or 0.0) or 0.0
                if amount <= 0:
                    raise ValueError("add_transaction: сумма должна быть больше нуля")
                d = (op.get("tx_date") or "").strip()
                tx_date = date.fromisoformat(d) if d else date.today()
                tx_order_id = None
                ref = (op.get("order_ref") or "").strip()
                if ref:
                    if ref not in refs:
                        raise ValueError("add_transaction: ref «%s» не найден" % ref)
                    tx_order_id = refs[ref]
                elif op.get("order_id"):
                    tx_order_id = int(op.get("order_id"))
                tx_obj = models.Transaction(
                    tx_date=tx_date,
                    account=(op.get("account") or "").strip() or "Наличные",
                    tx_type=(op.get("tx_type") or "Расход").strip() or "Расход",
                    amount=round(amount, 2),
                    category=(op.get("category") or "").strip() or "Прочее",
                    car_number=(op.get("car_number") or "").strip().upper(),
                    description=(op.get("description") or "").strip(),
                    order_id=tx_order_id,
                )
                db.add(tx_obj)
                db.flush()
                tx_obj.edited_by = author
                log_change(db, author, "transaction", tx_obj.id, "create",
                           "Транзакция %s: %s — %.2f (%s)" % (
                               tx_obj.tx_type, tx_obj.account, tx_obj.amount,
                               tx_obj.description or "без описания"))
                applied += 1

            elif t == "update_transaction":
                """Правка существующей транзакции: привязка к ЗН, описание, сумма и т.д.
                Обновляются только переданные поля."""
                tx_id = op.get("tx_id")
                if not tx_id:
                    raise ValueError("update_transaction: не указан tx_id")
                tx_obj = db.get(models.Transaction, int(tx_id))
                if not tx_obj:
                    raise ValueError("update_transaction: транзакция #%s не найдена" % tx_id)
                tx_order_id = None
                ref = (op.get("order_ref") or "").strip()
                if ref:
                    if ref not in refs:
                        raise ValueError("update_transaction: ref «%s» не найден" % ref)
                    tx_order_id = refs[ref]
                elif op.get("order_id"):
                    tx_order_id = int(op.get("order_id"))
                if tx_order_id:
                    tx_obj.order_id = tx_order_id
                if (op.get("tx_type") or "").strip():
                    tx_obj.tx_type = op["tx_type"].strip()
                if (op.get("account") or "").strip():
                    tx_obj.account = op["account"].strip()
                if op.get("amount") not in (None, ""):
                    tx_obj.amount = round(float(op["amount"]), 2)
                if (op.get("category") or "").strip():
                    tx_obj.category = op["category"].strip()
                if (op.get("description") or "").strip():
                    tx_obj.description = op["description"].strip()
                if (op.get("car_number") or "").strip():
                    tx_obj.car_number = op["car_number"].strip().upper()
                if op.get("tx_date"):
                    d = _parse_iso_date(op["tx_date"])
                    if d:
                        tx_obj.tx_date = d
                db.flush()
                tx_obj.edited_by = author
                # если привязали приход «Оплата ремонта» к оплаченному ЗН — сверить сумму/дату
                if tx_obj.order_id and tx_obj.tx_type == "Приход" and (tx_obj.description or "").startswith("Оплата ремонта"):
                    order_obj = db.get(models.Order, tx_obj.order_id)
                    if order_obj and order_obj.status == "Оплачено":
                        if not order_obj.paid_date:
                            order_obj.paid_date = tx_obj.tx_date or date.today()
                        _sync_order_payment_tx(db, order_obj)
                log_change(db, author, "transaction", tx_obj.id, "edit",
                           "Обновлена транзакция #%d: %s" % (tx_obj.id, (tx_obj.description or "")[:60]))
                applied += 1

            elif t == "add_task":
                title = (op.get("title") or "").strip()
                if not title:
                    raise ValueError("add_task: пустое название задачи")
                zone = (op.get("zone") or "Маркетинг").strip()
                if zone not in models.PLANNER_ZONES:
                    zone = "Маркетинг"
                priority = (op.get("priority") or "обычный").strip()
                if priority not in models.PLANNER_PRIORITIES:
                    priority = "обычный"
                status = (op.get("status") or "план").strip()
                if status not in models.PLANNER_STATUSES:
                    status = "план"
                deadline = None
                d = (op.get("deadline") or "").strip()
                if d:
                    deadline = date.fromisoformat(d)
                goal_id = op.get("goal_id")
                try:
                    goal_id = int(goal_id) if goal_id else None
                except Exception:
                    goal_id = None
                if goal_id and not db.get(models.PlannerGoal, goal_id):
                    raise ValueError("add_task: цель #%s не найдена" % goal_id)
                task_obj = models.PlannerTask(
                    title=title,
                    zone=zone,
                    priority=priority,
                    description=(op.get("description") or "").strip(),
                    status=status,
                    deadline=deadline,
                    goal_id=goal_id,
                    created_by=author,
                )
                db.add(task_obj)
                db.flush()
                log_change(db, author, "task", task_obj.id, "create",
                           "Задача планера: «%s» (%s, %s)" % (title, zone, priority))
                applied += 1

            else:
                raise ValueError("неизвестный тип операции: %s" % t)
        except Exception as e:
            errors.append("операция #%d (%s): %s" % (i + 1, op.get("type", "?"), e))
    return {"applied": applied, "errors": errors}


def apply_queue(db):
    """Полный цикл: скачать очередь, применить, при успехе — очистить на Диске."""
    ops = fetch_queue()
    if not ops:
        return {"applied": 0,
                "errors": ["Очередь пуста или недоступна (нет токена или файла)"],
                "cleared": False}
    report = apply_ops(db, ops)
    if report["errors"]:
        report["cleared"] = False
        return report
    report["cleared"] = clear_queue()
    return report
