from datetime import date
from typing import List, Optional
from fastapi import FastAPI, Request, Depends, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.database import Base, engine, SessionLocal, get_db
from app import models

Base.metadata.create_all(bind=engine)

app = FastAPI(title="ГазельСервисСпб CRM")
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")


def format_rub(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ") + " ₽"


templates.env.filters["rub"] = format_rub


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


@app.get("/")
def root():
    return RedirectResponse(url="/orders", status_code=303)


@app.get("/orders", response_class=HTMLResponse)
def orders_page(request: Request, status: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(models.Order).order_by(models.Order.id.desc())
    if status:
        query = query.filter(models.Order.status == status)
    orders = query.all()
    masters = db.query(models.Master).all()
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


@app.get("/finance", response_class=HTMLResponse)
def finance_page(request: Request, db: Session = Depends(get_db)):
    txs = db.query(models.Transaction).order_by(models.Transaction.tx_date.desc(), models.Transaction.id.desc()).all()
    balances = {acc: 0.0 for acc in models.ACCOUNTS}
    for tx in txs:
        if tx.account in balances:
            balances[tx.account] += tx.amount if tx.tx_type == "Приход" else -tx.amount
    balances = {k: round(v, 2) for k, v in balances.items()}
    total_balance = round(sum(v for k, v in balances.items() if k != "Внешние средства"), 2)

    return templates.TemplateResponse(
        request=request,
        name="finance.html",
        context={
            "page_title": "Финансы (ДДС)",
            "active": "finance",
            "transactions": txs,
            "balances": balances,
            "total_balance": total_balance,
            "accounts": models.ACCOUNTS,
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
    description: str = Form(""),
    db: Session = Depends(get_db),
):
    db.add(models.Transaction(
        tx_date=tx_date,
        account=account,
        tx_type=tx_type,
        amount=round(amount, 2),
        category=category.strip() or "Прочее",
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
    db: Session = Depends(get_db),
):
    if from_account != to_account and amount > 0:
        desc = f"Перемещение ДС ({from_account} → {to_account})"
        db.add(models.Transaction(tx_date=tx_date, account=from_account, tx_type="Расход", amount=round(amount, 2), category="Перемещение ДС", description=desc))
        db.add(models.Transaction(tx_date=tx_date, account=to_account, tx_type="Приход", amount=round(amount, 2), category="Перемещение ДС", description=desc))
        db.commit()
    return RedirectResponse(url="/finance", status_code=303)


@app.get("/masters", response_class=HTMLResponse)
def masters_page(request: Request, db: Session = Depends(get_db)):
    masters = db.query(models.Master).all()
    stats = []
    for m in masters:
        paid = [o for o in m.orders if o.status == "Оплачено"]
        stats.append({
            "master": m,
            "total_orders": len(m.orders),
            "paid_orders": len(paid),
            "salary_total": round(sum(o.master_salary for o in paid), 2),
        })
    return templates.TemplateResponse(
        request=request,
        name="masters.html",
        context={
            "page_title": "Мастера",
            "active": "masters",
            "master_stats": stats,
        },
    )


@app.post("/masters/add")
def add_master(name: str = Form(...), default_percent: float = Form(40.0), db: Session = Depends(get_db)):
    if name.strip():
        db.add(models.Master(name=name.strip(), default_percent=default_percent))
        db.commit()
    return RedirectResponse(url="/masters", status_code=303)
    
@app.post("/masters/{master_id}/percent")
def update_master_percent(master_id: int, default_percent: float = Form(...), db: Session = Depends(get_db)):
    master = db.query(models.Master).filter(models.Master.id == master_id).first()
    if master:
        master.default_percent = default_percent
        db.commit()
    return RedirectResponse(url="/masters", status_code=303)


@app.post("/orders/{order_id}/percent")
def update_order_percent(order_id: int, master_percent: float = Form(...), db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if order:
        order.master_percent = master_percent
        db.commit()
    return RedirectResponse(url="/orders", status_code=303)