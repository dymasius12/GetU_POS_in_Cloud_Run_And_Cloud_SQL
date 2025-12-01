import pandas as pd
import streamlit as st
import sqlalchemy
from sqlalchemy import text
from google.cloud.sql.connector import Connector, IPTypes
from google.oauth2 import service_account


class _SQLResultCollector:
    """Lightweight wrapper to mimic .collect() used in older Snowflake calls."""

    def __init__(self, rows):
        self._rows = rows

    def collect(self):
        return self._rows


class _SessionWrapper:
    """Provides .sql().collect() compatibility on top of SQLAlchemy engine."""

    def __init__(self, engine):
        self.engine = engine

    def sql(self, query: str):
        with self.engine.begin() as conn:
            result = conn.execute(text(query))
            rows = result.fetchall() if result.returns_rows else []
        return _SQLResultCollector(rows)


class DBConnectionAdapter:
    """
    Adapter that exposes Snowflake-like .query and .session().sql() for existing pages.
    Internally uses the shared SQLAlchemy engine.
    """

    def __init__(self, engine):
        self.engine = engine
        self._session = _SessionWrapper(engine)

    def query(self, query: str, ttl=None, params=None):
        return pd.read_sql(text(query), self.engine, params=params)

    def session(self):
        return self._session


@st.cache_resource
def get_engine():
    """Create or return cached SQLAlchemy engine for Cloud SQL Postgres."""
    cs = st.secrets["cloudsql"]
    ip_type = IPTypes[cs.get("ip_type", "PUBLIC")]
    sa_info = dict(st.secrets["gcp_service_account"])
    creds = service_account.Credentials.from_service_account_info(sa_info)
    connector = Connector(credentials=creds, ip_type=ip_type)

    def getconn():
        return connector.connect(
            cs["instance_connection_name"],
            "pg8000",
            user=cs["db_user"],
            password=cs["db_password"],
            db=cs["db_name"],
        )

    return sqlalchemy.create_engine(
        "postgresql+pg8000://",
        creator=getconn,
        pool_size=5,
        max_overflow=2,
        pool_timeout=30,
    )


@st.cache_resource
def get_connection():
    """Backward-compatible alias for code expecting get_connection()."""
    engine = get_engine()
    return DBConnectionAdapter(engine)


def _read_df(query: str, params: dict | None = None):
    engine = get_engine()
    with engine.connect() as conn:
        return pd.read_sql(text(query), conn, params=params)


def test_connection(conn=None) -> bool:
    """Validate the database connection."""
    try:
        df = _read_df("SELECT CURRENT_TIMESTAMP AS now_val")
        return not df.empty
    except Exception as exc:  # pragma: no cover - surface error to UI
        st.error(f"❌ Database connection failed: {exc}")
        return False


def execute_query(query: str, params: dict | None = None, show_success: bool = False) -> bool:
    """Execute a non-query SQL statement."""
    try:
        engine = get_engine()
        with engine.begin() as conn:
            conn.execute(text(query), params or {})
        if show_success:
            st.success("✅ Operation successful!")
        return True
    except Exception as exc:  # pragma: no cover - surface error to UI
        st.error(f"Error: {exc}")
        return False


def get_menus(conn=None, active_only: bool = True):
    """Get menu items."""
    query = "SELECT MENU_ID, NAME, PRICE, CATEGORY, ACTIVE FROM MENUS"
    if active_only:
        query += " WHERE ACTIVE = TRUE"
    query += " ORDER BY CATEGORY, NAME"
    return _read_df(query)


def get_ingredients(conn=None):
    """Get ingredients."""
    return _read_df(
        """
        SELECT INGREDIENT_ID, NAME, UOM, STOCK_QTY, REORDER_THRESHOLD, COST_PER_UOM
        FROM INGREDIENTS
        ORDER BY NAME
        """
    )


def get_orders(conn=None, limit: int = 50):
    """Get recent orders."""
    return _read_df(
        """
        SELECT ORDER_ID, TOTAL_AMOUNT, STATUS, IS_PAID, CREATED_AT
        FROM ORDERS
        ORDER BY CREATED_AT DESC
        LIMIT :limit
        """,
        {"limit": int(limit)},
    )


def get_order_items(conn=None, order_id: int = 0):
    """Get items for an order."""
    return _read_df(
        """
        SELECT oi.ORDER_ITEM_ID, m.NAME, oi.QTY, oi.PRICE, (oi.QTY * oi.PRICE) as SUBTOTAL
        FROM ORDER_ITEMS oi
        JOIN MENUS m ON oi.MENU_ID = m.MENU_ID
        WHERE oi.ORDER_ID = :order_id
        """,
        {"order_id": int(order_id)},
    )


def get_menu_recipes(menu_ids, conn=None):
    """Fetch recipe rows for given menu IDs."""
    if not menu_ids:
        return None
    id_list = ",".join(map(str, set(menu_ids)))
    return _read_df(
        f"""
        SELECT MENU_ID, INGREDIENT_ID, QTY_REQUIRED
        FROM MENU_RECIPES
        WHERE MENU_ID IN ({id_list})
        """
    )


def get_ingredient_stocks(ingredient_ids, conn=None):
    """Fetch stock for a list of ingredient IDs."""
    if not ingredient_ids:
        return None
    id_list = ",".join(map(str, set(ingredient_ids)))
    return _read_df(
        f"""
        SELECT INGREDIENT_ID, STOCK_QTY
        FROM INGREDIENTS
        WHERE INGREDIENT_ID IN ({id_list})
        """
    )


def update_ingredient_stock(conn, ingredient_id: int, new_qty: float, created_by: str = "admin"):
    """Set an ingredient's stock and log the change."""
    current = _read_df(
        "SELECT STOCK_QTY FROM INGREDIENTS WHERE INGREDIENT_ID = :id",
        {"id": int(ingredient_id)},
    )
    if current.empty:
        raise ValueError("Ingredient not found")
    current_qty = float(current["STOCK_QTY"][0] or 0)
    delta = new_qty - current_qty

    execute_query(
        """
        UPDATE INGREDIENTS
        SET STOCK_QTY = :new_qty, MODIFIED_AT = CURRENT_TIMESTAMP
        WHERE INGREDIENT_ID = :id
        """,
        {"new_qty": new_qty, "id": int(ingredient_id)},
    )

    execute_query(
        """
        INSERT INTO INVENTORY_LEDGER (INGREDIENT_ID, DELTA_QTY, SOURCE, REF_ORDER_ID, CREATED_BY, CREATED_AT)
        VALUES (:id, :delta, 'manual_adjust', NULL, :created_by, CURRENT_TIMESTAMP)
        """,
        {"id": int(ingredient_id), "delta": delta, "created_by": created_by},
    )

    return {"delta": delta, "old_qty": current_qty, "new_qty": new_qty}


def update_ingredient_cost(conn, ingredient_id: int, new_cost: float, created_by: str = "admin"):
    """Update ingredient cost per UOM."""
    execute_query(
        """
        UPDATE INGREDIENTS
        SET COST_PER_UOM = :new_cost, MODIFIED_AT = CURRENT_TIMESTAMP
        WHERE INGREDIENT_ID = :id
        """,
        {"new_cost": new_cost, "id": int(ingredient_id)},
    )
    execute_query(
        """
        INSERT INTO INVENTORY_LEDGER (INGREDIENT_ID, DELTA_QTY, SOURCE, REF_ORDER_ID, CREATED_BY, CREATED_AT)
        VALUES (:id, 0, 'cost_update', NULL, :created_by, CURRENT_TIMESTAMP)
        """,
        {"id": int(ingredient_id), "created_by": created_by},
    )


def consume_ingredients_for_order(conn, order_id: int, items: list, created_by: str = "customer"):
    """
    Deduct ingredient stock based on order items and recipes.

    items: list of dicts with keys menu_id, qty
    """
    menu_ids = [item["menu_id"] for item in items]
    recipes = get_menu_recipes(menu_ids)
    if recipes is None or recipes.empty:
        return []

    usage = {}
    qty_lookup = {item["menu_id"]: item["qty"] for item in items}
    for _, row in recipes.iterrows():
        menu_id = int(row["MENU_ID"])
        ingredient_id = int(row["INGREDIENT_ID"])
        qty_required = float(row["QTY_REQUIRED"])
        ordered_qty = qty_lookup.get(menu_id, 0)
        usage[ingredient_id] = usage.get(ingredient_id, 0) + qty_required * ordered_qty

    stocks = get_ingredient_stocks(list(usage.keys()))
    warnings = []

    for _, stock_row in stocks.iterrows():
        ing_id = int(stock_row["INGREDIENT_ID"])
        stock_qty = float(stock_row["STOCK_QTY"] or 0)
        consume_qty = usage.get(ing_id, 0)
        new_qty = stock_qty - consume_qty

        execute_query(
            """
            UPDATE INGREDIENTS
            SET STOCK_QTY = :new_qty, MODIFIED_AT = CURRENT_TIMESTAMP
            WHERE INGREDIENT_ID = :id
            """,
            {"new_qty": new_qty, "id": ing_id},
        )

        execute_query(
            """
            INSERT INTO INVENTORY_LEDGER (INGREDIENT_ID, DELTA_QTY, SOURCE, REF_ORDER_ID, CREATED_BY, CREATED_AT)
            VALUES (:id, :delta, 'order', :order_id, :created_by, CURRENT_TIMESTAMP)
            """,
            {"id": ing_id, "delta": -consume_qty, "order_id": int(order_id), "created_by": created_by},
        )

        if new_qty < 0:
            warnings.append(f"Ingredient {ing_id} stock went negative ({new_qty}).")

    return warnings


def get_ingredient_usage_last_30(conn=None):
    """Aggregate ingredient consumption over the last 30 days."""
    return _read_df(
        """
        SELECT
            mr.INGREDIENT_ID,
            ing.NAME,
            ing.UOM,
            SUM(oi.QTY * mr.QTY_REQUIRED) AS USED_QTY
        FROM ORDER_ITEMS oi
        JOIN ORDERS o ON oi.ORDER_ID = o.ORDER_ID
        JOIN MENU_RECIPES mr ON oi.MENU_ID = mr.MENU_ID
        JOIN INGREDIENTS ing ON mr.INGREDIENT_ID = ing.INGREDIENT_ID
        WHERE o.CREATED_AT >= CURRENT_TIMESTAMP - INTERVAL '30 days'
        GROUP BY mr.INGREDIENT_ID, ing.NAME, ing.UOM
        ORDER BY USED_QTY DESC
        """
    )
