from datetime import date
from sqlalchemy import Column, Integer, String, Float, Date, ForeignKey
from sqlalchemy.orm import relationship
from app.database import Base

ACCOUNTS = [
    "Наличные",
    "Расчетный счет",
    "Перевод",
    "Терминал",
    "Внешние средства",
]

ORDER_STATUSES = [
    "В работе",
    "Ожидает оплаты",
    "Оплачено",
]


class Master(Base):
    __tablename__ = "masters"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False)
    default_percent = Column(Float, default=40.0)

    orders = relationship("Order", back_populates="master")


class Order(Base):
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True, index=True)
    created_date = Column(Date, default=date.today, nullable=False)
    car_number = Column(String, nullable=False)
    master_id = Column(Integer, ForeignKey("masters.id"), nullable=False)
    master_percent = Column(Float, default=40.0)
    discount_percent = Column(Float, default=0.0)
    status = Column(String, default="В работе", nullable=False)
    payment_account = Column(String, default="Расчетный счет")
    paid_date = Column(Date, nullable=True)
    comment = Column(String, default="")

    master = relationship("Master", back_populates="orders")
    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")
    transactions = relationship("Transaction", back_populates="order", cascade="all, delete-orphan")

    @property
    def work_total(self) -> float:
        return round(sum(item.work_price for item in self.items), 2)

    @property
    def parts_buy_total(self) -> float:
        return round(sum(item.part_buy_price for item in self.items), 2)

    @property
    def parts_sell_total(self) -> float:
        return round(sum(item.part_sell_price for item in self.items), 2)

    @property
    def parts_margin(self) -> float:
        return round(self.parts_sell_total - self.parts_buy_total, 2)

    @property
    def client_total(self) -> float:
        work_with_discount = self.work_total * (1 - self.discount_percent / 100)
        return round(work_with_discount + self.parts_sell_total, 2)

    @property
    def master_salary(self) -> float:
        work_with_discount = self.work_total * (1 - self.discount_percent / 100)
        return round(work_with_discount * (self.master_percent / 100), 2)


class OrderItem(Base):
    __tablename__ = "order_items"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    work_name = Column(String, default="")
    part_name = Column(String, default="")
    work_price = Column(Float, default=0.0)
    part_buy_price = Column(Float, default=0.0)
    part_sell_price = Column(Float, default=0.0)

    order = relationship("Order", back_populates="items")


class Transaction(Base):
    __tablename__ = "transactions"

    id = Column(Integer, primary_key=True, index=True)
    tx_date = Column(Date, default=date.today, nullable=False)
    account = Column(String, nullable=False)
    tx_type = Column(String, nullable=False)  # "Приход" или "Расход"
    amount = Column(Float, nullable=False)
    category = Column(String, default="Прочее")
    description = Column(String, default="")
    car_number = Column(String, default="")
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True)

    order = relationship("Order", back_populates="transactions")