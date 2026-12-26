import csv
import io
import json
import re
import sys as _sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from datetime import date, datetime, timedelta
from typing import List, Optional
from urllib.parse import urlencode
from fastapi import FastAPI, Request, Depends, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text, func
from sqlalchemy.orm import Session, joinedload, selectinload

from app.updater import check_for_updates, download_and_run_installer, APP_VERSION, get_last_check
from app.database import Base, engine, SessionLocal, get_db
from app import models, auth, sync_ydisk
from app import alisa_channel
from app import finance_link

Base.metadata.create_all(bind=engine)


def _merge_users_from_remote():
    """Экспресс-фикс 21.12.2026: подтянуть пользователей из облачной копии gazel.db.

    База ведётся с нескольких устройств, а облачная копия достаётся «кто
    последний выгрузил». Если пользователь был создан на другом устройстве,
    при запуске CRM он добавляется локально по логину (с его паролем). Роль
    admin только повышается и не понижается. Бизнес-данные не трогаются:
    сливаются только пользователи. Любая ошибка (нет токена, нет сети) —
    тихий пропуск, CRM стартует как обычно.
    """
    try:
        import sqlite3 as _sqlite3
        from app import db_sync as _db_sync
        token, root_dir = _db_sync._load_token()
        if not token:
            return
        raw = _db_sync._download_bytes(token, f"{root_dir}/gazel.db")
        if not raw or len(raw) < 100 or not raw.startswith(b"SQLite format 3"):
            return
        tmp = _db_sync.APP_ROOT / "gazel_users_merge.tmp"
        tmp.write_bytes(raw)
        rcon = _sqlite3.connect(str(tmp))
        try:
            remote_rows = rcon.execute(
                "SELECT username, password_hash, role FROM users"
            ).fetchall()
        finally:
            rcon.close()
        try:
            tmp.unlink()
        except Exception:
            pass
        remote_users = {}
        remote_admins = set()
        for username, phash, role in remote_rows:
            if not username:
                continue
            remote_users[username] = (phash, role)
            if role == "admin":
                remote_admins.add(username)
        with engine.connect() as conn:
            local = {row[0]: row[1]
                     for row in conn.execute(text("SELECT username, role FROM users")).fetchall()}
        added = [u for u in remote_users if u not in local]
        if added:
            with engine.begin() as conn:
                for u in added:
                    phash, role = remote_users[u]
                    conn.execute(
                        text("INSERT INTO users (username, password_hash, role) VALUES (:u, :h, :r)"),
                        {"u": u, "h": phash, "r": role},
                    )
            print("[ПОЛЬЗОВАТЕЛИ] Подтянуты с другого устройства: " + ", ".join(added))
        to_admin = [u for u in remote_admins if u in local and local.get(u) != "admin"]
        if to_admin:
            with engine.begin() as conn:
                for u in to_admin:
                    conn.execute(text("UPDATE users SET role = 'admin' WHERE username = :u"), {"u": u})
            print("[ПОЛЬЗОВАТЕЛИ] Права администратора подтверждены: " + ", ".join(to_admin))
    except Exception as _merge_err:
        print("[ПОЛЬЗОВАТЕЛИ] Слияние пользователей пропущено: " + str(_merge_err))


_merge_users_from_remote()



def migrate_db():
    """Безопасно обновляет структуру gazel.db без потери существующих данных."""
    with engine.begin() as conn:
        # 0. Колонка email в clients
        c_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(clients)"))}
        if c_cols and "email" not in c_cols:
            conn.execute(text("ALTER TABLE clients ADD COLUMN email VARCHAR DEFAULT ''"))

        # 1. Новые колонки в masters
        m_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(masters)"))}
        for col_name, col_def in [
            ("phone", "VARCHAR DEFAULT ''"),
            ("hire_date", "DATE"),
            ("bank_details", "VARCHAR DEFAULT ''"),
            ("notes", "VARCHAR DEFAULT ''"),
            ("is_active", "BOOLEAN DEFAULT 1"),
        ]:
            if col_name not in m_cols:
                conn.execute(text(f"ALTER TABLE masters ADD COLUMN {col_name} {col_def}"))

        # 2. Новые колонки в orders
        o_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(orders)"))}
        for col_name, col_def in [
            ("client_id", "INTEGER"),
            ("car_id", "INTEGER"),
            ("car_model", "VARCHAR DEFAULT ''"),
            ("vin", "VARCHAR DEFAULT ''"),
            ("mileage", "VARCHAR DEFAULT ''"),
            ("complaint", "VARCHAR DEFAULT ''"),
            ("stock_deducted", "BOOLEAN DEFAULT 0"),
        ]:
            if col_name not in o_cols:
                conn.execute(text(f"ALTER TABLE orders ADD COLUMN {col_name} {col_def}"))

        # 3. Новые колонки в order_items
        oi_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(order_items)"))}
        for col_name, col_def in [
            ("part_id", "INTEGER"),
            ("part_qty", "FLOAT DEFAULT 1.0"),
            ("work_qty", "FLOAT DEFAULT 1.0"),
            ("is_client_part", "BOOLEAN DEFAULT 0"),
            ("part_source", "VARCHAR(10) DEFAULT 'warehouse'"),
            ("spend_account", "VARCHAR(60) DEFAULT ''"),
        ]:
            if col_name not in oi_cols:
                conn.execute(text(f"ALTER TABLE order_items ADD COLUMN {col_name} {col_def}"))

        # 3b. Маркеры авторства (edited_by): «Алиса» или имя устройства
        for _t in ["orders", "clients", "parts", "transactions"]:
            t_cols = {row[1] for row in conn.execute(text(f"PRAGMA table_info({_t})"))}
            if t_cols and "edited_by" not in t_cols:
                conn.execute(text(f"ALTER TABLE {_t} ADD COLUMN edited_by VARCHAR(60) DEFAULT ''"))

        # 4. Новые колонки в parts (на случай если таблица была создана ранее)
        p_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(parts)"))}
        if p_cols:
            for col_name, col_def in [
                ("internal_code", "VARCHAR DEFAULT ''"),
                ("is_controlled", "BOOLEAN DEFAULT 0"),
                ("last_supply_date", "DATE"),
                ("last_invoice_number", "VARCHAR DEFAULT ''"),
            ]:
                if col_name not in p_cols:
                    conn.execute(text(f"ALTER TABLE parts ADD COLUMN {col_name} {col_def}"))

        # 5. Новые колонки в stock_movements
        sm_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(stock_movements)"))}
        if sm_cols:
            for col_name, col_def in [
                ("payment_method", "VARCHAR DEFAULT ''"),
                ("invoice_number", "VARCHAR DEFAULT ''"),
                ("supplier", "VARCHAR DEFAULT ''"),
                ("transaction_id", "INTEGER"),
            ]:
                if col_name not in sm_cols:
                    conn.execute(text(f"ALTER TABLE stock_movements ADD COLUMN {col_name} {col_def}"))

        # 6. Объединение счетов ДДС: Перевод -> Наличные, Терминал -> Расчетный счет
        conn.execute(text("UPDATE transactions SET account = 'Наличные' WHERE account = 'Перевод'"))
        conn.execute(text("UPDATE transactions SET account = 'Расчетный счет' WHERE account = 'Терминал'"))
        conn.execute(text("UPDATE orders SET payment_account = 'Наличные' WHERE payment_account = 'Перевод'"))
        conn.execute(text("UPDATE orders SET payment_account = 'Расчетный счет' WHERE payment_account = 'Терминал'"))
        conn.execute(text("UPDATE master_operations SET account = 'Наличные' WHERE account = 'Перевод'"))
        conn.execute(text("UPDATE master_operations SET account = 'Расчетный счет' WHERE account = 'Терминал'"))


try:
    migrate_db()
except Exception as _mig_err:
    print("[БАЗА] Ошибка миграции при старте (продолжаем): " + str(_mig_err))


def _ensure_schema():
    """Гарантирует наличие всех таблиц текущих моделей в gazel.db.

    Самовосстановление: если база была восстановлена или подменена старой
    копией (без новых таблиц) — недостающие таблицы создаются на месте.
    """
    try:
        with engine.connect() as conn:
            have = {row[0] for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
        missing = [t for t in models.Base.metadata.tables if t not in have]
        if missing:
            Base.metadata.create_all(bind=engine)
            print("[БАЗА] Созданы отсутствующие таблицы: " + ", ".join(sorted(missing)))
            _migrate_missing_columns()
        else:
            _migrate_missing_columns()
    except Exception as e:
        print("[БАЗА] Ошибка проверки таблиц: " + str(e))



_LAST_COL_CHECK = 0.0


def _migrate_missing_columns():
    """Экспресс-фикс 21.12.2026: универсальная миграция КОЛОНОК.

    База могла оказаться старой копией (например, выгруженной устройством со
    старой версией CRM): таблицы _ensure_schema создаёт, а недостающие КОЛОНКИ
    к существующим таблицам — нет. Здесь для каждой таблицы из моделей
    недостающие колонки добавляются через ALTER TABLE ADD COLUMN. NOT NULL не
    ставим (SQLite разрешает добавлять колонку без DEFAULT только как NULL),
    но если у колонки в модели есть default — добавляем его как DEFAULT,
    чтобы существующие строки получили значение.
    """
    import time as _time
    global _LAST_COL_CHECK
    if _time.time() - _LAST_COL_CHECK < 30:
        return
    _LAST_COL_CHECK = _time.time()
    changed = []
    try:
        with engine.begin() as conn:
            for tname, table in Base.metadata.tables.items():
                rows = conn.execute(text("PRAGMA table_info(" + tname + ")")).fetchall()
                have = {r[1] for r in rows}
                if not have:
                    continue  # таблицы нет — её создаст create_all целиком
                for col in table.columns:
                    if col.name in have:
                        continue
                    ddl = '"' + col.name + '" ' + col.type.compile(dialect=engine.dialect)
                    default_sql = None
                    if col.server_default is not None and getattr(col.server_default, "arg", None) is not None:
                        arg = col.server_default.arg
                        if isinstance(arg, str):
                            default_sql = "'" + arg.replace("'", "''") + "'"
                        else:
                            default_sql = str(arg)
                    elif col.default is not None and getattr(col.default, "is_scalar", False):
                        v = col.default.arg
                        if isinstance(v, bool):
                            default_sql = "1" if v else "0"
                        elif isinstance(v, (int, float)):
                            default_sql = str(v)
                        elif isinstance(v, str):
                            default_sql = "'" + v.replace("'", "''") + "'"
                    if default_sql:
                        ddl += " DEFAULT " + default_sql
                    conn.execute(text("ALTER TABLE " + tname + " ADD COLUMN " + ddl))
                    changed.append(tname + "." + col.name)
        if changed:
            print("[БАЗА] Добавлены недостающие колонки: " + ", ".join(changed))
    except Exception as e:
        print("[БАЗА] Ошибка миграции колонок: " + str(e))


app = FastAPI(title="ГазельСервисСпб CRM")
_base_dir = Path(getattr(_sys, "_MEIPASS", "."))
app.mount("/static", StaticFiles(directory=str(_base_dir / "app" / "static"), check_dir=False), name="static")
templates = Jinja2Templates(directory=str(_base_dir / "app" / "templates"))


def format_rub(value: float) -> str:
    return f"{(value or 0.0):,.2f}".replace(",", " ") + " ₽"


def format_num(value: float) -> str:
    return f"{(value or 0.0):,.2f}".replace(",", " ").replace(".", ",")


def format_qty(value: float) -> str:
    v = value or 0.0
    return str(int(v)) if v == int(v) else f"{v:g}".replace(".", ",")


templates.env.filters["rub"] = format_rub
templates.env.filters["num"] = format_num
templates.env.filters["qty"] = format_qty

MONTH_NAMES = [
    (1, "Январь"), (2, "Февраль"), (3, "Март"), (4, "Апрель"),
    (5, "Май"), (6, "Июнь"), (7, "Июль"), (8, "Август"),
    (9, "Сентябрь"), (10, "Октябрь"), (11, "Ноябрь"), (12, "Декабрь"),
]
MONTH_MAP = dict(MONTH_NAMES)

FINANCE_CATEGORIES = [
    "Запчасти", "Инструмент", "Расходники", "Аренда",
    "Зарплата", "Налоги и комиссии", "Оплата ремонта", "Прочее",
]


def parse_opt_date(val: Optional[str]) -> Optional[date]:
    if not val or not val.strip():
        return None
    s = val.strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def seed_masters():
    db = SessionLocal()
    try:
        if db.query(models.Master).count() == 0:
            db.add_all([
                models.Master(name="Александр", default_percent=40.0),
                models.Master(name="Сергей", default_percent=40.0),
            ])
            db.commit()
    finally:
        db.close()


seed_masters()


def generate_internal_code(db: Session) -> str:
    existing_codes = {
        (row[0] or "").strip().upper()
        for row in db.query(models.Part.internal_code).all()
        if row[0]
    }
    num = db.query(models.Part).count() + 1
    while True:
        candidate = f"ГЗ-{num:04d}"
        if candidate not in existing_codes:
            return candidate
        num += 1


def sync_order_payment_tx(db: Session, order: models.Order):
    """Транзакция «Оплата ремонта» — только на остаток после авансов (advance_total)."""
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



def sync_order_stock(db: Session, order: models.Order):
    """Автоматически списывает запчасти со склада при оформлении ЗН и возвращает при отмене."""
    linked_items = [i for i in order.items if i.part_id and not getattr(i, "is_client_part", False) and (i.part_qty or 0.0) > 0]
    if not linked_items:
        return

    should_deduct = order.status not in ("Отменен", "Записан")  # Записан — ещё не в работе, склад не трогаем
    already_deducted = bool(order.stock_deducted)

    if should_deduct and not already_deducted:
        for item in linked_items:
            part = db.query(models.Part).filter(models.Part.id == item.part_id).first()
            if part:
                qty = round(float(item.part_qty or 1.0), 3)
                part.quantity = round((part.quantity or 0.0) - qty, 3)
                db.add(models.StockMovement(
                    part_id=part.id,
                    move_date=order.created_date or date.today(),
                    move_type="Расход (ЗН)",
                    quantity=qty,
                    buy_price=item.part_buy_price or part.buy_price,
                    sell_price=item.part_sell_price or part.sell_price,
                    order_id=order.id,
                    comment=f"Заказ-наряд № ЗН-{order.id} ({order.car_number})",
                ))
        order.stock_deducted = True

    elif not should_deduct and already_deducted:
        for item in linked_items:
            part = db.query(models.Part).filter(models.Part.id == item.part_id).first()
            if part:
                qty = round(float(item.part_qty or 1.0), 3)
                part.quantity = round((part.quantity or 0.0) + qty, 3)
                db.add(models.StockMovement(
                    part_id=part.id,
                    move_date=date.today(),
                    move_type="Возврат (ЗН)",
                    quantity=qty,
                    buy_price=item.part_buy_price or part.buy_price,
                    sell_price=item.part_sell_price or part.sell_price,
                    order_id=order.id,
                    comment=f"Отмена заказ-наряда № ЗН-{order.id} ({order.car_number})",
                ))
        order.stock_deducted = False


def in_period(d: Optional[date], selected_year: str, selected_month: str, d_from: Optional[date], d_to: Optional[date]) -> bool:
    if not d:
        return False
    if d_from or d_to:
        if d_from and d < d_from:
            return False
        if d_to and d > d_to:
            return False
        return True
    if selected_year and selected_year != "all" and str(d.year) != selected_year:
        return False
    if selected_month and selected_month != "all" and str(d.month) != selected_month:
        return False
    return True


def build_period_label(selected_year: str, selected_month: str, d_from: Optional[date], d_to: Optional[date]) -> str:
    if d_from or d_to:
        f_str = d_from.strftime("%d.%m.%Y") if d_from else "..."
        t_str = d_to.strftime("%d.%m.%Y") if d_to else "..."
        return f"с {f_str} по {t_str}"
    if selected_year == "all" and selected_month == "all":
        return "За всё время"
    if selected_month == "all":
        return f"Весь {selected_year} год"
    m_name = MONTH_MAP.get(int(selected_month), selected_month) if selected_month.isdigit() else selected_month
    return f"{m_name} {selected_year}" if selected_year != "all" else m_name


def compute_master_stats(master: models.Master, selected_year: str, selected_month: str, d_from: Optional[date], d_to: Optional[date]) -> dict:
    paid_orders = []
    pending_orders = []
    for o in sorted(master.orders, key=lambda x: (x.paid_date or x.created_date or date.min, x.id), reverse=True):
        if o.status == "Отменен":
            continue
        if o.status == "Оплачено":
            ref_date = o.paid_date or o.created_date
            if in_period(ref_date, selected_year, selected_month, d_from, d_to):
                paid_orders.append(o)
        else:
            if in_period(o.created_date, selected_year, selected_month, d_from, d_to):
                pending_orders.append(o)

    ops = [
        op for op in sorted(master.operations, key=lambda x: (x.op_date, x.id), reverse=True)
        if in_period(op.op_date, selected_year, selected_month, d_from, d_to)
    ]

    orders_salary = round(sum(o.master_salary for o in paid_orders), 2)
    pending_salary = round(sum(o.master_salary for o in pending_orders), 2)
    bonuses = round(sum(op.amount for op in ops if op.op_type == "Премия"), 2)
    penalties = round(sum(op.amount for op in ops if op.op_type == "Удержание"), 2)
    paid_out = round(sum(op.amount for op in ops if op.op_type in ("Выплата ЗП", "Аванс")), 2)

    accrued_total = round(orders_salary + bonuses - penalties, 2)
    remaining = round(accrued_total - paid_out, 2)

    work_revenue = round(sum(o.work_total for o in paid_orders), 2)
    avg_check = round(work_revenue / len(paid_orders), 2) if paid_orders else 0.0

    return {
        "master": master,
        "paid_orders": paid_orders,
        "pending_orders": pending_orders,
        "operations": ops,
        "total_orders": len(paid_orders) + len(pending_orders),
        "paid_count": len(paid_orders),
        "pending_count": len(pending_orders),
        "orders_salary": orders_salary,
        "pending_salary": pending_salary,
        "bonuses": bonuses,
        "penalties": penalties,
        "accrued_total": accrued_total,
        "paid_out": paid_out,
        "remaining": remaining,
        "work_revenue": work_revenue,
        "avg_check": avg_check,
    }


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    _ensure_schema()
    path = request.url.path
    public_paths = ("/login", "/register", "/static", "/sync")
    request.state.user = None

    token = request.cookies.get("session_token")
    user_id = auth.verify_session_token(token)
    if user_id:
        db = SessionLocal()
        try:
            request.state.user = db.query(models.User).filter(models.User.id == user_id).first()
        finally:
            db.close()

    if not any(path.startswith(p) for p in public_paths):
        if not request.state.user:
            return RedirectResponse(url="/login", status_code=303)
        if request.method == "POST" and path not in ("/logout", "/api/ai/chat", "/api/ai/diagnose") and request.state.user.role != "admin":
            return HTMLResponse(
                "<h3>Доступ запрещён: у вашей учётной записи режим только для просмотра.</h3><a href='/'>Вернуться в CRM</a>",
                status_code=403,
            )

    return await call_next(request)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db)):
    if db.query(models.User).count() == 0:
        return RedirectResponse(url="/register", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="auth.html",
        context={
            "mode": "login",
            "title": "Вход в систему",
            "subtitle": "Введите логин и пароль для работы с CRM",
            "action": "/login",
            "button_text": "Войти",
            "error": "",
            "hint": "",
        },
    )


@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = db.query(models.User).filter(models.User.username == username.strip().lower()).first()
    if not user or not auth.verify_password(password, user.password_hash):
        return templates.TemplateResponse(
            request=request,
            name="auth.html",
            context={
                "mode": "login",
                "title": "Вход в систему",
                "subtitle": "Введите логин и пароль для работы с CRM",
                "action": "/login",
                "button_text": "Войти",
                "error": "Неверный логин или пароль",
                "hint": "",
            },
        )
    resp = RedirectResponse(url="/orders", status_code=303)
    resp.set_cookie("session_token", auth.create_session_token(user.id), httponly=True, max_age=60 * 60 * 24 * 30)
    return resp


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, db: Session = Depends(get_db)):
    is_first = db.query(models.User).count() == 0
    hint = "Первый аккаунт автоматически получит права Администратора." if is_first else "Новые аккаунты создаются с правами Наблюдателя (только просмотр)."
    return templates.TemplateResponse(
        request=request,
        name="auth.html",
        context={
            "mode": "register",
            "title": "Регистрация",
            "subtitle": "Создание учётной записи",
            "action": "/register",
            "button_text": "Создать аккаунт",
            "error": "",
            "hint": hint,
        },
    )


@app.post("/register", response_class=HTMLResponse)
def register_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    clean_user = username.strip().lower()
    if len(clean_user) < 3 or len(password) < 4:
        return templates.TemplateResponse(
            request=request,
            name="auth.html",
            context={
                "mode": "register",
                "title": "Регистрация",
                "subtitle": "Создание учётной записи",
                "action": "/register",
                "button_text": "Создать аккаунт",
                "error": "Логин от 3 символов, пароль от 4 символов",
                "hint": "",
            },
        )
    if db.query(models.User).filter(models.User.username == clean_user).first():
        return templates.TemplateResponse(
            request=request,
            name="auth.html",
            context={
                "mode": "register",
                "title": "Регистрация",
                "subtitle": "Создание учётной записи",
                "action": "/register",
                "button_text": "Создать аккаунт",
                "error": "Такой логин уже занят",
                "hint": "",
            },
        )
    role = "admin" if db.query(models.User).count() == 0 else "viewer"
    user = models.User(username=clean_user, password_hash=auth.hash_password(password), role=role)
    db.add(user)
    db.commit()
    db.refresh(user)
    resp = RedirectResponse(url="/orders", status_code=303)
    resp.set_cookie("session_token", auth.create_session_token(user.id), httponly=True, max_age=60 * 60 * 24 * 30)
    return resp


@app.get("/sync", response_class=HTMLResponse)
def sync_page(request: Request, msg: str = "", err: str = ""):
    cfg = sync_ydisk.load_config()
    user = getattr(request.state, "user", None)
    return templates.TemplateResponse(
        request=request,
        name="sync.html",
        context={
            "active": "sync",
            "token": cfg.get("token", ""),
            "last_sync": cfg.get("last_sync", ""),
            "is_admin": bool(user and user.role == "admin"),
            "msg": msg,
            "err": err,
        },
    )


@app.post("/sync/config")
def sync_save_config(token: str = Form(...)):
    sync_ydisk.save_config(token)
    qs = urlencode({"msg": "Токен Яндекс Диска сохранён."})
    return RedirectResponse(url=f"/sync?{qs}", status_code=303)


@app.post("/sync/push")
def sync_push(request: Request):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        qs = urlencode({"err": "Выгружать базу в облако может только Администратор."})
        return RedirectResponse(url=f"/sync?{qs}", status_code=303)
    try:
        msg = sync_ydisk.push_to_ydisk()
        return RedirectResponse(url=f"/sync?{urlencode({'msg': msg})}", status_code=303)
    except Exception as e:
        return RedirectResponse(url=f"/sync?{urlencode({'err': str(e)})}", status_code=303)


@app.post("/sync/alisa-pull")
def sync_alisa_pull(request: Request, db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        qs = urlencode({"err": "Забирать канал «от Алисы» может только Администратор."})
        return RedirectResponse(url=f"/sync?{qs}", status_code=303)
    report = alisa_channel.apply_queue(db)
    if report.get("errors"):
        db.rollback()
        detail = "; ".join(report["errors"][:3])
        qs = urlencode({"err": f"Канал Алисы: применено {report.get('applied', 0)}, ошибки: {detail}"})
        return RedirectResponse(url=f"/sync?{qs}", status_code=303)
    db.commit()
    qs = urlencode({"msg": f"Канал Алисы: применено операций — {report.get('applied', 0)}"})
    return RedirectResponse(url=f"/sync?{qs}", status_code=303)


@app.get("/journal", response_class=HTMLResponse)
def journal_page(request: Request, author: str = "", db: Session = Depends(get_db)):
    q = db.query(models.ChangeLog).order_by(models.ChangeLog.id.desc())
    if author:
        q = q.filter(models.ChangeLog.author == author)
    entries = q.limit(300).all()
    authors = sorted({r[0] for r in db.query(models.ChangeLog.author).distinct().all() if r[0]})
    return templates.TemplateResponse(
        request=request,
        name="journal.html",
        context={
            "page_title": "Журнал изменений",
            "active": "journal",
            "entries": entries,
            "authors": authors,
            "current_author": author,
        },
    )


# ================== Планер «ОБЛАСТИ» (добавлено 21.12.2026) ==================

from urllib.parse import quote as pl_quote
from datetime import timedelta as pl_timedelta


def _planner_period_bounds(period: str):
    """(start, end) периода: день / месяц / год."""
    today = date.today()
    if period == "day":
        return today, today
    if period == "month":
        return today.replace(day=1), today
    if period == "year":
        return today.replace(month=1, day=1), today
    return today.replace(day=1), today


def _planner_clients_in(db, start, end):
    """Сколько новых клиентов пришло в периоде (по заказам)."""
    return (db.query(func.count(func.distinct(models.Order.client_id)))
              .filter(models.Order.created_date >= start,
                      models.Order.created_date <= end,
                      models.Order.client_id.isnot(None))
              .scalar() or 0)


def _planner_goal_current(db, goal):
    """Текущее значение метрики цели."""
    if goal.period_start and goal.period_end:
        if goal.metric_type == "new_clients":
            return _planner_clients_in(db, goal.period_start, goal.period_end)
        if goal.metric_type == "orders":
            return (db.query(models.Order)
                      .filter(models.Order.created_date >= goal.period_start,
                              models.Order.created_date <= goal.period_end)
                      .count())
    return 0


@app.get("/planner")
def planner_page(request: Request, zone: str = "", status: str = "",
                 db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user:
        return RedirectResponse("/login", status_code=303)
    q = db.query(models.PlannerTask)
    if zone and zone in models.PLANNER_ZONES:
        q = q.filter(models.PlannerTask.zone == zone)
    if status and status in models.PLANNER_STATUSES:
        q = q.filter(models.PlannerTask.status == status)
    tasks = q.order_by(models.PlannerTask.created_date.desc(),
                       models.PlannerTask.id.desc()).limit(300).all()
    kpi = {s: db.query(models.PlannerTask)
                   .filter(models.PlannerTask.status == s).count()
           for s in models.PLANNER_STATUSES}
    goals = (db.query(models.PlannerGoal)
               .order_by(models.PlannerGoal.created_date.desc(),
                         models.PlannerGoal.id.desc()).all())
    goals_view = []
    for g in goals:
        cur = _planner_goal_current(db, g)
        pct = int(round(cur * 100.0 / g.target_value)) if g.target_value else 0
        pct = max(0, min(100, pct))
        goals_view.append({"g": g, "current": cur, "pct": pct})
    start14 = date.today() - pl_timedelta(days=13)
    rows = (db.query(models.PlannerTask.done_date, func.count(models.PlannerTask.id))
              .filter(models.PlannerTask.status.in_(["сделано", "не удалось"]),
                      models.PlannerTask.done_date >= start14)
              .group_by(models.PlannerTask.done_date).all())
    counts = {d: c for d, c in rows}
    days_series = []
    for i in range(14):
        d = start14 + pl_timedelta(days=i)
        days_series.append((d, counts.get(d, 0)))
    max_cnt = max([c for _, c in days_series] + [1])
    return templates.TemplateResponse(request=request, name="planner.html", context={
        "page_title": "Планер «ОБЛАСТИ»",
        "active": "planner",
        "tasks": tasks,
        "kpi": kpi,
        "goals_view": goals_view,
        "PLANNER_ZONES": models.PLANNER_ZONES,
        "PLANNER_PRIORITIES": models.PLANNER_PRIORITIES,
        "PLANNER_STATUSES": models.PLANNER_STATUSES,
        "sel_zone": zone,
        "sel_status": status,
        "days_series": days_series,
        "max_cnt": max_cnt,
        "today": date.today().isoformat(),
    })


@app.post("/planner/task/add")
def planner_task_add(request: Request,
                     title: str = Form(...),
                     zone: str = Form("Маркетинг"),
                     priority: str = Form("обычный"),
                     status: str = Form("план"),
                     description: str = Form(""),
                     deadline: str = Form(""),
                     goal_id: str = Form(""),
                     db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        return RedirectResponse("/login", status_code=303)
    author = alisa_channel.device_author()
    title = title.strip()
    if not title:
        return RedirectResponse("/planner?err=" + pl_quote("Не указано название задачи"), status_code=303)
    if zone not in models.PLANNER_ZONES:
        zone = "Маркетинг"
    if priority not in models.PLANNER_PRIORITIES:
        priority = "обычный"
    if status not in models.PLANNER_STATUSES:
        status = "план"
    goal_id_int = None
    if goal_id.strip():
        try:
            goal_id_int = int(goal_id.strip())
            if not db.get(models.PlannerGoal, goal_id_int):
                goal_id_int = None
        except ValueError:
            goal_id_int = None
    dl = None
    if deadline.strip():
        try:
            dl = date.fromisoformat(deadline.strip())
        except ValueError:
            dl = None
    task = models.PlannerTask(title=title, zone=zone, priority=priority,
                              status=status, description=description.strip(),
                              deadline=dl, goal_id=goal_id_int, created_by=author)
    db.add(task)
    db.commit()
    try:
        alisa_channel.log_change(db, author, "task", task.id, "create",
                                 "Задача планера: «%s» (%s, %s)" % (title, zone, priority))
    except Exception:
        pass
    return RedirectResponse("/planner?msg=" + pl_quote("Задача добавлена"), status_code=303)


@app.post("/planner/task/{task_id}/edit")
def planner_task_edit(request: Request, task_id: int,
                      title: str = Form(""),
                      zone: str = Form(""),
                      priority: str = Form(""),
                      status: str = Form("план"),
                      result: str = Form(""),
                      deadline: str = Form(""),
                      goal_id: str = Form(""),
                      db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        return RedirectResponse("/login", status_code=303)
    author = alisa_channel.device_author()
    task = db.get(models.PlannerTask, task_id)
    if not task:
        return RedirectResponse("/planner?err=" + pl_quote("Задача не найдена"), status_code=303)
    old_status = task.status
    if status not in models.PLANNER_STATUSES:
        status = "план"
    task.status = status
    if title.strip():
        task.title = title.strip()
    if zone in models.PLANNER_ZONES:
        task.zone = zone
    if priority in models.PLANNER_PRIORITIES:
        task.priority = priority
    task.result = result.strip()
    if deadline.strip():
        try:
            task.deadline = date.fromisoformat(deadline.strip())
        except ValueError:
            pass
    if goal_id.strip():
        try:
            g_int = int(goal_id.strip())
            if db.get(models.PlannerGoal, g_int):
                task.goal_id = g_int
        except ValueError:
            pass
    if status in ("сделано", "не удалось"):
        if not task.done_date:
            task.done_date = date.today()
    else:
        task.done_date = None
    db.commit()
    try:
        alisa_channel.log_change(db, author, "task", task.id, "edit",
                                 "Задача «%s»: статус %s → %s%s" % (
                                     task.title, old_status, status,
                                     ", итог: " + task.result if task.result else ""))
    except Exception:
        pass
    return RedirectResponse("/planner?msg=" + pl_quote("Задача обновлена"), status_code=303)


@app.post("/planner/task/{task_id}/delete")
def planner_task_delete(request: Request, task_id: int,
                        db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        return RedirectResponse("/login", status_code=303)
    author = alisa_channel.device_author()
    task = db.get(models.PlannerTask, task_id)
    if not task:
        return RedirectResponse("/planner?err=" + pl_quote("Задача не найдена"), status_code=303)
    log_title = task.title
    db.delete(task)
    db.commit()
    try:
        alisa_channel.log_change(db, author, "task", task_id, "delete",
                                 "Удалена задача планера: «%s»" % log_title)
    except Exception:
        pass
    return RedirectResponse("/planner?msg=" + pl_quote("Задача удалена"), status_code=303)


@app.post("/planner/goal/add")
def planner_goal_add(request: Request,
                     title: str = Form(...),
                     zone: str = Form("Маркетинг"),
                     description: str = Form(""),
                     metric_type: str = Form("new_clients"),
                     target_value: str = Form("0"),
                     period_start: str = Form(""),
                     period_end: str = Form(""),
                     db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        return RedirectResponse("/login", status_code=303)
    author = alisa_channel.device_author()
    title = title.strip()
    if not title:
        return RedirectResponse("/planner?err=" + pl_quote("Не указано название цели"), status_code=303)
    if zone not in models.PLANNER_ZONES:
        zone = "Маркетинг"
    if metric_type not in ("new_clients", "orders", "manual"):
        metric_type = "new_clients"
    try:
        target = float((target_value or "0").replace(",", "."))
    except ValueError:
        target = 0.0
    ps = pe = None
    if period_start.strip():
        try:
            ps = date.fromisoformat(period_start.strip())
        except ValueError:
            ps = None
    if period_end.strip():
        try:
            pe = date.fromisoformat(period_end.strip())
        except ValueError:
            pe = None
    goal = models.PlannerGoal(title=title, zone=zone, description=description.strip(),
                              metric_type=metric_type, target_value=round(target, 2),
                              period_start=ps, period_end=pe, created_by=author)
    db.add(goal)
    db.commit()
    try:
        alisa_channel.log_change(db, author, "goal", goal.id, "create",
                                 "Цель планера: «%s» (%s, %s)" % (title, zone, metric_type))
    except Exception:
        pass
    return RedirectResponse("/planner?msg=" + pl_quote("Цель добавлена"), status_code=303)


@app.post("/planner/goal/{goal_id}/delete")
def planner_goal_delete(request: Request, goal_id: int,
                        db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        return RedirectResponse("/login", status_code=303)
    author = alisa_channel.device_author()
    goal = db.get(models.PlannerGoal, goal_id)
    if not goal:
        return RedirectResponse("/planner?err=" + pl_quote("Цель не найдена"), status_code=303)
    log_title = goal.title
    db.delete(goal)
    db.commit()
    try:
        alisa_channel.log_change(db, author, "goal", goal_id, "delete",
                                 "Удалена цель планера: «%s»" % log_title)
    except Exception:
        pass
    return RedirectResponse("/planner?msg=" + pl_quote("Цель удалена"), status_code=303)


@app.get("/planner/report")
def planner_report(request: Request, period: str = "month",
                   db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if period not in ("day", "month", "year"):
        return RedirectResponse("/planner", status_code=303)
    start, end = _planner_period_bounds(period)
    period_label = {"day": "День", "month": "Месяц", "year": "Год"}[period]
    tasks = (db.query(models.PlannerTask)
               .filter(models.PlannerTask.created_date >= start,
                       models.PlannerTask.created_date <= end)
               .order_by(models.PlannerTask.created_date.asc(),
                         models.PlannerTask.id.asc()).all())
    done = sum(1 for t in tasks if t.status == "сделано")
    fail = sum(1 for t in tasks if t.status == "не удалось")
    active = sum(1 for t in tasks if t.status in ("план", "в работе"))
    orders_cnt = (db.query(models.Order)
                    .filter(models.Order.created_date >= start,
                            models.Order.created_date <= end).count())
    zones_stat = []
    for z in models.PLANNER_ZONES:
        zt = [t for t in tasks if t.zone == z]
        zones_stat.append({
            "zone": z,
            "total": len(zt),
            "done": sum(1 for t in zt if t.status == "сделано"),
            "active": sum(1 for t in zt if t.status in ("план", "в работе")),
            "fail": sum(1 for t in zt if t.status == "не удалось"),
        })
    goals = (db.query(models.PlannerGoal)
               .filter(models.PlannerGoal.period_start >= start,
                       models.PlannerGoal.period_end <= end)
               .order_by(models.PlannerGoal.created_date.asc()).all())
    goals_view = []
    for g in goals:
        cur = _planner_goal_current(db, g)
        pct = int(round(cur * 100.0 / g.target_value)) if g.target_value else 0
        pct = max(0, min(100, pct))
        goals_view.append({"g": g, "current": cur, "pct": pct})
    html = templates.TemplateResponse(request=request, name="planner_report.html", context={
        "page_title": "Отчёт планера",
        "period": period,
        "period_label": period_label,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "tasks": tasks,
        "totals": {"done": done, "active": active, "fail": fail,
                   "new_clients": _planner_clients_in(db, start, end),
                   "orders": orders_cnt},
        "zones_stat": zones_stat,
        "goals_view": goals_view,
        "PLANNER_ZONES": models.PLANNER_ZONES,
    })
    return html

# ================== конец блока Планер ==================

# ================== Админка пользователей (добавлено 21.12.2026) ==================

@app.get("/admin/users")
def admin_users_page(request: Request, db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if user.role != "admin":
        return RedirectResponse("/", status_code=303)
    users = db.query(models.User).order_by(models.User.id).all()
    return templates.TemplateResponse(
        request=request,
        name="admin_users.html",
        context={
            "page_title": "Пользователи — админка",
            "active": "admin_users",
            "users": users,
            "is_admin": True,
            "current_id": user.id,
            "msg": request.query_params.get("msg", ""),
            "err": request.query_params.get("err", ""),
        },
    )


@app.post("/admin/users/add")
def admin_users_add(request: Request, username: str = Form(...),
                    password: str = Form(...), role: str = Form("viewer"),
                    db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        return RedirectResponse("/login", status_code=303)
    clean = username.strip().lower()
    if len(clean) < 3 or len(password) < 4:
        return RedirectResponse("/admin/users?" + urlencode({"err": "Логин от 3 символов, пароль от 4"}), status_code=303)
    if role not in ("admin", "viewer"):
        role = "viewer"
    if db.query(models.User).filter(models.User.username == clean).first():
        return RedirectResponse("/admin/users?" + urlencode({"err": "Логин «" + clean + "» уже занят"}), status_code=303)
    new_user = models.User(username=clean, password_hash=auth.hash_password(password), role=role)
    db.add(new_user)
    db.flush()
    alisa_channel.log_change(db, user.username, "user", new_user.id, "create",
                             "Создан пользователь " + clean + " (роль: " + role + ")")
    db.commit()
    db.refresh(new_user)
    return RedirectResponse("/admin/users?" + urlencode({"msg": "Пользователь " + clean + " добавлен"}), status_code=303)


@app.post("/admin/users/{user_id}/role")
def admin_users_role(user_id: int, request: Request, role: str = Form(...),
                     db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        return RedirectResponse("/login", status_code=303)
    if role not in ("admin", "viewer"):
        return RedirectResponse("/admin/users?" + urlencode({"err": "Недопустимая роль"}), status_code=303)
    target = db.get(models.User, user_id)
    if not target:
        return RedirectResponse("/admin/users?" + urlencode({"err": "Пользователь не найден"}), status_code=303)
    if target.role == "admin" and role != "admin":
        admins = db.query(models.User).filter(models.User.role == "admin").count()
        if admins <= 1:
            return RedirectResponse("/admin/users?" + urlencode({"err": "Нельзя снять права с последнего администратора"}), status_code=303)
    if target.role != role:
        old = target.role
        target.role = role
        alisa_channel.log_change(db, user.username, "user", target.id, "edit",
                                 "Роль " + target.username + ": " + old + " → " + role)
        db.commit()
        return RedirectResponse("/admin/users?" + urlencode({"msg": "Права " + target.username + ": " + old + " → " + role}), status_code=303)
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{user_id}/password")
def admin_users_password(user_id: int, request: Request, password: str = Form(...),
                         db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        return RedirectResponse("/login", status_code=303)
    if len(password) < 4:
        return RedirectResponse("/admin/users?" + urlencode({"err": "Пароль от 4 символов"}), status_code=303)
    target = db.get(models.User, user_id)
    if not target:
        return RedirectResponse("/admin/users?" + urlencode({"err": "Пользователь не найден"}), status_code=303)
    target.password_hash = auth.hash_password(password)
    alisa_channel.log_change(db, user.username, "user", target.id, "edit",
                             "Смена пароля: " + target.username)
    db.commit()
    return RedirectResponse("/admin/users?" + urlencode({"msg": "Пароль для " + target.username + " обновлён"}), status_code=303)


@app.post("/admin/users/{user_id}/delete")
def admin_users_delete(user_id: int, request: Request, db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    if not user or user.role != "admin":
        return RedirectResponse("/login", status_code=303)
    target = db.get(models.User, user_id)
    if not target:
        return RedirectResponse("/admin/users?" + urlencode({"err": "Пользователь не найден"}), status_code=303)
    if target.id == user.id:
        return RedirectResponse("/admin/users?" + urlencode({"err": "Нельзя удалить свою учётную запись"}), status_code=303)
    if target.role == "admin" and db.query(models.User).filter(models.User.role == "admin").count() <= 1:
        return RedirectResponse("/admin/users?" + urlencode({"err": "Нельзя удалить последнего администратора"}), status_code=303)
    name = target.username
    db.delete(target)
    alisa_channel.log_change(db, user.username, "user", user_id, "delete",
                             "Удалён пользователь " + name)
    db.commit()
    return RedirectResponse("/admin/users?" + urlencode({"msg": "Пользователь " + name + " удалён"}), status_code=303)


@app.post("/sync/pull")
def sync_pull():
    try:
        msg = sync_ydisk.pull_from_ydisk()
        return RedirectResponse(url=f"/sync?{urlencode({'msg': msg})}", status_code=303)
    except Exception as e:
        return RedirectResponse(url=f"/sync?{urlencode({'err': str(e)})}", status_code=303)


@app.post("/logout")
def logout():
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie("session_token")
    return resp


@app.get("/")
def root():
    return RedirectResponse(url="/dashboard", status_code=303)



# ===== Погода: Яндекс Погода API (+ fallback open-meteo), добавлено 16.12.2026 =====
import json as _json
import time as _time
import calendar as _calmod
import urllib.request as _urllib_request
from pathlib import Path as _Path

_WEATHER_DOW = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WEATHER_DEFAULT_LAT = 59.846
WEATHER_DEFAULT_LON = 30.526
WEATHER_PLACE_NAME = "СПб, Новосаратовка"
WEATHER_TTL_SECONDS = 1800
WEATHER_FORCE_MIN_GAP = 600
WEATHER_MAX_CALLS_PER_DAY = 45

_WCOND_RU = {
    "clear": ("☀️", "Ясно"),
    "partly-cloudy": ("⛅", "Малооблачно"),
    "cloudy": ("☁️", "Облачно"),
    "overcast": ("☁️", "Пасмурно"),
    "light-rain": ("🌦", "Небольшой дождь"),
    "rain": ("🌧", "Дождь"),
    "heavy-rain": ("🌧", "Сильный дождь"),
    "showers": ("🌧", "Ливень"),
    "wet-snow": ("🌨", "Дождь со снегом"),
    "light-snow": ("🌨", "Небольшой снег"),
    "snow": ("❄️", "Снег"),
    "snow-showers": ("❄️", "Снегопад"),
    "thunderstorm": ("⛈", "Гроза"),
    "thunderstorm-with-rain": ("⛈", "Гроза с дождём"),
    "thunderstorm-with-hail": ("⛈", "Гроза с градом"),
    "fog": ("🌫", "Туман"),
    "drizzle": ("🌦", "Морось"),
    "moderate-rain": ("🌧", "Дождь"),
    "continuous-heavy-rain": ("🌧", "Сильный дождь"),
    "moderate-snow": ("❄️", "Снег"),
    "continuous-heavy-snow": ("❄️", "Сильный снег"),
}
_WMO_RU = [
    (0, ("☀️", "Ясно")), (1, ("🌤", "Преимущественно ясно")), (2, ("⛅", "Переменная облачность")),
    (3, ("☁️", "Облачно")), (45, ("🌫", "Туман")), (48, ("🌫", "Туман")),
    (51, ("🌦", "Морось")), (53, ("🌦", "Морось")), (55, ("🌦", "Морось")),
    (61, ("🌦", "Небольшой дождь")), (63, ("🌧", "Дождь")), (65, ("🌧", "Сильный дождь")),
    (66, ("🌨", "Ледяной дождь")), (67, ("🌨", "Ледяной дождь")),
    (71, ("🌨", "Небольшой снег")), (73, ("❄️", "Снег")), (75, ("❄️", "Сильный снег")),
    (77, ("❄️", "Снежные зёрна")), (80, ("🌦", "Ливень")), (81, ("🌧", "Дождь")),
    (82, ("🌧", "Сильный ливень")), (85, ("❄️", "Снегопад")), (86, ("❄️", "Сильный снегопад")),
    (95, ("⛈", "Гроза")), (96, ("⛈", "Гроза с градом")), (99, ("⛈", "Гроза с градом")),
]

def _weather_config():
    """Ключ Яндекс Погоды и координаты из integrations_config.json (ключ yandex_weather_key)."""
    key = ""
    lat, lon = WEATHER_DEFAULT_LAT, WEATHER_DEFAULT_LON
    for base in (_Path(__file__).resolve().parent, _Path(__file__).resolve().parent.parent):
        cfg_path = base / "integrations_config.json"
        try:
            if cfg_path.exists():
                cfg = _json.loads(cfg_path.read_text(encoding="utf-8"))
                key = (cfg.get("yandex_weather_key") or "").strip()
                lat = float(cfg.get("weather_lat", lat))
                lon = float(cfg.get("weather_lon", lon))
                break
        except Exception:
            pass
    return key, lat, lon

def _weather_cache_path():
    return _Path(__file__).resolve().parent / "data" / "weather_cache.json"

def _weather_load_cache():
    try:
        return _json.loads(_weather_cache_path().read_text(encoding="utf-8"))
    except Exception:
        return {}

def _weather_save_cache(cache):
    try:
        p = _weather_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

def _weather_http_json(url, headers=None):
    req = _urllib_request.Request(url, headers=headers or {"User-Agent": "GazelCRM/1.5"})
    with _urllib_request.urlopen(req, timeout=6) as resp:
        return _json.loads(resp.read().decode("utf-8"))

def _weather_from_yandex(key, lat, lon):
    url = f"https://api.weather.yandex.ru/v2/forecast?lat={lat}&lon={lon}&lang=ru_RU&limit=4"
    data = _weather_http_json(url, headers={"X-Yandex-API-Key": key, "User-Agent": "GazelCRM/1.5"})
    fact = data.get("fact") or {}
    days = []
    for f in (data.get("forecasts") or [])[1:4]:
        parts = f.get("parts") or {}
        day_p = parts.get("day") or {}
        night_p = parts.get("night") or {}
        t_max = day_p.get("temp_max", day_p.get("temp"))
        t_min = day_p.get("temp_min", night_p.get("temp"))
        cond = day_p.get("condition") or "clear"
        icon, desc = _WCOND_RU.get(cond, ("🌡", "Погода"))
        d_date = f.get("date") or ""
        try:
            wd = date.fromisoformat(d_date)
            label = f"{_WEATHER_DOW[wd.weekday()]} {wd.strftime('%d.%m')}"
        except Exception:
            label = d_date
        days.append({"label": label, "icon": icon, "desc": desc, "t_min": t_min, "t_max": t_max})
    now_cond = fact.get("condition") or "clear"
    icon, desc = _WCOND_RU.get(now_cond, ("🌡", "Погода"))
    now = {
        "temp": fact.get("temp"),
        "feels": fact.get("feels_like"),
        "desc": desc,
        "icon": icon,
        "wind": fact.get("wind_speed"),
        "humidity": fact.get("humidity"),
    }
    return {"now": now, "days": days}

def _weather_from_open_meteo(lat, lon):
    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m"
        "&daily=weather_code,temperature_2m_max,temperature_2m_min&timezone=auto&forecast_days=4"
    )
    data = _weather_http_json(url)
    cur = data.get("current") or {}
    code = int(cur.get("weather_code", 0) or 0)
    icon, desc = ("🌡", "Погода")
    for c, (ic, ds) in _WMO_RU:
        if c == code:
            icon, desc = ic, ds
            break
    days = []
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    for idx in range(1, min(len(dates), 4)):
        wd = date.fromisoformat(dates[idx])
        dcode = int((daily.get("weather_code") or [0] * len(dates))[idx] or 0)
        dic, dds = ("🌡", "Погода")
        for c, (ic2, ds2) in _WMO_RU:
            if c == dcode:
                dic, dds = ic2, ds2
                break
        days.append({
            "label": f"{_WEATHER_DOW[wd.weekday()]} {wd.strftime('%d.%m')}",
            "icon": dic,
            "desc": dds,
            "t_min": (daily.get("temperature_2m_min") or [None] * len(dates))[idx],
            "t_max": (daily.get("temperature_2m_max") or [None] * len(dates))[idx],
        })
    now = {
        "temp": cur.get("temperature_2m"),
        "feels": cur.get("apparent_temperature"),
        "desc": desc,
        "icon": icon,
        "wind": cur.get("wind_speed_10m"),
        "humidity": cur.get("relative_humidity_2m"),
    }
    return {"now": now, "days": days}

def _weather_snapshot(cache=None):
    cache = cache or _weather_load_cache()
    ok = bool(cache.get("ts"))
    snap = {
        "ok": ok,
        "source": cache.get("source", ""),
        "stale": False,
        "place": WEATHER_PLACE_NAME,
        "now": cache.get("now") or {},
        "days": cache.get("days") or [],
    }
    if ok:
        snap["updated_ts"] = cache.get("ts", 0)
        snap["updated_str"] = _time.strftime("%H:%M", _time.localtime(cache.get("ts", 0)))
        snap["stale"] = (_time.time() - cache.get("ts", 0)) > WEATHER_TTL_SECONDS
    return snap

def _weather_fetch(force=False):
    cache = _weather_load_cache()
    now_ts = _time.time()
    today_s = date.today().isoformat()
    if cache.get("date") != today_s:
        cache["date"] = today_s
        cache["count"] = 0
    fresh = cache.get("ts") and (now_ts - cache.get("ts", 0)) < WEATHER_TTL_SECONDS
    if cache.get("ts") and not force and fresh:
        return _weather_snapshot(cache)
    if cache.get("ts") and force and (now_ts - cache.get("last_call_ts", 0)) < WEATHER_FORCE_MIN_GAP:
        return _weather_snapshot(cache)
    if cache.get("ts") and cache.get("count", 0) >= WEATHER_MAX_CALLS_PER_DAY:
        return _weather_snapshot(cache)
    key, lat, lon = _weather_config()
    data = None
    source = ""
    if key:
        try:
            data = _weather_from_yandex(key, lat, lon)
            source = "yandex"
        except Exception:
            data = None
    if data is None:
        try:
            data = _weather_from_open_meteo(lat, lon)
            source = "open-meteo"
        except Exception:
            data = None
    if data:
        cache["ts"] = now_ts
        cache["source"] = source
        cache["date"] = today_s
        cache["count"] = int(cache.get("count", 0)) + 1
        cache["last_call_ts"] = now_ts
        cache["now"] = data.get("now") or {}
        cache["days"] = data.get("days") or []
        _weather_save_cache(cache)
    return _weather_snapshot(cache)

@app.get("/api/weather")
def api_weather(force: int = 0):
    """Актуальная погода: Яндекс Погода (ключ yandex_weather_key) или open-meteo, кэш 30 мин."""
    return _weather_fetch(force=bool(force))

@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request, db: Session = Depends(get_db)):
    from datetime import timedelta

    today = date.today()
    all_txs = db.query(models.Transaction).order_by(
        models.Transaction.tx_date.desc(), models.Transaction.id.desc()
    ).all()

    balances = {acc: 0.0 for acc in models.ACCOUNTS}
    month_income = 0.0
    month_expense = 0.0
    for tx in all_txs:
        if tx.account in balances:
            balances[tx.account] += tx.amount if tx.tx_type == "Приход" else -tx.amount
        if (
            tx.tx_date
            and tx.tx_date.year == today.year
            and tx.tx_date.month == today.month
            and tx.category != "Перемещение ДС"
        ):
            if tx.tx_type == "Приход":
                month_income += tx.amount
            else:
                month_expense += tx.amount

    balances = {k: round(v, 2) for k, v in balances.items()}
    total_business_balance = round(
        sum(v for k, v in balances.items() if k not in models.FOUNDER_ACCOUNTS), 2
    )
    month_income = round(month_income, 2)
    month_expense = round(month_expense, 2)
    month_net = round(month_income - month_expense, 2)

    # График за последние 7 дней
    weekday_short = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    chart_days = []
    for offset in range(6, -1, -1):
        d = today - timedelta(days=offset)
        inc = round(
            sum(
                t.amount
                for t in all_txs
                if t.tx_date == d and t.tx_type == "Приход" and t.category != "Перемещение ДС"
            ),
            2,
        )
        exp = round(
            sum(
                t.amount
                for t in all_txs
                if t.tx_date == d and t.tx_type == "Расход" and t.category != "Перемещение ДС"
            ),
            2,
        )
        chart_days.append({
            "label": f"{weekday_short[d.weekday()]} {d.strftime('%d.%m')}",
            "short": weekday_short[d.weekday()],
            "date_str": d.strftime("%d.%m"),
            "income": inc,
            "expense": exp,
            "is_today": d == today,
        })

    max_chart = max([1.0] + [max(d["income"], d["expense"]) for d in chart_days])
    for d in chart_days:
        d["inc_pct"] = max(4, round((d["income"] / max_chart) * 100)) if d["income"] > 0 else 0
        d["exp_pct"] = max(4, round((d["expense"] / max_chart) * 100)) if d["expense"] > 0 else 0

    # Заказ-наряды
    all_orders = db.query(models.Order).order_by(models.Order.id.desc()).all()
    in_work_orders = [o for o in all_orders if o.status == "В работе"]
    waiting_orders = [o for o in all_orders if o.status == "Ожидает оплаты"]
    paid_month_orders = [
        o for o in all_orders
        if o.status == "Оплачено"
        and (o.paid_date or o.created_date)
        and (o.paid_date or o.created_date).year == today.year
        and (o.paid_date or o.created_date).month == today.month
    ]
    active_orders = [o for o in all_orders if o.status in ("В работе", "Ожидает оплаты")][:8]
    waiting_sum = round(sum(max(0.0, o.client_total - o.advance_total) for o in waiting_orders), 2)
    paid_month_sum = round(sum(o.client_total for o in paid_month_orders), 2)

    # Склад (если модуль склада подключён)
    wh_total_sku = 0
    wh_sell_value = 0.0
    wh_reorder_parts = []
    if hasattr(models, "Part"):
        all_parts = db.query(models.Part).order_by(models.Part.name.asc()).all()
        wh_total_sku = len(all_parts)
        wh_sell_value = round(sum(max(p.quantity or 0.0, 0.0) * (p.sell_price or 0.0) for p in all_parts), 2)
        wh_reorder_parts = [p for p in all_parts if getattr(p, "needs_reorder", False)][:6]

    # Должники среди клиентов (если справочник клиентов подключён)
    debtor_clients = []
    if hasattr(models, "Client"):
        all_clients = db.query(models.Client).all()
        debtor_clients = sorted(
            [c for c in all_clients if getattr(c, "debt_total", 0.0) > 0],
            key=lambda x: x.debt_total,
            reverse=True,
        )[:6]

    max_abs_acc = max([1.0] + [abs(v) for v in balances.values()])
    account_rows = []
    for acc in models.ACCOUNTS:
        val = balances.get(acc, 0.0)
        account_rows.append({
            "name": acc,
            "value": val,
            "is_founder": acc in models.FOUNDER_ACCOUNTS,
            "pct": min(100, max(6, round((abs(val) / max_abs_acc) * 100))) if val != 0 else 0,
        })

    # ===== Расширения дашборда v3 (16.12.2026) =====
    # Строка «сегодня»
    orders_today = [o for o in all_orders if o.created_date == today]
    queued_orders = [o for o in all_orders if o.status == "Записан"]
    payments_today = []
    for o in all_orders:
        for p in o.payments:
            if p.pay_date == today:
                payments_today.append(p)
    payments_today_sum = round(sum((p.amount or 0.0) for p in payments_today), 2)
    closed_today = [
        o for o in all_orders
        if o.status == "Оплачено" and (o.paid_date or o.created_date) == today
    ]
    paid_month_avg = round(paid_month_sum / len(paid_month_orders), 2) if paid_month_orders else 0

    # График за 30 дней: 10 сегментов по 3 дня
    chart30_days = []
    _income30 = 0.0
    _expense30 = 0.0
    for seg in range(9, -1, -1):
        end_day = today - timedelta(days=seg * 3)
        start_day = end_day - timedelta(days=2)
        inc = round(
            sum(
                t.amount
                for t in all_txs
                if t.tx_date and start_day <= t.tx_date <= end_day
                and t.tx_type == "Приход" and t.category != "Перемещение ДДС"
            ),
            2,
        )
        exp = round(
            sum(
                t.amount
                for t in all_txs
                if t.tx_date and start_day <= t.tx_date <= end_day
                and t.tx_type == "Расход" and t.category != "Перемещение ДДС"
            ),
            2,
        )
        _income30 += inc
        _expense30 += exp
        chart30_days.append({
            "label": end_day.strftime("%d.%m"),
            "date_str": f"{start_day.strftime('%d.%m')}\u2013{end_day.strftime('%d.%m')}",
            "income": inc,
            "expense": exp,
            "is_today": seg == 0,
        })
    max_chart30 = max([1.0] + [max(d["income"], d["expense"]) for d in chart30_days])
    for d in chart30_days:
        d["inc_pct"] = max(4, round((d["income"] / max_chart30) * 100)) if d["income"] > 0 else 0
        d["exp_pct"] = max(4, round((d["expense"] / max_chart30) * 100)) if d["expense"] > 0 else 0
    chart30_income = round(_income30, 2)
    chart30_expense = round(_expense30, 2)
    chart30_net = round(_income30 - _expense30, 2)
    chart30_avg_day = round(_income30 / 30.0, 2)
    chart30_peak_label = max(chart30_days, key=lambda d: d["income"])["label"] if chart30_days else ""
    chart30_last3 = chart30_days[-3:]

    # Мини-канбан
    def _mini_card(o):
        return {
            "id": o.id,
            "car_model": o.car_model or "",
            "car_number": o.car_number or "",
            "client_name": o.client.name if o.client else "Частный клиент",
            "total": o.client_total,
            "remaining": round(max(0.0, o.client_total - o.advance_total), 2),
        }
    mini_board = {
        "record": [_mini_card(o) for o in queued_orders[:3]],
        "work": [_mini_card(o) for o in in_work_orders[:3]],
        "wait": [_mini_card(o) for o in waiting_orders[:3]],
    }
    record_sum = round(sum(o.client_total for o in queued_orders), 2)
    work_sum = round(sum(o.client_total for o in in_work_orders), 2)

    # Календарь месяца: записи (ЗН создан в статусе «Записан»/«В работе») и оплаты
    cal_marks = {}
    def _cal_mark(d, key):
        cell = cal_marks.setdefault(d, {})
        cell[key] = cell.get(key, 0) + 1
    for o in all_orders:
        if o.status == "Записан" and o.created_date:
            _cal_mark(o.created_date, "r")
        elif o.status == "В работе" and o.created_date:
            _cal_mark(o.created_date, "c")

        if o.status == "Оплачено" and (o.paid_date or o.created_date):
            _cal_mark(o.paid_date or o.created_date, "p")
    calendar_cells = []
    first_weekday = date(today.year, today.month, 1).weekday()
    for _ in range(first_weekday):
        calendar_cells.append({"d": None, "cls": "out", "r": 0, "c": 0, "p": 0})
    days_in_month = _calmod.monthrange(today.year, today.month)[1]
    for dnum in range(1, days_in_month + 1):
        d = date(today.year, today.month, dnum)
        marks = cal_marks.get(d, {})
        cls = "we" if d.weekday() >= 5 else ""
        if d == today:
            cls = "today"
        calendar_cells.append({"d": dnum, "cls": cls, "r": marks.get("r", 0), "c": marks.get("c", 0), "p": marks.get("p", 0)})
    while len(calendar_cells) % 7 != 0:
        calendar_cells.append({"d": None, "cls": "out", "r": 0, "c": 0, "p": 0})

    # Мастера: ЗН в работе по мастерам
    masters_load = []
    if hasattr(models, "Master"):
        all_masters = db.query(models.Master).filter(models.Master.is_active == True).all()  # noqa: E712
        in_work_by_master = {}
        for o in in_work_orders:
            if o.master_id:
                in_work_by_master.setdefault(o.master_id, []).append(o)
        max_m = max([1] + [len(v) for v in in_work_by_master.values()])
        for mst in all_masters:
            lst = in_work_by_master.get(mst.id, [])
            if not lst:
                continue
            masters_load.append({
                "name": mst.name,
                "cnt": len(lst),
                "sum": round(sum(o.client_total for o in lst), 2),
                "pct": min(100, max(8, round(len(lst) / max_m * 100))),
            })
        masters_load.sort(key=lambda x: x["cnt"], reverse=True)

    debt_total_sum = round(sum(c.debt_total for c in debtor_clients), 2)
    weather_snapshot = _weather_snapshot()

    # ===== Заметки (17.12.2026) =====
    try:
        notes_rows = (
            db.query(models.Note)
            .order_by(models.Note.pinned.desc(), models.Note.done.asc(), models.Note.created_at.desc())
            .limit(50)
            .all()
        )
        notes = [
            {
                "id": n.id,
                "text": n.text,
                "done": bool(n.done),
                "pinned": bool(n.pinned),
                "created_str": n.created_at.strftime("%H:%M %d.%m") if n.created_at else "",
            }
            for n in notes_rows
        ]
    except Exception:
        notes = []

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "page_title": "Центр управления",
            "active": "dashboard",
            "today_str": today.strftime("%d.%m.%Y"),
            "month_name": MONTH_MAP.get(today.month, ""),
            "total_business_balance": total_business_balance,
            "balances": balances,
            "account_rows": account_rows,
            "month_income": month_income,
            "month_expense": month_expense,
            "month_net": month_net,
            "chart_days": chart_days,
            "in_work_count": len(in_work_orders),
            "waiting_count": len(waiting_orders),
            "waiting_sum": waiting_sum,
            "paid_month_count": len(paid_month_orders),
            "paid_month_sum": paid_month_sum,
            "active_orders": active_orders,
            "wh_total_sku": wh_total_sku,
            "wh_sell_value": wh_sell_value,
            "wh_reorder_parts": wh_reorder_parts,
            "debtor_clients": debtor_clients,
            "orders_today_count": len(orders_today),
            "payments_today_sum": payments_today_sum,
            "payments_today_count": len(payments_today),
            "closed_today_count": len(closed_today),
            "queued_count": len(queued_orders),
            "queued_sum": record_sum,
            "work_sum": work_sum,
            "paid_month_avg": paid_month_avg,
            "chart30_days": chart30_days,
            "chart30_income": chart30_income,
            "chart30_expense": chart30_expense,
            "chart30_net": chart30_net,
            "chart30_avg_day": chart30_avg_day,
            "chart30_peak_label": chart30_peak_label,
            "chart30_last3": chart30_last3,
            "mini_board": mini_board,
            "board_sums": {"record": record_sum, "work": work_sum, "wait": waiting_sum},
            "calendar_cells": calendar_cells,
            "masters_load": masters_load,
            "debt_total_sum": debt_total_sum,
            "weather": weather_snapshot,
            "notes": notes,
        },
    )


@app.post("/api/orders/{order_id}/status")
async def api_update_order_status(order_id: int, body: dict, db: Session = Depends(get_db)):
    new_status = (body.get("status") or "").strip()
    if new_status not in models.ORDER_STATUSES:
        return {"ok": False, "error": "Неизвестный статус"}
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        return {"ok": False, "error": "Заказ-наряд не найден"}
    order.status = new_status
    if "sync_order_stock" in globals():
        sync_order_stock(db, order)
    sync_order_payment_tx(db, order)
    db.commit()
    return {
        "ok": True,
        "order_id": order.id,
        "status": order.status,
        "total": order.client_total,
    }


# ==================== ЗАМЕТКИ ДАШБОРДА ====================

def _notes_payload(db: Session):
    try:
        rows = (
            db.query(models.Note)
            .order_by(models.Note.pinned.desc(), models.Note.done.asc(), models.Note.created_at.desc())
            .limit(200)
            .all()
        )
    except Exception:
        return []
    return [
        {
            "id": n.id,
            "text": n.text,
            "done": bool(n.done),
            "pinned": bool(n.pinned),
            "created_str": n.created_at.strftime("%H:%M %d.%m") if n.created_at else "",
        }
        for n in rows
    ]


@app.get("/api/notes")
def api_notes_list(db: Session = Depends(get_db)):
    return {"ok": True, "notes": _notes_payload(db)}


@app.post("/api/notes")
async def api_notes_add(body: dict, db: Session = Depends(get_db)):
    text = (body.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "Текст заметки пустой"}
    if len(text) > 300:
        text = text[:300]
    db.add(models.Note(text=text))
    db.commit()
    return {"ok": True, "notes": _notes_payload(db)}


@app.post("/api/notes/{note_id}/toggle")
async def api_notes_toggle(note_id: int, db: Session = Depends(get_db)):
    note = db.query(models.Note).filter(models.Note.id == note_id).first()
    if not note:
        return {"ok": False, "error": "Заметка не найдена"}
    note.done = not note.done
    db.commit()
    return {"ok": True, "notes": _notes_payload(db)}


@app.post("/api/notes/{note_id}/pin")
async def api_notes_pin(note_id: int, db: Session = Depends(get_db)):
    note = db.query(models.Note).filter(models.Note.id == note_id).first()
    if not note:
        return {"ok": False, "error": "Заметка не найдена"}
    note.pinned = not note.pinned
    db.commit()
    return {"ok": True, "notes": _notes_payload(db)}


@app.delete("/api/notes/{note_id}")
async def api_notes_delete(note_id: int, db: Session = Depends(get_db)):
    note = db.query(models.Note).filter(models.Note.id == note_id).first()
    if not note:
        return {"ok": False, "error": "Заметка не найдена"}
    db.delete(note)
    db.commit()
    return {"ok": True, "notes": _notes_payload(db)}


@app.post("/api/notes/clear-done")
async def api_notes_clear_done(db: Session = Depends(get_db)):
    db.query(models.Note).filter(models.Note.done == True).delete(synchronize_session=False)  # noqa: E712
    db.commit()
    return {"ok": True, "notes": _notes_payload(db)}

# ==================== КЛИЕНТЫ И АВТОПАРК ====================

@app.get("/clients", response_class=HTMLResponse)
def clients_page(request: Request, q: Optional[str] = None, client_type: Optional[str] = None, error: Optional[str] = None, db: Session = Depends(get_db)):
    all_clients = db.query(models.Client).order_by(models.Client.id.desc()).all()
    q_clean = (q or "").strip().lower()
    filtered = []
    for c in all_clients:
        if client_type and c.client_type != client_type:
            continue
        if q_clean:
            cars_str = " ".join(f"{car.car_number} {car.car_model} {car.vin}" for car in c.cars)
            haystack = f"{c.name} {c.inn} {c.phone} {c.address} {cars_str}".lower()
            if q_clean not in haystack:
                continue
        filtered.append(c)

    return templates.TemplateResponse(
        request=request,
        name="clients.html",
        context={
            "page_title": "Клиенты и авто",
            "active": "clients",
            "clients": filtered,
            "client_types": models.CLIENT_TYPES,
            "current_type": client_type or "",
            "search_q": q or "",
            "error": error or "",
        },
    )


@app.post("/clients/add")
def add_client(
    client_type: str = Form("Физлицо"),
    name: str = Form(...),
    inn: str = Form(""),
    kpp: str = Form(""),
    ogrn: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    address: str = Form(""),
    bank_details: str = Form(""),
    notes: str = Form(""),
    car_number: str = Form(""),
    car_model: str = Form(""),
    vin: str = Form(""),
    car_year: str = Form(""),
    car_color: str = Form(""),
    db: Session = Depends(get_db),
):
    if name.strip():
        client = models.Client(
            client_type=client_type,
            name=name.strip(),
            inn=inn.strip(),
            kpp=kpp.strip(),
            ogrn=ogrn.strip(),
            phone=phone.strip(),
            email=email.strip(),
            address=address.strip(),
            bank_details=bank_details.strip(),
            notes=notes.strip(),
        )
        db.add(client)
        db.flush()
        client.edited_by = alisa_channel.device_author()
        if car_number.strip():
            db.add(models.ClientCar(
                client_id=client.id,
                car_number=car_number.strip().upper(),
                car_model=car_model.strip(),
                vin=vin.strip().upper(),
                year=car_year.strip(),
                color=car_color.strip(),
            ))
        db.commit()
    return RedirectResponse(url="/clients", status_code=303)


@app.post("/clients/{client_id}/edit")
def edit_client(
    client_id: int,
    client_type: str = Form("Физлицо"),
    name: str = Form(...),
    inn: str = Form(""),
    kpp: str = Form(""),
    ogrn: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    address: str = Form(""),
    bank_details: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    client = db.query(models.Client).filter(models.Client.id == client_id).first()
    if not client:
        return RedirectResponse(url="/clients", status_code=303)

    name_clean = name.strip()
    if not name_clean:
        error = "Укажите ФИО или наименование клиента"
        return RedirectResponse(url="/clients?error=" + urllib.parse.quote(error), status_code=303)
    if client_type not in models.CLIENT_TYPES:
        error = "Выберите корректный тип клиента"
        return RedirectResponse(url="/clients?error=" + urllib.parse.quote(error), status_code=303)

    inn_clean = inn.strip()
    if inn_clean:
        inn_owner = (
            db.query(models.Client)
            .filter(models.Client.id != client_id, models.Client.inn == inn_clean)
            .first()
        )
        if inn_owner:
            error = "Клиент с таким ИНН уже существует"
            return RedirectResponse(url="/clients?error=" + urllib.parse.quote(error), status_code=303)

    phone_clean = phone.strip()
    if phone_clean:
        normalized_phone = re.sub(r"\D", "", phone_clean)
        if normalized_phone:
            for other_client in db.query(models.Client).filter(models.Client.id != client_id).all():
                if re.sub(r"\D", "", other_client.phone or "") == normalized_phone:
                    error = "Клиент с таким телефоном уже существует"
                    return RedirectResponse(url="/clients?error=" + urllib.parse.quote(error), status_code=303)

    client.client_type = client_type
    client.name = name_clean
    client.inn = inn_clean
    client.kpp = kpp.strip()
    client.ogrn = ogrn.strip()
    client.phone = phone_clean
    client.email = email.strip()
    client.address = address.strip()
    client.bank_details = bank_details.strip()
    client.notes = notes.strip()
    client.edited_by = alisa_channel.device_author()
    db.commit()
    return RedirectResponse(url="/clients", status_code=303)


@app.post("/clients/{client_id}/cars/add")
def add_client_car(
    client_id: int,
    car_number: str = Form(...),
    car_model: str = Form(""),
    vin: str = Form(""),
    year: str = Form(""),
    color: str = Form(""),
    db: Session = Depends(get_db),
):
    client = db.query(models.Client).filter(models.Client.id == client_id).first()
    if client and car_number.strip():
        db.add(models.ClientCar(
            client_id=client.id,
            car_number=car_number.strip().upper(),
            car_model=car_model.strip(),
            vin=vin.strip().upper(),
            year=year.strip(),
            color=color.strip(),
        ))
        db.commit()
    return RedirectResponse(url="/clients", status_code=303)


@app.post("/clients/{client_id}/delete")
def delete_client(client_id: int, db: Session = Depends(get_db)):
    client = db.query(models.Client).filter(models.Client.id == client_id).first()
    if client:
        for o in client.orders:
            o.client_id = None
            o.car_id = None
        db.delete(client)
        db.commit()
    return RedirectResponse(url="/clients", status_code=303)


@app.get("/api/inn/{inn}")
def lookup_inn_api(inn: str):
    clean_inn = re.sub(r"\D", "", inn or "")
    if len(clean_inn) not in (10, 12):
        return {"ok": False, "error": "ИНН должен состоять из 10 цифр (ООО) или 12 цифр (ИП)"}

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://egrul.nalog.ru/index.html",
    }

    try:
        payload = urllib.parse.urlencode({
            "vyp3CaptchaToken": "",
            "page": "",
            "query": clean_inn,
            "region": "",
            "PreventChromeAutocomplete": "",
        }).encode("utf-8")

        req = urllib.request.Request(
            "https://egrul.nalog.ru/",
            data=payload,
            method="POST",
            headers={**headers, "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            init_data = json.loads(resp.read().decode("utf-8"))

        if init_data.get("captchaRequired"):
            return {"ok": False, "error": "ФНС временно запросила капчу, заполните вручную"}

        token = init_data.get("t")
        if not token:
            return {"ok": False, "error": "Не удалось получить ответ от сервиса ФНС"}

        rows = []
        for _ in range(5):
            res_req = urllib.request.Request(
                f"https://egrul.nalog.ru/search-result/{token}",
                method="GET",
                headers=headers,
            )
            with urllib.request.urlopen(res_req, timeout=10) as resp:
                res_data = json.loads(resp.read().decode("utf-8"))
            if res_data.get("status") == "wait":
                time.sleep(0.45)
                continue
            rows = res_data.get("rows") or []
            break

        if not rows:
            return {"ok": False, "error": f"Контрагент с ИНН {clean_inn} не найден в базе ФНС"}

        row = rows[0]
        kind = (row.get("k") or "").lower()
        is_ip = (len(clean_inn) == 12) or (kind == "fl")

        if is_ip:
            client_type = "ИП"
            raw_name = (row.get("n") or row.get("c") or "").strip()
            if raw_name and not raw_name.upper().startswith(("ИП ", "ИНДИВИДУАЛЬНЫЙ")):
                name = "ИП " + raw_name.title()
            else:
                name = raw_name
            kpp = ""
        else:
            client_type = "Юридическое лицо"
            short_name = (row.get("c") or "").strip()
            full_name = (row.get("n") or "").strip()
            name = short_name if short_name else full_name
            kpp = (row.get("p") or "").strip()

        ogrn = (row.get("o") or "").strip()
        address = (row.get("a") or "").strip()
        director = (row.get("g") or "").strip()

        return {
            "ok": True,
            "client_type": client_type,
            "name": name,
            "inn": clean_inn,
            "kpp": kpp,
            "ogrn": ogrn,
            "address": address,
            "notes": director,
        }
    except urllib.error.URLError:
        return {"ok": False, "error": "Нет подключения к интернету или сервер ФНС недоступен"}
    except Exception as e:
        return {"ok": False, "error": f"Ошибка поиска по ИНН: {e}"}


# ==================== СКЛАД ЗАПЧАСТЕЙ ====================

def _parse_float(val) -> float:
    if val is None:
        return 0.0
    s = str(val).strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
    s = re.sub(r"[^0-9.\-]", "", s)
    try:
        return float(s) if s else 0.0
    except ValueError:
        return 0.0


def _read_xlsx_rows(raw_bytes: bytes) -> List[List[str]]:
    rows_out: List[List[str]] = []
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.iter():
                if si.tag.endswith("}si"):
                    texts = [t.text or "" for t in si.iter() if t.tag.endswith("}t")]
                    shared_strings.append("".join(texts))

        sheet_files = sorted(
            name for name in zf.namelist()
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        if not sheet_files:
            return rows_out

        sh_root = ET.fromstring(zf.read(sheet_files[0]))
        for row_el in sh_root.iter():
            if not row_el.tag.endswith("}row"):
                continue
            row_map = {}
            max_col = -1
            for c_el in row_el:
                if not c_el.tag.endswith("}c"):
                    continue
                ref = c_el.attrib.get("r", "")
                col_letters = re.sub(r"[^A-Z]", "", ref.upper())
                col_idx = 0
                for ch in col_letters:
                    col_idx = col_idx * 26 + (ord(ch) - ord("A") + 1)
                col_idx = col_idx - 1 if col_idx > 0 else (max_col + 1)
                max_col = max(max_col, col_idx)

                cell_type = c_el.attrib.get("t", "")
                val_text = ""
                if cell_type == "inlineStr":
                    val_text = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t"))
                else:
                    v_el = next((ch for ch in c_el if ch.tag.endswith("}v")), None)
                    if v_el is not None and v_el.text is not None:
                        if cell_type == "s" and v_el.text.isdigit():
                            idx = int(v_el.text)
                            val_text = shared_strings[idx] if idx < len(shared_strings) else ""
                        else:
                            val_text = v_el.text
                row_map[col_idx] = val_text.strip()

            if max_col >= 0:
                rows_out.append([row_map.get(i, "") for i in range(max_col + 1)])
    return rows_out


def _warehouse_redirect(ret_mode: str = "", ret_q: str = "", ret_cat: str = "", msg: str = "", err: str = ""):
    """Редирект на склад с сохранением текущего режима списка (фильтр/поиск/категория)."""
    params = []
    if ret_mode.strip():
        params.append(("filter_mode", ret_mode.strip()))
    if ret_q.strip():
        params.append(("q", ret_q.strip()))
    if ret_cat.strip():
        params.append(("category", ret_cat.strip()))
    if msg:
        params.append(("msg", msg))
    if err:
        params.append(("err", err))
    url = "/warehouse" + (f"?{urlencode(params)}" if params else "")
    return RedirectResponse(url=url, status_code=303)


@app.get("/warehouse", response_class=HTMLResponse)
def warehouse_page(
    request: Request,
    q: Optional[str] = None,
    category: Optional[str] = None,
    filter_mode: Optional[str] = None,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
):
    all_parts = db.query(models.Part).order_by(models.Part.is_controlled.desc(), models.Part.name.asc()).all()

    total_sku = len(all_parts)
    in_stock_parts = [p for p in all_parts if (p.quantity or 0.0) > 0]
    out_of_stock_parts = [p for p in all_parts if (p.quantity or 0.0) <= 0]
    in_stock_count = len(in_stock_parts)
    out_of_stock_count = len(out_of_stock_parts)
    total_units = round(sum(p.quantity or 0.0 for p in in_stock_parts), 2)
    total_buy_value = round(sum((p.quantity or 0.0) * (p.buy_price or 0.0) for p in in_stock_parts), 2)
    total_sell_value = round(sum((p.quantity or 0.0) * (p.sell_price or 0.0) for p in in_stock_parts), 2)
    controlled_count = sum(1 for p in all_parts if p.is_controlled)
    reorder_count = sum(1 for p in all_parts if p.needs_reorder)
    purchase_count = sum(
        1
        for p in all_parts
        if (p.quantity or 0.0) <= 0
        or ((p.min_quantity or 0.0) > 0 and (p.quantity or 0.0) <= (p.min_quantity or 0.0))
    )

    today_date = date.today()
    month_start = date(today_date.year, today_date.month, 1)
    if today_date.month == 12:
        next_month = date(today_date.year + 1, 1, 1)
    else:
        next_month = date(today_date.year, today_date.month + 1, 1)
    month_writeoffs = db.query(models.StockMovement).filter(
        models.StockMovement.move_date >= month_start,
        models.StockMovement.move_date < next_month,
        models.StockMovement.move_type.in_(["Списание", "Расход (ЗН)"]),
    ).all()
    monthly_written_off = round(sum(m.quantity or 0.0 for m in month_writeoffs), 3)

    q_clean = (q or "").strip().lower()
    mode = filter_mode or ""
    if mode not in ("in_stock", "out_of_stock", "all", "controlled", "reorder", ""):
        mode = ""
    filtered = []
    for p in all_parts:
        if category and p.category != category:
            continue
        if mode == "in_stock" and (p.quantity or 0.0) <= 0:
            continue
        if mode == "out_of_stock" and (p.quantity or 0.0) > 0:
            continue
        if mode == "controlled" and not p.is_controlled:
            continue
        if mode == "reorder" and not p.needs_reorder:
            continue
        if q_clean:
            haystack = f"{p.internal_code} {p.sku} {p.name} {p.category} {p.last_invoice_number} {p.location}".lower()
            if q_clean not in haystack:
                continue
        filtered.append(p)

    movements = db.query(models.StockMovement).order_by(
        models.StockMovement.move_date.desc(), models.StockMovement.id.desc()
    ).limit(40).all()

    # Для кнопки "Оплатить в ДДС": сумма к оплате по каждой незакрытой позиции
    # (для импортных накладных — суммарная задолженность всей накладной)
    pay_info = {}
    receipt_groups = {}
    for _mv in movements:
        if _mv.move_type == "Приход" and not _mv.transaction_id:
            _m = re.search(r"warehouse_receipt_(\d+)", _mv.comment or "")
            if _m:
                receipt_groups.setdefault(_m.group(1), []).append(_mv)
            else:
                pay_info[_mv.id] = {
                    "amount": round((_mv.quantity or 0.0) * (_mv.buy_price or 0.0), 2),
                    "receipt": "",
                    "count": 1,
                }
    for _key, _lst in receipt_groups.items():
        _amt = round(sum((g.quantity or 0.0) * (g.buy_price or 0.0) for g in _lst), 2)
        for g in _lst:
            pay_info[g.id] = {"amount": _amt, "receipt": _key, "count": len(_lst)}

    parts_json = [
        {
            "id": p.id,
            "internal_code": p.internal_code or "",
            "sku": p.sku or "",
            "name": p.name,
            "category": p.category or "Запчасти",
            "unit": p.unit or "шт",
            "quantity": p.quantity or 0.0,
            "min_quantity": p.min_quantity or 0.0,
            "is_controlled": bool(p.is_controlled),
            "buy_price": p.buy_price or 0.0,
            "sell_price": p.sell_price or 0.0,
            "location": p.location or "",
            "last_supply_date": p.last_supply_date.isoformat() if p.last_supply_date else "",
            "last_invoice_number": p.last_invoice_number or "",
        }
        for p in all_parts
    ]

    return templates.TemplateResponse(
        request=request,
        name="warehouse.html",
        context={
            "page_title": "Склад запчастей",
            "active": "warehouse",
            "parts": filtered,
            "all_parts": all_parts,
            "parts_json": parts_json,
            "movements": movements,
            "pay_info": pay_info,
            "categories": models.PART_CATEGORIES,
            "accounts": models.ACCOUNTS,
            "current_category": category or "",
            "filter_mode": mode,
            "search_q": q or "",
            "total_sku": total_sku,
            "total_units": total_units,
            "total_buy_value": total_buy_value,
            "total_sell_value": total_sell_value,
            "controlled_count": controlled_count,
            "reorder_count": reorder_count,
            "purchase_count": purchase_count,
            "in_stock_count": in_stock_count,
            "out_of_stock_count": out_of_stock_count,
            "monthly_written_off": monthly_written_off,
            "today": date.today().isoformat(),
            "next_internal_code": generate_internal_code(db),
            "msg": msg,
            "err": err,
        },
    )


@app.post("/warehouse/receive")
def warehouse_receive(
    supply_date: date = Form(...),
    payment_method: str = Form("Безналичный расчет"),
    invoice_number: str = Form(""),
    supplier: str = Form(""),
    existing_part_id: Optional[str] = Form(None),
    internal_code: str = Form(""),
    sku: str = Form(""),
    name: str = Form(""),
    category: str = Form("Запчасти"),
    unit: str = Form("шт"),
    quantity: float = Form(...),
    buy_price: float = Form(0.0),
    sell_price: float = Form(0.0),
    min_quantity: float = Form(0.0),
    is_controlled: Optional[str] = Form(None),
    location: str = Form(""),
    record_dds: Optional[str] = Form(None),
    dds_account: str = Form("Расчетный счет"),
    comment: str = Form(""),
    ret_mode: str = Form(""),
    ret_q: str = Form(""),
    ret_cat: str = Form(""),
    db: Session = Depends(get_db),
):
    qty = round(float(quantity or 0.0), 3)
    if qty <= 0:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Количество прихода должно быть больше 0")

    part = None
    if existing_part_id and existing_part_id.isdigit():
        part = db.query(models.Part).filter(models.Part.id == int(existing_part_id)).first()

    if not part:
        clean_int = internal_code.strip().upper()
        clean_sku = sku.strip().upper()
        clean_name = name.strip()
        if clean_int:
            part = db.query(models.Part).filter(models.Part.internal_code == clean_int).first()
        if not part and clean_sku:
            part = db.query(models.Part).filter(models.Part.sku == clean_sku).first()
        if not part and clean_name:
            part = db.query(models.Part).filter(models.Part.name == clean_name).first()

    if not part:
        if not name.strip():
            return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Укажите наименование товара или выберите позицию из списка")
        final_int_code = internal_code.strip().upper() or generate_internal_code(db)
        part = models.Part(
            internal_code=final_int_code,
            sku=sku.strip().upper(),
            name=name.strip(),
            category=category.strip() or "Запчасти",
            unit=unit.strip() or "шт",
            quantity=0.0,
            min_quantity=round(float(min_quantity or 0.0), 3),
            is_controlled=(is_controlled == "1"),
            buy_price=round(float(buy_price or 0.0), 2),
            sell_price=round(float(sell_price or 0.0), 2),
            location=location.strip(),
        )
        db.add(part)
        db.flush()
    else:
        if internal_code.strip():
            part.internal_code = internal_code.strip().upper()
        elif not part.internal_code:
            part.internal_code = generate_internal_code(db)
        if sku.strip():
            part.sku = sku.strip().upper()
        if buy_price > 0:
            part.buy_price = round(float(buy_price), 2)
        if sell_price > 0:
            part.sell_price = round(float(sell_price), 2)
        if min_quantity > 0:
            part.min_quantity = round(float(min_quantity), 3)
        if is_controlled == "1":
            part.is_controlled = True
        if location.strip():
            part.location = location.strip()

    part.quantity = round((part.quantity or 0.0) + qty, 3)
    part.last_supply_date = supply_date
    if invoice_number.strip():
        part.last_invoice_number = invoice_number.strip()

    tx_id = None
    total_buy = round(qty * float(buy_price or part.buy_price or 0.0), 2)
    if record_dds == "1" and total_buy > 0:
        inv_part = f" (накл. № {invoice_number.strip()})" if invoice_number.strip() else ""
        sup_part = f" от {supplier.strip()}" if supplier.strip() else ""
        desc = f"Закупка на склад{inv_part}{sup_part}: {part.name} × {format_qty(qty)} {part.unit}"
        tx = models.Transaction(
            tx_date=supply_date,
            account=dds_account,
            tx_type="Расход",
            amount=total_buy,
            category="Запчасти",
            description=desc,
        )
        db.add(tx)
        db.flush()
        tx_id = tx.id

    db.add(models.StockMovement(
        part_id=part.id,
        move_date=supply_date,
        move_type="Приход",
        quantity=qty,
        buy_price=round(float(buy_price or part.buy_price or 0.0), 2),
        sell_price=round(float(sell_price or part.sell_price or 0.0), 2),
        payment_method=payment_method,
        invoice_number=invoice_number.strip(),
        supplier=supplier.strip(),
        transaction_id=tx_id,
        comment=comment.strip(),
    ))
    db.commit()
    return _warehouse_redirect(ret_mode, ret_q, ret_cat, msg=f"Приход оформлен: {part.name} (+{format_qty(qty)} {part.unit})")


@app.post("/warehouse/movement/pay")
def warehouse_movement_pay(
    movement_id: int = Form(...),
    dds_account: str = Form("Расчетный счет"),
    dds_date: str = Form(""),
    dds_category: str = Form("Запчасти"),
    dds_amount: Optional[float] = Form(None),
    ret_mode: str = Form(""),
    ret_q: str = Form(""),
    ret_cat: str = Form(""),
    db: Session = Depends(get_db),
):
    """Записать оплату закупки в ДДС и привязать операцию к приходам склада.

    Если приход из импортной накладной (warehouse_receipt_NNN) — оплачивается вся
    накладная одной операцией и привязывается ко всем её незакрытым позициям.
    Если введённая сумма отличается от суммы накладной — создаётся частичная
    оплата без привязки (позиции останутся неоплаченными).
    """
    mv = db.query(models.StockMovement).filter(models.StockMovement.id == movement_id).first()
    if not mv or mv.move_type != "Приход":
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Движение не найдено или не является приходом")
    if mv.transaction_id:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="По этой позиции оплата в ДДС уже записана")

    try:
        pay_date = date.fromisoformat(dds_date) if dds_date else mv.move_date
    except ValueError:
        pay_date = mv.move_date

    receipt_key = None
    m_ = re.search(r"warehouse_receipt_(\d+)", mv.comment or "")
    if m_:
        receipt_key = m_.group(1)

    if receipt_key:
        group = [
            g
            for g in db.query(models.StockMovement)
            .filter(models.StockMovement.move_type == "Приход")
            .filter(models.StockMovement.transaction_id.is_(None))
            .all()
            if re.search(rf"warehouse_receipt_{receipt_key}\b", g.comment or "")
        ]
    else:
        group = [mv]

    if not group:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Не удалось определить позиции для оплаты")
    group_total = round(sum((g.quantity or 0.0) * (g.buy_price or 0.0) for g in group), 2)
    if group_total <= 0:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Сумма закупки должна быть больше 0")

    amount = round(float(dds_amount) if dds_amount is not None else group_total, 2)
    if amount <= 0:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Сумма оплаты должна быть больше 0")
    full_payment = abs(amount - group_total) < 0.01

    if receipt_key:
        names = ", ".join(
            (g.part.name if g.part else "?") + f" × {format_qty(g.quantity)}"
            for g in group[:3]
        )
        if len(group) > 3:
            names += "…"
        partial = "" if full_payment else " (частичная оплата)"
        desc = f"Оплата накладной № {receipt_key} ({len(group)} поз.): {names}{partial}"
    else:
        inv_part = f" (накл. № {mv.invoice_number})" if (mv.invoice_number or "").strip() else ""
        sup_part = f" от {mv.supplier}" if (mv.supplier or "").strip() else ""
        partial = "" if full_payment else " (частичная оплата)"
        desc = f"Закупка на склад{inv_part}{sup_part}: {mv.part.name if mv.part else '?'} × {format_qty(mv.quantity)}{partial}"

    tx = models.Transaction(
        tx_date=pay_date,
        account=dds_account,
        tx_type="Расход",
        amount=amount,
        category=dds_category.strip() or "Запчасти",
        description=desc,
        edited_by="Склад",
    )
    db.add(tx)
    db.flush()
    if full_payment:
        for g in group:
            g.transaction_id = tx.id
    db.commit()
    msg = f"Оплата записана в ДДС: {format_rub(amount)} ({dds_account})"
    if not full_payment:
        msg += f". Частичная оплата: {format_rub(amount)} из {format_rub(group_total)} — остаток можно записать позже той же кнопкой"
    return _warehouse_redirect(ret_mode, ret_q, ret_cat, msg=msg)


@app.post("/warehouse/{part_id}/edit")
def warehouse_edit_part(
    part_id: int,
    internal_code: str = Form(""),
    sku: str = Form(""),
    name: str = Form(...),
    category: str = Form("Запчасти"),
    unit: str = Form("шт"),
    quantity: float = Form(0.0),
    min_quantity: float = Form(0.0),
    is_controlled: Optional[str] = Form(None),
    buy_price: float = Form(0.0),
    sell_price: float = Form(0.0),
    last_supply_date: str = Form(""),
    last_invoice_number: str = Form(""),
    location: str = Form(""),
    ret_mode: str = Form(""),
    ret_q: str = Form(""),
    ret_cat: str = Form(""),
    db: Session = Depends(get_db),
):
    part = db.query(models.Part).filter(models.Part.id == part_id).first()
    if not part:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Товар не найден")

    name_clean = name.strip()
    unit_clean = unit.strip()
    if not name_clean:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Укажите наименование товара")
    if not unit_clean:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Укажите единицу измерения")
    if category not in models.PART_CATEGORIES:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Выберите корректную категорию")
    if quantity < 0 or min_quantity < 0 or buy_price < 0 or sell_price < 0:
        return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Количество и цены не могут быть отрицательными")

    internal_clean = internal_code.strip().upper()
    sku_clean = sku.strip().upper()
    if internal_clean:
        duplicate_code = (
            db.query(models.Part)
            .filter(models.Part.id != part_id, models.Part.internal_code == internal_clean)
            .first()
        )
        if duplicate_code:
            return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Внутренний номер уже используется")
    if sku_clean:
        duplicate_sku = (
            db.query(models.Part)
            .filter(models.Part.id != part_id, models.Part.sku == sku_clean)
            .first()
        )
        if duplicate_sku:
            return _warehouse_redirect(ret_mode, ret_q, ret_cat, err="Артикул производителя уже используется")

    part.internal_code = internal_clean or part.internal_code or generate_internal_code(db)
    part.sku = sku_clean
    part.name = name_clean
    part.category = category
    part.unit = unit_clean
    part.quantity = round(float(quantity), 3)
    part.min_quantity = round(float(min_quantity), 3)
    part.is_controlled = (is_controlled == "1")
    part.buy_price = round(float(buy_price), 2)
    part.sell_price = round(float(sell_price), 2)
    parsed_d = parse_opt_date(last_supply_date)
    if parsed_d:
        part.last_supply_date = parsed_d
    elif not last_supply_date.strip():
        part.last_supply_date = None
    part.last_invoice_number = last_invoice_number.strip()
    part.location = location.strip()
    db.commit()
    return _warehouse_redirect(ret_mode, ret_q, ret_cat, msg="Изменения товара сохранены")


@app.post("/warehouse/{part_id}/toggle-control")
def warehouse_toggle_control(part_id: int, ret_mode: str = Form(""), ret_q: str = Form(""), ret_cat: str = Form(""), db: Session = Depends(get_db)):
    part = db.query(models.Part).filter(models.Part.id == part_id).first()
    if part:
        part.is_controlled = not bool(part.is_controlled)
        if part.is_controlled and (part.min_quantity or 0.0) <= 0:
            part.min_quantity = 1.0
        db.commit()
    return _warehouse_redirect(ret_mode, ret_q, ret_cat)


@app.post("/warehouse/{part_id}/writeoff")
def warehouse_writeoff(
    part_id: int,
    move_date: date = Form(...),
    quantity: float = Form(...),
    comment: str = Form(""),
    ret_mode: str = Form(""),
    ret_q: str = Form(""),
    ret_cat: str = Form(""),
    db: Session = Depends(get_db),
):
    part = db.query(models.Part).filter(models.Part.id == part_id).first()
    qty = round(float(quantity or 0.0), 3)
    if part and qty > 0:
        part.quantity = round((part.quantity or 0.0) - qty, 3)
        db.add(models.StockMovement(
            part_id=part.id,
            move_date=move_date,
            move_type="Списание",
            quantity=qty,
            buy_price=part.buy_price or 0.0,
            sell_price=part.sell_price or 0.0,
            comment=comment.strip() or "Ручное списание со склада",
        ))
        db.commit()
    return _warehouse_redirect(ret_mode, ret_q, ret_cat)


@app.post("/warehouse/{part_id}/delete")
def warehouse_delete_part(part_id: int, db: Session = Depends(get_db)):
    part = db.query(models.Part).filter(models.Part.id == part_id).first()
    if part:
        used_in_orders = db.query(models.OrderItem).filter(models.OrderItem.part_id == part.id).count()
        if used_in_orders > 0:
            return _warehouse_redirect(err="Нельзя удалить позицию, которая уже привязана к заказ-нарядам")
        db.query(models.StockMovement).filter(models.StockMovement.part_id == part.id).delete()
        db.delete(part)
        db.commit()
    return _warehouse_redirect()


@app.post("/warehouse/import")
async def warehouse_import(file: UploadFile = File(...), db: Session = Depends(get_db)):
    raw = await file.read()
    filename = (file.filename or "").lower()
    rows: List[List[str]] = []

    try:
        if filename.endswith(".xlsx"):
            rows = _read_xlsx_rows(raw)
        else:
            text_data = None
            for enc in ("utf-8-sig", "cp1251", "utf-8"):
                try:
                    text_data = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if text_data is None:
                return _warehouse_redirect(err="Не удалось прочитать кодировку файла")
            delim = ";" if text_data.count(";") >= text_data.count(",") else ","
            rows = list(csv.reader(io.StringIO(text_data), delimiter=delim))
    except Exception as e:
        return _warehouse_redirect(err=f"Ошибка чтения файла: {e}")

    if len(rows) < 2:
        return _warehouse_redirect(err="Файл пуст или не содержит строк данных")

    header = [c.strip().lower() for c in rows[0]]

    def find_col(keywords, default_idx):
        for idx, h in enumerate(header):
            if any(k in h for k in keywords):
                return idx
        return default_idx

    idx_int = find_col(["внутр", "код", "internal"], -1)
    idx_sku = find_col(["артикул", "sku", "номер"], 0)
    idx_name = find_col(["наимен", "назван", "товар", "запчаст"], 1)
    idx_qty = find_col(["колич", "остат", "кол-во", "qty"], 2)
    idx_buy = find_col(["закуп", "покуп", "себест", "вход"], 3)
    idx_sell = find_col(["продаж", "розниц", "цена"], 4)
    idx_min = find_col(["мин", "порог", "контрол"], -1)

    imported = 0
    for r in rows[1:]:
        if not r or len(r) <= idx_name:
            continue
        p_name = r[idx_name].strip()
        if not p_name:
            continue
        p_sku = r[idx_sku].strip().upper() if 0 <= idx_sku < len(r) else ""
        p_int = r[idx_int].strip().upper() if 0 <= idx_int < len(r) else ""
        p_qty = _parse_float(r[idx_qty]) if 0 <= idx_qty < len(r) else 0.0
        p_buy = _parse_float(r[idx_buy]) if 0 <= idx_buy < len(r) else 0.0
        p_sell = _parse_float(r[idx_sell]) if 0 <= idx_sell < len(r) else round(p_buy * 1.15, 2)
        p_min = _parse_float(r[idx_min]) if 0 <= idx_min < len(r) else 0.0

        existing = None
        if p_int:
            existing = db.query(models.Part).filter(models.Part.internal_code == p_int).first()
        if not existing and p_sku:
            existing = db.query(models.Part).filter(models.Part.sku == p_sku).first()
        if not existing:

            existing = db.query(models.Part).filter(models.Part.name == p_name).first()

        if existing:
            if p_int:
                existing.internal_code = p_int
            if p_sku:
                existing.sku = p_sku
            existing.quantity = round((existing.quantity or 0.0) + p_qty, 3)
            if p_buy > 0:
                existing.buy_price = p_buy
            if p_sell > 0:
                existing.sell_price = p_sell
            if p_min > 0:
                existing.min_quantity = p_min
                existing.is_controlled = True
        else:
            db.add(models.Part(
                internal_code=p_int or generate_internal_code(db),
                sku=p_sku,
                name=p_name,
                quantity=p_qty,
                buy_price=p_buy,
                sell_price=p_sell,
                min_quantity=p_min,
                is_controlled=(p_min > 0),
                last_supply_date=date.today(),
            ))
            db.flush()
        imported += 1

    db.commit()
    return _warehouse_redirect(msg=f"Импортировано позиций: {imported}")


@app.get("/warehouse/inventory", response_class=HTMLResponse)
def warehouse_inventory_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
):
    parts = db.query(models.Part).order_by(models.Part.name.asc()).all()
    rows = [
        {
            "id": p.id,
            "internal_code": p.internal_code or "",
            "sku": p.sku or "",
            "name": p.name,
            "category": p.category or "Запчасти",
            "unit": p.unit or "шт",
            "quantity": round(p.quantity or 0.0, 3),
            "buy_price": p.buy_price or 0.0,
        }
        for p in parts
    ]
    return templates.TemplateResponse(
        request=request,
        name="inventory.html",
        context={
            "page_title": "Инвентаризация склада",
            "active": "warehouse",
            "rows": rows,
            "parts_count": len(rows),
            "total_units": round(sum(r["quantity"] for r in rows if r["quantity"] > 0), 2),
            "total_buy_value": round(sum(r["quantity"] * r["buy_price"] for r in rows if r["quantity"] > 0), 2),
            "inv_date_str": date.today().strftime("%d.%m.%Y"),
            "msg": msg,
            "err": err,
        },
    )


@app.post("/warehouse/inventory/apply")
async def warehouse_inventory_apply(request: Request, db: Session = Depends(get_db)):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    items = payload.get("items") or []
    applied = 0
    deleted = 0
    kept_by_orders: List[str] = []
    written_off = 0.0
    added = 0.0
    sum_writeoff = 0.0
    sum_added = 0.0
    errors: List[str] = []
    today = date.today()
    for it in items:
        try:
            pid = int(it.get("id"))
            fact = round(float(it.get("fact") or 0.0), 3)
        except (TypeError, ValueError):
            continue
        part = db.query(models.Part).filter(models.Part.id == pid).first()
        if not part:
            errors.append(f"Позиция #{pid} не найдена")
            continue
        if fact < 0:
            errors.append(f"{part.name}: фактическое количество не может быть отрицательным")
            continue
        old_qty = round(part.quantity or 0.0, 3)
        diff = round(fact - old_qty, 3)
        if fact == 0.0:
            if old_qty <= 0.0:
                continue
            used_in_orders = db.query(models.OrderItem).filter(models.OrderItem.part_id == part.id).count()
            if used_in_orders > 0:
                kept_by_orders.append(part.name)
                part.quantity = 0.0
                written_off += old_qty
                sum_writeoff += old_qty * (part.buy_price or 0.0)
                db.add(models.StockMovement(
                    part_id=part.id,
                    move_date=today,
                    move_type="Списание",
                    quantity=old_qty,
                    buy_price=part.buy_price or 0.0,
                    sell_price=part.sell_price or 0.0,
                    comment=f"Инвентаризация {today.strftime('%d.%m.%Y')}: обнулена (учёт {format_qty(old_qty)} → 0), осталась в базе — привязана к заказ-нарядам",
                ))
                applied += 1
            else:
                db.query(models.StockMovement).filter(models.StockMovement.part_id == part.id).delete()
                db.delete(part)
                deleted += 1
                written_off += old_qty
                sum_writeoff += old_qty * (part.buy_price or 0.0)
            continue
        if abs(diff) < 0.0005:
            continue
        part.quantity = fact
        if diff < 0:
            move_type = "Списание"
            qty = -diff
            comment = f"Инвентаризация {today.strftime('%d.%m.%Y')}: недостача (учёт {format_qty(old_qty)} → факт {format_qty(fact)})"
            written_off += qty
            sum_writeoff += qty * (part.buy_price or 0.0)
        else:
            move_type = "Приход"
            qty = diff
            comment = f"Инвентаризация {today.strftime('%d.%m.%Y')}: излишек (учёт {format_qty(old_qty)} → факт {format_qty(fact)})"
            added += qty
            sum_added += qty * (part.buy_price or 0.0)
        db.add(models.StockMovement(
            part_id=part.id,
            move_date=today,
            move_type=move_type,
            quantity=qty,
            buy_price=part.buy_price or 0.0,
            sell_price=part.sell_price or 0.0,
            comment=comment,
        ))
        applied += 1
    db.commit()
    return {
        "ok": True,
        "applied": applied,
        "deleted": deleted,
        "kept_by_orders": kept_by_orders[:10],
        "written_off": round(written_off, 3),
        "added": round(added, 3),
        "sum_writeoff": round(sum_writeoff, 2),
        "sum_added": round(sum_added, 2),
        "errors": errors[:10],
    }


@app.get("/warehouse/print", response_class=HTMLResponse)
def warehouse_print(request: Request, mode: str = "all", db: Session = Depends(get_db)):
    all_parts = db.query(models.Part).order_by(models.Part.internal_code.asc(), models.Part.name.asc()).all()
    if mode == "controlled":
        parts = [p for p in all_parts if p.is_controlled]
        title_suffix = "Контролируемые позиции"
    elif mode == "reorder":
        parts = [p for p in all_parts if p.needs_reorder]
        title_suffix = "Позиции к заказу (дефицит)"
    elif mode == "in_stock":
        parts = [p for p in all_parts if (p.quantity or 0.0) > 0]
        title_suffix = "Только позиции в наличии"
    elif mode == "out_of_stock":
        parts = [p for p in all_parts if (p.quantity or 0.0) <= 0]
        title_suffix = "Закончившиеся позиции"
    else:
        parts = all_parts
        title_suffix = "Полная ведомость остатков"

    return templates.TemplateResponse(
        request=request,
        name="print_warehouse.html",
        context={
            "parts": parts,
            "title_suffix": title_suffix,
            "today_str": date.today().strftime("%d.%m.%Y"),
        },
    )




# ==================== СКЛАД 2.0: НОМЕНКЛАТУРА С ПАРТИЯМИ (добавлено 25.12.2026) ====================

WH2_PER_PAGE = 100


def _part2_redirect(msg: str = "", err: str = "") -> RedirectResponse:
    params = {}
    if msg:
        params["msg"] = msg
    if err:
        params["err"] = err
    qs = urlencode(params)
    return RedirectResponse("/warehouse2" + (("?" + qs) if qs else ""), status_code=303)


def _part2_user(request: Request) -> str:
    user = getattr(request.state, "user", None)
    return (user.username or "") if user else ""


def _part2_stock_map(db: Session, ids) -> dict:
    ids = list(ids or [])
    if not ids:
        return {}
    rows = (
        db.query(models.Part2Lot.part_id, func.sum(models.Part2Lot.qty))
        .filter(models.Part2Lot.part_id.in_(ids))
        .group_by(models.Part2Lot.part_id)
        .all()
    )
    return {r[0]: round(r[1] or 0.0, 3) for r in rows}


def _generate_part2_code(db: Session) -> str:
    existing = {(r[0] or "").strip().upper() for r in db.query(models.Part2.internal_code).all() if r[0]}
    num = db.query(models.Part2).count() + 1
    while True:
        candidate = f"ГЗ-{20000 + num:05d}"
        if candidate not in existing:
            return candidate
        num += 1


@app.get("/warehouse2", response_class=HTMLResponse)
def warehouse2_page(
    request: Request,
    q: str = "",
    category: str = "",
    filter_mode: str = "",
    page: int = 1,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
):
    q_clean = (q or "").strip().lower()
    mode = filter_mode if filter_mode in ("in_stock", "out_of_stock", "all", "") else ""

    base_q = db.query(models.Part2)
    if category:
        base_q = base_q.filter(models.Part2.category == category)
    if q_clean:
        like = f"%{q_clean}%"
        base_q = base_q.filter(
            (func.lower(models.Part2.name).like(like))
            | (func.lower(func.ifnull(models.Part2.article, "")).like(like))
            | (func.lower(func.ifnull(models.Part2.internal_code, "")).like(like))
        )
    if mode == "in_stock":
        base_q = base_q.filter(
            models.Part2.id.in_(
                db.query(models.Part2Lot.part_id)
                .group_by(models.Part2Lot.part_id)
                .having(func.sum(models.Part2Lot.qty) > 0.0001)
            )
        )
    elif mode == "out_of_stock":
        base_q = base_q.filter(
            ~models.Part2.id.in_(
                db.query(models.Part2Lot.part_id)
                .group_by(models.Part2Lot.part_id)
                .having(func.sum(models.Part2Lot.qty) > 0.0001)
            )
        )

    total_count = base_q.count()
    pages = max(1, (total_count + WH2_PER_PAGE - 1) // WH2_PER_PAGE)
    page = min(max(1, page), pages)
    rows = (
        base_q.order_by(models.Part2.name.asc())
        .offset((page - 1) * WH2_PER_PAGE)
        .limit(WH2_PER_PAGE)
        .all()
    )
    stock_map = _part2_stock_map(db, [p.id for p in rows])

    # Сводка по отфильтрованной выборке (по всем карточкам, не только странице)
    all_ids = [r[0] for r in base_q.with_entities(models.Part2.id).all()]
    full_stock = _part2_stock_map(db, all_ids)
    in_stock_count = sum(1 for v in full_stock.values() if v > 0.0001)
    total_units = round(sum(v for v in full_stock.values() if v > 0), 2)

    return templates.TemplateResponse(
        request=request,
        name="warehouse2.html",
        context={
            "page_title": "Склад 2.0",
            "active": "warehouse2",
            "parts": rows,
            "stock_map": stock_map,
            "categories": models.PART2_CATEGORIES,
            "current_category": category or "",
            "filter_mode": mode,
            "search_q": q or "",
            "page": page,
            "pages": pages,
            "total_count": total_count,
            "in_stock_count": in_stock_count,
            "total_units": total_units,
            "today": date.today().isoformat(),
            "msg": msg,
            "err": err,
        },
    )


@app.get("/warehouse2/api/parts/{part_id}/lots")
def warehouse2_api_lots(part_id: int, db: Session = Depends(get_db)):
    part = db.query(models.Part2).filter(models.Part2.id == part_id).first()
    if not part:
        return {"ok": False, "error": "Карточка не найдена"}
    lots = (
        db.query(models.Part2Lot)
        .filter(models.Part2Lot.part_id == part_id)
        .order_by(models.Part2Lot.created_at.asc(), models.Part2Lot.id.asc())
        .all()
    )
    return {
        "ok": True,
        "part": {
            "id": part.id,
            "internal_code": part.internal_code or "",
            "article": part.article or "",
            "name": part.name,
            "unit": part.unit or "шт",
            "buy_price": part.buy_price or 0.0,
            "sell_price": part.sell_price or 0.0,
            "category": part.category or "",
            "min_qty": part.min_qty or 0.0,
            "note": part.note or "",
            "ref_stock": part.ref_stock or 0.0,
        },
        "stock": round(sum((l.qty or 0.0) for l in lots), 3),
        "lots": [
            {
                "id": l.id,
                "qty": l.qty or 0.0,
                "buy_price": l.buy_price or 0.0,
                "sell_price": l.sell_price or 0.0,
                "source": l.source or "",
                "source_ref": l.source_ref or "",
                "created_at": l.created_at or "",
            }
            for l in lots
        ],
    }


@app.post("/warehouse2/api/parts")
def warehouse2_api_part_create(
    request: Request,
    name: str = Form(""),
    article: str = Form(""),
    unit: str = Form("шт"),
    category: str = Form("Запчасти"),
    buy_price: str = Form(""),
    sell_price: str = Form(""),
    min_qty: str = Form("0"),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    p_name = (name or "").strip()
    if not p_name:
        return {"ok": False, "error": "Укажите наименование"}
    part = models.Part2(
        internal_code=_generate_part2_code(db),
        article=(article or "").strip(),
        name=p_name,
        category=(category or "Запчасти").strip() or "Запчасти",
        unit=(unit or "шт").strip() or "шт",
        buy_price=_parse_float(buy_price),
        sell_price=_parse_float(sell_price),
        min_qty=_parse_float(min_qty),
        note=(note or "").strip(),
        active=1,
        created_at=datetime.now().strftime("%d.%m.%Y %H:%M"),
        edited_by=_part2_user(request),
    )
    db.add(part)
    db.commit()
    return {"ok": True, "id": part.id, "internal_code": part.internal_code}


@app.post("/warehouse2/api/parts/{part_id}")
def warehouse2_api_part_edit(
    request: Request,
    part_id: int,
    name: str = Form(""),
    article: str = Form(""),
    unit: str = Form("шт"),
    category: str = Form("Запчасти"),
    buy_price: str = Form(""),
    sell_price: str = Form(""),
    min_qty: str = Form("0"),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    part = db.query(models.Part2).filter(models.Part2.id == part_id).first()
    if not part:
        return {"ok": False, "error": "Карточка не найдена"}
    p_name = (name or "").strip()
    if not p_name:
        return {"ok": False, "error": "Укажите наименование"}
    part.name = p_name
    part.article = (article or "").strip()
    part.unit = (unit or "шт").strip() or "шт"
    part.category = (category or "Запчасти").strip() or "Запчасти"
    part.buy_price = _parse_float(buy_price)
    part.sell_price = _parse_float(sell_price)
    part.min_qty = _parse_float(min_qty)
    part.note = (note or "").strip()
    part.edited_by = _part2_user(request)
    db.commit()
    return {"ok": True, "id": part.id}


@app.post("/warehouse2/api/parts/{part_id}/delete")
def warehouse2_api_part_delete(part_id: int, db: Session = Depends(get_db)):
    part = db.query(models.Part2).filter(models.Part2.id == part_id).first()
    if not part:
        return {"ok": False, "error": "Карточка не найдена"}
    name = part.name
    db.delete(part)
    db.commit()
    return {"ok": True, "message": f"Карточка «{name}» удалена"}


@app.post("/warehouse2/api/parts/{part_id}/lots")
def warehouse2_api_lot_add(
    request: Request,
    part_id: int,
    qty: str = Form(""),
    buy_price: str = Form(""),
    sell_price: str = Form(""),
    source_ref: str = Form(""),
    lot_date: str = Form(""),
    db: Session = Depends(get_db),
):
    part = db.query(models.Part2).filter(models.Part2.id == part_id).first()
    if not part:
        return {"ok": False, "error": "Карточка не найдена"}
    q = _parse_float(qty)
    if q == 0:
        return {"ok": False, "error": "Количество партии не должно быть нулевым"}
    lot = models.Part2Lot(
        part_id=part.id,
        qty=round(q, 3),
        buy_price=_parse_float(buy_price) if buy_price.strip() else (part.buy_price or 0.0),
        sell_price=_parse_float(sell_price) if sell_price.strip() else (part.sell_price or 0.0),
        source="receipt",
        source_ref=(source_ref or "").strip(),
        created_at=lot_date.strip() or date.today().isoformat(),
        edited_by=_part2_user(request),
    )
    db.add(lot)
    db.commit()
    return {"ok": True, "id": lot.id}


@app.post("/warehouse2/api/lots/{lot_id}")
def warehouse2_api_lot_edit(
    request: Request,
    lot_id: int,
    qty: str = Form(""),
    buy_price: str = Form(""),
    sell_price: str = Form(""),
    source_ref: str = Form(""),
    lot_date: str = Form(""),
    db: Session = Depends(get_db),
):
    lot = db.query(models.Part2Lot).filter(models.Part2Lot.id == lot_id).first()
    if not lot:
        return {"ok": False, "error": "Партия не найдена"}
    q = _parse_float(qty)
    if q == 0:
        return {"ok": False, "error": "Количество партии не должно быть нулевым"}
    lot.qty = round(q, 3)
    lot.buy_price = _parse_float(buy_price) if buy_price.strip() else (lot.buy_price or 0.0)
    lot.sell_price = _parse_float(sell_price) if sell_price.strip() else (lot.sell_price or 0.0)
    lot.source_ref = (source_ref or "").strip()
    if lot_date.strip():
        lot.created_at = lot_date.strip()
    lot.edited_by = _part2_user(request)
    db.commit()
    return {"ok": True, "id": lot.id}


@app.post("/warehouse2/api/lots/{lot_id}/delete")
def warehouse2_api_lot_delete(lot_id: int, db: Session = Depends(get_db)):
    lot = db.query(models.Part2Lot).filter(models.Part2Lot.id == lot_id).first()
    if not lot:
        return {"ok": False, "error": "Партия не найдена"}
    db.delete(lot)
    db.commit()
    return {"ok": True}


@app.get("/warehouse2/inventory", response_class=HTMLResponse)
def warehouse2_inventory(
    request: Request,
    q: str = "",
    category: str = "",
    page: int = 1,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
):
    q_clean = (q or "").strip().lower()
    base_q = db.query(models.Part2)
    if category:
        base_q = base_q.filter(models.Part2.category == category)
    if q_clean:
        like = f"%{q_clean}%"
        base_q = base_q.filter(
            (func.lower(models.Part2.name).like(like))
            | (func.lower(func.ifnull(models.Part2.article, "")).like(like))
            | (func.lower(func.ifnull(models.Part2.internal_code, "")).like(like))
        )
    total_count = base_q.count()
    pages = max(1, (total_count + WH2_PER_PAGE - 1) // WH2_PER_PAGE)
    page = min(max(1, page), pages)
    rows = (
        base_q.order_by(models.Part2.name.asc())
        .offset((page - 1) * WH2_PER_PAGE)
        .limit(WH2_PER_PAGE)
        .all()
    )
    stock_map = _part2_stock_map(db, [p.id for p in rows])
    return templates.TemplateResponse(
        request=request,
        name="warehouse2_inventory.html",
        context={
            "page_title": "Инвентаризация — Склад 2.0",
            "active": "warehouse2",
            "parts": rows,
            "stock_map": stock_map,
            "categories": models.PART2_CATEGORIES,
            "current_category": category or "",
            "search_q": q or "",
            "page": page,
            "pages": pages,
            "total_count": total_count,
            "msg": msg,
            "err": err,
        },
    )


@app.post("/warehouse2/inventory/apply")
def warehouse2_inventory_apply(
    request: Request,
    payload: str = Form(""),
    db: Session = Depends(get_db),
):
    try:
        items = json.loads(payload or "[]")
    except Exception:
        return _part2_redirect(err="Не удалось прочитать данные инвентаризации")
    if not isinstance(items, list):
        return _part2_redirect(err="Некорректный формат данных инвентаризации")
    author = _part2_user(request) or "Инвентаризация"
    applied = []
    for it in items:
        try:
            pid = int(it.get("id", 0))
            fact = round(float(it.get("fact", 0)), 3)
        except Exception:
            continue
        if not pid:
            continue
        part = db.query(models.Part2).filter(models.Part2.id == pid).first()
        if not part:
            continue
        current = round(sum((l.qty or 0.0) for l in part.lots), 3)
        delta = round(fact - current, 3)
        if abs(delta) < 0.0001:
            continue
        db.add(
            models.Part2Lot(
                part_id=part.id,
                qty=delta,
                buy_price=part.buy_price or 0.0,
                sell_price=part.sell_price or 0.0,
                source="inventory",
                source_ref=f"Инвентаризация {date.today().isoformat()}",
                created_at=date.today().isoformat(),
                edited_by=author,
            )
        )
        applied.append(part.name)
    db.commit()
    word = "позиций" if len(applied) != 1 else "позиция"
    return _part2_redirect(msg=f"Инвентаризация проведена: скорректировано {len(applied)} {word}")


# ---------- ПЕЧАТЬ ОСТАТКОВ И СПИСОК ЗАКУПКИ (склад 2.0, добавлено 26.12.2026) ----------

def _wh2_print_parts(db: Session, q: str, category: str, filter_mode: str):
    """Собирает позиции склада 2.0 для печати остатков (без пагинации)."""
    q_clean = (q or "").strip().lower()
    mode = filter_mode if filter_mode in ("in_stock", "out_of_stock", "all", "") else ""
    base_q = db.query(models.Part2)
    if category:
        base_q = base_q.filter(models.Part2.category == category)
    if q_clean:
        like = f"%{q_clean}%"
        base_q = base_q.filter(
            (func.lower(models.Part2.name).like(like))
            | (func.lower(func.ifnull(models.Part2.article, "")).like(like))
            | (func.lower(func.ifnull(models.Part2.internal_code, "")).like(like))
        )
    if mode == "in_stock":
        base_q = base_q.filter(
            models.Part2.id.in_(
                db.query(models.Part2Lot.part_id)
                .group_by(models.Part2Lot.part_id)
                .having(func.sum(models.Part2Lot.qty) > 0.0001)
            )
        )
    elif mode == "out_of_stock":
        base_q = base_q.filter(
            ~models.Part2.id.in_(
                db.query(models.Part2Lot.part_id)
                .group_by(models.Part2Lot.part_id)
                .having(func.sum(models.Part2Lot.qty) > 0.0001)
            )
        )
    rows = base_q.order_by(models.Part2.category.asc(), models.Part2.name.asc()).all()
    stock_map = _part2_stock_map(db, [p.id for p in rows])
    # Группировка по категориям со сквозной нумерацией
    groups = []
    current_cat, items = None, []
    num = 0
    for p in rows:
        if p.category != current_cat:
            current_cat = p.category or "Прочее"
            items = []
            groups.append((current_cat, items))
        num += 1
        items.append({"num": num, "part": p, "stock": stock_map.get(p.id, 0.0)})
    return groups, len(rows), mode, q_clean


@app.get("/warehouse2/print", response_class=HTMLResponse)
def wh2_print_stock_preview(
    request: Request,
    q: str = "",
    category: str = "",
    filter_mode: str = "",
    db: Session = Depends(get_db),
):
    from fastapi.responses import HTMLResponse as _HResp
    groups, total, mode, q_clean = _wh2_print_parts(db, q, category, filter_mode)
    mode_desc = {"": "все позиции", "in_stock": "только в наличии", "out_of_stock": "только без остатка", "all": "все позиции"}.get(mode, "все позиции")
    cat_desc = f", категория: {category}" if category else ""
    q_desc = f", поиск: «{q_clean}»" if q_clean else ""
    html_out = templates.env.get_template("wh2_print_stock.html").render(
        today=date.today().strftime("%d.%m.%Y"),
        total=total,
        filters_desc=mode_desc + cat_desc + q_desc,
        groups=groups,
    )
    return _HResp(html_out)


@app.post("/warehouse2/print/service")
def wh2_print_stock_service(
    q: str = Form(""),
    category: str = Form(""),
    filter_mode: str = Form(""),
    db: Session = Depends(get_db),
):
    """Печатает остатки склада 2.0 в очередь печати (комп сервиса)."""
    from app import print_service
    from app.integrations import html_to_pdf_bytes

    groups, total, mode, q_clean = _wh2_print_parts(db, q, category, filter_mode)
    mode_desc = {"": "все позиции", "in_stock": "только в наличии", "out_of_stock": "только без остатка", "all": "все позиции"}.get(mode, "все позиции")
    cat_desc = f", категория: {category}" if category else ""
    q_desc = f", поиск: «{q_clean}»" if q_clean else ""
    html_str = templates.env.get_template("wh2_print_stock.html").render(
        today=date.today().strftime("%d.%m.%Y"),
        total=total,
        filters_desc=mode_desc + cat_desc + q_desc,
        groups=groups,
    )
    pdf_bytes = html_to_pdf_bytes(html_str)
    if not pdf_bytes:
        return {"ok": False, "error": "Не удалось сформировать PDF: на этом компьютере не найден браузер (Edge, Chrome или Яндекс.Браузер). Установите любой из них или укажите путь в integrations_config.json — ключ pdf_browser_path"}
    fname = f"Ostatki_sklada2_{date.today():%d%m%Y}.pdf"
    queued = print_service.queue_to_disk(pdf_bytes, doc_title=fname)
    if queued.get("ok"):
        return {"ok": True, "message": f"{fname} → очередь печати на Диске ({total} позиций) — напечатается на компе сервиса", "printer": "print_queue"}
    return {"ok": False, "error": queued.get("error", "Ошибка очереди печати")}


@app.get("/warehouse2/api/understock")
def warehouse2_api_understock(db: Session = Depends(get_db)):
    """Позиции, где остаток ниже минимального (для автоподбора в закупку)."""
    lots = (
        db.query(models.Part2Lot.part_id, func.sum(models.Part2Lot.qty))
        .group_by(models.Part2Lot.part_id)
        .all()
    )
    stock_by_part = {r[0]: round(r[1] or 0.0, 3) for r in lots}
    out = []
    for p in (
        db.query(models.Part2)
        .filter(models.Part2.min_qty > 0)
        .order_by(models.Part2.category.asc(), models.Part2.name.asc())
        .all()
    ):
        st = stock_by_part.get(p.id, 0.0)
        if st < (p.min_qty or 0) - 0.0001:
            out.append(
                {
                    "id": p.id,
                    "internal_code": p.internal_code or "",
                    "article": p.article or "",
                    "name": p.name,
                    "unit": p.unit or "шт",
                    "stock": st,
                    "min_qty": p.min_qty or 0.0,
                    "suggest": round(max(0.0, (p.min_qty or 0) - st), 3),
                }
            )
    return {"ok": True, "items": out}


@app.get("/warehouse2/purchase", response_class=HTMLResponse)
def warehouse2_purchase_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
):
    return templates.TemplateResponse(
        request=request,
        name="warehouse2_purchase.html",
        context={
            "page_title": "Закупка — Склад 2.0",
            "active": "warehouse2",
            "today": date.today().isoformat(),
            "msg": msg,
            "err": err,
        },
    )


def _wh2_purchase_items(db: Session, payload: str):
    """Разбирает payload закупки [{'id':..,'qty':..}] → список карточек с количеством."""
    try:
        items = json.loads(payload or "[]")
    except Exception:
        return None
    if not isinstance(items, list):
        return None
    out = []
    num = 0
    for it in items:
        try:
            pid = int(it.get("id", 0))
            qty = round(float(it.get("qty", 0)), 3)
        except Exception:
            continue
        if not pid or qty <= 0:
            continue
        part = db.query(models.Part2).filter(models.Part2.id == pid).first()
        if not part:
            continue
        num += 1
        out.append({"num": num, "part": part, "qty": qty})
    return out


@app.post("/warehouse2/purchase/print", response_class=HTMLResponse)
def wh2_purchase_print_preview(
    request: Request,
    payload: str = Form(""),
    db: Session = Depends(get_db),
):
    from fastapi.responses import HTMLResponse as _HResp
    items = _wh2_purchase_items(db, payload)
    if items is None:
        return _HResp("<h3>Некорректные данные списка закупки. Вернитесь назад и повторите.</h3>", status_code=400)
    if not items:
        return _HResp("<h3>Список закупки пуст. Добавьте позиции на странице закупки.</h3>")
    html_out = templates.env.get_template("wh2_print_purchase.html").render(
        today=date.today().strftime("%d.%m.%Y"),
        items=items,
        total_count=len(items),
    )
    return _HResp(html_out)


@app.post("/warehouse2/purchase/print/service")
def wh2_purchase_print_service(
    payload: str = Form(""),
    db: Session = Depends(get_db),
):
    """Печатает список закупки в очередь печати (комп сервиса)."""
    from app import print_service
    from app.integrations import html_to_pdf_bytes

    items = _wh2_purchase_items(db, payload)
    if items is None:
        return {"ok": False, "error": "Некорректные данные списка закупки"}
    if not items:
        return {"ok": False, "error": "Список закупки пуст — добавьте позиции"}
    html_str = templates.env.get_template("wh2_print_purchase.html").render(
        today=date.today().strftime("%d.%m.%Y"),
        items=items,
        total_count=len(items),
    )
    pdf_bytes = html_to_pdf_bytes(html_str)
    if not pdf_bytes:
        return {"ok": False, "error": "Не удалось сформировать PDF: на этом компьютере не найден браузер (Edge, Chrome или Яндекс.Браузер). Установите любой из них или укажите путь в integrations_config.json — ключ pdf_browser_path"}
    fname = f"Zakupka_sklada2_{date.today():%d%m%Y}.pdf"
    queued = print_service.queue_to_disk(pdf_bytes, doc_title=fname)
    if queued.get("ok"):
        return {"ok": True, "message": f"{fname} → очередь печати на Диске ({len(items)} позиций) — напечатается на компе сервиса", "printer": "print_queue"}
    return {"ok": False, "error": queued.get("error", "Ошибка очереди печати")}

# ==================== конец блока СКЛАД 2.0 ====================

# ==================== СПРАВОЧНИК: НОМЕНКЛАТУРА И ПРАЙС РАБОТ ====================

def _catalog_redirect(msg: str = "", err: str = "") -> RedirectResponse:
    params = {}
    if msg:
        params["msg"] = msg
    if err:
        params["err"] = err
    return RedirectResponse("/catalog" + (("?" + urlencode(params)) if params else ""), status_code=303)


@app.get("/catalog", response_class=HTMLResponse)
def catalog_page(request: Request, msg: str = "", err: str = "", db: Session = Depends(get_db)):
    parts = db.query(models.Part).order_by(models.Part.name.asc()).all()
    works = db.query(models.ServiceWork).order_by(models.ServiceWork.category.asc(), models.ServiceWork.name.asc()).all()
    work_categories = sorted({(w.category or "").strip() for w in works if (w.category or "").strip()} | {"Работы"})
    return templates.TemplateResponse(
        request=request,
        name="catalog.html",
        context={
            "page_title": "Справочник",
            "active": "catalog",
            "parts": parts,
            "works": works,
            "categories": models.PART_CATEGORIES,
            "work_categories": work_categories,
            "msg": msg,
            "err": err,
        },
    )


@app.post("/catalog/works/add")
def catalog_work_add(name: str = Form(""), category: str = Form(""), price: str = Form(""),
                     unit: str = Form("усл"), notes: str = Form(""), db: Session = Depends(get_db)):
    w_name = (name or "").strip()
    if not w_name:
        return _catalog_redirect(err="Укажите наименование работы")
    w_price = _parse_float(price)
    if w_price < 0:
        return _catalog_redirect(err="Цена не может быть отрицательной")
    db.add(models.ServiceWork(
        name=w_name,
        category=(category or "").strip() or "Работы",
        price=w_price,
        unit=(unit or "").strip() or "усл",
        notes=(notes or "").strip(),
    ))
    db.commit()
    return _catalog_redirect(msg=f"Работа «{w_name}» добавлена в прайс")


@app.post("/catalog/works/{work_id}/edit")
def catalog_work_edit(work_id: int, name: str = Form(""), category: str = Form(""), price: str = Form(""),
                      unit: str = Form("усл"), notes: str = Form(""), db: Session = Depends(get_db)):
    work = db.query(models.ServiceWork).filter(models.ServiceWork.id == work_id).first()
    if not work:
        return _catalog_redirect(err="Работа не найдена")
    w_name = (name or "").strip()
    if not w_name:
        return _catalog_redirect(err="Укажите наименование работы")
    w_price = _parse_float(price)
    if w_price < 0:
        return _catalog_redirect(err="Цена не может быть отрицательной")
    work.name = w_name
    work.category = (category or "").strip() or "Работы"
    work.price = w_price
    work.unit = (unit or "").strip() or "усл"
    work.notes = (notes or "").strip()
    db.commit()
    return _catalog_redirect(msg="Изменения работы сохранены")


@app.post("/catalog/works/{work_id}/delete")
def catalog_work_delete(work_id: int, db: Session = Depends(get_db)):
    work = db.query(models.ServiceWork).filter(models.ServiceWork.id == work_id).first()
    if work:
        db.delete(work)
        db.commit()
        return _catalog_redirect(msg=f"Работа «{work.name}» удалена из прайса")
    return _catalog_redirect(err="Работа не найдена")


@app.post("/catalog/parts/add")
def catalog_part_add(name: str = Form(""), sku: str = Form(""), category: str = Form(""),
                     unit: str = Form("шт"), db: Session = Depends(get_db)):
    p_name = (name or "").strip()
    if not p_name:
        return _catalog_redirect(err="Укажите наименование товара")
    p_sku = (sku or "").strip().upper()
    if p_sku and db.query(models.Part).filter(models.Part.sku == p_sku).first():
        return _catalog_redirect(err=f"Артикул производителя «{p_sku}» уже используется")
    cat = (category or "").strip()
    if cat and cat not in models.PART_CATEGORIES:
        return _catalog_redirect(err="Выберите корректную категорию")
    db.add(models.Part(
        internal_code=generate_internal_code(db),
        sku=p_sku,
        name=p_name,
        category=cat or "Запчасти",
        unit=(unit or "").strip() or "шт",
        quantity=0.0,
        buy_price=0.0,
        sell_price=0.0,
        edited_by=alisa_channel.device_author(),
    ))
    db.commit()
    return _catalog_redirect(msg=f"Товар «{p_name}» добавлен в справочник (остаток 0 — приход оформляется на складе)")


@app.post("/catalog/parts/{part_id}/edit")
def catalog_part_edit(part_id: int, name: str = Form(""), sku: str = Form(""), category: str = Form(""),
                      unit: str = Form("шт"), db: Session = Depends(get_db)):
    part = db.query(models.Part).filter(models.Part.id == part_id).first()
    if not part:
        return _catalog_redirect(err="Товар не найден")
    p_name = (name or "").strip()
    if not p_name:
        return _catalog_redirect(err="Укажите наименование товара")
    p_sku = (sku or "").strip().upper()
    if p_sku:
        dup = db.query(models.Part).filter(models.Part.sku == p_sku, models.Part.id != part_id).first()
        if dup:
            return _catalog_redirect(err=f"Артикул производителя «{p_sku}» уже используется ({dup.internal_code or ''} {dup.name})".strip())
    cat = (category or "").strip()
    if cat and cat not in models.PART_CATEGORIES:
        return _catalog_redirect(err="Выберите корректную категорию")
    part.name = p_name
    part.sku = p_sku
    if cat:
        part.category = cat
    part.unit = (unit or "").strip() or (part.unit or "шт")
    db.commit()
    return _catalog_redirect(msg="Изменения товара сохранены")


@app.post("/catalog/import/parts")
async def catalog_import_parts(file: UploadFile = File(...), update_existing: str = Form("0"),
                               db: Session = Depends(get_db)):
    raw = await file.read()
    filename = (file.filename or "").lower()
    rows: List[List[str]] = []
    try:
        if filename.endswith(".xlsx"):
            rows = _read_xlsx_rows(raw)
        else:
            text_data = None
            for enc in ("utf-8-sig", "cp1251", "utf-8"):
                try:
                    text_data = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if text_data is None:
                return _catalog_redirect(err="Не удалось прочитать кодировку файла")
            delim = ";" if text_data.count(";") >= text_data.count(",") else ","
            rows = list(csv.reader(io.StringIO(text_data), delimiter=delim))
    except Exception as e:
        return _catalog_redirect(err=f"Ошибка чтения файла: {e}")

    if len(rows) < 2:
        return _catalog_redirect(err="Файл пуст или не содержит строк данных")

    header = [c.strip().lower() for c in rows[0]]

    def find_col(keywords, default_idx):
        for idx, h in enumerate(header):
            if any(k in h for k in keywords):
                return idx
        return default_idx

    idx_sku = find_col(["артикул", "sku"], 0)
    idx_name = find_col(["наимен", "назван", "товар", "запчаст"], 1)
    idx_unit = find_col(["ед. изм", "единиц", "измер"], 4)
    idx_type = find_col(["тип номенклатуры", "вид номенклатуры", "тип", "группа", "категория"], 5)

    update_ex = str(update_existing) == "1"

    type_map = {"шины": "Шины и диски", "шина": "Шины и диски", "товар": "Запчасти",
                "комплект": "Запчасти", "масло": "Масла и жидкости", "масла": "Масла и жидкости",
                "фильтр": "Фильтры", "фильтры": "Фильтры", "расходник": "Расходники", "расходники": "Расходники"}

    used_codes = {(row[0] or "").strip().upper() for row in db.query(models.Part.internal_code).all() if row[0]}
    next_num = db.query(models.Part).count() + 1

    def next_code():
        nonlocal next_num
        while True:
            candidate = f"ГЗ-{next_num:04d}"
            next_num += 1
            if candidate not in used_codes:
                used_codes.add(candidate)
                return candidate

    created = 0
    updated = 0
    skipped = 0
    for r in rows[1:]:
        if not r:
            continue
        r_name = r[idx_name].strip() if 0 <= idx_name < len(r) else ""
        r_sku = r[idx_sku].strip().upper() if 0 <= idx_sku < len(r) else ""
        if not r_name and not r_sku:
            skipped += 1
            continue
        if not r_name:
            r_name = f"Позиция без названия ({r_sku})" if r_sku else ""
            if not r_name:
                skipped += 1
                continue
        r_unit = r[idx_unit].strip() if 0 <= idx_unit < len(r) else ""
        r_type = r[idx_type].strip() if 0 <= idx_type < len(r) else ""
        if r_type and r_type in models.PART_CATEGORIES:
            cat = r_type
        elif r_type:
            for kw, mapped in type_map.items():
                if kw in r_type.lower():
                    cat = mapped
                    break
            else:
                cat = ""
        else:
            cat = ""

        existing = None
        if r_sku:
            existing = db.query(models.Part).filter(models.Part.sku == r_sku).first()
        if existing:
            if not update_ex:
                skipped += 1
                continue
            existing.name = r_name
            if cat:
                existing.category = cat
            if r_unit:
                existing.unit = r_unit
            updated += 1
        else:
            db.add(models.Part(
                internal_code=next_code(),
                sku=r_sku,
                name=r_name,
                category=cat or "Запчасти",
                unit=r_unit or "шт",
                quantity=0.0,
                buy_price=0.0,
                sell_price=0.0,
            ))
            created += 1
    db.commit()
    extra = f", обновлено {updated}" if updated else ""
    if skipped:
        extra += f", пропущено {skipped}"
    return _catalog_redirect(msg=f"Импорт номенклатуры: добавлено {created}{extra}")


@app.post("/catalog/import/works")
async def catalog_import_works(file: UploadFile = File(...), db: Session = Depends(get_db)):
    raw = await file.read()
    filename = (file.filename or "").lower()
    rows: List[List[str]] = []
    try:
        if filename.endswith(".xlsx"):
            rows = _read_xlsx_rows(raw)
        else:
            text_data = None
            for enc in ("utf-8-sig", "cp1251", "utf-8"):
                try:
                    text_data = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if text_data is None:
                return _catalog_redirect(err="Не удалось прочитать кодировку файла")
            delim = ";" if text_data.count(";") >= text_data.count(",") else ","
            rows = list(csv.reader(io.StringIO(text_data), delimiter=delim))
    except Exception as e:
        return _catalog_redirect(err=f"Ошибка чтения файла: {e}")

    if len(rows) < 2:
        return _catalog_redirect(err="Файл пуст или не содержит строк данных")

    header = [c.strip().lower() for c in rows[0]]

    def find_col(keywords, default_idx):
        for idx, h in enumerate(header):
            if any(k in h for k in keywords):
                return idx
        return default_idx

    idx_name = find_col(["наимен", "назван", "работа", "услуга"], 0)
    idx_price = find_col(["цена", "стоимост", "price"], 1)
    idx_cat = find_col(["группа", "категория", "тип", "раздел"], 2)
    idx_unit = find_col(["ед. изм", "единиц", "измер", "ед "], 3)

    works_map = {(w.name or "").strip().lower(): w for w in db.query(models.ServiceWork).all()}
    created = 0
    updated = 0
    skipped = 0
    for r in rows[1:]:
        if not r:
            continue
        r_name = r[idx_name].strip() if 0 <= idx_name < len(r) else ""
        if not r_name:
            skipped += 1
            continue
        r_price = _parse_float(r[idx_price]) if 0 <= idx_price < len(r) else 0.0
        r_cat = r[idx_cat].strip() if 0 <= idx_cat < len(r) else ""
        r_unit = r[idx_unit].strip() if 0 <= idx_unit < len(r) else ""
        existing = works_map.get(r_name.lower())
        if existing:
            if r_price > 0:
                existing.price = r_price
            if r_cat:
                existing.category = r_cat
            if r_unit:
                existing.unit = r_unit
            updated += 1
        else:
            db.add(models.ServiceWork(
                name=r_name,
                category=r_cat or "Работы",
                price=max(0.0, r_price),
                unit=r_unit or "усл",
            ))
            created += 1
    db.commit()
    extra = f", обновлено {updated}" if updated else ""
    if skipped:
        extra += f", пропущено {skipped}"
    return _catalog_redirect(msg=f"Импорт прайса работ: добавлено {created}{extra}")


@app.get("/catalog/print", response_class=HTMLResponse)
def catalog_print(request: Request, mode: str = "all", db: Session = Depends(get_db)):
    parts = db.query(models.Part).order_by(models.Part.name.asc()).all()
    works = db.query(models.ServiceWork).order_by(models.ServiceWork.category.asc(), models.ServiceWork.name.asc()).all()
    if mode == "parts":
        works = []
    elif mode == "works":
        parts = []
    return templates.TemplateResponse(
        request=request,
        name="print_catalog.html",
        context={
            "parts": parts,
            "works": works,
            "today_str": date.today().strftime("%d.%m.%Y"),
        },
    )


# ==================== ЗАКАЗ-НАРЯДЫ И ПЕЧАТЬ ====================

@app.get("/orders", response_class=HTMLResponse)
def orders_page(request: Request, status: Optional[str] = None, view: Optional[str] = None, db: Session = Depends(get_db)):
    query = (
        db.query(models.Order)
        .options(
            joinedload(models.Order.client),
            joinedload(models.Order.master),
            selectinload(models.Order.items),
            selectinload(models.Order.payments),
        )
        .order_by(models.Order.id.desc())
    )
    if status:
        query = query.filter(models.Order.status == status)
        view = "list"
    view = (view or "board").strip().lower()
    if view not in ("board", "list", "history"):
        view = "board"
    orders = query.all()
    masters = db.query(models.Master).filter(models.Master.is_active == True).all()
    clients = (
        db.query(models.Client)
        .options(selectinload(models.Client.cars))
        .order_by(models.Client.name.asc())
        .all()
    )
    parts = db.query(models.Part).order_by(models.Part.name.asc()).all()

    clients_data = []
    for c in clients:
        clients_data.append({
            "id": c.id,
            "type": c.client_type,
            "name": c.name,
            "inn": c.inn or "",
            "phone": c.phone or "",
            "cars": [
                {
                    "id": car.id,
                    "number": car.car_number,
                    "model": car.car_model or "",
                    "vin": car.vin or "",
                }
                for car in c.cars
            ],
        })

    parts_data = [
        {
            "id": p.id,
            "internal_code": p.internal_code or "",
            "sku": p.sku or "",
            "name": p.name,
            "unit": p.unit or "шт",
            "quantity": p.quantity or 0.0,
            "buy_price": p.buy_price or 0.0,
            "sell_price": p.sell_price or 0.0,
        }
        for p in parts
    ]

    return templates.TemplateResponse(
        request=request,
        name="orders.html",
        context={
            "page_title": "Заказ-наряды",
            "active": "orders",
            "orders": orders,
            "masters": masters,
            "clients": clients,
            "clients_data": clients_data,
            "parts": parts,
            "parts_data": parts_data,
            "client_types": models.CLIENT_TYPES,
            "statuses": models.ORDER_STATUSES,
            "accounts": models.ACCOUNTS,
            "current_status": status,
            "view": view,
        },
    )


@app.post("/orders/create")
def create_order(
    client_mode: str = Form("none"),
    client_id: Optional[str] = Form(None),
    car_select_id: Optional[str] = Form(None),
    new_client_type: str = Form("Физлицо"),
    new_client_name: str = Form(""),
    new_client_inn: str = Form(""),
    new_client_kpp: str = Form(""),
    new_client_phone: str = Form(""),
    new_client_address: str = Form(""),
    car_number: str = Form(""),
    car_model: str = Form(""),
    vin: str = Form(""),
    car_year: str = Form(""),
    car_color: str = Form(""),
    mileage: str = Form(""),
    complaint: str = Form(""),
    master_id: int = Form(...),
    master_percent: str = Form("40"),
    discount_percent: str = Form("0"),
    status: str = Form("В работе"),
    payment_account: str = Form("Расчетный счет"),
    work_name: List[str] = Form([]),
    work_price: List[str] = Form([]),
    work_qty: List[str] = Form([]),
    part_source: List[str] = Form([]),
    part_id: List[str] = Form([]),
    part_name: List[str] = Form([]),
    part_qty: List[str] = Form([]),
    part_buy_price: List[str] = Form([]),
    part_sell_price: List[str] = Form([]),
    spend_account: List[str] = Form([]),
    db: Session = Depends(get_db),
):
    resolved_client_id = None
    resolved_car_id = None
    final_car_number = car_number.strip().upper()
    final_car_model = car_model.strip()
    final_vin = vin.strip().upper()

    if client_mode == "new" and new_client_name.strip():
        new_c = models.Client(
            client_type=new_client_type,
            name=new_client_name.strip(),
            inn=new_client_inn.strip(),
            kpp=new_client_kpp.strip(),
            phone=new_client_phone.strip(),
            address=new_client_address.strip(),
        )
        db.add(new_c)
        db.flush()
        resolved_client_id = new_c.id
        if final_car_number:
            new_car = models.ClientCar(
                client_id=new_c.id,
                car_number=final_car_number,
                car_model=final_car_model,
                vin=final_vin,
                year=car_year.strip(),
                color=car_color.strip(),
            )
            db.add(new_car)
            db.flush()
            resolved_car_id = new_car.id

    elif client_mode == "existing" and client_id and client_id.isdigit():
        c_obj = db.query(models.Client).filter(models.Client.id == int(client_id)).first()
        if c_obj:
            resolved_client_id = c_obj.id
            if car_select_id and car_select_id.isdigit():
                car_obj = db.query(models.ClientCar).filter(models.ClientCar.id == int(car_select_id)).first()
                if car_obj:
                    resolved_car_id = car_obj.id
                    final_car_number = car_obj.car_number
                    final_car_model = car_obj.car_model or final_car_model
                    final_vin = car_obj.vin or final_vin
            elif final_car_number:
                new_car = models.ClientCar(
                    client_id=c_obj.id,
                    car_number=final_car_number,
                    car_model=final_car_model,
                    vin=final_vin,
                    year=car_year.strip(),
                    color=car_color.strip(),
                )
                db.add(new_car)
                db.flush()
                resolved_car_id = new_car.id

    if not final_car_number:
        final_car_number = "БЕЗ НОМЕРА"

    order = models.Order(
        client_id=resolved_client_id,
        car_id=resolved_car_id,
        car_number=final_car_number,
        car_model=final_car_model,
        vin=final_vin,
        mileage=mileage.strip(),
        complaint=complaint.strip(),
        master_id=master_id,
        master_percent=_parse_float(master_percent),
        discount_percent=_parse_float(discount_percent),
        status=status,
        payment_account=payment_account,
        paid_date=date.today() if status == "Оплачено" else None,
    )
    db.add(order)
    db.flush()
    order.edited_by = alisa_channel.device_author()

    for i in range(len(work_name)):
        w_name = work_name[i].strip()
        w_price = _parse_float(work_price[i]) if i < len(work_price) else 0.0
        w_qty_raw = _parse_float(work_qty[i]) if i < len(work_qty) else 1.0
        w_qty = w_qty_raw if w_qty_raw > 0 else 1.0
        if w_name or w_price > 0:
            db.add(models.OrderItem(
                order_id=order.id,
                work_name=w_name or "Работы по ремонту",
                work_qty=w_qty,
                work_price=w_price,
                part_name="",
                part_qty=0.0,
                part_buy_price=0.0,
                part_sell_price=0.0,
                is_client_part=False,
            ))

    max_parts = max(len(part_source), len(part_name), len(part_id))
    for i in range(max_parts):
        src = part_source[i].strip() if i < len(part_source) else "warehouse"
        p_id_raw = part_id[i].strip() if i < len(part_id) else ""
        p_name = part_name[i].strip() if i < len(part_name) else ""
        p_qty_raw = _parse_float(part_qty[i]) if i < len(part_qty) else 1.0
        p_qty = p_qty_raw if p_qty_raw > 0 else 1.0
        p_buy = _parse_float(part_buy_price[i]) if i < len(part_buy_price) else 0.0
        p_sell = _parse_float(part_sell_price[i]) if i < len(part_sell_price) else 0.0

        is_client = (src == "client")
        resolved_part_id = None

        if is_client:
            p_buy = 0.0
            p_sell = 0.0
            if not p_name:
                continue
        elif src == "warehouse":
            resolved_part_id = int(p_id_raw) if p_id_raw.isdigit() else None
            if resolved_part_id:
                wh_part = db.query(models.Part).filter(models.Part.id == resolved_part_id).first()
                if wh_part:
                    if not p_name:
                        p_name = wh_part.name
                    if p_buy <= 0:
                        p_buy = wh_part.buy_price or 0.0
                    if p_sell <= 0:
                        p_sell = wh_part.sell_price or 0.0
            if not p_name and not resolved_part_id:
                continue
        else:
            if not p_name and p_sell <= 0:
                continue

        db.add(models.OrderItem(
            order_id=order.id,
            part_id=resolved_part_id,
            work_name="",
            work_qty=0.0,
            work_price=0.0,
            part_name=p_name or "Запчасть",
            part_qty=p_qty,
            part_buy_price=p_buy,
            part_sell_price=p_sell,
            is_client_part=is_client,
            part_source=src,
            spend_account=(spend_account[i].strip() if i < len(spend_account) else ""),
        ))

    db.flush()
    db.refresh(order)
    sync_order_stock(db, order)
    sync_order_payment_tx(db, order)
    finance_link.sync_order_spend(db, order)
    db.commit()
    return RedirectResponse(url="/orders", status_code=303)


@app.get("/api/orders/{order_id}")
def api_get_order(order_id: int, db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        return {"ok": False, "error": "Заказ-наряд не найден"}

    works = []
    parts = []
    for item in order.items:
        if (item.work_name or "").strip() or (item.work_price or 0.0) > 0:
            w_qty = getattr(item, "work_qty", 1.0)
            works.append({
                "work_name": item.work_name or "",
                "work_price": item.work_price or 0.0,
                "work_qty": w_qty if (w_qty or 0.0) > 0 else 1.0,
            })
        if (item.part_name or "").strip() or item.part_id:
            is_client = bool(getattr(item, "is_client_part", False))
            src = "client" if is_client else ("warehouse" if item.part_id else "manual")
            p_qty = item.part_qty if (item.part_qty or 0.0) > 0 else 1.0
            parts.append({
                "source": src,
                "part_id": str(item.part_id) if item.part_id else "",
                "part_name": item.part_name or "",
                "part_qty": p_qty,
                "part_buy_price": 0.0 if is_client else (item.part_buy_price or 0.0),
                "part_sell_price": 0.0 if is_client else (item.part_sell_price or 0.0),
            })

    return {
        "ok": True,
        "order": {
            "id": order.id,
            "created_date": order.created_date.isoformat() if order.created_date else "",
            "client_id": str(order.client_id) if order.client_id else "",
            "car_id": str(order.car_id) if order.car_id else "",
            "car_number": order.car_number or "",
            "car_model": order.car_model or "",
            "vin": order.vin or "",
            "mileage": order.mileage or "",
            "complaint": order.complaint or "",
            "master_id": str(order.master_id),
            "master_percent": order.master_percent if order.master_percent is not None else 40.0,
            "discount_percent": order.discount_percent if order.discount_percent is not None else 0.0,
            "status": order.status or "В работе",
            "payment_account": order.payment_account or "Расчетный счет",
            "works": works,
            "parts": parts,
        },
    }


def _rollback_order_stock(db: Session, order: models.Order):
    """Возвращает на склад списанные по этому ЗН запчасти перед пересборкой состава или удалением."""
    if getattr(order, "stock_deducted", False):
        for item in order.items:
            if item.part_id and not getattr(item, "is_client_part", False) and (item.part_qty or 0.0) > 0:
                part = db.query(models.Part).filter(models.Part.id == item.part_id).first()
                if part:
                    part.quantity = round((part.quantity or 0.0) + float(item.part_qty), 3)
        db.query(models.StockMovement).filter(
            models.StockMovement.order_id == order.id
        ).delete(synchronize_session=False)
        order.stock_deducted = False


@app.post("/orders/{order_id}/edit")
def edit_order(
    order_id: int,
    created_date: str = Form(""),
    client_mode: str = Form("none"),
    client_id: Optional[str] = Form(None),
    car_select_id: Optional[str] = Form(None),
    new_client_type: str = Form("Физлицо"),
    new_client_name: str = Form(""),
    new_client_inn: str = Form(""),
    new_client_kpp: str = Form(""),
    new_client_phone: str = Form(""),
    new_client_address: str = Form(""),
    car_number: str = Form(""),
    car_model: str = Form(""),
    vin: str = Form(""),
    car_year: str = Form(""),
    car_color: str = Form(""),
    mileage: str = Form(""),
    complaint: str = Form(""),
    master_id: int = Form(...),
    master_percent: str = Form("40"),
    discount_percent: str = Form("0"),
    status: str = Form("В работе"),
    payment_account: str = Form("Расчетный счет"),
    work_name: List[str] = Form([]),
    work_price: List[str] = Form([]),
    work_qty: List[str] = Form([]),
    part_source: List[str] = Form([]),
    part_id: List[str] = Form([]),
    part_name: List[str] = Form([]),
    part_qty: List[str] = Form([]),
    part_buy_price: List[str] = Form([]),
    part_sell_price: List[str] = Form([]),
    spend_account: List[str] = Form([]),
    db: Session = Depends(get_db),
):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        return RedirectResponse(url="/orders", status_code=303)

    # 1. Откатываем прежнее списание со склада, чтобы пересчитать остатки начисто
    _rollback_order_stock(db, order)

    # 2. Обновляем клиента и автомобиль
    resolved_client_id = None
    resolved_car_id = None
    final_car_number = car_number.strip().upper()
    final_car_model = car_model.strip()
    final_vin = vin.strip().upper()

    if client_mode == "new" and new_client_name.strip():
        new_c = models.Client(
            client_type=new_client_type,
            name=new_client_name.strip(),
            inn=new_client_inn.strip(),
            kpp=new_client_kpp.strip(),
            phone=new_client_phone.strip(),
            address=new_client_address.strip(),
        )
        db.add(new_c)
        db.flush()
        resolved_client_id = new_c.id
        if final_car_number:
            new_car = models.ClientCar(
                client_id=new_c.id,
                car_number=final_car_number,
                car_model=final_car_model,
                vin=final_vin,
                year=car_year.strip(),
                color=car_color.strip(),
            )
            db.add(new_car)
            db.flush()
            resolved_car_id = new_car.id

    elif client_mode == "existing" and client_id and client_id.isdigit():
        c_obj = db.query(models.Client).filter(models.Client.id == int(client_id)).first()
        if c_obj:
            resolved_client_id = c_obj.id
            if car_select_id and car_select_id.isdigit():
                car_obj = db.query(models.ClientCar).filter(models.ClientCar.id == int(car_select_id)).first()
                if car_obj:
                    resolved_car_id = car_obj.id
                    if not final_car_number:
                        final_car_number = car_obj.car_number
                    if not final_car_model:
                        final_car_model = car_obj.car_model or ""
                    if not final_vin:
                        final_vin = car_obj.vin or ""
            elif final_car_number:
                existing_car = (
                    db.query(models.ClientCar)
                    .filter(
                        models.ClientCar.client_id == c_obj.id,
                        models.ClientCar.car_number == final_car_number,
                    )
                    .first()
                )
                if existing_car:
                    resolved_car_id = existing_car.id
                else:
                    new_car = models.ClientCar(
                        client_id=c_obj.id,
                        car_number=final_car_number,
                        car_model=final_car_model,
                        vin=final_vin,
                        year=car_year.strip(),
                        color=car_color.strip(),
                    )
                    db.add(new_car)
                    db.flush()
                    resolved_car_id = new_car.id

    parsed_dt = parse_opt_date(created_date)
    if parsed_dt:
        order.created_date = parsed_dt

    order.client_id = resolved_client_id
    order.car_id = resolved_car_id
    order.car_number = final_car_number or "БЕЗ НОМЕРА"
    order.car_model = final_car_model
    order.vin = final_vin
    order.mileage = mileage.strip()
    order.complaint = complaint.strip()
    order.master_id = master_id
    order.master_percent = _parse_float(master_percent)
    order.discount_percent = _parse_float(discount_percent)
    order.status = status
    order.payment_account = payment_account

    order.edited_by = alisa_channel.device_author()

    # 3. Перезаписываем работы и запчасти
    db.query(models.OrderItem).filter(models.OrderItem.order_id == order.id).delete(synchronize_session=False)
    db.flush()

    for i in range(len(work_name)):
        w_name = work_name[i].strip()
        w_price = _parse_float(work_price[i]) if i < len(work_price) else 0.0
        w_qty_raw = _parse_float(work_qty[i]) if i < len(work_qty) else 1.0
        w_qty = w_qty_raw if w_qty_raw > 0 else 1.0
        if w_name or w_price > 0:
            db.add(models.OrderItem(
                order_id=order.id,
                work_name=w_name or "Работы по ремонту",
                work_qty=w_qty,
                work_price=w_price,
                part_name="",
                part_qty=0.0,
                part_buy_price=0.0,
                part_sell_price=0.0,
                is_client_part=False,
            ))

    max_parts = max(len(part_source), len(part_name), len(part_id))
    for i in range(max_parts):
        src = part_source[i].strip() if i < len(part_source) else "warehouse"
        p_id_raw = part_id[i].strip() if i < len(part_id) else ""
        p_name = part_name[i].strip() if i < len(part_name) else ""
        p_qty_raw = _parse_float(part_qty[i]) if i < len(part_qty) else 1.0
        p_qty = p_qty_raw if p_qty_raw > 0 else 1.0
        p_buy = _parse_float(part_buy_price[i]) if i < len(part_buy_price) else 0.0
        p_sell = _parse_float(part_sell_price[i]) if i < len(part_sell_price) else 0.0

        is_client = (src == "client")
        resolved_part_id = None

        if is_client:
            p_buy = 0.0
            p_sell = 0.0
            if not p_name:
                continue
        elif src == "warehouse":
            resolved_part_id = int(p_id_raw) if p_id_raw.isdigit() else None
            if resolved_part_id:
                wh_part = db.query(models.Part).filter(models.Part.id == resolved_part_id).first()
                if wh_part:
                    if not p_name:
                        p_name = wh_part.name
                    if p_buy <= 0:
                        p_buy = wh_part.buy_price or 0.0
                    if p_sell <= 0:
                        p_sell = wh_part.sell_price or 0.0
            if not p_name and not resolved_part_id:
                continue
        else:
            if not p_name and p_sell <= 0:
                continue

        db.add(models.OrderItem(
            order_id=order.id,
            part_id=resolved_part_id,
            work_name="",
            work_qty=0.0,
            work_price=0.0,
            part_name=p_name or "Запчасть",
            part_qty=p_qty,
            part_buy_price=p_buy,
            part_sell_price=p_sell,
            is_client_part=is_client,
            part_source=src,
            spend_account=(spend_account[i].strip() if i < len(spend_account) else ""),
        ))

    db.flush()
    db.refresh(order)
    sync_order_stock(db, order)
    sync_order_payment_tx(db, order)
    finance_link.sync_order_spend(db, order)
    db.commit()
    return RedirectResponse(url="/orders", status_code=303)


@app.post("/orders/{order_id}/delete")
def delete_order(order_id: int, db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if order:
        _rollback_order_stock(db, order)
        db.query(models.Transaction).filter(models.Transaction.order_id == order.id).delete(synchronize_session=False)
        db.delete(order)
        db.commit()
    return RedirectResponse(url="/orders", status_code=303)


@app.post("/orders/{order_id}/status")
def update_order_status(order_id: int, status: str = Form(...), db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if order:
        order.status = status
        sync_order_stock(db, order)
        sync_order_payment_tx(db, order)
        db.commit()
    return RedirectResponse(url="/orders", status_code=303)


@app.post("/orders/{order_id}/percent")
def update_order_percent(order_id: int, master_percent: float = Form(...), db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if order:
        order.master_percent = master_percent
        db.commit()
    return RedirectResponse(url="/orders", status_code=303)


@app.get("/api/parts/suggest")
def api_parts_suggest(q: str = "", db: Session = Depends(get_db)):
    """Подсказки товаров со склада: сначала начинающиеся с q, затем содержащие (имя, внутренний код, артикул)."""
    ql = (q or "").strip().lower()
    parts = db.query(models.Part).all()
    if not ql:
        items = sorted(parts, key=lambda p: (p.name or "").lower())[:10]
    else:
        scored = []
        for p in parts:
            fields = [
                ((p.name or "").lower(), 0),
                ((p.internal_code or "").lower(), 1),
                ((p.sku or "").lower(), 1),
                ((p.category or "").lower(), 2),
            ]
            best = None
            for fval, weight in fields:
                idx = fval.find(ql)
                if idx >= 0:
                    cand = (weight, 0 if idx == 0 else 1, idx, p)
                    if best is None or cand[:3] < best[:3]:
                        best = cand
            if best:
                scored.append(best)
        scored.sort(key=lambda t: (t[0], t[1], t[2]))
        items = [t[3] for t in scored[:10]]
    return {
        "ok": True,
        "items": [
            {
                "name": p.name,
                "sku": (p.sku or ""),
                "internal_code": (p.internal_code or ""),
                "price": float(p.sell_price or 0.0),
                "unit": (p.unit or "шт"),
                "quantity": float(p.quantity or 0.0),
                "category": (p.category or ""),
            }
            for p in items
        ],
    }


@app.get("/api/works/suggest")
def api_works_suggest(q: str = "", db: Session = Depends(get_db)):
    """Подсказки работ из прайса (service_works): сначала начинающиеся с q, затем содержащие."""
    ql = (q or "").strip().lower()
    works = db.query(models.ServiceWork).all()
    if not ql:
        items = sorted(works, key=lambda w: (w.name or "").lower())[:10]
    else:
        scored = []
        for w in works:
            n = (w.name or "").lower()
            idx = n.find(ql)
            if idx < 0:
                continue
            scored.append((0 if idx == 0 else 1, idx, n, w))
        scored.sort(key=lambda t: (t[0], t[1], t[2]))
        items = [t[3] for t in scored[:10]]
    return {
        "ok": True,
        "items": [
            {
                "name": w.name,
                "price": float(w.price or 0.0),
                "unit": (w.unit or "усл"),
                "category": (w.category or ""),
            }
            for w in items
        ],
    }


@app.get("/orders/{order_id}/card")
def get_order_card(order_id: int, db: Session = Depends(get_db)):
    order = (
        db.query(models.Order)
        .options(
            joinedload(models.Order.client),
            joinedload(models.Order.master),
            selectinload(models.Order.items),
            selectinload(models.Order.payments),
        )
        .filter(models.Order.id == order_id)
        .first()
    )
    if not order:
        return {"ok": False, "error": "Заказ-наряд не найден"}

    works = []
    parts = []
    for item in order.items:
        if (item.work_name or "").strip() or (item.work_price or 0.0) > 0:
            w_qty = item.work_qty if (item.work_qty or 0.0) > 0 else 1.0
            works.append({
                "name": item.work_name or "",
                "qty": w_qty,
                "price": item.work_price or 0.0,
            })
        if (item.part_name or "").strip() or item.part_id:
            parts.append({
                "name": item.part_name or "",
                "qty": item.part_qty if (item.part_qty or 0.0) > 0 else 1.0,
                "price": item.part_sell_price or 0.0,
                "is_client": bool(getattr(item, "is_client_part", False)),
            })

    payments = [
        {
            "id": p.id,
            "pay_date": p.pay_date.strftime("%d.%m.%Y") if p.pay_date else "",
            "amount": round(p.amount or 0.0, 2),
            "account": p.account or "",
            "comment": p.comment or "",
        }
        for p in order.payments
    ]

    return {
        "ok": True,
        "order": {
            "id": order.id,
            "status": order.status or "",
            "car_number": order.car_number or "",
            "car_model": order.car_model or "",
            "vin": order.vin or "",
            "mileage": order.mileage or "",
            "complaint": order.complaint or "",
            "created_date": order.created_date.strftime("%d.%m.%Y") if order.created_date else "",
            "paid_date": order.paid_date.strftime("%d.%m.%Y") if order.paid_date else "",
            "client_name": (order.client.name if order.client else "Без карточки"),
            "client_type": (order.client.client_type if order.client else ""),
            "client_phone": (order.client.phone if order.client else ""),
            "master_name": (order.master.name if order.master else ""),
            "work_total": order.work_total,
            "parts_sell_total": order.parts_sell_total,
            "discount_percent": order.discount_percent or 0.0,
            "client_total": order.client_total,
            "advance_total": order.advance_total,
            "remaining": round((order.client_total or 0.0) - (order.advance_total or 0.0), 2),
            "payment_account": order.payment_account or "",
            "works": works,
            "parts": parts,
            "payments": payments,
        },
    }


@app.get("/orders/{order_id}/advances")
def get_order_advances(order_id: int, db: Session = Depends(get_db)):
    order = (
        db.query(models.Order)
        .options(selectinload(models.Order.payments))
        .filter(models.Order.id == order_id)
        .first()
    )
    if not order:
        return {"ok": False, "error": "Заказ-наряд не найден"}
    advances = [
        {
            "id": p.id,
            "pay_date": p.pay_date.strftime("%d.%m.%Y") if p.pay_date else "",
            "amount": round(p.amount or 0.0, 2),
            "account": p.account or "",
            "comment": p.comment or "",
        }
        for p in sorted(order.payments, key=lambda x: (x.pay_date or date.today(), x.id))
    ]
    return {
        "ok": True,
        "order_id": order.id,
        "car_number": order.car_number,
        "client_name": order.client.name if order.client else "",
        "client_total": order.client_total,
        "advance_total": order.advance_total,
        "remaining": round(order.client_total - order.advance_total, 2),
        "status": order.status,
        "accounts": models.ACCOUNTS,
        "advances": advances,
    }


@app.post("/orders/{order_id}/advance")
def add_order_advance(
    order_id: int,
    amount: str = Form(...),
    account: str = Form("Наличные"),
    comment: str = Form(""),
    db: Session = Depends(get_db),
):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        return {"ok": False, "error": "Заказ-наряд не найден"}
    if order.status == "Отменен":
        return {"ok": False, "error": "Заказ-наряд отменён — аванс внести нельзя"}
    amt = _parse_float(amount)
    if amt <= 0:
        return {"ok": False, "error": "Сумма аванса должна быть больше нуля"}
    client_label = f" — {order.client.name}" if order.client else ""
    pay = models.OrderPayment(
        order_id=order.id,
        pay_date=date.today(),
        amount=round(amt, 2),
        account=account,
        comment=comment.strip(),
    )
    db.add(pay)
    db.flush()
    tx = models.Transaction(
        tx_date=pay.pay_date,
        account=account,
        tx_type="Приход",
        amount=round(amt, 2),
        category="Оплата ремонта",
        description=f"Аванс по ЗН №{order.id}{client_label}",
        car_number=order.car_number,
        order_id=order.id,
    )
    db.add(tx)
    db.flush()
    pay.transaction_id = tx.id
    sync_order_payment_tx(db, order)
    db.commit()
    return {"ok": True, "message": f"Аванс {round(amt, 2)} ₽ внесён"}


@app.post("/orders/{order_id}/advance/{pay_id}/delete")
def delete_order_advance(order_id: int, pay_id: int, db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    pay = (
        db.query(models.OrderPayment)
        .filter(models.OrderPayment.id == pay_id, models.OrderPayment.order_id == order_id)
        .first()
    )
    if pay:
        if pay.transaction_id:
            tx = db.query(models.Transaction).filter(models.Transaction.id == pay.transaction_id).first()
            if tx:
                db.delete(tx)
        db.delete(pay)
        if order:
            sync_order_payment_tx(db, order)
        db.commit()
    return {"ok": True, "message": "Аванс удалён"}


@app.get("/orders/{order_id}/print/order", response_class=HTMLResponse)
def print_order_doc(request: Request, order_id: int, db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        return RedirectResponse(url="/orders", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="print_order.html",
        context={"order": order, "today_str": date.today().strftime("%d.%m.%Y")},
    )


@app.get("/orders/{order_id}/print/upd", response_class=HTMLResponse)
def print_upd_doc(request: Request, order_id: int, db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        return RedirectResponse(url="/orders", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="print_upd.html",
        context={"order": order, "today_str": date.today().strftime("%d.%m.%Y")},
    )


# ==================== ФИНАНСЫ (ДДС) ====================

@app.get("/finance", response_class=HTMLResponse)
def finance_page(
    request: Request,
    year: Optional[str] = None,
    month: Optional[str] = None,
    account: Optional[str] = None,
    tx_type: Optional[str] = None,
    q: Optional[str] = None,
    on_date: Optional[str] = None,
    from_d: Optional[str] = None,
    to_d: Optional[str] = None,
    db: Session = Depends(get_db),
):
    all_txs = db.query(models.Transaction).order_by(
        models.Transaction.tx_date.asc(), models.Transaction.id.asc()
    ).all()

    # --- выбранная дата ---
    on_d = None
    on_date_raw = (on_date or "").strip()
    if on_date_raw:
        try:
            on_d = date.fromisoformat(on_date_raw)
        except ValueError:
            on_d = None
    if on_d is None:
        on_d = date.today()
    on_date_str = on_d.isoformat()
    prev_iso = (on_d - timedelta(days=1)).isoformat()

    # --- остатки по счетам: на утро (конец предыдущего дня) и на конец дня ---
    bal_morning = {acc: 0.0 for acc in models.ACCOUNTS}
    bal_end = {acc: 0.0 for acc in models.ACCOUNTS}
    for tx in all_txs:
        acc = tx.account
        if acc not in bal_end:
            continue
        delta = tx.amount if tx.tx_type == "Приход" else -tx.amount
        d_iso = tx.tx_date.isoformat()
        if d_iso <= prev_iso:
            bal_morning[acc] += delta
            bal_end[acc] += delta
        elif d_iso == on_date_str:
            bal_end[acc] += delta
    total_morning = round(bal_morning["Наличные"] + bal_morning["Расчетный счет"], 2)
    total_end = round(bal_end["Наличные"] + bal_end["Расчетный счет"], 2)

    # --- операции дня с бегущим остатком по своему счёту ---
    day_txs = []
    run = dict(bal_morning)
    for tx in all_txs:
        if tx.tx_date == on_d and tx.account in run:
            run[tx.account] += tx.amount if tx.tx_type == "Приход" else -tx.amount
            day_txs.append({"tx": tx, "run": round(run[tx.account], 2)})
    day_income = round(sum(
        it["tx"].amount for it in day_txs
        if it["tx"].tx_type == "Приход" and it["tx"].account not in models.FOUNDER_ACCOUNTS
    ), 2)
    day_expense = round(sum(
        it["tx"].amount for it in day_txs
        if it["tx"].tx_type == "Расход" and it["tx"].account not in models.FOUNDER_ACCOUNTS
    ), 2)
    day_net = round(day_income - day_expense, 2)

    # --- личные счета за день: сколько получено из кассы / отдано обратно ---
    founder_day = []
    for acc in models.FOUNDER_ACCOUNTS:
        f_in = round(sum(it["tx"].amount for it in day_txs if it["tx"].account == acc and it["tx"].tx_type == "Приход"), 2)
        f_out = round(sum(it["tx"].amount for it in day_txs if it["tx"].account == acc and it["tx"].tx_type == "Расход"), 2)
        name = acc.split(": ", 1)[-1].replace("А. ", "")
        founder_day.append({"acc": acc, "name": name, "inc": f_in, "exp": f_out, "balance": round(bal_end[acc], 2)})

    # --- история выбранного счёта ---
    selected_account = account if account in models.ACCOUNTS else None
    history = []
    hist_now = 0.0
    hist_inc = hist_exp = 0.0
    f_from = f_to = None
    try:
        if (from_d or "").strip():
            f_from = date.fromisoformat(from_d.strip())
    except ValueError:
        f_from = None
    try:
        if (to_d or "").strip():
            f_to = date.fromisoformat(to_d.strip())
    except ValueError:
        f_to = None
    if selected_account:
        bal = 0.0
        hist_all = []
        for tx in all_txs:
            if tx.account != selected_account:
                continue
            bal += tx.amount if tx.tx_type == "Приход" else -tx.amount
            hist_all.append({"tx": tx, "run": round(bal, 2)})
        hist_now = round(bal, 2)
        q_clean = (q or "").strip().lower()
        for h in hist_all:
            t = h["tx"]
            if f_from and t.tx_date < f_from:
                continue
            if f_to and t.tx_date > f_to:
                continue
            if q_clean and q_clean not in f"{t.description} {t.category} {t.car_number}".lower():
                continue
            history.append(h)
        history.reverse()  # свежие сверху
        hist_inc = round(sum(h["tx"].amount for h in history if h["tx"].tx_type == "Приход"), 2)
        hist_exp = round(sum(h["tx"].amount for h in history if h["tx"].tx_type == "Расход"), 2)
        hist_end = history[0]["run"] if history else hist_now

    years_set = {date.today().year}
    for tx in all_txs:
        years_set.add(tx.tx_date.year)

    return templates.TemplateResponse(
        request=request,
        name="finance.html",
        context={
            "page_title": "Финансы (ДДС)",
            "active": "finance",
            "accounts": models.ACCOUNTS,
            "categories": FINANCE_CATEGORIES,
            "years": sorted(years_set, reverse=True),
            "months": MONTH_NAMES,
            "today": date.today().isoformat(),
            # виджеты
            "on_date": on_d,
            "total_morning": total_morning,
            "total_end": total_end,
            "bal_morning": {k: round(v, 2) for k, v in bal_morning.items()},
            "bal_end": {k: round(v, 2) for k, v in bal_end.items()},
            "founder_day": founder_day,
            # обзор дня
            "day_txs": day_txs,
            "day_income": day_income,
            "day_expense": day_expense,
            "day_net": day_net,
            # история счёта
            "selected_account": selected_account,
            "history": history,
            "hist_now": hist_now,
            "hist_inc": hist_inc,
            "hist_exp": hist_exp,
            "hist_end": hist_end if selected_account else 0,
            "f_from": f_from.isoformat() if f_from else "",
            "f_to": f_to.isoformat() if f_to else "",
            "search_q": q or "",
        },
    )


@app.post("/finance/add")
def add_transaction(
    tx_date: date = Form(...),
    account: str = Form(...),
    tx_type: str = Form(...),
    amount: float = Form(...),
    category: str = Form("Прочее"),
    car_number: str = Form(""),
    description: str = Form(""),
    db: Session = Depends(get_db),
):
    tx_obj = models.Transaction(
        tx_date=tx_date,
        account=account,
        tx_type=tx_type,
        amount=round(amount, 2),
        category=category.strip() or "Прочее",
        car_number=car_number.strip().upper(),
        description=description.strip(),
    )
    db.add(tx_obj)
    db.flush()
    tx_obj.edited_by = alisa_channel.device_author()
    db.commit()
    return RedirectResponse(url="/finance", status_code=303)


@app.post("/finance/transfer")
def transfer_money(
    tx_date: date = Form(...),
    from_account: str = Form(...),
    to_account: str = Form(...),
    amount: float = Form(...),
    comment: str = Form(""),
    db: Session = Depends(get_db),
):
    if from_account != to_account and amount > 0:
        base_desc = f"Перемещение ДС ({from_account} → {to_account})"
        desc = f"{base_desc}: {comment.strip()}" if comment.strip() else base_desc
        db.add(models.Transaction(tx_date=tx_date, account=from_account, tx_type="Расход", amount=round(amount, 2), category="Перемещение ДС", description=desc))
        db.add(models.Transaction(tx_date=tx_date, account=to_account, tx_type="Приход", amount=round(amount, 2), category="Перемещение ДС", description=desc))
        db.commit()
    return RedirectResponse(url="/finance", status_code=303)


@app.post("/finance/{tx_id}/edit")
def edit_transaction(
    tx_id: int,
    tx_date: date = Form(...),
    account: str = Form(...),
    tx_type: str = Form(...),
    amount: float = Form(...),
    category: str = Form("Прочее"),
    car_number: str = Form(""),
    description: str = Form(""),
    db: Session = Depends(get_db),
):
    tx = db.query(models.Transaction).filter(models.Transaction.id == tx_id).first()
    if tx and tx.order_id is None:
        tx.tx_date = tx_date
        tx.account = account
        tx.tx_type = tx_type
        tx.amount = round(amount, 2)
        tx.category = category.strip() or "Прочее"
        tx.car_number = car_number.strip().upper()
        tx.description = description.strip()
        tx.edited_by = alisa_channel.device_author()
        db.commit()
    return RedirectResponse(url="/finance", status_code=303)


@app.post("/finance/{tx_id}/delete")
def delete_transaction(tx_id: int, db: Session = Depends(get_db)):
    tx = db.query(models.Transaction).filter(models.Transaction.id == tx_id).first()
    if tx and tx.order_id is None:
        linked_op = db.query(models.MasterOperation).filter(models.MasterOperation.transaction_id == tx.id).first()
        if linked_op:
            db.delete(linked_op)
        db.delete(tx)
        db.commit()
    return RedirectResponse(url="/finance", status_code=303)


# ==================== МАСТЕРА ====================

@app.get("/masters", response_class=HTMLResponse)
def masters_page(
    request: Request,
    year: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    show_archived: Optional[str] = None,
    db: Session = Depends(get_db),
):
    selected_year = str(date.today().year) if year is None else year
    selected_month = str(date.today().month) if month is None else month
    d_from = parse_opt_date(date_from)
    d_to = parse_opt_date(date_to)
    include_archived = show_archived == "1"

    all_masters = db.query(models.Master).order_by(models.Master.is_active.desc(), models.Master.id.asc()).all()
    years_set = {date.today().year}
    for m in all_masters:
        for o in m.orders:
            if o.created_date:
                years_set.add(o.created_date.year)
            if o.paid_date:
                years_set.add(o.paid_date.year)
        for op in m.operations:
            years_set.add(op.op_date.year)

    visible_masters = [m for m in all_masters if include_archived or m.is_active]
    stats = [compute_master_stats(m, selected_year, selected_month, d_from, d_to) for m in visible_masters]

    summary = {
        "work_revenue": round(sum(s["work_revenue"] for s in stats), 2),
        "accrued_total": round(sum(s["accrued_total"] for s in stats), 2),
        "paid_out": round(sum(s["paid_out"] for s in stats), 2),
        "remaining": round(sum(s["remaining"] for s in stats), 2),
        "pending_salary": round(sum(s["pending_salary"] for s in stats), 2),
    }

    period_qs = urlencode({
        "year": selected_year,
        "month": selected_month,
        "date_from": date_from or "",
        "date_to": date_to or "",
    })

    return templates.TemplateResponse(
        request=request,
        name="masters.html",
        context={
            "page_title": "Мастера и зарплата",
            "active": "masters",
            "master_stats": stats,
            "summary": summary,
            "accounts": models.ACCOUNTS,
            "years": sorted(years_set, reverse=True),
            "months": MONTH_NAMES,
            "selected_year": selected_year,
            "selected_month": selected_month,
            "date_from": date_from or "",
            "date_to": date_to or "",
            "show_archived": include_archived,
            "period_label": build_period_label(selected_year, selected_month, d_from, d_to),
            "period_qs": period_qs,
            "today": date.today().isoformat(),
        },
    )


@app.post("/masters/add")
def add_master(
    name: str = Form(...),
    default_percent: float = Form(40.0),
    phone: str = Form(""),
    hire_date: str = Form(""),
    bank_details: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    if name.strip():
        db.add(models.Master(
            name=name.strip(),
            default_percent=default_percent,
            phone=phone.strip(),
            hire_date=parse_opt_date(hire_date),
            bank_details=bank_details.strip(),
            notes=notes.strip(),
            is_active=True,
        ))
        db.commit()
    return RedirectResponse(url="/masters", status_code=303)


@app.post("/masters/{master_id}/update")
def update_master_card(
    master_id: int,
    name: str = Form(...),
    default_percent: float = Form(40.0),
    phone: str = Form(""),
    hire_date: str = Form(""),
    bank_details: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    master = db.query(models.Master).filter(models.Master.id == master_id).first()
    if master:
        if name.strip():
            master.name = name.strip()
        master.default_percent = default_percent
        master.phone = phone.strip()
        master.hire_date = parse_opt_date(hire_date)
        master.bank_details = bank_details.strip()
        master.notes = notes.strip()
        db.commit()
    return RedirectResponse(url="/masters", status_code=303)


@app.post("/masters/{master_id}/percent")
def update_master_percent(master_id: int, default_percent: float = Form(...), db: Session = Depends(get_db)):
    master = db.query(models.Master).filter(models.Master.id == master_id).first()
    if master:
        master.default_percent = default_percent
        db.commit()
    return RedirectResponse(url="/masters", status_code=303)


@app.post("/masters/{master_id}/apply-percent")
def apply_master_percent(
    master_id: int,
    percent: float = Form(...),
    scope: str = Form("period"),
    update_default: Optional[str] = Form(None),
    year: str = Form("all"),
    month: str = Form("all"),
    date_from: str = Form(""),
    date_to: str = Form(""),
    db: Session = Depends(get_db),
):
    master = db.query(models.Master).filter(models.Master.id == master_id).first()
    if master:
        if update_default == "1" or scope == "default_only":
            master.default_percent = percent

        if scope in ("period", "all"):
            d_from = parse_opt_date(date_from)
            d_to = parse_opt_date(date_to)
            for o in master.orders:
                if scope == "all":
                    o.master_percent = percent
                else:
                    ref_date = (o.paid_date or o.created_date) if o.status == "Оплачено" else o.created_date
                    if in_period(ref_date, year, month, d_from, d_to):
                        o.master_percent = percent
        db.commit()

    qs = urlencode({"year": year, "month": month, "date_from": date_from, "date_to": date_to})
    return RedirectResponse(url=f"/masters?{qs}", status_code=303)


@app.post("/masters/{master_id}/archive")
def toggle_archive_master(master_id: int, db: Session = Depends(get_db)):
    master = db.query(models.Master).filter(models.Master.id == master_id).first()
    if master:
        master.is_active = not bool(master.is_active)
        db.commit()
    return RedirectResponse(url="/masters", status_code=303)


@app.post("/masters/{master_id}/payout")
def add_master_payout(
    master_id: int,
    op_date: date = Form(...),
    op_type: str = Form("Выплата ЗП"),
    amount: float = Form(...),
    account: str = Form("Наличные"),
    comment: str = Form(""),
    db: Session = Depends(get_db),
):
    master = db.query(models.Master).filter(models.Master.id == master_id).first()
    if master and amount > 0:
        clean_comment = comment.strip()
        desc = f"{op_type} мастеру {master.name}" + (f": {clean_comment}" if clean_comment else "")
        tx = models.Transaction(
            tx_date=op_date,
            account=account,
            tx_type="Расход",
            amount=round(amount, 2),
            category="Зарплата",
            description=desc,
        )
        db.add(tx)
        db.flush()

        db.add(models.MasterOperation(
            master_id=master.id,
            op_date=op_date,
            op_type=op_type,
            amount=round(amount, 2),
            account=account,
            comment=clean_comment,
            transaction_id=tx.id,
        ))
        db.commit()
    return RedirectResponse(url="/masters", status_code=303)


@app.post("/masters/{master_id}/adjust")
def add_master_adjustment(
    master_id: int,
    op_date: date = Form(...),
    op_type: str = Form("Премия"),
    amount: float = Form(...),
    comment: str = Form(""),
    db: Session = Depends(get_db),
):
    master = db.query(models.Master).filter(models.Master.id == master_id).first()
    if master and amount > 0:
        db.add(models.MasterOperation(
            master_id=master.id,
            op_date=op_date,
            op_type=op_type,
            amount=round(amount, 2),
            account="",
            comment=comment.strip(),
        ))
        db.commit()
    return RedirectResponse(url="/masters", status_code=303)


@app.post("/masters/operations/{op_id}/delete")
def delete_master_operation(op_id: int, db: Session = Depends(get_db)):
    op = db.query(models.MasterOperation).filter(models.MasterOperation.id == op_id).first()
    if op:
        if op.transaction_id:
            tx = db.query(models.Transaction).filter(models.Transaction.id == op.transaction_id).first()
            if tx:
                db.delete(tx)
        db.delete(op)
        db.commit()
    return RedirectResponse(url="/masters", status_code=303)


@app.get("/masters/{master_id}/payslip", response_class=HTMLResponse)
def master_payslip(
    request: Request,
    master_id: int,
    year: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: Session = Depends(get_db),
):
    master = db.query(models.Master).filter(models.Master.id == master_id).first()
    if not master:
        return RedirectResponse(url="/masters", status_code=303)

    selected_year = str(date.today().year) if year is None else year
    selected_month = str(date.today().month) if month is None else month
    d_from = parse_opt_date(date_from)
    d_to = parse_opt_date(date_to)

    stat = compute_master_stats(master, selected_year, selected_month, d_from, d_to)
    return templates.TemplateResponse(
        request=request,
        name="payslip.html",
        context={
            "stat": stat,
            "period_label": build_period_label(selected_year, selected_month, d_from, d_to),
            "today_str": date.today().strftime("%d.%m.%Y"),
        },
    )


@app.get("/api/update/check")
def api_check_update():
    return check_for_updates()


@app.get("/api/update/status")
def api_update_status():
    """Кэш последней фоновой проверки обновлений (без запроса в сеть)."""
    return get_last_check() or {"ok": False, "error": "Проверка ещё не выполнялась"}


@app.post("/api/update/install")
async def api_install_update(body: dict):
    url = body.get("download_url")
    if not url:
        return {"ok": False, "error": "Нет ссылки на установщик"}
    return download_and_run_installer(url)


from app.integrations import register_integrations
register_integrations(app, templates)


from app.warehouse_import import register_warehouse_import
register_warehouse_import(app)


# ==================== АКТЫ ВЫПОЛНЕННЫХ РАБОТ, ГРУППОВАЯ ПЕЧАТЬ И ПЕЧАТЬ ОРГАНИЗАЦИИ ====================
import traceback as _tb
from datetime import date as _date_cls
from fastapi import Depends as _Depends, File as _File, Request as _Request, UploadFile as _UploadFile
from fastapi.responses import FileResponse as _FileResponse, HTMLResponse as _HTMLResponse, JSONResponse as _JSONResponse
from sqlalchemy.orm import Session as _Session, joinedload as _joinedload, selectinload as _selectinload
from app import models as _models
from app.database import get_db as _get_db

_STAMP_DIR = Path("app/static/stamps")
_STAMP_FILE_PNG = _STAMP_DIR / "company_stamp.png"
_STAMP_FILE_JPG = _STAMP_DIR / "company_stamp.jpg"


def _get_existing_stamp_path():
    if _STAMP_FILE_PNG.exists():
        return _STAMP_FILE_PNG
    if _STAMP_FILE_JPG.exists():
        return _STAMP_FILE_JPG
    return None


def _get_stamp_url() -> str:
    p = _get_existing_stamp_path()
    if not p:
        return ""
    return f"/api/stamp/image?v={int(p.stat().st_mtime)}"


@app.get("/api/stamp/image")
def api_stamp_image():
    p = _get_existing_stamp_path()
    if not p:
        return _JSONResponse({"ok": False, "error": "Печать не загружена"}, status_code=404)
    media = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    return _FileResponse(str(p), media_type=media)


@app.get("/api/stamp/status")
def api_stamp_status():
    p = _get_existing_stamp_path()
    return {
        "ok": True,
        "has_stamp": bool(p),
        "stamp_url": _get_stamp_url() if p else "",
    }


@app.post("/api/stamp/upload")
async def api_stamp_upload(file: _UploadFile = _File(...)):
    if not file or not file.filename:
        return {"ok": False, "error": "Выберите файл картинки печати (PNG или JPG)."}
    raw = await file.read()
    if not raw or len(raw) > 8 * 1024 * 1024:
        return {"ok": False, "error": "Файл пустой или больше 8 МБ."}

    _STAMP_DIR.mkdir(parents=True, exist_ok=True)
    for old in (_STAMP_FILE_PNG, _STAMP_FILE_JPG):
        if old.exists():
            old.unlink()

    ext = Path(file.filename).suffix.lower()
    if ext in (".jpg", ".jpeg"):
        _STAMP_FILE_JPG.write_bytes(raw)
    else:
        _STAMP_FILE_PNG.write_bytes(raw)

    return {
        "ok": True,
        "has_stamp": True,
        "stamp_url": _get_stamp_url(),
        "message": "Картинка печати сохранена. При печати или отправке документов можно включать и отключать её по желанию.",
    }


@app.post("/api/stamp/delete")
def api_stamp_delete():
    for old in (_STAMP_FILE_PNG, _STAMP_FILE_JPG):
        if old.exists():
            old.unlink()
    return {"ok": True, "has_stamp": False, "message": "Картинка печати удалена."}


def _load_orders_for_print(db: _Session, order_ids):
    q = db.query(_models.Order)
    if hasattr(_models.Order, "client"):
        q = q.options(_joinedload(_models.Order.client))
    if hasattr(_models.Order, "car"):
        q = q.options(_joinedload(_models.Order.car))
    if hasattr(_models.Order, "master"):
        q = q.options(_joinedload(_models.Order.master))
    if hasattr(_models.Order, "items"):
        if hasattr(_models.OrderItem, "part"):
            q = q.options(_selectinload(_models.Order.items).joinedload(_models.OrderItem.part))
        else:
            q = q.options(_selectinload(_models.Order.items))
    return q.filter(_models.Order.id.in_(order_ids)).order_by(_models.Order.id.asc()).all()


@app.get("/orders/{order_id}/act", response_class=_HTMLResponse)
def order_print_act(order_id: int, request: _Request, stamp: int = 0, db: _Session = _Depends(_get_db)):
    try:
        orders = _load_orders_for_print(db, [order_id])
        if not orders:
            return _HTMLResponse("<h3>Заказ-наряд не найден</h3>", status_code=404)
        order = orders[0]
        has_stamp = bool(_get_existing_stamp_path())
        return templates.TemplateResponse(
            request=request,
            name="print_act.html",
            context={
                "order": order,
                "today_str": _date_cls.today().strftime("%d.%m.%Y"),
                "stamp_url": _get_stamp_url() if has_stamp else "",
                "show_stamp": bool(stamp) and has_stamp,
            },
        )
    except Exception as e:
        err_txt = _tb.format_exc()
        return _HTMLResponse(
            f"<h3>Ошибка формирования акта: {e}</h3><pre style='background:#111;color:#f87171;padding:12px;overflow:auto;'>{err_txt}</pre>",
            status_code=500,
        )


@app.get("/orders/batch-print", response_class=_HTMLResponse)
def orders_batch_print(ids: str, request: _Request, doc_type: str = "act", stamp: int = 0, db: _Session = _Depends(_get_db)):
    try:
        order_ids = [int(p.strip()) for p in (ids or "").split(",") if p.strip().isdigit()]
        if not order_ids:
            return _HTMLResponse("<h3>Не выбраны заказ-наряды для групповой печати</h3>", status_code=400)

        orders = _load_orders_for_print(db, order_ids)
        titles = {
            "act": "Акты выполненных работ",
            "order": "Заказ-наряды",
            "upd": "Универсальные передаточные документы (УПД)",
        }
        has_stamp = bool(_get_existing_stamp_path())
        return templates.TemplateResponse(
            request=request,
            name="print_batch.html",
            context={
                "orders": orders,
                "doc_type": doc_type if doc_type in titles else "act",
                "doc_title": titles.get(doc_type, "Акты выполненных работ"),
                "today_str": _date_cls.today().strftime("%d.%m.%Y"),
                "stamp_url": _get_stamp_url() if has_stamp else "",
                "show_stamp": bool(stamp) and has_stamp,
            },
        )
    except Exception as e:
        err_txt = _tb.format_exc()
        return _HTMLResponse(
            f"<h3>Ошибка групповой печати: {e}</h3><pre style='background:#111;color:#f87171;padding:12px;overflow:auto;'>{err_txt}</pre>",
            status_code=500,
        )



# ==================== ПЕЧАТЬ В СЕРВИСЕ (УДАЛЁННО) ====================


@app.post("/orders/batch-print/service")
def orders_batch_print_service(
    ids: str = Form(""),
    doc_type: str = Form("act"),
    stamp: int = Form(1),
    db: Session = Depends(get_db),
):
    """Печатает выбранные документы на принтере компьютера, где запущена CRM."""
    from app import print_service
    from app.integrations import render_order_document

    order_ids = [int(p.strip()) for p in (ids or "").split(",") if p.strip().isdigit()]
    if not order_ids:
        return {"ok": False, "error": "Не выбраны заказ-наряды"}
    orders = _load_orders_for_print(db, order_ids)
    printed, errors = 0, []
    for o in orders:
        try:
            fname, doc_bytes, kind = render_order_document(templates, o, doc_type, include_stamp=bool(stamp))
            if kind != "pdf":
                errors.append(f"№{o.id}: нет браузера для PDF (Edge/Chrome/Яндекс)")
                continue
            queued = print_service.queue_to_disk(doc_bytes, doc_title=fname)
            if queued.get("ok"):
                printed += 1
                continue
            res = print_service.print_pdf_bytes(doc_bytes, doc_title=f"ZN-{o.id}")
            if res.get("ok"):
                printed += 1
            else:
                errors.append(f"№{o.id}: {res.get('error')}")
        except Exception as e:
            errors.append(f"№{o.id}: {e}")
    return {"ok": printed > 0, "printed": printed, "total": len(orders), "errors": errors}


@app.post("/orders/{order_id}/print/service")
def order_print_service(
    order_id: int,
    doc_type: str = Form("order"),
    stamp: int = Form(1),
    db: Session = Depends(get_db),
):
    """Печатает один документ заказа на принтере компьютера, где запущена CRM."""
    from app import print_service
    from app.integrations import render_order_document

    orders = _load_orders_for_print(db, [order_id])
    if not orders:
        return {"ok": False, "error": "Заказ-наряд не найден"}
    order = orders[0]
    try:
        fname, doc_bytes, kind = render_order_document(templates, order, doc_type, include_stamp=bool(stamp))
        if kind != "pdf":
            return {"ok": False, "error": "Не удалось сформировать PDF: на компьютере сервиса не найден браузер (Edge, Chrome или Яндекс.Браузер). Установите любой из них или укажите путь в integrations_config.json - ключ pdf_browser_path"}
        queued = print_service.queue_to_disk(doc_bytes, doc_title=fname)
        if queued.get("ok"):
            return {"ok": True, "message": f"{fname} → очередь печати на Диске — напечатается на компе сервиса", "printer": "print_queue"}
        res = print_service.print_pdf_bytes(doc_bytes, doc_title=f"ZN-{order_id}")
        if res.get("ok"):
            return {"ok": True, "message": f"{fname} → принтер: {res.get('printer') or 'по умолчанию'}", "printer": res.get("printer", "")}
        return {"ok": False, "error": res.get("error", "Ошибка печати")}
    except Exception as e:
        return {"ok": False, "error": f"Ошибка печати: {e}"}


# ==================== РЕДАКТИРОВАНИЕ ДАТЫ ОПЕРАЦИИ В ДДС ====================
@app.post("/api/finance/transaction/{tx_id}/date")
async def api_update_transaction_date(tx_id: int, body: dict, db: _Session = _Depends(_get_db)):

    from datetime import datetime as _dt_cls
    raw_date = (body.get("tx_date") or "").strip()
    if not raw_date:
        return {"ok": False, "error": "Укажите новую дату."}
    try:
        new_dt = _dt_cls.strptime(raw_date[:10], "%Y-%m-%d").date()
    except ValueError:
        return {"ok": False, "error": "Неверный формат даты."}

    tx = db.query(_models.Transaction).filter(_models.Transaction.id == tx_id).first()
    if not tx:
        return {"ok": False, "error": "Операция в ДДС не найдена."}

    tx.tx_date = new_dt

    # Если операция привязана к заказ-наряду — синхронизируем дату оплаты заказа (для отчётов и расчёта ЗП мастеров)
    order_id = getattr(tx, "order_id", None)
    if not order_id and getattr(tx, "description", None):
        m = re.search(r"ЗН-(\d+)", tx.description)
        if m:
            order_id = int(m.group(1))
    if order_id and hasattr(_models.Order, "paid_date"):
        ord_obj = db.query(_models.Order).filter(_models.Order.id == order_id).first()
        if ord_obj and ord_obj.status == "Оплачено":
            ord_obj.paid_date = new_dt

    db.commit()
    return {
        "ok": True,
        "tx_date": new_dt.isoformat(),
        "display_date": new_dt.strftime("%d.%m.%Y"),
        "message": f"Дата операции изменена на {new_dt.strftime('%d.%m.%Y')}.",
    }


# ==================== ЗАГРУЗКА ПОДПИСИ ИСПОЛНИТЕЛЯ ====================
_SIGN_FILE_PNG = _STAMP_DIR / "company_signature.png"
_SIGN_FILE_JPG = _STAMP_DIR / "company_signature.jpg"


def _get_existing_signature_path():
    if _SIGN_FILE_PNG.exists():
        return _SIGN_FILE_PNG
    if _SIGN_FILE_JPG.exists():
        return _SIGN_FILE_JPG
    return None


def _get_signature_url() -> str:
    p = _get_existing_signature_path()
    if not p:
        return ""
    return f"/api/signature/image?v={int(p.stat().st_mtime)}"


@app.get("/api/signature/image")
def api_signature_image():
    p = _get_existing_signature_path()
    if not p:
        return _JSONResponse({"ok": False, "error": "Подпись не загружена"}, status_code=404)
    media = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    return _FileResponse(str(p), media_type=media)


@app.get("/api/signature/status")
def api_signature_status():
    p = _get_existing_signature_path()
    return {
        "ok": True,
        "has_signature": bool(p),
        "signature_url": _get_signature_url() if p else "",
    }


@app.post("/api/signature/upload")
async def api_signature_upload(file: _UploadFile = _File(...)):
    if not file or not file.filename:
        return {"ok": False, "error": "Выберите файл картинки подписи (PNG или JPG)."}
    raw = await file.read()
    if not raw or len(raw) > 8 * 1024 * 1024:
        return {"ok": False, "error": "Файл пустой или больше 8 МБ."}

    _STAMP_DIR.mkdir(parents=True, exist_ok=True)
    for old in (_SIGN_FILE_PNG, _SIGN_FILE_JPG):
        if old.exists():
            old.unlink()

    ext = Path(file.filename).suffix.lower()
    if ext in (".jpg", ".jpeg"):
        _SIGN_FILE_JPG.write_bytes(raw)
    else:
        _SIGN_FILE_PNG.write_bytes(raw)

    return {
        "ok": True,
        "has_signature": True,
        "signature_url": _get_signature_url(),
        "message": "Картинка подписи сохранена.",
    }


@app.post("/api/signature/delete")
def api_signature_delete():
    for old in (_SIGN_FILE_PNG, _SIGN_FILE_JPG):
        if old.exists():
            old.unlink()
    return {"ok": True, "has_signature": False, "message": "Картинка подписи удалена."}


# ==================== ЗАРПЛАТА ЗА ТЕКУЩИЙ МЕСЯЦ И ДОЛГ ПЕРЕД СОТРУДНИКАМИ ====================
@app.get("/api/masters/salary-summary")
def api_masters_salary_summary(db: _Session = _Depends(_get_db)):
    from datetime import date as _d_cls
    today = _d_cls.today()
    month_start = today.replace(day=1)

    masters = db.query(_models.Master).all() if hasattr(_models, "Master") else []
    orders = db.query(_models.Order).all() if hasattr(_models, "Order") else []
    txs = db.query(_models.Transaction).all() if hasattr(_models, "Transaction") else []

    rows = []
    total_debt_all = 0.0
    total_month_earned_all = 0.0

    for m in masters:
        m_name = getattr(m, "name", "") or getattr(m, "full_name", "") or f"Мастер #{m.id}"
        m_rate = float(getattr(m, "percent", 0) or getattr(m, "salary_percent", 0) or 0)

        month_earned = 0.0
        total_earned = 0.0

        for o in orders:
            if getattr(o, "master_id", None) != m.id:
                continue
            if getattr(o, "status", "") not in ("Оплачено", "Выполнен", "Закрыт"):
                continue

            sal = float(getattr(o, "master_salary", 0) or 0)
            if sal <= 0 and m_rate > 0:
                work_sum = float(getattr(o, "work_total", 0) or getattr(o, "client_total", 0) or 0)
                sal = round(work_sum * m_rate / 100.0, 2)

            o_dt = getattr(o, "paid_date", None) or getattr(o, "completed_date", None) or getattr(o, "created_date", None)
            if hasattr(o_dt, "date"):
                o_dt = o_dt.date()

            total_earned += sal
            if o_dt and o_dt >= month_start:
                month_earned += sal

        month_paid = 0.0
        total_paid = 0.0
        name_low = m_name.lower().strip()
        for t in txs:
            ttype = (getattr(t, "tx_type", "") or getattr(t, "type", "") or "").lower()
            if "расход" not in ttype and "expense" not in ttype and "out" not in ttype:
                continue
            cat = (getattr(t, "category", "") or "").lower()
            desc = (getattr(t, "description", "") or "").lower()
            is_salary_tx = ("зп" in cat or "зарплат" in cat or "зп" in desc or "зарплат" in desc)
            if not is_salary_tx:
                continue
            if name_low and name_low not in desc and getattr(t, "master_id", None) != m.id:
                continue

            amt = abs(float(getattr(t, "amount", 0) or 0))
            t_dt = getattr(t, "tx_date", None) or getattr(t, "date", None)
            if hasattr(t_dt, "date"):
                t_dt = t_dt.date()

            total_paid += amt
            if t_dt and t_dt >= month_start:
                month_paid += amt

        debt = round(max(0.0, total_earned - total_paid), 2)
        past_debt = round(max(0.0, (total_earned - month_earned) - (total_paid - month_paid)), 2)
        total_debt_all += debt
        total_month_earned_all += month_earned

        rows.append({
            "id": m.id,
            "name": m_name,
            "month_earned": round(month_earned, 2),
            "month_paid": round(month_paid, 2),
            "past_debt": past_debt,
            "total_debt": debt,
        })

    return {
        "ok": True,
        "month_label": today.strftime("%m.%Y"),
        "total_debt": round(total_debt_all, 2),
        "total_month_earned": round(total_month_earned_all, 2),
        "masters": rows,
    }
