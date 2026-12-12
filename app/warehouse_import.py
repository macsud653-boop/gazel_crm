import csv
import io
import json
import re
import time
import uuid
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models
from app.database import engine, get_db

# Кэш предпросмотра загруженных файлов (token -> данные)
_PREVIEW_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_TTL_SEC = 1800  # 30 минут


def _ensure_import_batches_table() -> None:
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS import_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                filename TEXT DEFAULT '',
                status TEXT DEFAULT 'active',
                created_count INTEGER DEFAULT 0,
                updated_count INTEGER DEFAULT 0,
                skipped_count INTEGER DEFAULT 0,
                snapshot_json TEXT NOT NULL
            )
        """))


def _cleanup_preview_cache() -> None:
    now = time.time()
    expired = [k for k, v in _PREVIEW_CACHE.items() if now - v.get("ts", 0) > _CACHE_TTL_SEC]
    for k in expired:
        _PREVIEW_CACHE.pop(k, None)
    if len(_PREVIEW_CACHE) > 15:
        oldest = sorted(_PREVIEW_CACHE.items(), key=lambda kv: kv[1].get("ts", 0))[: len(_PREVIEW_CACHE) - 10]
        for k, _ in oldest:
            _PREVIEW_CACHE.pop(k, None)


def _parse_num(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return 0.0
    s = s.replace("\xa0", "").replace("\u202f", "").replace(" ", "")
    s = re.sub(r"(₽|руб\.?|р\.?|шт\.?|л\.?|кг\.?|компл\.?)$", "", s, flags=re.IGNORECASE)
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    else:
        s = s.replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return 0.0
    try:
        return float(m.group(0))
    except ValueError:
        return 0.0


def _decode_csv_bytes(raw: bytes, forced_encoding: str = "auto") -> Tuple[str, str]:
    if forced_encoding and forced_encoding != "auto":
        try:
            return raw.decode(forced_encoding), forced_encoding
        except Exception:
            return raw.decode(forced_encoding, errors="replace"), forced_encoding

    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            pass

    for enc in ("utf-8", "cp1251", "cp866"):
        try:
            decoded = raw.decode(enc)
            if enc == "utf-8" or any("\u0400" <= ch <= "\u04ff" for ch in decoded[:2000]):
                return decoded, enc
        except UnicodeDecodeError:
            continue

    return raw.decode("cp1251", errors="replace"), "cp1251"


def _detect_delimiter(text_data: str, forced_delim: str = "auto") -> str:
    if forced_delim and forced_delim != "auto":
        return "\t" if forced_delim == "tab" else forced_delim

    lines = [ln for ln in text_data.splitlines() if ln.strip()][:15]
    if not lines:
        return ";"

    candidates = [";", ",", "\t", "|"]
    best_delim = ";"
    best_score = -1.0

    for d in candidates:
        counts = [ln.count(d) for ln in lines]
        non_zero = [c for c in counts if c > 0]
        if not non_zero:
            continue
        avg = sum(non_zero) / len(non_zero)
        consistency = len(non_zero) / len(lines)
        spread = (max(non_zero) - min(non_zero)) if len(non_zero) > 1 else 0
        # Русский Excel чаще всего сохраняет с ';'
        bonus = 0.25 if d == ";" else 0.0
        score = (consistency * 10.0) + min(avg, 12.0) - (spread * 0.5) + bonus
        if score > best_score:
            best_score = score
            best_delim = d

    return best_delim


def _read_table_file(raw: bytes, filename: str, encoding: str = "auto", delimiter: str = "auto") -> Tuple[List[List[str]], Dict[str, str]]:
    fn_low = (filename or "").lower()
    if fn_low.endswith((".xlsx", ".xlsm")):
        try:
            import openpyxl
        except ImportError as err:
            raise RuntimeError("Для файлов .xlsx требуется библиотека openpyxl (pip install openpyxl).") from err

        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        ws = wb.active
        rows: List[List[str]] = []
        for r in ws.iter_rows(values_only=True):
            str_row = [("" if c is None else str(c).strip()) for c in r]
            if any(str_row):
                rows.append(str_row)
        wb.close()
        return rows, {"encoding": "xlsx", "delimiter": "xlsx"}

    text_data, used_enc = _decode_csv_bytes(raw, encoding)
    used_delim = _detect_delimiter(text_data, delimiter)
    reader = csv.reader(io.StringIO(text_data), delimiter=used_delim)
    rows = []
    for r in reader:
        cleaned = [c.strip() for c in r]
        if any(cleaned):
            rows.append(cleaned)
    delim_label = "tab" if used_delim == "\t" else used_delim
    return rows, {"encoding": used_enc, "delimiter": delim_label}


_HEADER_KEYWORDS = (
    "наимен", "назван", "товар", "запчаст", "номенкл", "позиц", "name", "title",
    "артикул", "арт", "sku", "oem", "каталож",
    "остат", "кол-во", "колич", "qty", "count",
    "цена", "закуп", "покуп", "продаж", "розн", "price", "buy", "sell",
    "ед.", "ед ", "единиц", "unit", "катег", "групп",
)


def _find_header_row(rows: List[List[str]]) -> int:
    best_idx = 0
    best_hits = 0
    for idx, row in enumerate(rows[:15]):
        hits = 0
        for cell in row:
            low = cell.lower().strip()
            if not low:
                continue
            if any(kw in low for kw in _HEADER_KEYWORDS):
                hits += 1
        if hits > best_hits:
            best_hits = hits
            best_idx = idx
    return best_idx if best_hits >= 2 else 0


def _is_index_header(h: str) -> bool:
    low = h.lower().strip()
    if low in ("№", "№ п/п", "п/п", "n", "no", "num", "#", "id", "номер", "№п/п"):
        return True
    return low.startswith("№") and "внутр" not in low and "кат" not in low


def _guess_mapping(headers: List[str]) -> Dict[str, int]:
    mapping = {
        "name": -1,
        "sku": -1,
        "internal_code": -1,
        "quantity": -1,
        "unit": -1,
        "buy_price": -1,
        "sell_price": -1,
        "category": -1,
        "min_quantity": -1,
    }
    used = set()

    def pick(field: str, patterns: List[str]) -> None:
        for pat in patterns:
            for idx, h in enumerate(headers):
                if idx in used or _is_index_header(h):
                    continue
                low = h.lower().strip()
                if re.search(pat, low):
                    mapping[field] = idx
                    used.add(idx)
                    return

    pick("name", [r"наимен", r"назван", r"номенкл", r"товар", r"запчаст", r"^name$", r"title", r"позиц"])
    pick("sku", [r"артикул", r"каталож", r"oem", r"sku", r"^арт\.?$", r"код произв", r"part.*num"])
    pick("internal_code", [r"внутр", r"инв", r"^код$"])
    pick("min_quantity", [r"мин\.?\s*ост", r"мин\.?\s*кол", r"несниж", r"min_qty", r"^мин$"])
    pick("quantity", [r"остат", r"кол-?во", r"колич", r"^кол\.?$", r"налич", r"qty", r"count"])
    pick("unit", [r"ед\.?\s*изм", r"^ед\.?$", r"единиц", r"unit"])
    pick("buy_price", [r"закуп", r"покуп", r"себестоим", r"приход", r"опт", r"buy"])
    pick("sell_price", [r"продаж", r"розн", r"клиент", r"sell", r"выход"])
    pick("category", [r"катег", r"групп", r"раздел", r"category"])

    # Если осталась просто колонка «Цена» без уточнения — ставим в закупку или продажу
    if mapping["buy_price"] == -1:
        pick("buy_price", [r"^цена", r"price", r"стоим"])
    elif mapping["sell_price"] == -1:
        pick("sell_price", [r"^цена", r"price", r"стоим"])

    return mapping


def _generate_internal_code(db: Session, used_codes: set) -> str:
    num = len(used_codes) + 1
    while True:
        candidate = f"ГЗ-{num:04d}"
        if candidate not in used_codes:
            used_codes.add(candidate)
            return candidate
        num += 1


def register_warehouse_import(app) -> None:
    _ensure_import_batches_table()
    router = APIRouter()

    @router.post("/api/warehouse/import/preview")
    async def api_import_preview(
        file: Optional[UploadFile] = File(None),
        token: str = Form(""),
        encoding: str = Form("auto"),
        delimiter: str = Form("auto"),
        header_row: int = Form(-1),
    ):
        _cleanup_preview_cache()

        raw: Optional[bytes] = None
        filename = ""
        if file and file.filename:
            raw = await file.read()
            filename = file.filename
            token = uuid.uuid4().hex
        elif token and token in _PREVIEW_CACHE:
            raw = _PREVIEW_CACHE[token]["raw"]
            filename = _PREVIEW_CACHE[token]["filename"]
        else:
            return {"ok": False, "error": "Выберите CSV или Excel (.xlsx) файл."}

        if not raw:
            return {"ok": False, "error": "Файл пустой."}

        try:
            all_rows, meta = _read_table_file(raw, filename, encoding=encoding, delimiter=delimiter)
        except Exception as e:
            return {"ok": False, "error": f"Не удалось прочитать файл: {e}"}

        if not all_rows:
            return {"ok": False, "error": "В файле не найдено заполненных строк."}

        max_cols = max(len(r) for r in all_rows)
        norm_rows = [r + [""] * (max_cols - len(r)) for r in all_rows]

        h_idx = header_row if (0 <= header_row < len(norm_rows)) else _find_header_row(norm_rows)
        headers = [
            (c if c else f"Колонка {i + 1}")
            for i, c in enumerate(norm_rows[h_idx])
        ]
        data_rows = [r for r in norm_rows[h_idx + 1:] if any(cell.strip() for cell in r)]
        mapping = _guess_mapping(headers)

        _PREVIEW_CACHE[token] = {
            "ts": time.time(),
            "raw": raw,
            "filename": filename,
            "headers": headers,
            "data_rows": data_rows,
            "header_row": h_idx,
            "meta": meta,
        }

        warnings = []
        if len(headers) == 1 and not filename.lower().endswith(".xlsx"):
            warnings.append("Найдена всего 1 колонка — попробуйте переключить разделитель (';', ',' или Tab) выше.")
        if mapping["name"] == -1:
            warnings.append("Колонка «Наименование» не определилась автоматически — выберите её в списке ниже.")

        return {
            "ok": True,
            "token": token,
            "filename": filename,
            "encoding": meta["encoding"],
            "delimiter": meta["delimiter"],
            "header_row": h_idx,
            "headers": headers,
            "mapping": mapping,
            "total_rows": len(data_rows),
            "sample_rows": data_rows[:25],
            "warnings": warnings,
        }

    @router.post("/api/warehouse/import/commit")
    async def api_import_commit(body: dict, db: Session = Depends(get_db)):
        token = (body.get("token") or "").strip()
        cached = _PREVIEW_CACHE.get(token)
        if not cached:
            return {"ok": False, "error": "Сессия предпросмотра истекла. Загрузите файл заново."}

        mapping = body.get("mapping") or {}
        name_col = int(mapping.get("name", -1))
        if name_col < 0:
            return {"ok": False, "error": "Обязательно укажите колонку «Наименование»."}

        sku_col = int(mapping.get("sku", -1))
        code_col = int(mapping.get("internal_code", -1))
        qty_col = int(mapping.get("quantity", -1))
        unit_col = int(mapping.get("unit", -1))
        buy_col = int(mapping.get("buy_price", -1))
        sell_col = int(mapping.get("sell_price", -1))
        cat_col = int(mapping.get("category", -1))
        min_col = int(mapping.get("min_quantity", -1))

        qty_mode = (body.get("qty_mode") or "add").strip()  # 'add' | 'replace'
        markup_pct = _parse_num(body.get("markup_pct") or 0)
        default_category = (body.get("default_category") or "Запчасти").strip() or "Запчасти"
        supplier = (body.get("supplier") or "").strip()
        invoice_number = (body.get("invoice_number") or "").strip()
        filename = cached["filename"]
        data_rows = cached["data_rows"]

        existing_codes = {
            (row[0] or "").strip().upper()
            for row in db.query(models.Part.internal_code).all()
            if row[0]
        }

        created_part_ids: List[int] = []
        updated_parts_map: Dict[int, Dict[str, Any]] = {}
        movement_ids: List[int] = []
        created_count = 0
        updated_count = 0
        skipped_count = 0
        today = date.today()

        def cell(row: List[str], idx: int) -> str:
            return row[idx].strip() if 0 <= idx < len(row) else ""

        for row in data_rows:
            name = cell(row, name_col)
            if not name or name.lower() in ("итого", "всего", "итого:", "всего:"):
                skipped_count += 1
                continue

            sku = cell(row, sku_col).upper() if sku_col >= 0 else ""
            internal_code = cell(row, code_col).upper() if code_col >= 0 else ""
            qty = round(_parse_num(cell(row, qty_col)), 3) if qty_col >= 0 else 0.0
            if qty < 0:
                qty = 0.0
            unit = (cell(row, unit_col) if unit_col >= 0 else "") or "шт"
            buy_price = round(max(0.0, _parse_num(cell(row, buy_col))), 2) if buy_col >= 0 else 0.0
            sell_price = round(max(0.0, _parse_num(cell(row, sell_col))), 2) if sell_col >= 0 else 0.0
            if sell_price <= 0 and buy_price > 0 and markup_pct > 0:
                sell_price = round(buy_price * (1.0 + markup_pct / 100.0))
            category = (cell(row, cat_col) if cat_col >= 0 else "") or default_category
            min_qty = round(max(0.0, _parse_num(cell(row, min_col))), 3) if min_col >= 0 else 0.0

            part = None
            if internal_code:
                part = db.query(models.Part).filter(models.Part.internal_code == internal_code).first()
            if not part and sku:
                part = db.query(models.Part).filter(models.Part.sku == sku).first()
            if not part:
                part = db.query(models.Part).filter(models.Part.name == name).first()

            if not part:
                code_to_use = internal_code if (internal_code and internal_code not in existing_codes) else _generate_internal_code(db, existing_codes)
                existing_codes.add(code_to_use)
                part_kwargs: Dict[str, Any] = {
                    "internal_code": code_to_use,
                    "sku": sku,
                    "name": name,
                    "category": category,
                    "unit": unit,
                    "quantity": qty,
                    "buy_price": buy_price,
                    "sell_price": sell_price,
                    "last_supply_date": today,
                    "last_invoice_number": invoice_number,
                }
                if hasattr(models.Part, "min_quantity"):
                    part_kwargs["min_quantity"] = min_qty
                part = models.Part(**part_kwargs)
                db.add(part)
                db.flush()
                created_part_ids.append(part.id)
                created_count += 1
                delta_qty = qty
            else:
                if part.id not in created_part_ids and part.id not in updated_parts_map:
                    updated_parts_map[part.id] = {
                        "part_id": part.id,
                        "prev_qty": float(part.quantity or 0.0),
                        "delta_qty": 0.0,
                        "prev_buy": float(part.buy_price or 0.0),
                        "prev_sell": float(part.sell_price or 0.0),
                        "prev_sku": part.sku or "",
                        "prev_unit": part.unit or "шт",
                        "prev_category": part.category or "Запчасти",
                        "prev_supply_date": part.last_supply_date.isoformat() if part.last_supply_date else "",
                        "prev_invoice": part.last_invoice_number or "",
                    }

                old_qty = float(part.quantity or 0.0)
                if qty_mode == "replace" and qty_col >= 0:
                    delta_qty = round(qty - old_qty, 3)
                    part.quantity = qty
                else:
                    delta_qty = qty
                    part.quantity = round(old_qty + qty, 3)

                if part.id in updated_parts_map:
                    updated_parts_map[part.id]["delta_qty"] = round(
                        updated_parts_map[part.id]["delta_qty"] + delta_qty, 3
                    )

                if sku and not part.sku:
                    part.sku = sku
                if buy_price > 0:
                    part.buy_price = buy_price
                if sell_price > 0:
                    part.sell_price = sell_price
                if unit_col >= 0 and unit:
                    part.unit = unit
                if cat_col >= 0 and category:
                    part.category = category
                part.last_supply_date = today
                if invoice_number:
                    part.last_invoice_number = invoice_number
                updated_count += 1

            if delta_qty > 0:
                mv = models.StockMovement(
                    part_id=part.id,
                    move_date=today,
                    move_type="Приход",
                    quantity=delta_qty,
                    buy_price=buy_price,
                    sell_price=sell_price,
                    payment_method="Импорт файла",
                    invoice_number=invoice_number,
                    supplier=supplier,
                    comment=f"Импорт из {filename}",
                )
                db.add(mv)
                db.flush()
                movement_ids.append(mv.id)

        snapshot = {
            "created_part_ids": created_part_ids,
            "updated_parts": list(updated_parts_map.values()),
            "movement_ids": movement_ids,
        }
        now_str = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        res_ins = db.execute(
            text("""
                INSERT INTO import_batches
                (created_at, filename, status, created_count, updated_count, skipped_count, snapshot_json)
                VALUES (:created_at, :filename, 'active', :c, :u, :s, :snap)
            """),
            {
                "created_at": now_str,
                "filename": filename,
                "c": created_count,
                "u": updated_count,
                "s": skipped_count,
                "snap": json.dumps(snapshot, ensure_ascii=False),
            },
        )
        batch_id = res_ins.lastrowid
        db.commit()
        _PREVIEW_CACHE.pop(token, None)

        return {
            "ok": True,
            "batch_id": batch_id,
            "message": f"Импорт #{batch_id} завершён: добавлено {created_count}, обновлено {updated_count}, пропущено {skipped_count}.",
        }

    @router.get("/api/warehouse/import/history")
    def api_import_history(db: Session = Depends(get_db)):
        rows = db.execute(
            text("""
                SELECT id, created_at, filename, status, created_count, updated_count, skipped_count
                FROM import_batches
                ORDER BY id DESC
                LIMIT 30
            """)
        ).fetchall()
        batches = [
            {
                "id": r[0],
                "created_at": r[1],
                "filename": r[2],
                "status": r[3],
                "created_count": r[4],
                "updated_count": r[5],
                "skipped_count": r[6],
            }
            for r in rows
        ]
        return {"ok": True, "batches": batches}

    @router.post("/api/warehouse/import/rollback/{batch_id}")
    async def api_import_rollback(batch_id: int, db: Session = Depends(get_db)):
        row = db.execute(
            text("SELECT id, status, snapshot_json, filename FROM import_batches WHERE id = :bid"),
            {"bid": batch_id},
        ).fetchone()
        if not row:
            return {"ok": False, "error": "Запись об импорте не найдена."}
        if row[1] == "reverted":
            return {"ok": False, "error": "Этот импорт уже был отменён ранее."}

        snapshot = json.loads(row[2] or "{}")
        created_part_ids = snapshot.get("created_part_ids") or []
        updated_parts = snapshot.get("updated_parts") or []
        movement_ids = snapshot.get("movement_ids") or []

        # 1. Удаляем движения прихода этого импорта
        if movement_ids:
            db.query(models.StockMovement).filter(
                models.StockMovement.id.in_(movement_ids)
            ).delete(synchronize_session=False)

        # 2. Откатываем изменения у ранее существовавших позиций
        reverted_updated = 0
        for item in updated_parts:
            part = db.query(models.Part).filter(models.Part.id == item["part_id"]).first()
            if not part:
                continue
            delta = float(item.get("delta_qty") or 0.0)
            part.quantity = round(max(0.0, float(part.quantity or 0.0) - delta), 3)
            part.buy_price = float(item.get("prev_buy") or 0.0)
            part.sell_price = float(item.get("prev_sell") or 0.0)
            part.sku = item.get("prev_sku") or ""
            part.unit = item.get("prev_unit") or "шт"
            part.category = item.get("prev_category") or "Запчасти"
            part.last_invoice_number = item.get("prev_invoice") or ""
            prev_dt = item.get("prev_supply_date") or ""
            if prev_dt:
                try:
                    part.last_supply_date = datetime.strptime(prev_dt[:10], "%Y-%m-%d").date()
                except ValueError:
                    pass
            reverted_updated += 1

        # 3. Удаляем новые позиции (если они не успели попасть в заказ-наряд)
        deleted_created = 0
        kept_in_orders = 0
        if created_part_ids:
            used_in_orders = {
                r[0]
                for r in db.query(models.OrderItem.part_id)
                .filter(models.OrderItem.part_id.in_(created_part_ids))
                .all()
                if r[0] is not None
            }
            for pid in created_part_ids:
                part = db.query(models.Part).filter(models.Part.id == pid).first()
                if not part:
                    continue
                if pid in used_in_orders:
                    part.quantity = 0.0
                    kept_in_orders += 1
                else:
                    db.query(models.StockMovement).filter(
                        models.StockMovement.part_id == pid
                    ).delete(synchronize_session=False)
                    db.delete(part)
                    deleted_created += 1

        db.execute(
            text("UPDATE import_batches SET status = 'reverted' WHERE id = :bid"),
            {"bid": batch_id},
        )
        db.commit()

        msg = f"Импорт #{batch_id} отменён: удалено новых позиций {deleted_created}, откачено обновлений {reverted_updated}."
        if kept_in_orders:
            msg += f" Позиций, уже использованных в заказ-нарядах (остаток обнулён, карточки сохранены): {kept_in_orders}."
        return {"ok": True, "message": msg}

    # ---------- ОЧИСТКА СТАРОГО КРИВОГО ИМПОРТА ЗА ВЫБРАННУЮ ДАТУ ----------
    @router.get("/api/warehouse/import/cleanup-preview")
    def api_cleanup_preview(date_str: str = Query(...), db: Session = Depends(get_db)):
        try:
            target_dt = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except ValueError:
            return {"ok": False, "error": "Неверный формат даты."}

        used_ids = {
            r[0]
            for r in db.query(models.OrderItem.part_id).filter(models.OrderItem.part_id.isnot(None)).all()
        }
        parts = (
            db.query(models.Part)
            .filter(models.Part.last_supply_date == target_dt)
            .order_by(models.Part.id.desc())
            .all()
        )
        removable = [p for p in parts if p.id not in used_ids]
        protected = len(parts) - len(removable)
        sample = [
            f"[{p.internal_code or '-'}] {p.name} (ост: {p.quantity}, закуп: {p.buy_price} ₽)"
            for p in removable[:8]
        ]
        return {
            "ok": True,
            "removable_count": len(removable),
            "protected_count": protected,
            "sample": sample,
        }

    @router.post("/api/warehouse/import/cleanup-date")
    async def api_cleanup_date(body: dict, db: Session = Depends(get_db)):
        date_str = (body.get("date_str") or "").strip()
        try:
            target_dt = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except ValueError:
            return {"ok": False, "error": "Неверный формат даты."}

        used_ids = {
            r[0]
            for r in db.query(models.OrderItem.part_id).filter(models.OrderItem.part_id.isnot(None)).all()
        }
        parts = db.query(models.Part).filter(models.Part.last_supply_date == target_dt).all()
        deleted = 0
        protected = 0
        for p in parts:
            if p.id in used_ids:
                protected += 1
                continue
            db.query(models.StockMovement).filter(models.StockMovement.part_id == p.id).delete(synchronize_session=False)
            db.delete(p)
            deleted += 1

        db.commit()
        msg = f"Удалено ошибочных позиций за {target_dt.strftime('%d.%m.%Y')}: {deleted} шт."
        if protected:
            msg += f" (пропущено {protected} шт., которые уже участвуют в заказ-нарядах)."
        return {"ok": True, "message": msg, "deleted": deleted}

    app.include_router(router)
