from datetime import date, datetime
from sqlalchemy import Column, Integer, String, Float, Date, DateTime, Text, Boolean, ForeignKey
from sqlalchemy.orm import relationship
from app.database import Base

ORDER_STATUSES = ["Записан", "В работе", "Ожидает оплаты", "Оплачено", "Отменен"]
CLIENT_TYPES = ["Физлицо", "ИП", "Юридическое лицо"]
PART_CATEGORIES = ["Запчасти", "Масла и жидкости", "Фильтры", "Расходники", "Шины и диски", "Прочее"]
FOUNDER_ACCOUNTS = ["Личные: А. Дубина", "Личные: А. Зайцев"]
ACCOUNTS = ["Наличные", "Расчетный счет"] + FOUNDER_ACCOUNTS


class Client(Base):
    __tablename__ = "clients"

    id = Column(Integer, primary_key=True, index=True)
    client_type = Column(String, default="Физлицо")
    name = Column(String, nullable=False)
    inn = Column(String, default="")
    kpp = Column(String, default="")
    ogrn = Column(String, default="")
    phone = Column(String, default="")
    email = Column(String, default="")
    address = Column(String, default="")
    bank_details = Column(String, default="")
    notes = Column(String, default="")
    edited_by = Column(String(60), default="")

    cars = relationship("ClientCar", back_populates="client", cascade="all, delete-orphan")
    orders = relationship("Order", back_populates="client")

    @property
    def debt_total(self) -> float:
        return round(
            sum(
                max(0.0, o.client_total - o.advance_total)
                for o in self.orders
                if o.status == "Ожидает оплаты"
            ),
            2,
        )


class ClientCar(Base):
    __tablename__ = "client_cars"

    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    car_number = Column(String, nullable=False)
    car_model = Column(String, default="")
    vin = Column(String, default="")
    year = Column(String, default="")
    color = Column(String, default="")

    client = relationship("Client", back_populates="cars")


class Part(Base):
    __tablename__ = "parts"

    id = Column(Integer, primary_key=True, index=True)
    internal_code = Column(String, default="", index=True)  # Внутренний номер
    sku = Column(String, default="", index=True)            # Артикул производителя
    name = Column(String, nullable=False, index=True)
    category = Column(String, default="Запчасти")
    unit = Column(String, default="шт")
    quantity = Column(Float, default=0.0)
    min_quantity = Column(Float, default=0.0)
    is_controlled = Column(Boolean, default=False)          # Целенаправленный контроль остатка
    buy_price = Column(Float, default=0.0)                  # Цена покупки
    sell_price = Column(Float, default=0.0)                 # Цена продажи
    last_supply_date = Column(Date, nullable=True)          # Дата последней поставки
    last_invoice_number = Column(String, default="")        # Номер накладной последней поставки
    location = Column(String, default="")
    notes = Column(String, default="")
    edited_by = Column(String(60), default="")

    movements = relationship("StockMovement", back_populates="part", cascade="all, delete-orphan")

    @property
    def needs_reorder(self) -> bool:
        if not self.is_controlled:
            return False
        threshold = self.min_quantity if (self.min_quantity or 0.0) > 0 else 1.0
        return (self.quantity or 0.0) <= threshold


class StockMovement(Base):
    __tablename__ = "stock_movements"

    id = Column(Integer, primary_key=True, index=True)
    part_id = Column(Integer, ForeignKey("parts.id"), nullable=False)
    move_date = Column(Date, default=date.today)            # Дата поставки / движения
    move_type = Column(String, nullable=False)              # Приход / Расход (ЗН) / Списание / Возврат (ЗН)
    quantity = Column(Float, nullable=False)
    buy_price = Column(Float, default=0.0)
    sell_price = Column(Float, default=0.0)
    payment_method = Column(String, default="")             # Безналичный расчет / Наличные / Личные...
    invoice_number = Column(String, default="")             # Номер накладной
    supplier = Column(String, default="")
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True)
    transaction_id = Column(Integer, ForeignKey("transactions.id"), nullable=True)
    comment = Column(String, default="")

    part = relationship("Part", back_populates="movements")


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
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=True)
    car_id = Column(Integer, ForeignKey("client_cars.id"), nullable=True)
    car_number = Column(String, nullable=False)
    car_model = Column(String, default="")
    vin = Column(String, default="")
    mileage = Column(String, default="")
    complaint = Column(String, default="")

    master_id = Column(Integer, ForeignKey("masters.id"), nullable=False)
    master_percent = Column(Float, default=40.0)
    discount_percent = Column(Float, default=0.0)
    status = Column(String, default="Записан")
    payment_account = Column(String, default="Расчетный счет")
    paid_date = Column(Date, nullable=True)
    comment = Column(String, default="")
    stock_deducted = Column(Boolean, default=False)
    edited_by = Column(String(60), default="")

    client = relationship("Client", back_populates="orders")
    car = relationship("ClientCar")
    master = relationship("Master", back_populates="orders")
    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")
    payments = relationship("OrderPayment", back_populates="order", cascade="all, delete-orphan")

    @property
    def work_total(self) -> float:
        return round(sum((i.work_price or 0.0) * (i.work_qty or 1.0) for i in self.items), 2)

    @property
    def parts_buy_total(self) -> float:
        return round(
            sum(
                0.0 if getattr(i, "is_client_part", False) else (i.part_buy_price or 0.0) * (i.part_qty or 1.0)
                for i in self.items
            ),
            2,
        )

    @property
    def parts_sell_total(self) -> float:
        return round(
            sum(
                0.0 if getattr(i, "is_client_part", False) else (i.part_sell_price or 0.0) * (i.part_qty or 1.0)
                for i in self.items
            ),
            2,
        )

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

    @property
    def advance_total(self) -> float:
        return round(sum((p.amount or 0.0) for p in self.payments), 2)


class OrderItem(Base):
    __tablename__ = "order_items"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    part_id = Column(Integer, ForeignKey("parts.id"), nullable=True)
    work_name = Column(String, default="")
    work_qty = Column(Float, default=1.0)
    work_price = Column(Float, default=0.0)
    part_name = Column(String, default="")
    part_qty = Column(Float, default=1.0)
    part_buy_price = Column(Float, default=0.0)
    part_sell_price = Column(Float, default=0.0)
    is_client_part = Column(Boolean, default=False)
    part_source = Column(String(10), default="warehouse")
    spend_account = Column(String(60), default="")

    order = relationship("Order", back_populates="items")
    part = relationship("Part")


class OrderPayment(Base):
    """Авансы / частичные оплаты клиента по заказ-наряду."""

    __tablename__ = "order_payments"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    pay_date = Column(Date, default=date.today)
    amount = Column(Float, nullable=False)
    account = Column(String, nullable=False)                 # Счёт, на который внесены деньги
    comment = Column(String, default="")
    transaction_id = Column(Integer, ForeignKey("transactions.id"), nullable=True)

    order = relationship("Order", back_populates="payments")


class Transaction(Base):
    __tablename__ = "transactions"

    id = Column(Integer, primary_key=True, index=True)
    tx_date = Column(Date, default=date.today)
    account = Column(String, nullable=False)
    tx_type = Column(String, nullable=False)
    amount = Column(Float, nullable=False)
    category = Column(String, default="Прочее")
    description = Column(String, default="")
    car_number = Column(String, default="")
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True)
    edited_by = Column(String(60), default="")


class MasterOperation(Base):
    __tablename__ = "master_operations"

    id = Column(Integer, primary_key=True, index=True)
    master_id = Column(Integer, ForeignKey("masters.id"), nullable=False)
    op_date = Column(Date, default=date.today, nullable=False)
    op_type = Column(String, nullable=False)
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
    role = Column(String, default="viewer")


class Note(Base):
    __tablename__ = "notes"

    id = Column(Integer, primary_key=True, index=True)
    text = Column(Text, nullable=False)
    done = Column(Boolean, default=False)
    pinned = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.now)


class ServiceWork(Base):
    __tablename__ = "service_works"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, index=True)      # Наименование работы
    category = Column(String, default="Работы")             # Группа (секция прайса)
    price = Column(Float, default=0.0)                      # Цена по прайсу
    unit = Column(String, default="усл")                    # Единица (усл / нормо-час / шт)
    notes = Column(String, default="")                      # Примечание


class DeviceInfo(Base):
    __tablename__ = "device_info"

    id = Column(Integer, primary_key=True)
    device_id = Column(String, default="")                  # Маркер устройства (имя ПК или заданное имя)
    device_mode = Column(String, default="dev")             # dev / installed
    last_sync = Column(String, default="")                  # Время последнего события синхронизации
    last_action = Column(String, default="")                # push / pull / restore / manual push


class ChangeLog(Base):
    """Журнал изменений: кто, когда и что менял (маркер «внесла Алиса»)."""

    __tablename__ = "change_log"

    id = Column(Integer, primary_key=True, index=True)
    ts = Column(DateTime, default=datetime.now)
    author = Column(String(60), default="")
    entity = Column(String(30), default="")
    entity_id = Column(Integer, nullable=True)
    action = Column(String(20), default="")
    details = Column(Text, default="")

# ================== Планер «ОБЛАСТИ» (добавлено 21.12.2026) ==================

PLANNER_ZONES = ["Маркетинг", "Клиенты и сервис", "Склад и закупки", "Финансы", "Оборудование и помещение", "Персонал"]
PLANNER_PRIORITIES = ["высокий", "обычный", "низкий"]
PLANNER_STATUSES = ["план", "в работе", "сделано", "не удалось"]


class PlannerGoal(Base):
    __tablename__ = "planner_goals"

    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)
    zone = Column(String(40), default="Маркетинг")
    description = Column(Text, default="")
    metric_type = Column(String(30), default="new_clients")  # new_clients | orders | manual
    target_value = Column(Float, default=0.0)
    period_start = Column(Date, nullable=True)
    period_end = Column(Date, nullable=True)
    created_date = Column(Date, default=date.today)
    created_by = Column(String(60), default="")

    tasks = relationship("PlannerTask", back_populates="goal", cascade="all, delete-orphan")


class PlannerTask(Base):
    __tablename__ = "planner_tasks"

    id = Column(Integer, primary_key=True)
    created_date = Column(Date, default=date.today)
    zone = Column(String(40), default="Маркетинг")
    priority = Column(String(20), default="обычный")
    title = Column(String(200), nullable=False)
    description = Column(Text, default="")
    status = Column(String(20), default="план")
    result = Column(Text, default="")  # Итог
    done_date = Column(Date, nullable=True)
    deadline = Column(Date, nullable=True)
    goal_id = Column(Integer, ForeignKey("planner_goals.id"), nullable=True)
    created_by = Column(String(60), default="")

    goal = relationship("PlannerGoal", back_populates="tasks")

# ================== конец блока Планер ==================

# ================== Склад 2.0 (добавлено 25.12.2026) ==================

PART2_CATEGORIES = [
    "Запчасти",
    "Инструменты",
    "Материалы и спецоснастка",
    "Технические жидкости (на розлив)",
    "Моторные масла (на розлив)",
    "Комплект",
    "Шины",
    "Прочее",
]


class Part2(Base):
    """Карточка номенклатуры Склада 2.0. Остаток = сумма партий."""

    __tablename__ = "parts2"

    id = Column(Integer, primary_key=True, index=True)
    internal_code = Column(String, default="", index=True)   # ГЗ-2xxxx
    article = Column(String, default="", index=True)         # Артикул производителя
    name = Column(String, nullable=False, index=True)
    category = Column(String, default="Запчасти")
    unit = Column(String, default="шт")
    buy_price = Column(Float, default=0.0)                   # текущая закупочная цена
    sell_price = Column(Float, default=0.0)                  # текущая продажная цена
    min_qty = Column(Float, default=0.0)
    ref_stock = Column(Float, default=0.0)                   # справочный остаток из выгрузки 1С (для инвентаризации)
    note = Column(String, default="")
    active = Column(Boolean, default=True)
    created_at = Column(String, default="")
    edited_by = Column(String(60), default="")

    lots = relationship("Part2Lot", back_populates="part", cascade="all, delete-orphan")

    @property
    def stock(self) -> float:
        return round(sum((l.qty or 0.0) for l in self.lots), 3)


class Part2Lot(Base):
    """Партия товара — единица учёта Склада 2.0."""

    __tablename__ = "part2_lots"

    id = Column(Integer, primary_key=True, index=True)
    part_id = Column(Integer, ForeignKey("parts2.id"), nullable=False, index=True)
    qty = Column(Float, default=0.0)
    buy_price = Column(Float, default=0.0)
    sell_price = Column(Float, default=0.0)
    source = Column(String, default="manual")   # import | inventory | receipt | manual
    source_ref = Column(String, default="")     # номер накладной / комментарий
    created_at = Column(String, default="")
    edited_by = Column(String(60), default="")

    part = relationship("Part2", back_populates="lots")

# ================== конец блока Склад 2.0 ==================
