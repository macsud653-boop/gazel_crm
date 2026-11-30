from pathlib import Path
import shutil
import sys

TEMPLATES_DIR = Path("app") / "templates"

if not TEMPLATES_DIR.is_dir():
    print("Ошибка: папка app/templates не найдена. Запускайте скрипт из корня проекта (рядом с desktop.py).")
    sys.exit(1)


def backup_file(path: Path):
    if path.exists():
        bak = path.with_suffix(path.suffix + ".bak_step3")
        shutil.copy2(path, bak)


# 1. Патчим app/templates/base.html
base_path = TEMPLATES_DIR / "base.html"
if base_path.exists():
    backup_file(base_path)
    base_html = base_path.read_text(encoding="utf-8")

    # Добавляем иконку клиентов в узкую левую панель (.icon-rail)
    rail_target = '<a href="/finance" class="rail-btn" title="Финансы (ДДС)" data-path="/finance">'
    rail_clients = (
        '<a href="/clients" class="rail-btn" title="Клиенты и авто" data-path="/clients">\n'
        '    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">'
        '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/>'
        '<line x1="19" y1="8" x2="19" y2="14"/><line x1="22" y1="11" x2="16" y2="11"/></svg>\n'
        '  </a>\n  '
    )
    if 'href="/clients"' not in base_html and rail_target in base_html:
        base_html = base_html.replace(rail_target, rail_clients + rail_target, 1)

    # Добавляем ссылку "Клиенты и авто" в основное меню
    nav_target = '<a href="/orders" class="nav-link {% if active == \'orders\' %}active{% endif %}">Заказ-наряды</a>'
    nav_replacement = (
        nav_target
        + '\n  <a href="/clients" class="nav-link {% if active == \'clients\' %}active{% endif %}">Клиенты и авто</a>'
    )
    if 'href="/clients"' not in base_html and nav_target in base_html:
        base_html = base_html.replace(nav_target, nav_replacement, 1)

    # Обновляем быстрый поиск в таблице заказов, чтобы искал и по колонке авто, и по клиенту
    old_search = 'const plateText = normPlate(cells[0] ? cells[0].textContent : "");'
    new_search = (
        'const plateText = normPlate('
        '(cells[0] ? cells[0].textContent : "") + " " + (cells[1] ? cells[1].textContent : "")'
        ');'
    )
    if old_search in base_html:
        base_html = base_html.replace(old_search, new_search, 1)

    base_path.write_text(base_html, encoding="utf-8")
    print("[OK] Обновлён app/templates/base.html")
else:
    print("[!] Файл app/templates/base.html не найден, пропущен.")


# 2. Записываем app/templates/orders.html
orders_path = TEMPLATES_DIR / "orders.html"
backup_file(orders_path)

ORDERS_HTML = r"""{% extends "base.html" %}
{% block content %}
<div class="header">
  <h1>Заказ-наряды</h1>
  <button class="btn btn-primary" onclick="document.getElementById('new-order-card').style.display='block'">
    + Добавить заказ-наряд
  </button>
</div>

<div id="new-order-card" class="card" style="display: none;">
  <h3 style="margin-bottom: 14px;">Новый заказ-наряд</h3>
  <form method="post" action="/orders/create">
    <input type="hidden" name="client_mode" id="client-mode-input" value="existing">

    <div style="display:flex; gap:8px; flex-wrap:wrap; margin-bottom:14px;">
      <button type="button" class="btn btn-primary btn-sm" id="mode-btn-existing" onclick="setClientMode('existing')">Клиент из базы</button>
      <button type="button" class="btn btn-secondary btn-sm" id="mode-btn-new" onclick="setClientMode('new')">+ Новый клиент (Физлицо / ИП / ООО)</button>
      <button type="button" class="btn btn-secondary btn-sm" id="mode-btn-none" onclick="setClientMode('none')">Быстрый заказ без клиента</button>
    </div>

    <!-- Режим 1: Выбор из базы -->
    <div id="block-client-existing" class="form-grid" style="padding:12px; border:1px solid rgba(255,255,255,0.1); border-radius:12px; margin-bottom:14px;">
      <div>
        <label>Быстрый фильтр клиента (имя / ИНН)</label>
        <input type="text" id="client-filter-input" placeholder="Начните вводить название или ИНН..." oninput="filterClientOptions()">
      </div>
      <div>
        <label>Клиент из базы</label>
        <select name="client_id" id="existing-client-select" onchange="onSelectClient()">
          <option value="">— Выберите клиента —</option>
          {% for c in clients %}
          <option value="{{ c.id }}">{{ c.name }} ({{ c.client_type }}{% if c.inn %}, ИНН {{ c.inn }}{% endif %})</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <label>Автомобиль клиента</label>
        <select name="car_select_id" id="existing-car-select" onchange="onSelectCar()">
          <option value="">— Сначала выберите клиента или впишите авто ниже —</option>
        </select>
      </div>
    </div>

    <!-- Режим 2: Новый клиент -->
    <div id="block-client-new" style="display:none; padding:12px; border:1px solid rgba(255,255,255,0.1); border-radius:12px; margin-bottom:14px;">
      <div class="form-grid">
        <div>
          <label>Тип клиента</label>
          <select name="new_client_type" id="new-client-type" onchange="toggleKppField()">
            {% for ct in client_types %}
            <option value="{{ ct }}">{{ ct }}</option>
            {% endfor %}
          </select>
        </div>
        <div>
          <label>ФИО / Наименование ООО или ИП *</label>
          <input type="text" name="new_client_name" placeholder='ООО "АВТОЛИГА+" или Иванов И.И.'>
        </div>
        <div>
          <label>ИНН (10 цифр ООО / 12 ИП)</label>
          <input type="text" name="new_client_inn" placeholder="7807375378">
        </div>
        <div id="new-kpp-wrap" style="display:none;">
          <label>КПП (для юрлиц)</label>
          <input type="text" name="new_client_kpp" placeholder="780501001">
        </div>
        <div>
          <label>Телефон</label>
          <input type="text" name="new_client_phone" placeholder="+7 (911) 000-00-00">
        </div>
        <div>
          <label>Адрес (юридический / фактический)</label>
          <input type="text" name="new_client_address" placeholder="г. Санкт-Петербург...">
        </div>
      </div>
    </div>

    <!-- Данные автомобиля и обращения -->
    <div class="form-grid">
      <div>
        <label>Госномер *</label>
        <input type="text" name="car_number" id="order-car-number" placeholder="А369КМ778" required>
      </div>
      <div>
        <label>Марка / Модель авто</label>
        <input type="text" name="car_model" id="order-car-model" placeholder="ГАЗ ГАЗЕЛЬ Next">
      </div>
      <div>
        <label>VIN-номер</label>
        <input type="text" name="vin" id="order-car-vin" placeholder="XU42824DHM0000559">
      </div>
      <div>
        <label>Пробег (км)</label>
        <input type="text" name="mileage" placeholder="145 000">
      </div>
      <div>
        <label>Мастер</label>
        <select name="master_id" id="master-select" onchange="syncMasterPercent()" required>
          {% for m in masters %}
          <option value="{{ m.id }}" data-percent="{{ m.default_percent }}">{{ m.name }} ({{ m.default_percent }}%)</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <label>Процент мастера (%)</label>
        <input type="number" step="0.5" min="0" max="100" name="master_percent" id="master-percent-input" value="{{ masters[0].default_percent if masters else 40 }}">
      </div>
      <div>
        <label>Скидка на работы (%)</label>
        <input type="number" step="1" name="discount_percent" value="0">
      </div>
      <div>
        <label>Статус</label>
        <select name="status">
          {% for st in statuses %}
          <option value="{{ st }}">{{ st }}</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <label>Счет оплаты</label>
        <select name="payment_account">
          {% for acc in accounts %}
          <option value="{{ acc }}">{{ acc }}</option>
          {% endfor %}
        </select>
      </div>
    </div>

    <div style="margin-bottom: 14px;">
      <label>Причина обращения / жалобы клиента</label>
      <input type="text" name="complaint" placeholder="Например: замена топливных форсунок, ТО">
    </div>

    <label style="margin-bottom: 8px;">Работы и запчасти</label>
    <div id="items-container">
      <div class="item-row" style="display:grid; grid-template-columns: 2fr 1.6fr 1fr 1fr 1fr auto; gap:8px; margin-bottom:8px;">
        <input type="text" name="work_name" placeholder="Наименование работы" required>
        <input type="text" name="part_name" placeholder="Запчасть (если есть)">
        <input type="number" step="0.01" name="work_price" placeholder="Работа ₽" value="0">
        <input type="number" step="0.01" name="part_buy_price" placeholder="Закупка ₽" value="0">
        <input type="number" step="0.01" name="part_sell_price" placeholder="Продажа ₽" value="0">
        <button type="button" class="btn btn-secondary btn-sm" onclick="addItemRow()">+</button>
      </div>
    </div>

    <div style="margin-top: 14px; display: flex; gap: 10px;">
      <button type="submit" class="btn btn-primary">Сохранить заказ</button>
      <button type="button" class="btn btn-secondary" onclick="document.getElementById('new-order-card').style.display='none'">Отмена</button>
    </div>
  </form>
</div>

<div class="filters">
  <a href="/orders" class="filter-pill {% if not current_status %}active{% endif %}">Все</a>
  {% for st in statuses %}
  <a href="/orders?status={{ st }}" class="filter-pill {% if current_status == st %}active{% endif %}">{{ st }}</a>
  {% endfor %}
</div>

<div class="card" style="padding: 0; overflow: hidden;">
  <table>
    <thead>
      <tr>
        <th>№ / Авто</th>
        <th>Клиент</th>
        <th>Мастер и %</th>
        <th>Работы и запчасти</th>
        <th>Статус</th>
        <th>Сумма</th>
        <th>ЗП мастера</th>
        <th>Счет</th>
        <th>Дата</th>
        <th>Действие / Печать</th>
      </tr>
    </thead>
    <tbody>
      {% for o in orders %}
      <tr>
        <td>
          <div class="text-muted">ЗН-{{ o.id }}</div>
          <strong>{{ o.car_number }}</strong>
          {% if o.car_model %}<div class="text-muted">{{ o.car_model }}</div>{% endif %}
        </td>
        <td>
          {% if o.client %}
          <div><strong>{{ o.client.name }}</strong></div>
          <div class="text-muted">{{ o.client.client_type }}{% if o.client.inn %} • ИНН {{ o.client.inn }}{% endif %}</div>
          {% else %}
          <span class="text-muted">Без карточки</span>
          {% endif %}
        </td>
        <td>
          <div>{{ o.master.name }}</div>
          <form method="post" action="/orders/{{ o.id }}/percent" style="display:flex; gap:4px; margin-top:4px; align-items:center;">
            <input type="number" step="0.5" min="0" max="100" name="master_percent" value="{{ o.master_percent }}" style="width:62px; padding:3px 6px; font-size:12px;">
            <button type="submit" class="btn btn-secondary btn-sm" style="padding:3px 7px;">%</button>
          </form>
        </td>
        <td>
          {% for item in o.items %}
          <div>{{ item.work_name }}{% if item.part_name %} <span class="text-muted">({{ item.part_name }})</span>{% endif %}</div>
          {% endfor %}
        </td>
        <td>
          {% if o.status == 'Оплачено' %}
          <span class="badge badge-paid">Оплачено</span>
          {% elif o.status == 'Ожидает оплаты' %}
          <span class="badge badge-wait">Ожидает оплаты</span>
          {% else %}
          <span class="badge badge-work">В работе</span>
          {% endif %}
        </td>
        <td>
          <strong>{{ o.client_total|rub }}</strong>
          {% if o.discount_percent > 0 %}<div class="text-muted">скидка {{ o.discount_percent|int }}%</div>{% endif %}
        </td>
        <td>{{ o.master_salary|rub }}</td>
        <td>{{ o.payment_account }}</td>
        <td>{{ o.created_date.strftime('%d.%m.%Y') }}</td>
        <td>
          <form method="post" action="/orders/{{ o.id }}/status" style="display:flex; gap:4px; margin-bottom:6px;">
            <select name="status" style="width:auto; padding:4px 6px; font-size:12px;">
              {% for st in statuses %}
              <option value="{{ st }}" {% if o.status == st %}selected{% endif %}>{{ st }}</option>
              {% endfor %}
            </select>
            <button type="submit" class="btn btn-secondary btn-sm">ОК</button>
          </form>
          <div style="display:flex; gap:4px;">
            <a href="/orders/{{ o.id }}/print/order" target="_blank" class="btn btn-secondary btn-sm" title="Печать Заказ-наряда">🖨 ЗН</a>
            <a href="/orders/{{ o.id }}/print/upd" target="_blank" class="btn btn-secondary btn-sm" title="Печать УПД (Статус 2)">🖨 УПД</a>
          </div>
        </td>
      </tr>
      {% else %}
      <tr><td colspan="10" style="text-align:center; color:var(--muted); padding:28px;">Заказ-нарядов пока нет — нажми «+ Добавить заказ-наряд»</td></tr>
      {% endfor %}
    </tbody>
  </table>
</div>

<script>
const CLIENTS_DATA = {{ clients_data | tojson }};

function setClientMode(mode) {
  document.getElementById('client-mode-input').value = mode;
  document.getElementById('block-client-existing').style.display = mode === 'existing' ? 'grid' : 'none';
  document.getElementById('block-client-new').style.display = mode === 'new' ? 'block' : 'none';

  ['existing', 'new', 'none'].forEach(m => {
    const btn = document.getElementById('mode-btn-' + m);
    btn.className = m === mode ? 'btn btn-primary btn-sm' : 'btn btn-secondary btn-sm';
  });
}

function toggleKppField() {
  const t = document.getElementById('new-client-type').value;
  document.getElementById('new-kpp-wrap').style.display = t === 'Юридическое лицо' ? 'block' : 'none';
}

function filterClientOptions() {
  const q = (document.getElementById('client-filter-input').value || '').trim().toLowerCase();
  const sel = document.getElementById('existing-client-select');
  Array.from(sel.options).forEach((opt, idx) => {
    if (idx === 0) return;
    opt.style.display = opt.textContent.toLowerCase().includes(q) ? '' : 'none';
  });
}

function onSelectClient() {
  const cid = parseInt(document.getElementById('existing-client-select').value || '0', 10);
  const carSel = document.getElementById('existing-car-select');
  carSel.innerHTML = '<option value="">+ Новое авто (вписать вручную ниже)</option>';
  const client = CLIENTS_DATA.find(c => c.id === cid);
  if (client && client.cars.length) {
    client.cars.forEach((car, idx) => {
      const opt = document.createElement('option');
      opt.value = car.id;
      opt.textContent = car.number + (car.model ? ' — ' + car.model : '');
      opt.dataset.number = car.number;
      opt.dataset.model = car.model;
      opt.dataset.vin = car.vin;
      if (idx === 0) opt.selected = true;
      carSel.appendChild(opt);
    });
    onSelectCar();
  }
}

function onSelectCar() {
  const carSel = document.getElementById('existing-car-select');
  const opt = carSel.options[carSel.selectedIndex];
  if (opt && opt.value) {
    document.getElementById('order-car-number').value = opt.dataset.number || '';
    document.getElementById('order-car-model').value = opt.dataset.model || '';
    document.getElementById('order-car-vin').value = opt.dataset.vin || '';
  }
}

function syncMasterPercent() {
  const select = document.getElementById('master-select');
  const selected = select.options[select.selectedIndex];
  const percent = selected.getAttribute('data-percent');
  if (percent !== null) {
    document.getElementById('master-percent-input').value = percent;
  }
}

function addItemRow() {
  const container = document.getElementById('items-container');
  const row = document.createElement('div');
  row.className = 'item-row';
  row.style.cssText = 'display:grid; grid-template-columns: 2fr 1.6fr 1fr 1fr 1fr auto; gap:8px; margin-bottom:8px;';
  row.innerHTML = `
    <input type="text" name="work_name" placeholder="Наименование работы">
    <input type="text" name="part_name" placeholder="Запчасть (если есть)">
    <input type="number" step="0.01" name="work_price" placeholder="Работа ₽" value="0">
    <input type="number" step="0.01" name="part_buy_price" placeholder="Закупка ₽" value="0">
    <input type="number" step="0.01" name="part_sell_price" placeholder="Продажа ₽" value="0">
    <button type="button" class="btn btn-danger btn-sm" onclick="this.parentElement.remove()">×</button>
  `;
  container.appendChild(row);
}
</script>
{% endblock %}
"""
orders_path.write_text(ORDERS_HTML.lstrip("\n"), encoding="utf-8")
print("[OK] Записан app/templates/orders.html")


# 3. Создаём app/templates/clients.html
CLIENTS_HTML = r"""{% extends "base.html" %}
{% block content %}
<div class="header">
  <h1>Клиенты и автопарк</h1>
  <button class="btn btn-primary" onclick="document.getElementById('add-client-card').style.display='block'">
    + Новый клиент
  </button>
</div>

<div id="add-client-card" class="card" style="display:none;">
  <h3 style="margin-bottom:14px;">Добавить клиента</h3>
  <form method="post" action="/clients/add">
    <div class="form-grid">
      <div>
        <label>Тип клиента</label>
        <select name="client_type">
          {% for ct in client_types %}
          <option value="{{ ct }}">{{ ct }}</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <label>ФИО / Наименование ООО или ИП *</label>
        <input type="text" name="name" required placeholder='Например: АВТОЛИГА+, ООО'>
      </div>
      <div>
        <label>ИНН</label>
        <input type="text" name="inn" placeholder="7807375378">
      </div>
      <div>
        <label>КПП (для юрлиц)</label>
        <input type="text" name="kpp" placeholder="780501001">
      </div>
      <div>
        <label>ОГРН / ОГРНИП</label>
        <input type="text" name="ogrn" placeholder="Необязательно">
      </div>
      <div>
        <label>Телефон</label>
        <input type="text" name="phone" placeholder="+7 (921) 380-67-33">
      </div>
      <div>
        <label>Юридический / фактический адрес</label>
        <input type="text" name="address" placeholder="г. Санкт-Петербург...">
      </div>
      <div>
        <label>Банковские реквизиты</label>
        <input type="text" name="bank_details" placeholder="Р/с, БИК, Банк">
      </div>
    </div>

    <h4 style="margin:12px 0 8px; font-size:14px;">Первый автомобиль клиента (необязательно)</h4>
    <div class="form-grid">
      <div>
        <label>Госномер</label>
        <input type="text" name="car_number" placeholder="С465ХО198">
      </div>
      <div>
        <label>Марка и модель</label>
        <input type="text" name="car_model" placeholder="ГАЗ ГАЗЕЛЬ Next">
      </div>
      <div>
        <label>VIN-номер</label>
        <input type="text" name="vin" placeholder="XU42824DHM0000559">
      </div>
      <div>
        <label>Год выпуска</label>
        <input type="text" name="car_year" placeholder="2022">
      </div>
      <div>
        <label>Цвет</label>
        <input type="text" name="car_color" placeholder="Белый">
      </div>
    </div>

    <div style="display:flex; gap:8px;">
      <button type="submit" class="btn btn-primary">Сохранить клиента</button>
      <button type="button" class="btn btn-secondary" onclick="document.getElementById('add-client-card').style.display='none'">Отмена</button>
    </div>
  </form>
</div>

<div class="card" style="padding:14px 18px;">
  <form method="get" action="/clients" style="display:flex; gap:10px; flex-wrap:wrap; align-items:end;">
    <div style="min-width:170px;">
      <label>Тип клиента</label>
      <select name="client_type" onchange="this.form.submit()">
        <option value="">Все типы</option>
        {% for ct in client_types %}
        <option value="{{ ct }}" {% if current_type == ct %}selected{% endif %}>{{ ct }}</option>
        {% endfor %}
      </select>
    </div>
    <div style="flex:1; min-width:220px;">
      <label>Поиск (название, ИНН, телефон, госномер, VIN)</label>
      <input type="text" name="q" value="{{ search_q }}" placeholder="Поиск клиента или машины...">
    </div>
    <button type="submit" class="btn btn-primary">Найти</button>
    <a href="/clients" class="btn btn-secondary">Сброс</a>
  </form>
</div>

{% for c in clients %}
<div class="card">
  <div style="display:flex; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; gap:12px; margin-bottom:12px;">
    <div>
      <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
        <h3 style="margin:0;">{{ c.name }}</h3>
        <span class="badge">{{ c.client_type }}</span>
        {% if c.debt_total > 0 %}
        <span class="badge badge-wait">Долг: {{ c.debt_total|rub }}</span>
        {% endif %}
      </div>
      <div class="text-muted" style="margin-top:4px;">
        {% if c.inn %}ИНН: {{ c.inn }}{% endif %}
        {% if c.kpp %} • КПП: {{ c.kpp }}{% endif %}
        {% if c.phone %} • Тел: {{ c.phone }}{% endif %}
        {% if c.address %} • Адрес: {{ c.address }}{% endif %}
      </div>
    </div>
    <div style="display:flex; gap:6px;">
      <button type="button" class="btn btn-secondary btn-sm" onclick="document.getElementById('add-car-{{ c.id }}').style.display='block'">+ Добавить авто</button>
      <form method="post" action="/clients/{{ c.id }}/delete" onsubmit="return confirm('Удалить клиента из справочника?');" style="margin:0;">
        <button type="submit" class="btn btn-danger btn-sm">×</button>
      </form>
    </div>
  </div>

  <div id="add-car-{{ c.id }}" style="display:none; padding:12px; border:1px solid rgba(255,255,255,0.12); border-radius:12px; margin-bottom:12px;">
    <form method="post" action="/clients/{{ c.id }}/cars/add" class="form-grid" style="margin-bottom:0; align-items:end;">
      <div><label>Госномер *</label><input type="text" name="car_number" required placeholder="А978ТС778"></div>
      <div><label>Модель</label><input type="text" name="car_model" placeholder="ГАЗ ГАЗЕЛЬ Next"></div>
      <div><label>VIN</label><input type="text" name="vin" placeholder="VIN"></div>
      <div><label>Год</label><input type="text" name="year" placeholder="2021"></div>
      <div><label>Цвет</label><input type="text" name="color" placeholder="Белый"></div>
      <div style="display:flex; gap:6px;">
        <button type="submit" class="btn btn-primary btn-sm">Сохранить</button>
        <button type="button" class="btn btn-secondary btn-sm" onclick="document.getElementById('add-car-{{ c.id }}').style.display='none'">Отмена</button>
      </div>
    </form>
  </div>

  {% if c.cars %}
  <div style="display:flex; gap:8px; flex-wrap:wrap;">
    {% for car in c.cars %}
    <div style="padding:8px 12px; border-radius:10px; background:rgba(255,255,255,0.04); border:1px solid rgba(255,255,255,0.1); font-size:13px;">
      <strong>{{ car.car_number }}</strong>
      {% if car.car_model %} — {{ car.car_model }}{% endif %}
      {% if car.vin %}<span class="text-muted"> • VIN: {{ car.vin }}</span>{% endif %}
    </div>
    {% endfor %}
  </div>
  {% else %}
  <div class="text-muted">Автомобили пока не добавлены</div>
  {% endif %}
</div>
{% else %}
<div class="card" style="text-align:center; color:var(--muted); padding:28px;">
  Клиентов пока нет — нажми «+ Новый клиент» или создай клиента прямо при оформлении заказ-наряда.
</div>
{% endfor %}
{% endblock %}
"""
(TEMPLATES_DIR / "clients.html").write_text(CLIENTS_HTML.lstrip("\n"), encoding="utf-8")
print("[OK] Создан app/templates/clients.html")


# 4. Создаём app/templates/print_order.html
PRINT_ORDER_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8">
  <title>Заказ-наряд № ЗН-{{ order.id }} от {{ order.created_date.strftime('%d.%m.%Y') }}</title>
  <style>
    body { font-family: Arial, sans-serif; color: #000; margin: 0; padding: 20px; background: #f3f4f6; font-size: 12px; }
    .top-bar { max-width: 820px; margin: 0 auto 14px; display: flex; justify-content: space-between; }
    .btn { padding: 8px 16px; border: 1px solid #ccc; background: #fff; border-radius: 6px; cursor: pointer; text-decoration: none; color: #000; font-size: 13px; }
    .btn-primary { background: #2563eb; color: #fff; border-color: #2563eb; }
    .sheet { max-width: 820px; margin: 0 auto; background: #fff; padding: 28px 32px; box-shadow: 0 2px 10px rgba(0,0,0,0.08); }
    .exec-head { text-align: center; border-bottom: 1px solid #000; padding-bottom: 8px; margin-bottom: 14px; }
    .exec-head strong { font-size: 13px; }
    .dates { text-align: right; font-size: 11px; margin-bottom: 6px; }
    h1 { font-size: 18px; margin: 0 0 12px; border-bottom: 2px solid #000; padding-bottom: 4px; }
    .info-grid { width: 100%; border-collapse: collapse; margin-bottom: 16px; }
    .info-grid td { padding: 3px 6px; vertical-align: top; }
    .lbl { font-weight: bold; width: 130px; }
    h3 { font-size: 13px; text-align: center; margin: 14px 0 6px; }
    table.items { width: 100%; border-collapse: collapse; margin-bottom: 12px; }
    table.items th, table.items td { border: 1px solid #000; padding: 5px 7px; }
    table.items th { background: #f3f4f6; text-align: center; font-weight: bold; }
    .num { text-align: right; white-space: nowrap; }
    .center { text-align: center; }
    .totals { margin: 14px 0; font-size: 13px; }
    .totals div { margin-bottom: 4px; }
    .warranty { font-size: 10px; line-height: 1.4; margin-top: 18px; border-top: 1px solid #ccc; padding-top: 10px; }
    .signs { margin-top: 26px; display: flex; justify-content: space-between; font-size: 12px; }
    @media print {
      body { background: #fff; padding: 0; }
      .top-bar { display: none; }
      .sheet { box-shadow: none; padding: 0; max-width: 100%; }
    }
  </style>
</head>
<body>
  <div class="top-bar">
    <a href="/orders" class="btn">← Назад к заказ-нарядам</a>
    <button class="btn btn-primary" onclick="window.print()">Печать / Сохранить в PDF</button>
  </div>

  <div class="sheet">
    <div class="exec-head">
      <strong>ИП Зайцев Александр Викторович, ИНН 781641877732</strong><br>
      190000, г. Санкт-Петербург (Новосаратовка, Рабочая ул., 4 ст3)
    </div>

    <div class="dates">
      Принят: {{ order.created_date.strftime('%d.%m.%Y') }}<br>
      Закрыт: {{ (order.paid_date or order.created_date).strftime('%d.%m.%Y') }}
    </div>

    <h1>Заказ-наряд № ЗН-{{ order.id }}</h1>

    <table class="info-grid">
      <tr>
        <td class="lbl">Заказчик:</td>
        <td colspan="3">
          {% if order.client %}
            <strong>{{ order.client.name }}</strong>{% if order.client.inn %}, ИНН {{ order.client.inn }}{% endif %}{% if order.client.kpp %}, КПП {{ order.client.kpp }}{% endif %}
          {% else %}
            Частное лицо
          {% endif %}
        </td>
      </tr>
      <tr>
        <td class="lbl">Адрес, тел.:</td>
        <td colspan="3">
          {% if order.client %}{{ order.client.address }} {{ order.client.phone }}{% else %}—{% endif %}
        </td>
      </tr>
      <tr>
        <td class="lbl">Модель:</td>
        <td>{{ order.car_model or 'ГАЗ Газель' }}</td>
        <td class="lbl">Год выпуска:</td>
        <td>{{ order.car.year if order.car else '' }}</td>
      </tr>
      <tr>
        <td class="lbl">VIN-номер:</td>
        <td>{{ order.vin or '—' }}</td>
        <td class="lbl">Цвет:</td>
        <td>{{ order.car.color if order.car else '' }}</td>
      </tr>
      <tr>
        <td class="lbl">Гос.номер:</td>
        <td><strong>{{ order.car_number }}</strong></td>
        <td class="lbl">Пробег:</td>
        <td>{{ order.mileage or '—' }}</td>
      </tr>
      <tr>
        <td class="lbl">Плательщик:</td>
        <td colspan="3">{{ order.client.name if order.client else 'Частное лицо' }}</td>
      </tr>
      {% if order.complaint %}
      <tr>
        <td class="lbl">Причина обращения:</td>
        <td colspan="3">{{ order.complaint }}</td>
      </tr>
      {% endif %}
    </table>

    <h3>Выполненные работы и установленные запчасти</h3>
    <table class="items">
      <thead>
        <tr>
          <th style="width:36px;">№</th>
          <th>Наименование</th>
          <th style="width:55px;">Кол-во</th>
          <th style="width:95px;">Цена</th>
          <th style="width:95px;">Сумма</th>
        </tr>
      </thead>
      <tbody>
        {% set ns = namespace(idx=1) %}
        {% for item in order.items %}
          {% if item.work_name %}
          <tr>
            <td class="center">{{ ns.idx }}</td>
            <td>{{ item.work_name }}</td>
            <td class="center">1</td>
            <td class="num">{{ item.work_price|num }}</td>
            <td class="num">{{ item.work_price|num }}</td>
          </tr>
          {% set ns.idx = ns.idx + 1 %}
          {% endif %}
          {% if item.part_name %}
          <tr>
            <td class="center">{{ ns.idx }}</td>
            <td>{{ item.part_name }} (запчасть)</td>
            <td class="center">1</td>
            <td class="num">{{ item.part_sell_price|num }}</td>
            <td class="num">{{ item.part_sell_price|num }}</td>
          </tr>
          {% set ns.idx = ns.idx + 1 %}
          {% endif %}
        {% endfor %}
        {% if order.discount_percent > 0 %}
        <tr>
          <td colspan="4" class="num">Скидка на работы ({{ order.discount_percent|int }}%):</td>
          <td class="num">-{{ (order.work_total * order.discount_percent / 100.0)|num }}</td>
        </tr>
        {% endif %}
        <tr>
          <td colspan="4" class="num"><strong>Итого:</strong></td>
          <td class="num"><strong>{{ order.client_total|num }}</strong></td>
        </tr>
      </tbody>
    </table>

    <div class="totals">
      <div><strong>Сумма документа: &nbsp;&nbsp; {{ order.client_total|num }} руб. (Без НДС)</strong></div>
      <div><strong>Задолженность: &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; {{ (0.0 if order.status == 'Оплачено' else order.client_total)|num }} руб.</strong></div>
    </div>

    <div class="warranty">
      Исполнитель несет гарантийные обязательства при условии соблюдения потребителем правил эксплуатации и рекомендаций исполнителя по использованию результатов работы (услуги).<br><br>
      Претензий по комплектности не имею. С рекомендациями по использованию результатов работ ознакомлен.
    </div>

    <div class="signs">
      <div>Заказчик ___________________________</div>
      <div>Мастер-приемщик: <u>Зайцев Александр Викторович</u></div>
    </div>
  </div>
</body>
</html>
"""
(TEMPLATES_DIR / "print_order.html").write_text(PRINT_ORDER_HTML.lstrip("\n"), encoding="utf-8")
print("[OK] Создан app/templates/print_order.html")


# 5. Создаём app/templates/print_upd.html
PRINT_UPD_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8">
  <title>УПД к ЗН-{{ order.id }} от {{ order.created_date.strftime('%d.%m.%Y') }}</title>
  <style>
    body { font-family: Arial, sans-serif; color: #000; margin: 0; padding: 16px; background: #f3f4f6; font-size: 10px; }
    .top-bar { max-width: 1040px; margin: 0 auto 12px; display: flex; justify-content: space-between; }
    .btn { padding: 8px 16px; border: 1px solid #ccc; background: #fff; border-radius: 6px; cursor: pointer; text-decoration: none; color: #000; font-size: 13px; }
    .btn-primary { background: #2563eb; color: #fff; border-color: #2563eb; }
    .sheet { max-width: 1040px; margin: 0 auto 20px; background: #fff; padding: 22px 26px; box-shadow: 0 2px 10px rgba(0,0,0,0.08); }
    .page-break { page-break-after: always; }
    table { width: 100%; border-collapse: collapse; }
    .head-tbl td { vertical-align: top; padding: 2px 4px; }
    .status-box { border: 2px solid #000; padding: 6px; text-align: center; font-weight: bold; font-size: 12px; width: 90px; margin-top: 6px; }
    .u-line { border-bottom: 1px solid #000; display: inline-block; min-width: 180px; padding: 0 4px; }
    .grid-tbl th, .grid-tbl td { border: 1px solid #000; padding: 4px 5px; }
    .grid-tbl th { text-align: center; font-weight: normal; font-size: 9px; }
    .num { text-align: right; white-space: nowrap; }
    .center { text-align: center; }
    .sign-cols { display: flex; justify-content: space-between; gap: 24px; margin-top: 14px; }
    .sign-col { width: 48%; }
    .sign-line { border-bottom: 1px solid #000; height: 22px; margin-top: 8px; }
    .sub-hint { font-size: 8px; text-align: center; color: #333; }
    @media print {
      @page { size: A4 landscape; margin: 10mm; }
      body { background: #fff; padding: 0; }
      .top-bar { display: none; }
      .sheet { box-shadow: none; padding: 0; margin: 0; max-width: 100%; }
    }
  </style>
</head>
<body>
  <div class="top-bar">
    <a href="/orders" class="btn">← Назад к заказ-нарядам</a>
    <button class="btn btn-primary" onclick="window.print()">Печать УПД / Сохранить в PDF</button>
  </div>

  <!-- ЛИСТ 1 -->
  <div class="sheet page-break">
    <table class="head-tbl">
      <tr>
        <td style="width:140px; border-right:2px solid #000;">
          <strong>Универсальный передаточный документ</strong>
          <div class="status-box">Статус: 2</div>
          <div style="font-size:8px; margin-top:6px;">2 — передаточный документ (акт)</div>
        </td>
        <td style="padding-left:10px;">
          <div style="margin-bottom:6px;">
            Счет-фактура № <span class="u-line"><strong>ЗН-{{ order.id }}</strong></span> от <span class="u-line"><strong>{{ order.created_date.strftime('%d.%m.%Y') }}</strong></span> (1)
          </div>
          <table style="width:100%;">
            <tr>
              <td style="width:50%;">
                <strong>Продавец:</strong> <span class="u-line">ИП Зайцев Александр Викторович</span> (2)<br>
                <strong>Адрес:</strong> <span class="u-line">190000, г. Санкт-Петербург</span> (2а)<br>
                <strong>ИНН/КПП продавца:</strong> <span class="u-line">781641877732 / —</span> (2б)<br>
                <strong>Документ об отгрузке:</strong> № ЗН-{{ order.id }} от {{ order.created_date.strftime('%d.%m.%Y') }} (5а)
              </td>
              <td style="width:50%;">
                <strong>Покупатель:</strong> <span class="u-line">{{ order.client.name if order.client else 'Частное лицо' }}</span> (6)<br>
                <strong>Адрес:</strong> <span class="u-line">{{ order.client.address if order.client else '—' }}</span> (6а)<br>
                <strong>ИНН/КПП покупателя:</strong> <span class="u-line">{{ (order.client.inn ~ (' / ' ~ order.client.kpp if order.client.kpp else '')) if order.client else '—' }}</span> (6б)<br>
                <strong>Валюта:</strong> Российский рубль, 643 (7)
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>

    <table class="grid-tbl" style="margin-top:8px;">
      <thead>
        <tr>
          <th style="width:30px;">№ п/п</th>
          <th>Наименование товара (описание выполненных работ, оказанных услуг)</th>
          <th style="width:45px;">Код вида</th>
          <th style="width:45px;">Ед. изм.</th>
          <th style="width:55px;">Кол-во</th>
          <th style="width:80px;">Цена за ед.</th>
          <th style="width:90px;">Стоимость без налога</th>
          <th style="width:55px;">Акциз</th>
          <th style="width:65px;">Налог. ставка</th>
          <th style="width:70px;">Сумма налога</th>
          <th style="width:90px;">Стоимость с налогом</th>
        </tr>
        <tr>
          <th>1</th><th>1а</th><th>1б</th><th>2а</th><th>3</th><th>4</th><th>5</th><th>6</th><th>7</th><th>8</th><th>9</th>
        </tr>
      </thead>
      <tbody>
        {% set ns = namespace(idx=1) %}
        {% for item in order.items %}
          {% if item.work_name %}
          <tr>
            <td class="center">{{ ns.idx }}</td>
            <td>{{ item.work_name }}</td>
            <td class="center">—</td>
            <td class="center">усл</td>
            <td class="num">1</td>
            <td class="num">{{ item.work_price|num }}</td>
            <td class="num">{{ item.work_price|num }}</td>
            <td class="center">без акциза</td>
            <td class="center">Без НДС</td>
            <td class="center">Без НДС</td>
            <td class="num">{{ item.work_price|num }}</td>
          </tr>
          {% set ns.idx = ns.idx + 1 %}
          {% endif %}
          {% if item.part_name %}
          <tr>
            <td class="center">{{ ns.idx }}</td>
            <td>{{ item.part_name }}</td>
            <td class="center">—</td>
            <td class="center">шт</td>
            <td class="num">1</td>
            <td class="num">{{ item.part_sell_price|num }}</td>
            <td class="num">{{ item.part_sell_price|num }}</td>
            <td class="center">без акциза</td>
            <td class="center">Без НДС</td>
            <td class="center">Без НДС</td>
            <td class="num">{{ item.part_sell_price|num }}</td>
          </tr>
          {% set ns.idx = ns.idx + 1 %}
          {% endif %}
        {% endfor %}
        {% if order.discount_percent > 0 %}
        <tr>
          <td colspan="6" class="num">Скидка ({{ order.discount_percent|int }}%):</td>
          <td class="num">-{{ (order.work_total * order.discount_percent / 100.0)|num }}</td>
          <td colspan="3" class="center">X</td>
          <td class="num">-{{ (order.work_total * order.discount_percent / 100.0)|num }}</td>
        </tr>
        {% endif %}
        <tr>
          <td colspan="6"><strong>Всего к оплате (9)</strong></td>
          <td class="num"><strong>{{ order.client_total|num }}</strong></td>
          <td colspan="2" class="center">X</td>
          <td class="center">Без НДС</td>
          <td class="num"><strong>{{ order.client_total|num }}</strong></td>
        </tr>
      </tbody>
    </table>

    <div style="margin-top:16px;">
      Индивидуальный предприниматель ______________________ / <u>Зайцев Александр Викторович</u> /
    </div>
  </div>

  <!-- ЛИСТ 2 -->
  <div class="sheet">
    <div style="display:flex; justify-content:space-between; margin-bottom:10px; font-weight:bold;">
      <div>Универсальный передаточный документ № ЗН-{{ order.id }} от {{ order.created_date.strftime('%d.%m.%Y') }} г.</div>
      <div>Лист 2</div>
    </div>

    <div class="sign-cols">
      <div class="sign-col" style="border-right:1px solid #000; padding-right:18px;">
        <div>Товар (груз) передал / услуги, результаты работ, права сдал [10]</div>
        <div class="sign-line"></div>
        <div class="sub-hint">(должность) &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; (подпись) &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; (ф.и.о.)</div>

        <div style="margin-top:12px;">Дата отгрузки, передачи (сдачи): «{{ order.created_date.strftime('%d') }}» {{ order.created_date.strftime('%m.%Y') }} г. [11]</div>

        <div style="margin-top:14px;">Ответственный за правильность оформления факта хозяйственной жизни [13]</div>
        <div class="sign-line"></div>
        <div class="sub-hint">(должность) &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; (подпись) &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; (ф.и.о.)</div>

        <div style="margin-top:14px;">Наименование экономического субъекта — составителя документа [14]</div>
        <div style="border-bottom:1px solid #000; padding:4px 0; font-weight:bold;">ИП Зайцев Александр Викторович ИНН 781641877732</div>
        <div style="margin-top:14px; font-weight:bold;">М.П.</div>
      </div>

      <div class="sign-col">
        <div>Товар (груз) получил / услуги, результаты работ, права принял [15]</div>
        <div class="sign-line"></div>
        <div class="sub-hint">(должность) &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; (подпись) &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; (ф.и.о.)</div>

        <div style="margin-top:12px;">Дата отгрузки, получения (приемки): «____» ______________ 20____ г. [16]</div>

        <div style="margin-top:14px;">Ответственный за правильность оформления факта хозяйственной жизни [18]</div>
        <div class="sign-line"></div>
        <div class="sub-hint">(должность) &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; (подпись) &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; (ф.и.о.)</div>

        <div style="margin-top:14px;">Наименование экономического субъекта — составителя документа [19]</div>
        <div style="border-bottom:1px solid #000; padding:4px 0; font-weight:bold;">
          {{ (order.client.name ~ ' ИНН ' ~ order.client.inn ~ (' КПП ' ~ order.client.kpp if order.client.kpp else '')) if order.client else 'Заказчик' }}
        </div>
        <div style="margin-top:14px; font-weight:bold;">М.П.</div>
      </div>
    </div>
  </div>
</body>
</html>
"""
(TEMPLATES_DIR / "print_upd.html").write_text(PRINT_UPD_HTML.lstrip("\n"), encoding="utf-8")
print("[OK] Создан app/templates/print_upd.html")

print("\nГотово! Все шаблоны для Шага 3 успешно обновлены.")