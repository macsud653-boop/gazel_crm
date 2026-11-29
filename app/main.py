from app.updater import check_for_updates, download_and_run_installer, APP_VERSION
from pathlib import Path
from datetime import date, datetime
from typing import List, Optional
from urllib.parse import urlencode
from fastapi import FastAPI, Request, Depends, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import Base, engine, SessionLocal, get_db
from app import models, auth, sync_ydisk

Base.metadata.create_all(bind=engine)


def migrate_db():
    """Безопасно добавляет новые колонки в существующую gazel.db без потери данных."""
    with engine.begin() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(masters)"))}
        additions = [
            ("phone", "VARCHAR DEFAULT ''"),
            ("hire_date", "DATE"),
            ("bank_details", "VARCHAR DEFAULT ''"),
            ("notes", "VARCHAR DEFAULT ''"),
            ("is_active", "BOOLEAN DEFAULT 1"),
        ]
        for col_name, col_def in additions:
            if col_name not in cols:
                conn.execute(text(f"ALTER TABLE masters ADD COLUMN {col_name} {col_def}"))


migrate_db()

app = FastAPI(title="ГазельСервисСпб CRM")
import sys as _sys
from pathlib import Path
_base_dir = Path(getattr(_sys, "_MEIPASS", "."))
app.mount("/static", StaticFiles(directory=str(_base_dir / "app" / "static"), check_dir=False), name="static")
import sys as _sys
_base_dir = Path(getattr(_sys, "_MEIPASS", "."))
templates = Jinja2Templates(directory=str(_base_dir / "app" / "templates"))


def format_rub(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ") + " ₽"


templates.env.filters["rub"] = format_rub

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
    try:
        return datetime.strptime(val.strip()[:10], "%Y-%m-%d").date()
    except ValueError:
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


def sync_order_payment_tx(db: Session, order: models.Order):
    existing = db.query(models.Transaction).filter(models.Transaction.order_id == order.id).first()
    if order.status == "Оплачено":
        if not order.paid_date:
            order.paid_date = date.today()
        if existing:
            existing.amount = order.client_total
            existing.account = order.payment_account
            existing.tx_date = order.paid_date
        else:
            db.add(models.Transaction(
                tx_date=order.paid_date,
                account=order.payment_account,
                tx_type="Приход",
                amount=order.client_total,
                category="Оплата ремонта",
                description=f"Оплата ремонта авто {order.car_number} ({order.master.name})",
                car_number=order.car_number,
                order_id=order.id,
            ))
    else:
        if existing:
            db.delete(existing)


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
        if request.method == "POST" and path != "/logout" and request.state.user.role != "admin":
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
    return RedirectResponse(url="/orders", status_code=303)


@app.get("/orders", response_class=HTMLResponse)
def orders_page(request: Request, status: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(models.Order).order_by(models.Order.id.desc())
    if status:
        query = query.filter(models.Order.status == status)
    orders = query.all()
    masters = db.query(models.Master).filter(models.Master.is_active == True).all()
    return templates.TemplateResponse(
        request=request,
        name="orders.html",
        context={
            "page_title": "Заказ-наряды",
            "active": "orders",
            "orders": orders,
            "masters": masters,
            "statuses": models.ORDER_STATUSES,
            "accounts": models.ACCOUNTS,
            "current_status": status,
        },
    )


@app.post("/orders/create")
def create_order(
    car_number: str = Form(...),
    master_id: int = Form(...),
    master_percent: float = Form(40.0),
    discount_percent: float = Form(0.0),
    status: str = Form("В работе"),
    payment_account: str = Form("Расчетный счет"),
    work_name: List[str] = Form([]),
    part_name: List[str] = Form([]),
    work_price: List[float] = Form([]),
    part_buy_price: List[float] = Form([]),
    part_sell_price: List[float] = Form([]),
    db: Session = Depends(get_db),
):
    order = models.Order(
        car_number=car_number.strip().upper(),
        master_id=master_id,
        master_percent=master_percent,
        discount_percent=discount_percent,
        status=status,
        payment_account=payment_account,
        paid_date=date.today() if status == "Оплачено" else None,
    )
    db.add(order)
    db.flush()

    for i in range(len(work_name)):
        if work_name[i].strip() or (i < len(part_name) and part_name[i].strip()):
            db.add(models.OrderItem(
                order_id=order.id,
                work_name=work_name[i].strip(),
                part_name=part_name[i].strip() if i < len(part_name) else "",
                work_price=work_price[i] if i < len(work_price) else 0.0,
                part_buy_price=part_buy_price[i] if i < len(part_buy_price) else 0.0,
                part_sell_price=part_sell_price[i] if i < len(part_sell_price) else 0.0,
            ))

    db.flush()
    db.refresh(order)
    sync_order_payment_tx(db, order)
    db.commit()
    return RedirectResponse(url="/orders", status_code=303)


@app.post("/orders/{order_id}/status")
def update_order_status(order_id: int, status: str = Form(...), db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if order:
        order.status = status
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


@app.get("/finance", response_class=HTMLResponse)
def finance_page(
    request: Request,
    year: Optional[str] = None,
    month: Optional[str] = None,
    account: Optional[str] = None,
    tx_type: Optional[str] = None,
    q: Optional[str] = None,
    db: Session = Depends(get_db),
):
    all_txs = db.query(models.Transaction).order_by(
        models.Transaction.tx_date.desc(), models.Transaction.id.desc()
    ).all()

    balances = {acc: 0.0 for acc in models.ACCOUNTS}
    years_set = {date.today().year}
    for tx in all_txs:
        years_set.add(tx.tx_date.year)
        if tx.account in balances:
            balances[tx.account] += tx.amount if tx.tx_type == "Приход" else -tx.amount
    balances = {k: round(v, 2) for k, v in balances.items()}
    total_balance = round(sum(v for k, v in balances.items() if k not in models.FOUNDER_ACCOUNTS), 2)

    selected_year = str(date.today().year) if year is None else year
    selected_month = str(date.today().month) if month is None else month

    filtered = []
    q_clean = (q or "").strip().lower()
    for tx in all_txs:
        if selected_year and selected_year != "all" and str(tx.tx_date.year) != selected_year:
            continue
        if selected_month and selected_month != "all" and str(tx.tx_date.month) != selected_month:
            continue
        if account and tx.account != account:
            continue
        if tx_type and tx.tx_type != tx_type:
            continue
        if q_clean:
            haystack = f"{tx.description} {tx.category} {tx.car_number}".lower()
            if q_clean not in haystack:
                continue
        filtered.append(tx)

    period_income = round(sum(t.amount for t in filtered if t.tx_type == "Приход"), 2)
    period_expense = round(sum(t.amount for t in filtered if t.tx_type == "Расход"), 2)
    period_net = round(period_income - period_expense, 2)

    return templates.TemplateResponse(
        request=request,
        name="finance.html",
        context={
            "page_title": "Финансы (ДДС)",
            "active": "finance",
            "transactions": filtered,
            "balances": balances,
            "total_balance": total_balance,
            "period_income": period_income,
            "period_expense": period_expense,
            "period_net": period_net,
            "accounts": models.ACCOUNTS,
            "categories": FINANCE_CATEGORIES,
            "years": sorted(years_set, reverse=True),
            "months": MONTH_NAMES,
            "selected_year": selected_year,
            "selected_month": selected_month,
            "selected_account": account or "",
            "selected_type": tx_type or "",
            "search_q": q or "",
            "today": date.today().isoformat(),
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
    db.add(models.Transaction(
        tx_date=tx_date,
        account=account,
        tx_type=tx_type,
        amount=round(amount, 2),
        category=category.strip() or "Прочее",
        car_number=car_number.strip().upper(),
        description=description.strip(),
    ))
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


@app.post("/api/update/install")
async def api_install_update(body: dict):
    url = body.get("download_url")
    if not url:
        return {"ok": False, "error": "Нет ссылки на установщик"}
    return download_and_run_installer(url)
