from datetime import date
from sqlalchemy import Column, Integer, String, Float, Date, Boolean, ForeignKey
from sqlalchemy.orm import relationship
from app.database import Base

ORDER_STATUSES = ["В работе", "Ожидает оплаты", "Оплачено"]
FOUNDER_ACCOUNTS = ["Личные: А. Дубина", "Личные: А. Зайцев"]
ACCOUNTS = ["Наличные", "Расчетный счет", "Перевод", "Терминал"] + FOUNDER_ACCOUNTS


class Master(Base):
    __tablename__ = "masters"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    default_percent = Column(Float, default=40.0)
    phone = Column(String, default="")
    hire_date = Column(Date, nullable=True)
    bank_details = Column(String, default="")
    notes = Column(String, default="")
    is_active = Column(Boolean, default=True)

    orders = relationship("Order", back_populates="master")
    operations = relationship("MasterOperation", back_populates="master", cascade="all, delete-orphan")


class Order(Base):
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True, index=True)
    created_date = Column(Date, default=date.today)
    car_number = Column(String, nullable=False)
    master_id = Column(Integer, ForeignKey("masters.id"), nullable=False)
    master_percent = Column(Float, default=40.0)
    discount_percent = Column(Float, default=0.0)
    status = Column(String, default="В работе")
    payment_account = Column(String, default="Расчетный счет")
    paid_date = Column(Date, nullable=True)
    comment = Column(String, default="")

    master = relationship("Master", back_populates="orders")
    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")

    @property
    def work_total(self) -> float:
        return round(sum(i.work_price for i in self.items), 2)

    @property
    def parts_buy_total(self) -> float:
        return round(sum(i.part_buy_price for i in self.items), 2)

    @property
    def parts_sell_total(self) -> float:
        return round(sum(i.part_sell_price for i in self.items), 2)

    @property
    def parts_margin(self) -> float:
        return round(self.parts_sell_total - self.parts_buy_total, 2)

    @property
    def client_total(self) -> float:
        discounted_work = self.work_total * (1 - (self.discount_percent or 0.0) / 100.0)
        return round(discounted_work + self.parts_sell_total, 2)

    @property
    def master_salary(self) -> float:
        return round(self.work_total * (self.master_percent or 0.0) / 100.0, 2)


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
    tx_date = Column(Date, default=date.today)
    account = Column(String, nullable=False)
    tx_type = Column(String, nullable=False)  # Приход / Расход
    amount = Column(Float, nullable=False)
    category = Column(String, default="Прочее")
    description = Column(String, default="")
    car_number = Column(String, default="")
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True)


class MasterOperation(Base):
    __tablename__ = "master_operations"

    id = Column(Integer, primary_key=True, index=True)
    master_id = Column(Integer, ForeignKey("masters.id"), nullable=False)
    op_date = Column(Date, default=date.today, nullable=False)
    op_type = Column(String, nullable=False)  # Выплата ЗП / Аванс / Премия / Удержание
    amount = Column(Float, nullable=False)
    account = Column(String, default="")
    comment = Column(String, default="")
    transaction_id = Column(Integer, ForeignKey("transactions.id"), nullable=True)

    master = relationship("Master", back_populates="operations")

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, nullable=False, index=True)
    password_hash = Column(String, nullable=False)
    role = Column(String, default="viewer")  # admin / viewer
