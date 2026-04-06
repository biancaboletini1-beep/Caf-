import csv
import os
import sqlite3
from datetime import date, datetime
from io import StringIO

from flask import (
    Flask,
    Response,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import generate_password_hash

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DATABASE = os.path.join(BASE_DIR, "mercado.db")

app = Flask(__name__)
app.config["SECRET_KEY"] = "troque-esta-chave-em-producao"
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = False


# ---------- Infra ----------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def column_exists(table_name, column_name):
    db = get_db()
    columns = db.execute(f"PRAGMA table_info({table_name})").fetchall()
    return any(column["name"] == column_name for column in columns)


def ensure_column(table_name, column_name, definition_sql):
    if not column_exists(table_name, column_name):
        get_db().execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition_sql}")


# ---------- Helpers ----------
def br_money(value):
    return f"R$ {float(value or 0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def normalize_text(value):
    return " ".join((value or "").strip().lower().split())


def safe_float(value, default=0.0):
    try:
        text = str(value).strip().replace("R$", "").replace(" ", "")
        if text == "":
            return default
        if "," in text:
            text = text.replace(".", "").replace(",", ".")
        return float(text)
    except (TypeError, ValueError):
        return default


def safe_int(value, default=0):
    try:
        text = str(value).strip()
        if text == "":
            return default
        return int(float(text.replace(",", ".")))
    except (TypeError, ValueError):
        return default


def next_product_code():
    db = get_db()
    rows = db.execute("SELECT code FROM products").fetchall()
    max_num = 0
    for row in rows:
        code = row["code"] or ""
        digits = "".join(ch for ch in code if ch.isdigit())
        if digits:
            max_num = max(max_num, int(digits))
    return f"ITM{max_num + 1:06d}"


def get_or_generate_code(raw_code):
    code = (raw_code or "").strip().upper()
    if code:
        return code
    return next_product_code()


def parse_import_rows_from_text(csv_text):
    csv_text = (csv_text or "").strip()
    if not csv_text:
        return []
    sample = csv_text[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ";" if ";" in sample else ","
    reader = csv.DictReader(StringIO(csv_text), delimiter=delimiter)
    return list(reader)


def parse_import_rows_from_file(file_storage):
    if not file_storage or not file_storage.filename:
        return []
    raw = file_storage.read()
    if not raw:
        return []
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            text = raw.decode(encoding)
            return parse_import_rows_from_text(text)
        except UnicodeDecodeError:
            continue
    return []


def map_import_value(row, possible_keys):
    lowered = {str(k).strip().lower(): v for k, v in row.items()}
    for key in possible_keys:
        if key in lowered:
            return lowered[key]
    return ""


def import_products(rows):
    db = get_db()
    created = 0
    skipped = 0

    for row in rows:
        name = str(map_import_value(row, ["nome", "name", "produto", "item"])).strip()
        if not name:
            skipped += 1
            continue

        code = str(map_import_value(row, ["codigo", "código", "code", "sku"])).strip().upper()
        cost_price = safe_float(map_import_value(row, ["preco_custo", "preço_custo", "cost_price", "custo"]))
        sale_price = safe_float(map_import_value(row, ["preco_venda", "preço_venda", "sale_price", "venda", "preco", "preço"]))
        stock = safe_int(map_import_value(row, ["estoque", "stock", "quantidade", "qtd"]))
        min_stock = safe_int(map_import_value(row, ["estoque_minimo", "estoque_mínimo", "min_stock", "estoque minimo"]))

        if sale_price <= 0:
            skipped += 1
            continue

        final_code = get_or_generate_code(code)
        while db.execute("SELECT 1 FROM products WHERE code = ?", (final_code,)).fetchone():
            final_code = next_product_code()

        db.execute(
            """
            INSERT INTO products (code, name, cost_price, sale_price, stock, min_stock, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                final_code,
                name,
                cost_price,
                sale_price,
                stock,
                min_stock,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        created += 1

    db.commit()
    return created, skipped


def resolve_product_query(query):
    db = get_db()
    clean = (query or "").strip()
    if not clean:
        return None, "Item vazio."

    exact_code = db.execute("SELECT * FROM products WHERE UPPER(code) = ?", (clean.upper(),)).fetchone()
    if exact_code:
        return exact_code, None

    exact_name = db.execute(
        "SELECT * FROM products WHERE LOWER(name) = ?",
        (normalize_text(clean),),
    ).fetchone()
    if exact_name:
        return exact_name, None

    matches = db.execute(
        "SELECT * FROM products WHERE LOWER(name) LIKE ? ORDER BY name ASC LIMIT 8",
        (f"%{normalize_text(clean)}%",),
    ).fetchall()

    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        names = ", ".join(item["name"] for item in matches[:4])
        return None, f"Busca '{clean}' ficou ambígua. Exemplos: {names}."
    return None, f"Item '{clean}' não encontrado."


def record_stock_movement(product_id, movement_type, quantity, note=""):
    get_db().execute(
        """
        INSERT INTO stock_movements (product_id, movement_type, quantity, note, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (product_id, movement_type, quantity, note, datetime.now().isoformat(timespec="seconds")),
    )


def get_open_cash_sessions():
    return get_db().execute(
        """
        SELECT cs.*, u.username
        FROM cash_sessions cs
        JOIN users u ON u.id = cs.opened_by
        WHERE cs.closed_at IS NULL
        ORDER BY cs.shift_name ASC, cs.register_name ASC, cs.id DESC
        """
    ).fetchall()


def get_open_cash_session(session_id=None, register_name=None):
    db = get_db()
    if session_id:
        return db.execute(
            """
            SELECT cs.*, u.username
            FROM cash_sessions cs
            JOIN users u ON u.id = cs.opened_by
            WHERE cs.id = ? AND cs.closed_at IS NULL
            """,
            (session_id,),
        ).fetchone()
    if register_name:
        return db.execute(
            """
            SELECT cs.*, u.username
            FROM cash_sessions cs
            JOIN users u ON u.id = cs.opened_by
            WHERE cs.register_name = ? AND cs.closed_at IS NULL
            ORDER BY cs.id DESC
            LIMIT 1
            """,
            (register_name,),
        ).fetchone()
    return None


def get_shift_name(raw_value):
    value = (raw_value or "").strip()
    return value if value else "Geral"


def sale_total_for_session(session_id):
    row = get_db().execute(
        "SELECT COALESCE(SUM(total), 0) AS total FROM sales WHERE cash_session_id = ?",
        (session_id,),
    ).fetchone()
    return row["total"] if row else 0


def login_required(view_func):
    return view_func


def current_user():
    return get_db().execute(
        "SELECT * FROM users WHERE username = ? ORDER BY id ASC LIMIT 1",
        ("admin",),
    ).fetchone()


# ---------- DB ----------
def seed_admin():
    db = get_db()
    user = db.execute("SELECT id FROM users WHERE username = ?", ("admin",)).fetchone()
    if user is None:
        db.execute(
            "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
            (
                "admin",
                generate_password_hash("admin123"),
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        db.commit()



def init_db():
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            cost_price REAL NOT NULL DEFAULT 0,
            sale_price REAL NOT NULL,
            stock INTEGER NOT NULL DEFAULT 0,
            min_stock INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS stock_movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            movement_type TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            note TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(product_id) REFERENCES products(id)
        );

        CREATE TABLE IF NOT EXISTS cash_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            opened_by INTEGER NOT NULL,
            register_name TEXT NOT NULL DEFAULT 'Caixa 1',
            shift_name TEXT NOT NULL DEFAULT 'Geral',
            opening_amount REAL NOT NULL,
            opened_at TEXT NOT NULL,
            closed_at TEXT,
            closing_amount REAL,
            notes TEXT,
            FOREIGN KEY(opened_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cash_session_id INTEGER,
            source_type TEXT NOT NULL DEFAULT 'venda_direta',
            source_ref_id INTEGER,
            payment_method TEXT NOT NULL,
            total REAL NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(cash_session_id) REFERENCES cash_sessions(id)
        );

        CREATE TABLE IF NOT EXISTS sale_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            subtotal REAL NOT NULL,
            FOREIGN KEY(sale_id) REFERENCES sales(id),
            FOREIGN KEY(product_id) REFERENCES products(id)
        );

        CREATE TABLE IF NOT EXISTS addons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            extra_price REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS order_tabs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cash_session_id INTEGER NOT NULL,
            label TEXT NOT NULL,
            customer_name TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            opened_at TEXT NOT NULL,
            closed_at TEXT,
            payment_method TEXT,
            total REAL NOT NULL DEFAULT 0,
            notes TEXT,
            FOREIGN KEY(cash_session_id) REFERENCES cash_sessions(id)
        );

        CREATE TABLE IF NOT EXISTS order_tab_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tab_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            addon_id INTEGER,
            quantity INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            addon_price REAL NOT NULL DEFAULT 0,
            subtotal REAL NOT NULL,
            notes TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(tab_id) REFERENCES order_tabs(id),
            FOREIGN KEY(product_id) REFERENCES products(id),
            FOREIGN KEY(addon_id) REFERENCES addons(id)
        );
        """
    )

    ensure_column("cash_sessions", "register_name", "TEXT NOT NULL DEFAULT 'Caixa 1'")
    ensure_column("cash_sessions", "shift_name", "TEXT NOT NULL DEFAULT 'Geral'")
    ensure_column("sales", "source_type", "TEXT NOT NULL DEFAULT 'venda_direta'")
    ensure_column("sales", "source_ref_id", "INTEGER")

    db.execute("UPDATE cash_sessions SET shift_name = 'Geral' WHERE shift_name IS NULL OR TRIM(shift_name) = ''")
    db.execute("UPDATE sales SET source_type = 'venda_direta' WHERE source_type IS NULL OR TRIM(source_type) = ''")
    db.commit()
    seed_admin()


# ---------- Context ----------
@app.context_processor
def inject_globals():
    open_sessions = get_open_cash_sessions()
    open_tabs_count = get_db().execute(
        "SELECT COUNT(*) AS total FROM order_tabs WHERE status = 'open'"
    ).fetchone()["total"]
    return {
        "current_user": current_user(),
        "open_cash_sessions": open_sessions,
        "open_cash_count": len(open_sessions),
        "open_tabs_count": open_tabs_count,
        "br_money": br_money,
    }


# ---------- Routes ----------
@app.route("/")
@login_required
def dashboard():
    db = get_db()
    today_str = date.today().isoformat()
    today_sales_row = db.execute(
        "SELECT COALESCE(SUM(total), 0) AS total, COUNT(*) AS qty FROM sales WHERE date(created_at) = ?",
        (today_str,),
    ).fetchone()
    total_products = db.execute("SELECT COUNT(*) AS total FROM products").fetchone()["total"]
    low_stock = db.execute(
        "SELECT COUNT(*) AS total FROM products WHERE stock <= min_stock"
    ).fetchone()["total"]
    open_tabs = db.execute("SELECT COUNT(*) AS total FROM order_tabs WHERE status = 'open'").fetchone()["total"]

    top_products = db.execute(
        """
        SELECT p.name, COALESCE(SUM(si.quantity), 0) AS qty
        FROM products p
        LEFT JOIN sale_items si ON si.product_id = p.id
        LEFT JOIN sales s ON s.id = si.sale_id
        WHERE s.id IS NULL OR date(s.created_at) = ?
        GROUP BY p.id
        ORDER BY qty DESC, p.name ASC
        LIMIT 5
        """,
        (today_str,),
    ).fetchall()

    last_sales = db.execute(
        """
        SELECT s.id, s.total, s.payment_method, s.created_at,
               s.source_type,
               COALESCE(cs.register_name, 'Sem caixa') AS register_name,
               COALESCE(cs.shift_name, 'Geral') AS shift_name
        FROM sales s
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        ORDER BY s.id DESC
        LIMIT 6
        """
    ).fetchall()

    recent_days = db.execute(
        """
        SELECT date(created_at) AS day, COALESCE(SUM(total), 0) AS total
        FROM sales
        WHERE date(created_at) >= date('now', '-6 day')
        GROUP BY date(created_at)
        ORDER BY day ASC
        """
    ).fetchall()

    shift_summary = db.execute(
        """
        SELECT cs.shift_name,
               COUNT(DISTINCT cs.id) AS open_registers,
               COUNT(s.id) AS qty_sales,
               COALESCE(SUM(s.total), 0) AS total
        FROM cash_sessions cs
        LEFT JOIN sales s ON s.cash_session_id = cs.id AND date(s.created_at) = ?
        WHERE cs.closed_at IS NULL
        GROUP BY cs.shift_name
        ORDER BY cs.shift_name ASC
        """,
        (today_str,),
    ).fetchall()

    open_tabs_list = db.execute(
        """
        SELECT ot.*, cs.register_name
        FROM order_tabs ot
        JOIN cash_sessions cs ON cs.id = ot.cash_session_id
        WHERE ot.status = 'open'
        ORDER BY ot.id DESC
        LIMIT 6
        """
    ).fetchall()

    daily_chart = []
    max_total = max([row["total"] for row in recent_days], default=0)
    for row in recent_days:
        pct = 0 if max_total == 0 else int((row["total"] / max_total) * 100)
        daily_chart.append({"day": row["day"], "total": row["total"], "pct": pct})

    return render_template(
        "dashboard.html",
        today_sales=today_sales_row["total"],
        today_tickets=today_sales_row["qty"],
        total_products=total_products,
        low_stock=low_stock,
        shift_summary=shift_summary,
        last_sales=last_sales,
        top_products=top_products,
        daily_chart=daily_chart,
        open_tabs=open_tabs,
        open_tabs_list=open_tabs_list,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    flash("Tela de login removida. Acesso direto liberado.", "info")
    return redirect(url_for("dashboard"))


@app.route("/logout")
def logout():
    flash("Modo sem login ativo.", "info")
    return redirect(url_for("dashboard"))


@app.route("/products", methods=["GET", "POST"])
@login_required
def products():
    db = get_db()
    if request.method == "POST":
        action = request.form.get("action", "create")
        if action == "create":
            code = get_or_generate_code(request.form.get("code", ""))
            name = request.form.get("name", "").strip()
            cost_price = safe_float(request.form.get("cost_price", 0))
            sale_price = safe_float(request.form.get("sale_price", 0))
            stock = safe_int(request.form.get("stock", 0))
            min_stock = safe_int(request.form.get("min_stock", 0))

            if not name or sale_price <= 0:
                flash("Preencha nome e preço de venda válido.", "danger")
            else:
                try:
                    db.execute(
                        """
                        INSERT INTO products (code, name, cost_price, sale_price, stock, min_stock, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            code,
                            name,
                            cost_price,
                            sale_price,
                            stock,
                            min_stock,
                            datetime.now().isoformat(timespec="seconds"),
                        ),
                    )
                    db.commit()
                    flash(f"Produto cadastrado com código {code}.", "success")
                    return redirect(url_for("products"))
                except sqlite3.IntegrityError:
                    flash("Já existe produto com esse código.", "danger")

        elif action == "import":
            csv_text = request.form.get("csv_text", "")
            upload = request.files.get("csv_file")
            rows = parse_import_rows_from_file(upload) or parse_import_rows_from_text(csv_text)
            if not rows:
                flash("Envie um CSV ou cole linhas no formato da planilha modelo.", "danger")
            else:
                created, skipped = import_products(rows)
                flash(f"Importação concluída: {created} item(ns) criado(s), {skipped} ignorado(s).", "success")
                return redirect(url_for("products"))

        elif action == "create_addon":
            name = request.form.get("addon_name", "").strip()
            extra_price = safe_float(request.form.get("extra_price", 0))
            if not name:
                flash("Informe o nome do adicional.", "danger")
            else:
                try:
                    db.execute(
                        "INSERT INTO addons (name, extra_price, created_at) VALUES (?, ?, ?)",
                        (name, extra_price, datetime.now().isoformat(timespec="seconds")),
                    )
                    db.commit()
                    flash("Adicional cadastrado.", "success")
                    return redirect(url_for("products"))
                except sqlite3.IntegrityError:
                    flash("Já existe um adicional com esse nome.", "danger")

    items = db.execute("SELECT * FROM products ORDER BY name ASC").fetchall()
    addons = db.execute("SELECT * FROM addons ORDER BY name ASC").fetchall()
    import_example = "codigo;nome;preco_custo;preco_venda;estoque;estoque_minimo\n;Espresso;2,50;5,00;100;15\n;Cappuccino;3,90;7,00;80;10"
    return render_template("products.html", items=items, addons=addons, import_example=import_example)


@app.route("/stock", methods=["GET", "POST"])
@login_required
def stock():
    db = get_db()
    if request.method == "POST":
        product_id = safe_int(request.form.get("product_id", 0), 0)
        movement_type = request.form.get("movement_type", "entrada")
        quantity = safe_int(request.form.get("quantity", 0), 0)
        note = request.form.get("note", "").strip()

        product = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if product is None or quantity <= 0:
            flash("Selecione um produto e informe uma quantidade válida.", "danger")
        else:
            new_stock = product["stock"] + quantity if movement_type == "entrada" else product["stock"] - quantity
            if new_stock < 0:
                flash("Estoque insuficiente para a saída informada.", "danger")
            else:
                db.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stock, product_id))
                record_stock_movement(product_id, movement_type, quantity, note)
                db.commit()
                flash("Movimento de estoque registrado.", "success")
                return redirect(url_for("stock"))

    products_data = db.execute("SELECT id, code, name, stock FROM products ORDER BY name ASC").fetchall()
    movements = db.execute(
        """
        SELECT sm.*, p.name AS product_name, p.code AS product_code
        FROM stock_movements sm
        JOIN products p ON p.id = sm.product_id
        ORDER BY sm.id DESC
        LIMIT 25
        """
    ).fetchall()
    return render_template("stock.html", products=products_data, movements=movements)


@app.route("/cash", methods=["GET", "POST"])
@login_required
def cash():
    db = get_db()
    open_sessions = get_open_cash_sessions()

    if request.method == "POST":
        action = request.form.get("action")
        if action == "open":
            register_name = request.form.get("register_name", "").strip() or f"Caixa {len(open_sessions) + 1}"
            shift_name = get_shift_name(request.form.get("shift_name", ""))
            amount = safe_float(request.form.get("opening_amount", 0))
            existing_open = get_open_cash_session(register_name=register_name)
            if existing_open:
                flash(f"Já existe um {register_name} aberto.", "danger")
            else:
                db.execute(
                    """
                    INSERT INTO cash_sessions (opened_by, register_name, shift_name, opening_amount, opened_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (current_user()["id"], register_name, shift_name, amount, datetime.now().isoformat(timespec="seconds")),
                )
                db.commit()
                flash(f"{register_name} aberto com sucesso no turno {shift_name}.", "success")
                return redirect(url_for("cash"))

        elif action == "close":
            session_id = safe_int(request.form.get("session_id", 0), 0)
            active = get_open_cash_session(session_id=session_id)
            if not active:
                flash("Esse caixa já foi fechado ou não existe.", "danger")
            else:
                closing_amount = safe_float(request.form.get("closing_amount", 0))
                notes = request.form.get("notes", "").strip()
                db.execute(
                    "UPDATE cash_sessions SET closed_at = ?, closing_amount = ?, notes = ? WHERE id = ?",
                    (
                        datetime.now().isoformat(timespec="seconds"),
                        closing_amount,
                        notes,
                        active["id"],
                    ),
                )
                db.commit()
                flash(f"{active['register_name']} fechado com sucesso.", "success")
                return redirect(url_for("cash"))

        elif action == "close_shift":
            shift_name = get_shift_name(request.form.get("shift_name", ""))
            note = request.form.get("notes", "").strip()
            shift_sessions = db.execute(
                "SELECT * FROM cash_sessions WHERE closed_at IS NULL AND shift_name = ? ORDER BY id ASC",
                (shift_name,),
            ).fetchall()
            if not shift_sessions:
                flash(f"Não há caixas abertos no turno {shift_name}.", "danger")
            else:
                now_str = datetime.now().isoformat(timespec="seconds")
                for cash_session in shift_sessions:
                    expected = cash_session["opening_amount"] + sale_total_for_session(cash_session["id"])
                    db.execute(
                        "UPDATE cash_sessions SET closed_at = ?, closing_amount = ?, notes = ? WHERE id = ?",
                        (
                            now_str,
                            expected,
                            (note or "Fechamento automático por turno."),
                            cash_session["id"],
                        ),
                    )
                db.commit()
                flash(f"Turno {shift_name} fechado com {len(shift_sessions)} caixa(s).", "success")
                return redirect(url_for("cash"))

    sessions = db.execute(
        """
        SELECT cs.*, u.username,
               COALESCE((SELECT SUM(s.total) FROM sales s WHERE s.cash_session_id = cs.id), 0) AS sales_total,
               COALESCE((SELECT COUNT(*) FROM sales s WHERE s.cash_session_id = cs.id), 0) AS sales_count
        FROM cash_sessions cs
        JOIN users u ON u.id = cs.opened_by
        ORDER BY cs.id DESC
        LIMIT 40
        """
    ).fetchall()

    shift_summary = db.execute(
        """
        SELECT shift_name,
               COUNT(*) AS open_registers,
               COALESCE(SUM(opening_amount), 0) AS opening_total,
               COALESCE(SUM((SELECT COALESCE(SUM(s.total), 0) FROM sales s WHERE s.cash_session_id = cash_sessions.id)), 0) AS sales_total
        FROM cash_sessions
        WHERE closed_at IS NULL
        GROUP BY shift_name
        ORDER BY shift_name ASC
        """
    ).fetchall()

    return render_template("cash.html", open_sessions=open_sessions, sessions=sessions, shift_summary=shift_summary)


@app.route("/sales", methods=["GET", "POST"])
@login_required
def sales():
    db = get_db()
    open_sessions = get_open_cash_sessions()
    if request.method == "POST":
        cash_session_id = safe_int(request.form.get("cash_session_id", 0), 0)
        payment_method = request.form.get("payment_method", "dinheiro")
        item_queries = request.form.getlist("item_query")
        quantities = request.form.getlist("quantity")
        active = get_open_cash_session(session_id=cash_session_id)

        if not active:
            flash("Selecione um caixa aberto para registrar a venda.", "danger")
            return redirect(url_for("sales"))

        items_to_save = []
        total = 0.0

        for query_raw, qty_raw in zip(item_queries, quantities):
            query = (query_raw or "").strip()
            qty = safe_int(qty_raw, 0)
            if not query and qty <= 0:
                continue
            if qty <= 0:
                flash(f"Quantidade inválida para o item '{query or 'sem nome'}'.", "danger")
                return redirect(url_for("sales"))

            product, error = resolve_product_query(query)
            if error:
                flash(error, "danger")
                return redirect(url_for("sales"))
            if product["stock"] < qty:
                flash(f"Estoque insuficiente para {product['name']}.", "danger")
                return redirect(url_for("sales"))

            subtotal = product["sale_price"] * qty
            total += subtotal
            items_to_save.append(
                {
                    "product": product,
                    "quantity": qty,
                    "unit_price": product["sale_price"],
                    "subtotal": subtotal,
                }
            )

        if not items_to_save:
            flash("Adicione pelo menos um item à venda.", "danger")
            return redirect(url_for("sales"))

        cursor = db.execute(
            """
            INSERT INTO sales (cash_session_id, source_type, source_ref_id, payment_method, total, created_at)
            VALUES (?, 'venda_direta', NULL, ?, ?, ?)
            """,
            (active["id"], payment_method, total, datetime.now().isoformat(timespec="seconds")),
        )
        sale_id = cursor.lastrowid

        for item in items_to_save:
            db.execute(
                """
                INSERT INTO sale_items (sale_id, product_id, quantity, unit_price, subtotal)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sale_id, item["product"]["id"], item["quantity"], item["unit_price"], item["subtotal"]),
            )
            db.execute("UPDATE products SET stock = stock - ? WHERE id = ?", (item["quantity"], item["product"]["id"]))
            record_stock_movement(item["product"]["id"], "saida", item["quantity"], f"Venda direta #{sale_id}")

        db.commit()
        flash(f"Venda #{sale_id} registrada no {active['register_name']} com total de {br_money(total)}.", "success")
        return redirect(url_for("sales"))

    products_data = db.execute("SELECT id, code, name, sale_price, stock FROM products ORDER BY name ASC").fetchall()
    last_sales = db.execute(
        """
        SELECT s.id, s.total, s.payment_method, s.created_at,
               COALESCE(cs.register_name, 'Sem caixa') AS register_name,
               COALESCE(cs.shift_name, 'Geral') AS shift_name
        FROM sales s
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        ORDER BY s.id DESC
        LIMIT 12
        """
    ).fetchall()
    return render_template("sales.html", products=products_data, last_sales=last_sales, open_sessions=open_sessions)


@app.route("/tabs", methods=["GET", "POST"])
@login_required
def tabs():
    db = get_db()
    open_sessions = get_open_cash_sessions()

    if request.method == "POST":
        cash_session_id = safe_int(request.form.get("cash_session_id", 0), 0)
        label = request.form.get("label", "").strip()
        customer_name = request.form.get("customer_name", "").strip()
        notes = request.form.get("notes", "").strip()
        active = get_open_cash_session(session_id=cash_session_id)

        if not active:
            flash("Selecione um caixa aberto para abrir a comanda.", "danger")
        elif not label:
            flash("Informe o nome da mesa ou comanda.", "danger")
        else:
            exists = db.execute(
                "SELECT id FROM order_tabs WHERE status = 'open' AND LOWER(label) = ?",
                (normalize_text(label),),
            ).fetchone()
            if exists:
                flash("Já existe uma comanda aberta com esse nome.", "danger")
            else:
                cursor = db.execute(
                    """
                    INSERT INTO order_tabs (cash_session_id, label, customer_name, status, opened_at, total, notes)
                    VALUES (?, ?, ?, 'open', ?, 0, ?)
                    """,
                    (active["id"], label, customer_name, datetime.now().isoformat(timespec="seconds"), notes),
                )
                db.commit()
                flash(f"Comanda {label} aberta com sucesso.", "success")
                return redirect(url_for("tab_detail", tab_id=cursor.lastrowid))

    open_tabs = db.execute(
        """
        SELECT ot.*, cs.register_name, cs.shift_name
        FROM order_tabs ot
        JOIN cash_sessions cs ON cs.id = ot.cash_session_id
        WHERE ot.status = 'open'
        ORDER BY ot.id DESC
        """
    ).fetchall()
    closed_tabs = db.execute(
        """
        SELECT ot.*, cs.register_name, cs.shift_name
        FROM order_tabs ot
        JOIN cash_sessions cs ON cs.id = ot.cash_session_id
        WHERE ot.status = 'closed'
        ORDER BY ot.id DESC
        LIMIT 15
        """
    ).fetchall()
    return render_template("tabs.html", open_sessions=open_sessions, open_tabs=open_tabs, closed_tabs=closed_tabs)


@app.route("/tabs/<int:tab_id>", methods=["GET", "POST"])
@login_required
def tab_detail(tab_id):
    db = get_db()
    tab = db.execute(
        """
        SELECT ot.*, cs.register_name, cs.shift_name
        FROM order_tabs ot
        JOIN cash_sessions cs ON cs.id = ot.cash_session_id
        WHERE ot.id = ?
        """,
        (tab_id,),
    ).fetchone()

    if not tab:
        flash("Comanda não encontrada.", "danger")
        return redirect(url_for("tabs"))

    if request.method == "POST":
        action = request.form.get("action", "add_item")

        if action == "add_item":
            if tab["status"] != "open":
                flash("A comanda já está fechada.", "danger")
                return redirect(url_for("tab_detail", tab_id=tab_id))

            query = request.form.get("product_query", "").strip()
            quantity = safe_int(request.form.get("quantity", 0), 0)
            addon_id = safe_int(request.form.get("addon_id", 0), 0)
            notes = request.form.get("notes", "").strip()

            if quantity <= 0:
                flash("Informe uma quantidade válida.", "danger")
                return redirect(url_for("tab_detail", tab_id=tab_id))

            product, error = resolve_product_query(query)
            if error:
                flash(error, "danger")
                return redirect(url_for("tab_detail", tab_id=tab_id))
            if product["stock"] < quantity:
                flash(f"Estoque insuficiente para {product['name']}.", "danger")
                return redirect(url_for("tab_detail", tab_id=tab_id))

            addon = None
            addon_price = 0.0
            if addon_id:
                addon = db.execute("SELECT * FROM addons WHERE id = ?", (addon_id,)).fetchone()
                if addon:
                    addon_price = addon["extra_price"]

            subtotal = (product["sale_price"] + addon_price) * quantity
            db.execute(
                """
                INSERT INTO order_tab_items (tab_id, product_id, addon_id, quantity, unit_price, addon_price, subtotal, notes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tab_id,
                    product["id"],
                    addon["id"] if addon else None,
                    quantity,
                    product["sale_price"],
                    addon_price,
                    subtotal,
                    notes,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            db.execute("UPDATE order_tabs SET total = total + ? WHERE id = ?", (subtotal, tab_id))
            db.execute("UPDATE products SET stock = stock - ? WHERE id = ?", (quantity, product["id"]))
            extra_note = f"Comanda {tab['label']}"
            if addon:
                extra_note += f" + adicional {addon['name']}"
            record_stock_movement(product["id"], "saida", quantity, extra_note)
            db.commit()
            flash("Item adicionado à comanda.", "success")
            return redirect(url_for("tab_detail", tab_id=tab_id))

        if action == "finalize":
            if tab["status"] != "open":
                flash("A comanda já está fechada.", "danger")
                return redirect(url_for("tab_detail", tab_id=tab_id))

            items = db.execute("SELECT * FROM order_tab_items WHERE tab_id = ? ORDER BY id ASC", (tab_id,)).fetchall()
            if not items:
                flash("Adicione itens antes de fechar a comanda.", "danger")
                return redirect(url_for("tab_detail", tab_id=tab_id))

            payment_method = request.form.get("payment_method", "dinheiro")
            cursor = db.execute(
                """
                INSERT INTO sales (cash_session_id, source_type, source_ref_id, payment_method, total, created_at)
                VALUES (?, 'comanda', ?, ?, ?, ?)
                """,
                (tab["cash_session_id"], tab_id, payment_method, tab["total"], datetime.now().isoformat(timespec="seconds")),
            )
            sale_id = cursor.lastrowid

            for item in items:
                unit_price = item["unit_price"] + item["addon_price"]
                db.execute(
                    """
                    INSERT INTO sale_items (sale_id, product_id, quantity, unit_price, subtotal)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (sale_id, item["product_id"], item["quantity"], unit_price, item["subtotal"]),
                )

            db.execute(
                """
                UPDATE order_tabs
                SET status = 'closed', closed_at = ?, payment_method = ?
                WHERE id = ?
                """,
                (datetime.now().isoformat(timespec="seconds"), payment_method, tab_id),
            )
            db.commit()
            flash(f"Comanda {tab['label']} fechada como venda #{sale_id}.", "success")
            return redirect(url_for("tabs"))

    items = db.execute(
        """
        SELECT oti.*, p.code AS product_code, p.name AS product_name, a.name AS addon_name
        FROM order_tab_items oti
        JOIN products p ON p.id = oti.product_id
        LEFT JOIN addons a ON a.id = oti.addon_id
        WHERE oti.tab_id = ?
        ORDER BY oti.id DESC
        """,
        (tab_id,),
    ).fetchall()
    products_data = db.execute("SELECT id, code, name, sale_price, stock FROM products ORDER BY name ASC").fetchall()
    addons = db.execute("SELECT * FROM addons ORDER BY name ASC").fetchall()
    return render_template("tab_detail.html", tab=tab, items=items, products=products_data, addons=addons)


@app.route("/reports")
@login_required
def reports():
    db = get_db()
    start_date = request.args.get("start_date") or date.today().isoformat()
    end_date = request.args.get("end_date") or date.today().isoformat()
    shift_name = get_shift_name(request.args.get("shift_name", "Geral")) if request.args.get("shift_name") else ""

    where_clause = "WHERE date(s.created_at) BETWEEN ? AND ?"
    params = [start_date, end_date]
    if shift_name:
        where_clause += " AND COALESCE(cs.shift_name, 'Geral') = ?"
        params.append(shift_name)

    summary = db.execute(
        f"""
        SELECT COUNT(*) AS total_sales, COALESCE(SUM(s.total), 0) AS revenue
        FROM sales s
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        {where_clause}
        """,
        params,
    ).fetchone()

    payment_breakdown = db.execute(
        f"""
        SELECT s.payment_method, COUNT(*) AS qty, COALESCE(SUM(s.total), 0) AS total
        FROM sales s
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        {where_clause}
        GROUP BY s.payment_method
        ORDER BY total DESC
        """,
        params,
    ).fetchall()

    register_breakdown = db.execute(
        f"""
        SELECT COALESCE(cs.register_name, 'Sem caixa') AS register_name,
               COUNT(s.id) AS qty,
               COALESCE(SUM(s.total), 0) AS total
        FROM sales s
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        {where_clause}
        GROUP BY COALESCE(cs.register_name, 'Sem caixa')
        ORDER BY total DESC, register_name ASC
        """,
        params,
    ).fetchall()

    shift_breakdown = db.execute(
        """
        SELECT COALESCE(cs.shift_name, 'Geral') AS shift_name,
               COUNT(s.id) AS qty,
               COALESCE(SUM(s.total), 0) AS total
        FROM sales s
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        WHERE date(s.created_at) BETWEEN ? AND ?
        GROUP BY COALESCE(cs.shift_name, 'Geral')
        ORDER BY total DESC, shift_name ASC
        """,
        (start_date, end_date),
    ).fetchall()

    top_products = db.execute(
        f"""
        SELECT p.name, SUM(si.quantity) AS qty, SUM(si.subtotal) AS total
        FROM sale_items si
        JOIN sales s ON s.id = si.sale_id
        JOIN products p ON p.id = si.product_id
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        {where_clause}
        GROUP BY p.id
        ORDER BY qty DESC, total DESC
        LIMIT 10
        """,
        params,
    ).fetchall()

    source_breakdown = db.execute(
        f"""
        SELECT s.source_type, COUNT(*) AS qty, COALESCE(SUM(s.total), 0) AS total
        FROM sales s
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        {where_clause}
        GROUP BY s.source_type
        ORDER BY total DESC
        """,
        params,
    ).fetchall()

    sales_list = db.execute(
        f"""
        SELECT s.id, s.payment_method, s.total, s.created_at, s.source_type,
               COALESCE(cs.register_name, 'Sem caixa') AS register_name,
               COALESCE(cs.shift_name, 'Geral') AS shift_name
        FROM sales s
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        {where_clause}
        ORDER BY s.id DESC
        LIMIT 100
        """,
        params,
    ).fetchall()

    tabs_summary = db.execute(
        """
        SELECT
            SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END) AS open_tabs,
            SUM(CASE WHEN status = 'closed' AND date(COALESCE(closed_at, opened_at)) BETWEEN ? AND ? THEN 1 ELSE 0 END) AS closed_tabs,
            COALESCE(SUM(CASE WHEN status = 'closed' AND date(COALESCE(closed_at, opened_at)) BETWEEN ? AND ? THEN total ELSE 0 END), 0) AS closed_total
        FROM order_tabs
        """,
        (start_date, end_date, start_date, end_date),
    ).fetchone()

    available_shifts = db.execute(
        "SELECT DISTINCT shift_name FROM cash_sessions ORDER BY shift_name ASC"
    ).fetchall()

    return render_template(
        "reports.html",
        start_date=start_date,
        end_date=end_date,
        shift_name=shift_name,
        available_shifts=available_shifts,
        summary=summary,
        payment_breakdown=payment_breakdown,
        register_breakdown=register_breakdown,
        shift_breakdown=shift_breakdown,
        top_products=top_products,
        source_breakdown=source_breakdown,
        sales_list=sales_list,
        tabs_summary=tabs_summary,
    )


@app.route("/reports/export")
@login_required
def export_reports_csv():
    db = get_db()
    start_date = request.args.get("start_date") or date.today().isoformat()
    end_date = request.args.get("end_date") or date.today().isoformat()
    shift_name = get_shift_name(request.args.get("shift_name", "Geral")) if request.args.get("shift_name") else ""

    query = """
        SELECT s.id,
               COALESCE(cs.register_name, 'Sem caixa') AS register_name,
               COALESCE(cs.shift_name, 'Geral') AS shift_name,
               s.source_type,
               s.payment_method,
               s.total,
               s.created_at
        FROM sales s
        LEFT JOIN cash_sessions cs ON cs.id = s.cash_session_id
        WHERE date(s.created_at) BETWEEN ? AND ?
    """
    params = [start_date, end_date]
    if shift_name:
        query += " AND COALESCE(cs.shift_name, 'Geral') = ?"
        params.append(shift_name)
    query += " ORDER BY s.id DESC"

    rows = db.execute(query, params).fetchall()

    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["id_venda", "caixa", "turno", "origem", "forma_pagamento", "total", "data_hora"])
    for row in rows:
        writer.writerow([
            row["id"],
            row["register_name"],
            row["shift_name"],
            row["source_type"],
            row["payment_method"],
            row["total"],
            row["created_at"],
        ])

    csv_data = output.getvalue()
    filename = f"relatorio_{start_date}_a_{end_date}.csv"
    return Response(csv_data, mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={filename}"})


@app.route("/health")
def health():
    return {"status": "ok"}


if __name__ == "__main__":
    with app.app_context():
        init_db()
    app.run(host="0.0.0.0", port=5000, debug=True)
else:
    with app.app_context():
        init_db()
