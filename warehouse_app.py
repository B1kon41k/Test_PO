"""Складской учёт: размещение, инвентаризация, списание (интерактивная версия).

Учебное приложение по курсовой работе «Автоматизация процессов учета
складского товара». Один файл, только стандартная библиотека Python.

Запуск:   python warehouse_app.py [порт]
Откройте: http://127.0.0.1:8000   (браузер откроется сам)

Состав (как на диаграммах компонентов и развёртывания):
  браузер (страница ниже)  ->  HTTP-сервер и API  ->  SQLite (warehouse.db)
Роли: кладовщик (приёмка, размещение, пересчёт),
      бухгалтер (списание, корректировка по итогам инвентаризации).
"""
import json
import os
import re
import sqlite3
import sys
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

DB_PATH = os.environ.get("WAREHOUSE_DB") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "warehouse.db")
LOCK = threading.Lock()
CON = None

STOREKEEPER, ACCOUNTANT = "кладовщик", "бухгалтер"
ROLE_CODES = {"storekeeper": STOREKEEPER, "accountant": ACCOUNTANT}   # в заголовке X-Role только латиница


class ApiError(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.message, self.code = message, code


# ============================ База данных ============================
SCHEMA = """
CREATE TABLE IF NOT EXISTS products(barcode TEXT PRIMARY KEY, name TEXT, category TEXT, invoice TEXT);
CREATE TABLE IF NOT EXISTS rules(category TEXT PRIMARY KEY, zone TEXT, conditions TEXT, shelf_life_days INTEGER);
CREATE TABLE IF NOT EXISTS cells(cell_id TEXT PRIMARY KEY, zone TEXT, rack INTEGER, shelf INTEGER, capacity INTEGER);
CREATE TABLE IF NOT EXISTS stock(cell_id TEXT, barcode TEXT, qty INTEGER, PRIMARY KEY(cell_id, barcode));
CREATE TABLE IF NOT EXISTS incoming(barcode TEXT PRIMARY KEY, qty INTEGER);
CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY AUTOINCREMENT, cell_id TEXT, status TEXT,
    expected TEXT, actual TEXT, report TEXT, started TEXT);
CREATE TABLE IF NOT EXISTS writeoffs(id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, barcode TEXT,
    qty INTEGER, cell_id TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT, role TEXT,
    action TEXT, details TEXT);
"""


def init_db():
    global CON
    CON = sqlite3.connect(DB_PATH, check_same_thread=False)
    CON.row_factory = sqlite3.Row
    CON.executescript(SCHEMA)
    if CON.execute("SELECT COUNT(*) FROM rules").fetchone()[0] == 0:
        seed()
    CON.commit()


def seed():
    CON.executemany("INSERT INTO rules VALUES(?,?,?,?)", [
        ("Бакалея", "A", "сухое помещение", 365),
        ("Молочное", "B", "холод +2..+6 °C", 14),
        ("Бытовая химия", "C", "отдельно от продуктов", 730)])
    CON.executemany("INSERT INTO cells VALUES(?,?,?,?,?)", [
        ("A-1-1", "A", 1, 1, 100), ("A-1-2", "A", 1, 2, 50), ("A-2-1", "A", 2, 1, 80),
        ("B-1-1", "B", 1, 1, 30), ("B-1-2", "B", 1, 2, 30), ("C-1-1", "C", 1, 1, 60)])
    CON.executemany("INSERT INTO products VALUES(?,?,?,?)", [
        ("4600001", "Гречка 800 г", "Бакалея", "Н-101"),
        ("4600002", "Макароны 450 г", "Бакалея", "Н-101"),
        ("4600010", "Молоко 1 л", "Молочное", "Н-102"),
        ("4600020", "Мыло хозяйственное", "Бытовая химия", "Н-103")])
    CON.executemany("INSERT INTO stock VALUES(?,?,?)", [
        ("A-1-1", "4600001", 40), ("B-1-1", "4600010", 12)])
    CON.executemany("INSERT INTO incoming VALUES(?,?)", [
        ("4600002", 20), ("4600020", 15)])


def log(role, action, details):
    CON.execute("INSERT INTO journal(time, role, action, details) VALUES(?,?,?,?)",
                (datetime.now().strftime("%d.%m.%Y %H:%M:%S"), role, action, details))


# ============================ Бизнес-логика ============================
def need_role(role, *allowed):
    if role not in allowed:
        raise ApiError("Операция недоступна для роли «%s». Нужна роль: %s."
                       % (role, " или ".join(allowed)), 403)


def get_qty(data, key="qty"):
    try:
        qty = int(data.get(key))
    except (TypeError, ValueError):
        raise ApiError("Количество должно быть целым числом")
    if qty <= 0:
        raise ApiError("Количество должно быть больше нуля")
    return qty


def get_text(data, key, title):
    value = str(data.get(key) or "").strip()
    if not value:
        raise ApiError("Поле «%s» не заполнено" % title)
    return value


def cell_used(cell_id):
    return CON.execute("SELECT COALESCE(SUM(qty),0) FROM stock WHERE cell_id=?", (cell_id,)).fetchone()[0]


def get_product(barcode):
    row = CON.execute("SELECT * FROM products WHERE barcode=?", (barcode,)).fetchone()
    if row is None:
        raise ApiError("Товар со штрихкодом %s не найден" % barcode, 404)
    return row


def get_rule(category):
    row = CON.execute("SELECT * FROM rules WHERE category=?", (category,)).fetchone()
    if row is None:
        raise ApiError("Для категории «%s» не задано правило хранения" % category)
    return row


def get_cell(cell_id):
    row = CON.execute("SELECT * FROM cells WHERE cell_id=?", (cell_id,)).fetchone()
    if row is None:
        raise ApiError("Ячейка %s не найдена" % cell_id, 404)
    return row


def recommend(barcode, qty):
    product = get_product(barcode)
    rule = get_rule(product["category"])
    best = None
    for cell in CON.execute("SELECT * FROM cells WHERE zone=?", (rule["zone"],)):
        free = cell["capacity"] - cell_used(cell["cell_id"])
        if free >= qty and (best is None or free < best[1]):
            best = (cell, free)
    return product, rule, best


def api_cells(role, data, query):
    result = []
    for cell in CON.execute("SELECT * FROM cells ORDER BY cell_id"):
        items = [dict(r) for r in CON.execute(
            "SELECT s.barcode, p.name, s.qty FROM stock s LEFT JOIN products p ON p.barcode=s.barcode "
            "WHERE s.cell_id=?", (cell["cell_id"],))]
        used = sum(i["qty"] for i in items)
        result.append({**dict(cell), "used": used, "items": items})
    return result


def api_incoming(role, data, query):
    return [dict(r) for r in CON.execute(
        "SELECT i.barcode, p.name, p.category, i.qty FROM incoming i "
        "JOIN products p ON p.barcode=i.barcode WHERE i.qty>0")]


def api_rules(role, data, query):
    return [dict(r) for r in CON.execute("SELECT * FROM rules")]


def api_search(role, data, query):
    text = (query.get("q") or [""])[0].strip().lower()
    found = []
    for p in CON.execute("SELECT * FROM products ORDER BY name"):
        if text in p["name"].lower() or text in p["barcode"]:
            places = [dict(r) for r in CON.execute(
                "SELECT cell_id, qty FROM stock WHERE barcode=?", (p["barcode"],))]
            found.append({**dict(p), "places": places})
    return found


def api_recommend(role, data, query):
    barcode = (query.get("barcode") or [""])[0].strip()
    qty = get_qty({"qty": (query.get("qty") or ["1"])[0]})
    product, rule, best = recommend(barcode, qty)
    waiting = CON.execute("SELECT qty FROM incoming WHERE barcode=?", (barcode,)).fetchone()
    return {"product": dict(product), "rule": dict(rule), "waiting": waiting[0] if waiting else 0,
            "cell": best[0]["cell_id"] if best else None, "free": best[1] if best else 0}


def api_receive(role, data, query):
    need_role(role, STOREKEEPER)
    barcode = get_text(data, "barcode", "Штрихкод")
    name = get_text(data, "name", "Наименование")
    category = get_text(data, "category", "Категория")
    invoice = str(data.get("invoice") or "").strip()
    qty = get_qty(data)
    get_rule(category)
    CON.execute("INSERT INTO products VALUES(?,?,?,?) ON CONFLICT(barcode) DO UPDATE SET "
                "name=excluded.name, category=excluded.category, invoice=excluded.invoice",
                (barcode, name, category, invoice))
    CON.execute("INSERT INTO incoming VALUES(?,?) ON CONFLICT(barcode) DO UPDATE SET qty=qty+excluded.qty",
                (barcode, qty))
    log(role, "Приёмка", "%s ×%d, накладная %s" % (name, qty, invoice or "—"))
    return {"ok": True}


def api_place(role, data, query):
    need_role(role, STOREKEEPER)
    barcode = get_text(data, "barcode", "Штрихкод")
    qty = get_qty(data)
    product = get_product(barcode)
    rule = get_rule(product["category"])
    waiting = CON.execute("SELECT qty FROM incoming WHERE barcode=?", (barcode,)).fetchone()
    if not waiting or waiting[0] < qty:
        raise ApiError("В приёмке нет такого количества (ожидает размещения: %d)" % (waiting[0] if waiting else 0))
    cell_id = str(data.get("cell_id") or "").strip()
    if cell_id:
        cell = get_cell(cell_id)
        if cell["zone"] != rule["zone"]:
            raise ApiError("Ячейка %s в зоне %s, а категории «%s» нужна зона %s"
                           % (cell_id, cell["zone"], product["category"], rule["zone"]))
    else:
        best = recommend(barcode, qty)[2]
        if best is None:
            raise ApiError("Нет подходящей свободной ячейки")
        cell = best[0]
    free = cell["capacity"] - cell_used(cell["cell_id"])
    if free < qty:
        raise ApiError("В ячейке %s свободно только %d" % (cell["cell_id"], free))
    CON.execute("UPDATE incoming SET qty=qty-? WHERE barcode=?", (qty, barcode))
    CON.execute("INSERT INTO stock VALUES(?,?,?) ON CONFLICT(cell_id, barcode) DO UPDATE SET qty=qty+excluded.qty",
                (cell["cell_id"], barcode, qty))
    log(role, "Размещение", "%s ×%d → %s" % (product["name"], qty, cell["cell_id"]))
    return {"cell_id": cell["cell_id"]}


def session_view(row):
    return {"id": row["id"], "cell_id": row["cell_id"], "status": row["status"], "started": row["started"],
            "expected": json.loads(row["expected"]), "actual": json.loads(row["actual"]),
            "report": json.loads(row["report"] or "[]")}


def api_sessions(role, data, query):
    rows = CON.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT 20").fetchall()
    result = []
    for row in rows:
        view = session_view(row)
        names = {}
        for barcode in set(view["expected"]) | set(view["actual"]):
            p = CON.execute("SELECT name FROM products WHERE barcode=?", (barcode,)).fetchone()
            names[barcode] = p[0] if p else barcode
        view["names"] = names
        result.append(view)
    return result


def get_session(sid):
    row = CON.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    if row is None:
        raise ApiError("Пересчёт №%s не найден" % sid, 404)
    return row


def api_inventory_start(role, data, query):
    need_role(role, STOREKEEPER)
    cell = get_cell(get_text(data, "cell_id", "Ячейка"))
    if CON.execute("SELECT 1 FROM sessions WHERE cell_id=? AND status='open'", (cell["cell_id"],)).fetchone():
        raise ApiError("Для ячейки %s уже идёт пересчёт" % cell["cell_id"])
    expected = {r["barcode"]: r["qty"] for r in CON.execute(
        "SELECT barcode, qty FROM stock WHERE cell_id=?", (cell["cell_id"],))}
    cur = CON.execute("INSERT INTO sessions(cell_id, status, expected, actual, started) VALUES(?,?,?,?,?)",
                      (cell["cell_id"], "open", json.dumps(expected), "{}",
                       datetime.now().strftime("%d.%m.%Y %H:%M")))
    log(role, "Инвентаризация", "начат пересчёт №%d, ячейка %s" % (cur.lastrowid, cell["cell_id"]))
    return {"id": cur.lastrowid}


def api_inventory_actual(role, data, query, sid):
    need_role(role, STOREKEEPER)
    session = get_session(sid)
    if session["status"] != "open":
        raise ApiError("Пересчёт №%s уже завершён" % sid)
    barcode = get_text(data, "barcode", "Штрихкод")
    try:
        qty = int(data.get("qty"))
    except (TypeError, ValueError):
        raise ApiError("Количество должно быть целым числом")
    if qty < 0:
        raise ApiError("Фактическое количество не может быть отрицательным")
    actual = json.loads(session["actual"])
    actual[barcode] = qty
    CON.execute("UPDATE sessions SET actual=? WHERE id=?", (json.dumps(actual), sid))
    return {"ok": True}


def api_inventory_finish(role, data, query, sid):
    need_role(role, STOREKEEPER)
    session = get_session(sid)
    if session["status"] != "open":
        raise ApiError("Пересчёт №%s уже завершён" % sid)
    expected, actual = json.loads(session["expected"]), json.loads(session["actual"])
    missing = [b for b in expected if b not in actual]
    if missing:
        raise ApiError("Не введено фактическое количество: %s" % ", ".join(missing))
    report = [{"barcode": b, "expected": expected.get(b, 0), "actual": q, "diff": q - expected.get(b, 0)}
              for b, q in actual.items() if q != expected.get(b, 0)]
    CON.execute("UPDATE sessions SET status='closed', report=? WHERE id=?", (json.dumps(report), sid))
    log(role, "Инвентаризация", "пересчёт №%d завершён, расхождений: %d" % (sid, len(report)))
    return {"report": report}


def api_inventory_apply(role, data, query, sid):
    need_role(role, ACCOUNTANT)
    session = get_session(sid)
    if session["status"] != "closed":
        raise ApiError("Корректировку можно оформить только по завершённому пересчёту")
    for row in json.loads(session["report"]):
        if row["actual"] == 0:
            CON.execute("DELETE FROM stock WHERE cell_id=? AND barcode=?", (session["cell_id"], row["barcode"]))
        else:
            CON.execute("INSERT INTO stock VALUES(?,?,?) ON CONFLICT(cell_id, barcode) DO UPDATE SET qty=?",
                        (session["cell_id"], row["barcode"], row["actual"], row["actual"]))
    CON.execute("UPDATE sessions SET status='applied' WHERE id=?", (sid,))
    log(role, "Инвентаризация", "по пересчёту №%d оформлена корректировка остатков" % sid)
    return {"ok": True}


def api_writeoff(role, data, query):
    need_role(role, ACCOUNTANT)
    cell = get_cell(get_text(data, "cell_id", "Ячейка"))
    barcode = get_text(data, "barcode", "Штрихкод")
    qty = get_qty(data)
    reason = get_text(data, "reason", "Причина")
    row = CON.execute("SELECT qty FROM stock WHERE cell_id=? AND barcode=?", (cell["cell_id"], barcode)).fetchone()
    if row is None or row[0] < qty:
        raise ApiError("В ячейке %s нет такого количества (есть: %d)" % (cell["cell_id"], row[0] if row else 0))
    if row[0] == qty:
        CON.execute("DELETE FROM stock WHERE cell_id=? AND barcode=?", (cell["cell_id"], barcode))
    else:
        CON.execute("UPDATE stock SET qty=qty-? WHERE cell_id=? AND barcode=?", (qty, cell["cell_id"], barcode))
    date = datetime.now().strftime("%d.%m.%Y")
    CON.execute("INSERT INTO writeoffs(date, barcode, qty, cell_id, reason) VALUES(?,?,?,?,?)",
                (date, barcode, qty, cell["cell_id"], reason))
    log(role, "Списание", "%s ×%d из %s, причина: %s" % (barcode, qty, cell["cell_id"], reason))
    return {"ok": True}


def api_writeoffs(role, data, query):
    return [dict(r) for r in CON.execute(
        "SELECT w.*, p.name FROM writeoffs w LEFT JOIN products p ON p.barcode=w.barcode ORDER BY w.id DESC LIMIT 50")]


def api_journal(role, data, query):
    return [dict(r) for r in CON.execute("SELECT * FROM journal ORDER BY id DESC LIMIT 100")]



# ---------- справочники: товары, ячейки, правила; отмена приёмки ----------
BOTH = (STOREKEEPER, ACCOUNTANT)
LIMIT = 10 ** 9


def get_int(data, key, title, minimum=1):
    try:
        value = int(data.get(key))
    except (TypeError, ValueError):
        raise ApiError("Поле «%s» должно быть целым числом" % title)
    if value < minimum or value > LIMIT:
        raise ApiError("Поле «%s»: допустимо от %d до %d" % (title, minimum, LIMIT))
    return value


def product_totals(barcode):
    stock = CON.execute("SELECT COALESCE(SUM(qty),0) FROM stock WHERE barcode=?", (barcode,)).fetchone()[0]
    waiting = CON.execute("SELECT COALESCE(SUM(qty),0) FROM incoming WHERE barcode=?", (barcode,)).fetchone()[0]
    return stock, waiting


def api_products(role, data, query):
    result = []
    for p in CON.execute("SELECT * FROM products ORDER BY name"):
        stock, waiting = product_totals(p["barcode"])
        result.append({**dict(p), "stock": stock, "incoming": waiting})
    return result


def api_product_add(role, data, query):
    need_role(role, *BOTH)
    barcode = get_text(data, "barcode", "Штрихкод")
    name = get_text(data, "name", "Наименование")
    category = get_text(data, "category", "Категория")
    get_rule(category)
    if CON.execute("SELECT 1 FROM products WHERE barcode=?", (barcode,)).fetchone():
        raise ApiError("Товар со штрихкодом %s уже есть в справочнике" % barcode)
    CON.execute("INSERT INTO products VALUES(?,?,?,?)",
                (barcode, name, category, str(data.get("invoice") or "").strip()))
    log(role, "Справочник", "добавлен товар %s (%s)" % (name, barcode))
    return {"ok": True}


def api_product_update(role, data, query):
    need_role(role, *BOTH)
    product = get_product(get_text(data, "barcode", "Штрихкод"))
    name = get_text(data, "name", "Наименование")
    category = get_text(data, "category", "Категория")
    get_rule(category)
    if category != product["category"] and any(product_totals(product["barcode"])):
        raise ApiError("Нельзя сменить категорию: товар есть на складе или в приёмке")
    CON.execute("UPDATE products SET name=?, category=?, invoice=? WHERE barcode=?",
                (name, category, str(data.get("invoice") or "").strip(), product["barcode"]))
    log(role, "Справочник", "изменён товар %s (%s)" % (name, product["barcode"]))
    return {"ok": True}


def api_product_delete(role, data, query):
    need_role(role, *BOTH)
    product = get_product(get_text(data, "barcode", "Штрихкод"))
    stock, waiting = product_totals(product["barcode"])
    if stock or waiting:
        raise ApiError("Нельзя удалить товар: на складе %d, в приёмке %d. Сначала спишите остатки или отмените приёмку"
                       % (stock, waiting))
    CON.execute("DELETE FROM products WHERE barcode=?", (product["barcode"],))
    log(role, "Справочник", "удалён товар %s (%s)" % (product["name"], product["barcode"]))
    return {"ok": True}


def api_incoming_cancel(role, data, query):
    need_role(role, STOREKEEPER)
    barcode = get_text(data, "barcode", "Штрихкод")
    product = get_product(barcode)
    row = CON.execute("SELECT qty FROM incoming WHERE barcode=?", (barcode,)).fetchone()
    waiting = row[0] if row else 0
    qty = get_qty(data) if data.get("qty") not in (None, "") else waiting
    if waiting == 0 or qty > waiting:
        raise ApiError("В приёмке нет такого количества (ожидает размещения: %d)" % waiting)
    CON.execute("UPDATE incoming SET qty=qty-? WHERE barcode=?", (qty, barcode))
    log(role, "Приёмка", "отменено %s ×%d" % (product["name"], qty))
    return {"ok": True}


def cell_fields(data):
    cell_id = get_text(data, "cell_id", "Ячейка")
    zone = get_text(data, "zone", "Зона")
    if not CON.execute("SELECT 1 FROM rules WHERE zone=?", (zone,)).fetchone():
        raise ApiError("Для зоны %s нет ни одного правила хранения. Сначала добавьте правило" % zone)
    return (cell_id, zone, get_int(data, "rack", "Стеллаж"), get_int(data, "shelf", "Полка"),
            get_int(data, "capacity", "Вместимость"))


def api_cell_add(role, data, query):
    need_role(role, *BOTH)
    cell_id, zone, rack, shelf, capacity = cell_fields(data)
    if CON.execute("SELECT 1 FROM cells WHERE cell_id=?", (cell_id,)).fetchone():
        raise ApiError("Ячейка %s уже существует" % cell_id)
    CON.execute("INSERT INTO cells VALUES(?,?,?,?,?)", (cell_id, zone, rack, shelf, capacity))
    log(role, "Справочник", "добавлена ячейка %s (зона %s, вместимость %d)" % (cell_id, zone, capacity))
    return {"ok": True}


def api_cell_update(role, data, query):
    need_role(role, *BOTH)
    cell_id, zone, rack, shelf, capacity = cell_fields(data)
    cell = get_cell(cell_id)
    used = cell_used(cell_id)
    if capacity < used:
        raise ApiError("В ячейке уже %d, вместимость не может быть меньше" % used)
    if zone != cell["zone"] and used:
        raise ApiError("Сменить зону можно только у пустой ячейки")
    CON.execute("UPDATE cells SET zone=?, rack=?, shelf=?, capacity=? WHERE cell_id=?",
                (zone, rack, shelf, capacity, cell_id))
    log(role, "Справочник", "изменена ячейка %s" % cell_id)
    return {"ok": True}


def api_cell_delete(role, data, query):
    need_role(role, *BOTH)
    cell = get_cell(get_text(data, "cell_id", "Ячейка"))
    if cell_used(cell["cell_id"]):
        raise ApiError("Нельзя удалить ячейку: в ней есть товар")
    if CON.execute("SELECT 1 FROM sessions WHERE cell_id=? AND status='open'", (cell["cell_id"],)).fetchone():
        raise ApiError("Нельзя удалить ячейку: по ней идёт пересчёт")
    CON.execute("DELETE FROM cells WHERE cell_id=?", (cell["cell_id"],))
    log(role, "Справочник", "удалена ячейка %s" % cell["cell_id"])
    return {"ok": True}


def rule_fields(data):
    if data.get("shelf_life_days") in (None, ""):
        data = {**data, "shelf_life_days": 0}
    return (get_text(data, "category", "Категория"), get_text(data, "zone", "Зона"),
            str(data.get("conditions") or "").strip(), get_int(data, "shelf_life_days", "Срок годности, дн.", 0))


def api_rule_add(role, data, query):
    need_role(role, *BOTH)
    category, zone, conditions, life = rule_fields(data)
    if CON.execute("SELECT 1 FROM rules WHERE category=?", (category,)).fetchone():
        raise ApiError("Правило для категории «%s» уже есть" % category)
    CON.execute("INSERT INTO rules VALUES(?,?,?,?)", (category, zone, conditions, life))
    log(role, "Справочник", "добавлено правило «%s» (зона %s)" % (category, zone))
    return {"ok": True}


def api_rule_update(role, data, query):
    need_role(role, *BOTH)
    category, zone, conditions, life = rule_fields(data)
    rule = get_rule(category)
    if zone != rule["zone"]:
        for p in CON.execute("SELECT barcode FROM products WHERE category=?", (category,)):
            if any(product_totals(p["barcode"])):
                raise ApiError("Нельзя сменить зону: товары категории «%s» есть на складе или в приёмке" % category)
    CON.execute("UPDATE rules SET zone=?, conditions=?, shelf_life_days=? WHERE category=?",
                (zone, conditions, life, category))
    log(role, "Справочник", "изменено правило «%s»" % category)
    return {"ok": True}


def api_rule_delete(role, data, query):
    need_role(role, *BOTH)
    rule = get_rule(get_text(data, "category", "Категория"))
    count = CON.execute("SELECT COUNT(*) FROM products WHERE category=?", (rule["category"],)).fetchone()[0]
    if count:
        raise ApiError("Нельзя удалить правило: в категории «%s» есть товары (%d)" % (rule["category"], count))
    CON.execute("DELETE FROM rules WHERE category=?", (rule["category"],))
    log(role, "Справочник", "удалено правило «%s»" % rule["category"])
    return {"ok": True}


GET_ROUTES = {"/api/cells": api_cells, "/api/incoming": api_incoming, "/api/rules": api_rules,
              "/api/search": api_search, "/api/recommend": api_recommend, "/api/sessions": api_sessions,
              "/api/writeoffs": api_writeoffs, "/api/journal": api_journal, "/api/products": api_products}
POST_ROUTES = {"/api/receive": api_receive, "/api/place": api_place,
               "/api/inventory/start": api_inventory_start, "/api/writeoff": api_writeoff,
               "/api/products/add": api_product_add, "/api/products/update": api_product_update,
               "/api/products/delete": api_product_delete, "/api/incoming/cancel": api_incoming_cancel,
               "/api/cells/add": api_cell_add, "/api/cells/update": api_cell_update,
               "/api/cells/delete": api_cell_delete, "/api/rules/add": api_rule_add,
               "/api/rules/update": api_rule_update, "/api/rules/delete": api_rule_delete}
POST_SESSION = {"actual": api_inventory_actual, "finish": api_inventory_finish, "apply": api_inventory_apply}


# ============================ HTTP-сервер ============================
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, payload, code=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def role(self):
        code = self.headers.get("X-Role", "storekeeper")
        return ROLE_CODES.get(code, code)

    def run(self, func, *args):
        try:
            with LOCK:
                result = func(*args)
                CON.commit()
            self.send_json(result)
        except ApiError as e:
            with LOCK:
                CON.rollback()
            self.send_json({"error": e.message}, e.code)
        except Exception as e:  # непредвиденная ошибка сервера
            with LOCK:
                CON.rollback()
            self.send_json({"error": "Внутренняя ошибка: %s" % e}, 500)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif url.path in GET_ROUTES:
            self.run(GET_ROUTES[url.path], self.role(), {}, parse_qs(url.query))
        else:
            self.send_json({"error": "Маршрут не найден"}, 404)

    def do_POST(self):
        url = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self.send_json({"error": "Некорректный JSON"}, 400)
        m = re.fullmatch(r"/api/inventory/(\d+)/(\w+)", url.path)
        if url.path in POST_ROUTES:
            self.run(POST_ROUTES[url.path], self.role(), data, {})
        elif m and m.group(2) in POST_SESSION:
            self.run(POST_SESSION[m.group(2)], self.role(), data, {}, int(m.group(1)))
        else:
            self.send_json({"error": "Маршрут не найден"}, 404)


# ============================ Интерфейс (браузер) ============================
PAGE = r"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><title>Склад · учёт товара</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--g:#2f5d3a;--bg:#f3f7f2;--line:#cfdccf;--warn:#b3261e}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 "Segoe UI",Arial,sans-serif;background:var(--bg);color:#1c2a1f}
header{background:var(--g);color:#fff;padding:10px 20px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header h1{font-size:18px;margin:0;flex:1}header select{padding:5px 8px;border-radius:6px;border:0;font-size:14px}
nav{display:flex;gap:4px;padding:10px 20px 0;flex-wrap:wrap}
nav button{background:#e1ebe0;border:1px solid var(--line);border-bottom:0;border-radius:8px 8px 0 0;padding:8px 14px;cursor:pointer;font-size:14px}
nav button.on{background:#fff;font-weight:600;color:var(--g)}
main{background:#fff;margin:0 20px 20px;padding:18px;border:1px solid var(--line);border-radius:0 8px 8px 8px;min-height:420px}
h2{margin:0 0 12px;font-size:17px;color:var(--g)}
table{border-collapse:collapse;width:100%;margin:8px 0 14px}th,td{border:1px solid var(--line);padding:6px 9px;text-align:left;vertical-align:top}
th{background:#e9f2e8}tr.click{cursor:pointer}tr.click:hover{background:#f0f6ef}
label{display:block;font-size:13px;color:#4a5b4d;margin:8px 0 3px}
input,select{padding:7px 9px;border:1px solid #b9c9ba;border-radius:6px;font-size:14px;width:100%;max-width:340px}
.row{display:flex;gap:14px;flex-wrap:wrap;align-items:flex-end}
button.act{background:var(--g);color:#fff;border:0;border-radius:6px;padding:8px 16px;cursor:pointer;font-size:14px;margin-top:10px}
button.act.sec{background:#fff;color:var(--g);border:1px solid var(--g)}
.bar{height:10px;background:#e1ebe0;border-radius:5px;min-width:90px;overflow:hidden}.bar i{display:block;height:100%;background:#6b9e75}
.card{border:1px solid var(--line);background:#f7faf6;border-radius:8px;padding:12px 14px;margin:10px 0;max-width:620px}
.muted{color:#6a7a6c;font-size:13px}.tag{display:inline-block;background:#e1ebe0;border-radius:10px;padding:1px 9px;font-size:12px}
#toast{position:fixed;right:20px;bottom:20px;max-width:380px;padding:11px 16px;border-radius:8px;color:#fff;display:none;z-index:9}
#toast.ok{background:var(--g)}#toast.err{background:var(--warn)}
</style></head><body>
<header><h1>Склад · учёт товара</h1>
<label style="margin:0;color:#fff">Роль&nbsp;<select id="role"><option value="storekeeper">кладовщик</option><option value="accountant">бухгалтер</option></select></label></header>
<nav id="nav"></nav><main id="view"></main><div id="toast"></div>
<script>
const TABS=[["cells","Ячейки"],["receive","Приёмка"],["place","Размещение"],["inv","Инвентаризация"],["off","Списание"],["ref","Справочники"],["journal","Журнал"]];
let tab="cells",rules=[],openSession=null;
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function toast(msg,ok){const t=$("toast");t.textContent=msg;t.className=ok?"ok":"err";t.style.display="block";clearTimeout(toast.h);toast.h=setTimeout(()=>t.style.display="none",4000)}
async function api(method,path,body){
  const r=await fetch(path,{method,headers:{"Content-Type":"application/json","X-Role":$("role").value},body:body?JSON.stringify(body):undefined});
  const d=await r.json(); if(!r.ok) throw new Error(d.error||"Ошибка"); return d}
async function call(method,path,body,okMsg){
  try{const d=await api(method,path,body);if(okMsg)toast(okMsg,true);return d}catch(e){toast(e.message,false);return null}}
function table(head,rows){return "<table><tr>"+head.map(h=>"<th>"+h+"</th>").join("")+"</tr>"+rows.join("")+"</table>"}
function nav(){$("nav").innerHTML=TABS.map(([k,n])=>`<button class="${k===tab?"on":""}" onclick="go('${k}')">${n}</button>`).join("")}
function go(k){tab=k;nav();render()}
$("role").onchange=()=>toast("Роль: "+$("role").selectedOptions[0].text,true);

async function render(){
  rules=await api("GET","/api/rules");
  const v=$("view");
  if(tab==="cells"){
    const cells=await api("GET","/api/cells");
    v.innerHTML=`<h2>Ячейки хранения</h2>
    <div class="row"><div><label>Поиск товара (название или штрихкод)</label><input id="q" oninput="search()"></div></div>
    <div id="found"></div>`+table(["Ячейка","Зона","Стеллаж / полка","Заполнение","Товары"],cells.map(c=>
      `<tr><td><b>${esc(c.cell_id)}</b></td><td>${esc(c.zone)}</td><td>${c.rack} / ${c.shelf}</td>
      <td><div class="bar"><i style="width:${Math.round(100*c.used/c.capacity)}%"></i></div><span class="muted">${c.used} из ${c.capacity}</span></td>
      <td>${c.items.map(i=>esc(i.name||i.barcode)+" — "+i.qty).join("<br>")||'<span class="muted">пусто</span>'}</td></tr>`))}
  else if(tab==="receive"){
    const inc=await api("GET","/api/incoming");
    v.innerHTML=`<h2>Приёмка товара</h2><div class="row">
    <div><label>Штрихкод</label><input id="r_bc"></div><div><label>Наименование</label><input id="r_name"></div>
    <div><label>Категория</label><select id="r_cat">${rules.map(r=>"<option>"+esc(r.category)+"</option>").join("")}</select></div>
    <div><label>Накладная</label><input id="r_inv"></div><div><label>Количество</label><input id="r_qty" type="number"></div></div>
    <button class="act" onclick="receive()">Принять товар</button>
    <h2 style="margin-top:20px">Ожидает размещения</h2>`+table(["Штрихкод","Наименование","Категория","Количество",""],
      inc.map((i,k)=>`<tr><td>${esc(i.barcode)}</td><td>${esc(i.name)}</td><td>${esc(i.category)}</td><td>${i.qty}</td>
      <td><button class="act sec" style="margin:0" onclick="cancelIncoming(${k})">Отменить приёмку</button></td></tr>`));
    window._inc=inc}
  else if(tab==="place"){
    const inc=await api("GET","/api/incoming"),cells=await api("GET","/api/cells");
    v.innerHTML=`<h2>Размещение товара</h2><p class="muted">Введите штрихкод (как после сканирования) или выберите строку из таблицы.</p>
    <div class="row"><div><label>Штрихкод</label><input id="p_bc"></div><div><label>Количество</label><input id="p_qty" type="number" value="1"></div></div>
    <button class="act" onclick="recommend()">Определить место</button><div id="rec"></div>
    <h2 style="margin-top:20px">Ожидает размещения</h2>`+table(["Штрихкод","Наименование","Количество"],
      inc.map((i,k)=>`<tr class="click" onclick="pick(${k})"><td>${esc(i.barcode)}</td><td>${esc(i.name)}</td><td>${i.qty}</td></tr>`));
    window._cells=cells;window._inc=inc}
  else if(tab==="inv"){
    const cells=await api("GET","/api/cells"),ss=await api("GET","/api/sessions");
    v.innerHTML=`<h2>Инвентаризация</h2><div class="row"><div><label>Ячейка</label>
    <select id="i_cell">${cells.map(c=>"<option>"+esc(c.cell_id)+"</option>").join("")}</select></div></div>
    <button class="act" onclick="startInv()">Начать пересчёт</button>`+ss.map(sessionCard).join("")}
  else if(tab==="off"){
    const cells=(await api("GET","/api/cells")).filter(c=>c.items.length),w=await api("GET","/api/writeoffs");
    window._offCells=cells;
    v.innerHTML=`<h2>Списание товара</h2><div class="row"><div><label>Ячейка</label>
    <select id="o_cell" onchange="offItems()">${cells.map(c=>"<option>"+esc(c.cell_id)+"</option>").join("")}</select></div>
    <div><label>Товар</label><select id="o_bc"></select></div><div><label>Количество</label><input id="o_qty" type="number" value="1"></div>
    <div><label>Причина</label><input id="o_reason" placeholder="брак, срок годности…"></div></div>
    <button class="act" onclick="writeoff()">Оформить акт списания</button>
    <h2 style="margin-top:20px">Акты списания</h2>`+table(["№","Дата","Товар","Кол-во","Ячейка","Причина"],
      w.map(a=>`<tr><td>${a.id}</td><td>${esc(a.date)}</td><td>${esc(a.name||a.barcode)}</td><td>${a.qty}</td><td>${esc(a.cell_id)}</td><td>${esc(a.reason)}</td></tr>`));
    offItems()}
  else if(tab==="ref"){
    const prods=await api("GET","/api/products"),cells=await api("GET","/api/cells");
    window._prods=prods;window._rules=rules;window._cellsRef=cells;
    v.innerHTML=`<h2>Товары</h2><div class="row">
    <div><label>Штрихкод</label><input id="f_bc"></div><div><label>Наименование</label><input id="f_name"></div>
    <div><label>Категория</label><select id="f_cat">${rules.map(r=>"<option>"+esc(r.category)+"</option>").join("")}</select></div>
    <div><label>Накладная</label><input id="f_inv"></div></div>
    <button class="act" onclick="prodAdd()">Добавить товар</button>
    <button class="act sec" onclick="prodSave()">Сохранить изменения</button>
    <button class="act sec" onclick="prodClear()">Очистить форму</button>`+
    table(["Штрихкод","Наименование","Категория","На складе","В приёмке",""],prods.map((p,k)=>
      `<tr><td>${esc(p.barcode)}</td><td>${esc(p.name)}</td><td>${esc(p.category)}</td><td>${p.stock}</td><td>${p.incoming}</td>
      <td><button class="act sec" style="margin:0" onclick="prodEdit(${k})">Изменить</button>
      <button class="act sec" style="margin:0" onclick="prodDel(${k})">Удалить</button></td></tr>`))+
    `<h2 style="margin-top:24px">Ячейки хранения</h2><div class="row">
    <div><label>Код ячейки</label><input id="c_id" placeholder="A-3-1"></div>
    <div><label>Зона</label><input id="c_zone" placeholder="A"></div>
    <div><label>Стеллаж</label><input id="c_rack" type="number" value="1"></div>
    <div><label>Полка</label><input id="c_shelf" type="number" value="1"></div>
    <div><label>Вместимость</label><input id="c_cap" type="number" value="50"></div></div>
    <button class="act" onclick="cellAdd()">Добавить ячейку</button>
    <button class="act sec" onclick="cellSave()">Сохранить изменения</button>`+
    table(["Ячейка","Зона","Стеллаж / полка","Вместимость","Занято",""],cells.map((c,k)=>
      `<tr><td>${esc(c.cell_id)}</td><td>${esc(c.zone)}</td><td>${c.rack} / ${c.shelf}</td><td>${c.capacity}</td><td>${c.used}</td>
      <td><button class="act sec" style="margin:0" onclick="cellEdit(${k})">Изменить</button>
      <button class="act sec" style="margin:0" onclick="cellDel(${k})">Удалить</button></td></tr>`))+
    `<h2 style="margin-top:24px">Правила хранения</h2><div class="row">
    <div><label>Категория</label><input id="u_cat"></div><div><label>Зона</label><input id="u_zone"></div>
    <div><label>Условия</label><input id="u_cond"></div><div><label>Срок годности, дн.</label><input id="u_life" type="number" value="0"></div></div>
    <button class="act" onclick="ruleAdd()">Добавить правило</button>
    <button class="act sec" onclick="ruleSave()">Сохранить изменения</button>`+
    table(["Категория","Зона","Условия","Срок годности, дн.",""],rules.map((r,k)=>
      `<tr><td>${esc(r.category)}</td><td>${esc(r.zone)}</td><td>${esc(r.conditions)}</td><td>${r.shelf_life_days}</td>
      <td><button class="act sec" style="margin:0" onclick="ruleEdit(${k})">Изменить</button>
      <button class="act sec" style="margin:0" onclick="ruleDel(${k})">Удалить</button></td></tr>`))}
  else if(tab==="journal"){
    const j=await api("GET","/api/journal");
    v.innerHTML=`<h2>Журнал операций</h2>`+table(["Время","Роль","Операция","Подробности"],
      j.map(x=>`<tr><td>${esc(x.time)}</td><td>${esc(x.role)}</td><td>${esc(x.action)}</td><td>${esc(x.details)}</td></tr>`))}
}
async function search(){
  const q=$("q").value,f=await api("GET","/api/search?q="+encodeURIComponent(q));
  $("found").innerHTML=q?table(["Товар","Штрихкод","Где лежит"],f.map(p=>`<tr><td>${esc(p.name)}</td><td>${esc(p.barcode)}</td>
    <td>${p.places.map(x=>esc(x.cell_id)+": "+x.qty).join(", ")||'<span class="muted">нет на складе</span>'}</td></tr>`)):""}
async function receive(){
  const d=await call("POST","/api/receive",{barcode:$("r_bc").value,name:$("r_name").value,category:$("r_cat").value,invoice:$("r_inv").value,qty:$("r_qty").value},"Товар принят");
  if(d)render()}
function pick(k){const i=window._inc[k];$("p_bc").value=i.barcode;$("p_qty").value=i.qty;recommend()}
async function recommend(){
  const bc=$("p_bc").value.trim(),q=$("p_qty").value;
  const d=await call("GET","/api/recommend?barcode="+encodeURIComponent(bc)+"&qty="+encodeURIComponent(q));
  if(!d){$("rec").innerHTML="";return}
  $("rec").innerHTML=`<div class="card"><b>${esc(d.product.name)}</b> <span class="tag">${esc(d.product.category)}</span>
    <div class="muted">Правило: зона ${esc(d.rule.zone)}, ${esc(d.rule.conditions)}. Ожидает размещения: ${d.waiting}</div>
    <p>${d.cell?"Рекомендуемая ячейка: <b>"+esc(d.cell)+"</b> (свободно "+d.free+")":"<b>Подходящей свободной ячейки нет</b>"}</p>
    <label>Ячейка для размещения</label><select id="p_cell"><option value="">${d.cell?"по рекомендации":"—"}</option>
    ${window._cells.map(c=>"<option>"+esc(c.cell_id)+"</option>").join("")}</select><br>
    <button class="act" onclick="place()">Подтвердить размещение</button></div>`}
async function place(){
  const d=await call("POST","/api/place",{barcode:$("p_bc").value.trim(),qty:$("p_qty").value,cell_id:$("p_cell").value},"Товар размещён");
  if(d){toast("Товар размещён в "+d.cell_id,true);render()}}
async function startInv(){const d=await call("POST","/api/inventory/start",{cell_id:$("i_cell").value},"Пересчёт начат");if(d)render()}
function sessionCard(s){
  const names=s.names,codes=Object.keys(s.expected);
  let body="";
  if(s.status==="open") body=table(["Товар","По учёту","Фактически",""],codes.map((b,k)=>
    `<tr><td>${esc(names[b])}</td><td>${s.expected[b]}</td><td><input id="a_${s.id}_${k}" data-bc="${esc(b)}" type="number" value="${s.actual[b]==null?"":s.actual[b]}" style="width:100px"></td>
    <td><button class="act sec" style="margin:0" onclick="saveActual(${s.id},${k})">Сохранить</button></td></tr>`))+
    `<button class="act" onclick="finishInv(${s.id})">Завершить пересчёт</button>`;
  else body=(s.report.length?table(["Товар","По учёту","Факт","Разница"],s.report.map(r=>
    `<tr><td>${esc(names[r.barcode]||r.barcode)}</td><td>${r.expected}</td><td>${r.actual}</td><td><b>${r.diff>0?"+":""}${r.diff}</b></td></tr>`)):"<p>Расхождений нет.</p>")+
    (s.status==="closed"?`<button class="act" onclick="applyInv(${s.id})">Оформить корректировку (бухгалтер)</button>`:"");
  const label={open:"идёт пересчёт",closed:"завершён",applied:"корректировка оформлена"}[s.status];
  return `<div class="card" style="max-width:none"><b>Пересчёт №${s.id} · ячейка ${esc(s.cell_id)}</b> <span class="tag">${label}</span>
    <span class="muted"> начат ${esc(s.started)}</span>${body}</div>`}
async function saveActual(id,k){const el=$("a_"+id+"_"+k);await call("POST","/api/inventory/"+id+"/actual",{barcode:el.dataset.bc,qty:el.value},"Сохранено")}
async function finishInv(id){const d=await call("POST","/api/inventory/"+id+"/finish",{},"Пересчёт завершён");if(d)render()}
async function applyInv(id){const d=await call("POST","/api/inventory/"+id+"/apply",{},"Остатки скорректированы");if(d)render()}
function offItems(){const c=(window._offCells||[]).find(x=>x.cell_id===$("o_cell").value);
  $("o_bc").innerHTML=c?c.items.map(i=>`<option value="${esc(i.barcode)}">${esc(i.name||i.barcode)} (${i.qty})</option>`).join(""):""}
async function writeoff(){
  const d=await call("POST","/api/writeoff",{cell_id:$("o_cell").value,barcode:$("o_bc").value,qty:$("o_qty").value,reason:$("o_reason").value},"Акт списания оформлен");
  if(d)render()}
async function cancelIncoming(k){const i=window._inc[k];
  if(!confirm("Отменить приёмку: "+i.name+" ×"+i.qty+"?"))return;
  const d=await call("POST","/api/incoming/cancel",{barcode:i.barcode},"Приёмка отменена");if(d)render()}
function prodClear(){["f_bc","f_name","f_inv"].forEach(x=>$(x).value="")}
function prodBody(){return{barcode:$("f_bc").value,name:$("f_name").value,category:$("f_cat").value,invoice:$("f_inv").value}}
async function prodAdd(){const d=await call("POST","/api/products/add",prodBody(),"Товар добавлен");if(d)render()}
async function prodSave(){const d=await call("POST","/api/products/update",prodBody(),"Изменения сохранены");if(d)render()}
function prodEdit(k){const p=window._prods[k];$("f_bc").value=p.barcode;$("f_name").value=p.name;$("f_cat").value=p.category;$("f_inv").value=p.invoice||""}
async function prodDel(k){const p=window._prods[k];if(!confirm("Удалить товар «"+p.name+"» из справочника?"))return;
  const d=await call("POST","/api/products/delete",{barcode:p.barcode},"Товар удалён");if(d)render()}
function cellBody(){return{cell_id:$("c_id").value,zone:$("c_zone").value,rack:$("c_rack").value,shelf:$("c_shelf").value,capacity:$("c_cap").value}}
async function cellAdd(){const d=await call("POST","/api/cells/add",cellBody(),"Ячейка добавлена");if(d)render()}
async function cellSave(){const d=await call("POST","/api/cells/update",cellBody(),"Изменения сохранены");if(d)render()}
function cellEdit(k){const c=window._cellsRef[k];$("c_id").value=c.cell_id;$("c_zone").value=c.zone;$("c_rack").value=c.rack;$("c_shelf").value=c.shelf;$("c_cap").value=c.capacity}
async function cellDel(k){const c=window._cellsRef[k];if(!confirm("Удалить ячейку "+c.cell_id+"?"))return;
  const d=await call("POST","/api/cells/delete",{cell_id:c.cell_id},"Ячейка удалена");if(d)render()}
function ruleBody(){return{category:$("u_cat").value,zone:$("u_zone").value,conditions:$("u_cond").value,shelf_life_days:$("u_life").value}}
async function ruleAdd(){const d=await call("POST","/api/rules/add",ruleBody(),"Правило добавлено");if(d)render()}
async function ruleSave(){const d=await call("POST","/api/rules/update",ruleBody(),"Изменения сохранены");if(d)render()}
function ruleEdit(k){const r=window._rules[k];$("u_cat").value=r.category;$("u_zone").value=r.zone;$("u_cond").value=r.conditions||"";$("u_life").value=r.shelf_life_days}
async function ruleDel(k){const r=window._rules[k];if(!confirm("Удалить правило «"+r.category+"»?"))return;
  const d=await call("POST","/api/rules/delete",{category:r.category},"Правило удалено");if(d)render()}
nav();render();
</script></body></html>"""


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d" % port
    print("Склад · учёт товара: %s  (остановить: Ctrl+C)" % url)
    if not os.environ.get("WAREHOUSE_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлено")


if __name__ == "__main__":
    main()
