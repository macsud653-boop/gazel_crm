import base64
import json
import os
import re
import shutil
import smtplib
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session, joinedload, selectinload

from app import models
from app.database import engine, get_db

CONFIG_PATH = Path("integrations_config.json")
LEGACY_SYNC_CONFIG = Path("sync_config.json")
DB_PATH = Path("gazel.db")

DEFAULT_CONFIG: Dict[str, Any] = {
    "smtp_host": "smtp.yandex.ru",
    "smtp_port": 465,
    "smtp_user": "",
    "smtp_password": "",
    "smtp_from_name": "ГазельСервисСпб",
    "smtp_signature": (
        "С уважением,\n"
        "Автосервис «ГазельСервисСпб» — Специализированный сервис ГАЗ\n"
        "Санкт-Петербург, Новосаратовка, Рабочая ул., 4 ст3"
    ),
    "ydisk_token": "",
    "ydisk_root_folder": "GazelCRM",
    "ydisk_last_sync": "",
    "gdrive_script_url": "",
    "gdrive_secret": "",
    "gdrive_last_sync": "",
    "yandex_folder_id": "",
    "yandex_api_key": "",
    "yandex_model": "yandexgpt-5.1",
}


def load_config() -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cfg.update(saved)
        except Exception:
            pass
    if not (cfg.get("ydisk_token") or "").strip() and LEGACY_SYNC_CONFIG.exists():
        try:
            old = json.loads(LEGACY_SYNC_CONFIG.read_text(encoding="utf-8"))
            if old.get("token"):
                cfg["ydisk_token"] = old["token"]
            if not cfg.get("ydisk_last_sync") and old.get("last_sync"):
                cfg["ydisk_last_sync"] = old["last_sync"]
        except Exception:
            pass
    return cfg


def save_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    for k, v in updates.items():
        if k in DEFAULT_CONFIG:
            cfg[k] = v
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    if updates.get("ydisk_token"):
        try:
            old = json.loads(LEGACY_SYNC_CONFIG.read_text(encoding="utf-8")) if LEGACY_SYNC_CONFIG.exists() else {}
            old["token"] = str(updates["ydisk_token"]).strip()
            LEGACY_SYNC_CONFIG.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return cfg


def _parse_float(val: Any) -> float:
    if val is None:
        return 0.0
    s = str(val).strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
    s = re.sub(r"[^0-9.\-]", "", s)
    try:
        return float(s) if s else 0.0
    except ValueError:
        return 0.0


def _generate_internal_code(db: Session) -> str:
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


# -------------------- ГЕНЕРАЦИЯ PDF ЧЕРЕЗ EDGE / CHROME --------------------

def _find_headless_browser() -> Optional[str]:
    manual = ""
    try:
        manual = (load_config().get("pdf_browser_path") or "").strip()
    except Exception:
        manual = ""

    reg_paths: List[str] = []
    if os.name == "nt":
        try:
            import winreg

            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for exe in ("msedge.exe", "chrome.exe", "browser.exe"):
                    try:
                        with winreg.OpenKey(
                            hive,
                            "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\" + exe,
                        ) as key:
                            val = winreg.QueryValue(key, None)
                            if val:
                                val = val.strip().strip('"')
                                if val and Path(val).is_file():
                                    reg_paths.append(val)
                    except OSError:
                        continue
        except Exception:
            pass

    local_app = os.environ.get("LOCALAPPDATA") or ""
    candidates: List[str] = []
    if manual:
        candidates.append(manual)
    candidates.extend(reg_paths)
    if local_app:
        candidates.extend(
            [
                os.path.join(local_app, "Yandex", "YandexBrowser", "Application", "browser.exe"),
                os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(local_app, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(local_app, "Chromium", "Application", "chrome.exe"),
            ]
        )
    candidates.extend(
        [
            r"C:\Program Files (x86)\Yandex\YandexBrowser\Application\browser.exe",
            r"C:\Program Files\Yandex\YandexBrowser\Application\browser.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files\Chromium\Application\chrome.exe",
            shutil.which("browser"),
            shutil.which("msedge"),
            shutil.which("chrome"),
        ]
    )
    for path in candidates:
        if path and Path(path).exists():
            return str(path)
    return None


def html_to_pdf_bytes(html_content: str) -> Optional[bytes]:
    browser = _find_headless_browser()
    if not browser:
        return None

    with tempfile.TemporaryDirectory(prefix="gazel_pdf_") as tmp_dir:
        html_file = Path(tmp_dir) / "doc.html"
        pdf_file = Path(tmp_dir) / "doc.pdf"
        html_file.write_text(html_content, encoding="utf-8")
        file_uri = html_file.as_uri()

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        for headless_flag in ("--headless=new", "--headless"):
            cmd = [
                browser,
                headless_flag,
                "--disable-gpu",
                "--no-sandbox",
                "--disable-extensions",
                "--print-to-pdf-no-header",
                "--no-pdf-header-footer",
                f"--print-to-pdf={pdf_file}",
                file_uri,
            ]
            try:
                subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=25,
                    check=False,
                    creationflags=creation_flags,
                )
            except Exception:
                continue

            if pdf_file.exists() and pdf_file.stat().st_size > 1000:
                return pdf_file.read_bytes()
    return None


def _get_local_signature_data_uri() -> str:
    for p in (Path("app/static/stamps/company_signature.png"), Path("app/static/stamps/company_signature.jpg")):
        if p.exists():
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
            return f"data:{mime};base64,{b64}"
    return ""


def _get_local_stamp_data_uri() -> str:
    for p in (Path("app/static/stamps/company_stamp.png"), Path("app/static/stamps/company_stamp.jpg")):
        if p.exists():
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
            return f"data:{mime};base64,{b64}"
    return ""


def render_order_document(
    templates,
    order: models.Order,
    doc_kind: str,
    include_stamp: bool = False,
) -> tuple[str, bytes, str]:
    if doc_kind == "act":
        tpl_name = "print_act.html"
        prefix = "Akt"
    elif doc_kind == "upd":
        tpl_name = "print_upd.html"
        prefix = "UPD"
    else:
        tpl_name = "print_order.html"
        prefix = "ZakazNaryad"

    clean_plate = re.sub(r"[^0-9A-Za-zА-Яа-я_-]", "", order.car_number or "auto")
    template = templates.env.get_template(tpl_name)
    stamp_uri = _get_local_stamp_data_uri() if include_stamp else ""
    sign_uri = _get_local_signature_data_uri() if include_stamp else ""
    html_str = template.render(
        order=order,
        today_str=date.today().strftime("%d.%m.%Y"),
        stamp_url=stamp_uri,
        signature_url=sign_uri,
        show_stamp=bool(include_stamp and (stamp_uri or sign_uri)),
    )

    pdf_bytes = html_to_pdf_bytes(html_str)
    if pdf_bytes:
        return f"{prefix}_ZN-{order.id}_{clean_plate}.pdf", pdf_bytes, "pdf"
    return f"{prefix}_ZN-{order.id}_{clean_plate}.html", html_str.encode("utf-8"), "html"


# -------------------- ЯНДЕКС ПОЧТА (SMTP) --------------------

def send_smtp_email(
    to_email: str,
    subject: str,
    body_text: str,
    attachments: Optional[List[tuple[str, bytes, str]]] = None,
) -> Dict[str, Any]:
    cfg = load_config()
    host = (cfg.get("smtp_host") or "smtp.yandex.ru").strip()
    port = int(cfg.get("smtp_port") or 465)
    user = (cfg.get("smtp_user") or "").strip()
    password = (cfg.get("smtp_password") or "").strip()
    from_name = (cfg.get("smtp_from_name") or "ГазельСервисСпб").strip()

    if not user or not password:
        return {"ok": False, "error": "Не настроена Яндекс Почта. Откройте «Интеграции и ИИ» → вкладка «Яндекс Почта»."}

    recipient = (to_email or "").strip()
    if "@" not in recipient or "." not in recipient:
        return {"ok": False, "error": "Укажите корректный email получателя."}

    msg = MIMEMultipart()
    msg["From"] = f"{Header(from_name, 'utf-8').encode()} <{user}>"
    msg["To"] = recipient
    msg["Subject"] = str(Header(subject.strip() or "Документы от ГазельСервисСпб", "utf-8"))
    msg.attach(MIMEText(body_text, "plain", "utf-8"))

    for fname, fbytes, subtype in (attachments or []):
        part = MIMEApplication(fbytes, _subtype=subtype)
        part.add_header("Content-Disposition", "attachment", filename=("utf-8", "", fname))
        msg.attach(part)

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20) as server:
                server.login(user, password)
                server.sendmail(user, [recipient], msg.as_string())
        else:
            with smtplib.SMTP(host, port, timeout=20) as server:
                server.starttls()
                server.login(user, password)
                server.sendmail(user, [recipient], msg.as_string())
        return {"ok": True}
    except smtplib.SMTPAuthenticationError:
        return {
            "ok": False,
            "error": "Ошибка входа в Яндекс Почту. Проверьте пароль приложения и доступ почтовых программ (IMAP/SMTP).",
        }
    except Exception as e:
        return {"ok": False, "error": f"Ошибка отправки SMTP: {e}"}


# -------------------- ЯНДЕКС ДИСК (REST API) --------------------

def _ydisk_headers(token: str) -> Dict[str, str]:
    return {"Authorization": f"OAuth {token.strip()}", "Accept": "application/json"}


def _ydisk_ensure_folder(token: str, folder_path: str) -> None:
    parts = [p for p in folder_path.strip("/").split("/") if p]
    current = ""
    for p in parts:
        current = f"{current}/{p}"
        url = "https://cloud-api.yandex.net/v1/disk/resources?" + urllib.parse.urlencode({"path": f"disk:{current}"})
        req = urllib.request.Request(url, method="PUT", headers=_ydisk_headers(token))
        try:
            with urllib.request.urlopen(req, timeout=15):
                pass
        except urllib.error.HTTPError as e:
            if e.code != 409:
                raise


def _ydisk_upload_bytes(token: str, remote_path: str, content: bytes) -> Dict[str, Any]:
    url = "https://cloud-api.yandex.net/v1/disk/resources/upload?" + urllib.parse.urlencode({
        "path": f"disk:/{remote_path.lstrip('/')}",
        "overwrite": "true",
    })
    req = urllib.request.Request(url, method="GET", headers=_ydisk_headers(token))
    with urllib.request.urlopen(req, timeout=20) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    href = info.get("href")
    if not href:
        return {"ok": False, "error": "Яндекс Диск не выдал ссылку для загрузки файла"}

    put_req = urllib.request.Request(href, data=content, method="PUT")
    with urllib.request.urlopen(put_req, timeout=90):
        pass
    return {"ok": True, "path": remote_path}


def _ydisk_download_bytes(token: str, remote_path: str) -> bytes:
    url = "https://cloud-api.yandex.net/v1/disk/resources/download?" + urllib.parse.urlencode({
        "path": f"disk:/{remote_path.lstrip('/')}",
    })
    req = urllib.request.Request(url, method="GET", headers=_ydisk_headers(token))
    with urllib.request.urlopen(req, timeout=20) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    href = info.get("href")
    if not href:
        raise RuntimeError("Яндекс Диск не вернул ссылку для скачивания")
    with urllib.request.urlopen(urllib.request.Request(href, method="GET"), timeout=90) as f_resp:
        return f_resp.read()


def _push_to_ydisk(keep_snapshot: bool = True) -> Dict[str, Any]:
    cfg = load_config()
    token = (cfg.get("ydisk_token") or "").strip()
    root_dir = (cfg.get("ydisk_root_folder") or "GazelCRM").strip("/")
    if not token:
        return {"ok": False, "error": "Не указан OAuth-токен Яндекс Диска."}
    if not DB_PATH.exists():
        return {"ok": False, "error": "Файл базы данных gazel.db не найден."}
    try:
        raw = DB_PATH.read_bytes()
        _ydisk_ensure_folder(token, root_dir)
        _ydisk_upload_bytes(token, f"{root_dir}/gazel.db", raw)

        if keep_snapshot:
            snap_dir = f"{root_dir}/Snapshots"
            _ydisk_ensure_folder(token, snap_dir)
            snap_name = f"gazel_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.db"
            _ydisk_upload_bytes(token, f"{snap_dir}/{snap_name}", raw)

        ts = datetime.now().strftime("%d.%m.%Y %H:%M")
        save_config({"ydisk_last_sync": f"Выгрузка {ts}"})
        return {"ok": True, "message": f"Яндекс Диск: база и бэкап сохранены в «{root_dir}».", "last_sync": f"Выгрузка {ts}"}
    except Exception as e:
        return {"ok": False, "error": f"Ошибка Яндекс Диска: {e}"}


# -------------------- GOOGLE ДИСК (РЕЗЕРВНЫЙ БЭКАП ЧЕРЕЗ APPS SCRIPT) --------------------

APPS_SCRIPT_BACKUP_CODE = r"""// Вставьте этот код в https://script.google.com -> Новый проект -> Развернуть -> Веб-приложение (Доступ: Все)
const FOLDER_NAME = "GazelCRM_Backup";
const SECRET_TOKEN = "ЗАДАЙТЕ_СВОЙ_СЕКРЕТНЫЙ_ПАРОЛЬ";

function getOrCreateFolder(parent, name) {
  const it = parent.getFoldersByName(name);
  return it.hasNext() ? it.next() : parent.createFolder(name);
}

function jsonOut(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

function doPost(e) {
  try {
    const data = JSON.parse(e.postData.contents);
    if (SECRET_TOKEN && data.secret !== SECRET_TOKEN) {
      return jsonOut({ ok: false, error: "Неверный секретный ключ" });
    }

    const root = getOrCreateFolder(DriveApp.getRootFolder(), FOLDER_NAME);

    if (data.action === "ping") {
      return jsonOut({ ok: true, folder: root.getName(), url: root.getUrl() });
    }

    if (data.action === "push_db") {
      const bytes = Utilities.base64Decode(data.content_b64);
      const blob = Utilities.newBlob(bytes, "application/x-sqlite3", "gazel.db");
      const existing = root.getFilesByName("gazel.db");
      while (existing.hasNext()) {
        existing.next().setTrashed(true);
      }
      const created = root.createFile(blob);

      if (data.keep_snapshot) {
        const snapDir = getOrCreateFolder(root, "Snapshots");
        const snapName = "gazel_" + Utilities.formatDate(new Date(), Session.getScriptTimeZone(), "yyyy-MM-dd_HH-mm") + ".db";
        snapDir.createFile(Utilities.newBlob(bytes, "application/x-sqlite3", snapName));
      }
      return jsonOut({ ok: true, message: "Бэкап сохранён на Google Диск в папку " + FOLDER_NAME, url: created.getUrl() });
    }

    if (data.action === "pull_db") {
      const existing = root.getFilesByName("gazel.db");
      if (!existing.hasNext()) {
        return jsonOut({ ok: false, error: "Файл gazel.db ещё не загружался в папку " + FOLDER_NAME });
      }
      const file = existing.next();
      const b64 = Utilities.base64Encode(file.getBlob().getBytes());
      return jsonOut({ ok: true, content_b64: b64, updated: file.getLastUpdated().toISOString() });
    }

    return jsonOut({ ok: false, error: "Неизвестное действие" });
  } catch (err) {
    return jsonOut({ ok: false, error: String(err) });
  }
}
"""


def _gdrive_post(payload: Dict[str, Any], timeout: int = 60) -> Dict[str, Any]:
    cfg = load_config()
    url = (cfg.get("gdrive_script_url") or "").strip()
    secret = (cfg.get("gdrive_secret") or "").strip()
    if not url:
        return {"ok": False, "error": "Не указан URL веб-приложения Google Apps Script во вкладке «Google Диск (Бэкап)»."}

    body = dict(payload)
    body["secret"] = secret
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "GazelCRM/1.5"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"Google Диск вернул HTTP {e.code}"}
    except json.JSONDecodeError:
        return {"ok": False, "error": "Apps Script вернул HTML вместо JSON — проверьте, что доступ открыт для «Все» (Anyone) и скопирован URL, заканчивающийся на /exec."}
    except Exception as e:
        return {"ok": False, "error": f"Ошибка соединения с Google Диском: {e}"}


def _push_to_gdrive(keep_snapshot: bool = True) -> Dict[str, Any]:
    if not DB_PATH.exists():
        return {"ok": False, "error": "Файл базы данных gazel.db не найден."}
    b64 = base64.b64encode(DB_PATH.read_bytes()).decode("ascii")
    res = _gdrive_post({"action": "push_db", "content_b64": b64, "keep_snapshot": keep_snapshot}, timeout=90)
    if res.get("ok"):
        ts = datetime.now().strftime("%d.%m.%Y %H:%M")
        save_config({"gdrive_last_sync": f"Бэкап {ts}"})
        res["last_sync"] = f"Бэкап {ts}"
    return res


# -------------------- YANDEXGPT + YANDEX VISION OCR --------------------

def _build_crm_context_snapshot(db: Session) -> str:
    today = date.today()
    txs = db.query(models.Transaction).all()
    balances = {acc: 0.0 for acc in models.ACCOUNTS}
    month_inc = 0.0
    month_exp = 0.0
    for tx in txs:
        if tx.account in balances:
            balances[tx.account] += tx.amount if tx.tx_type == "Приход" else -tx.amount
        if (
            tx.tx_date
            and tx.tx_date.year == today.year
            and tx.tx_date.month == today.month
            and tx.category != "Перемещение ДС"
        ):
            if tx.tx_type == "Приход":
                month_inc += tx.amount
            else:
                month_exp += tx.amount

    orders = (
        db.query(models.Order)
        .options(
            joinedload(models.Order.client),
            joinedload(models.Order.master),
            selectinload(models.Order.items),
        )
        .order_by(models.Order.id.desc())
        .limit(80)
        .all()
    )
    in_work = [o for o in orders if o.status == "В работе"]
    waiting = [o for o in orders if o.status == "Ожидает оплаты"]
    paid_month = [
        o for o in orders
        if o.status == "Оплачено"
        and (o.paid_date or o.created_date)
        and (o.paid_date or o.created_date).year == today.year
        and (o.paid_date or o.created_date).month == today.month
    ]

    masters = db.query(models.Master).filter(models.Master.is_active == True).all()
    masters_summary = []
    for m in masters:
        m_paid = [o for o in paid_month if o.master_id == m.id]
        m_works = round(sum(o.work_total for o in m_paid), 2)
        m_sal = round(sum(o.master_salary for o in m_paid), 2)
        masters_summary.append(
            f"- {m.name} (ставка {m.default_percent}%): оплачено ЗН за месяц {len(m_paid)}, работ на {m_works} ₽, ЗП {m_sal} ₽"
        )

    parts = db.query(models.Part).order_by(models.Part.name.asc()).all()
    wh_buy = round(sum(max(p.quantity or 0.0, 0.0) * (p.buy_price or 0.0) for p in parts), 2)
    wh_sell = round(sum(max(p.quantity or 0.0, 0.0) * (p.sell_price or 0.0) for p in parts), 2)
    reorder_parts = [p for p in parts if getattr(p, "needs_reorder", False)]
    in_stock_sample = [
        f"{p.internal_code or '-'} | {p.sku or '-'} | {p.name} — ост: {p.quantity} {p.unit}, прод: {p.sell_price} ₽"
        for p in parts if (p.quantity or 0.0) > 0
    ][:60]

    clients = db.query(models.Client).all()
    debtors = sorted(
        [c for c in clients if c.debt_total > 0],
        key=lambda x: x.debt_total,
        reverse=True,
    )

    lines = [
        f"СЕГОДНЯШНЯЯ ДАТА: {today.strftime('%d.%m.%Y')}",
        "СЕРВИС: ГазельСервисСпб (специализированный сервис ГАЗ, СПб, Новосаратовка, Рабочая ул., 4 ст3). Учредители: Александр Дубина и Александр Зайцев.",
        "",
        "=== ФИНАНСЫ (ДДС) ===",
        "Текущие остатки по счетам: " + ", ".join(f"{k}: {round(v, 2)} ₽" for k, v in balances.items()),
        f"За текущий месяц (без внутренних перемещений): Приход {round(month_inc, 2)} ₽, Расход {round(month_exp, 2)} ₽, Чистый поток {round(month_inc - month_exp, 2)} ₽",
        "",
        "=== ЗАКАЗ-НАРЯДЫ ===",
        f"В работе: {len(in_work)} шт. (на сумму {round(sum(o.client_total for o in in_work), 2)} ₽)",
        f"Ожидает оплаты: {len(waiting)} шт. (на сумму {round(sum(o.client_total for o in waiting), 2)} ₽)",
        f"Оплачено в этом месяце: {len(paid_month)} шт. (на сумму {round(sum(o.client_total for o in paid_month), 2)} ₽, маржа по запчастям {round(sum(o.parts_margin for o in paid_month), 2)} ₽)",
        "Последние открытые заказы:",
    ]
    for o in (in_work + waiting)[:25]:
        c_name = o.client.name if o.client else "Частное лицо"
        works_str = "; ".join(i.work_name for i in o.items if i.work_name)[:120]
        lines.append(
            f"- ЗН-{o.id} | {o.created_date.strftime('%d.%m.%Y')} | {o.status} | {o.car_number} ({o.car_model}) | Клиент: {c_name} | Мастер: {o.master.name} | Итого: {o.client_total} ₽ | Работы: {works_str}"
        )

    lines.append("")
    lines.append("=== ДОЛЖНИКИ (ОЖИДАЕТ ОПЛАТЫ) ===")
    if debtors:
        for c in debtors[:15]:
            lines.append(f"- {c.name} ({c.client_type}, ИНН {c.inn or '-'}): долг {c.debt_total} ₽")
    else:
        lines.append("- Должников по карточкам клиентов нет")

    lines.append("")
    lines.append("=== МАСТЕРА ЗА ТЕКУЩИЙ МЕСЯЦ ===")
    lines.extend(masters_summary or ["- Нет данных"])

    lines.append("")
    lines.append("=== СКЛАД ===")
    lines.append(f"Всего позиций: {len(parts)} | В закупке: {wh_buy} ₽ | В продаже: {wh_sell} ₽")
    if reorder_parts:
        lines.append("ПОРА ЗАКАЗЫВАТЬ (дефицит): " + "; ".join(f"{p.name} (ост {p.quantity}/{p.min_quantity} {p.unit})" for p in reorder_parts[:20]))
    if in_stock_sample:
        lines.append("Наличие на складе (до 60 поз.):")
        lines.extend(in_stock_sample)

    return "\n".join(lines)


def _resolve_yandex_model_uri(folder_id: str, model_name: str) -> str:
    m = (model_name or "yandexgpt-5.1").strip()
    if m.startswith("gpt://"):
        return m
    return f"gpt://{folder_id}/{m}"


def call_yandex_gpt(
    messages: List[Dict[str, str]],
    temperature: float = 0.3,
    max_tokens: int = 2500,
) -> Dict[str, Any]:
    cfg = load_config()
    folder_id = (cfg.get("yandex_folder_id") or "").strip()
    api_key = (cfg.get("yandex_api_key") or "").strip()
    model_name = (cfg.get("yandex_model") or "yandexgpt-5.1").strip()

    if not folder_id or not api_key:
        return {
            "ok": False,
            "error": "Не настроены Folder ID и API-ключ Yandex Cloud. Откройте «Интеграции и ИИ» → вкладка «Настройки YandexGPT».",
        }

    model_uri = _resolve_yandex_model_uri(folder_id, model_name)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Api-Key {api_key}",
        "x-folder-id": folder_id,
    }
    last_err = ""

    oai_payload = {
        "model": model_uri,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    try:
        req = urllib.request.Request(
            "https://llm.api.cloud.yandex.net/v1/chat/completions",
            data=json.dumps(oai_payload).encode("utf-8"),
            method="POST",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or []
        if choices:
            text_out = (choices[0].get("message", {}).get("content") or "").strip()
            if text_out:
                return {"ok": True, "text": text_out}
    except urllib.error.HTTPError as e:
        err_raw = e.read().decode("utf-8", errors="ignore")
        if e.code in (401, 403):
            return {
                "ok": False,
                "error": f"Доступ запрещён Yandex Cloud ({e.code}). Проверьте API-ключ, Folder ID и роль ai.languageModels.user.",
            }
        last_err = f"YandexGPT ({e.code}): {err_raw[:240]}"
    except Exception as e:
        last_err = str(e)

    native_msgs = [
        {"role": ("assistant" if m["role"] == "assistant" else m["role"]), "text": m["content"]}
        for m in messages
    ]
    native_payload = {
        "modelUri": model_uri,
        "completionOptions": {
            "stream": False,
            "temperature": temperature,
            "maxTokens": str(max_tokens),
        },
        "messages": native_msgs,
    }
    try:
        req = urllib.request.Request(
            "https://llm.api.cloud.yandex.net/foundationModels/v1/completion",
            data=json.dumps(native_payload).encode("utf-8"),
            method="POST",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        alts = data.get("result", {}).get("alternatives") or []
        if alts:
            text_out = (alts[0].get("message", {}).get("text") or "").strip()
            return {"ok": True, "text": text_out}
        return {"ok": False, "error": "YandexGPT вернул пустой ответ."}
    except urllib.error.HTTPError as e:
        err_raw = e.read().decode("utf-8", errors="ignore")
        return {"ok": False, "error": f"Ошибка YandexGPT ({e.code}): {err_raw[:260]}"}
    except Exception as e:
        return {"ok": False, "error": f"Нет связи с Yandex Cloud: {e} ({last_err})"}


def call_yandex_vision_ocr(file_bytes: bytes, filename: str) -> Dict[str, Any]:
    cfg = load_config()
    folder_id = (cfg.get("yandex_folder_id") or "").strip()
    api_key = (cfg.get("yandex_api_key") or "").strip()

    if not folder_id or not api_key:
        return {"ok": False, "error": "Не указаны Folder ID и API-ключ Yandex Cloud."}

    fn_low = (filename or "").lower()
    if fn_low.endswith(".pdf"):
        mime = "application/pdf"
    elif fn_low.endswith(".png"):
        mime = "PNG"
    else:
        mime = "JPEG"

    payload = {
        "mimeType": mime,
        "languageCodes": ["*"],
        "model": "page",
        "content": base64.b64encode(file_bytes).decode("ascii"),
    }
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Api-Key {api_key}",
        "x-folder-id": folder_id,
    }
    try:
        req = urllib.request.Request(
            "https://ocr.api.cloud.yandex.net/ocr/v1/recognizeText",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        ann = data.get("result", {}).get("textAnnotation") or {}
        full_text = (ann.get("fullText") or "").strip()
        if not full_text:
            return {"ok": False, "error": "Yandex Vision OCR не нашёл текст на изображении."}
        return {"ok": True, "text": full_text}
    except urllib.error.HTTPError as e:
        err_raw = e.read().decode("utf-8", errors="ignore")
        if e.code == 403:
            return {
                "ok": False,
                "error": "Для распознавания фото/PDF выдайте сервисному аккаунту роль ai.vision.user (или вставьте текст вручную).",
            }
        return {"ok": False, "error": f"Ошибка Yandex Vision OCR ({e.code}): {err_raw[:240]}"}
    except Exception as e:
        return {"ok": False, "error": f"Ошибка обращения к Yandex Vision OCR: {e}"}


# ==================== РЕГИСТРАЦИЯ РОУТОВ ====================

def register_integrations(app, templates):
    router = APIRouter()

    @router.get("/integrations", response_class=HTMLResponse)
    def integrations_page(request: Request):
        cfg = load_config()
        browser_found = bool(_find_headless_browser())
        return templates.TemplateResponse(
            request=request,
            name="integrations.html",
            context={
                "page_title": "Яндекс: ИИ, Почта и Диск",
                "active": "integrations",
                "cfg": cfg,
                "browser_found": browser_found,
                "apps_script_code": APPS_SCRIPT_BACKUP_CODE,
                "accounts": models.ACCOUNTS,
                "categories": models.PART_CATEGORIES,
                "today": date.today().isoformat(),
            },
        )

    @router.post("/api/integrations/save")
    async def api_save_integrations(body: dict):
        allowed = {
            "smtp_host", "smtp_port", "smtp_user", "smtp_password",
            "smtp_from_name", "smtp_signature",
            "ydisk_token", "ydisk_root_folder",
            "gdrive_script_url", "gdrive_secret",
            "yandex_folder_id", "yandex_api_key", "yandex_model",
        }
        updates = {k: v for k, v in body.items() if k in allowed}
        if "smtp_port" in updates:
            try:
                updates["smtp_port"] = int(updates["smtp_port"])
            except Exception:
                updates["smtp_port"] = 465
        save_config(updates)
        return {"ok": True, "message": "Настройки интеграций сохранены локально."}

    # ---------- ЯНДЕКС ПОЧТА + PDF ----------
    @router.post("/api/mail/test")
    async def api_mail_test(body: dict):
        cfg = load_config()
        target = (body.get("to_email") or cfg.get("smtp_user") or "").strip()
        return send_smtp_email(
            to_email=target,
            subject="Тест почты — ГазельСервисСпб CRM",
            body_text="Яндекс Почта успешно подключена к вашей CRM!\n\n" + (cfg.get("smtp_signature") or ""),
        )

    @router.get("/api/mail/order-meta/{order_id}")
    def api_mail_order_meta(order_id: int, db: Session = Depends(get_db)):
        order = (
            db.query(models.Order)
            .options(joinedload(models.Order.client), joinedload(models.Order.master), selectinload(models.Order.items))
            .filter(models.Order.id == order_id)
            .first()
        )
        if not order:
            return {"ok": False, "error": "Заказ-наряд не найден"}

        cfg = load_config()
        client_email = getattr(order.client, "email", "") if order.client else ""
        client_name = order.client.name if order.client else "уважаемый клиент"
        is_org = bool(order.client and order.client.client_type in ("ИП", "Юридическое лицо"))

        works_lines = [f"• {i.work_name}" for i in order.items if i.work_name]
        default_body = (
            f"Здравствуйте, {client_name}!\n\n"
            f"Направляем вам документы по заказ-наряду № ЗН-{order.id} от {order.created_date.strftime('%d.%m.%Y')} "
            f"на автомобиль {order.car_model or 'ГАЗ Газель'} (госномер {order.car_number}).\n\n"
            + ("Выполненные работы:\n" + "\n".join(works_lines) + "\n\n" if works_lines else "")
            + f"Итого к оплате: {order.client_total:,.2f} ₽ (Без НДС).\n\n".replace(",", " ")
            + (cfg.get("smtp_signature") or "")
        )

        return {
            "ok": True,
            "order_id": order.id,
            "client_id": order.client_id,
            "client_name": client_name,
            "client_email": client_email or "",
            "car_number": order.car_number,
            "suggest_upd": is_org,
            "default_subject": f"Заказ-наряд № ЗН-{order.id} ({order.car_number}) — ГазельСервисСпб",
            "default_body": default_body,
            "pdf_ready": bool(_find_headless_browser()),
        }

    @router.post("/api/mail/send-order/{order_id}")
    async def api_mail_send_order(order_id: int, body: dict, db: Session = Depends(get_db)):
        order = (
            db.query(models.Order)
            .options(
                joinedload(models.Order.client),
                joinedload(models.Order.car),
                joinedload(models.Order.master),
                selectinload(models.Order.items).joinedload(models.OrderItem.part),
            )
            .filter(models.Order.id == order_id)
            .first()
        )
        if not order:
            return {"ok": False, "error": "Заказ-наряд не найден"}

        to_email = (body.get("to_email") or "").strip()
        subject = (body.get("subject") or f"Заказ-наряд № ЗН-{order.id}").strip()
        text_body = body.get("body") or ""
        attach_zn = bool(body.get("attach_zn", True))
        attach_act = bool(body.get("attach_act", False))
        attach_upd = bool(body.get("attach_upd", False))
        include_stamp = bool(body.get("include_stamp", False))
        save_client_email = bool(body.get("save_client_email", True))

        if save_client_email and order.client and to_email and "@" in to_email:
            order.client.email = to_email
            db.commit()

        attachments = []
        if attach_zn:
            attachments.append(render_order_document(templates, order, "order", include_stamp=include_stamp))
        if attach_act:
            attachments.append(render_order_document(templates, order, "act", include_stamp=include_stamp))
        if attach_upd:
            attachments.append(render_order_document(templates, order, "upd", include_stamp=include_stamp))

        for ef in (body.get("extra_files") or []):
            try:
                fname = (ef.get("filename") or "file.bin").strip()
                b64_data = ef.get("content_b64") or ""
                if "," in b64_data:
                    b64_data = b64_data.split(",", 1)[1]
                raw_bytes = base64.b64decode(b64_data)
                ext = Path(fname).suffix.lstrip(".").lower() or "bin"
                attachments.append((fname, raw_bytes, ext))
            except Exception:
                pass

        res = send_smtp_email(to_email, subject, text_body, attachments)
        if res.get("ok"):
            attached_names = [a[0] for a in attachments]
            res["message"] = f"Письмо отправлено на {to_email}" + (f" (вложения: {', '.join(attached_names)})" if attached_names else "")
        return res

    # ---------- ЯНДЕКС ДИСК ----------
    @router.post("/api/ydisk/ping")
    async def api_ydisk_ping():
        cfg = load_config()
        token = (cfg.get("ydisk_token") or "").strip()
        if not token:
            return {"ok": False, "error": "Укажите OAuth-токен Яндекс Диска."}
        try:
            req = urllib.request.Request("https://cloud-api.yandex.net/v1/disk/", headers=_ydisk_headers(token))
            with urllib.request.urlopen(req, timeout=15) as resp:
                info = json.loads(resp.read().decode("utf-8"))
            used_gb = round((info.get("used_space") or 0) / (1024 ** 3), 2)
            total_gb = round((info.get("total_space") or 0) / (1024 ** 3), 1)
            return {"ok": True, "message": f"Яндекс Диск подключён (занято {used_gb} из {total_gb} ГБ)."}
        except urllib.error.HTTPError as e:
            return {"ok": False, "error": f"Ошибка авторизации Яндекс Диска (HTTP {e.code}). Проверьте OAuth-токен."}
        except Exception as e:
            return {"ok": False, "error": f"Нет связи с Яндекс Диском: {e}"}

    @router.post("/api/ydisk/push")
    async def api_ydisk_push(body: dict):
        return _push_to_ydisk(keep_snapshot=bool(body.get("keep_snapshot", True)))

    @router.post("/api/ydisk/pull")
    async def api_ydisk_pull():
        cfg = load_config()
        token = (cfg.get("ydisk_token") or "").strip()
        root_dir = (cfg.get("ydisk_root_folder") or "GazelCRM").strip("/")
        if not token:
            return {"ok": False, "error": "Укажите OAuth-токен Яндекс Диска."}
        try:
            raw = _ydisk_download_bytes(token, f"{root_dir}/gazel.db")
            if not raw.startswith(b"SQLite format 3"):
                return {"ok": False, "error": "Скачанный файл не является базой SQLite."}
            engine.dispose()
            if DB_PATH.exists():
                shutil.copy2(DB_PATH, Path("gazel.db.before_ydisk_pull"))
            DB_PATH.write_bytes(raw)
            ts = datetime.now().strftime("%d.%m.%Y %H:%M")
            save_config({"ydisk_last_sync": f"Загрузка {ts}"})
            return {"ok": True, "message": "База загружена с Яндекс Диска (старая сохранена в gazel.db.before_ydisk_pull).", "last_sync": f"Загрузка {ts}"}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {"ok": False, "error": f"В папке «{root_dir}» на Яндекс Диске ещё нет файла gazel.db."}
            return {"ok": False, "error": f"Ошибка Яндекс Диска (HTTP {e.code})"}
        except Exception as e:
            return {"ok": False, "error": f"Ошибка загрузки с Яндекс Диска: {e}"}

    @router.post("/api/ydisk/upload-order/{order_id}")
    async def api_ydisk_upload_order(order_id: int, body: dict, db: Session = Depends(get_db)):
        cfg = load_config()
        token = (cfg.get("ydisk_token") or "").strip()
        root_dir = (cfg.get("ydisk_root_folder") or "GazelCRM").strip("/")
        if not token:
            return {"ok": False, "error": "Укажите OAuth-токен Яндекс Диска в разделе «Интеграции и ИИ»."}

        order = (
            db.query(models.Order)
            .options(
                joinedload(models.Order.client),
                joinedload(models.Order.car),
                joinedload(models.Order.master),
                selectinload(models.Order.items).joinedload(models.OrderItem.part),
            )
            .filter(models.Order.id == order_id)
            .first()
        )
        if not order:
            return {"ok": False, "error": "Заказ-наряд не найден"}

        docs_to_send = []
        if body.get("attach_zn", True):
            docs_to_send.append(render_order_document(templates, order, "order"))
        if body.get("attach_upd", False):
            docs_to_send.append(render_order_document(templates, order, "upd"))
        if not docs_to_send:
            return {"ok": False, "error": "Выберите хотя бы один документ (ЗН или УПД)"}

        client_folder = re.sub(r'[\\/:*?"<>|]', "", (order.client.name if order.client else order.car_number))[:50].strip() or "Без_клиента"
        target_dir = f"{root_dir}/Документы/{client_folder}"
        try:
            _ydisk_ensure_folder(token, target_dir)
            saved_names = []
            for fname, fbytes, _ in docs_to_send:
                _ydisk_upload_bytes(token, f"{target_dir}/{fname}", fbytes)
                saved_names.append(fname)
            return {
                "ok": True,
                "message": f"Сохранено на Яндекс Диск в «{target_dir}»: {', '.join(saved_names)}",
            }
        except Exception as e:
            return {"ok": False, "error": f"Ошибка загрузки на Яндекс Диск: {e}"}

    # ---------- GOOGLE ДИСК (РЕЗЕРВНЫЙ БЭКАП) ----------
    @router.post("/api/gdrive/ping")
    async def api_gdrive_ping():
        res = _gdrive_post({"action": "ping"}, timeout=20)
        if res.get("ok"):
            res["message"] = f"Личный Google Диск подключён (папка «{res.get('folder', 'GazelCRM_Backup')}»)."
        return res

    @router.post("/api/gdrive/push")
    async def api_gdrive_push(body: dict):
        return _push_to_gdrive(keep_snapshot=bool(body.get("keep_snapshot", True)))

    @router.post("/api/gdrive/pull")
    async def api_gdrive_pull():
        res = _gdrive_post({"action": "pull_db"}, timeout=90)
        if not res.get("ok"):
            return res
        b64 = res.get("content_b64")
        if not b64:
            return {"ok": False, "error": "Google Диск не вернул файл базы."}
        raw = base64.b64decode(b64)
        if not raw.startswith(b"SQLite format 3"):
            return {"ok": False, "error": "Скачанный файл не является корректной базой SQLite."}

        engine.dispose()
        if DB_PATH.exists():
            shutil.copy2(DB_PATH, Path("gazel.db.before_gdrive_pull"))
        DB_PATH.write_bytes(raw)
        ts = datetime.now().strftime("%d.%m.%Y %H:%M")
        save_config({"gdrive_last_sync": f"Восстановление {ts}"})
        return {
            "ok": True,
            "message": "База восстановлена с Google Диска (локальная копия сохранена в gazel.db.before_gdrive_pull).",
            "last_sync": f"Восстановление {ts}",
        }

    # ---------- ДВОЙНОЙ БЭКАП В ОДИН КЛИК (ЯНДЕКС + GOOGLE) ----------
    @router.post("/api/backup/push-all")
    async def api_backup_push_all():
        ya_res = _push_to_ydisk(keep_snapshot=True)
        gd_res = _push_to_gdrive(keep_snapshot=True)
        parts_msg = []
        parts_msg.append("Яндекс Диск: ОК" if ya_res.get("ok") else f"Яндекс Диск: {ya_res.get('error')}")
        parts_msg.append("Google Диск: ОК" if gd_res.get("ok") else f"Google Диск: {gd_res.get('error')}")
        both_ok = bool(ya_res.get("ok") and gd_res.get("ok"))
        any_ok = bool(ya_res.get("ok") or gd_res.get("ok"))
        return {
            "ok": both_ok,
            "partial": any_ok and not both_ok,
            "message": " | ".join(parts_msg),
            "ydisk_last_sync": ya_res.get("last_sync"),
            "gdrive_last_sync": gd_res.get("last_sync"),
        }

    # ---------- YANDEXGPT: ЧАТ, ПИСЬМА, ДИАГНОСТИКА, НАКЛАДНЫЕ ----------
    @router.post("/api/ai/chat")
    async def api_ai_chat(body: dict, db: Session = Depends(get_db)):
        message = (body.get("message") or "").strip()
        history = body.get("history") or []
        if not message:
            return {"ok": False, "error": "Введите вопрос"}

        snapshot = _build_crm_context_snapshot(db)
        system_prompt = (
            "Ты — встроенный ИИ-помощник и бизнес-аналитик CRM автосервиса «ГазельСервисСпб» "
            "(специализированный сервис коммерческих автомобилей ГАЗель Бизнес/NEXT, УМЗ, EvoTech, Cummins).\n"
            "Отвечай чётко, по делу, на русском языке, опираясь строго на актуальные данные из базы CRM ниже. "
            "Не выдумывай цифры, которых нет в сводке. Если данных нет в базе — прямо скажи об этом.\n\n"
            "АКТУАЛЬНЫЙ СРЕЗ БАЗЫ CRM:\n" + snapshot
        )

        msgs: List[Dict[str, str]] = [{"role": "system", "content": system_prompt}]
        for h in history[-10:]:
            role = "assistant" if h.get("role") in ("assistant", "model") else "user"
            txt = (h.get("text") or "").strip()
            if txt:
                msgs.append({"role": role, "content": txt})
        msgs.append({"role": "user", "content": message})

        return call_yandex_gpt(messages=msgs, temperature=0.25)

    @router.post("/api/ai/draft-email/{order_id}")
    async def api_ai_draft_email(order_id: int, db: Session = Depends(get_db)):
        order = (
            db.query(models.Order)
            .options(joinedload(models.Order.client), joinedload(models.Order.master), selectinload(models.Order.items))
            .filter(models.Order.id == order_id)
            .first()
        )
        if not order:
            return {"ok": False, "error": "Заказ-наряд не найден"}

        cfg = load_config()
        client_name = order.client.name if order.client else "уважаемый клиент"
        works = [f"- {i.work_name} ({i.work_qty or 1} × {i.work_price} ₽)" for i in order.items if i.work_name]
        parts = [
            f"- {i.part_name} ({i.part_qty or 1} шт)" + (" [запчасть клиента]" if getattr(i, "is_client_part", False) else f" — {i.part_sell_price} ₽")
            for i in order.items if i.part_name
        ]
        prompt = (
            f"Напиши готовый текст электронного письма клиенту от автосервиса «ГазельСервисСпб».\n"
            f"Клиент: {client_name}\n"
            f"Авто: {order.car_model or 'ГАЗ Газель'}, госномер {order.car_number}, пробег: {order.mileage or 'не указан'}\n"
            f"Причина обращения: {order.complaint or 'плановый ремонт / обслуживание'}\n"
            f"Статус заказа: {order.status}\n"
            f"Работы:\n" + ("\n".join(works) or "нет") + "\n"
            f"Запчасти:\n" + ("\n".join(parts) or "нет") + "\n"
            f"Итоговая сумма: {order.client_total:,.2f} ₽ (Без НДС)\n"
            f"Подпись в конце письма:\n{cfg.get('smtp_signature') or ''}\n\n"
            "Требования: верни ТОЛЬКО готовый текст письма (без строки Тема и без вводных комментариев), "
            "вежливый деловой тон, упомяни что документы (Заказ-наряд / УПД) во вложении, и добавь 1–2 практичные рекомендации по эксплуатации после ремонта."
        )
        return call_yandex_gpt(messages=[{"role": "user", "content": prompt}], temperature=0.4)

    @router.post("/api/ai/diagnose")
    async def api_ai_diagnose(body: dict, db: Session = Depends(get_db)):
        complaint = (body.get("complaint") or "").strip()
        engine_info = (body.get("engine") or "").strip()
        if not complaint:
            return {"ok": False, "error": "Опишите жалобу клиента или симптомы"}

        parts = db.query(models.Part).filter(models.Part.quantity > 0).order_by(models.Part.name.asc()).all()
        stock_text = "\n".join(
            f"- [{p.internal_code or '-'} | {p.sku or '-'}] {p.name} (в наличии {p.quantity} {p.unit}, продажа {p.sell_price} ₽)"
            for p in parts[:100]
        ) or "Склад пока пуст."

        prompt = (
            f"Ты опытный мастер-приёмщик и диагност специализированного сервиса ГАЗель (Бизнес, NEXT, УМЗ 4216, EvoTech 2.7, Cummins ISF 2.8).\n"
            f"Автомобиль / двигатель: {engine_info or 'ГАЗель (не уточнён)'}\n"
            f"Жалоба клиента / сообщение: {complaint}\n\n"
            f"Текущие запчасти в наличии на нашем складе:\n{stock_text}\n\n"
            "Дай структурированный ответ:\n"
            "1. Вероятные причины (от наиболее частой к редкой).\n"
            "2. Чек-лист проверки механику на подъёмнике.\n"
            "3. Предварительный список работ для сметы.\n"
            "4. Какие запчасти понадобятся (отдельно отметь позиции, которые УЖЕ ЕСТЬ на нашем складе с ценами)."
        )
        return call_yandex_gpt(messages=[{"role": "user", "content": prompt}], temperature=0.35)

    @router.post("/api/ai/parse-invoice")
    async def api_ai_parse_invoice(
        text_input: str = Form(""),
        file: Optional[UploadFile] = File(None),
    ):
        extracted_text = (text_input or "").strip()

        if file and file.filename:
            raw = await file.read()
            if raw:
                ocr_res = call_yandex_vision_ocr(raw, file.filename)
                if not ocr_res.get("ok"):
                    return ocr_res
                extracted_text = (extracted_text + "\n\n" + ocr_res["text"]).strip()

        if not extracted_text:
            return {"ok": False, "error": "Загрузите фото/PDF накладной или вставьте её текст."}

        system_prompt = (
            "Ты извлекаешь данные из накладной поставщика автозапчастей (УПД, ТОРГ-12, счёт, чек или список) для прихода на склад.\n"
            "Верни СТРОГО валидный JSON без пояснений и без markdown-разметки в следующем формате:\n"
            "{\n"
            '  "supplier": "Название поставщика или пустая строка",\n'
            '  "invoice_number": "Номер накладной/счёта или пустая строка",\n'
            '  "supply_date": "YYYY-MM-DD (если нет, пустая строка)",\n'
            '  "items": [\n'
            '    {"sku": "артикул", "name": "наименование запчасти", "quantity": 1, "unit": "шт", "buy_price": 0}\n'
            "  ]\n"
            "}\n"
            "В buy_price указывай цену ЗА ОДНУ ЕДИНИЦУ (если указана только сумма за всё количество — раздели на quantity)."
        )
        res = call_yandex_gpt(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": "ТЕКСТ НАКЛАДНОЙ:\n" + extracted_text[:18000]},
            ],
            temperature=0.1,
            max_tokens=3000,
        )
        if not res.get("ok"):
            return res

        raw_txt = res.get("text", "").strip()
        raw_txt = re.sub(r"^```(?:json)?\s*", "", raw_txt)
        raw_txt = re.sub(r"\s*```$", "", raw_txt)
        json_match = re.search(r"\{.*\}", raw_txt, flags=re.DOTALL)
        if json_match:
            raw_txt = json_match.group(0)
        try:
            parsed = json.loads(raw_txt)
            return {"ok": True, "data": parsed}
        except Exception as e:
            return {"ok": False, "error": f"Не удалось разобрать JSON от YandexGPT: {e}", "raw": raw_txt[:400]}

    @router.post("/api/ai/commit-invoice")
    async def api_ai_commit_invoice(body: dict, db: Session = Depends(get_db)):
        items = body.get("items") or []
        if not items:
            return {"ok": False, "error": "Нет позиций для оприходования"}

        supply_date_str = (body.get("supply_date") or "").strip()
        try:
            s_date = datetime.strptime(supply_date_str[:10], "%Y-%m-%d").date() if supply_date_str else date.today()
        except ValueError:
            s_date = date.today()

        supplier = (body.get("supplier") or "").strip()
        invoice_number = (body.get("invoice_number") or "").strip()
        payment_method = (body.get("payment_method") or "Безналичный расчет").strip()
        markup_pct = _parse_float(body.get("markup_pct") or 0)
        record_dds = bool(body.get("record_dds", False))
        dds_account = (body.get("dds_account") or "Расчетный счет").strip()

        added_count = 0
        total_invoice_buy = 0.0

        for row in items:
            name = (row.get("name") or "").strip()
            qty = _parse_float(row.get("quantity") or 0)
            if not name or qty <= 0:
                continue
            sku = (row.get("sku") or "").strip().upper()
            unit = (row.get("unit") or "шт").strip() or "шт"
            buy_price = round(_parse_float(row.get("buy_price") or 0), 2)
            sell_price = round(_parse_float(row.get("sell_price") or 0), 2)
            if sell_price <= 0 and buy_price > 0:
                sell_price = round(buy_price * (1.0 + markup_pct / 100.0)) if markup_pct > 0 else buy_price

            part = None
            if sku:
                part = db.query(models.Part).filter(models.Part.sku == sku).first()
            if not part:
                part = db.query(models.Part).filter(models.Part.name == name).first()

            if not part:
                part = models.Part(
                    internal_code=_generate_internal_code(db),
                    sku=sku,
                    name=name,
                    category="Запчасти",
                    unit=unit,
                    quantity=0.0,
                    buy_price=buy_price,
                    sell_price=sell_price,
                )
                db.add(part)
                db.flush()
            else:
                if sku and not part.sku:
                    part.sku = sku
                if buy_price > 0:
                    part.buy_price = buy_price
                if sell_price > 0:
                    part.sell_price = sell_price

            part.quantity = round((part.quantity or 0.0) + qty, 3)
            part.last_supply_date = s_date
            if invoice_number:
                part.last_invoice_number = invoice_number

            total_invoice_buy += round(qty * buy_price, 2)
            db.add(models.StockMovement(
                part_id=part.id,
                move_date=s_date,
                move_type="Приход",
                quantity=qty,
                buy_price=buy_price,
                sell_price=sell_price,
                payment_method=payment_method,
                invoice_number=invoice_number,
                supplier=supplier,
                comment="Приход из ИИ-сканера накладной (YandexGPT)",
            ))
            added_count += 1

        if record_dds and total_invoice_buy > 0 and added_count > 0:
            inv_txt = f" № {invoice_number}" if invoice_number else ""
            sup_txt = f" ({supplier})" if supplier else ""
            db.add(models.Transaction(
                tx_date=s_date,
                account=dds_account,
                tx_type="Расход",
                amount=round(total_invoice_buy, 2),
                category="Запчасти",
                description=f"Закупка по накладной{inv_txt}{sup_txt} — {added_count} поз.",
            ))

        db.commit()
        return {"ok": True, "message": f"Оприходовано на склад позиций: {added_count} (закупка {total_invoice_buy:,.2f} ₽)".replace(",", " ")}

    app.include_router(router)
