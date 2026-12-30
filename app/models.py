import sqlite3
import unicodedata
import json
import csv
import os
import re
import secrets
import hashlib
from datetime import datetime, timedelta, timezone

from flask import current_app, g
from werkzeug.security import generate_password_hash

from app.checklist import TOOL_MATCH_RULES, QC_SECTION_KEY, QC_EVIDENCE_SECTION_KEY, QC_POWER_SECTION_KEY, QC_SECTION_KEYS, CHECKLIST_SECTIONS

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None


def is_postgres():
    return bool(current_app.config.get("DATABASE_URL"))


def _postgres_sql(sql):
    return sql.replace("?", "%s")


def _normalize_bool(value):
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    return normalized in {"1", "true", "yes", "y", "on"}


def _app_timezone():
    name = (current_app.config.get("APP_TIMEZONE") or "").strip() or "America/Argentina/Buenos_Aires"
    if ZoneInfo:
        try:
            return ZoneInfo(name)
        except Exception:
            return timezone(timedelta(hours=-3))
    return timezone(timedelta(hours=-3))


def _today_in_app_tz():
    return datetime.now(timezone.utc).astimezone(_app_timezone()).date()


def _date_range_end_in_app_tz(days):
    return _today_in_app_tz() + timedelta(days=int(days or 0))


def _pending_validation_cutoff_in_app_tz(days):
    return _today_in_app_tz() - timedelta(days=max(0, int(days or 0)))


TREATMENT_REASON_OPTIONS = [
    ("esperando_proveedor", "Esperando proveedor"),
    ("sin_stock", "Sin stock"),
    ("esperando_aprobacion", "Esperando aprobacion"),
    ("pendiente_programacion", "Pendiente programacion"),
    ("en_ejecucion", "En ejecucion"),
    ("bloqueado_tercero", "Bloqueado por tercero"),
    ("otro", "Otro"),
]

TREATMENT_REASON_LABELS = {value: label for value, label in TREATMENT_REASON_OPTIONS}


AUDIT_SCOPE_OFFICIAL = "oficial"
AUDIT_SCOPE_TESTING = "pruebas"

AUDIT_AUDIT_SCOPE_COMPLETA = "completa"
AUDIT_AUDIT_SCOPE_VEHICULO = "vehiculo"

AUDIT_MATERIAL_STOCK_PRIORITY_NAMES = [
    "CBL.DROP PLANO 70M G657 CONECT.RE. FORZ",
    "CONECT.OPT.MEC.SC/APC P/CBL.DROP",
    "CTRL.REM.P/DECO ANDROID TV (FLOW) V3",
    "PILAS AAA",
    "TALONARIO DE GARANTIAS 30 DÍAS",
    "VASO TERMICO - INVIERNO 2025",
]


def normalize_audit_record_scope(value):
    normalized = (value or AUDIT_SCOPE_OFFICIAL).strip().lower()
    if normalized == AUDIT_SCOPE_TESTING:
        return AUDIT_SCOPE_TESTING
    return AUDIT_SCOPE_OFFICIAL


def normalize_audit_scope(value):
    normalized = (value or AUDIT_AUDIT_SCOPE_COMPLETA).strip().lower()
    if normalized == AUDIT_AUDIT_SCOPE_VEHICULO:
        return AUDIT_AUDIT_SCOPE_VEHICULO
    return AUDIT_AUDIT_SCOPE_COMPLETA


def normalize_material_name(value):
    raw = " ".join(str(value or "").strip().upper().split())
    if not raw:
        return ""
    normalized = unicodedata.normalize("NFKD", raw)
    return "".join(char for char in normalized if not unicodedata.combining(char))


_AUDIT_MATERIAL_STOCK_PRIORITY_TOKENS = [
    normalize_material_name(name) for name in AUDIT_MATERIAL_STOCK_PRIORITY_NAMES
]


def _audit_material_stock_priority_index(material_name):
    normalized = normalize_material_name(material_name)
    if not normalized:
        return None
    for idx, token in enumerate(_AUDIT_MATERIAL_STOCK_PRIORITY_TOKENS):
        if normalized == token or token in normalized:
            return idx
    return None


def normalize_supervisor_scope_name(value):
    return " ".join((value or "").strip().split()).upper()


def normalize_supervisor_scope_names(values):
    normalized_values = []
    seen = set()
    for value in values or []:
        normalized = normalize_supervisor_scope_name(value)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        normalized_values.append(normalized)
    return normalized_values


def get_audit_official_from_date():
    raw = (current_app.config.get("AUDIT_OFFICIAL_FROM_DATE") or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


class PostgresConnection:
    def __init__(self, connection):
        self._connection = connection

    def execute(self, sql, params=None):
        cursor = self._connection.cursor()
        try:
            cursor.execute(_postgres_sql(sql), params or None)
            return cursor
        except Exception as exc:
            parsed = _parse_missing_table_column_from_error(exc)
            if parsed and parsed[1] and _try_autorepair_postgres_column(
                exc, self._connection, sql, override_table=parsed[0], override_column=parsed[1]
            ):
                try: cursor.close()
                except Exception: pass
                cursor = self._connection.cursor()
                cursor.execute(_postgres_sql(sql), params or None)
                return cursor
            raise

    def executemany(self, sql, seq_of_params):
        cursor = self._connection.cursor()
        try:
            cursor.executemany(_postgres_sql(sql), seq_of_params)
            return cursor
        except Exception as exc:
            parsed = _parse_missing_table_column_from_error(exc)
            if parsed and parsed[1] and _try_autorepair_postgres_column(
                exc, self._connection, sql, override_table=parsed[0], override_column=parsed[1]
            ):
                try: cursor.close()
                except Exception: pass
                cursor = self._connection.cursor()
                cursor.executemany(_postgres_sql(sql), seq_of_params)
                return cursor
            raise

    def commit(self):
        try:
            self._connection.commit()
        except Exception:
            pass

    def close(self):
        self._connection.close()


def _looks_like_integer_column(col_name, table_name):
    cn = (col_name or "").lower()
    tn = (table_name or "").lower()
    if cn.endswith("_id") or cn.endswith("_count") or cn.endswith("_qty") or cn.endswith("_km") or cn.endswith("_minutes") or cn.endswith("_meters"):
        return True
    if cn in {"id", "year", "quantity", "is_active", "is_enabled", "must_change_password", "can_rollback", "qc_live_installation", "speedtest_done", "row_count", "created_count", "updated_count", "technician_id", "vehicle_id", "mobile_unit_id", "auditor_user_id", "storage_location_id", "batch_id", "material_id", "finding_id", "actor_user_id", "qc_session_id", "supervisor_id", "badge_delivery_id", "delivery_id", "router_optimal_location", "environment_clean_order", "cable_meters", "installation_duration_minutes", "stale_treatment_count", "overdue_validation_count", "overdue_effectiveness_count", "escalated_treatment_count", "reopened_count", "rolled_back_by_user_id", "uploaded_by_user_id", "effectiveness_verified_by_user_id", "user_id"}:
        return True
    return False


def _looks_like_double_column(col_name, table_name):
    cn = (col_name or "").lower()
    if cn in {"total_score", "quantity"}:
        return True
    return False


def _parse_missing_table_column_from_error(exc):
    """Retorna (table, column) o None.

    Acepta varios formatos usados por psycopg y sqlite:

    Postgres (psycopg v3):
      column "users"."technician_id" does not exist
      column "technician_id" of relation "users" does not exist

    Sqlite3:
      no such column: users.technician_id
      no such column: technician_id
    """
    try:
        import re
        msg_lines = []
        msg_lines.append(str(exc))
        # psycopg incluye diag.message_primary + diag.table_name/diag.column_name via __context__? usamos diag si existe
        try:
            diag = getattr(exc, "diag", None)
            if diag is not None:
                t = getattr(diag, "table_name", None)
                c = getattr(diag, "column_name", None)
                if c:
                    return (t, c)
        except Exception:
            pass
        full_msg = "\n".join(msg_lines).lower()

        # Formato 1:  column "X"."Y" does not exist  (table.column quoted)
        m = re.search(r"column\s+\"([^\"]+)\"\.\"([^\"]+)\"\s+does not exist", full_msg)
        if m:
            return (m.group(1), m.group(2))

        # Formato 2:  column "Y" of relation "X" does not exist  (relation = table)
        m = re.search(r"column\s+\"([^\"]+)\"\s+of\s+relation\s+\"([^\"]+)\"\s+does not exist", full_msg)
        if m:
            return (m.group(2), m.group(1))

        # Formato 3: sqlite no such column: X.Y
        m = re.search(r"no such column\s*:\s*([\w\.\"]+)", full_msg)
        if m:
            q = m.group(1).strip('"').split(".")
            if len(q) == 2:
                return (q[0], q[1])
            if len(q) == 1:
                return (None, q[0])

        # Formato 4: fallback simple column X.Y does not exist (unquoted)
        m = re.search(r"column\s+([\w\.]+)\s+does not exist", full_msg)
        if m:
            q = m.group(1).split(".")
            if len(q) == 2:
                return (q[0], q[1])
            if len(q) == 1:
                return (None, q[0])
    except Exception:
        return None
    return None


def _try_autorepair_postgres_column(exc, raw_conn, original_sql, override_table=None, override_column=None):
    """Retorna True si se autoreparó y debe reintentarse."""
    try:
        col_name = override_column
        table_guess = override_table
        if not col_name:
            parsed = _parse_missing_table_column_from_error(exc)
            if not parsed:
                return False
            table_guess, col_name = parsed
        if not col_name:
            return False

        if not table_guess:
            import re
            normalized = _postgres_sql(original_sql)[:2000].lower()
            candidates = []
            for m in re.finditer(r"\bfrom\s+([a-zA-Z_][a-zA-Z0-9_]*)", normalized):
                candidates.append(m.group(1))
            for m in re.finditer(r"\bjoin\s+([a-zA-Z_][a-zA-Z0-9_]*)", normalized):
                candidates.append(m.group(1))
            for m in re.finditer(r"\bupdate\s+([a-zA-Z_][a-zA-Z0-9_]*)", normalized):
                candidates.append(m.group(1))
            for m in re.finditer(r"\binsert into\s+([a-zA-Z_][a-zA-Z0-9_]*)", normalized):
                candidates.append(m.group(1))
            candidates = [c for c in candidates if c and c not in {"where", "select", "order", "group", "limit"}]
            if not candidates:
                return False
            table_guess = candidates[0]

        if _looks_like_double_column(col_name, table_guess):
            coltype = "DOUBLE PRECISION"
        elif _looks_like_integer_column(col_name, table_guess):
            coltype = "INTEGER"
        else:
            coltype = "TEXT"

        alter = f'ALTER TABLE {table_guess} ADD COLUMN IF NOT EXISTS "{col_name}" {coltype}'

        try:
            raw_conn.rollback()
        except Exception:
            pass

        try:
            autocommit_before = raw_conn.autocommit
        except Exception:
            autocommit_before = None

        try:
            try:
                raw_conn.autocommit = True
            except Exception:
                pass
            cur = raw_conn.cursor()
            try:
                cur.execute(alter)
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
        finally:
            try:
                if autocommit_before is not None:
                    raw_conn.autocommit = autocommit_before
            except Exception:
                pass

        try:
            from flask import current_app
            current_app.logger.warning(f"AUTOREPAIR: {alter}")
        except Exception:
            pass
        return True
    except Exception:
        return False


def _sqlite_greatest(*args):
    non_null = [a for a in args if a is not None]
    if not non_null:
        return None
    return max(non_null)


def _sqlite_least(*args):
    non_null = [a for a in args if a is not None]
    if not non_null:
        return None
    return min(non_null)


def get_db():
    if "db_conn" not in g:
        if is_postgres():
            import psycopg
            from psycopg.rows import dict_row

            connection = psycopg.connect(current_app.config["DATABASE_URL"], row_factory=dict_row)
            g.db_conn = PostgresConnection(connection)
        else:
            raw_connection = sqlite3.connect(current_app.config["DATABASE_PATH"])
            raw_connection.row_factory = sqlite3.Row
            try:
                raw_connection.create_function("GREATEST", -1, _sqlite_greatest)
                raw_connection.create_function("LEAST", -1, _sqlite_least)
            except Exception:
                pass
            g.db_conn = SQLiteConnection(raw_connection)
    return g.db_conn


class SQLiteConnection:
    """Wrapper sobre sqlite3.Connection con auto-repair on-the-fly de
    columnas faltantes (error \"no such column: X\") mediante ALTER TABLE
    ADD COLUMN generico y retry 1 vez. Idempotente gracias a add_column_if_missing."""

    def __init__(self, raw_connection):
        self._connection = raw_connection

    def _autorepair_and_retry_execute(self, sql, params, original_exc):
        try:
            col = _parse_sqlite_missing_column(original_exc)
            if not col:
                return None
            table_guess = _guess_table_from_sql(sql)
            if not table_guess:
                return None
            if _looks_like_double_column(col, table_guess):
                coltype = "REAL"
            elif _looks_like_integer_column(col, table_guess):
                coltype = "INTEGER"
            else:
                coltype = "TEXT"
            try:
                add_column_if_missing(self._connection, table_guess, col, coltype)
            except Exception:
                # fallback ALTER DIRECTO a pesar del check
                try:
                    self._connection.execute(f"ALTER TABLE {table_guess} ADD COLUMN {col} {coltype}")
                    self._connection.commit()
                except Exception:
                    return None
            try:
                from flask import current_app
                current_app.logger.warning(f"SQLite AUTOREPAIR: ALTER TABLE {table_guess} ADD COLUMN {col} {coltype}")
            except Exception:
                pass
            # Retry el execute original ahora con la columna creada
            return self._connection.execute(sql, params if params else ())
        except Exception:
            return None

    def execute(self, sql, params=None):
        try:
            return self._connection.execute(sql, params if params else ())
        except Exception as exc:
            retry_cur = self._autorepair_and_retry_execute(sql, params, exc)
            if retry_cur is not None:
                return retry_cur
            raise

    def executemany(self, sql, seq_of_params):
        try:
            return self._connection.executemany(sql, seq_of_params)
        except Exception as exc:
            try:
                col = _parse_sqlite_missing_column(exc)
                if col:
                    t = _guess_table_from_sql(sql)
                    if t:
                        coltype = "REAL" if _looks_like_double_column(col, t) else ("INTEGER" if _looks_like_integer_column(col, t) else "TEXT")
                        try:
                            add_column_if_missing(self._connection, t, col, coltype)
                        except Exception:
                            try:
                                self._connection.execute(f"ALTER TABLE {t} ADD COLUMN {col} {coltype}")
                                self._connection.commit()
                            except Exception:
                                pass
                        return self._connection.executemany(sql, seq_of_params)
            except Exception:
                pass
            raise

    def commit(self):
        try:
            self._connection.commit()
        except Exception:
            pass

    def close(self):
        try:
            self._connection.close()
        except Exception:
            pass


def _parse_sqlite_missing_column(exc):
    try:
        msg = str(exc).lower()
        import re
        if "no such column" in msg:
            m = re.search(r"no such column\s*:\s*([\w\.\"]+)", msg)
            if m:
                q = m.group(1).strip("\"'").split(".")
                if len(q) == 2:
                    return q[1]
                if len(q) == 1:
                    return q[0]
    except Exception:
        return None
    return None


def _guess_table_from_sql(sql):
    try:
        import re
        normalized = (sql or "")[:2000].lower()
        candidates = []
        for m in re.finditer(r"\bfrom\s+([a-zA-Z_][a-zA-Z0-9_]*)", normalized):
            candidates.append(m.group(1))
        for m in re.finditer(r"\bjoin\s+([a-zA-Z_][a-zA-Z0-9_]*)", normalized):
            candidates.append(m.group(1))
        for m in re.finditer(r"\bupdate\s+([a-zA-Z_][a-zA-Z0-9_]*)", normalized):
            candidates.append(m.group(1))
        for m in re.finditer(r"\binsert into\s+([a-zA-Z_][a-zA-Z0-9_]*)", normalized):
            candidates.append(m.group(1))
        skip = {"where", "select", "order", "group", "limit", "having", "on"}
        for c in candidates:
            if c and c not in skip:
                return c
    except Exception:
        return None
    return None


def close_db(_error=None):
    connection = g.pop("db_conn", None)
    if connection is not None:
        connection.close()


def append_audit_visibility_filters(where_clauses, params, include_pruebas=False):
    if not _normalize_bool(include_pruebas):
        where_clauses.append("COALESCE(audits.record_scope, ?) = ?")
        params.extend([AUDIT_SCOPE_OFFICIAL, AUDIT_SCOPE_OFFICIAL])

        official_from_date = get_audit_official_from_date()
        if official_from_date:
            where_clauses.append("audits.audit_date >= ?")
            params.append(official_from_date)


def append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=None, audit_table_alias="audits", technician_alias=None):
    if supervisor_scope_names is None:
        return None
    scope_names = normalize_supervisor_scope_names(supervisor_scope_names)
    if not scope_names:
        where_clauses.append("1 = 0")
        return None
    placeholder = "%s" if is_postgres() else "?"
    placeholders = ", ".join([placeholder] * len(scope_names))
    normalized_scopes = [(s or "").upper() for s in scope_names]
    if audit_table_alias == "technicians":
        alias_usar = technician_alias or "technicians"
        if is_postgres():
            where_clauses.append(f"COALESCE(UPPER({alias_usar}.supervisor_name), '') IN ({placeholders})")
        else:
            where_clauses.append(f"COALESCE(UPPER({alias_usar}.supervisor_name), '') IN ({placeholders})")
    else:
        tech_fk = "technician_id"
        alias_usar = technician_alias or "technicians"
        if is_postgres():
            where_clauses.append(
                f"""EXISTS (
                    SELECT 1 FROM {alias_usar}
                    WHERE {alias_usar}.id = {audit_table_alias}.{tech_fk}
                      AND COALESCE(UPPER({alias_usar}.supervisor_name), '') IN ({placeholders})
                )"""
            )
        else:
            where_clauses.append(
                f"""EXISTS (
                    SELECT 1 FROM {alias_usar}
                    WHERE {alias_usar}.id = {audit_table_alias}.{tech_fk}
                      AND COALESCE(UPPER({alias_usar}.supervisor_name), '') IN ({placeholders})
                )"""
            )
    params.extend(normalized_scopes)
    return None


def _migrate_technicians_add_vehicle_id_sqlite(connection):
    try:
        cols = [r["name"] if hasattr(r, "keys") else (r[1] if isinstance(r, tuple) and len(r) > 1 else r["name"])
                for r in connection.execute("PRAGMA table_info(technicians)").fetchall()]
    except Exception:
        cols = []
    if "vehicle_id" in cols:
        return
    try:
        connection.execute("ALTER TABLE technicians ADD COLUMN vehicle_id INTEGER REFERENCES vehicles(id)")
    except Exception as exc:
        err = str(exc).lower()
        if "duplicate" in err or "already exists" in err:
            return
        try:
            connection.execute("ALTER TABLE technicians ADD COLUMN vehicle_id INTEGER")
        except Exception:
            pass


def _migrate_technicians_add_vehicle_id_postgres(connection, cursor):
    try:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name='technicians' AND column_name='vehicle_id'"
        )
        row = cursor.fetchone()
        if row:
            return
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE technicians ADD COLUMN vehicle_id INTEGER REFERENCES vehicles(id)")
    except Exception as exc:
        err = str(exc).lower()
        if "duplicate" in err or "already exists" in err:
            return
        try:
            cursor.execute("ALTER TABLE technicians ADD COLUMN vehicle_id INTEGER")
        except Exception:
            pass
    try:
        connection.commit()
    except Exception:
        pass


def _ensure_vehicle_id_column_exists():
    """Idempotent check-and-migrate, usable at runtime (e.g. before a SELECT that references t.vehicle_id)."""
    try:
        if is_postgres():
            from psycopg.rows import dict_row
            conn = psycopg.connect(current_app.config["DATABASE_URL"], row_factory=dict_row)
            cur = conn.cursor()
            _migrate_technicians_add_vehicle_id_postgres(conn, cur)
            cur.close()
            conn.close()
        else:
            conn = sqlite3.connect(current_app.config["DATABASE_PATH"])
            _migrate_technicians_add_vehicle_id_sqlite(conn)
            conn.commit()
            conn.close()
    except Exception:
        pass


def _migrate_si_actividades_pk_sqlite(connection):
    """El catalogo si_actividades paso a tener "Id" como clave primaria.

    La version anterior usaba 'id_actividad' como PK, lo que colapsaba filas:
    la tabla Actividades tiene 274 filas con "Id" unico, pero solo 230
    'id_actividad' distintos. Como es un catalogo derivado (se repuebla en la
    sincronizacion completa), si detectamos el esquema viejo lo recreamos vacio.
    """
    try:
        info = connection.execute("PRAGMA table_info(si_actividades)").fetchall()
        if info and info[0][1] != "Id":
            connection.execute("DROP TABLE si_actividades")
    except Exception:
        pass


def _migrate_si_actividades_pk_postgres(connection, cursor):
    """Equivalente Postgres de _migrate_si_actividades_pk_sqlite."""
    try:
        row = cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'si_actividades' ORDER BY ordinal_position LIMIT 1"
        ).fetchone()
        first = (row.get("column_name") if isinstance(row, dict) else (row[0] if row else None))
        if first and first != "Id":
            cursor.execute("DROP TABLE si_actividades")
    except Exception:
        pass


def _migrate_si_ot_realizadas_add_estado_sqlite(connection):
    """Agrega a si_ot_realizadas las columnas del estado real (bitacora OT_WFX_2)."""
    try:
        cols = {row[1] for row in connection.execute("PRAGMA table_info(si_ot_realizadas)").fetchall()}
    except Exception:
        return
    for col in ("estado_real", "cod_res", "tipo_trabajo", "nodo"):
        if cols and col not in cols:
            try:
                connection.execute(f"ALTER TABLE si_ot_realizadas ADD COLUMN {col} TEXT")
            except Exception:
                pass


def _migrate_si_ot_realizadas_add_estado_postgres(cursor):
    # Solo actuar si la tabla ya existe. En una base nueva (p.ej. Render antes de
    # desplegar el SI) un ALTER sobre una tabla inexistente lanza UndefinedTable y
    # ABORTA la transaccion, rompiendo el arranque en los CREATE TABLE siguientes.
    try:
        rows = cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'si_ot_realizadas'"
        ).fetchall()
    except Exception:
        return
    cols = {(r.get("column_name") if isinstance(r, dict) else r[0]) for r in rows}
    if not cols:
        return
    for col in ("estado_real", "cod_res", "tipo_trabajo", "nodo"):
        if col not in cols:
            try:
                cursor.execute(f'ALTER TABLE si_ot_realizadas ADD COLUMN IF NOT EXISTS "{col}" TEXT')
            except Exception:
                pass


def _migrate_si_ot_realizadas_add_cliente_sqlite(connection):
    """Agrega datos de cliente a si_ot_realizadas (se resuelven desde OT_WFX_2)."""
    try:
        cols = {row[1] for row in connection.execute("PRAGMA table_info(si_ot_realizadas)").fetchall()}
    except Exception:
        return
    for col in ("cliente_nombre", "cliente_dni", "cliente_tel"):
        if cols and col not in cols:
            try:
                connection.execute(f"ALTER TABLE si_ot_realizadas ADD COLUMN {col} TEXT")
            except Exception:
                pass


def _migrate_si_ot_realizadas_add_cliente_postgres(cursor):
    try:
        rows = cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'si_ot_realizadas'"
        ).fetchall()
    except Exception:
        return
    cols = {(r.get("column_name") if isinstance(r, dict) else r[0]) for r in rows}
    if not cols:
        return
    for col in ("cliente_nombre", "cliente_dni", "cliente_tel"):
        if col not in cols:
            try:
                cursor.execute(f'ALTER TABLE si_ot_realizadas ADD COLUMN IF NOT EXISTS "{col}" TEXT')
            except Exception:
                pass


def _migrate_si_ot_equipos_sqlite(connection):
    """Crea la tabla hija de seriales por OT si falta."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS si_ot_equipos (
            id INTEGER PRIMARY KEY,
            id_ot INTEGER NOT NULL,
            serial TEXT NOT NULL,
            operacion TEXT,
            material INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_si_ot_equipos_id_ot ON si_ot_equipos (id_ot);
        CREATE INDEX IF NOT EXISTS idx_si_ot_equipos_serial ON si_ot_equipos (serial);
        """
    )


def _migrate_si_ot_equipos_postgres(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_ot_equipos (
            id INTEGER PRIMARY KEY,
            id_ot INTEGER NOT NULL,
            serial TEXT NOT NULL,
            operacion TEXT,
            material INTEGER
        )
        """
    )
    try:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_equipos_id_ot ON si_ot_equipos (id_ot)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_equipos_serial ON si_ot_equipos (serial)")
    except Exception:
        pass


def _migrate_si_tecnicos_add_nombre_sqlite(connection):
    """Agrega dni/nombre/apellido a si_tecnicos (se resuelven desde DatosPersonales)."""
    try:
        cols = {row[1] for row in connection.execute("PRAGMA table_info(si_tecnicos)").fetchall()}
    except Exception:
        return
    for col, decl in (("dni", "INTEGER"), ("nombre", "TEXT"), ("apellido", "TEXT")):
        if cols and col not in cols:
            try:
                connection.execute(f"ALTER TABLE si_tecnicos ADD COLUMN {col} {decl}")
            except Exception:
                pass


def _migrate_si_tecnicos_add_nombre_postgres(cursor):
    # Mismo guard que la migracion de si_ot_realizadas: no tocar la tabla si no existe.
    try:
        rows = cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'si_tecnicos'"
        ).fetchall()
    except Exception:
        return
    cols = {(r.get("column_name") if isinstance(r, dict) else r[0]) for r in rows}
    if not cols:
        return
    for col, decl in (("dni", "INTEGER"), ("nombre", "TEXT"), ("apellido", "TEXT")):
        if col not in cols:
            try:
                cursor.execute(f'ALTER TABLE si_tecnicos ADD COLUMN IF NOT EXISTS "{col}" {decl}')
            except Exception:
                pass


def _purge_tbx_devolucion_materials(connection):
    """Los materiales de devolución (ej. "FTE.P/DEVOLUCION") solo se descargan en
    TBX y no impactan en el SI, por lo que no deben reportarse como diferencia.
    Se purgan del detalle acumulado y de las diferencias ya persistidas."""
    for stmt in (
        "DELETE FROM tbx_ot_materials WHERE UPPER(descripcion) LIKE '%DEVOLUCION%'",
        "DELETE FROM tbx_comparison_items WHERE UPPER(material_desc) LIKE '%DEVOLUCION%'",
        "DELETE FROM tbx_comparison_history WHERE UPPER(material_desc) LIKE '%DEVOLUCION%'",
    ):
        try:
            connection.execute(stmt)
            connection.commit()
        except Exception:
            connection.rollback()


def init_db():
    if is_postgres():
        init_db_postgres()
        return

    connection = sqlite3.connect(current_app.config["DATABASE_PATH"])
    _migrate_si_actividades_pk_sqlite(connection)
    _migrate_si_ot_realizadas_add_estado_sqlite(connection)
    _migrate_si_ot_realizadas_add_cliente_sqlite(connection)
    _migrate_si_ot_equipos_sqlite(connection)
    _migrate_si_tecnicos_add_nombre_sqlite(connection)
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'auditor',
            is_active INTEGER NOT NULL DEFAULT 1,
            technician_id INTEGER,
            must_change_password INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS user_supervisor_scopes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            user_id INTEGER NOT NULL,
            supervisor_name TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(user_id, supervisor_name),
            FOREIGN KEY (user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS technician_badge_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            technician_id INTEGER NOT NULL,
            badge_share_token TEXT,
            initiated_by_user_id INTEGER,
            client_phone TEXT,
            delivery_channel TEXT NOT NULL,
            share_confirmed_at TEXT,
            share_cancelled_at TEXT,
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (initiated_by_user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS technician_badge_views (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            viewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            technician_id INTEGER,
            badge_share_token TEXT,
            ip_hash TEXT,
            user_agent TEXT,
            FOREIGN KEY (technician_id) REFERENCES technicians (id)
        );

        CREATE TABLE IF NOT EXISTS technician_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            technician_id INTEGER NOT NULL,
            ot_number TEXT NOT NULL,
            client_name TEXT,
            client_address TEXT,
            client_phone TEXT,
            notes TEXT,
            badge_delivery_id INTEGER,
            photo_1_path TEXT,
            photo_2_path TEXT,
            photo_3_path TEXT,
            edoc_pdf_path TEXT,
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (badge_delivery_id) REFERENCES technician_badge_deliveries (id),
            UNIQUE(technician_id, ot_number)
        );
        CREATE INDEX IF NOT EXISTS idx_technician_orders_ot_number ON technician_orders (ot_number);
        CREATE INDEX IF NOT EXISTS idx_technician_orders_technician_id ON technician_orders (technician_id);
        CREATE INDEX IF NOT EXISTS idx_technician_orders_created_at ON technician_orders (created_at);

        CREATE TABLE IF NOT EXISTS technicians (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            employee_code TEXT NOT NULL UNIQUE,
            region TEXT NOT NULL,
            phone TEXT,
            commune TEXT,
            team TEXT,
            company_name TEXT,
            union_name TEXT,
            supervisor_name TEXT,
            center_name TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            supervisor_id INTEGER,
            blood_group TEXT,
            allergies TEXT,
            art_provider TEXT,
            emergency_number TEXT,
            profile_photo_path TEXT,
            badge_share_token TEXT UNIQUE,
            user_id INTEGER,
            vehicle_id INTEGER REFERENCES vehicles(id)
        );

        CREATE TABLE IF NOT EXISTS vehicles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plate TEXT NOT NULL UNIQUE,
            brand TEXT NOT NULL,
            model TEXT NOT NULL,
            year INTEGER,
            status TEXT NOT NULL DEFAULT 'activo',
            unit_number TEXT,
            odometer_km INTEGER,
            assigned_employee_code TEXT,
            review_date TEXT,
            insurance_expiry TEXT,
            extinguisher_expiry TEXT,
            gnc_expiry TEXT,
            rto_expiry TEXT,
            botiquin_expiry TEXT
        );

        CREATE TABLE IF NOT EXISTS supervisors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            name TEXT NOT NULL UNIQUE,
            region TEXT,
            phone TEXT,
            email TEXT,
            is_active INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS mobile_units (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mobile_code TEXT NOT NULL UNIQUE,
            technician_id INTEGER,
            user_name TEXT,
            warehouse_description TEXT,
            warehouse_type TEXT,
            is_enabled INTEGER NOT NULL DEFAULT 1,
            notes TEXT,
            FOREIGN KEY (technician_id) REFERENCES technicians (id)
        );

        CREATE TABLE IF NOT EXISTS storage_locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mobile_unit_id INTEGER NOT NULL,
            center_name TEXT NOT NULL,
            warehouse_code TEXT NOT NULL,
            warehouse_name TEXT NOT NULL,
            warehouse_type TEXT,
            user_name TEXT,
            is_enabled INTEGER NOT NULL DEFAULT 1,
            UNIQUE(center_name, warehouse_code),
            FOREIGN KEY (mobile_unit_id) REFERENCES mobile_units (id)
        );

        CREATE TABLE IF NOT EXISTS materials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            material_code TEXT,
            material_name TEXT NOT NULL UNIQUE
        );

        CREATE TABLE IF NOT EXISTS material_stock (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            material_id INTEGER NOT NULL,
            mobile_unit_id INTEGER NOT NULL,
            quantity REAL NOT NULL DEFAULT 0,
            UNIQUE(material_id, mobile_unit_id),
            FOREIGN KEY (material_id) REFERENCES materials (id),
            FOREIGN KEY (mobile_unit_id) REFERENCES mobile_units (id)
        );

        CREATE TABLE IF NOT EXISTS equipment_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            storage_location_id INTEGER,
            mobile_unit_id INTEGER,
            center_name TEXT NOT NULL,
            warehouse_code TEXT NOT NULL,
            warehouse_name TEXT NOT NULL,
            material_code TEXT NOT NULL,
            material_name TEXT NOT NULL,
            serial_number TEXT NOT NULL UNIQUE,
            FOREIGN KEY (storage_location_id) REFERENCES storage_locations (id),
            FOREIGN KEY (mobile_unit_id) REFERENCES mobile_units (id)
        );

        CREATE TABLE IF NOT EXISTS import_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            status TEXT NOT NULL DEFAULT 'completed',
            import_type TEXT NOT NULL,
            import_label TEXT NOT NULL,
            filename TEXT,
            file_sha256 TEXT,
            uploaded_by_user_id INTEGER,
            uploaded_by_username TEXT,
            uploaded_by_role TEXT,
            row_count INTEGER NOT NULL DEFAULT 0,
            created_count INTEGER NOT NULL DEFAULT 0,
            updated_count INTEGER NOT NULL DEFAULT 0,
            skipped_rows_json TEXT,
            scope_json TEXT,
            can_rollback INTEGER NOT NULL DEFAULT 0,
            rolled_back_at TEXT,
            rolled_back_by_user_id INTEGER,
            error_message TEXT,
            FOREIGN KEY (uploaded_by_user_id) REFERENCES users (id),
            FOREIGN KEY (rolled_back_by_user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS material_stock_import_backups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            mobile_unit_id INTEGER NOT NULL,
            material_id INTEGER NOT NULL,
            quantity REAL NOT NULL DEFAULT 0,
            UNIQUE(batch_id, mobile_unit_id, material_id),
            FOREIGN KEY (batch_id) REFERENCES import_batches (id),
            FOREIGN KEY (mobile_unit_id) REFERENCES mobile_units (id),
            FOREIGN KEY (material_id) REFERENCES materials (id)
        );

        CREATE TABLE IF NOT EXISTS equipment_inventory_import_backups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            storage_location_id INTEGER,
            mobile_unit_id INTEGER,
            center_name TEXT NOT NULL,
            warehouse_code TEXT NOT NULL,
            warehouse_name TEXT NOT NULL,
            material_code TEXT NOT NULL,
            material_name TEXT NOT NULL,
            serial_number TEXT NOT NULL,
            UNIQUE(batch_id, serial_number),
            FOREIGN KEY (batch_id) REFERENCES import_batches (id),
            FOREIGN KEY (storage_location_id) REFERENCES storage_locations (id),
            FOREIGN KEY (mobile_unit_id) REFERENCES mobile_units (id)
        );

        CREATE TABLE IF NOT EXISTS audits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            audit_date TEXT NOT NULL,
            auditor_name TEXT NOT NULL,
            sa_number TEXT,
            auditor_user_id INTEGER,
            auditor_signature_path TEXT,
            technician_signature_path TEXT,
            technician_display_name TEXT,
            technician_employee_code TEXT,
            technician_company_snapshot TEXT,
            technician_supervisor_snapshot TEXT,
            technician_center_snapshot TEXT,
            location TEXT NOT NULL,
            address TEXT,
            installation_type TEXT NOT NULL,
            total_score REAL NOT NULL DEFAULT 0,
            result_status TEXT NOT NULL,
            record_scope TEXT NOT NULL DEFAULT 'oficial',
            audit_scope TEXT NOT NULL DEFAULT 'completa',
            general_notes TEXT,
            serialized_stock_status TEXT,
            serialized_stock_notes TEXT,
            material_stock_status TEXT,
            material_stock_notes TEXT,
            mobile_unit_id INTEGER,
            technician_id INTEGER,
            vehicle_id INTEGER NOT NULL,
            FOREIGN KEY (mobile_unit_id) REFERENCES mobile_units (id),
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (vehicle_id) REFERENCES vehicles (id),
            FOREIGN KEY (auditor_user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS audit_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            audit_id INTEGER NOT NULL,
            section_key TEXT NOT NULL,
            section_title TEXT NOT NULL,
            item_key TEXT NOT NULL,
            item_label TEXT NOT NULL,
            status TEXT NOT NULL,
            is_critical INTEGER NOT NULL DEFAULT 0,
            non_compliance_reason TEXT,
            notes TEXT,
            photo_path TEXT,
            FOREIGN KEY (audit_id) REFERENCES audits (id)
        );

        CREATE TABLE IF NOT EXISTS audit_supply_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            audit_id INTEGER NOT NULL,
            section_key TEXT NOT NULL,
            section_title TEXT NOT NULL,
            item_key TEXT NOT NULL,
            item_label TEXT NOT NULL,
            request_type TEXT NOT NULL,
            material_code TEXT NOT NULL,
            quantity INTEGER,
            notes TEXT,
            FOREIGN KEY (audit_id) REFERENCES audits (id)
        );

        CREATE TABLE IF NOT EXISTS audit_findings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            audit_id INTEGER NOT NULL,
            audit_item_id INTEGER NOT NULL,
            technician_id INTEGER,
            supervisor_name TEXT,
            owner_user_id INTEGER,
            item_status TEXT NOT NULL,
            finding_status TEXT NOT NULL DEFAULT 'nuevo',
            priority TEXT NOT NULL DEFAULT 'media',
            response_notes TEXT,
            treatment_reason TEXT,
            treatment_note TEXT,
            treatment_next_step TEXT,
            treatment_commitment_date TEXT,
            evidence_path TEXT,
            closure_criteria TEXT,
            effectiveness_due_date TEXT,
            effectiveness_status TEXT,
            effectiveness_notes TEXT,
            effectiveness_verified_at TEXT,
            effectiveness_verified_by_user_id INTEGER,
            responded_by_user_id INTEGER,
            responded_at TEXT,
            resolved_at TEXT,
            validated_by_user_id INTEGER,
            validated_at TEXT,
            validation_status TEXT,
            validation_notes TEXT,
            FOREIGN KEY (audit_id) REFERENCES audits (id),
            FOREIGN KEY (audit_item_id) REFERENCES audit_items (id),
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (owner_user_id) REFERENCES users (id),
            FOREIGN KEY (effectiveness_verified_by_user_id) REFERENCES users (id),
            FOREIGN KEY (responded_by_user_id) REFERENCES users (id),
            FOREIGN KEY (validated_by_user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS audit_finding_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finding_id INTEGER NOT NULL,
            actor_user_id INTEGER,
            event_type TEXT NOT NULL,
            detail TEXT,
            FOREIGN KEY (finding_id) REFERENCES audit_findings (id),
            FOREIGN KEY (actor_user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS tnps_responses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            response_date TEXT NOT NULL,
            score INTEGER NOT NULL CHECK(score >= 0 AND score <= 10),
            booking_ease_score INTEGER,
            punctuality_score INTEGER,
            communication_clarity_score INTEGER,
            issue_resolved_first_visit INTEGER,
            router_optimal_location INTEGER,
            environment_clean_order INTEGER,
            speedtest_done INTEGER,
            comment TEXT,
            customer_name TEXT,
            technician_id INTEGER,
            audit_id INTEGER,
            qc_session_id INTEGER,
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (audit_id) REFERENCES audits (id),
            FOREIGN KEY (qc_session_id) REFERENCES qc_sessions (id)
        );

        CREATE TABLE IF NOT EXISTS qc_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            qc_date TEXT NOT NULL,
            auditor_name TEXT NOT NULL,
            auditor_user_id INTEGER,
            sa_number TEXT,
            technician_display_name TEXT,
            technician_employee_code TEXT,
            technician_company_snapshot TEXT,
            technician_supervisor_snapshot TEXT,
            technician_center_snapshot TEXT,
            technician_id INTEGER NOT NULL,
            audit_id INTEGER,
            location TEXT NOT NULL,
            address TEXT,
            installation_type TEXT NOT NULL,
            total_score REAL NOT NULL DEFAULT 0,
            result_status TEXT NOT NULL,
            record_scope TEXT NOT NULL DEFAULT 'oficial',
            general_notes TEXT,
            photo_path TEXT,
            qc_live_installation INTEGER NOT NULL DEFAULT 0,
            installation_duration_minutes INTEGER,
            cable_type TEXT,
            cable_meters INTEGER,
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (audit_id) REFERENCES audits (id),
            FOREIGN KEY (auditor_user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS qc_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            qc_session_id INTEGER NOT NULL,
            section_key TEXT NOT NULL,
            section_title TEXT NOT NULL,
            item_key TEXT NOT NULL,
            item_label TEXT NOT NULL,
            status TEXT NOT NULL,
            is_critical INTEGER NOT NULL DEFAULT 0,
            non_compliance_reason TEXT,
            notes TEXT,
            photo_path TEXT,
            FOREIGN KEY (qc_session_id) REFERENCES qc_sessions (id)
        );

        CREATE TABLE IF NOT EXISTS service_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            service_date TEXT NOT NULL,
            auditor_name TEXT NOT NULL,
            auditor_user_id INTEGER,
            sa_number TEXT,
            technician_display_name TEXT,
            technician_employee_code TEXT,
            technician_company_snapshot TEXT,
            technician_supervisor_snapshot TEXT,
            technician_center_snapshot TEXT,
            technician_id INTEGER NOT NULL,
            location TEXT NOT NULL,
            address TEXT,
            optical_expected_dbm REAL,
            optical_measured_dbm REAL,
            optical_delta_dbm REAL,
            total_score REAL NOT NULL DEFAULT 0,
            result_status TEXT NOT NULL,
            record_scope TEXT NOT NULL DEFAULT 'oficial',
            general_notes TEXT,
            photo_path TEXT,
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (auditor_user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS service_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_session_id INTEGER NOT NULL,
            item_key TEXT NOT NULL,
            item_label TEXT NOT NULL,
            status TEXT NOT NULL,
            is_critical INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            photo_path TEXT,
            FOREIGN KEY (service_session_id) REFERENCES service_sessions (id)
        );

        CREATE TABLE IF NOT EXISTS service_speedtests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_session_id INTEGER NOT NULL,
            space_key TEXT NOT NULL,
            space_label TEXT NOT NULL,
            download_mbps REAL,
            upload_mbps REAL,
            ping_ms REAL,
            FOREIGN KEY (service_session_id) REFERENCES service_sessions (id)
        );

        CREATE TABLE IF NOT EXISTS center_weather_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            center_name TEXT NOT NULL,
            region TEXT,
            weather_date TEXT NOT NULL,
            raw_json TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(center_name, weather_date)
        );

        -- ===== Tablas dedicadas: OT del Sistema Integral (Berardi) =====
        CREATE TABLE IF NOT EXISTS si_ot_realizadas (
            id INTEGER PRIMARY KEY,
            n_ot TEXT NOT NULL UNIQUE,
            id_u INTEGER,
            direccion TEXT,
            n_cliente INTEGER,
            cliente_nombre TEXT,
            cliente_dni TEXT,
            cliente_tel TEXT,
            sect_op TEXT,
            fecha_tec TEXT,
            tecA INTEGER,
            tecB INTEGER,
            punt_tecA REAL,
            punt_tecB REAL,
            observacion TEXT,
            Firma_TecA TEXT,
            Fecha_Carga TEXT,
            Centro INTEGER,
            Empresa INTEGER,
            Sindicato INTEGER,
            Contingencia INTEGER DEFAULT 0,
            estado_id INTEGER,
            estado_real TEXT,
            cod_res TEXT,
            tipo_trabajo TEXT,
            nodo TEXT,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_si_ot_realizadas_fecha_tec ON si_ot_realizadas (fecha_tec);
        CREATE INDEX IF NOT EXISTS idx_si_ot_realizadas_fecha_carga ON si_ot_realizadas (Fecha_Carga);
        CREATE INDEX IF NOT EXISTS idx_si_ot_realizadas_centro ON si_ot_realizadas (Centro);
        CREATE INDEX IF NOT EXISTS idx_si_ot_realizadas_estado ON si_ot_realizadas (estado_id);

        CREATE TABLE IF NOT EXISTS si_ot_actividades (
            id INTEGER PRIMARY KEY,
            id_ot INTEGER NOT NULL,
            cantidad INTEGER,
            actividad_id INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_si_ot_actividades_id_ot ON si_ot_actividades (id_ot);

        CREATE TABLE IF NOT EXISTS si_ot_materiales (
            id INTEGER PRIMARY KEY,
            id_ot INTEGER NOT NULL,
            material INTEGER,
            cantidad INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_si_ot_materiales_id_ot ON si_ot_materiales (id_ot);

        CREATE TABLE IF NOT EXISTS si_ot_equipos (
            id INTEGER PRIMARY KEY,
            id_ot INTEGER NOT NULL,
            serial TEXT NOT NULL,
            operacion TEXT,
            material INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_si_ot_equipos_id_ot ON si_ot_equipos (id_ot);
        CREATE INDEX IF NOT EXISTS idx_si_ot_equipos_serial ON si_ot_equipos (serial);

        -- OT creadas en el SI que nunca se cargaron en OtRealizadas (no realizadas).
        CREATE TABLE IF NOT EXISTS si_ot_no_realizadas (
            n_ot TEXT PRIMARY KEY,
            wfx_id INTEGER,
            estado TEXT,
            tipo_trabajo TEXT,
            cod_res TEXT,
            nodo TEXT,
            id_u INTEGER,
            nombre TEXT,
            n_cli TEXT,
            dni TEXT,
            tel TEXT,
            dir_original TEXT,
            direccion TEXT,
            motivo TEXT,
            categoria TEXT,
            fecha TEXT,
            ultimo_movimiento TEXT,
            Centro INTEGER,
            Empresa INTEGER,
            Sindicato INTEGER,
            resuelta INTEGER DEFAULT 0,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_si_ot_no_realizadas_categoria ON si_ot_no_realizadas (categoria);
        CREATE INDEX IF NOT EXISTS idx_si_ot_no_realizadas_fecha ON si_ot_no_realizadas (fecha);
        CREATE INDEX IF NOT EXISTS idx_si_ot_no_realizadas_centro ON si_ot_no_realizadas (Centro);
        CREATE INDEX IF NOT EXISTS idx_si_ot_no_realizadas_wfx ON si_ot_no_realizadas (wfx_id);

        CREATE TABLE IF NOT EXISTS si_materiales (
            id_material INTEGER PRIMARY KEY,
            descri TEXT,
            id_tipo INTEGER,
            B_Min INTEGER,
            B_Max INTEGER,
            M_Max INTEGER,
            M_Min INTEGER,
            habilitado INTEGER DEFAULT 1,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS si_tecnicos (
            n_tec INTEGER PRIMARY KEY,
            dni INTEGER,
            coord INTEGER,
            sup INTEGER,
            Centro INTEGER,
            nombre TEXT,
            apellido TEXT,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS si_empresas (
            Id_Empresa INTEGER PRIMARY KEY,
            Codigo TEXT,
            cuit TEXT,
            RazonSocial TEXT,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS si_sindicatos (
            Id_Sindicato INTEGER PRIMARY KEY,
            descripcion TEXT,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS si_centros (
            Id_Centro INTEGER PRIMARY KEY,
            Codigo TEXT,
            Id_Provincia INTEGER,
            Descripcion TEXT,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS si_proveedores (
            id INTEGER PRIMARY KEY,
            descri TEXT,
            Codigo TEXT,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS si_actividades (
            Id INTEGER PRIMARY KEY,
            id_actividad INTEGER,
            id_cable INTEGER,
            descri TEXT,
            puntaje REAL,
            id_tipo INTEGER,
            Ins_Eqp INTEGER DEFAULT 0,
            Rec_Eqp INTEGER DEFAULT 0,
            Habilitado INTEGER DEFAULT 1,
            Sindicato_id INTEGER,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS si_tipo_ot_estados (
            Id INTEGER PRIMARY KEY,
            descri TEXT,
            descripcion TEXT,
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        -- ===== Comparativa de descarga de materiales TBX vs Sistema Integral =====
        -- Solo se persiste el RESULTADO de la comparativa (no el archivo XLSX).
        CREATE TABLE IF NOT EXISTS tbx_comparison_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            comp_date TEXT NOT NULL,
            source_filename TEXT,
            uploaded_by_user INTEGER,
            uploaded_by_name TEXT,
            total_ots INTEGER DEFAULT 0,
            mismatch_ots INTEGER DEFAULT 0,
            total_items INTEGER DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_tbx_runs_comp_date ON tbx_comparison_runs (comp_date);

        CREATE TABLE IF NOT EXISTS tbx_comparison_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            comp_date TEXT NOT NULL,
            tbx_ot TEXT,
            si_ot TEXT,
            si_ot_id INTEGER,
            centro INTEGER,
            centro_desc TEXT,
            tecnico INTEGER,
            tecnico_nombre TEXT,
            supervisor TEXT,
            tipo_material TEXT,
            tipo_diferencia TEXT,
            material_codigo TEXT,
            material_desc TEXT,
            serial TEXT,
            cant_tbx REAL,
            cant_si REAL,
            detalle TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_tbx_items_run ON tbx_comparison_items (run_id);
        CREATE INDEX IF NOT EXISTS idx_tbx_items_comp_date ON tbx_comparison_items (comp_date);
        CREATE INDEX IF NOT EXISTS idx_tbx_items_ot ON tbx_comparison_items (tbx_ot);
        CREATE INDEX IF NOT EXISTS idx_tbx_items_tecnico ON tbx_comparison_items (tecnico);
        CREATE INDEX IF NOT EXISTS idx_tbx_items_centro ON tbx_comparison_items (centro);
        CREATE INDEX IF NOT EXISTS idx_tbx_items_tipo ON tbx_comparison_items (tipo_diferencia);

        -- Detalle ACUMULADO de materiales (GENE) descargados en TBX por OT.
        -- Se persiste el detalle (no el archivo) para comparar contra TODO lo
        -- descargado sin importar el dia. Re-subir una fecha reemplaza solo el
        -- aporte de esa fecha; las demas fechas se acumulan.
        CREATE TABLE IF NOT EXISTS tbx_ot_materials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tbx_ot TEXT NOT NULL,
            material_codigo TEXT NOT NULL,
            descripcion TEXT,
            cantidad REAL,
            source_comp_date TEXT NOT NULL,
            source_filename TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_tbx_otm_unique ON tbx_ot_materials (tbx_ot, source_comp_date, material_codigo);
        CREATE INDEX IF NOT EXISTS idx_tbx_otm_ot ON tbx_ot_materials (tbx_ot);
        CREATE INDEX IF NOT EXISTS idx_tbx_otm_date ON tbx_ot_materials (source_comp_date);

        -- Maestro de operadores de fieldmanager que corresponden a tecnicos.
        -- Permite descartar del cruce las filas descargadas por usuarios que no son
        -- tecnicos (ej. soporte, que descarga a destiempo). Si esta vacio, no filtra.
        CREATE TABLE IF NOT EXISTS tbx_fm_operators (
            operator_code TEXT PRIMARY KEY,
            technician_name TEXT,
            source_filename TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        -- Operadores vistos en archivos de TBX que NO estan en el maestro (por
        -- eso sus descargas se excluyen). Sirve para auditar: los usuarios de
        -- soporte aparecen aqui, y tambien alerta si falta un tecnico en el maestro.
        CREATE TABLE IF NOT EXISTS tbx_fm_unmapped_operators (
            operator_code TEXT PRIMARY KEY,
            seen_count INTEGER NOT NULL DEFAULT 0,
            last_comp_date TEXT,
            last_filename TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        -- Estado ACTUAL por OT comparada. Incluye las OT SIN diferencias, que es
        -- el denominador necesario para calcular la tasa de falla por tecnico
        -- normalizada por carga (no castigar al que mas trabaja).
        CREATE TABLE IF NOT EXISTS tbx_ot_status (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tbx_ot TEXT NOT NULL,
            si_ot TEXT,
            si_ot_id INTEGER,
            centro INTEGER,
            centro_desc TEXT,
            tecnico INTEGER,
            tecnico_nombre TEXT,
            supervisor TEXT,
            tiene_dif INTEGER DEFAULT 0,
            dif_count INTEGER DEFAULT 0,
            last_comp_date TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_tbx_ots_ot ON tbx_ot_status (tbx_ot);
        CREATE INDEX IF NOT EXISTS idx_tbx_ots_tecnico ON tbx_ot_status (tecnico);
        CREATE INDEX IF NOT EXISTS idx_tbx_ots_supervisor ON tbx_ot_status (supervisor);

        -- Historial append-only: snapshot de las diferencias en cada corrida.
        -- Habilita la reincidencia entre cargas (tecnico/material recurrente).
        CREATE TABLE IF NOT EXISTS tbx_comparison_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            comp_date TEXT NOT NULL,
            tbx_ot TEXT,
            si_ot TEXT,
            centro INTEGER,
            tecnico INTEGER,
            tecnico_nombre TEXT,
            supervisor TEXT,
            tipo_diferencia TEXT,
            material_codigo TEXT,
            material_desc TEXT,
            cant_tbx REAL,
            cant_si REAL,
            detalle TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_tbx_hist_run ON tbx_comparison_history (run_id);
        CREATE INDEX IF NOT EXISTS idx_tbx_hist_date ON tbx_comparison_history (comp_date);
        CREATE INDEX IF NOT EXISTS idx_tbx_hist_tecnico ON tbx_comparison_history (tecnico);
        CREATE INDEX IF NOT EXISTS idx_tbx_hist_material ON tbx_comparison_history (material_codigo);
        """
    )
    try:
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_audits_unique_sa_tech_date ON audits (COALESCE(sa_number, ''), technician_id, audit_date)"
        )
    except Exception:
        pass
    try:
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_qc_sessions_unique_sa_tech_date ON qc_sessions (COALESCE(sa_number, ''), technician_id, qc_date)"
        )
    except Exception:
        pass
    try:
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_service_sessions_unique_sa_tech_date ON service_sessions (COALESCE(sa_number, ''), technician_id, service_date)"
        )
    except Exception:
        pass
    # La comparativa ahora es acumulativa por OT: puede haber varias corridas por
    # fecha, asi que idx_tbx_runs_comp_date deja de ser unico.
    try:
        connection.execute("DROP INDEX IF EXISTS idx_tbx_runs_comp_date")
    except Exception:
        pass
    try:
        connection.execute("CREATE INDEX IF NOT EXISTS idx_tbx_runs_comp_date ON tbx_comparison_runs (comp_date)")
    except Exception:
        pass
    ensure_legacy_columns(connection)
    seed_demo_data(connection)
    ensure_mobile_unit_codes_normalized_sqlite(connection)
    ensure_vehicle_unit_numbers_normalized_sqlite(connection)
    _migrate_technicians_add_vehicle_id_sqlite(connection)
    _purge_tbx_devolucion_materials(connection)
    connection.commit()
    connection.close()


def init_db_postgres():
    import psycopg
    from psycopg.rows import dict_row

    connection = psycopg.connect(current_app.config["DATABASE_URL"], row_factory=dict_row)
    cursor = connection.cursor()
    _migrate_si_actividades_pk_postgres(connection, cursor)
    _migrate_si_ot_realizadas_add_estado_postgres(cursor)
    _migrate_si_ot_realizadas_add_cliente_postgres(cursor)
    _migrate_si_ot_equipos_postgres(cursor)
    _migrate_si_tecnicos_add_nombre_postgres(cursor)

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'auditor',
            is_active INTEGER NOT NULL DEFAULT 1,
            technician_id INTEGER,
            must_change_password INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS user_supervisor_scopes (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            user_id INTEGER NOT NULL REFERENCES users (id),
            supervisor_name TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(user_id, supervisor_name)
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS technician_badge_deliveries (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            technician_id INTEGER NOT NULL REFERENCES technicians (id),
            badge_share_token TEXT,
            initiated_by_user_id INTEGER REFERENCES users (id),
            client_phone TEXT,
            delivery_channel TEXT NOT NULL,
            share_confirmed_at TIMESTAMPTZ,
            share_cancelled_at TIMESTAMPTZ
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS technician_badge_views (
            id SERIAL PRIMARY KEY,
            viewed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            technician_id INTEGER REFERENCES technicians (id),
            badge_share_token TEXT,
            ip_hash TEXT,
            user_agent TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS technician_orders (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            technician_id INTEGER NOT NULL REFERENCES technicians (id),
            ot_number TEXT NOT NULL,
            client_name TEXT,
            client_address TEXT,
            client_phone TEXT,
            notes TEXT,
            badge_delivery_id INTEGER REFERENCES technician_badge_deliveries (id),
            photo_1_path TEXT,
            photo_2_path TEXT,
            photo_3_path TEXT,
            edoc_pdf_path TEXT,
            UNIQUE(technician_id, ot_number)
        );
        CREATE INDEX IF NOT EXISTS idx_technician_orders_ot_number ON technician_orders (ot_number);
        CREATE INDEX IF NOT EXISTS idx_technician_orders_technician_id ON technician_orders (technician_id);
        CREATE INDEX IF NOT EXISTS idx_technician_orders_created_at ON technician_orders (created_at);
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS technicians (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            employee_code TEXT NOT NULL UNIQUE,
            region TEXT NOT NULL,
            phone TEXT,
            commune TEXT,
            team TEXT,
            company_name TEXT,
            union_name TEXT,
            supervisor_name TEXT,
            center_name TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            supervisor_id INTEGER REFERENCES supervisors (id),
            blood_group TEXT,
            allergies TEXT,
            art_provider TEXT,
            emergency_number TEXT,
            profile_photo_path TEXT,
            badge_share_token TEXT UNIQUE,
            user_id INTEGER REFERENCES users (id),
            vehicle_id INTEGER REFERENCES vehicles(id)
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS vehicles (
            id SERIAL PRIMARY KEY,
            plate TEXT NOT NULL UNIQUE,
            brand TEXT NOT NULL,
            model TEXT NOT NULL,
            year INTEGER,
            status TEXT NOT NULL DEFAULT 'activo',
            unit_number TEXT,
            odometer_km INTEGER,
            assigned_employee_code TEXT,
            review_date TEXT,
            insurance_expiry TEXT,
            extinguisher_expiry TEXT,
            gnc_expiry TEXT,
            rto_expiry TEXT,
            botiquin_expiry TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS supervisors (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            name TEXT NOT NULL UNIQUE,
            region TEXT,
            phone TEXT,
            email TEXT,
            is_active INTEGER NOT NULL DEFAULT 1
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS mobile_units (
            id SERIAL PRIMARY KEY,
            mobile_code TEXT NOT NULL UNIQUE,
            technician_id INTEGER REFERENCES technicians (id),
            user_name TEXT,
            warehouse_description TEXT,
            warehouse_type TEXT,
            is_enabled INTEGER NOT NULL DEFAULT 1,
            notes TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS storage_locations (
            id SERIAL PRIMARY KEY,
            mobile_unit_id INTEGER NOT NULL REFERENCES mobile_units (id),
            center_name TEXT NOT NULL,
            warehouse_code TEXT NOT NULL,
            warehouse_name TEXT NOT NULL,
            warehouse_type TEXT,
            user_name TEXT,
            is_enabled INTEGER NOT NULL DEFAULT 1,
            UNIQUE(center_name, warehouse_code)
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS materials (
            id SERIAL PRIMARY KEY,
            material_code TEXT,
            material_name TEXT NOT NULL UNIQUE
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS material_stock (
            id SERIAL PRIMARY KEY,
            material_id INTEGER NOT NULL REFERENCES materials (id),
            mobile_unit_id INTEGER NOT NULL REFERENCES mobile_units (id),
            quantity DOUBLE PRECISION NOT NULL DEFAULT 0,
            UNIQUE(material_id, mobile_unit_id)
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS equipment_inventory (
            id SERIAL PRIMARY KEY,
            storage_location_id INTEGER REFERENCES storage_locations (id),
            mobile_unit_id INTEGER REFERENCES mobile_units (id),
            center_name TEXT NOT NULL,
            warehouse_code TEXT NOT NULL,
            warehouse_name TEXT NOT NULL,
            material_code TEXT NOT NULL,
            material_name TEXT NOT NULL,
            serial_number TEXT NOT NULL UNIQUE
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS import_batches (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            status TEXT NOT NULL DEFAULT 'completed',
            import_type TEXT NOT NULL,
            import_label TEXT NOT NULL,
            filename TEXT,
            file_sha256 TEXT,
            uploaded_by_user_id INTEGER REFERENCES users (id),
            uploaded_by_username TEXT,
            uploaded_by_role TEXT,
            row_count INTEGER NOT NULL DEFAULT 0,
            created_count INTEGER NOT NULL DEFAULT 0,
            updated_count INTEGER NOT NULL DEFAULT 0,
            skipped_rows_json TEXT,
            scope_json TEXT,
            can_rollback INTEGER NOT NULL DEFAULT 0,
            rolled_back_at TIMESTAMPTZ,
            rolled_back_by_user_id INTEGER REFERENCES users (id),
            error_message TEXT
        )
        """
    )
    cursor.execute("ALTER TABLE import_batches ADD COLUMN IF NOT EXISTS scope_json TEXT")

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS material_stock_import_backups (
            id SERIAL PRIMARY KEY,
            batch_id INTEGER NOT NULL REFERENCES import_batches (id) ON DELETE CASCADE,
            mobile_unit_id INTEGER NOT NULL REFERENCES mobile_units (id),
            material_id INTEGER NOT NULL REFERENCES materials (id),
            quantity DOUBLE PRECISION NOT NULL DEFAULT 0,
            UNIQUE(batch_id, mobile_unit_id, material_id)
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS equipment_inventory_import_backups (
            id SERIAL PRIMARY KEY,
            batch_id INTEGER NOT NULL REFERENCES import_batches (id) ON DELETE CASCADE,
            storage_location_id INTEGER REFERENCES storage_locations (id),
            mobile_unit_id INTEGER REFERENCES mobile_units (id),
            center_name TEXT NOT NULL,
            warehouse_code TEXT NOT NULL,
            warehouse_name TEXT NOT NULL,
            material_code TEXT NOT NULL,
            material_name TEXT NOT NULL,
            serial_number TEXT NOT NULL,
            UNIQUE(batch_id, serial_number)
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS audits (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            audit_date TEXT NOT NULL,
            auditor_name TEXT NOT NULL,
            sa_number TEXT,
            auditor_user_id INTEGER REFERENCES users (id),
            auditor_signature_path TEXT,
            technician_signature_path TEXT,
            technician_display_name TEXT,
            technician_employee_code TEXT,
            technician_company_snapshot TEXT,
            technician_supervisor_snapshot TEXT,
            technician_center_snapshot TEXT,
            location TEXT NOT NULL,
            address TEXT,
            installation_type TEXT NOT NULL,
            total_score DOUBLE PRECISION NOT NULL DEFAULT 0,
            result_status TEXT NOT NULL,
            record_scope TEXT NOT NULL DEFAULT 'oficial',
            audit_scope TEXT NOT NULL DEFAULT 'completa',
            general_notes TEXT,
            serialized_stock_status TEXT,
            serialized_stock_notes TEXT,
            material_stock_status TEXT,
            material_stock_notes TEXT,
            mobile_unit_id INTEGER REFERENCES mobile_units (id),
            technician_id INTEGER REFERENCES technicians (id),
            vehicle_id INTEGER NOT NULL REFERENCES vehicles (id)
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_items (
            id SERIAL PRIMARY KEY,
            audit_id INTEGER NOT NULL REFERENCES audits (id),
            section_key TEXT NOT NULL,
            section_title TEXT NOT NULL,
            item_key TEXT NOT NULL,
            item_label TEXT NOT NULL,
            status TEXT NOT NULL,
            is_critical INTEGER NOT NULL DEFAULT 0,
            non_compliance_reason TEXT,
            notes TEXT,
            photo_path TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_supply_requests (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            audit_id INTEGER NOT NULL REFERENCES audits (id),
            section_key TEXT NOT NULL,
            section_title TEXT NOT NULL,
            item_key TEXT NOT NULL,
            item_label TEXT NOT NULL,
            request_type TEXT NOT NULL,
            material_code TEXT NOT NULL,
            quantity INTEGER,
            notes TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_findings (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            audit_id INTEGER NOT NULL REFERENCES audits (id),
            audit_item_id INTEGER NOT NULL REFERENCES audit_items (id),
            technician_id INTEGER REFERENCES technicians (id),
            supervisor_name TEXT,
            owner_user_id INTEGER REFERENCES users (id),
            item_status TEXT NOT NULL,
            finding_status TEXT NOT NULL DEFAULT 'nuevo',
            priority TEXT NOT NULL DEFAULT 'media',
            response_notes TEXT,
            treatment_reason TEXT,
            treatment_note TEXT,
            treatment_next_step TEXT,
            treatment_commitment_date TEXT,
            evidence_path TEXT,
            closure_criteria TEXT,
            effectiveness_due_date TEXT,
            effectiveness_status TEXT,
            effectiveness_notes TEXT,
            effectiveness_verified_at TIMESTAMPTZ,
            effectiveness_verified_by_user_id INTEGER REFERENCES users (id),
            responded_by_user_id INTEGER REFERENCES users (id),
            responded_at TIMESTAMPTZ,
            resolved_at TIMESTAMPTZ,
            validated_by_user_id INTEGER REFERENCES users (id),
            validated_at TIMESTAMPTZ,
            validation_status TEXT,
            validation_notes TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_finding_events (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finding_id INTEGER NOT NULL REFERENCES audit_findings (id),
            actor_user_id INTEGER REFERENCES users (id),
            event_type TEXT NOT NULL,
            detail TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS tnps_responses (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            response_date TEXT NOT NULL,
            score INTEGER NOT NULL CHECK(score >= 0 AND score <= 10),
            booking_ease_score INTEGER,
            punctuality_score INTEGER,
            communication_clarity_score INTEGER,
            issue_resolved_first_visit INTEGER,
            router_optimal_location INTEGER,
            environment_clean_order INTEGER,
            speedtest_done INTEGER,
            comment TEXT,
            customer_name TEXT,
            technician_id INTEGER REFERENCES technicians (id),
            audit_id INTEGER REFERENCES audits (id),
            qc_session_id INTEGER
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS qc_sessions (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            qc_date TEXT NOT NULL,
            auditor_name TEXT NOT NULL,
            auditor_user_id INTEGER REFERENCES users (id),
            sa_number TEXT,
            technician_display_name TEXT,
            technician_employee_code TEXT,
            technician_company_snapshot TEXT,
            technician_supervisor_snapshot TEXT,
            technician_center_snapshot TEXT,
            technician_id INTEGER NOT NULL REFERENCES technicians (id),
            audit_id INTEGER REFERENCES audits (id),
            location TEXT NOT NULL,
            address TEXT,
            installation_type TEXT NOT NULL,
            total_score DOUBLE PRECISION NOT NULL DEFAULT 0,
            result_status TEXT NOT NULL,
            record_scope TEXT NOT NULL DEFAULT 'oficial',
            general_notes TEXT,
            photo_path TEXT,
            qc_live_installation INTEGER NOT NULL DEFAULT 0,
            installation_duration_minutes INTEGER,
            cable_type TEXT,
            cable_meters INTEGER
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS qc_items (
            id SERIAL PRIMARY KEY,
            qc_session_id INTEGER NOT NULL REFERENCES qc_sessions (id),
            section_key TEXT NOT NULL,
            section_title TEXT NOT NULL,
            item_key TEXT NOT NULL,
            item_label TEXT NOT NULL,
            status TEXT NOT NULL,
            is_critical INTEGER NOT NULL DEFAULT 0,
            non_compliance_reason TEXT,
            notes TEXT,
            photo_path TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS service_sessions (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            service_date TEXT NOT NULL,
            auditor_name TEXT NOT NULL,
            auditor_user_id INTEGER REFERENCES users (id),
            sa_number TEXT,
            technician_display_name TEXT,
            technician_employee_code TEXT,
            technician_company_snapshot TEXT,
            technician_supervisor_snapshot TEXT,
            technician_center_snapshot TEXT,
            technician_id INTEGER NOT NULL REFERENCES technicians (id),
            location TEXT NOT NULL,
            address TEXT,
            optical_expected_dbm DOUBLE PRECISION,
            optical_measured_dbm DOUBLE PRECISION,
            optical_delta_dbm DOUBLE PRECISION,
            total_score DOUBLE PRECISION NOT NULL DEFAULT 0,
            result_status TEXT NOT NULL,
            record_scope TEXT NOT NULL DEFAULT 'oficial',
            general_notes TEXT,
            photo_path TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS service_items (
            id SERIAL PRIMARY KEY,
            service_session_id INTEGER NOT NULL REFERENCES service_sessions (id),
            item_key TEXT NOT NULL,
            item_label TEXT NOT NULL,
            status TEXT NOT NULL,
            is_critical INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            photo_path TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS service_speedtests (
            id SERIAL PRIMARY KEY,
            service_session_id INTEGER NOT NULL REFERENCES service_sessions (id),
            space_key TEXT NOT NULL,
            space_label TEXT NOT NULL,
            download_mbps DOUBLE PRECISION,
            upload_mbps DOUBLE PRECISION,
            ping_ms DOUBLE PRECISION
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS center_weather_cache (
            id SERIAL PRIMARY KEY,
            center_name TEXT NOT NULL,
            region TEXT,
            weather_date DATE NOT NULL,
            raw_json TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(center_name, weather_date)
        )
        """
    )

    # ===== Tablas dedicadas: OT del Sistema Integral (Berardi) =====
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_ot_realizadas (
            id INTEGER PRIMARY KEY,
            n_ot TEXT NOT NULL UNIQUE,
            id_u INTEGER,
            direccion TEXT,
            n_cliente BIGINT,
            cliente_nombre TEXT,
            cliente_dni TEXT,
            cliente_tel TEXT,
            sect_op TEXT,
            fecha_tec TIMESTAMPTZ,
            tecA INTEGER,
            tecB INTEGER,
            punt_tecA DOUBLE PRECISION,
            punt_tecB DOUBLE PRECISION,
            observacion TEXT,
            "Firma_TecA" TEXT,
            "Fecha_Carga" TIMESTAMPTZ,
            "Centro" INTEGER,
            "Empresa" INTEGER,
            "Sindicato" INTEGER,
            "Contingencia" INTEGER DEFAULT 0,
            estado_id INTEGER,
            estado_real TEXT,
            cod_res TEXT,
            tipo_trabajo TEXT,
            nodo TEXT,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    try:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_realizadas_fecha_tec ON si_ot_realizadas (fecha_tec)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_realizadas_fecha_carga ON si_ot_realizadas (\"Fecha_Carga\")")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_realizadas_centro ON si_ot_realizadas (\"Centro\")")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_realizadas_estado ON si_ot_realizadas (estado_id)")
    except Exception:
        pass

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_ot_actividades (
            id INTEGER PRIMARY KEY,
            id_ot INTEGER NOT NULL,
            cantidad INTEGER,
            actividad_id INTEGER
        )
        """
    )
    try:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_actividades_id_ot ON si_ot_actividades (id_ot)")
    except Exception:
        pass

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_ot_materiales (
            id INTEGER PRIMARY KEY,
            id_ot INTEGER NOT NULL,
            material INTEGER,
            cantidad BIGINT
        )
        """
    )
    try:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_materiales_id_ot ON si_ot_materiales (id_ot)")
    except Exception:
        pass
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_ot_equipos (
            id INTEGER PRIMARY KEY,
            id_ot INTEGER NOT NULL,
            serial TEXT NOT NULL,
            operacion TEXT,
            material INTEGER
        )
        """
    )
    try:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_equipos_id_ot ON si_ot_equipos (id_ot)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_equipos_serial ON si_ot_equipos (serial)")
    except Exception:
        pass

    # OT creadas en el SI que nunca se cargaron en OtRealizadas (no realizadas).
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_ot_no_realizadas (
            n_ot TEXT PRIMARY KEY,
            wfx_id INTEGER,
            estado TEXT,
            tipo_trabajo TEXT,
            cod_res TEXT,
            nodo TEXT,
            id_u INTEGER,
            nombre TEXT,
            n_cli TEXT,
            dni TEXT,
            tel TEXT,
            dir_original TEXT,
            direccion TEXT,
            motivo TEXT,
            categoria TEXT,
            fecha TEXT,
            ultimo_movimiento TEXT,
            "Centro" INTEGER,
            "Empresa" INTEGER,
            "Sindicato" INTEGER,
            resuelta INTEGER DEFAULT 0,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    try:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_no_realizadas_categoria ON si_ot_no_realizadas (categoria)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_no_realizadas_fecha ON si_ot_no_realizadas (fecha)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_no_realizadas_centro ON si_ot_no_realizadas (\"Centro\")")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_si_ot_no_realizadas_wfx ON si_ot_no_realizadas (wfx_id)")
    except Exception:
        pass

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_materiales (
            id_material INTEGER PRIMARY KEY,
            descri TEXT,
            id_tipo INTEGER,
            "B_Min" BIGINT,
            "B_Max" BIGINT,
            "M_Max" BIGINT,
            "M_Min" BIGINT,
            habilitado INTEGER DEFAULT 1,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_tecnicos (
            n_tec INTEGER PRIMARY KEY,
            dni INTEGER,
            coord INTEGER,
            sup INTEGER,
            "Centro" INTEGER,
            nombre TEXT,
            apellido TEXT,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_empresas (
            "Id_Empresa" INTEGER PRIMARY KEY,
            "Codigo" TEXT,
            "cuit" TEXT,
            "RazonSocial" TEXT,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_sindicatos (
            "Id_Sindicato" INTEGER PRIMARY KEY,
            "descripcion" TEXT,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_centros (
            "Id_Centro" INTEGER PRIMARY KEY,
            "Codigo" TEXT,
            "Id_Provincia" INTEGER,
            "Descripcion" TEXT,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_proveedores (
            id INTEGER PRIMARY KEY,
            descri TEXT,
            "Codigo" TEXT,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_actividades (
            "Id" INTEGER PRIMARY KEY,
            id_actividad INTEGER,
            id_cable INTEGER,
            descri TEXT,
            puntaje DOUBLE PRECISION,
            id_tipo INTEGER,
            "Ins_Eqp" INTEGER DEFAULT 0,
            "Rec_Eqp" INTEGER DEFAULT 0,
            "Habilitado" INTEGER DEFAULT 1,
            "Sindicato_id" INTEGER,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS si_tipo_ot_estados (
            "Id" INTEGER PRIMARY KEY,
            descri TEXT,
            descripcion TEXT,
            synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    # ===== Comparativa de descarga de materiales TBX vs Sistema Integral =====
    # Solo se persiste el RESULTADO de la comparativa (no el archivo XLSX).
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS tbx_comparison_runs (
            id SERIAL PRIMARY KEY,
            comp_date TEXT NOT NULL,
            source_filename TEXT,
            uploaded_by_user INTEGER,
            uploaded_by_name TEXT,
            total_ots INTEGER DEFAULT 0,
            mismatch_ots INTEGER DEFAULT 0,
            total_items INTEGER DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    try:
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tbx_runs_comp_date ON tbx_comparison_runs (comp_date)")
    except Exception:
        pass
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS tbx_comparison_items (
            id SERIAL PRIMARY KEY,
            run_id INTEGER NOT NULL,
            comp_date TEXT NOT NULL,
            tbx_ot TEXT,
            si_ot TEXT,
            si_ot_id INTEGER,
            centro INTEGER,
            centro_desc TEXT,
            tecnico INTEGER,
            tecnico_nombre TEXT,
            supervisor TEXT,
            tipo_material TEXT,
            tipo_diferencia TEXT,
            material_codigo TEXT,
            material_desc TEXT,
            serial TEXT,
            cant_tbx DOUBLE PRECISION,
            cant_si DOUBLE PRECISION,
            detalle TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    for _tbx_index_sql in (
        "CREATE INDEX IF NOT EXISTS idx_tbx_items_run ON tbx_comparison_items (run_id)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_items_comp_date ON tbx_comparison_items (comp_date)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_items_ot ON tbx_comparison_items (tbx_ot)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_items_tecnico ON tbx_comparison_items (tecnico)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_items_centro ON tbx_comparison_items (centro)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_items_tipo ON tbx_comparison_items (tipo_diferencia)",
    ):
        try:
            cursor.execute(_tbx_index_sql)
        except Exception:
            pass

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS tbx_ot_materials (
            id SERIAL PRIMARY KEY,
            tbx_ot TEXT NOT NULL,
            material_codigo TEXT NOT NULL,
            descripcion TEXT,
            cantidad DOUBLE PRECISION,
            source_comp_date TEXT NOT NULL,
            source_filename TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    for _tbx_otm_sql in (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tbx_otm_unique ON tbx_ot_materials (tbx_ot, source_comp_date, material_codigo)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_otm_ot ON tbx_ot_materials (tbx_ot)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_otm_date ON tbx_ot_materials (source_comp_date)",
    ):
        try:
            cursor.execute(_tbx_otm_sql)
        except Exception:
            connection.rollback()
    # La comparativa ahora es acumulativa por OT: puede haber varias corridas por
    # fecha, asi que idx_tbx_runs_comp_date deja de ser unico.
    try:
        cursor.execute("DROP INDEX IF EXISTS idx_tbx_runs_comp_date")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tbx_runs_comp_date ON tbx_comparison_runs (comp_date)")
        connection.commit()
    except Exception:
        connection.rollback()

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS tbx_fm_operators (
            operator_code TEXT PRIMARY KEY,
            technician_name TEXT,
            source_filename TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS tbx_fm_unmapped_operators (
            operator_code TEXT PRIMARY KEY,
            seen_count INTEGER NOT NULL DEFAULT 0,
            last_comp_date TEXT,
            last_filename TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS tbx_ot_status (
            id SERIAL PRIMARY KEY,
            tbx_ot TEXT NOT NULL,
            si_ot TEXT,
            si_ot_id INTEGER,
            centro INTEGER,
            centro_desc TEXT,
            tecnico INTEGER,
            tecnico_nombre TEXT,
            supervisor TEXT,
            tiene_dif INTEGER DEFAULT 0,
            dif_count INTEGER DEFAULT 0,
            last_comp_date TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    for _tbx_ots_sql in (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tbx_ots_ot ON tbx_ot_status (tbx_ot)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_ots_tecnico ON tbx_ot_status (tecnico)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_ots_supervisor ON tbx_ot_status (supervisor)",
    ):
        try:
            cursor.execute(_tbx_ots_sql)
        except Exception:
            connection.rollback()

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS tbx_comparison_history (
            id SERIAL PRIMARY KEY,
            run_id INTEGER NOT NULL,
            comp_date TEXT NOT NULL,
            tbx_ot TEXT,
            si_ot TEXT,
            centro INTEGER,
            tecnico INTEGER,
            tecnico_nombre TEXT,
            supervisor TEXT,
            tipo_diferencia TEXT,
            material_codigo TEXT,
            material_desc TEXT,
            cant_tbx DOUBLE PRECISION,
            cant_si DOUBLE PRECISION,
            detalle TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    for _tbx_hist_sql in (
        "CREATE INDEX IF NOT EXISTS idx_tbx_hist_run ON tbx_comparison_history (run_id)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_hist_date ON tbx_comparison_history (comp_date)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_hist_tecnico ON tbx_comparison_history (tecnico)",
        "CREATE INDEX IF NOT EXISTS idx_tbx_hist_material ON tbx_comparison_history (material_codigo)",
    ):
        try:
            cursor.execute(_tbx_hist_sql)
        except Exception:
            connection.rollback()

    ensure_technicians_columns_postgres(cursor)
    cursor.execute(
        """
        INSERT INTO supervisors (name, is_active)
        SELECT DISTINCT supervisor_name, 1
        FROM technicians
        WHERE supervisor_name IS NOT NULL AND TRIM(supervisor_name) != ''
        ON CONFLICT (name) DO NOTHING
        """
    )
    cursor.execute(
        """
        UPDATE technicians
        SET supervisor_id = (
            SELECT id FROM supervisors WHERE supervisors.name = technicians.supervisor_name
        )
        WHERE supervisor_id IS NULL AND supervisor_name IS NOT NULL AND TRIM(supervisor_name) != ''
        """
    )
    ensure_audits_columns_postgres(cursor)
    ensure_audit_findings_columns_postgres(cursor)
    ensure_tnps_columns_postgres(cursor)
    ensure_qc_columns_postgres(cursor)
    ensure_badge_deliveries_columns_postgres(cursor)
    ensure_technician_orders_postgres(cursor)
    ensure_users_columns_postgres(cursor)
    ensure_all_columns_postgres(cursor)
    ensure_mobile_unit_codes_normalized_postgres(cursor)
    ensure_vehicle_unit_numbers_normalized_postgres(cursor)
    # Persistir toda la DDL y migraciones anteriores ANTES de los indices opcionales.
    # Si un CREATE UNIQUE INDEX falla (p.ej. datos duplicados en produccion) la
    # transaccion de psycopg queda abortada y el commit final de abajo hace ROLLBACK
    # de todo, borrando tambien las tablas si_* recien creadas.
    connection.commit()
    try:
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_audits_unique_sa_tech_date ON audits (COALESCE(sa_number, ''), technician_id, audit_date)"
        )
    except Exception:
        connection.rollback()
    try:
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_qc_sessions_unique_sa_tech_date ON qc_sessions (COALESCE(sa_number, ''), technician_id, qc_date)"
        )
    except Exception:
        connection.rollback()
    try:
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_service_sessions_unique_sa_tech_date ON service_sessions (COALESCE(sa_number, ''), technician_id, service_date)"
        )
    except Exception:
        connection.rollback()

    # Indices de apoyo para los paneles de desempeno/cobertura: agregan sobre
    # audits / audit_items / audit_findings / qc_sessions y, sin ellos, PostgreSQL
    # hace escaneos secuenciales que hacen que esas paginas tarden varios segundos.
    for _statement in (
        "CREATE INDEX IF NOT EXISTS idx_audits_technician_id ON audits (technician_id)",
        "CREATE INDEX IF NOT EXISTS idx_audits_auditor_user_id ON audits (auditor_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_audits_scope_date ON audits (record_scope, audit_date)",
        "CREATE INDEX IF NOT EXISTS idx_audit_items_audit_id ON audit_items (audit_id)",
        "CREATE INDEX IF NOT EXISTS idx_audit_findings_audit_id ON audit_findings (audit_id)",
        "CREATE INDEX IF NOT EXISTS idx_qc_sessions_technician_id ON qc_sessions (technician_id)",
    ):
        try:
            cursor.execute(_statement)
            connection.commit()
        except Exception:
            connection.rollback()

    _migrate_technicians_add_vehicle_id_postgres(connection, cursor)
    _purge_tbx_devolucion_materials(connection)
    connection.commit()
    connection.close()


# =========================================================================
# Sistema Integral (Berardi) - UPSERT de OT y catálogos
# =========================================================================

def _si_bool(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return 1
    if normalized in {"0", "false", "no", "n", "off"}:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _si_upsert_ot(ot):
    """Inserta o actualiza una OT en si_ot_realizadas por n_ot.
    Retorna el id interno de la OT (campo 'id' del SI)."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"
    now = datetime.now(timezone.utc).isoformat()

    ot_id = ot.get("id")
    n_ot = ot.get("n_ot")
    if not n_ot:
        return None

    # Si no viene id, buscamos el existente por n_ot para preservar actividades/materiales
    if ot_id is None:
        row = db.execute(
            f"SELECT id FROM si_ot_realizadas WHERE n_ot = {placeholder}",
            (n_ot,),
        ).fetchone()
        ot_id = row["id"] if row else None

    if is_postgres():
        sql = """
            INSERT INTO si_ot_realizadas
                (id, n_ot, id_u, direccion, n_cliente, cliente_nombre, cliente_dni, cliente_tel, sect_op, fecha_tec,
                 tecA, tecB, punt_tecA, punt_tecB, observacion, "Firma_TecA",
                 "Fecha_Carga", "Centro", "Empresa", "Sindicato", "Contingencia",
                 estado_id, estado_real, cod_res, tipo_trabajo, nodo, synced_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (n_ot) DO UPDATE SET
                id = EXCLUDED.id,
                id_u = EXCLUDED.id_u,
                direccion = EXCLUDED.direccion,
                n_cliente = EXCLUDED.n_cliente,
                cliente_nombre = EXCLUDED.cliente_nombre,
                cliente_dni = EXCLUDED.cliente_dni,
                cliente_tel = EXCLUDED.cliente_tel,
                sect_op = EXCLUDED.sect_op,
                fecha_tec = EXCLUDED.fecha_tec,
                tecA = EXCLUDED.tecA,
                tecB = EXCLUDED.tecB,
                punt_tecA = EXCLUDED.punt_tecA,
                punt_tecB = EXCLUDED.punt_tecB,
                observacion = EXCLUDED.observacion,
                "Firma_TecA" = EXCLUDED."Firma_TecA",
                "Fecha_Carga" = EXCLUDED."Fecha_Carga",
                "Centro" = EXCLUDED."Centro",
                "Empresa" = EXCLUDED."Empresa",
                "Sindicato" = EXCLUDED."Sindicato",
                "Contingencia" = EXCLUDED."Contingencia",
                estado_id = EXCLUDED.estado_id,
                estado_real = EXCLUDED.estado_real,
                cod_res = EXCLUDED.cod_res,
                tipo_trabajo = EXCLUDED.tipo_trabajo,
                nodo = EXCLUDED.nodo,
                synced_at = EXCLUDED.synced_at
        """
    else:
        sql = """
            INSERT OR REPLACE INTO si_ot_realizadas
                (id, n_ot, id_u, direccion, n_cliente, cliente_nombre, cliente_dni, cliente_tel, sect_op, fecha_tec,
                 tecA, tecB, punt_tecA, punt_tecB, observacion, Firma_TecA,
                 Fecha_Carga, Centro, Empresa, Sindicato, Contingencia,
                 estado_id, estado_real, cod_res, tipo_trabajo, nodo, synced_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """

    params = (
        ot_id,
        n_ot,
        ot.get("id_u"),
        ot.get("direccion"),
        ot.get("n_cliente"),
        ot.get("cliente_nombre"),
        ot.get("cliente_dni"),
        ot.get("cliente_tel"),
        ot.get("sect_op"),
        ot.get("fecha_tec"),
        ot.get("tecA"),
        ot.get("tecB"),
        ot.get("punt_tecA"),
        ot.get("punt_tecB"),
        ot.get("observacion"),
        ot.get("Firma_TecA"),
        ot.get("Fecha_Carga"),
        ot.get("Centro"),
        ot.get("Empresa"),
        ot.get("Sindicato"),
        _si_bool(ot.get("Contingencia")),
        ot.get("estado_id"),
        ot.get("estado_real"),
        ot.get("cod_res"),
        ot.get("tipo_trabajo"),
        ot.get("nodo"),
        now,
    )
    db.execute(sql, params)
    return ot_id


def _si_replace_children(ot_id, actividades, materiales, equipos=None):
    """Borra y reinserta actividades, materiales y equipos de una OT por id_ot."""
    if ot_id is None:
        return 0, 0, 0
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"

    db.execute(f"DELETE FROM si_ot_actividades WHERE id_ot = {placeholder}", (ot_id,))
    db.execute(f"DELETE FROM si_ot_materiales WHERE id_ot = {placeholder}", (ot_id,))
    db.execute(f"DELETE FROM si_ot_equipos WHERE id_ot = {placeholder}", (ot_id,))

    act_count = 0
    for a in (actividades or []):
        if is_postgres():
            sql = """
                INSERT INTO si_ot_actividades (id, id_ot, cantidad, actividad_id)
                VALUES (%s,%s,%s,%s)
                ON CONFLICT (id) DO UPDATE SET
                    id_ot = EXCLUDED.id_ot,
                    cantidad = EXCLUDED.cantidad,
                    actividad_id = EXCLUDED.actividad_id
            """
        else:
            sql = """
                INSERT OR REPLACE INTO si_ot_actividades (id, id_ot, cantidad, actividad_id)
                VALUES (?,?,?,?)
            """
        db.execute(sql, (a.get("id"), ot_id, a.get("cantidad"), a.get("actividad_id")))
        act_count += 1

    mat_count = 0
    for m in (materiales or []):
        if is_postgres():
            sql = """
                INSERT INTO si_ot_materiales (id, id_ot, material, cantidad)
                VALUES (%s,%s,%s,%s)
                ON CONFLICT (id) DO UPDATE SET
                    id_ot = EXCLUDED.id_ot,
                    material = EXCLUDED.material,
                    cantidad = EXCLUDED.cantidad
            """
        else:
            sql = """
                INSERT OR REPLACE INTO si_ot_materiales (id, id_ot, material, cantidad)
                VALUES (?,?,?,?)
            """
        db.execute(sql, (m.get("id"), ot_id, m.get("material"), m.get("cantidad")))
        mat_count += 1

    eq_count = 0
    for e in (equipos or []):
        if is_postgres():
            sql = """
                INSERT INTO si_ot_equipos (id, id_ot, serial, operacion, material)
                VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO UPDATE SET
                    id_ot = EXCLUDED.id_ot,
                    serial = EXCLUDED.serial,
                    operacion = EXCLUDED.operacion,
                    material = EXCLUDED.material
            """
        else:
            sql = """
                INSERT OR REPLACE INTO si_ot_equipos (id, id_ot, serial, operacion, material)
                VALUES (?,?,?,?,?)
            """
        db.execute(sql, (e.get("id"), ot_id, e.get("serial"), e.get("operacion"), e.get("material")))
        eq_count += 1

    return act_count, mat_count, eq_count


def _si_upsert_catalog(catalog_name, rows, columns, pk_column):
    """Upsert genérico para catálogos."""
    if not rows:
        return 0
    db = get_db()
    count = 0
    for row in rows:
        # Postgres no castea bool -> integer en columnas INTEGER (SQLite si los
        # guarda como 0/1). Los flags de catalogo (habilitado, Ins_Eqp, ...) llegan
        # como true/false desde la extension: los convertimos a int.
        values = [int(v) if isinstance(v, bool) else v for v in (row.get(col) for col in columns)]
        placeholders = ", ".join(["%s" if is_postgres() else "?"] * len(columns))
        col_list = ", ".join(columns)

        if is_postgres():
            col_list = ", ".join([f'"{c}"' for c in columns])
            set_clause = ", ".join([f'"{c}" = EXCLUDED."{c}"' for c in columns if c != pk_column])
            sql = f'INSERT INTO {catalog_name} ({col_list}) VALUES ({placeholders}) ON CONFLICT ("{pk_column}") DO UPDATE SET {set_clause}'
        else:
            col_list = ", ".join(columns)
            sql = f"INSERT OR REPLACE INTO {catalog_name} ({col_list}) VALUES ({placeholders})"

        db.execute(sql, values)
        count += 1
    return count


def _si_upsert_catalog_isolated(catalog_name, rows, columns, pk_column):
    """Upsert de un catalogo aislado en un savepoint.

    Sin savepoint, un fallo en cualquier catalogo deja la transaccion de Postgres
    abortada y los catalogos siguientes fallan en cascada con "current transaction
    is aborted", aunque sus datos esten bien.
    """
    if not rows:
        return 0, None
    db = get_db()
    db.execute("SAVEPOINT si_catalog")
    try:
        count = _si_upsert_catalog(catalog_name, rows, columns, pk_column)
    except Exception as exc:
        try:
            db.execute("ROLLBACK TO SAVEPOINT si_catalog")
        except Exception:
            pass
        return 0, str(exc)
    db.execute("RELEASE SAVEPOINT si_catalog")
    return count, None


_SI_TECNICOS_COLUMNS = ("n_tec", "dni", "coord", "sup", "Centro", "nombre", "apellido")


def upsert_si_tecnicos_catalog(rows):
    """Refresca el catalogo `si_tecnicos` con los tecnicos traidos del SI.

    Lo usa el pull de stock para mantener al dia el catalogo de tecnicos
    (nombre, centro, supervisor) sin depender de un push externo con
    `include_catalogs`. Devuelve (insertados, error).
    """
    count, err = _si_upsert_catalog_isolated(
        "si_tecnicos", rows or [], list(_SI_TECNICOS_COLUMNS), "n_tec"
    )
    if count:
        get_db().commit()
    return count, err


def upsert_si_ot_batch(payload):
    """Procesa un lote de OT + catálogos provenientes del Sistema Integral.

    payload (dict) puede contener:
      - "ots": lista de OT, cada una con sus campos y opcionalmente
               "actividades" y "materiales" embebidos, O bien
               "actividades" y "materiales" pueden venir como listas paralelas
               dentro de cada OT.
      - "catalogos": dict con claves: materiales, tecnicos, centros,
                     proveedores, actividades, tipo_ot_estados.

    Retorna dict con conteos.
    """
    ots = payload.get("ots") or []
    catalogos = payload.get("catalogos") or {}

    ot_count = 0
    act_count = 0
    mat_count = 0
    eq_count = 0
    errors = []

    for ot in ots:
        try:
            ot_id = _si_upsert_ot(ot)
            if ot_id is not None:
                a, m, e = _si_replace_children(
                    ot_id,
                    ot.get("actividades"),
                    ot.get("materiales"),
                    ot.get("equipos"),
                )
                act_count += a
                mat_count += m
                eq_count += e
            ot_count += 1
        except Exception as exc:
            errors.append({"n_ot": ot.get("n_ot"), "error": str(exc)})

    catalog_counts = {}
    for key, table, columns, pk in (
        ("materiales", "si_materiales",
         ["id_material", "descri", "id_tipo", "B_Min", "B_Max", "M_Max", "M_Min", "habilitado"], "id_material"),
        ("tecnicos", "si_tecnicos",
         ["n_tec", "dni", "coord", "sup", "Centro", "nombre", "apellido"], "n_tec"),
        ("empresas", "si_empresas",
         ["Id_Empresa", "Codigo", "cuit", "RazonSocial"], "Id_Empresa"),
        ("sindicatos", "si_sindicatos",
         ["Id_Sindicato", "descripcion"], "Id_Sindicato"),
        ("centros", "si_centros",
         ["Id_Centro", "Codigo", "Id_Provincia", "Descripcion"], "Id_Centro"),
        ("proveedores", "si_proveedores",
         ["id", "descri", "Codigo"], "id"),
        ("actividades", "si_actividades",
         ["Id", "id_actividad", "id_cable", "descri", "puntaje", "id_tipo",
          "Ins_Eqp", "Rec_Eqp", "Habilitado", "Sindicato_id"], "Id"),
        ("tipo_ot_estados", "si_tipo_ot_estados",
         ["Id", "descri", "descripcion"], "Id"),
    ):
        count, err = _si_upsert_catalog_isolated(table, catalogos.get(key) or [], columns, pk)
        catalog_counts[key] = count
        if err:
            errors.append({"catalogo": key, "error": err})

    get_db().commit()

    return {
        "ok": True,
        "ots": ot_count,
        "actividades": act_count,
        "materiales": mat_count,
        "equipos": eq_count,
        "catalogos": catalog_counts,
        "errors": errors,
    }


_SI_NO_REALIZADAS_COLUMNS = (
    "n_ot", "wfx_id", "estado", "tipo_trabajo", "cod_res", "nodo", "id_u",
    "nombre", "n_cli", "dni", "tel", "dir_original", "direccion", "motivo",
    "categoria", "fecha", "ultimo_movimiento", "Centro", "Empresa", "Sindicato",
    "resuelta", "synced_at",
)


def _si_upsert_no_realizada(row):
    """Inserta o actualiza una OT no realizada (PK n_ot)."""
    db = get_db()
    now = datetime.now(timezone.utc).isoformat()
    n_ot = row.get("n_ot")
    if not n_ot:
        return False

    values = [
        n_ot,
        row.get("wfx_id"),
        row.get("estado"),
        row.get("tipo_trabajo"),
        row.get("cod_res"),
        row.get("nodo"),
        row.get("id_u"),
        row.get("nombre"),
        row.get("n_cli"),
        row.get("dni"),
        row.get("tel"),
        row.get("dir_original"),
        row.get("direccion"),
        row.get("motivo"),
        row.get("categoria"),
        row.get("fecha"),
        row.get("ultimo_movimiento"),
        row.get("Centro"),
        row.get("Empresa"),
        row.get("Sindicato"),
        0,
        now,
    ]

    if is_postgres():
        columns = ", ".join(f'"{col}"' for col in _SI_NO_REALIZADAS_COLUMNS)
        placeholders = ", ".join(["%s"] * len(_SI_NO_REALIZADAS_COLUMNS))
        set_clause = ", ".join(
            f'"{col}" = EXCLUDED."{col}"' for col in _SI_NO_REALIZADAS_COLUMNS if col != "n_ot"
        )
        sql = (
            f"INSERT INTO si_ot_no_realizadas ({columns}) VALUES ({placeholders}) "
            f'ON CONFLICT ("n_ot") DO UPDATE SET {set_clause}'
        )
    else:
        columns = ", ".join(_SI_NO_REALIZADAS_COLUMNS)
        placeholders = ", ".join(["?"] * len(_SI_NO_REALIZADAS_COLUMNS))
        sql = f"INSERT OR REPLACE INTO si_ot_no_realizadas ({columns}) VALUES ({placeholders})"

    db.execute(sql, tuple(values))
    return True


def mark_si_ot_no_realizadas_resueltas():
    """Marca las no realizadas que luego sí aparecieron en si_ot_realizadas."""
    db = get_db()
    try:
        cursor = db.execute(
            "UPDATE si_ot_no_realizadas SET resuelta = 1 "
            "WHERE resuelta = 0 AND n_ot IN (SELECT n_ot FROM si_ot_realizadas)"
        )
    except Exception:
        return 0
    db.commit()
    return int(getattr(cursor, "rowcount", 0) or 0)


def upsert_si_ot_no_realizadas_batch(rows):
    """UPSERT de un lote de OT no realizadas provenientes del SI."""
    count = 0
    errors = []
    for row in rows or []:
        try:
            if _si_upsert_no_realizada(row):
                count += 1
        except Exception as exc:
            errors.append({"n_ot": row.get("n_ot"), "error": str(exc)})
    get_db().commit()
    return {"ok": not errors, "no_realizadas": count, "errors": errors}


def fetch_si_ot_no_realizadas_stats():
    """Conteo de OT no realizadas (por defecto solo las que siguen sin realizarse)."""
    db = get_db()
    stats = {"total": 0, "resueltas": 0}
    try:
        row = db.execute(
            "SELECT COUNT(*) AS c FROM si_ot_no_realizadas WHERE resuelta = 0"
        ).fetchone()
        stats["total"] = row["c"] if isinstance(row, dict) else row[0]
    except Exception:
        return stats
    try:
        row = db.execute(
            "SELECT COUNT(*) AS c FROM si_ot_no_realizadas WHERE resuelta = 1"
        ).fetchone()
        stats["resueltas"] = row["c"] if isinstance(row, dict) else row[0]
    except Exception:
        pass
    try:
        rows = db.execute(
            "SELECT categoria, COUNT(*) AS c FROM si_ot_no_realizadas "
            "WHERE resuelta = 0 GROUP BY categoria"
        ).fetchall()
        for r in rows:
            data = dict(r) if isinstance(r, dict) else {"categoria": r[0], "c": r[1]}
            stats[data.get("categoria") or "sin_categoria"] = data.get("c") or 0
    except Exception:
        pass
    return stats


def fetch_si_ot_no_realizadas_list(q=None, n_ot=None, categoria=None, motivo=None,
                                   centro=None, estado=None, fecha_desde=None,
                                   fecha_hasta=None, incluir_resueltas=False,
                                   solo_resueltas=False,
                                   page=1, per_page=50):
    """Lista paginada de OT no realizadas del Sistema Integral."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"

    where = []
    params = []

    if solo_resueltas:
        where.append("o.resuelta = 1")
    elif not incluir_resueltas:
        where.append("o.resuelta = 0")

    if q:
        where.append(
            f'(o.direccion LIKE {placeholder} OR o.dir_original LIKE {placeholder} '
            f'OR o.motivo LIKE {placeholder} OR o.n_ot LIKE {placeholder} '
            f'OR o.nombre LIKE {placeholder} OR o.n_cli LIKE {placeholder})'
        )
        like = f"%{q}%"
        params.extend([like] * 6)

    if n_ot:
        where.append(f"o.n_ot LIKE {placeholder}")
        params.append(f"%{n_ot}%")

    if categoria:
        where.append(f"o.categoria = {placeholder}")
        params.append(categoria)

    if motivo:
        where.append(f"(o.motivo LIKE {placeholder} OR o.dir_original LIKE {placeholder})")
        params.extend([f"%{motivo}%", f"%{motivo}%"])

    if estado:
        where.append(f"o.estado = {placeholder}")
        params.append(estado)

    if centro:
        centro_raw = str(centro).strip()
        if centro_raw.isdigit():
            where.append(
                f'(CAST(o."Centro" AS TEXT) = {placeholder} OR CAST(c."Codigo" AS TEXT) = {placeholder})'
            )
            params.extend([centro_raw, centro_raw])
        else:
            like_centro = f"%{centro_raw.lower()}%"
            where.append(
                f"(LOWER(TRIM(COALESCE(c.\"Descripcion\", ''))) LIKE {placeholder} "
                f'OR LOWER(TRIM(CAST(c."Codigo" AS TEXT))) LIKE {placeholder})'
            )
            params.extend([like_centro, like_centro])

    if fecha_desde:
        where.append(f"o.fecha >= {placeholder}")
        params.append(fecha_desde)

    if fecha_hasta:
        where.append(f"o.fecha <= {placeholder}")
        params.append(fecha_hasta + " 23:59:59")

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    from_sql = (
        " FROM si_ot_no_realizadas o "
        'LEFT JOIN si_centros c ON c."Id_Centro" = o."Centro" '
        'LEFT JOIN si_empresas e ON e."Id_Empresa" = o."Empresa" '
        'LEFT JOIN si_sindicatos s ON s."Id_Sindicato" = o."Sindicato"'
    )

    row = db.execute(f"SELECT COUNT(*) AS c{from_sql}{where_sql}", params).fetchone()
    total = row["c"] if isinstance(row, dict) else row[0]

    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page

    select_sql = (
        "SELECT o.n_ot, o.wfx_id, o.estado, o.tipo_trabajo, o.cod_res, o.nodo, "
        "o.id_u, o.nombre, o.n_cli, o.dni, o.tel, o.dir_original, o.direccion, "
        "o.motivo, o.categoria, o.fecha, o.ultimo_movimiento, "
        'o."Centro" AS centro, o."Empresa" AS empresa, o."Sindicato" AS sindicato, '
        "o.resuelta, o.synced_at, "
        'c."Descripcion" AS centro_desc, '
        'e."RazonSocial" AS empresa_desc, '
        's."descripcion" AS sindicato_desc '
        f"{from_sql}{where_sql} "
        "ORDER BY o.fecha DESC, o.n_ot DESC "
        f"LIMIT {placeholder} OFFSET {placeholder}"
    )
    rows = db.execute(select_sql, params + [per_page, offset]).fetchall()

    result = []
    for r in rows:
        result.append(dict(r) if isinstance(r, dict) else {
            "n_ot": r[0], "wfx_id": r[1], "estado": r[2], "tipo_trabajo": r[3],
            "cod_res": r[4], "nodo": r[5], "id_u": r[6], "nombre": r[7],
            "n_cli": r[8], "dni": r[9], "tel": r[10], "dir_original": r[11],
            "direccion": r[12], "motivo": r[13], "categoria": r[14], "fecha": r[15],
            "ultimo_movimiento": r[16], "centro": r[17], "empresa": r[18],
            "sindicato": r[19], "resuelta": r[20], "synced_at": r[21],
            "centro_desc": r[22], "empresa_desc": r[23], "sindicato_desc": r[24],
        })

    return {
        "rows": result,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


def fetch_si_ot_no_realizada_detail(n_ot):
    """Devuelve el detalle de una OT no realizada y, si existe, su realizada asociada."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"

    row = db.execute(
        f"SELECT o.n_ot, o.wfx_id, o.estado, o.tipo_trabajo, o.cod_res, o.nodo, "
        f"o.id_u, o.nombre, o.n_cli, o.dni, o.tel, o.dir_original, o.direccion, "
        f"o.motivo, o.categoria, o.fecha, o.ultimo_movimiento, "
        f'o."Centro" AS centro, o."Empresa" AS empresa, o."Sindicato" AS sindicato, '
        f"o.resuelta, o.synced_at, "
        f'c."Descripcion" AS centro_desc, '
        f'e."RazonSocial" AS empresa_desc, '
        f's."descripcion" AS sindicato_desc, '
        f"r.id AS realizada_id, r.estado_real AS realizada_estado, "
        f'r."Fecha_Carga" AS realizada_fecha_carga '
        f"FROM si_ot_no_realizadas o "
        f'LEFT JOIN si_centros c ON c."Id_Centro" = o."Centro" '
        f'LEFT JOIN si_empresas e ON e."Id_Empresa" = o."Empresa" '
        f'LEFT JOIN si_sindicatos s ON s."Id_Sindicato" = o."Sindicato" '
        f"LEFT JOIN si_ot_realizadas r ON r.n_ot = o.n_ot "
        f"WHERE o.n_ot = {placeholder}",
        (n_ot,),
    ).fetchone()
    if not row:
        return None

    return dict(row) if isinstance(row, dict) else {
        "n_ot": row[0], "wfx_id": row[1], "estado": row[2], "tipo_trabajo": row[3],
        "cod_res": row[4], "nodo": row[5], "id_u": row[6], "nombre": row[7],
        "n_cli": row[8], "dni": row[9], "tel": row[10], "dir_original": row[11],
        "direccion": row[12], "motivo": row[13], "categoria": row[14], "fecha": row[15],
        "ultimo_movimiento": row[16], "centro": row[17], "empresa": row[18],
        "sindicato": row[19], "resuelta": row[20], "synced_at": row[21],
        "centro_desc": row[22], "empresa_desc": row[23], "sindicato_desc": row[24],
        "realizada_id": row[25], "realizada_estado": row[26], "realizada_fecha_carga": row[27],
    }


def fetch_si_ot_stats():
    """Estadísticas rápidas de las tablas del SI."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"
    stats = {}
    for table in ["si_ot_realizadas", "si_ot_actividades", "si_ot_materiales", "si_ot_equipos", "si_ot_no_realizadas"]:
        try:
            row = db.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
            stats[table] = row["c"] if isinstance(row, dict) else row[0]
        except Exception:
            stats[table] = 0
    return stats


def fetch_si_ot_list(q=None, n_ot=None, centro=None, estado_id=None, movil=None,
                     fecha_desde=None, fecha_hasta=None, page=1, per_page=50):
    """Lista paginada de OT del Sistema Integral con filtros opcionales.

    Devuelve dict con: rows (lista de dicts), total, page, per_page, total_pages.
    """
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"

    where = []
    params = []

    if q:
        where.append(f"(direccion LIKE {placeholder} OR n_ot LIKE {placeholder} OR CAST(n_cliente AS TEXT) LIKE {placeholder})")
        like = f"%{q}%"
        params.extend([like, like, like])

    if n_ot:
        where.append(f"n_ot LIKE {placeholder}")
        params.append(f"%{n_ot}%")

    if centro:
        centro_raw = str(centro).strip()
        if centro_raw.isdigit():
            where.append(
                f'(CAST(o."Centro" AS TEXT) = {placeholder} OR CAST(c."Codigo" AS TEXT) = {placeholder})'
            )
            params.extend([centro_raw, centro_raw])
        else:
            like_centro = f"%{centro_raw.lower()}%"
            where.append(
                f"(LOWER(TRIM(COALESCE(c.\"Descripcion\", ''))) LIKE {placeholder} "
                f"OR LOWER(TRIM(CAST(c.\"Codigo\" AS TEXT))) LIKE {placeholder})"
            )
            params.extend([like_centro, like_centro])

    if estado_id is not None and str(estado_id) != "":
        where.append(f"estado_id = {placeholder}")
        params.append(int(estado_id))

    if movil:
        where.append(
            f"(CAST(tecA AS TEXT) LIKE {placeholder} OR CAST(tecB AS TEXT) LIKE {placeholder})"
        )
        params.extend([f"%{movil}%", f"%{movil}%"])

    if fecha_desde:
        where.append(f"fecha_tec >= {placeholder}")
        params.append(fecha_desde)

    if fecha_hasta:
        where.append(f"fecha_tec <= {placeholder}")
        params.append(fecha_hasta + " 23:59:59")

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    from_sql = (
        f' FROM si_ot_realizadas o '
        f'LEFT JOIN si_centros c ON c."Id_Centro" = o."Centro" '
        f'LEFT JOIN si_empresas e ON e."Id_Empresa" = o."Empresa" '
        f'LEFT JOIN si_sindicatos s ON s."Id_Sindicato" = o."Sindicato" '
        f'LEFT JOIN si_tecnicos ta ON ta.n_tec = o.tecA '
        f'LEFT JOIN si_tecnicos tb ON tb.n_tec = o.tecB'
    )

    # Conteo total
    count_sql = f"SELECT COUNT(*) AS c{from_sql}{where_sql}"
    row = db.execute(count_sql, params).fetchone()
    total = row["c"] if isinstance(row, dict) else row[0]

    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page

    order_col = "Fecha_Carga" if is_postgres() else "Fecha_Carga"
    select_sql = (
        f"SELECT o.id, o.n_ot, o.id_u, o.direccion, o.n_cliente, o.cliente_nombre, o.cliente_dni, o.cliente_tel, o.sect_op, o.fecha_tec, "
        f"o.tecA AS \"tecA\", o.tecB AS \"tecB\", "
        f"o.punt_tecA AS \"punt_tecA\", o.punt_tecB AS \"punt_tecB\", o.observacion, "
        f"o.\"Fecha_Carga\" AS fecha_carga, o.\"Centro\" AS centro, "
        f"o.\"Empresa\" AS empresa, o.\"Sindicato\" AS sindicato, "
        f"o.\"Contingencia\" AS contingencia, o.estado_id, o.synced_at, "
        f"c.\"Descripcion\" AS centro_desc, "
        f"e.\"RazonSocial\" AS empresa_desc, "
        f"s.\"descripcion\" AS sindicato_desc, "
        f"o.estado_real, o.cod_res, o.tipo_trabajo, "
        f"ta.nombre AS \"tecA_nombre\", ta.apellido AS \"tecA_apellido\", "
        f"tb.nombre AS \"tecB_nombre\", tb.apellido AS \"tecB_apellido\" "
        f"{from_sql}{where_sql} "
        f"ORDER BY o.fecha_tec DESC, o.id DESC "
        f"LIMIT {placeholder} OFFSET {placeholder}"
    )
    rows = db.execute(select_sql, params + [per_page, offset]).fetchall()

    result = []
    for r in rows:
        d = dict(r) if isinstance(r, dict) else {
            "id": r[0], "n_ot": r[1], "id_u": r[2], "direccion": r[3],
            "n_cliente": r[4], "cliente_nombre": r[5], "cliente_dni": r[6], "cliente_tel": r[7],
            "sect_op": r[8], "fecha_tec": r[9],
            "tecA": r[10], "tecB": r[11], "punt_tecA": r[12], "punt_tecB": r[13],
            "observacion": r[14], "fecha_carga": r[15], "centro": r[16],
            "empresa": r[17], "sindicato": r[18], "contingencia": r[19],
            "estado_id": r[20], "synced_at": r[21], "centro_desc": r[22],
            "empresa_desc": r[23], "sindicato_desc": r[24],
            "estado_real": r[25], "cod_res": r[26], "tipo_trabajo": r[27],
            "tecA_nombre": r[28], "tecA_apellido": r[29],
            "tecB_nombre": r[30], "tecB_apellido": r[31],
        }
        result.append(d)

    return {
        "rows": result,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


def fetch_si_ot_detail(ot_id):
    """Devuelve una OT del SI con sus actividades y materiales."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"

    row = db.execute(
        f"SELECT o.id, o.n_ot, o.id_u, o.direccion, o.n_cliente, o.cliente_nombre, o.cliente_dni, o.cliente_tel, o.sect_op, o.fecha_tec, "
        f"o.tecA AS \"tecA\", o.tecB AS \"tecB\", "
        f"o.punt_tecA AS \"punt_tecA\", o.punt_tecB AS \"punt_tecB\", o.observacion, "
        f"o.\"Fecha_Carga\" AS fecha_carga, o.\"Centro\" AS centro, "
        f"o.\"Empresa\" AS empresa, o.\"Sindicato\" AS sindicato, "
        f"o.\"Contingencia\" AS contingencia, o.estado_id, "
        f"o.estado_real, o.cod_res, o.tipo_trabajo, o.nodo, o.synced_at, "
        f"c.\"Descripcion\" AS centro_desc, "
        f"e.\"RazonSocial\" AS empresa_desc, "
        f"s.\"descripcion\" AS sindicato_desc, "
        f"ta.nombre AS \"tecA_nombre\", ta.apellido AS \"tecA_apellido\", "
        f"tb.nombre AS \"tecB_nombre\", tb.apellido AS \"tecB_apellido\" "
        f"FROM si_ot_realizadas o "
        f"LEFT JOIN si_centros c ON c.\"Id_Centro\" = o.\"Centro\" "
        f"LEFT JOIN si_empresas e ON e.\"Id_Empresa\" = o.\"Empresa\" "
        f"LEFT JOIN si_sindicatos s ON s.\"Id_Sindicato\" = o.\"Sindicato\" "
        f"LEFT JOIN si_tecnicos ta ON ta.n_tec = o.tecA "
        f"LEFT JOIN si_tecnicos tb ON tb.n_tec = o.tecB "
        f"WHERE o.id = {placeholder}",
        (ot_id,),
    ).fetchone()
    if not row:
        return None

    ot = dict(row) if isinstance(row, dict) else {
        "id": row[0], "n_ot": row[1], "id_u": row[2], "direccion": row[3],
        "n_cliente": row[4], "cliente_nombre": row[5], "cliente_dni": row[6], "cliente_tel": row[7],
        "sect_op": row[8], "fecha_tec": row[9],
        "tecA": row[10], "tecB": row[11], "punt_tecA": row[12], "punt_tecB": row[13],
        "observacion": row[14], "fecha_carga": row[15], "centro": row[16],
        "empresa": row[17], "sindicato": row[18], "contingencia": row[19],
        "estado_id": row[20], "estado_real": row[21], "cod_res": row[22],
        "tipo_trabajo": row[23], "nodo": row[24], "synced_at": row[25],
        "centro_desc": row[26], "empresa_desc": row[27], "sindicato_desc": row[28],
        "tecA_nombre": row[29], "tecA_apellido": row[30],
        "tecB_nombre": row[31], "tecB_apellido": row[32],
    }

    actividades = db.execute(
        f"SELECT oa.id, oa.id_ot, oa.cantidad, oa.actividad_id, "
        f"a.id_actividad AS actividad_codigo, a.descri AS actividad_desc "
        f"FROM si_ot_actividades oa "
        f"LEFT JOIN si_actividades a ON a.\"Id\" = oa.actividad_id "
        f"WHERE oa.id_ot = {placeholder} ORDER BY oa.id",
        (ot_id,),
    ).fetchall()
    materiales = db.execute(
        f"SELECT om.id, om.id_ot, om.material, om.cantidad, m.descri AS material_desc "
        f"FROM si_ot_materiales om "
        f"LEFT JOIN si_materiales m ON m.id_material = om.material "
        f"WHERE om.id_ot = {placeholder} ORDER BY om.id",
        (ot_id,),
    ).fetchall()
    equipos = db.execute(
        f"SELECT oe.id, oe.id_ot, oe.serial, oe.operacion, oe.material, "
        f"COALESCE(m.descri, CASE WHEN oe.operacion = 'Recuperado' THEN 'EQUIPO DEL CLIENTE' END) AS material_desc "
        f"FROM si_ot_equipos oe "
        f"LEFT JOIN si_materiales m ON m.id_material = oe.material "
        f"WHERE oe.id_ot = {placeholder} ORDER BY oe.id",
        (ot_id,),
    ).fetchall()

    ot["actividades"] = [dict(a) if isinstance(a, dict) else {"id": a[0], "id_ot": a[1], "cantidad": a[2], "actividad_id": a[3], "actividad_codigo": a[4], "actividad_desc": a[5]} for a in actividades]
    ot["materiales"] = [dict(m) if isinstance(m, dict) else {"id": m[0], "id_ot": m[1], "material": m[2], "cantidad": m[3], "material_desc": m[4]} for m in materiales]
    ot["equipos"] = [dict(e) if isinstance(e, dict) else {"id": e[0], "id_ot": e[1], "serial": e[2], "operacion": e[3], "material": e[4], "material_desc": e[5]} for e in equipos]

    return ot


# =========================================================================
# Comparativa de descarga de material: TBX (xlsx del supervisor) vs SI
# =========================================================================

TBX_TIPO_DIFERENCIA_LABELS = {
    "falta_en_si": "Falta en SI",
    "sobra_en_si": "Sobra en SI",
    "cantidad_distinta": "Cantidad distinta",
    "codigo_distinto": "Código distinto",
    "ot_no_sincronizada": "OT no sincronizada en SI",
}

# Pesos del score de calidad por tecnico. Falta y codigo mal cargado son los
# errores mas graves (impactan el stock), por eso pesan mas.
TBX_SCORE_WEIGHTS = {
    "falta_en_si": 3,
    "sobra_en_si": 2,
    "cantidad_distinta": 2,
    "codigo_distinto": 3,
}

# Materiales que NO corresponde cruzar en la comparativa: no los descarga TBX
# (ferreteria, serializados, equipo del cliente). Se excluyen de ambos lados
# para no generar falsos "falta en SI" / "sobra en SI".
TBX_EXCLUDED_MATERIAL_CODES = {
    "1111",       # EQUIPO DEL CLIENTE
    "7000",       # Talonario De Garantias 30 Dias
    "30700001",   # VARIOS AEROSELLO (PARA CONECTORES)
    "190800067",  # GMPA.M C/MORD
    "20310001",   # RETEN CBL. DOP DISTRIB. 5MM P/FTTH
    "170200004",  # FIJACION GRAMPA PLASTICA BLANCA RG 6
    "170200005",  # FIJACION GRAMPA PLASTICA NEGRA RG 6
    "170200008",  # GMPA.PLAST. P/CBL UTP NGA. C/CVO
    "170200009",  # FIJACION GRAMPA BCA.UTP
    "170200010",  # GMPA.PLAST.P/CBL.DROP.OPT.FTTH
    "170300004",  # FIJACION PRESCINTO PLASTICO NEGRO
    "170300005",  # PRCTO.L.250-300 MM A.7-9 MM PLAST.NGO.
    "170300013",  # PRCTO.PLAST.NGO L250mm A4,8mm P/CBZAL
    "170900004",  # CINT.AISL.COLOR NEGRO 20M X 19MM
    "170900005",  # VARIOS CINTA AUTOVULCANIZANTE
    "170900013",  # SELLADOR SILICONA TRANSPARENTE 100ML
    "170900015",  # VARIOS SELLADOR SILICONA
    "170900019",  # FIJACION TUBO BLANCO PASA PARED RG 6
    "170900020",  # FIJACION TUBO NEGRO PASA PARED RG 6
    "170900102",  # FIJACION ARANDELA GOMA NEGRA
    "170900122",  # FIJACION ARANDELA GOMA BLANCA
    "170910050",  # TBO.PASA PAR.BVO.P/RG59/DROP/FTTH D.7MM
    "210500206",  # FIJACION PITON 6 MM C/TOPE
    "210500207",  # FIJACION PITON 8 MM C/TOPE
    "210890001",  # FIJACION TARUGO 6MM
    "210890002",  # FIJACION TARUGO 8MM
    "700700005",  # ETIQ.AUTOAD.CUBR.CONEC.FO P/ONT 50X40MM
}
TBX_EXCLUDED_DESC_KEYWORDS = ("EQUIPO DEL CLIENTE", "SERIAL")


def _tbx_material_excluded(code, desc):
    """True si el material no debe cruzarse (por codigo o por descripcion)."""
    code = ("" if code is None else str(code)).strip()
    if code and code in TBX_EXCLUDED_MATERIAL_CODES:
        return True
    desc_up = (desc or "").strip().upper()
    if not desc_up:
        return False
    return any(kw in desc_up for kw in TBX_EXCLUDED_DESC_KEYWORDS)


def _tbx_row_dict(row):
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    return {key: row[key] for key in row.keys()}


def _tbx_to_float(value):
    if value is None:
        return 0.0
    try:
        return float(str(value).strip().replace(",", ".") or 0)
    except (TypeError, ValueError):
        return 0.0


def _tbx_ot_prefix(n_ot):
    """El NRO OT de TBX (ej. 07219174) es el prefijo de si_ot_realizadas.n_ot
    antes de "SA" (ej. 07219174SA8419114)."""
    if not n_ot:
        return None
    s = str(n_ot).strip()
    m = re.match(r"^(\d+)", s)
    if m:
        return m.group(1)
    idx = s.upper().find("SA")
    if idx > 0:
        return s[:idx].strip()
    return s


# Columnas aceptadas en el Excel maestro para identificar el operador de
# fieldmanager y el nombre del tecnico (headers ya normalizados).
TBX_FM_OPERATOR_KEYS = (
    "usuario", "usuario_fm", "usuario_fieldmanager", "usuario_field_manager",
    "operador", "operator", "user", "codigo_usuario", "tbx",
)
TBX_FM_NAME_KEYS = ("nombre_completo", "nombre_y_apellido", "tecnico", "nombre_tecnico")
TBX_FM_FIRSTNAME_KEYS = ("nombre", "nombres")
TBX_FM_LASTNAME_KEYS = ("apellido", "apellidos")


def _tbx_first_value(row, keys):
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _tbx_operator_code(value):
    """Normaliza el operador de fieldmanager: 'U410464 - RC' -> 'u410464'."""
    if value is None:
        return None
    token = re.split(r"[\s\-–]+", str(value).strip())[0].strip().lower()
    return token or None


def _tbx_fm_operator_dict(row):
    d = _tbx_row_dict(row)
    if not d:
        return {}
    d["technician_name"] = (d.get("technician_name") or "").strip() or None
    return d


def fetch_tbx_fm_operators():
    """Maestro de operadores de fieldmanager que corresponden a tecnicos."""
    db = get_db()
    rows = db.execute(
        "SELECT operator_code, technician_name, source_filename, updated_at "
        "FROM tbx_fm_operators ORDER BY technician_name, operator_code"
    ).fetchall()
    return [_tbx_fm_operator_dict(r) for r in rows]


def fetch_tbx_fm_operator_codes():
    """Set de codigos de operador cargados. Vacio = sin filtro por operador."""
    db = get_db()
    codes = set()
    for r in db.execute("SELECT operator_code FROM tbx_fm_operators").fetchall():
        code = _tbx_operator_code(_tbx_row_dict(r).get("operator_code"))
        if code:
            codes.add(code)
    return codes


def replace_tbx_fm_operators(rows, source_filename=None):
    """Reemplaza el maestro de operadores desde el Excel subido. Devuelve
    (leidos, guardados, descartados)."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"
    params = []
    seen = set()
    descartados = 0
    for r in rows or []:
        code = _tbx_operator_code(_tbx_first_value(r, TBX_FM_OPERATOR_KEYS))
        if not code:
            descartados += 1
            continue
        if code in seen:
            continue
        seen.add(code)
        nombre = _tbx_first_value(r, TBX_FM_NAME_KEYS)
        if not nombre:
            parts = [
                _tbx_first_value(r, TBX_FM_FIRSTNAME_KEYS),
                _tbx_first_value(r, TBX_FM_LASTNAME_KEYS),
            ]
            nombre = " ".join(p for p in parts if p) or None
        params.append((code, nombre, source_filename))
    db.execute("DELETE FROM tbx_fm_operators")
    db.execute("DELETE FROM tbx_fm_unmapped_operators")
    if params:
        db.executemany(
            "INSERT INTO tbx_fm_operators (operator_code, technician_name, source_filename) "
            f"VALUES ({', '.join([placeholder] * 3)})",
            params,
        )
    db.commit()
    return {"leidos": len(rows or []), "guardados": len(params), "descartados": descartados}


def clear_tbx_fm_operators():
    db = get_db()
    db.execute("DELETE FROM tbx_fm_operators")
    db.execute("DELETE FROM tbx_fm_unmapped_operators")
    db.commit()


def fetch_tbx_fm_unmapped_operators():
    """Operadores que aparecieron en TBX y no estan en el maestro (excluidos)."""
    db = get_db()
    rows = db.execute(
        "SELECT operator_code, seen_count, last_comp_date, last_filename "
        "FROM tbx_fm_unmapped_operators ORDER BY seen_count DESC, operator_code"
    ).fetchall()
    return [_tbx_row_dict(r) for r in rows]


def _tbx_collect_unmapped_operators(rows, allowed_operators):
    """Cuenta (operador -> cantidad de filas) de operadores NO tecnicos dentro de
    un archivo de TBX. Solo aplica si hay maestro cargado (si no, no se filtra)."""
    if not allowed_operators:
        return {}
    counts = {}
    for r in rows or []:
        if not (r.get("nro_ot") or "").strip():
            continue
        op = _tbx_operator_code(r.get("operador"))
        if op and op not in allowed_operators:
            counts[op] = counts.get(op, 0) + 1
    return counts


def _tbx_persist_unmapped_operators(counts, comp_date, source_filename):
    if not counts:
        return
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"
    sql = (
        "INSERT INTO tbx_fm_unmapped_operators (operator_code, seen_count, last_comp_date, last_filename) "
        f"VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}) "
        "ON CONFLICT (operator_code) DO UPDATE SET "
        "seen_count = tbx_fm_unmapped_operators.seen_count + EXCLUDED.seen_count, "
        "last_comp_date = EXCLUDED.last_comp_date, last_filename = EXCLUDED.last_filename"
    )
    db.executemany(sql, [(op, cnt, comp_date, source_filename) for op, cnt in counts.items()])


def _tbx_compare_sets(tbx_set, si_set):
    """Compara dos dicts code -> {qty, desc, serial}. Devuelve la lista de diferencias."""
    diffs = []
    faltantes = [(c, v) for c, v in tbx_set.items() if c not in si_set]
    sobrantes = [(c, v) for c, v in si_set.items() if c not in tbx_set]

    for code, val in tbx_set.items():
        if code not in si_set:
            continue
        ct = _tbx_to_float(val.get("qty"))
        cs = _tbx_to_float(si_set[code].get("qty"))
        if abs(ct - cs) > 1e-9:
            diffs.append({
                "tipo_diferencia": "cantidad_distinta",
                "material_codigo": code,
                "material_desc": val.get("desc"),
                "serial": val.get("serial"),
                "cant_tbx": ct,
                "cant_si": cs,
                "detalle": f"TBX {ct:g} vs SI {cs:g}",
            })

    if len(faltantes) == 1 and len(sobrantes) == 1:
        fc, fv = faltantes[0]
        sc, sv = sobrantes[0]
        diffs.append({
            "tipo_diferencia": "codigo_distinto",
            "material_codigo": fc,
            "material_desc": fv.get("desc"),
            "serial": fv.get("serial"),
            "cant_tbx": _tbx_to_float(fv.get("qty")),
            "cant_si": _tbx_to_float(sv.get("qty")),
            "detalle": f"Posible código mal cargado: TBX {fc} vs SI {sc}",
        })
    else:
        for code, val in faltantes:
            diffs.append({
                "tipo_diferencia": "falta_en_si",
                "material_codigo": code,
                "material_desc": val.get("desc"),
                "serial": val.get("serial"),
                "cant_tbx": _tbx_to_float(val.get("qty")),
                "cant_si": 0.0,
                "detalle": "En TBX pero no en SI",
            })
        for code, val in sobrantes:
            diffs.append({
                "tipo_diferencia": "sobra_en_si",
                "material_codigo": code,
                "material_desc": val.get("desc"),
                "serial": val.get("serial"),
                "cant_tbx": 0.0,
                "cant_si": _tbx_to_float(val.get("qty")),
                "detalle": "En SI pero no en TBX",
            })
    return diffs


def _tbx_gene_from_rows(tbx_rows, allowed_operators=None):
    """Agrupa las filas de una OT (solo materiales GENE, sin serializados) en
    codigo -> {qty, desc, serial}.

    Si `allowed_operators` es un set no vacio, se descartan las filas cuyo
    OPERADOR de fieldmanager no sea un tecnico del maestro (ej. soporte). Las
    filas sin operador identificable se conservan (no se puede clasificar)."""
    gene = {}
    for r in tbx_rows:
        if allowed_operators:
            op = _tbx_operator_code(r.get("operador"))
            if op and op not in allowed_operators:
                continue
        if (r.get("tipo_descarga") or "").strip().lower() == "sin descarga":
            continue
        if (r.get("tipo_material") or "").strip().upper() == "SERI":
            continue
        cod = (r.get("cod_material") or "").strip()
        if not cod or cod.upper() in {"NODESC", "NO_DESC"}:
            continue
        desc = (r.get("nombre_material") or "").strip() or None
        # Materiales de devolución (FTE.P/DEVOLUCION): solo se descargan en TBX,
        # no impactan en el SI, por lo que no se reportan como diferencia.
        if desc and "DEVOLUCION" in desc.upper():
            continue
        qty = _tbx_to_float(r.get("cantidad"))
        cur = gene.get(cod)
        if cur:
            cur["qty"] += qty
        else:
            gene[cod] = {"qty": qty, "desc": desc, "serial": None}
    return gene


def _tbx_build_items(db, placeholder, tbx_gene_by_ot):
    """Cruza el detalle de TBX por OT (code -> {qty, desc}) contra el SI y arma
    la lista de items de diferencia. Devuelve (items, mismatch_ots, status_rows),
    donde status_rows es el estado por OT (incluidas las OT SIN diferencias) para
    poder calcular la tasa de falla por tecnico."""
    gene_by_ot = {ot: g for ot, g in tbx_gene_by_ot.items() if g}
    ots = list(gene_by_ot.keys())
    if not ots:
        return [], 0, []

    # Resolver las OT del SI por prefijo (NRO OT de TBX = prefijo antes de "SA")
    like_clauses = " OR ".join([f"o.n_ot LIKE {placeholder}"] * len(ots))
    exact_clauses = " OR ".join([f"o.n_ot = {placeholder}"] * len(ots))
    params = [f"{ot}SA%" for ot in ots] + list(ots)
    si_map = {}
    for sr in db.execute(
        "SELECT o.id, o.n_ot, o.tecA, o.\"Centro\" AS centro, "
        "c.\"Descripcion\" AS centro_desc, "
        "ta.nombre AS tec_nombre, ta.apellido AS tec_apellido, "
        "t.supervisor_name AS supervisor "
        "FROM si_ot_realizadas o "
        "LEFT JOIN si_centros c ON c.\"Id_Centro\" = o.\"Centro\" "
        "LEFT JOIN si_tecnicos ta ON ta.n_tec = o.tecA "
        "LEFT JOIN technicians t ON CAST(t.employee_code AS TEXT) = CAST(o.tecA AS TEXT) "
        f"WHERE ({like_clauses}) OR ({exact_clauses}) "
        "ORDER BY o.fecha_tec DESC",
        params,
    ).fetchall():
        d = _tbx_row_dict(sr)
        prefix = _tbx_ot_prefix(d.get("n_ot"))
        if prefix and prefix not in si_map:
            si_map[prefix] = d

    mat_by_id = {}
    eq_by_id = {}
    si_ids = list({d["id"] for d in si_map.values() if d.get("id") is not None})
    if si_ids:
        marks = ", ".join([placeholder] * len(si_ids))
        for mr in db.execute(
            "SELECT om.id_ot, om.material, om.cantidad, m.descri AS material_desc "
            "FROM si_ot_materiales om "
            "LEFT JOIN si_materiales m ON m.id_material = om.material "
            f"WHERE om.id_ot IN ({marks})",
            si_ids,
        ).fetchall():
            d = _tbx_row_dict(mr)
            mat_by_id.setdefault(d["id_ot"], []).append(d)
        for er in db.execute(
            f"SELECT id_ot, serial, operacion, material FROM si_ot_equipos WHERE id_ot IN ({marks})",
            si_ids,
        ).fetchall():
            d = _tbx_row_dict(er)
            eq_by_id.setdefault(d["id_ot"], []).append(d)

    items = []
    status_rows = []
    mismatch_ots = 0
    for ot, tbx_gene in gene_by_ot.items():
        si = si_map.get(ot)
        if not si:
            # OT presente en TBX pero sin OT sincronizada en SI: por ahora se
            # omite del cruce (no se reporta como diferencia).
            continue
        si_id = si.get("id")

        # Del lado TBX tambien se descartan los mismos materiales (por si el
        # archivo los trajera), para no reportarlos como "falta en SI".
        tbx_gene = {
            c: v for c, v in tbx_gene.items()
            if not _tbx_material_excluded(c, v.get("desc"))
        }

        # Materiales del lado SI: se excluyen los serializados y los que TBX no
        # descarga (ferreteria, "EQUIPO DEL CLIENTE"), comparando solo materiales (GENE).
        serialized_codes = {
            str(e.get("material"))
            for e in eq_by_id.get(si_id, [])
            if e.get("material") is not None and str(e.get("material")).strip()
        }
        si_gene = {}
        for m in mat_by_id.get(si_id, []):
            code = None if m.get("material") is None else str(m.get("material"))
            if not code or code in serialized_codes:
                continue
            desc = (m.get("material_desc") or "").strip()
            if _tbx_material_excluded(code, desc):
                continue
            qty = _tbx_to_float(m.get("cantidad"))
            cur = si_gene.get(code)
            if cur:
                cur["qty"] += qty
            else:
                si_gene[code] = {"qty": qty, "desc": desc or None, "serial": None}

        tec_nombre = " ".join(
            x for x in [(si.get("tec_nombre") or "").strip(), (si.get("tec_apellido") or "").strip()] if x
        ) or None
        common = {
            "tbx_ot": ot,
            "si_ot": si.get("n_ot"),
            "si_ot_id": si_id,
            "centro": si.get("centro"),
            "centro_desc": si.get("centro_desc"),
            "tecnico": si.get("tecA"),
            "tecnico_nombre": tec_nombre,
            "supervisor": (si.get("supervisor") or "").strip() or None,
        }

        ot_diffs = []
        for d in _tbx_compare_sets(tbx_gene, si_gene):
            row = dict(common)
            row.update(d)
            row["tipo_material"] = "GENE"
            ot_diffs.append(row)

        # Estado por OT (incluye las limpias): denominador de la tasa de falla.
        status_rows.append({
            "tbx_ot": ot,
            "si_ot": si.get("n_ot"),
            "si_ot_id": si_id,
            "centro": si.get("centro"),
            "centro_desc": si.get("centro_desc"),
            "tecnico": si.get("tecA"),
            "tecnico_nombre": tec_nombre,
            "supervisor": (si.get("supervisor") or "").strip() or None,
            "tiene_dif": 1 if ot_diffs else 0,
            "dif_count": len(ot_diffs),
        })

        if ot_diffs:
            mismatch_ots += 1
            items.extend(ot_diffs)

    return items, mismatch_ots, status_rows


def run_tbx_comparison(rows, comp_date, uploaded_by_user=None, uploaded_by_name=None, source_filename=None):
    """Cruza la descarga de TBX contra el SI. El detalle de materiales (GENE) se
    ACUMULA por OT entre subidas: cada OT se compara contra TODO lo descargado en
    TBX (sin importar el dia), ya que en el SI no hay fecha por material. Re-subir
    una fecha reemplaza solo el aporte de esa fecha. Se persiste el RESULTADO (no
    el archivo)."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"
    comp_date = (comp_date or "").strip()
    if not comp_date:
        raise ValueError("Debes indicar la fecha de la comparativa.")

    # 1) Agrupar las filas del archivo por NRO OT
    rows_by_ot = {}
    for r in rows or []:
        n_ot = (r.get("nro_ot") or "").strip()
        if not n_ot:
            continue
        rows_by_ot.setdefault(n_ot, []).append(r)
    file_ots = list(rows_by_ot.keys())

    # 2) Reemplazar el aporte de ESTA fecha en el detalle acumulado de TBX
    #    Solo se cruzan filas descargadas por operadores tecnicos (si hay maestro);
    #    las descargas del usuario de soporte no ensucian la comparativa.
    allowed_operators = fetch_tbx_fm_operator_codes() or None
    excluded_counts = _tbx_collect_unmapped_operators(rows, allowed_operators)
    db.execute(f"DELETE FROM tbx_ot_materials WHERE source_comp_date = {placeholder}", (comp_date,))
    mat_params = []
    for ot in file_ots:
        for code, val in _tbx_gene_from_rows(rows_by_ot[ot], allowed_operators).items():
            mat_params.append(
                (ot, code, val.get("desc"), _tbx_to_float(val.get("qty")), comp_date, source_filename)
            )
    if mat_params:
        db.executemany(
            "INSERT INTO tbx_ot_materials (tbx_ot, material_codigo, descripcion, cantidad, source_comp_date, source_filename) "
            f"VALUES ({', '.join([placeholder] * 6)})",
            mat_params,
        )

    # 3) Recalcular las OT tocadas por este archivo usando el detalle ACUMULADO
    touched_gene = {}
    if file_ots:
        marks = ", ".join([placeholder] * len(file_ots))
        for rr in db.execute(
            "SELECT tbx_ot, material_codigo, MAX(descripcion) AS descripcion, SUM(cantidad) AS cantidad "
            f"FROM tbx_ot_materials WHERE tbx_ot IN ({marks}) GROUP BY tbx_ot, material_codigo",
            file_ots,
        ).fetchall():
            d = _tbx_row_dict(rr)
            touched_gene.setdefault(d["tbx_ot"], {})[d["material_codigo"]] = {
                "qty": _tbx_to_float(d.get("cantidad")),
                "desc": d.get("descripcion"),
                "serial": None,
            }
    items, mismatch_ots, status_rows = _tbx_build_items(db, placeholder, touched_gene)

    # 4) Persistir: reemplazar items/estado de las OT tocadas y registrar la corrida
    if file_ots:
        marks = ", ".join([placeholder] * len(file_ots))
        db.execute(f"DELETE FROM tbx_comparison_items WHERE tbx_ot IN ({marks})", file_ots)
        db.execute(f"DELETE FROM tbx_ot_status WHERE tbx_ot IN ({marks})", file_ots)
    if status_rows:
        db.executemany(
            "INSERT INTO tbx_ot_status (tbx_ot, si_ot, si_ot_id, centro, centro_desc, tecnico, tecnico_nombre, supervisor, "
            "tiene_dif, dif_count, last_comp_date) "
            f"VALUES ({', '.join([placeholder] * 11)})",
            [
                (
                    st.get("tbx_ot"), st.get("si_ot"), st.get("si_ot_id"), st.get("centro"), st.get("centro_desc"),
                    st.get("tecnico"), st.get("tecnico_nombre"), st.get("supervisor"), st.get("tiene_dif"),
                    st.get("dif_count"), comp_date,
                )
                for st in status_rows
            ],
        )

    run_values = (comp_date, source_filename, uploaded_by_user, uploaded_by_name)
    if is_postgres():
        run_row = db.execute(
            "INSERT INTO tbx_comparison_runs (comp_date, source_filename, uploaded_by_user, uploaded_by_name) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            run_values,
        ).fetchone()
        run_id = run_row["id"] if isinstance(run_row, dict) else run_row[0]
    else:
        cur = db.execute(
            "INSERT INTO tbx_comparison_runs (comp_date, source_filename, uploaded_by_user, uploaded_by_name) "
            "VALUES (?, ?, ?, ?)",
            run_values,
        )
        run_id = cur.lastrowid

    if items:
        db.executemany(
            "INSERT INTO tbx_comparison_items (run_id, comp_date, tbx_ot, si_ot, si_ot_id, centro, centro_desc, tecnico, tecnico_nombre, "
            "supervisor, tipo_material, tipo_diferencia, material_codigo, material_desc, serial, cant_tbx, cant_si, detalle) "
            f"VALUES ({', '.join([placeholder] * 18)})",
            [
                (
                    run_id, comp_date, it.get("tbx_ot"), it.get("si_ot"), it.get("si_ot_id"), it.get("centro"), it.get("centro_desc"),
                    it.get("tecnico"), it.get("tecnico_nombre"), it.get("supervisor"), it.get("tipo_material"), it.get("tipo_diferencia"),
                    it.get("material_codigo"), it.get("material_desc"), it.get("serial"), it.get("cant_tbx"), it.get("cant_si"), it.get("detalle"),
                )
                for it in items
            ],
        )

    # 4.b) Snapshot del estado COMPLETO de la comparativa en esta corrida (historial
    # append-only). Permite analizar reincidencia entre cargas y tendencias.
    db.execute(
        "INSERT INTO tbx_comparison_history (run_id, comp_date, tbx_ot, si_ot, centro, tecnico, tecnico_nombre, "
        "supervisor, tipo_diferencia, material_codigo, material_desc, cant_tbx, cant_si, detalle) "
        f"SELECT {placeholder}, {placeholder}, tbx_ot, si_ot, centro, tecnico, tecnico_nombre, "
        "supervisor, tipo_diferencia, material_codigo, material_desc, cant_tbx, cant_si, detalle "
        "FROM tbx_comparison_items",
        (run_id, comp_date),
    )

    # 5) Totales globales (estado actual) para la corrida y el tablero
    total_ots = int(((_tbx_row_dict(db.execute(
        "SELECT COUNT(DISTINCT tbx_ot) AS c FROM tbx_ot_materials").fetchone()) or {}).get("c")) or 0)
    total_items = int(((_tbx_row_dict(db.execute(
        "SELECT COUNT(*) AS c FROM tbx_comparison_items").fetchone()) or {}).get("c")) or 0)
    mismatch_total = int(((_tbx_row_dict(db.execute(
        "SELECT COUNT(DISTINCT tbx_ot) AS c FROM tbx_comparison_items").fetchone()) or {}).get("c")) or 0)
    db.execute(
        f"UPDATE tbx_comparison_runs SET total_ots = {placeholder}, mismatch_ots = {placeholder}, total_items = {placeholder} WHERE id = {placeholder}",
        (total_ots, mismatch_total, total_items, run_id),
    )
    _tbx_persist_unmapped_operators(excluded_counts, comp_date, source_filename)
    db.commit()

    return {
        "comp_date": comp_date,
        "total_ots": len(file_ots),
        "mismatch_ots": mismatch_ots,
        "mismatch_ots_total": mismatch_total,
        "total_items": len(items),
        "filtered_operators": bool(allowed_operators),
        "excluded_operators": sorted(excluded_counts.keys()),
    }


def reset_tbx_comparison():
    """Vacía el estado acumulado de la comparativa TBX (detalle de materiales,
    diferencias y corridas). Pensado para que el admin pueda releer desde cero."""
    db = get_db()
    db.execute("DELETE FROM tbx_comparison_items")
    db.execute("DELETE FROM tbx_ot_materials")
    db.execute("DELETE FROM tbx_comparison_runs")
    db.execute("DELETE FROM tbx_ot_status")
    db.execute("DELETE FROM tbx_comparison_history")
    db.execute("DELETE FROM tbx_fm_unmapped_operators")
    db.commit()


def _tbx_scope_filter(where, params, supervisors, placeholder):
    """supervisors=None -> sin filtro (admin/gerente). Lista -> solo esos supervisores."""
    if supervisors is None:
        return
    if not supervisors:
        where.append("1 = 0")
        return
    marks = ", ".join([placeholder] * len(supervisors))
    where.append(f"COALESCE(UPPER(supervisor), '') IN ({marks})")
    params.extend([(s or "").upper() for s in supervisors])


def _tbx_date_filter_clause(where, params, date_from, date_to, placeholder):
    """Acota la comparativa a las OT que tuvieron descargas TBX dentro del rango
    [date_from, date_to]. None en un extremo = sin límite de ese lado. Si ambos
    son None no se aplica filtro (vista acumulada completa)."""
    dfrom = (date_from or "").strip()
    dto = (date_to or "").strip()
    if not dfrom and not dto:
        return
    cond = "tbx_ot IN (SELECT DISTINCT tbx_ot FROM tbx_ot_materials WHERE 1 = 1"
    if dfrom:
        cond += " AND source_comp_date >= " + placeholder
        params.append(dfrom)
    if dto:
        cond += " AND source_comp_date <= " + placeholder
        params.append(dto)
    cond += ")"
    where.append(cond)


def fetch_tbx_comparison_summary(supervisors=None, date_from=None, date_to=None):
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"
    where = []
    params = []
    _tbx_scope_filter(where, params, supervisors, placeholder)
    _tbx_date_filter_clause(where, params, date_from, date_to, placeholder)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    summary = {"mismatch_ots": 0, "total_items": 0, "por_tipo": {}}
    rows = db.execute(
        f"SELECT COALESCE(tipo_diferencia, '') AS tipo, COUNT(*) AS c FROM tbx_comparison_items{where_sql} "
        f"GROUP BY tipo_diferencia",
        params,
    ).fetchall()
    for r in rows:
        d = _tbx_row_dict(r)
        summary["por_tipo"][d.get("tipo")] = int(d.get("c") or 0)
        summary["total_items"] += int(d.get("c") or 0)
    row = db.execute(
        f"SELECT COUNT(DISTINCT tbx_ot) AS c FROM tbx_comparison_items{where_sql}",
        params,
    ).fetchone()
    summary["mismatch_ots"] = int((_tbx_row_dict(row) or {}).get("c") or 0)
    # Denominador global (todas las OT comparadas, incluidas las limpias)
    try:
        row = db.execute(
            f"SELECT COUNT(*) AS c FROM tbx_ot_status{where_sql}",
            params,
        ).fetchone()
        summary["ot_total"] = int((_tbx_row_dict(row) or {}).get("c") or 0)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        summary["ot_total"] = 0
    return summary


def fetch_tbx_comparison_centros(supervisors=None, date_from=None, date_to=None):
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"
    where = []
    params = []
    _tbx_scope_filter(where, params, supervisors, placeholder)
    _tbx_date_filter_clause(where, params, date_from, date_to, placeholder)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    try:
        rows = db.execute(
            f"SELECT DISTINCT centro, centro_desc FROM tbx_comparison_items{where_sql}",
            params,
        ).fetchall()
    except Exception:
        return []
    out = []
    for r in rows:
        d = _tbx_row_dict(r)
        if d.get("centro") is None and not d.get("centro_desc"):
            continue
        out.append(d)
    out.sort(key=lambda x: str(x.get("centro_desc") or x.get("centro") or ""))
    return out


def _tbx_ot_groups(q=None, centro=None, tipo=None, supervisors=None,
                   date_from=None, date_to=None, tec=None):
    """Devuelve la lista completa (sin paginar) de OT con diferencias, filtrada."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"
    where = []
    params = []
    if centro not in (None, ""):
        where.append("CAST(centro AS TEXT) = " + placeholder)
        params.append(str(centro))
    if tipo:
        where.append("tipo_diferencia = " + placeholder)
        params.append(tipo)
    if tec:
        # Coincide por legajo exacto o por nombre parcial (busqueda libre).
        where.append(
            "(CAST(tecnico AS TEXT) = " + placeholder
            + " OR UPPER(COALESCE(tecnico_nombre, '')) LIKE " + placeholder + ")"
        )
        params.append(str(tec))
        params.append("%" + str(tec).upper() + "%")
    _tbx_scope_filter(where, params, supervisors, placeholder)
    _tbx_date_filter_clause(where, params, date_from, date_to, placeholder)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    rows = db.execute(
        f"SELECT tbx_ot, si_ot, si_ot_id, centro, centro_desc, tecnico, tecnico_nombre, supervisor, "
        f"tipo_material, tipo_diferencia, material_codigo, material_desc, serial, cant_tbx, cant_si, detalle "
        f"FROM tbx_comparison_items{where_sql} ORDER BY tbx_ot, material_codigo",
        params,
    ).fetchall()

    groups = {}
    order = []
    for r in rows:
        it = _tbx_row_dict(r)
        ot = it.get("tbx_ot")
        g = groups.get(ot)
        if g is None:
            g = {
                "tbx_ot": ot,
                "si_ot": it.get("si_ot"),
                "si_ot_id": it.get("si_ot_id"),
                "centro": it.get("centro"),
                "centro_desc": it.get("centro_desc"),
                "tecnico": it.get("tecnico"),
                "tecnico_nombre": it.get("tecnico_nombre"),
                "supervisor": it.get("supervisor"),
                "tipos": set(),
                "items": [],
            }
            groups[ot] = g
            order.append(ot)
        g["items"].append(it)
        g["tipos"].add(it.get("tipo_diferencia"))

    # Última fecha de descarga acumulada por OT (de qué archivo/día proviene el detalle)
    source_map = {}
    try:
        for sr in db.execute(
            "SELECT tbx_ot, MAX(source_comp_date) AS last_comp_date, "
            "COUNT(DISTINCT source_comp_date) AS source_days "
            "FROM tbx_ot_materials GROUP BY tbx_ot"
        ).fetchall():
            d = _tbx_row_dict(sr)
            source_map[d.get("tbx_ot")] = d
    except Exception:
        source_map = {}

    ql = (q or "").strip().lower()
    result = []
    for ot in order:
        g = groups[ot]
        if ql and ql not in (g["tbx_ot"] or "").lower() and ql not in (g["si_ot"] or "").lower():
            continue
        g["tipos"] = sorted([t for t in g["tipos"] if t])
        g["tipos_labels"] = [TBX_TIPO_DIFERENCIA_LABELS.get(t, t) for t in g["tipos"]]
        g["dif_count"] = len(g["items"])
        src = source_map.get(ot) or {}
        g["last_comp_date"] = src.get("last_comp_date")
        g["source_days"] = int(src.get("source_days") or 0)
        result.append(g)
    return result


def fetch_tbx_comparison_ots(q=None, centro=None, tipo=None, supervisors=None, page=1, per_page=50,
                             date_from=None, date_to=None, tec=None):
    result = _tbx_ot_groups(q=q, centro=centro, tipo=tipo, supervisors=supervisors,
                            date_from=date_from, date_to=date_to, tec=tec)
    total = len(result)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page
    return {
        "rows": result[offset:offset + per_page],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


def fetch_tbx_comparison_grouped(q=None, centro=None, tipo=None, supervisors=None, page=1, per_page=20,
                                 date_from=None, date_to=None, tec=None):
    """Igual que fetch_tbx_comparison_ots pero agrupa las OT por técnico.

    Devuelve los técnicos paginados; cada grupo trae sus OT con diferencias.
    """
    result = _tbx_ot_groups(q=q, centro=centro, tipo=tipo, supervisors=supervisors,
                            date_from=date_from, date_to=date_to, tec=tec)
    groups = {}
    order = []
    for g in result:
        tecnico = g.get("tecnico")
        nombre = g.get("tecnico_nombre")
        key = (tecnico, nombre)
        entry = groups.get(key)
        if entry is None:
            entry = {
                "tecnico": tecnico,
                "tecnico_nombre": nombre,
                "supervisor": g.get("supervisor"),
                "centro": g.get("centro"),
                "centro_desc": g.get("centro_desc"),
                "ots": [],
                "dif_count": 0,
                "tipos": set(),
            }
            groups[key] = entry
            order.append(key)
        entry["ots"].append(g)
        entry["dif_count"] += g.get("dif_count", 0)
        entry["tipos"].update(g.get("tipos") or [])
        if not entry.get("supervisor") and g.get("supervisor"):
            entry["supervisor"] = g.get("supervisor")

    grouped = []
    for key in order:
        e = groups[key]
        e["tipos"] = sorted(t for t in e["tipos"] if t)
        e["tipos_labels"] = [TBX_TIPO_DIFERENCIA_LABELS.get(t, t) for t in e["tipos"]]
        e["ot_count"] = len(e["ots"])
        grouped.append(e)

    grouped.sort(key=lambda x: (-x["dif_count"], str(x["tecnico_nombre"] or "")))

    total = len(grouped)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page
    return {
        "groups": grouped[offset:offset + per_page],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


def fetch_tbx_comparison_latest_summary():
    try:
        db = get_db()
        row = db.execute(
            "SELECT comp_date, total_ots, mismatch_ots, total_items, created_at "
            "FROM tbx_comparison_runs ORDER BY comp_date DESC, id DESC LIMIT 1"
        ).fetchone()
        return _tbx_row_dict(row)
    except Exception:
        return None


def _tbx_metric_filters(supervisors, centro, date_from, date_to, placeholder):
    """Filtros comunes para las vistas de metrica (tbx_ot_status / tbx_comparison_items)."""
    where = []
    params = []
    _tbx_scope_filter(where, params, supervisors, placeholder)
    if centro not in (None, ""):
        where.append("CAST(centro AS TEXT) = " + placeholder)
        params.append(str(centro))
    _tbx_date_filter_clause(where, params, date_from, date_to, placeholder)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    return where_sql, params


def fetch_tbx_technician_ranking(supervisors=None, centro=None, date_from=None, date_to=None):
    """Ranking de tecnicos: tasa de OT con diferencia (normalizada por carga) y
    score ponderado por tipo de diferencia. Denominador = tbx_ot_status (incluye
    las OT sin diferencias); numerador = diferencias de tbx_comparison_items."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"

    where_sql, params = _tbx_metric_filters(supervisors, centro, date_from, date_to, placeholder)
    base = {}
    for r in db.execute(
        f"SELECT tecnico, MAX(tecnico_nombre) AS nombre, MAX(supervisor) AS supervisor, "
        f"COUNT(*) AS ot_total, SUM(tiene_dif) AS ot_dif "
        f"FROM tbx_ot_status{where_sql} GROUP BY tecnico",
        params,
    ).fetchall():
        d = _tbx_row_dict(r)
        key = d.get("tecnico")
        base[key] = {
            "tecnico": key,
            "tecnico_nombre": d.get("nombre"),
            "supervisor": d.get("supervisor"),
            "ot_total": int(d.get("ot_total") or 0),
            "ot_dif": int(d.get("ot_dif") or 0),
            "por_tipo": {},
        }

    where_sql2, params2 = _tbx_metric_filters(supervisors, centro, date_from, date_to, placeholder)
    for r in db.execute(
        f"SELECT tecnico, tipo_diferencia, COUNT(*) AS c FROM tbx_comparison_items{where_sql2} "
        f"GROUP BY tecnico, tipo_diferencia",
        params2,
    ).fetchall():
        d = _tbx_row_dict(r)
        row = base.get(d.get("tecnico"))
        if row is None:
            continue
        row["por_tipo"][d.get("tipo_diferencia")] = int(d.get("c") or 0)

    rows = []
    for row in base.values():
        ot_total = row["ot_total"]
        row["dif_count"] = sum(row["por_tipo"].values())
        score_raw = sum(TBX_SCORE_WEIGHTS.get(t, 1) * c for t, c in row["por_tipo"].items())
        row["score"] = round(score_raw / ot_total, 2) if ot_total else 0.0
        row["tasa"] = round((row["ot_dif"] / ot_total) * 100, 1) if ot_total else 0.0
        rows.append(row)
    rows.sort(key=lambda x: (x["score"], x["dif_count"], x["ot_total"]), reverse=True)
    return rows


def _tbx_history_filters(supervisors, centro, date_from, date_to, placeholder):
    where = []
    params = []
    _tbx_scope_filter(where, params, supervisors, placeholder)
    if centro not in (None, ""):
        where.append("CAST(centro AS TEXT) = " + placeholder)
        params.append(str(centro))
    dfrom = (date_from or "").strip()
    dto = (date_to or "").strip()
    if dfrom:
        where.append("comp_date >= " + placeholder)
        params.append(dfrom)
    if dto:
        where.append("comp_date <= " + placeholder)
        params.append(dto)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    return where_sql, params


def fetch_tbx_reincidencia(supervisors=None, centro=None, date_from=None, date_to=None,
                           min_runs=2, min_ots=2, limit=15):
    """Reincidencia: tecnicos que repiten diferencias entre cargas y materiales
    que fallan de forma sistematica (varias OT/corridas). Usa el historial."""
    db = get_db()
    placeholder = "%s" if is_postgres() else "?"
    where_sql, params = _tbx_history_filters(supervisors, centro, date_from, date_to, placeholder)

    tecnicos = []
    try:
        for r in db.execute(
            f"SELECT tecnico, MAX(tecnico_nombre) AS nombre, MAX(supervisor) AS supervisor, "
            f"COUNT(DISTINCT run_id) AS runs, COUNT(DISTINCT tbx_ot) AS ots, "
            f"SUM(CASE WHEN tipo_diferencia IN ('falta_en_si','codigo_distinto') THEN 1 ELSE 0 END) AS graves "
            f"FROM tbx_comparison_history{where_sql} GROUP BY tecnico "
            f"HAVING COUNT(DISTINCT run_id) >= {int(min_runs)} "
            f"ORDER BY runs DESC, ots DESC LIMIT {int(limit)}",
            params,
        ).fetchall():
            d = _tbx_row_dict(r)
            tecnicos.append({
                "tecnico": d.get("tecnico"),
                "tecnico_nombre": d.get("nombre"),
                "supervisor": d.get("supervisor"),
                "runs": int(d.get("runs") or 0),
                "ots": int(d.get("ots") or 0),
                "graves": int(d.get("graves") or 0),
            })
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        tecnicos = []

    materiales = []
    try:
        mat_where = where_sql + (" AND " if where_sql else " WHERE ") + "material_codigo IS NOT NULL AND material_codigo <> ''"
        for r in db.execute(
            f"SELECT material_codigo, MAX(material_desc) AS descripcion, "
            f"COUNT(DISTINCT run_id) AS runs, COUNT(DISTINCT tbx_ot) AS ots "
            f"FROM tbx_comparison_history{mat_where} GROUP BY material_codigo "
            f"HAVING COUNT(DISTINCT tbx_ot) >= {int(min_ots)} OR COUNT(DISTINCT run_id) >= {int(min_runs)} "
            f"ORDER BY ots DESC, runs DESC LIMIT {int(limit)}",
            params,
        ).fetchall():
            d = _tbx_row_dict(r)
            materiales.append({
                "material_codigo": d.get("material_codigo"),
                "descripcion": d.get("descripcion"),
                "runs": int(d.get("runs") or 0),
                "ots": int(d.get("ots") or 0),
            })
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        materiales = []

    return {"tecnicos": tecnicos, "materiales": materiales}


def count_users():
    row = get_db().execute("SELECT COUNT(*) AS user_count FROM users").fetchone()
    if not row:
        return 0
    return row["user_count"] if isinstance(row, dict) else row[0]


def count_active_admins():
    placeholder = "%s" if is_postgres() else "?"
    row = get_db().execute(
        f"SELECT COUNT(*) AS cnt FROM users WHERE role = {placeholder} AND is_active = 1",
        ("admin",),
    ).fetchone()
    if not row:
        return 0
    return int(row["cnt"] if isinstance(row, dict) else row[0] or 0)


def fetch_user_by_id(user_id):
    try:
        row = get_db().execute(
            """
            SELECT
                users.id,
                users.username,
                users.password_hash,
                users.role,
                users.is_active,
                users.technician_id,
                users.must_change_password,
                COALESCE((
                    SELECT COUNT(*)
                    FROM user_supervisor_scopes
                    WHERE user_supervisor_scopes.user_id = users.id
                      AND user_supervisor_scopes.is_active = 1
                ), 0) AS supervisor_scope_count
            FROM users
            WHERE users.id = ?
            """,
            (user_id,),
        ).fetchone()
        return dict(row) if row else None
    except Exception as exc:
        msg = str(exc).lower()
        if "technician_id" in msg or "must_change_password" in msg:
            row = get_db().execute(
                """
                SELECT
                    users.id,
                    users.username,
                    users.password_hash,
                    users.role,
                    users.is_active,
                    COALESCE((
                        SELECT COUNT(*)
                        FROM user_supervisor_scopes
                        WHERE user_supervisor_scopes.user_id = users.id
                          AND user_supervisor_scopes.is_active = 1
                    ), 0) AS supervisor_scope_count
                FROM users
                WHERE users.id = ?
                """,
                (user_id,),
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            d.setdefault("technician_id", None)
            d.setdefault("must_change_password", 0)
            return d
        raise


def fetch_user_by_username(username):
    normalized = (username or "").strip()
    if not normalized:
        return None
    try:
        row = get_db().execute(
            """
            SELECT
                users.id,
                users.username,
                users.password_hash,
                users.role,
                users.is_active,
                users.technician_id,
                users.must_change_password,
                COALESCE((
                    SELECT COUNT(*)
                    FROM user_supervisor_scopes
                    WHERE user_supervisor_scopes.user_id = users.id
                      AND user_supervisor_scopes.is_active = 1
                ), 0) AS supervisor_scope_count
            FROM users
            WHERE users.username = ?
            """,
            (normalized,),
        ).fetchone()
        return dict(row) if row else None
    except Exception as exc:
        msg = str(exc).lower()
        if "technician_id" in msg or "must_change_password" in msg:
            row = get_db().execute(
                """
                SELECT
                    users.id,
                    users.username,
                    users.password_hash,
                    users.role,
                    users.is_active,
                    COALESCE((
                        SELECT COUNT(*)
                        FROM user_supervisor_scopes
                        WHERE user_supervisor_scopes.user_id = users.id
                          AND user_supervisor_scopes.is_active = 1
                    ), 0) AS supervisor_scope_count
                FROM users
                WHERE users.username = ?
                """,
                (normalized,),
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            d.setdefault("technician_id", None)
            d.setdefault("must_change_password", 0)
            return d
        raise


def fetch_users():
    created_at_expr = "created_at"
    rows = get_db().execute(
        f"""
        SELECT
            users.id,
            users.username,
            users.role,
            users.is_active,
            users.technician_id,
            users.must_change_password,
            {created_at_expr} AS created_at,
            COALESCE((
                SELECT COUNT(*)
                FROM user_supervisor_scopes
                WHERE user_supervisor_scopes.user_id = users.id
                  AND user_supervisor_scopes.is_active = 1
            ), 0) AS supervisor_scope_count
        FROM users
        ORDER BY users.username ASC
        """
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_user_by_technician_id(technician_id):
    row = get_db().execute(
        """
        SELECT
            users.id,
            users.username,
            users.password_hash,
            users.role,
            users.is_active,
            users.technician_id,
            users.must_change_password
        FROM users
        WHERE users.technician_id = ?
        ORDER BY users.id ASC
        LIMIT 1
        """,
        (int(technician_id),),
    ).fetchone()
    return dict(row) if row else None


def generate_badge_share_token():
    while True:
        token = secrets.token_urlsafe(10).replace("-", "").replace("_", "")[:12].upper()
        if len(token) < 10:
            continue
        existing = get_db().execute(
            "SELECT 1 FROM technicians WHERE badge_share_token = ?",
            (token,),
        ).fetchone()
        if not existing:
            return token


def hash_ip(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def create_user(
    username,
    password,
    role="auditor",
    is_active=1,
    technician_id=None,
    must_change_password=0,
):
    normalized = (username or "").strip()
    if not normalized:
        raise ValueError("El usuario es obligatorio.")
    raw_password = (password or "").strip()
    if not raw_password:
        raise ValueError("La contraseña es obligatoria.")

    safe_role = (role or "auditor").strip().lower()
    if safe_role not in {"admin", "auditor", "gerente", "supervisor", "technician"}:
        safe_role = "auditor"

    password_hash = generate_password_hash(raw_password)
    connection = get_db()
    insert_sql = """
        INSERT INTO users (username, password_hash, role, is_active, technician_id, must_change_password)
        VALUES (?, ?, ?, ?, ?, ?)
        """
    insert_params = (
        normalized,
        password_hash,
        safe_role,
        1 if is_active else 0,
        technician_id,
        1 if must_change_password else 0,
    )

    user_id = None
    try:
        if is_postgres():
            cursor = connection.execute(insert_sql + " RETURNING id", insert_params)
            row = cursor.fetchone()
            user_id = (row["id"] if isinstance(row, dict) else row[0]) if row else None
        else:
            cursor = connection.execute(insert_sql, insert_params)
            user_id = cursor.lastrowid
    except Exception as exc:
        message = str(exc).lower()
        if "unique" in message or "duplicate" in message:
            raise ValueError("El usuario ya existe.") from exc
        raise

    try:
        if safe_role == "technician" and technician_id is not None:
            connection.execute(
                "UPDATE technicians SET user_id = ? WHERE id = ?",
                (user_id, int(technician_id)),
            )
            connection.execute(
                "UPDATE technicians SET badge_share_token = ? WHERE id = ? AND badge_share_token IS NULL",
                (generate_badge_share_token(), int(technician_id)),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return user_id


def update_user(
    user_id,
    username=None,
    password=None,
    role=None,
    is_active=None,
    technician_id=None,
    must_change_password=None,
):
    existing = fetch_user_by_id(user_id)
    if not existing:
        return False

    normalized_username = (username or "").strip() if username is not None else existing["username"]
    if not normalized_username:
        raise ValueError("El usuario es obligatorio.")

    safe_role = (role or existing["role"] or "auditor").strip().lower()
    if safe_role not in {"admin", "auditor", "gerente", "supervisor", "technician"}:
        safe_role = "auditor"

    active_value = existing["is_active"] if is_active is None else (1 if is_active else 0)
    technician_id_value = (
        existing.get("technician_id") if technician_id is None else technician_id
    )
    must_change_value = (
        existing.get("must_change_password", 0)
        if must_change_password is None
        else (1 if must_change_password else 0)
    )

    password_hash = existing["password_hash"]
    if password is not None:
        raw_password = (password or "").strip()
        if not raw_password:
            raise ValueError("La contraseña no puede estar vacía.")
        password_hash = generate_password_hash(raw_password)
        must_change_value = 0

    connection = get_db()
    try:
        connection.execute(
            """
            UPDATE users
            SET username = ?, password_hash = ?, role = ?, is_active = ?, technician_id = ?, must_change_password = ?
            WHERE id = ?
            """,
            (
                normalized_username,
                password_hash,
                safe_role,
                active_value,
                technician_id_value,
                must_change_value,
                user_id,
            ),
        )
        if safe_role == "technician" and technician_id_value is not None:
            connection.execute(
                "UPDATE technicians SET user_id = ? WHERE id = ?",
                (user_id, int(technician_id_value)),
            )
            connection.execute(
                "UPDATE technicians SET badge_share_token = ? WHERE id = ? AND badge_share_token IS NULL",
                (generate_badge_share_token(), int(technician_id_value)),
            )
        connection.commit()
        return True
    except Exception as exc:
        message = str(exc).lower()
        if "unique" in message or "duplicate" in message:
            raise ValueError("El usuario ya existe.") from exc
        raise


def fetch_user_supervisor_scopes(user_id):
    placeholder = "%s" if is_postgres() else "?"
    rows = get_db().execute(
        f"SELECT id, user_id, supervisor_name, is_active, created_at FROM user_supervisor_scopes WHERE user_id = {placeholder} ORDER BY supervisor_name ASC",
        (int(user_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def fetch_user_supervisor_scope_names(user_id):
    scopes = fetch_user_supervisor_scopes(user_id)
    return sorted(
        {s.get("supervisor_name") for s in scopes if s and s.get("supervisor_name") and (s.get("is_active") in (1, True, None) or s.get("is_active") is None)}
    )


def find_owner_user_id_by_supervisor_name(supervisor_name):
    """Dado un nombre de supervisor (scope_name), devuelve el user_id del usuario
    supervisor asignado en user_supervisor_scopes, o None si no hay match."""
    normalized = normalize_supervisor_scope_name(supervisor_name)
    if not normalized:
        return None
    placeholder = "%s" if is_postgres() else "?"
    connection = get_db()
    queries = [
        f"SELECT user_id FROM user_supervisor_scopes WHERE supervisor_name = {placeholder} AND COALESCE(is_active, 1) = 1 ORDER BY id ASC LIMIT 1",
        f"SELECT user_id FROM user_supervisor_scopes WHERE supervisor_name = {placeholder} ORDER BY id ASC LIMIT 1",
    ]
    for q in queries:
        try:
            row = connection.execute(q, (normalized,)).fetchone()
        except Exception:
            continue
        if row:
            user_id = row["user_id"] if isinstance(row, dict) else row[0]
            if user_id is not None:
                try:
                    return int(user_id)
                except (TypeError, ValueError):
                    return None
    return None


def replace_user_supervisor_scopes(user_id, scope_names):
    user_id = int(user_id)
    normalized_raw = []
    seen = set()
    for name in (scope_names or []):
        n = normalize_supervisor_scope_name(name)
        if not n:
            continue
        if n in seen:
            continue
        seen.add(n)
        normalized_raw.append(n)
    placeholder = "%s" if is_postgres() else "?"
    connection = get_db()
    connection.execute(
        f"UPDATE user_supervisor_scopes SET is_active = 0 WHERE user_id = {placeholder}",
        (user_id,),
    )
    for supervisor_name in normalized_raw:
        if is_postgres():
            connection.execute(
                f"""
                INSERT INTO user_supervisor_scopes (user_id, supervisor_name, is_active)
                VALUES (%s, %s, 1)
                ON CONFLICT (user_id, supervisor_name)
                DO UPDATE SET is_active = EXCLUDED.is_active
                """,
                (user_id, supervisor_name),
            )
        else:
            connection.execute(
                f"""
                INSERT INTO user_supervisor_scopes (user_id, supervisor_name, is_active)
                VALUES ({placeholder}, {placeholder}, 1)
                ON CONFLICT(user_id, supervisor_name)
                DO UPDATE SET is_active = 1
                """,
                (user_id, supervisor_name),
            )
    connection.commit()
    return normalized_raw


def _cleanup_duplicate_badge_deliveries(connection):
    """
    Elimina entregas de credenciales DUPLICADAS en technician_badge_deliveries.

    Se considera DUPLICADO cuando:
      - Mismo technician_id
      - Mismo delivery_channel
      - Mismo teléfono (normalizado sin espacios/puntos) o ambos NULL
      - Se crearon en la MISMA HORA (truncado a YYYY-MM-DD HH)
      - Todas sin confirmación de cliente (client_confirmed_at NULL)

    Regla de supervivencia: Nos quedamos con el registro MÁS RECIENTE (mayor id / created_at)
    por cada grupo duplicado. También preservamos registros que tengan client_confirmed_at
    (confirmaciones reales nunca se borran).
    """
    ph = "%s" if is_postgres() else "?"
    if is_postgres():
        date_trunc_expr = "to_char(date_trunc('hour', created_at::timestamp), 'YYYY-MM-DD HH24:MI')"
    else:
        date_trunc_expr = "strftime('%Y-%m-%d %H', created_at)"

    if is_postgres():
        tbl_check = "SELECT to_regclass('public.technician_badge_deliveries') IS NOT NULL AS ok"
    else:
        tbl_check = "SELECT name FROM sqlite_master WHERE type='table' AND name='technician_badge_deliveries'"
    exists = connection.execute(tbl_check).fetchone()
    if not exists or (isinstance(exists, dict) and not exists.get("ok") and not exists.get("name")):
        return 0

    phone_norm_expr = (
        "UPPER(TRIM(REGEXP_REPLACE(COALESCE(client_phone, ''), '[^0-9]', '', 'g')))" if is_postgres()
        else "UPPER(TRIM(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(client_phone, ''), ' ', ''), '.', ''), '-', ''), ',', ''), '+', '')))"
    )

    candidate_rows = connection.execute(
        f"""
        SELECT id,
               technician_id,
               delivery_channel,
               {date_trunc_expr} AS hour_key,
               {phone_norm_expr} AS phone_key,
               created_at,
               client_confirmed_at
        FROM technician_badge_deliveries
        """
    ).fetchall()

    groups = {}
    for r in candidate_rows:
        rr = dict(r) if isinstance(r, dict) else {k: r[k] for k in r.keys()}
        if rr.get("client_confirmed_at"):
            continue
        key = (
            int(rr.get("technician_id") or 0),
            (rr.get("delivery_channel") or "").strip().lower(),
            rr.get("hour_key") or "",
            rr.get("phone_key") or "",
        )
        if all(v in (0, "", None) for v in key):
            continue
        groups.setdefault(key, []).append({
            "id": int(rr.get("id") or 0),
            "created_at": rr.get("created_at") or "",
        })

    ids_to_delete = []
    for _k, entries in groups.items():
        if len(entries) <= 1:
            continue
        entries.sort(key=lambda e: (e["created_at"] or "", e["id"]), reverse=True)
        for e in entries[1:]:
            ids_to_delete.append(e["id"])

    if not ids_to_delete:
        return 0

    chunks = [ids_to_delete[i:i + 400] for i in range(0, len(ids_to_delete), 400)]
    deleted = 0
    for chunk in chunks:
        placeholders = ",".join([ph for _ in chunk])
        # Protección: NO borrar filas que SÍ tengan client_confirmed_at (confirmación real)
        cur = connection.execute(
            f"DELETE FROM technician_badge_deliveries WHERE id IN ({placeholders}) AND client_confirmed_at IS NULL",
            tuple(chunk),
        )
        deleted += cur.rowcount if hasattr(cur, "rowcount") else 0
    if hasattr(connection, "commit"):
        try:
            connection.commit()
        except Exception:
            pass
    return deleted


def _cleanup_invalid_order_badge_links(connection):
    """
    FIX de limpieza para datos contaminados por el bug "Caso B" de auto_link_client_confirmation_to_order
    que asignaba badge_delivery_id de confirmaciones de OT viejas a OT nuevas sin verificar cliente/fecha.

    Reglas para DESVINCULAR (setear badge_delivery_id = NULL):
      1. La delivery tiene una confirmación (client_confirmed_at) ANTERIOR a la CREACIÓN de la OT
         (imposible que sea válida: la confirmación no puede ser más vieja que la OT).
      2. El nombre CLIENTE de la delivery NO coincide con el cliente de la OT
         (normalizados: upper trim, sin nulos).
      3. La dirección/domicilio delivery no coincide con la OT (normalizados).
      4. El teléfono cliente no coincide con la OT (normalizados).

    Devuelve la cantidad de filas actualizadas.
    """
    ph = "%s" if is_postgres() else "?"
    table_exists = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='technician_orders'" if not is_postgres()
        else "SELECT tablename FROM pg_tables WHERE tablename='technician_orders'"
    ).fetchone()
    if not table_exists:
        return 0
    rows = connection.execute(
        f"""
        SELECT o.id AS order_id,
               o.created_at AS order_created_at,
               o.client_name AS order_client,
               o.client_address AS order_address,
               o.client_phone AS order_phone,
               d.id AS delivery_id,
               d.created_at AS delivery_created_at,
               d.client_confirmed_at AS delivery_confirmed_at,
               d.client_name AS delivery_client,
               d.client_company AS delivery_address,
               d.client_phone AS delivery_phone,
               d.technician_id AS delivery_tech,
               o.technician_id AS order_tech
        FROM technician_orders o
        JOIN technician_badge_deliveries d ON d.id = o.badge_delivery_id
        WHERE o.badge_delivery_id IS NOT NULL AND o.badge_delivery_id != 0
        """
    ).fetchall()
    if not rows:
        return 0
    bad_ids = []
    for r in rows:
        rr = dict(r) if isinstance(r, dict) else {k: r[k] for k in r.keys()}
        order_created = (rr.get("order_created_at") or "").strip()
        delivery_created = (rr.get("delivery_created_at") or "").strip()
        delivery_confirmed = (rr.get("delivery_confirmed_at") or "").strip()
        # Técnico distinto: inválido
        if int(rr.get("delivery_tech") or 0) != int(rr.get("order_tech") or 0):
            bad_ids.append(int(rr["order_id"]))
            continue
        # BAD 1: Fecha en que se COMPARTIÓ/creó la delivery es ANTERIOR a creación de la OT → imposible
        if delivery_created and order_created and delivery_created < order_created:
            bad_ids.append(int(rr["order_id"]))
            continue
        # BAD 2: Confirmación cliente más vieja que la OT → imposible
        if delivery_confirmed and order_created and delivery_confirmed < order_created:
            bad_ids.append(int(rr["order_id"]))
            continue
        # Cliente name NO coincide (normalizado non-empty)
        oc = (rr.get("order_client") or "").strip().upper()
        dc = (rr.get("delivery_client") or "").strip().upper()
        if oc and dc and oc != dc:
            # Aceptar si delivery NO tiene cliente (era compartir sin datos cliente explicitos) — solo si todo el resto no tiene
            oa = (rr.get("order_address") or "").strip().upper()
            da = (rr.get("delivery_address") or "").strip().upper()
            op = (rr.get("order_phone") or "").strip().upper()
            dp = (rr.get("delivery_phone") or "").strip().upper()
            # Si delivery TIENE address/phone y NO coincide: invalido
            bad = False
            if oa and da and oa != da:
                bad = True
            if op and dp and op != dp:
                bad = True
            if bad:
                bad_ids.append(int(rr["order_id"]))
                continue
    if not bad_ids:
        return 0
    # Desvincular en lotes
    placeholders = ",".join([ph] * len(bad_ids))
    connection.execute(
        f"UPDATE technician_orders SET badge_delivery_id = NULL, updated_at = CURRENT_TIMESTAMP WHERE id IN ({placeholders})",
        tuple(bad_ids),
    )
    try:
        connection.commit()
    except Exception:
        pass
    return len(bad_ids)


def ensure_legacy_columns(connection):
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS user_supervisor_scopes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            user_id INTEGER NOT NULL,
            supervisor_name TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(user_id, supervisor_name),
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS import_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            status TEXT NOT NULL DEFAULT 'completed',
            import_type TEXT NOT NULL,
            import_label TEXT NOT NULL,
            filename TEXT,
            file_sha256 TEXT,
            uploaded_by_user_id INTEGER,
            uploaded_by_username TEXT,
            uploaded_by_role TEXT,
            row_count INTEGER NOT NULL DEFAULT 0,
            created_count INTEGER NOT NULL DEFAULT 0,
            updated_count INTEGER NOT NULL DEFAULT 0,
            skipped_rows_json TEXT,
            scope_json TEXT,
            can_rollback INTEGER NOT NULL DEFAULT 0,
            rolled_back_at TEXT,
            rolled_back_by_user_id INTEGER,
            error_message TEXT,
            FOREIGN KEY (uploaded_by_user_id) REFERENCES users (id),
            FOREIGN KEY (rolled_back_by_user_id) REFERENCES users (id)
        )
        """
    )
    add_column_if_missing(connection, "import_batches", "scope_json", "TEXT")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS material_stock_import_backups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            mobile_unit_id INTEGER NOT NULL,
            material_id INTEGER NOT NULL,
            quantity REAL NOT NULL DEFAULT 0,
            UNIQUE(batch_id, mobile_unit_id, material_id),
            FOREIGN KEY (batch_id) REFERENCES import_batches (id),
            FOREIGN KEY (mobile_unit_id) REFERENCES mobile_units (id),
            FOREIGN KEY (material_id) REFERENCES materials (id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS equipment_inventory_import_backups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            storage_location_id INTEGER,
            mobile_unit_id INTEGER,
            center_name TEXT NOT NULL,
            warehouse_code TEXT NOT NULL,
            warehouse_name TEXT NOT NULL,
            material_code TEXT NOT NULL,
            material_name TEXT NOT NULL,
            serial_number TEXT NOT NULL,
            UNIQUE(batch_id, serial_number),
            FOREIGN KEY (batch_id) REFERENCES import_batches (id),
            FOREIGN KEY (storage_location_id) REFERENCES storage_locations (id),
            FOREIGN KEY (mobile_unit_id) REFERENCES mobile_units (id)
        )
        """
    )
    add_column_if_missing(connection, "technicians", "phone", "TEXT")
    add_column_if_missing(connection, "technicians", "commune", "TEXT")
    add_column_if_missing(connection, "technicians", "team", "TEXT")
    add_column_if_missing(connection, "users", "technician_id", "INTEGER")
    add_column_if_missing(connection, "users", "must_change_password", "INTEGER NOT NULL DEFAULT 0")
    add_column_if_missing(connection, "technicians", "company_name", "TEXT")
    add_column_if_missing(connection, "technicians", "union_name", "TEXT")
    add_column_if_missing(connection, "technicians", "supervisor_name", "TEXT")
    add_column_if_missing(connection, "technicians", "center_name", "TEXT")
    add_column_if_missing(connection, "technicians", "is_active", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_missing(connection, "technicians", "supervisor_id", "INTEGER")
    add_column_if_missing(connection, "technicians", "blood_group", "TEXT")
    add_column_if_missing(connection, "technicians", "allergies", "TEXT")
    add_column_if_missing(connection, "technicians", "art_provider", "TEXT")
    add_column_if_missing(connection, "technicians", "emergency_number", "TEXT")
    add_column_if_missing(connection, "technicians", "profile_photo_path", "TEXT")
    add_column_if_missing(connection, "technicians", "vehicle_id", "INTEGER")
    add_column_if_missing(connection, "technicians", "badge_share_token", "TEXT")
    add_column_if_missing(connection, "technicians", "user_id", "INTEGER")
    add_column_if_missing(connection, "users", "technician_id", "INTEGER")
    add_column_if_missing(connection, "users", "must_change_password", "INTEGER NOT NULL DEFAULT 0")
    try:
        _pg = False
    except Exception:
        _pg = False
    if not is_postgres():
        null_rows = connection.execute(
            "SELECT id FROM technicians WHERE badge_share_token IS NULL OR TRIM(badge_share_token) = ''"
        ).fetchall()
        for r in null_rows:
            tid = int(r["id"]) if isinstance(r, dict) else int(r[0])
            token = generate_badge_share_token()
            connection.execute(
                "UPDATE technicians SET badge_share_token = ? WHERE id = ?",
                (token, tid),
            )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_technicians_badge_share_token ON technicians(badge_share_token)"
        )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS technician_badge_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            technician_id INTEGER NOT NULL,
            badge_share_token TEXT,
            initiated_by_user_id INTEGER,
            client_phone TEXT,
            delivery_channel TEXT NOT NULL,
            share_confirmed_at TEXT,
            share_cancelled_at TEXT,
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (initiated_by_user_id) REFERENCES users (id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS technician_badge_views (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            viewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            technician_id INTEGER,
            badge_share_token TEXT,
            ip_hash TEXT,
            user_agent TEXT,
            FOREIGN KEY (technician_id) REFERENCES technicians (id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS technician_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            technician_id INTEGER NOT NULL,
            ot_number TEXT NOT NULL,
            client_name TEXT,
            client_address TEXT,
            client_phone TEXT,
            notes TEXT,
            badge_delivery_id INTEGER,
            photo_1_path TEXT,
            photo_2_path TEXT,
            photo_3_path TEXT,
            edoc_pdf_path TEXT,
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (badge_delivery_id) REFERENCES technician_badge_deliveries (id),
            UNIQUE(technician_id, ot_number)
        )
        """
    )
    try:
        connection.execute("CREATE INDEX IF NOT EXISTS idx_technician_orders_ot_number ON technician_orders (ot_number)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_technician_orders_technician_id ON technician_orders (technician_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_technician_orders_created_at ON technician_orders (created_at)")
    except Exception:
        pass
    add_column_if_missing(connection, "technician_orders", "photo_3_path", "TEXT")
    add_column_if_missing(connection, "vehicles", "year", "INTEGER")
    add_column_if_missing(connection, "vehicles", "status", "TEXT NOT NULL DEFAULT 'activo'")
    add_column_if_missing(connection, "vehicles", "unit_number", "TEXT")
    add_column_if_missing(connection, "vehicles", "odometer_km", "INTEGER")
    add_column_if_missing(connection, "vehicles", "assigned_employee_code", "TEXT")
    add_column_if_missing(connection, "vehicles", "review_date", "TEXT")
    add_column_if_missing(connection, "vehicles", "insurance_expiry", "TEXT")
    add_column_if_missing(connection, "vehicles", "extinguisher_expiry", "TEXT")
    add_column_if_missing(connection, "vehicles", "gnc_expiry", "TEXT")
    add_column_if_missing(connection, "vehicles", "rto_expiry", "TEXT")
    add_column_if_missing(connection, "vehicles", "botiquin_expiry", "TEXT")
    add_column_if_missing(connection, "mobile_units", "technician_id", "INTEGER")
    add_column_if_missing(connection, "mobile_units", "user_name", "TEXT")
    add_column_if_missing(connection, "mobile_units", "warehouse_description", "TEXT")
    add_column_if_missing(connection, "mobile_units", "warehouse_type", "TEXT")
    add_column_if_missing(connection, "mobile_units", "is_enabled", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_missing(connection, "mobile_units", "notes", "TEXT")
    add_column_if_missing(connection, "technician_badge_deliveries", "client_name", "TEXT")
    add_column_if_missing(connection, "technician_badge_deliveries", "client_company", "TEXT")
    add_column_if_missing(connection, "technician_badge_deliveries", "client_confirmed_at", "TEXT")
    add_column_if_missing(connection, "materials", "material_code", "TEXT")
    add_column_if_missing(connection, "audits", "mobile_unit_id", "INTEGER")
    add_column_if_missing(connection, "audits", "auditor_user_id", "INTEGER")
    add_column_if_missing(connection, "audits", "sa_number", "TEXT")
    add_column_if_missing(connection, "audits", "auditor_signature_path", "TEXT")
    add_column_if_missing(connection, "audits", "technician_signature_path", "TEXT")
    add_column_if_missing(connection, "audits", "technician_display_name", "TEXT")
    add_column_if_missing(connection, "audits", "technician_employee_code", "TEXT")
    add_column_if_missing(connection, "audits", "technician_company_snapshot", "TEXT")
    add_column_if_missing(connection, "audits", "technician_supervisor_snapshot", "TEXT")
    add_column_if_missing(connection, "audits", "technician_center_snapshot", "TEXT")
    add_column_if_missing(connection, "audits", "address", "TEXT")
    add_column_if_missing(connection, "audits", "record_scope", "TEXT NOT NULL DEFAULT 'oficial'")
    add_column_if_missing(connection, "audits", "audit_scope", "TEXT NOT NULL DEFAULT 'completa'")
    add_column_if_missing(connection, "audits", "serialized_stock_status", "TEXT")
    add_column_if_missing(connection, "audits", "serialized_stock_notes", "TEXT")
    add_column_if_missing(connection, "audits", "material_stock_status", "TEXT")
    add_column_if_missing(connection, "audits", "material_stock_notes", "TEXT")
    add_column_if_missing(connection, "audit_items", "non_compliance_reason", "TEXT")
    add_column_if_missing(connection, "audit_items", "photo_path", "TEXT")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_findings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            audit_id INTEGER NOT NULL,
            audit_item_id INTEGER NOT NULL,
            technician_id INTEGER,
            supervisor_name TEXT,
            owner_user_id INTEGER,
            item_status TEXT NOT NULL,
            finding_status TEXT NOT NULL DEFAULT 'nuevo',
            priority TEXT NOT NULL DEFAULT 'media',
            response_notes TEXT,
            treatment_reason TEXT,
            treatment_note TEXT,
            treatment_next_step TEXT,
            treatment_commitment_date TEXT,
            evidence_path TEXT,
            closure_criteria TEXT,
            effectiveness_due_date TEXT,
            effectiveness_status TEXT,
            effectiveness_notes TEXT,
            effectiveness_verified_at TEXT,
            effectiveness_verified_by_user_id INTEGER,
            responded_by_user_id INTEGER,
            responded_at TEXT,
            resolved_at TEXT,
            validated_by_user_id INTEGER,
            validated_at TEXT,
            validation_status TEXT,
            validation_notes TEXT,
            FOREIGN KEY (audit_id) REFERENCES audits (id),
            FOREIGN KEY (audit_item_id) REFERENCES audit_items (id),
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (owner_user_id) REFERENCES users (id),
            FOREIGN KEY (effectiveness_verified_by_user_id) REFERENCES users (id),
            FOREIGN KEY (responded_by_user_id) REFERENCES users (id),
            FOREIGN KEY (validated_by_user_id) REFERENCES users (id)
        )
        """
    )
    add_column_if_missing(connection, "audit_findings", "closure_criteria", "TEXT")
    add_column_if_missing(connection, "audit_findings", "effectiveness_due_date", "TEXT")
    add_column_if_missing(connection, "audit_findings", "effectiveness_status", "TEXT")
    add_column_if_missing(connection, "audit_findings", "effectiveness_notes", "TEXT")
    add_column_if_missing(connection, "audit_findings", "effectiveness_verified_at", "TEXT")
    add_column_if_missing(connection, "audit_findings", "effectiveness_verified_by_user_id", "INTEGER")
    add_column_if_missing(connection, "audit_findings", "treatment_reason", "TEXT")
    add_column_if_missing(connection, "audit_findings", "treatment_note", "TEXT")
    add_column_if_missing(connection, "audit_findings", "treatment_next_step", "TEXT")
    add_column_if_missing(connection, "audit_findings", "treatment_commitment_date", "TEXT")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_finding_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finding_id INTEGER NOT NULL,
            actor_user_id INTEGER,
            event_type TEXT NOT NULL,
            detail TEXT,
            FOREIGN KEY (finding_id) REFERENCES audit_findings (id),
            FOREIGN KEY (actor_user_id) REFERENCES users (id)
        )
        """
    )
    add_column_if_missing(connection, "tnps_responses", "booking_ease_score", "INTEGER")
    add_column_if_missing(connection, "tnps_responses", "punctuality_score", "INTEGER")
    add_column_if_missing(connection, "tnps_responses", "communication_clarity_score", "INTEGER")
    add_column_if_missing(connection, "tnps_responses", "issue_resolved_first_visit", "INTEGER")
    add_column_if_missing(connection, "tnps_responses", "router_optimal_location", "INTEGER")
    add_column_if_missing(connection, "tnps_responses", "environment_clean_order", "INTEGER")
    add_column_if_missing(connection, "tnps_responses", "speedtest_done", "INTEGER")
    add_column_if_missing(connection, "tnps_responses", "qc_session_id", "INTEGER")
    add_column_if_missing(connection, "qc_sessions", "photo_path", "TEXT")
    add_column_if_missing(connection, "qc_sessions", "qc_live_installation", "INTEGER NOT NULL DEFAULT 0")
    add_column_if_missing(connection, "qc_sessions", "installation_duration_minutes", "INTEGER")
    add_column_if_missing(connection, "qc_sessions", "cable_type", "TEXT")
    add_column_if_missing(connection, "qc_sessions", "cable_meters", "INTEGER")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS supervisors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            name TEXT NOT NULL UNIQUE,
            region TEXT,
            phone TEXT,
            email TEXT,
            is_active INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    add_column_if_missing(connection, "technicians", "supervisor_id", "INTEGER")
    connection.execute(
        """
        INSERT OR IGNORE INTO supervisors (name, is_active)
        SELECT DISTINCT supervisor_name, 1
        FROM technicians
        WHERE supervisor_name IS NOT NULL AND TRIM(supervisor_name) != ''
        """
    )
    connection.execute(
        """
        UPDATE technicians
        SET supervisor_id = (
            SELECT id FROM supervisors WHERE supervisors.name = technicians.supervisor_name
        )
        WHERE supervisor_id IS NULL AND supervisor_name IS NOT NULL AND TRIM(supervisor_name) != ''
        """
    )
    migrate_tnps_experience_scores_to_ten_scale(connection)
    ensure_audits_nullable_technician(connection)
    try:
        _cleanup_invalid_order_badge_links(connection)
    except Exception:
        pass
    try:
        _cleanup_duplicate_badge_deliveries(connection)
    except Exception:
        pass


def migrate_tnps_experience_scores_to_ten_scale(connection):
    def migrate_column(column_name):
        usage = connection.execute(
            f"""
            SELECT
                SUM(CASE WHEN {column_name} BETWEEN 1 AND 5 THEN 1 ELSE 0 END) AS low_count,
                SUM(CASE WHEN {column_name} BETWEEN 6 AND 10 THEN 1 ELSE 0 END) AS high_count
            FROM tnps_responses
            """
        ).fetchone()
        if not usage:
            return
        low_count = usage[0] or 0
        high_count = usage[1] or 0
        if low_count and not high_count:
            connection.execute(
                f"""
                UPDATE tnps_responses
                SET {column_name} = ({column_name} * 2)
                WHERE {column_name} BETWEEN 1 AND 5
                """
            )

    migrate_column("booking_ease_score")
    migrate_column("punctuality_score")
    migrate_column("communication_clarity_score")


def ensure_audits_nullable_technician(connection):
    rows = connection.execute("PRAGMA table_info(audits)").fetchall()
    columns = {row[1]: row for row in rows}
    technician_info = columns.get("technician_id")
    if not technician_info:
        return

    technician_notnull = technician_info[3] == 1
    if not technician_notnull:
        return

    connection.execute("PRAGMA foreign_keys = OFF")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS audits_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            audit_date TEXT NOT NULL,
            auditor_name TEXT NOT NULL,
            sa_number TEXT,
            auditor_user_id INTEGER,
            auditor_signature_path TEXT,
            technician_signature_path TEXT,
            technician_display_name TEXT,
            technician_employee_code TEXT,
            technician_company_snapshot TEXT,
            technician_supervisor_snapshot TEXT,
            technician_center_snapshot TEXT,
            location TEXT NOT NULL,
            address TEXT,
            installation_type TEXT NOT NULL,
            total_score REAL NOT NULL DEFAULT 0,
            result_status TEXT NOT NULL,
            record_scope TEXT NOT NULL DEFAULT 'oficial',
            general_notes TEXT,
            serialized_stock_status TEXT,
            serialized_stock_notes TEXT,
            material_stock_status TEXT,
            material_stock_notes TEXT,
            mobile_unit_id INTEGER,
            technician_id INTEGER,
            vehicle_id INTEGER NOT NULL,
            FOREIGN KEY (mobile_unit_id) REFERENCES mobile_units (id),
            FOREIGN KEY (technician_id) REFERENCES technicians (id),
            FOREIGN KEY (vehicle_id) REFERENCES vehicles (id),
            FOREIGN KEY (auditor_user_id) REFERENCES users (id)
        )
        """
    )

    connection.execute(
        """
        INSERT INTO audits_new (
            id,
            created_at,
            audit_date,
            auditor_name,
            sa_number,
            auditor_user_id,
            auditor_signature_path,
            technician_signature_path,
            technician_display_name,
            technician_employee_code,
            technician_company_snapshot,
            technician_supervisor_snapshot,
            technician_center_snapshot,
            location,
            address,
            installation_type,
            total_score,
            result_status,
            record_scope,
            general_notes,
            serialized_stock_status,
            serialized_stock_notes,
            material_stock_status,
            material_stock_notes,
            mobile_unit_id,
            technician_id,
            vehicle_id
        )
        SELECT
            id,
            created_at,
            audit_date,
            auditor_name,
            sa_number,
            auditor_user_id,
            auditor_signature_path,
            technician_signature_path,
            technician_display_name,
            technician_employee_code,
            technician_company_snapshot,
            technician_supervisor_snapshot,
            technician_center_snapshot,
            location,
            address,
            installation_type,
            total_score,
            result_status,
            COALESCE(record_scope, 'oficial'),
            general_notes,
            serialized_stock_status,
            serialized_stock_notes,
            material_stock_status,
            material_stock_notes,
            mobile_unit_id,
            technician_id,
            vehicle_id
        FROM audits
        """
    )

    connection.execute("DROP TABLE audits")
    connection.execute("ALTER TABLE audits_new RENAME TO audits")
    connection.execute("PRAGMA foreign_keys = ON")

    connection.execute(
        """
        UPDATE audits
        SET
            technician_display_name = COALESCE(
                NULLIF(technician_display_name, ''),
                (SELECT technicians.name FROM technicians WHERE technicians.id = audits.technician_id)
            ),
            technician_employee_code = COALESCE(
                NULLIF(technician_employee_code, ''),
                (SELECT technicians.employee_code FROM technicians WHERE technicians.id = audits.technician_id)
            )
        WHERE technician_id IS NOT NULL
        """
    )


def add_column_if_missing(connection, table_name, column_name, column_definition):
    existing_columns = {
        row[1]
        for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    if column_name not in existing_columns:
        connection.execute(
            f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_definition}"
        )


def ensure_technicians_columns_postgres(cursor):
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS company_name TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS union_name TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS supervisor_name TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS center_name TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS supervisor_id INTEGER REFERENCES supervisors (id)")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS blood_group TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS allergies TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS art_provider TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS emergency_number TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS profile_photo_path TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS vehicle_id INTEGER")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS badge_share_token TEXT UNIQUE")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users (id)")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS phone TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS commune TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS team TEXT")
    cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS region TEXT")


def ensure_users_columns_postgres(cursor):
    cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS technician_id INTEGER REFERENCES technicians (id)")
    cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password INTEGER NOT NULL DEFAULT 0")


def ensure_badge_deliveries_columns_postgres(cursor):
    cursor.execute("ALTER TABLE technician_badge_deliveries ADD COLUMN IF NOT EXISTS client_name TEXT")
    cursor.execute("ALTER TABLE technician_badge_deliveries ADD COLUMN IF NOT EXISTS client_company TEXT")
    cursor.execute("ALTER TABLE technician_badge_deliveries ADD COLUMN IF NOT EXISTS client_confirmed_at TIMESTAMPTZ")


def ensure_technician_orders_postgres(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS technician_orders (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            technician_id INTEGER NOT NULL REFERENCES technicians (id),
            ot_number TEXT NOT NULL,
            client_name TEXT,
            client_address TEXT,
            client_phone TEXT,
            notes TEXT,
            badge_delivery_id INTEGER REFERENCES technician_badge_deliveries (id),
            photo_1_path TEXT,
            photo_2_path TEXT,
            photo_3_path TEXT,
            edoc_pdf_path TEXT,
            UNIQUE(technician_id, ot_number)
        )
        """
    )
    try:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_technician_orders_ot_number ON technician_orders (ot_number)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_technician_orders_technician_id ON technician_orders (technician_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_technician_orders_created_at ON technician_orders (created_at)")
    except Exception:
        pass
    try:
        cursor.execute("ALTER TABLE technician_orders ADD COLUMN IF NOT EXISTS photo_3_path TEXT")
    except Exception:
        pass
    try:
        _cleanup_invalid_order_badge_links(cursor)
    except Exception:
        pass


def ensure_audits_columns_postgres(cursor):
    cursor.execute("ALTER TABLE audits ADD COLUMN IF NOT EXISTS sa_number TEXT")
    cursor.execute("ALTER TABLE audits ADD COLUMN IF NOT EXISTS address TEXT")
    cursor.execute("ALTER TABLE audits ADD COLUMN IF NOT EXISTS record_scope TEXT NOT NULL DEFAULT 'oficial'")
    cursor.execute("ALTER TABLE audits ADD COLUMN IF NOT EXISTS audit_scope TEXT NOT NULL DEFAULT 'completa'")
    cursor.execute("ALTER TABLE audits ADD COLUMN IF NOT EXISTS technician_company_snapshot TEXT")
    cursor.execute("ALTER TABLE audits ADD COLUMN IF NOT EXISTS technician_supervisor_snapshot TEXT")
    cursor.execute("ALTER TABLE audits ADD COLUMN IF NOT EXISTS technician_center_snapshot TEXT")


def ensure_all_columns_postgres(cursor):
    """Super migracion idempotente. Agrega TODAS las columnas conocidas
    via ALTER TABLE ... ADD COLUMN IF NOT EXISTS. Es seguro ejecutarla
    multiples veces. Corrige la situacion donde la tabla existia desde
    antes y CREATE TABLE IF NOT EXISTS no agrego columnas nuevas."""
    # --- technicians ---
    try: ensure_technicians_columns_postgres(cursor)
    except Exception: pass
    # --- users ---
    try: ensure_users_columns_postgres(cursor)
    except Exception: pass
    # --- badge deliveries ---
    try: ensure_badge_deliveries_columns_postgres(cursor)
    except Exception: pass
    # --- audits ---
    try: ensure_audits_columns_postgres(cursor)
    except Exception: pass
    # --- audit_findings + events ---
    try: ensure_audit_findings_columns_postgres(cursor)
    except Exception: pass
    # --- tnps ---
    try: ensure_tnps_columns_postgres(cursor)
    except Exception: pass
    # --- qc ---
    try: ensure_qc_columns_postgres(cursor)
    except Exception: pass
    # --- vehicles columnas de vencimiento que se agregaron en updates posteriores ---
    try:
        cursor.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS insurance_expiry TEXT")
        cursor.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS extinguisher_expiry TEXT")
        cursor.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS gnc_expiry TEXT")
        cursor.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS rto_expiry TEXT")
        cursor.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS botiquin_expiry TEXT")
        cursor.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS review_date TEXT")
        cursor.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS assigned_employee_code TEXT")
        cursor.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS odometer_km INTEGER")
        cursor.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS unit_number TEXT")
    except Exception:
        pass
    # --- supervisors (phone/email) ---
    try:
        cursor.execute("ALTER TABLE supervisors ADD COLUMN IF NOT EXISTS phone TEXT")
        cursor.execute("ALTER TABLE supervisors ADD COLUMN IF NOT EXISTS email TEXT")
        cursor.execute("ALTER TABLE supervisors ADD COLUMN IF NOT EXISTS region TEXT")
    except Exception:
        pass
    # --- mobile_units ---
    try:
        cursor.execute("ALTER TABLE mobile_units ADD COLUMN IF NOT EXISTS notes TEXT")
    except Exception:
        pass
    # --- import_batches ---
    try:
        cursor.execute("ALTER TABLE import_batches ADD COLUMN IF NOT EXISTS scope_json TEXT")
        cursor.execute("ALTER TABLE import_batches ADD COLUMN IF NOT EXISTS can_rollback INTEGER NOT NULL DEFAULT 0")
        cursor.execute("ALTER TABLE import_batches ADD COLUMN IF NOT EXISTS rolled_back_at TIMESTAMPTZ")
        cursor.execute("ALTER TABLE import_batches ADD COLUMN IF NOT EXISTS rolled_back_by_user_id INTEGER REFERENCES users (id)")
        cursor.execute("ALTER TABLE import_batches ADD COLUMN IF NOT EXISTS error_message TEXT")
    except Exception:
        pass
    # --- audit_items columnas que pudieron faltar ---
    try:
        cursor.execute("ALTER TABLE audit_items ADD COLUMN IF NOT EXISTS expected_quantity INTEGER")
        cursor.execute("ALTER TABLE audit_items ADD COLUMN IF NOT EXISTS found_quantity INTEGER")
        cursor.execute("ALTER TABLE audit_items ADD COLUMN IF NOT EXISTS note TEXT")
        cursor.execute("ALTER TABLE audit_items ADD COLUMN IF NOT EXISTS evidence_path TEXT")
        cursor.execute("ALTER TABLE audit_items ADD COLUMN IF NOT EXISTS status TEXT")
        cursor.execute("ALTER TABLE audit_items ADD COLUMN IF NOT EXISTS score_percentage DOUBLE PRECISION NOT NULL DEFAULT 100")
    except Exception:
        pass
    # --- user_supervisor_scopes (por si la tabla existe sin is_active) ---
    try:
        cursor.execute("ALTER TABLE user_supervisor_scopes ADD COLUMN IF NOT EXISTS is_active INTEGER NOT NULL DEFAULT 1")
    except Exception:
        pass
    # --- equipment_inventory (por si faltan columnas de backup batch) ---
    try:
        cursor.execute("ALTER TABLE equipment_inventory ADD COLUMN IF NOT EXISTS batch_id INTEGER REFERENCES import_batches(id)")
    except Exception:
        pass
    # --- audit_finding_events (CREATE fallback) ---
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_finding_events (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                finding_id INTEGER NOT NULL REFERENCES audit_findings (id),
                actor_user_id INTEGER REFERENCES users (id),
                event_type TEXT NOT NULL,
                detail TEXT
            )
            """
        )
    except Exception:
        pass
    # --- technician_orders (CREATE fallback) ---
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS technician_orders (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                technician_id INTEGER NOT NULL REFERENCES technicians (id),
                ot_number TEXT NOT NULL,
                client_name TEXT,
                client_address TEXT,
                client_phone TEXT,
                notes TEXT,
                badge_delivery_id INTEGER REFERENCES technician_badge_deliveries (id),
                photo_1_path TEXT,
                photo_2_path TEXT,
                photo_3_path TEXT,
                edoc_pdf_path TEXT,
                edoc_generated_at TIMESTAMPTZ,
                status TEXT NOT NULL DEFAULT 'pending',
                is_photo_1_complete INTEGER NOT NULL DEFAULT 0,
                is_photo_2_complete INTEGER NOT NULL DEFAULT 0,
                is_edoc_complete INTEGER NOT NULL DEFAULT 0,
                UNIQUE(technician_id, ot_number)
            )
            """
        )
    except Exception:
        pass
    # --- technicians_phone_commune_team_region ya cubiertas en ensure_technicians_columns_postgres arriba


def ensure_audit_findings_columns_postgres(cursor):
    cursor.execute("ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS closure_criteria TEXT")
    cursor.execute("ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS effectiveness_due_date TEXT")
    cursor.execute("ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS effectiveness_status TEXT")
    cursor.execute("ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS effectiveness_notes TEXT")
    cursor.execute("ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS effectiveness_verified_at TIMESTAMPTZ")
    cursor.execute("ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS treatment_reason TEXT")
    cursor.execute("ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS treatment_note TEXT")
    cursor.execute("ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS treatment_next_step TEXT")
    cursor.execute("ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS treatment_commitment_date TEXT")
    cursor.execute(
        "ALTER TABLE audit_findings ADD COLUMN IF NOT EXISTS effectiveness_verified_by_user_id INTEGER REFERENCES users (id)"
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_finding_events (
            id SERIAL PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finding_id INTEGER NOT NULL REFERENCES audit_findings (id),
            actor_user_id INTEGER REFERENCES users (id),
            event_type TEXT NOT NULL,
            detail TEXT
        )
        """
    )


def ensure_tnps_columns_postgres(cursor):
    cursor.execute("ALTER TABLE tnps_responses ADD COLUMN IF NOT EXISTS qc_session_id INTEGER")
    cursor.execute("ALTER TABLE tnps_responses ADD COLUMN IF NOT EXISTS router_optimal_location INTEGER")
    cursor.execute("ALTER TABLE tnps_responses ADD COLUMN IF NOT EXISTS environment_clean_order INTEGER")
    cursor.execute("ALTER TABLE tnps_responses ADD COLUMN IF NOT EXISTS speedtest_done INTEGER")


def ensure_qc_columns_postgres(cursor):
    cursor.execute("ALTER TABLE qc_sessions ADD COLUMN IF NOT EXISTS photo_path TEXT")
    cursor.execute("ALTER TABLE qc_sessions ADD COLUMN IF NOT EXISTS qc_live_installation INTEGER")
    cursor.execute("ALTER TABLE qc_sessions ADD COLUMN IF NOT EXISTS installation_duration_minutes INTEGER")
    cursor.execute("ALTER TABLE qc_sessions ADD COLUMN IF NOT EXISTS cable_type TEXT")
    cursor.execute("ALTER TABLE qc_sessions ADD COLUMN IF NOT EXISTS cable_meters INTEGER")
    cursor.execute("UPDATE qc_sessions SET qc_live_installation = 0 WHERE qc_live_installation IS NULL")
    cursor.execute("ALTER TABLE qc_sessions ALTER COLUMN qc_live_installation SET DEFAULT 0")
    cursor.execute("ALTER TABLE qc_sessions ALTER COLUMN qc_live_installation SET NOT NULL")


def create_finding_event(finding_id, actor_user_id, event_type, detail=None, connection=None):
    safe_type = (event_type or "").strip().lower()
    if not safe_type:
        return False
    detail_value = None
    if detail is not None:
        if isinstance(detail, str):
            detail_value = detail.strip() or None
        else:
            detail_value = json.dumps(detail, ensure_ascii=False)

    active_connection = connection or get_db()
    active_connection.execute(
        """
        INSERT INTO audit_finding_events (finding_id, actor_user_id, event_type, detail)
        VALUES (?, ?, ?, ?)
        """,
        (finding_id, actor_user_id, safe_type, detail_value),
    )
    return True


def fetch_finding_events(finding_id, limit=100):
    created_at_expr = "audit_finding_events.created_at"
    rows = get_db().execute(
        f"""
        SELECT
            audit_finding_events.id,
            {created_at_expr} AS created_at,
            audit_finding_events.event_type,
            audit_finding_events.detail,
            users.username AS actor_username
        FROM audit_finding_events
        LEFT JOIN users ON users.id = audit_finding_events.actor_user_id
        WHERE audit_finding_events.finding_id = ?
        ORDER BY audit_finding_events.id DESC
        LIMIT ?
        """,
        (finding_id, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def ensure_vehicle_unit_numbers_normalized_sqlite(connection):
    """Normaliza unit_number de vehiculos ('142.0' -> '142')."""
    rows = connection.execute(
        "SELECT id, unit_number FROM vehicles WHERE unit_number IS NOT NULL"
    ).fetchall()
    for row in rows:
        raw = row["unit_number"] if hasattr(row, "keys") else row[1]
        normalized = normalize_unit_number(raw)
        if normalized == (raw or "").strip():
            continue
        vehicle_id = row["id"] if hasattr(row, "keys") else row[0]
        connection.execute(
            "UPDATE vehicles SET unit_number = ? WHERE id = ?",
            (normalized or None, vehicle_id),
        )


def ensure_vehicle_unit_numbers_normalized_postgres(cursor):
    """Normaliza unit_number de vehiculos ('142.0' -> '142').

    Un unit_number con decimales (ej. '142.0') rompe el CAST a INTEGER del
    ORDER BY de fetch_vehicles en Postgres y devuelve 500.
    """
    cursor.execute(
        "UPDATE vehicles "
        "SET unit_number = regexp_replace(unit_number, '[.,]0+$', '') "
        "WHERE unit_number ~ '^[0-9]+[.,]0+$'"
    )


def ensure_mobile_unit_codes_normalized_sqlite(connection):
    mobile_rows = connection.execute(
        "SELECT id, mobile_code FROM mobile_units ORDER BY id ASC"
    ).fetchall()
    if not mobile_rows:
        return

    normalized_groups = {}
    for row in mobile_rows:
        mobile_id = row["id"] if hasattr(row, "keys") else row[0]
        mobile_code = row["mobile_code"] if hasattr(row, "keys") else row[1]
        normalized_code = normalize_mobile_code(mobile_code)
        if not normalized_code or normalized_code == mobile_code:
            continue
        normalized_groups.setdefault(normalized_code, []).append((mobile_id, mobile_code))

    for normalized_code, entries in normalized_groups.items():
        existing = connection.execute(
            "SELECT id FROM mobile_units WHERE mobile_code = ?",
            (normalized_code,),
        ).fetchone()
        keep_id = (existing["id"] if hasattr(existing, "keys") else existing[0]) if existing else entries[0][0]

        for source_id, _source_code in entries:
            if source_id == keep_id:
                continue
            merge_mobile_unit_into_sqlite(connection, source_id, keep_id)
            connection.execute("DELETE FROM mobile_units WHERE id = ?", (source_id,))

        connection.execute(
            "UPDATE mobile_units SET mobile_code = ? WHERE id = ?",
            (normalized_code, keep_id),
        )
        normalize_storage_location_codes_for_mobile_sqlite(connection, keep_id, normalized_code)


def ensure_mobile_unit_codes_normalized_postgres(cursor):
    cursor.execute("SELECT id, mobile_code FROM mobile_units ORDER BY id ASC")
    rows = cursor.fetchall()
    if not rows:
        return

    normalized_groups = {}
    for row in rows:
        normalized_code = normalize_mobile_code(row["mobile_code"])
        if not normalized_code or normalized_code == row["mobile_code"]:
            continue
        normalized_groups.setdefault(normalized_code, []).append((row["id"], row["mobile_code"]))

    for normalized_code, entries in normalized_groups.items():
        cursor.execute(
            "SELECT id FROM mobile_units WHERE mobile_code = %s",
            (normalized_code,),
        )
        existing = cursor.fetchone()
        keep_id = existing["id"] if existing else entries[0][0]

        for source_id, _source_code in entries:
            if source_id == keep_id:
                continue
            cursor.execute(
                "UPDATE audits SET mobile_unit_id = %s WHERE mobile_unit_id = %s",
                (keep_id, source_id),
            )
            cursor.execute(
                "UPDATE equipment_inventory SET mobile_unit_id = %s WHERE mobile_unit_id = %s",
                (keep_id, source_id),
            )
            cursor.execute(
                "UPDATE storage_locations SET mobile_unit_id = %s WHERE mobile_unit_id = %s",
                (keep_id, source_id),
            )

            cursor.execute(
                "SELECT material_id, quantity FROM material_stock WHERE mobile_unit_id = %s",
                (source_id,),
            )
            stock_rows = cursor.fetchall()
            for stock_row in stock_rows:
                material_id = stock_row["material_id"]
                source_qty = stock_row["quantity"] or 0
                cursor.execute(
                    """
                    SELECT id, quantity
                    FROM material_stock
                    WHERE mobile_unit_id = %s AND material_id = %s
                    """,
                    (keep_id, material_id),
                )
                existing_stock = cursor.fetchone()
                if existing_stock:
                    target_qty = existing_stock["quantity"] or 0
                    cursor.execute(
                        "UPDATE material_stock SET quantity = %s WHERE id = %s",
                        (target_qty + source_qty, existing_stock["id"]),
                    )
                    cursor.execute(
                        "DELETE FROM material_stock WHERE mobile_unit_id = %s AND material_id = %s",
                        (source_id, material_id),
                    )

            cursor.execute(
                "UPDATE material_stock SET mobile_unit_id = %s WHERE mobile_unit_id = %s",
                (keep_id, source_id),
            )
            cursor.execute("DELETE FROM mobile_units WHERE id = %s", (source_id,))

        cursor.execute(
            "UPDATE mobile_units SET mobile_code = %s WHERE id = %s",
            (normalized_code, keep_id),
        )
        cursor.execute(
            "UPDATE storage_locations SET warehouse_code = %s WHERE mobile_unit_id = %s",
            (normalized_code, keep_id),
        )


def merge_mobile_unit_into_sqlite(connection, source_id, target_id):
    connection.execute(
        "UPDATE audits SET mobile_unit_id = ? WHERE mobile_unit_id = ?",
        (target_id, source_id),
    )
    connection.execute(
        "UPDATE equipment_inventory SET mobile_unit_id = ? WHERE mobile_unit_id = ?",
        (target_id, source_id),
    )
    connection.execute(
        "UPDATE storage_locations SET mobile_unit_id = ? WHERE mobile_unit_id = ?",
        (target_id, source_id),
    )

    stock_rows = connection.execute(
        "SELECT material_id, quantity FROM material_stock WHERE mobile_unit_id = ?",
        (source_id,),
    ).fetchall()
    for row in stock_rows:
        material_id = row["material_id"] if hasattr(row, "keys") else row[0]
        source_qty = (row["quantity"] if hasattr(row, "keys") else row[1]) or 0
        existing = connection.execute(
            "SELECT id, quantity FROM material_stock WHERE mobile_unit_id = ? AND material_id = ?",
            (target_id, material_id),
        ).fetchone()
        if existing:
            existing_id = existing["id"] if hasattr(existing, "keys") else existing[0]
            target_qty = (existing["quantity"] if hasattr(existing, "keys") else existing[1]) or 0
            connection.execute(
                "UPDATE material_stock SET quantity = ? WHERE id = ?",
                (target_qty + source_qty, existing_id),
            )
            connection.execute(
                "DELETE FROM material_stock WHERE mobile_unit_id = ? AND material_id = ?",
                (source_id, material_id),
            )

    connection.execute(
        "UPDATE material_stock SET mobile_unit_id = ? WHERE mobile_unit_id = ?",
        (target_id, source_id),
    )


def normalize_storage_location_codes_for_mobile_sqlite(connection, mobile_unit_id, normalized_code):
    rows = connection.execute(
        """
        SELECT id, center_name, warehouse_code
        FROM storage_locations
        WHERE mobile_unit_id = ?
        """,
        (mobile_unit_id,),
    ).fetchall()
    for row in rows:
        storage_id = row["id"] if hasattr(row, "keys") else row[0]
        center_name = row["center_name"] if hasattr(row, "keys") else row[1]
        warehouse_code = row["warehouse_code"] if hasattr(row, "keys") else row[2]
        if warehouse_code == normalized_code:
            continue
        if normalize_mobile_code(warehouse_code) != normalized_code:
            continue

        conflict = connection.execute(
            """
            SELECT id
            FROM storage_locations
            WHERE center_name = ? AND warehouse_code = ? AND id != ?
            """,
            (center_name, normalized_code, storage_id),
        ).fetchone()
        if conflict:
            connection.execute("DELETE FROM storage_locations WHERE id = ?", (storage_id,))
        else:
            connection.execute(
                "UPDATE storage_locations SET warehouse_code = ? WHERE id = ?",
                (normalized_code, storage_id),
            )


def seed_demo_data(connection):
    technician_count = connection.execute("SELECT COUNT(*) FROM technicians").fetchone()[0]
    if technician_count == 0:
        connection.executemany(
            """
            INSERT INTO technicians (name, employee_code, region, phone, commune, team, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("Carlos Mena", "TEC-001", "Valparaiso", "", "Valparaiso", "Cuadrilla Norte", 1),
                ("Pedro Soto", "TEC-002", "Quilpue", "", "Quilpue", "Cuadrilla Centro", 1),
            ],
        )

    vehicle_count = connection.execute("SELECT COUNT(*) FROM vehicles").fetchone()[0]
    if vehicle_count == 0:
        connection.executemany(
            """
            INSERT INTO vehicles (plate, brand, model, year, status, assigned_employee_code, review_date, insurance_expiry)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("ABCD-11", "Peugeot", "Partner", 2022, "activo", "TEC-001", "", ""),
                ("EFGH-22", "Citroen", "Berlingo", 2021, "activo", "TEC-002", "", ""),
            ],
        )

    mobile_count = connection.execute("SELECT COUNT(*) FROM mobile_units").fetchone()[0]
    if mobile_count == 0:
        tech_1 = connection.execute(
            "SELECT id FROM technicians WHERE employee_code = ?",
            ("TEC-001",),
        ).fetchone()
        tech_2 = connection.execute(
            "SELECT id FROM technicians WHERE employee_code = ?",
            ("TEC-002",),
        ).fetchone()
        connection.executemany(
            """
            INSERT INTO mobile_units (
                mobile_code,
                technician_id,
                user_name,
                warehouse_description,
                warehouse_type,
                is_enabled,
                notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "M-001",
                    tech_1[0] if tech_1 else None,
                    "Usuario demo 1",
                    "Movil tecnico demo 1",
                    "movil",
                    1,
                    "",
                ),
                (
                    "M-002",
                    tech_2[0] if tech_2 else None,
                    "Usuario demo 2",
                    "Movil tecnico demo 2",
                    "movil",
                    1,
                    "",
                ),
            ],
        )


def _correlative_code_key(value):
    """Clave de orden correlativa para legajos/codigos de movil.

    Los codigos numericos se ordenan por valor (100, 101, ..., 1000) y no como
    texto (que daba '100' < '1000' < '101'). Los alfanumericos (ej. 'ADamian')
    quedan al final, ordenados alfabeticamente, sin romper la correlatividad.
    """
    raw_code = str(value or "").strip()
    if not raw_code:
        return (2, 0, "")
    cleaned_code = normalize_mobile_code(raw_code) or raw_code
    try:
        return (0, int(cleaned_code), "")
    except (TypeError, ValueError):
        return (1, 0, cleaned_code.upper())


def fetch_technicians(limit=None):
    rows = get_db().execute(
        """
        SELECT id, name, employee_code, region, phone, commune, team, company_name, union_name, supervisor_name, center_name, is_active
        FROM technicians
        """
    ).fetchall()
    technicians = [dict(row) for row in rows]
    # Ordenado por legajo (como "Nueva auditoria": 1021 - MENDIETA VICTOR ALFONSO)
    # para que el auditor lo busque por numero y no alfabeticamente por nombre.
    technicians.sort(
        key=lambda t: (
            _correlative_code_key(t.get("employee_code")),
            (t.get("name") or "").strip().upper(),
        )
    )
    if limit:
        technicians = technicians[:limit]
    return technicians


def _try_add_vehicle_id_on(connection_cursor):
    """Intenta agregar vehicle_id a technicians en la conexion/cursor proveida.
    Retorna True si la columna existe (ahora o ya existia).
    Idempotente, nunca lanza excepcion.
    Se usa LA MISMA conexion que luego hara el SELECT/UPDATE, de modo que
    la transaccion vea la columna de inmediato (no hay problemas de snapshot
    entre conexiones distintas en PostgreSQL).
    """
    pg = is_postgres()
    if pg:
        try:
            connection_cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='technicians' AND column_name='vehicle_id'"
            )
            if connection_cursor.fetchone():
                return True
        except Exception:
            pass
        try:
            connection_cursor.execute("ALTER TABLE technicians ADD COLUMN IF NOT EXISTS vehicle_id INTEGER")
            try:
                connection_cursor.execute("COMMIT")
            except Exception:
                pass
            return True
        except Exception:
            try:
                connection_cursor.execute("ROLLBACK")
            except Exception:
                pass
            # Fallback: chequea denuevo si existe (puede haber sido agregado antes del rollback)
            try:
                connection_cursor.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='technicians' AND column_name='vehicle_id'"
                )
                if connection_cursor.fetchone():
                    return True
            except Exception:
                pass
            return False
    else:
        try:
            cols = []
            for r in connection_cursor.execute("PRAGMA table_info(technicians)").fetchall():
                try:
                    cols.append(r["name"])
                except Exception:
                    try:
                        cols.append(r[1])
                    except Exception:
                        pass
            if "vehicle_id" in cols:
                return True
        except Exception:
            pass
        try:
            connection_cursor.execute("ALTER TABLE technicians ADD COLUMN vehicle_id INTEGER")
            return True
        except Exception:
            return False


def fetch_technicians_for_export():
    # Usamos LA MISMA conexion que usaremos luego para el SELECT
    conn = get_db()
    # Intentamos migrar en este mismo cursor/connection (nada de abrir conexiones paralelas)
    try:
        if is_postgres():
            cur = conn.cursor()
            col_ok = _try_add_vehicle_id_on(cur)
            cur.close()
        else:
            col_ok = _try_add_vehicle_id_on(conn)
    except Exception:
        col_ok = False

    columns = ["employee_code","name","region","phone","commune","team","centro",
               "empresa","sindicato","supervisor","patente","grupo_sanguineo",
               "art","numero_emergencia","alergias","activo","movil"]

    def _map_row(row):
        # Robusto: dict(row), row[key], row[pos] en ese orden
        try:
            d = dict(row)
            if d:
                return {c: d.get(c) for c in columns}
        except Exception:
            pass
        try:
            return {c: row[c] for c in columns}
        except Exception:
            pass
        return {c: (row[i] if i < len(row) else None) for i, c in enumerate(columns)}

    # Query 1: con LEFT JOIN vehicles v ON v.id = t.vehicle_id (si la columna existe)
    if col_ok:
        sql_ok = """
            SELECT
                t.employee_code,
                t.name,
                t.region,
                t.phone,
                t.commune,
                t.team,
                t.center_name AS centro,
                t.company_name AS empresa,
                t.union_name AS sindicato,
                t.supervisor_name AS supervisor,
                v.plate AS patente,
                t.blood_group AS grupo_sanguineo,
                t.art_provider AS art,
                t.emergency_number AS numero_emergencia,
                t.allergies AS alergias,
                t.is_active AS activo,
                mu.mobile_code AS movil
            FROM technicians t
            LEFT JOIN vehicles v ON v.id = t.vehicle_id
            LEFT JOIN (
                SELECT mu.technician_id, MIN(mu.mobile_code) AS mobile_code
                FROM mobile_units mu
                GROUP BY mu.technician_id
            ) mu ON mu.technician_id = t.id
            ORDER BY t.employee_code ASC
        """
        try:
            rows = conn.execute(sql_ok).fetchall()
            return [_map_row(r) for r in rows]
        except Exception as exc_a:
            # Fallthrough (quizas la columna no existia realmente)
            try:
                if is_postgres():
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
            except Exception:
                pass
            err_a = str(exc_a).lower()
            if not ("vehicle_id" in err_a or "undefinedcolumn" in err_a or "column" in err_a):
                raise

    # Query 2: SIN JOIN vehicles (patente NULL). Funciona incluso sin vehicle_id.
    sql_fallback = """
        SELECT
            t.employee_code,
            t.name,
            t.region,
            t.phone,
            t.commune,
            t.team,
            t.center_name AS centro,
            t.company_name AS empresa,
            t.union_name AS sindicato,
            t.supervisor_name AS supervisor,
            CAST(NULL AS TEXT) AS patente,
            t.blood_group AS grupo_sanguineo,
            t.art_provider AS art,
            t.emergency_number AS numero_emergencia,
            t.allergies AS alergias,
            t.is_active AS activo,
            mu.mobile_code AS movil
        FROM technicians t
        LEFT JOIN (
            SELECT mu.technician_id, MIN(mu.mobile_code) AS mobile_code
            FROM mobile_units mu
            GROUP BY mu.technician_id
        ) mu ON mu.technician_id = t.id
        ORDER BY t.employee_code ASC
    """
    try:
        rows = conn.execute(sql_fallback).fetchall()
    except Exception as exc_b:
        try:
            if is_postgres():
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
        except Exception:
            pass
        raise exc_b
    out = []
    for r in rows:
        mapped = _map_row(r)
        # Forzar patente a None en el fallback (asegurar consistencia)
        mapped["patente"] = None
        out.append(mapped)
    return out


def fetch_vehicles_all(only_active=None, include_assigned_technician_name=True, sort_for_audit_ui=True):
    order_parts = []
    if sort_for_audit_ui:
        order_parts.append("CASE status WHEN 'activo' THEN 0 ELSE 1 END ASC")
        order_parts.append("CAST(unit_number AS INTEGER) NULLS LAST, unit_number ASC")
        order_parts.append("plate ASC")
    else:
        order_parts.append("plate ASC")
    safe_order = []
    if is_postgres():
        safe_order = list(order_parts)
    else:
        for clause in order_parts:
            if "NULLS LAST" in clause:
                safe_order.append(clause.replace("NULLS LAST", ""))
            else:
                safe_order.append(clause)
    where_clause = ""
    params = []
    if only_active:
        where_clause = "WHERE status = ?"
        params.append("activo")
    if include_assigned_technician_name:
        extra_column = """,
            (SELECT t.name FROM technicians t WHERE t.employee_code = v.assigned_employee_code AND COALESCE(t.is_active, 1) = 1 LIMIT 1) AS assigned_technician_name"""
    else:
        extra_column = ""
    sql = f"""
        SELECT v.id, v.plate, v.brand, v.model, v.year, v.status, v.unit_number, v.odometer_km,
               v.assigned_employee_code, v.review_date, v.insurance_expiry, v.extinguisher_expiry,
               v.gnc_expiry, v.rto_expiry, v.botiquin_expiry
               {extra_column}
        FROM vehicles v
        {where_clause}
        ORDER BY {", ".join(safe_order)}
    """
    rows = get_db().execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def update_vehicle_extinguisher_expiry(vehicle_id, expiry_date):
    connection = get_db()
    connection.execute(
        "UPDATE vehicles SET extinguisher_expiry = ? WHERE id = ?",
        (expiry_date, vehicle_id),
    )
    connection.commit()


def update_vehicle_insurance_expiry(vehicle_id, expiry_date):
    connection = get_db()
    connection.execute(
        "UPDATE vehicles SET insurance_expiry = ? WHERE id = ?",
        (expiry_date, vehicle_id),
    )
    connection.commit()


def update_vehicle_gnc_expiry(vehicle_id, expiry_date):
    connection = get_db()
    connection.execute(
        "UPDATE vehicles SET gnc_expiry = ? WHERE id = ?",
        (expiry_date, vehicle_id),
    )
    connection.commit()


def update_vehicle_rto_expiry(vehicle_id, expiry_date):
    connection = get_db()
    connection.execute(
        "UPDATE vehicles SET rto_expiry = ? WHERE id = ?",
        (expiry_date, vehicle_id),
    )
    connection.commit()


def update_vehicle_botiquin_expiry(vehicle_id, expiry_date):
    connection = get_db()
    connection.execute(
        "UPDATE vehicles SET botiquin_expiry = ? WHERE id = ?",
        (expiry_date, vehicle_id),
    )
    connection.commit()


def fetch_mobile_units():
    rows = get_db().execute(
        """
        SELECT DISTINCT
            mu.id,
            mu.mobile_code,
            COALESCE(
                mu.technician_id,
                (
                    SELECT t2.id
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mu.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS technician_id,
            mu.user_name,
            mu.warehouse_description,
            mu.warehouse_type,
            mu.is_enabled,
            mu.notes,
            COALESCE(
                t.name,
                (
                    SELECT t2.name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mu.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                ),
                mu.user_name
            ) AS technician_name,
            COALESCE(
                t.center_name,
                (
                    SELECT t2.center_name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mu.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS technician_center_name,
            COALESCE(
                t.supervisor_name,
                (
                    SELECT t2.supervisor_name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mu.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS technician_supervisor_name,
            COALESCE(
                t.company_name,
                (
                    SELECT t2.company_name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mu.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS technician_company_name,
            COALESCE(
                t.union_name,
                (
                    SELECT t2.union_name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mu.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS technician_union_name,
            COALESCE(
                t.region,
                (
                    SELECT t2.region
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mu.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS technician_region,
            (
                SELECT sl.center_name
                FROM storage_locations sl
                WHERE (
                    sl.mobile_unit_id = mu.id
                    OR sl.warehouse_code = mu.mobile_code
                )
                    AND sl.is_enabled = 1
                ORDER BY
                    CASE WHEN LOWER(COALESCE(sl.warehouse_type, '')) = 'movil' THEN 0 ELSE 1 END,
                    sl.id DESC
                LIMIT 1
            ) AS storage_center_name,
            COALESCE(
                t.employee_code,
                (
                    SELECT t2.employee_code
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mu.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                ),
                mu.mobile_code
            ) AS employee_code,
            0 AS _is_virtual
        FROM mobile_units mu
        LEFT JOIN technicians t ON t.id = mu.technician_id
        WHERE COALESCE(mu.is_enabled, 1) = 1
        UNION ALL
        SELECT
            -t.id AS id,
            t.employee_code AS mobile_code,
            t.id AS technician_id,
            t.name AS user_name,
            NULL AS warehouse_description,
            'movil' AS warehouse_type,
            1 AS is_enabled,
            'Tecnico sin movil asignado' AS notes,
            t.name AS technician_name,
            t.center_name AS technician_center_name,
            t.supervisor_name AS technician_supervisor_name,
            t.company_name AS technician_company_name,
            t.union_name AS technician_union_name,
            t.region AS technician_region,
            (
                SELECT sl.center_name
                FROM storage_locations sl
                WHERE sl.warehouse_code = t.employee_code
                    AND sl.is_enabled = 1
                ORDER BY
                    CASE WHEN LOWER(COALESCE(sl.warehouse_type, '')) = 'movil' THEN 0 ELSE 1 END,
                    sl.id DESC
                LIMIT 1
            ) AS storage_center_name,
            t.employee_code,
            1 AS _is_virtual
        FROM technicians t
        WHERE COALESCE(t.is_active, 1) = 1
            AND NOT EXISTS (
                SELECT 1
                FROM mobile_units mu2
                WHERE mu2.technician_id = t.id
                    AND COALESCE(mu2.is_enabled, 1) = 1
            )
        ORDER BY mobile_code ASC
        """
    ).fetchall()
    mobile_units = [dict(row) for row in rows]
    # Reordenamos en Python para que el codigo de movil/legajo salga correlativo
    # (100, 101, ..., 1000) y no como texto ('100' < '1000' < '101').
    mobile_units.sort(
        key=lambda unit: (
            _correlative_code_key(unit.get("mobile_code")),
            (unit.get("technician_name") or unit.get("user_name") or "").strip().upper(),
        )
    )
    return mobile_units


def fetch_mobile_unit_detail(mobile_code):
    row = get_db().execute(
        """
        SELECT
            mobile_units.id,
            mobile_units.mobile_code,
            mobile_units.user_name,
            mobile_units.warehouse_description,
            mobile_units.warehouse_type,
            mobile_units.is_enabled,
            mobile_units.notes,
            COALESCE(
                mobile_units.technician_id,
                (
                    SELECT t2.id
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS technician_id,
            COALESCE(
                technicians.name,
                (
                    SELECT t2.name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                ),
                mobile_units.user_name
            ) AS technician_name,
            COALESCE(
                technicians.employee_code,
                (
                    SELECT t2.employee_code
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                ),
                mobile_units.mobile_code
            ) AS employee_code,
            COALESCE(
                technicians.phone,
                (
                    SELECT t2.phone
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS phone,
            COALESCE(
                technicians.region,
                (
                    SELECT t2.region
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS region,
            COALESCE(
                technicians.commune,
                (
                    SELECT t2.commune
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS commune,
            COALESCE(
                technicians.team,
                (
                    SELECT t2.team
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS team,
            COALESCE(
                technicians.company_name,
                (
                    SELECT t2.company_name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS company_name,
            COALESCE(
                technicians.union_name,
                (
                    SELECT t2.union_name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS union_name,
            COALESCE(
                technicians.supervisor_name,
                (
                    SELECT t2.supervisor_name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS supervisor_name,
            COALESCE(
                technicians.center_name,
                (
                    SELECT t2.center_name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS center_name
        FROM mobile_units
        LEFT JOIN technicians ON technicians.id = mobile_units.technician_id
        WHERE mobile_units.mobile_code = ?
        """,
        (mobile_code,),
    ).fetchone()
    return dict(row) if row else None


def fetch_mobile_unit_by_id(mobile_unit_id):
    row = get_db().execute(
        """
        SELECT
            mobile_units.id,
            mobile_units.mobile_code,
            mobile_units.user_name,
            mobile_units.warehouse_description,
            mobile_units.warehouse_type,
            mobile_units.is_enabled,
            mobile_units.notes,
            COALESCE(
                mobile_units.technician_id,
                (
                    SELECT t2.id
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                )
            ) AS technician_id,
            COALESCE(
                technicians.name,
                (
                    SELECT t2.name
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                ),
                mobile_units.user_name
            ) AS technician_name,
            COALESCE(
                technicians.employee_code,
                (
                    SELECT t2.employee_code
                    FROM technicians t2
                    WHERE COALESCE(t2.is_active, 1) = 1
                        AND t2.employee_code = mobile_units.mobile_code
                    ORDER BY t2.id DESC
                    LIMIT 1
                ),
                mobile_units.mobile_code
            ) AS employee_code
        FROM mobile_units
        LEFT JOIN technicians ON technicians.id = mobile_units.technician_id
        WHERE mobile_units.id = ?
        """,
        (mobile_unit_id,),
    ).fetchone()
    return dict(row) if row else None


def fetch_mobile_unit_by_any_id(mobile_unit_id):
    try:
        nid = int(mobile_unit_id)
    except (TypeError, ValueError):
        return None
    if nid >= 0:
        return fetch_mobile_unit_by_id(nid)
    technician_id = -nid
    row = get_db().execute(
        """
        SELECT
            -t.id AS id,
            t.employee_code AS mobile_code,
            t.name AS user_name,
            NULL AS warehouse_description,
            'movil' AS warehouse_type,
            1 AS is_enabled,
            'Tecnico sin movil asignado' AS notes,
            t.id AS technician_id,
            t.name AS technician_name,
            t.employee_code,
            1 AS _is_virtual
        FROM technicians t
        WHERE t.id = ? AND COALESCE(t.is_active, 1) = 1
        """,
        (technician_id,),
    ).fetchone()
    return dict(row) if row else None


def update_mobile_unit_technician(mobile_code, technician_id):
    connection = get_db()
    connection.execute(
        """
        UPDATE mobile_units
        SET technician_id = ?
        WHERE mobile_code = ?
        """,
        (technician_id, mobile_code),
    )
    connection.commit()


def fetch_mobile_overview_stats(mobile_code):
    row = get_db().execute(
        """
        SELECT
            (SELECT COUNT(*) FROM storage_locations WHERE storage_locations.warehouse_code = ?) AS storage_count,
            (SELECT COUNT(*) FROM equipment_inventory WHERE equipment_inventory.warehouse_code = ?) AS equipment_count,
            (
                SELECT COUNT(DISTINCT material_stock.material_id)
                FROM material_stock
                INNER JOIN mobile_units ON mobile_units.id = material_stock.mobile_unit_id
                WHERE mobile_units.mobile_code = ?
            ) AS materials_count,
            (
                SELECT COALESCE(SUM(material_stock.quantity), 0)
                FROM material_stock
                INNER JOIN mobile_units ON mobile_units.id = material_stock.mobile_unit_id
                WHERE mobile_units.mobile_code = ?
            ) AS stock_units_count
        """,
        (mobile_code, mobile_code, mobile_code, mobile_code),
    ).fetchone()
    return dict(row)


def fetch_mobile_storage_locations(mobile_code):
    rows = get_db().execute(
        """
        SELECT
            center_name,
            warehouse_code,
            warehouse_name,
            warehouse_type,
            user_name,
            is_enabled
        FROM storage_locations
        WHERE warehouse_code = ?
        ORDER BY center_name ASC, warehouse_name ASC
        """,
        (mobile_code,),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_mobile_equipment(mobile_code, limit=100):
    rows = get_db().execute(
        """
        SELECT
            center_name,
            warehouse_name,
            material_code,
            material_name,
            serial_number
        FROM equipment_inventory
        WHERE warehouse_code = ?
        ORDER BY material_name ASC, serial_number ASC
        LIMIT ?
        """,
        (mobile_code, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_mobile_material_stock(mobile_code, limit=200):
    rows = get_db().execute(
        """
        SELECT
            materials.material_code,
            materials.material_name,
            material_stock.quantity
        FROM material_stock
        INNER JOIN materials ON materials.id = material_stock.material_id
        INNER JOIN mobile_units ON mobile_units.id = material_stock.mobile_unit_id
        WHERE mobile_units.mobile_code = ?
        ORDER BY materials.material_name ASC
        LIMIT ?
        """,
        (mobile_code, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_mobile_related_audits(mobile_code, limit=20, auditor_user_id=None):
    mobile = fetch_mobile_unit_detail(mobile_code)
    technician_id = mobile["technician_id"] if mobile else None
    mobile_unit_id = mobile["id"] if mobile else None
    auditor_filter_sql = ""
    auditor_filter_params = ()
    if auditor_user_id is not None:
        auditor_filter_sql = " AND audits.auditor_user_id = ?"
        auditor_filter_params = (auditor_user_id,)

    visibility_filter_sql = " AND COALESCE(audits.record_scope, ?) = ?"
    visibility_filter_params = (AUDIT_SCOPE_OFFICIAL, AUDIT_SCOPE_OFFICIAL)

    official_from_date = get_audit_official_from_date()
    cutoff_sql = ""
    cutoff_params = ()
    if official_from_date:
        cutoff_sql = " AND audits.audit_date >= ?"
        cutoff_params = (official_from_date,)

    if technician_id is None:
        rows = get_db().execute(
            f"""
            SELECT
                audits.id,
                audits.audit_date,
                audits.location,
                audits.installation_type,
                audits.total_score,
                audits.result_status,
                audit_mobile.mobile_code,
                COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
                vehicles.plate AS vehicle_plate
            FROM audits
            LEFT JOIN mobile_units AS audit_mobile ON audit_mobile.id = audits.mobile_unit_id
            LEFT JOIN technicians ON technicians.id = audits.technician_id
            INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
            WHERE audits.mobile_unit_id = ?{visibility_filter_sql}{cutoff_sql}{auditor_filter_sql}
            ORDER BY audits.created_at DESC
            LIMIT ?
            """,
            (
                mobile_unit_id,
                *visibility_filter_params,
                *cutoff_params,
                *auditor_filter_params,
                limit,
            ),
        ).fetchall()
    else:
        rows = get_db().execute(
            f"""
            SELECT
                audits.id,
                audits.audit_date,
                audits.location,
                audits.installation_type,
                audits.total_score,
                audits.result_status,
                audit_mobile.mobile_code,
                COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
                vehicles.plate AS vehicle_plate
            FROM audits
            LEFT JOIN mobile_units AS audit_mobile ON audit_mobile.id = audits.mobile_unit_id
            LEFT JOIN technicians ON technicians.id = audits.technician_id
            INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
            WHERE (audits.mobile_unit_id = ? OR audits.technician_id = ?){visibility_filter_sql}{cutoff_sql}{auditor_filter_sql}
            ORDER BY audits.created_at DESC
            LIMIT ?
            """,
            (
                mobile_unit_id,
                technician_id,
                *visibility_filter_params,
                *cutoff_params,
                *auditor_filter_params,
                limit,
            ),
        ).fetchall()
    return [dict(row) for row in rows]


def fetch_mobile_audit_context(mobile_unit_id, equipment_limit=None, stock_limit=None):
    mobile = fetch_mobile_unit_by_any_id(mobile_unit_id)
    if not mobile:
        return None
    is_virtual = bool(mobile.get("_is_virtual")) or int(mobile.get("id") or 0) < 0
    warehouse_code = mobile.get("mobile_code")
    mu_id_arg = None if is_virtual else mobile_unit_id

    summary_row = get_db().execute(
        """
        SELECT
            (
                SELECT COUNT(*)
                FROM equipment_inventory
                WHERE (mobile_unit_id = ? OR (warehouse_code IS NOT NULL AND warehouse_code = ?))
            ) AS equipment_count,
            (
                SELECT COUNT(*)
                FROM material_stock
                WHERE (mobile_unit_id = ? OR EXISTS (
                    SELECT 1 FROM mobile_units mu
                    WHERE mu.id = material_stock.mobile_unit_id AND mu.mobile_code = ?
                ))
            ) AS stock_item_count,
            (
                SELECT COALESCE(SUM(quantity), 0)
                FROM material_stock
                WHERE (mobile_unit_id = ? OR EXISTS (
                    SELECT 1 FROM mobile_units mu
                    WHERE mu.id = material_stock.mobile_unit_id AND mu.mobile_code = ?
                ))
            ) AS stock_units_count
        """,
        (mu_id_arg, warehouse_code, mu_id_arg, warehouse_code, mu_id_arg, warehouse_code),
    ).fetchone()

    if equipment_limit is None:
        equipment_rows = get_db().execute(
            """
            SELECT
                center_name,
                warehouse_name,
                material_code,
                material_name,
                serial_number
            FROM equipment_inventory
            WHERE (mobile_unit_id = ? OR (warehouse_code IS NOT NULL AND warehouse_code = ?))
            ORDER BY material_name ASC, serial_number ASC
            """,
            (mu_id_arg, warehouse_code),
        ).fetchall()
    else:
        equipment_rows = get_db().execute(
            """
            SELECT
                center_name,
                warehouse_name,
                material_code,
                material_name,
                serial_number
            FROM equipment_inventory
            WHERE (mobile_unit_id = ? OR (warehouse_code IS NOT NULL AND warehouse_code = ?))
            ORDER BY material_name ASC, serial_number ASC
            LIMIT ?
            """,
            (mu_id_arg, warehouse_code, equipment_limit),
        ).fetchall()

    if stock_limit is None:
        stock_rows = get_db().execute(
            """
            SELECT
                materials.material_code,
                materials.material_name,
                material_stock.quantity
            FROM material_stock
            INNER JOIN materials ON materials.id = material_stock.material_id
            WHERE (material_stock.mobile_unit_id = ? OR EXISTS (
                SELECT 1 FROM mobile_units mu
                WHERE mu.id = material_stock.mobile_unit_id AND mu.mobile_code = ?
            ))
            ORDER BY materials.material_name ASC
            """,
            (mu_id_arg, warehouse_code),
        ).fetchall()
    else:
        stock_rows = get_db().execute(
            """
            SELECT
                materials.material_code,
                materials.material_name,
                material_stock.quantity
            FROM material_stock
            INNER JOIN materials ON materials.id = material_stock.material_id
            WHERE (material_stock.mobile_unit_id = ? OR EXISTS (
                SELECT 1 FROM mobile_units mu
                WHERE mu.id = material_stock.mobile_unit_id AND mu.mobile_code = ?
            ))
            ORDER BY materials.material_name ASC
            LIMIT ?
            """,
            (mu_id_arg, warehouse_code, stock_limit),
        ).fetchall()

    search_rows = get_db().execute(
        """
        SELECT material_name AS name
        FROM equipment_inventory
        WHERE (mobile_unit_id = ? OR (warehouse_code IS NOT NULL AND warehouse_code = ?))
        UNION ALL
        SELECT material_code AS name
        FROM equipment_inventory
        WHERE (mobile_unit_id = ? OR (warehouse_code IS NOT NULL AND warehouse_code = ?))
        UNION ALL
        SELECT materials.material_name AS name
        FROM material_stock
        INNER JOIN materials ON materials.id = material_stock.material_id
        WHERE (material_stock.mobile_unit_id = ? OR EXISTS (
            SELECT 1 FROM mobile_units mu
            WHERE mu.id = material_stock.mobile_unit_id AND mu.mobile_code = ?
        ))
        UNION ALL
        SELECT materials.material_code AS name
        FROM material_stock
        INNER JOIN materials ON materials.id = material_stock.material_id
        WHERE (material_stock.mobile_unit_id = ? OR EXISTS (
            SELECT 1 FROM mobile_units mu
            WHERE mu.id = material_stock.mobile_unit_id AND mu.mobile_code = ?
        ))
        """,
        (mu_id_arg, warehouse_code, mu_id_arg, warehouse_code, mu_id_arg, warehouse_code, mu_id_arg, warehouse_code),
    ).fetchall()

    summary = dict(summary_row)
    tool_matches = detect_tool_matches([row["name"] for row in search_rows])
    stock_payload = [dict(row) for row in stock_rows]
    def stock_sort_key(row):
        material_name = row.get("material_name")
        normalized_name = normalize_material_name(material_name)
        priority_idx = _audit_material_stock_priority_index(material_name)
        if priority_idx is None:
            return (1, normalized_name)
        return (0, priority_idx, normalized_name)

    stock_payload.sort(key=stock_sort_key)

    return {
        "mobile": mobile,
        "summary": summary,
        "equipment_rows": [dict(row) for row in equipment_rows],
        "_debug_equipment_rows": [dict(row) for row in equipment_rows], # DEBUG: Para inspeccionar los datos de seriales
        "stock_rows": stock_payload,
        "tool_matches": tool_matches,
        "alerts": build_mobile_audit_alerts(mobile, summary, tool_matches),
    }


def fetch_vehicles_by_employee_code(employee_code):
    if not employee_code:
        return []

    rows = get_db().execute(
        """
        SELECT
            plate,
            brand,
            model,
            year,
            status,
            review_date,
            insurance_expiry
        FROM vehicles
        WHERE assigned_employee_code = ?
        ORDER BY plate ASC
        """,
        (employee_code,),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_materials_summary(limit=15):
    rows = get_db().execute(
        """
        SELECT
            materials.id,
            materials.material_code,
            materials.material_name,
            COALESCE(SUM(material_stock.quantity), 0) AS total_quantity,
            COUNT(DISTINCT material_stock.mobile_unit_id) AS mobile_count
        FROM materials
        LEFT JOIN material_stock ON material_stock.material_id = materials.id
        GROUP BY materials.id, materials.material_code, materials.material_name
        ORDER BY materials.material_name ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_material_catalog(limit=3000):
    rows = get_db().execute(
        """
        SELECT
            material_code,
            material_name
        FROM materials
        WHERE material_code IS NOT NULL AND material_code != ''
        ORDER BY material_name ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_material_by_code(material_code):
    code = (material_code or "").strip()
    if not code:
        return None
    row = get_db().execute(
        """
        SELECT material_code, material_name
        FROM materials
        WHERE material_code = ?
        LIMIT 1
        """,
        (code,),
    ).fetchone()
    return dict(row) if row else None


def fetch_storage_locations_summary(limit=15):
    rows = get_db().execute(
        """
        SELECT
            storage_locations.id,
            storage_locations.center_name,
            storage_locations.warehouse_code,
            storage_locations.warehouse_name,
            storage_locations.user_name,
            storage_locations.warehouse_type,
            storage_locations.is_enabled,
            mobile_units.mobile_code
        FROM storage_locations
        INNER JOIN mobile_units ON mobile_units.id = storage_locations.mobile_unit_id
        ORDER BY storage_locations.center_name ASC, storage_locations.warehouse_code ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_equipment_summary(limit=15):
    rows = get_db().execute(
        """
        SELECT
            center_name,
            warehouse_code,
            material_code,
            material_name,
            COUNT(*) AS serial_count
        FROM equipment_inventory
        GROUP BY center_name, warehouse_code, material_code, material_name
        ORDER BY serial_count DESC, material_name ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def _storage_locations_filter_clause(filters):
    clause = ""
    params = []

    search_term = (filters.get("q") or "").strip()
    if search_term:
        clause += """
            AND (
                storage_locations.center_name LIKE ?
                OR storage_locations.warehouse_code LIKE ?
                OR storage_locations.warehouse_name LIKE ?
                OR storage_locations.user_name LIKE ?
                OR mobile_units.mobile_code LIKE ?
            )
        """
        like_value = f"%{search_term}%"
        params.extend([like_value, like_value, like_value, like_value, like_value])

    if filters.get("center"):
        clause += " AND storage_locations.center_name = ?"
        params.append(filters["center"])

    if filters.get("warehouse_code"):
        clause += " AND storage_locations.warehouse_code = ?"
        params.append(filters["warehouse_code"])

    if filters.get("warehouse_type"):
        clause += " AND storage_locations.warehouse_type = ?"
        params.append(filters["warehouse_type"])

    if filters.get("enabled") in {"0", "1"}:
        clause += " AND storage_locations.is_enabled = ?"
        params.append(int(filters["enabled"]))

    return clause, params


def fetch_storage_locations(filters=None):
    filters = filters or {}
    clause, params = _storage_locations_filter_clause(filters)
    query = f"""
        SELECT
            storage_locations.id,
            storage_locations.center_name,
            storage_locations.warehouse_code,
            storage_locations.warehouse_name,
            storage_locations.user_name,
            storage_locations.warehouse_type,
            storage_locations.is_enabled,
            mobile_units.mobile_code
        FROM storage_locations
        INNER JOIN mobile_units ON mobile_units.id = storage_locations.mobile_unit_id
        WHERE 1 = 1
        {clause}
        ORDER BY storage_locations.center_name ASC, storage_locations.warehouse_code ASC
    """
    rows = get_db().execute(query, params).fetchall()
    return [dict(row) for row in rows]


def fetch_storage_location_center_groups(filters=None, limit=None, offset=None):
    filters = filters or {}
    clause, params = _storage_locations_filter_clause(filters)
    query = f"""
        SELECT
            storage_locations.center_name,
            COUNT(DISTINCT storage_locations.warehouse_code) AS warehouse_count,
            COUNT(*) AS mobile_count,
            SUM(CASE WHEN storage_locations.is_enabled = 1 THEN 1 ELSE 0 END) AS enabled_count
        FROM storage_locations
        INNER JOIN mobile_units ON mobile_units.id = storage_locations.mobile_unit_id
        WHERE 1 = 1
        {clause}
        GROUP BY storage_locations.center_name
        ORDER BY storage_locations.center_name ASC
    """
    if limit is not None:
        query += " LIMIT ?"
        params.append(int(limit))
        if offset is not None:
            query += " OFFSET ?"
            params.append(int(offset))

    rows = get_db().execute(query, params).fetchall()
    return [dict(row) for row in rows]


def fetch_storage_location_center_group_stats(filters=None):
    filters = filters or {}
    clause, params = _storage_locations_filter_clause(filters)
    query = f"""
        SELECT
            COUNT(*) AS group_count,
            COALESCE(SUM(warehouse_count), 0) AS warehouse_total,
            COALESCE(SUM(mobile_count), 0) AS mobile_total
        FROM (
            SELECT
                COUNT(DISTINCT storage_locations.warehouse_code) AS warehouse_count,
                COUNT(*) AS mobile_count
            FROM storage_locations
            INNER JOIN mobile_units ON mobile_units.id = storage_locations.mobile_unit_id
            WHERE 1 = 1
            {clause}
            GROUP BY storage_locations.center_name
        ) AS grouped
    """
    row = get_db().execute(query, params).fetchone()
    if not row:
        return {"group_count": 0, "warehouse_total": 0, "mobile_total": 0}
    return {
        "group_count": row["group_count"] or 0,
        "warehouse_total": row["warehouse_total"] or 0,
        "mobile_total": row["mobile_total"] or 0,
    }


def fetch_equipment_inventory(filters=None):
    filters = filters or {}
    query = """
        SELECT
            equipment_inventory.id,
            equipment_inventory.center_name,
            equipment_inventory.warehouse_code,
            equipment_inventory.warehouse_name,
            equipment_inventory.material_code,
            equipment_inventory.material_name,
            equipment_inventory.serial_number,
            mobile_units.mobile_code
        FROM equipment_inventory
        LEFT JOIN mobile_units ON mobile_units.id = equipment_inventory.mobile_unit_id
        WHERE 1 = 1
    """
    params = []

    search_term = (filters.get("q") or "").strip()
    if search_term:
        query += """
            AND (
                equipment_inventory.serial_number LIKE ?
                OR equipment_inventory.material_code LIKE ?
                OR equipment_inventory.material_name LIKE ?
                OR equipment_inventory.warehouse_code LIKE ?
                OR equipment_inventory.warehouse_name LIKE ?
            )
        """
        like_value = f"%{search_term}%"
        params.extend([like_value, like_value, like_value, like_value, like_value])

    if filters.get("center"):
        query += " AND equipment_inventory.center_name = ?"
        params.append(filters["center"])

    if filters.get("warehouse_code"):
        query += " AND equipment_inventory.warehouse_code = ?"
        params.append(filters["warehouse_code"])

    if filters.get("material_code"):
        query += " AND equipment_inventory.material_code = ?"
        params.append(filters["material_code"])

    query += " ORDER BY equipment_inventory.center_name ASC, equipment_inventory.warehouse_code ASC, equipment_inventory.material_name ASC"
    rows = get_db().execute(query, params).fetchall()
    return [dict(row) for row in rows]


def _equipment_inventory_filter_clause(filters):
    clause = ""
    params = []

    search_term = (filters.get("q") or "").strip()
    if search_term:
        clause += """
            AND (
                equipment_inventory.serial_number LIKE ?
                OR equipment_inventory.material_code LIKE ?
                OR equipment_inventory.material_name LIKE ?
                OR equipment_inventory.warehouse_code LIKE ?
                OR equipment_inventory.warehouse_name LIKE ?
            )
        """
        like_value = f"%{search_term}%"
        params.extend([like_value, like_value, like_value, like_value, like_value])

    if filters.get("center"):
        clause += " AND equipment_inventory.center_name = ?"
        params.append(filters["center"])

    if filters.get("warehouse_code"):
        clause += " AND equipment_inventory.warehouse_code = ?"
        params.append(filters["warehouse_code"])

    return clause, params


def fetch_equipment_inventory_groups(filters=None, limit=None, offset=None):
    filters = filters or {}
    clause, params = _equipment_inventory_filter_clause(filters)
    query = f"""
        SELECT
            equipment_inventory.center_name,
            equipment_inventory.warehouse_code,
            equipment_inventory.warehouse_name,
            equipment_inventory.material_code,
            equipment_inventory.material_name,
            COUNT(*) AS serial_count
        FROM equipment_inventory
        WHERE 1 = 1
        {clause}
        GROUP BY
            equipment_inventory.center_name,
            equipment_inventory.warehouse_code,
            equipment_inventory.warehouse_name,
            equipment_inventory.material_code,
            equipment_inventory.material_name
        ORDER BY
            equipment_inventory.center_name ASC,
            equipment_inventory.warehouse_code ASC,
            equipment_inventory.material_name ASC
    """
    if limit is not None:
        query += " LIMIT ?"
        params.append(int(limit))
        if offset is not None:
            query += " OFFSET ?"
            params.append(int(offset))

    rows = get_db().execute(query, params).fetchall()
    return [dict(row) for row in rows]


def fetch_equipment_inventory_group_stats(filters=None):
    filters = filters or {}
    clause, params = _equipment_inventory_filter_clause(filters)
    query = f"""
        SELECT
            COUNT(*) AS group_count,
            COALESCE(SUM(serial_count), 0) AS serial_total
        FROM (
            SELECT COUNT(*) AS serial_count
            FROM equipment_inventory
            WHERE 1 = 1
            {clause}
            GROUP BY
                equipment_inventory.center_name,
                equipment_inventory.warehouse_code,
                equipment_inventory.warehouse_name,
                equipment_inventory.material_code,
                equipment_inventory.material_name
        ) AS grouped
    """
    row = get_db().execute(query, params).fetchone()
    if not row:
        return {"group_count": 0, "serial_total": 0}
    return {
        "group_count": row["group_count"] or 0,
        "serial_total": row["serial_total"] or 0,
    }



def fetch_material_stock_rows(filters=None):
    filters = filters or {}
    query = """
        SELECT
            materials.material_code,
            materials.material_name,
            mobile_units.mobile_code,
            material_stock.quantity,
            mobile_units.user_name,
            mobile_units.warehouse_description
        FROM material_stock
        INNER JOIN materials ON materials.id = material_stock.material_id
        INNER JOIN mobile_units ON mobile_units.id = material_stock.mobile_unit_id
        WHERE 1 = 1
    """
    params = []

    search_term = (filters.get("q") or "").strip()
    if search_term:
        query += """
            AND (
                materials.material_code LIKE ?
                OR materials.material_name LIKE ?
                OR mobile_units.mobile_code LIKE ?
                OR mobile_units.user_name LIKE ?
            )
        """
        like_value = f"%{search_term}%"
        params.extend([like_value, like_value, like_value, like_value])

    if filters.get("mobile_code"):
        query += " AND mobile_units.mobile_code = ?"
        params.append(filters["mobile_code"])

    query += " ORDER BY materials.material_name ASC, mobile_units.mobile_code ASC"
    rows = get_db().execute(query, params).fetchall()
    return [dict(row) for row in rows]


def _material_stock_filter_clause(filters):
    clause = ""
    params = []

    search_term = (filters.get("q") or "").strip()
    if search_term:
        clause += """
            AND (
                materials.material_code LIKE ?
                OR materials.material_name LIKE ?
                OR mobile_units.mobile_code LIKE ?
                OR mobile_units.user_name LIKE ?
            )
        """
        like_value = f"%{search_term}%"
        params.extend([like_value, like_value, like_value, like_value])

    if filters.get("mobile_code"):
        clause += " AND mobile_units.mobile_code = ?"
        params.append(filters["mobile_code"])

    return clause, params


def fetch_material_stock_groups(filters=None, limit=None, offset=None):
    filters = filters or {}
    clause, params = _material_stock_filter_clause(filters)
    query = f"""
        SELECT
            mobile_units.mobile_code,
            mobile_units.user_name,
            mobile_units.warehouse_description,
            COUNT(DISTINCT material_stock.material_id) AS material_count,
            COALESCE(SUM(material_stock.quantity), 0) AS total_quantity
        FROM material_stock
        INNER JOIN materials ON materials.id = material_stock.material_id
        INNER JOIN mobile_units ON mobile_units.id = material_stock.mobile_unit_id
        WHERE 1 = 1
        {clause}
        GROUP BY mobile_units.id
        ORDER BY mobile_units.mobile_code ASC
    """
    if limit is not None:
        query += " LIMIT ?"
        params.append(int(limit))
        if offset is not None:
            query += " OFFSET ?"
            params.append(int(offset))

    rows = get_db().execute(query, params).fetchall()
    return [dict(row) for row in rows]


def fetch_material_stock_group_stats(filters=None):
    filters = filters or {}
    clause, params = _material_stock_filter_clause(filters)
    query = f"""
        SELECT
            COUNT(*) AS group_count,
            COALESCE(SUM(total_quantity), 0) AS quantity_total
        FROM (
            SELECT SUM(material_stock.quantity) AS total_quantity
            FROM material_stock
            INNER JOIN materials ON materials.id = material_stock.material_id
            INNER JOIN mobile_units ON mobile_units.id = material_stock.mobile_unit_id
            WHERE 1 = 1
            {clause}
            GROUP BY mobile_units.id
        ) AS grouped
    """
    row = get_db().execute(query, params).fetchone()
    if not row:
        return {"group_count": 0, "quantity_total": 0}
    return {
        "group_count": row["group_count"] or 0,
        "quantity_total": row["quantity_total"] or 0,
    }


def fetch_distinct_storage_centers():
    rows = get_db().execute(
        "SELECT DISTINCT center_name FROM storage_locations ORDER BY center_name ASC"
    ).fetchall()
    return [row["center_name"] for row in rows]


def fetch_distinct_warehouse_types():
    rows = get_db().execute(
        """
        SELECT DISTINCT warehouse_type
        FROM storage_locations
        WHERE warehouse_type IS NOT NULL AND warehouse_type != ''
        ORDER BY warehouse_type ASC
        """
    ).fetchall()
    return [row["warehouse_type"] for row in rows]


def fetch_distinct_warehouse_codes():
    rows = get_db().execute(
        "SELECT DISTINCT warehouse_code FROM equipment_inventory ORDER BY warehouse_code ASC"
    ).fetchall()
    return [row["warehouse_code"] for row in rows]


def fetch_distinct_mobile_codes():
    rows = get_db().execute(
        "SELECT DISTINCT mobile_code FROM mobile_units ORDER BY mobile_code ASC"
    ).fetchall()
    return [row["mobile_code"] for row in rows]


def fetch_stock_stats():
    row = get_db().execute(
        """
        SELECT
            (SELECT COUNT(*) FROM materials) AS materials_count,
            (SELECT COUNT(*) FROM mobile_units) AS mobile_units_count,
            (SELECT COUNT(*) FROM storage_locations) AS storage_locations_count,
            (SELECT COUNT(*) FROM equipment_inventory) AS serialized_equipment_count,
            COALESCE((SELECT SUM(quantity) FROM material_stock), 0) AS stock_units_count
        """
    ).fetchone()
    return dict(row)


def fetch_dashboard_stats(auditor_user_id=None, supervisor_scope_names=None):
    where_clauses = []
    params = []

    where_clauses.append("COALESCE(audits.audit_scope, 'completa') != 'vehiculo'")

    append_audit_visibility_filters(where_clauses, params)
    append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=supervisor_scope_names)

    if auditor_user_id is not None:
        where_clauses.append("audits.auditor_user_id = ?")
        params.append(auditor_user_id)

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)

    row = get_db().execute(
        f"""
        SELECT
            COUNT(*) AS total_audits,
            SUM(CASE WHEN result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN result_status = 'Critica' THEN 1 ELSE 0 END) AS critical_count
        FROM audits
        {where_sql}
        """,
        tuple(params),
    ).fetchone()

    total_audits = row["total_audits"] or 0
    approved_count = row["approved_count"] or 0
    critical_count = row["critical_count"] or 0
    approval_rate = 0 if total_audits == 0 else round((approved_count / total_audits) * 100)

    return {
        "total_audits": total_audits,
        "approved_count": approved_count,
        "critical_count": critical_count,
        "approval_rate": approval_rate,
    }


def create_tnps_response(
    response_date,
    score,
    booking_ease_score=None,
    punctuality_score=None,
    communication_clarity_score=None,
    issue_resolved_first_visit=None,
    router_optimal_location=None,
    environment_clean_order=None,
    speedtest_done=None,
    comment=None,
    customer_name=None,
    technician_id=None,
    audit_id=None,
    qc_session_id=None,
):
    connection = get_db()
    if audit_id is not None:
        existing = connection.execute(
            "SELECT id FROM tnps_responses WHERE audit_id = ? ORDER BY id DESC LIMIT 1",
            (audit_id,),
        ).fetchone()
        if existing:
            connection.execute(
                """
                UPDATE tnps_responses
                SET
                    response_date = ?,
                    score = ?,
                    booking_ease_score = ?,
                    punctuality_score = ?,
                    communication_clarity_score = ?,
                    issue_resolved_first_visit = ?,
                    router_optimal_location = ?,
                    environment_clean_order = ?,
                    speedtest_done = ?,
                    comment = ?,
                    customer_name = ?,
                    technician_id = ?,
                    qc_session_id = COALESCE(?, qc_session_id)
                WHERE id = ?
                """,
                (
                    response_date,
                    score,
                    booking_ease_score,
                    punctuality_score,
                    communication_clarity_score,
                    issue_resolved_first_visit,
                    router_optimal_location,
                    environment_clean_order,
                    speedtest_done,
                    (comment or "").strip() or None,
                    (customer_name or "").strip() or None,
                    technician_id,
                    qc_session_id,
                    existing["id"],
                ),
            )
            connection.commit()
            return existing["id"]

    if qc_session_id is not None:
        existing = connection.execute(
            "SELECT id FROM tnps_responses WHERE qc_session_id = ? ORDER BY id DESC LIMIT 1",
            (qc_session_id,),
        ).fetchone()
        if existing:
            connection.execute(
                """
                UPDATE tnps_responses
                SET
                    response_date = ?,
                    score = ?,
                    booking_ease_score = ?,
                    punctuality_score = ?,
                    communication_clarity_score = ?,
                    issue_resolved_first_visit = ?,
                    router_optimal_location = ?,
                    environment_clean_order = ?,
                    speedtest_done = ?,
                    comment = ?,
                    customer_name = ?,
                    technician_id = ?,
                    audit_id = COALESCE(?, audit_id)
                WHERE id = ?
                """,
                (
                    response_date,
                    score,
                    booking_ease_score,
                    punctuality_score,
                    communication_clarity_score,
                    issue_resolved_first_visit,
                    router_optimal_location,
                    environment_clean_order,
                    speedtest_done,
                    (comment or "").strip() or None,
                    (customer_name or "").strip() or None,
                    technician_id,
                    audit_id,
                    existing["id"],
                ),
            )
            connection.commit()
            return existing["id"]

    insert_sql = """
        INSERT INTO tnps_responses (
            response_date,
            score,
            booking_ease_score,
            punctuality_score,
            communication_clarity_score,
            issue_resolved_first_visit,
            router_optimal_location,
            environment_clean_order,
            speedtest_done,
            comment,
            customer_name,
            technician_id,
            audit_id,
            qc_session_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
    insert_params = (
        response_date,
        score,
        booking_ease_score,
        punctuality_score,
        communication_clarity_score,
        issue_resolved_first_visit,
        router_optimal_location,
        environment_clean_order,
        speedtest_done,
        (comment or "").strip() or None,
        (customer_name or "").strip() or None,
        technician_id,
        audit_id,
        qc_session_id,
    )

    if is_postgres():
        cursor = connection.execute(insert_sql + " RETURNING id", insert_params)
        new_id_row = cursor.fetchone()
        connection.commit()
        if not new_id_row:
            return None
        return new_id_row["id"] if isinstance(new_id_row, dict) else new_id_row[0]

    cursor = connection.execute(insert_sql, insert_params)
    connection.commit()
    return cursor.lastrowid


def _pearson_correlation(pairs, min_samples=5):
    values = [(float(x), float(y)) for x, y in pairs if x is not None and y is not None]
    n = len(values)
    if n < min_samples:
        return None, n
    xs = [v[0] for v in values]
    ys = [v[1] for v in values]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sum_xy = 0.0
    sum_x2 = 0.0
    sum_y2 = 0.0
    for x, y in values:
        dx = x - mean_x
        dy = y - mean_y
        sum_xy += dx * dy
        sum_x2 += dx * dx
        sum_y2 += dy * dy
    denom = (sum_x2 * sum_y2) ** 0.5
    if denom == 0:
        return None, n
    return sum_xy / denom, n


def fetch_tnps_stats(filters=None):
    filters = filters or {}
    where_clauses = []
    params = []

    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()
    technician_id = filters.get("technician_id")

    if from_date:
        where_clauses.append("tnps_responses.response_date >= ?")
        params.append(from_date)
    if to_date:
        where_clauses.append("tnps_responses.response_date <= ?")
        params.append(to_date)
    if technician_id:
        where_clauses.append("tnps_responses.technician_id = ?")
        params.append(technician_id)

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)

    row = get_db().execute(
        f"""
        SELECT
            COUNT(*) AS total_responses,
            SUM(CASE WHEN score BETWEEN 9 AND 10 THEN 1 ELSE 0 END) AS promoters_count,
            SUM(CASE WHEN score BETWEEN 7 AND 8 THEN 1 ELSE 0 END) AS passives_count,
            SUM(CASE WHEN score BETWEEN 0 AND 6 THEN 1 ELSE 0 END) AS detractors_count,
            AVG(score) AS average_score
        FROM tnps_responses
        {where_sql}
        """,
        tuple(params),
    ).fetchone()

    total = row["total_responses"] or 0
    promoters = row["promoters_count"] or 0
    passives = row["passives_count"] or 0
    detractors = row["detractors_count"] or 0
    average_score = 0 if total == 0 else round((row["average_score"] or 0), 2)

    tnps_score = 0
    if total:
        tnps_score = round(((promoters / total) - (detractors / total)) * 100)

    driver_row = get_db().execute(
        f"""
        SELECT
            COUNT(booking_ease_score) AS booking_ease_total,
            AVG(booking_ease_score) AS booking_ease_avg,
            SUM(CASE WHEN booking_ease_score BETWEEN 9 AND 10 THEN 1 ELSE 0 END) AS booking_ease_promoters,
            SUM(CASE WHEN booking_ease_score BETWEEN 1 AND 6 THEN 1 ELSE 0 END) AS booking_ease_detractors,

            COUNT(punctuality_score) AS punctuality_total,
            AVG(punctuality_score) AS punctuality_avg,
            SUM(CASE WHEN punctuality_score BETWEEN 9 AND 10 THEN 1 ELSE 0 END) AS punctuality_promoters,
            SUM(CASE WHEN punctuality_score BETWEEN 1 AND 6 THEN 1 ELSE 0 END) AS punctuality_detractors,

            COUNT(communication_clarity_score) AS clarity_total,
            AVG(communication_clarity_score) AS clarity_avg,
            SUM(CASE WHEN communication_clarity_score BETWEEN 9 AND 10 THEN 1 ELSE 0 END) AS clarity_promoters,
            SUM(CASE WHEN communication_clarity_score BETWEEN 1 AND 6 THEN 1 ELSE 0 END) AS clarity_detractors,

            COUNT(issue_resolved_first_visit) AS first_visit_total,
            AVG(issue_resolved_first_visit) AS first_visit_yes_rate,

            COUNT(router_optimal_location) AS router_optimal_total,
            AVG(router_optimal_location) AS router_optimal_yes_rate,

            COUNT(environment_clean_order) AS clean_order_total,
            AVG(environment_clean_order) AS clean_order_yes_rate,

            COUNT(speedtest_done) AS speedtest_total,
            AVG(speedtest_done) AS speedtest_yes_rate
        FROM tnps_responses
        {where_sql}
        """,
        tuple(params),
    ).fetchone()

    calc_attr_nps = lambda promoters_count, detractors_count, total_count: (
        None
        if not total_count
        else round(((promoters_count / total_count) - (detractors_count / total_count)) * 100)
    )

    booking_ease_total = driver_row["booking_ease_total"] or 0
    punctuality_total = driver_row["punctuality_total"] or 0
    clarity_total = driver_row["clarity_total"] or 0
    first_visit_total = driver_row["first_visit_total"] or 0
    router_optimal_total = driver_row["router_optimal_total"] or 0
    clean_order_total = driver_row["clean_order_total"] or 0
    speedtest_total = driver_row["speedtest_total"] or 0

    booking_ease_avg = None if booking_ease_total == 0 else round((driver_row["booking_ease_avg"] or 0), 2)
    punctuality_avg = None if punctuality_total == 0 else round((driver_row["punctuality_avg"] or 0), 2)
    clarity_avg = None if clarity_total == 0 else round((driver_row["clarity_avg"] or 0), 2)
    first_visit_yes_rate = None if first_visit_total == 0 else round(((driver_row["first_visit_yes_rate"] or 0) * 100), 1)
    router_optimal_yes_rate = (
        None if router_optimal_total == 0 else round(((driver_row["router_optimal_yes_rate"] or 0) * 100), 1)
    )
    clean_order_yes_rate = None if clean_order_total == 0 else round(((driver_row["clean_order_yes_rate"] or 0) * 100), 1)
    speedtest_yes_rate = None if speedtest_total == 0 else round(((driver_row["speedtest_yes_rate"] or 0) * 100), 1)

    booking_ease_nps = calc_attr_nps(
        float(driver_row["booking_ease_promoters"] or 0),
        float(driver_row["booking_ease_detractors"] or 0),
        float(booking_ease_total),
    )
    punctuality_nps = calc_attr_nps(
        float(driver_row["punctuality_promoters"] or 0),
        float(driver_row["punctuality_detractors"] or 0),
        float(punctuality_total),
    )
    clarity_nps = calc_attr_nps(
        float(driver_row["clarity_promoters"] or 0),
        float(driver_row["clarity_detractors"] or 0),
        float(clarity_total),
    )

    impact_rows = get_db().execute(
        f"""
        SELECT
            score,
            booking_ease_score,
            punctuality_score,
            communication_clarity_score,
            issue_resolved_first_visit,
            router_optimal_location,
            environment_clean_order,
            speedtest_done
        FROM tnps_responses
        {where_sql}
        """,
        tuple(params),
    ).fetchall()

    booking_corr, booking_corr_n = _pearson_correlation(
        [(row["booking_ease_score"], row["score"]) for row in impact_rows]
    )
    punctuality_corr, punctuality_corr_n = _pearson_correlation(
        [(row["punctuality_score"], row["score"]) for row in impact_rows]
    )
    clarity_corr, clarity_corr_n = _pearson_correlation(
        [(row["communication_clarity_score"], row["score"]) for row in impact_rows]
    )
    first_visit_corr, first_visit_corr_n = _pearson_correlation(
        [(row["issue_resolved_first_visit"], row["score"]) for row in impact_rows]
    )
    router_optimal_corr, router_optimal_corr_n = _pearson_correlation(
        [(row["router_optimal_location"], row["score"]) for row in impact_rows]
    )
    clean_order_corr, clean_order_corr_n = _pearson_correlation(
        [(row["environment_clean_order"], row["score"]) for row in impact_rows]
    )
    speedtest_corr, speedtest_corr_n = _pearson_correlation(
        [(row["speedtest_done"], row["score"]) for row in impact_rows]
    )

    drivers = [
        {
            "key": "booking_ease",
            "label": "Facilidad para coordinar",
            "value": booking_ease_avg,
            "value_suffix": "/10",
            "count": booking_ease_total,
            "nps": booking_ease_nps,
            "impact": None if booking_corr is None else round(booking_corr, 2),
            "impact_count": booking_corr_n,
        },
        {
            "key": "punctuality",
            "label": "Puntualidad del técnico",
            "value": punctuality_avg,
            "value_suffix": "/10",
            "count": punctuality_total,
            "nps": punctuality_nps,
            "impact": None if punctuality_corr is None else round(punctuality_corr, 2),
            "impact_count": punctuality_corr_n,
        },
        {
            "key": "clarity",
            "label": "Claridad de la explicación",
            "value": clarity_avg,
            "value_suffix": "/10",
            "count": clarity_total,
            "nps": clarity_nps,
            "impact": None if clarity_corr is None else round(clarity_corr, 2),
            "impact_count": clarity_corr_n,
        },
        {
            "key": "first_visit_resolution",
            "label": "Resolución en primera visita",
            "value": first_visit_yes_rate,
            "value_suffix": "% sí",
            "count": first_visit_total,
            "nps": None,
            "impact": None if first_visit_corr is None else round(first_visit_corr, 2),
            "impact_count": first_visit_corr_n,
        },
        {
            "key": "router_optimal_location",
            "label": "Router en el lugar óptimo",
            "value": router_optimal_yes_rate,
            "value_suffix": "% sí",
            "count": router_optimal_total,
            "nps": None,
            "impact": None if router_optimal_corr is None else round(router_optimal_corr, 2),
            "impact_count": router_optimal_corr_n,
        },
        {
            "key": "environment_clean_order",
            "label": "Orden y limpieza del entorno",
            "value": clean_order_yes_rate,
            "value_suffix": "% sí",
            "count": clean_order_total,
            "nps": None,
            "impact": None if clean_order_corr is None else round(clean_order_corr, 2),
            "impact_count": clean_order_corr_n,
        },
        {
            "key": "speedtest_done",
            "label": "Speedtest frente al cliente",
            "value": speedtest_yes_rate,
            "value_suffix": "% sí",
            "count": speedtest_total,
            "nps": None,
            "impact": None if speedtest_corr is None else round(speedtest_corr, 2),
            "impact_count": speedtest_corr_n,
        },
    ]

    def driver_priority_key(driver):
        impact = driver.get("impact")
        value = driver.get("value")
        value_rank = 9999 if value is None else float(value)
        if impact is None:
            return (2, 0, value_rank, driver.get("label") or "")
        impact_value = float(impact)
        impact_group = 0 if impact_value > 0 else 1
        return (impact_group, -abs(impact_value), value_rank, driver.get("label") or "")

    drivers.sort(key=driver_priority_key)

    return {
        "total_responses": total,
        "promoters_count": promoters,
        "passives_count": passives,
        "detractors_count": detractors,
        "average_score": average_score,
        "tnps_score": tnps_score,
        "drivers": drivers,
    }


def fetch_tnps_responses(filters=None, limit=200):
    filters = filters or {}
    where_clauses = []
    params = []

    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()
    technician_id = filters.get("technician_id")

    if from_date:
        where_clauses.append("tnps_responses.response_date >= ?")
        params.append(from_date)
    if to_date:
        where_clauses.append("tnps_responses.response_date <= ?")
        params.append(to_date)
    if technician_id:
        where_clauses.append("tnps_responses.technician_id = ?")
        params.append(technician_id)

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)

    created_at_expr = "tnps_responses.created_at"
    rows = get_db().execute(
        f"""
        SELECT
            tnps_responses.id,
            tnps_responses.response_date,
            tnps_responses.score,
            tnps_responses.booking_ease_score,
            tnps_responses.punctuality_score,
            tnps_responses.communication_clarity_score,
            tnps_responses.issue_resolved_first_visit,
            tnps_responses.router_optimal_location,
            tnps_responses.environment_clean_order,
            tnps_responses.speedtest_done,
            tnps_responses.comment,
            tnps_responses.customer_name,
            tnps_responses.audit_id,
            tnps_responses.qc_session_id,
            {created_at_expr} AS created_at,
            technicians.name AS technician_name,
            technicians.employee_code AS technician_employee_code
        FROM tnps_responses
        LEFT JOIN technicians ON technicians.id = tnps_responses.technician_id
        {where_sql}
        ORDER BY tnps_responses.response_date DESC, tnps_responses.id DESC
        LIMIT ?
        """,
        tuple(params + [limit]),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_tnps_response_for_audit(audit_id):
    created_at_expr = "tnps_responses.created_at"
    row = get_db().execute(
        f"""
        SELECT
            tnps_responses.id,
            tnps_responses.response_date,
            tnps_responses.score,
            tnps_responses.booking_ease_score,
            tnps_responses.punctuality_score,
            tnps_responses.communication_clarity_score,
            tnps_responses.issue_resolved_first_visit,
            tnps_responses.router_optimal_location,
            tnps_responses.environment_clean_order,
            tnps_responses.speedtest_done,
            tnps_responses.comment,
            tnps_responses.customer_name,
            tnps_responses.audit_id,
            tnps_responses.qc_session_id,
            tnps_responses.technician_id,
            {created_at_expr} AS created_at,
            technicians.name AS technician_name,
            technicians.employee_code AS technician_employee_code
        FROM tnps_responses
        LEFT JOIN technicians ON technicians.id = tnps_responses.technician_id
        WHERE tnps_responses.audit_id = ?
        ORDER BY tnps_responses.id DESC
        LIMIT 1
        """,
        (audit_id,),
    ).fetchone()
    return dict(row) if row else None


def fetch_tnps_response_for_qc(qc_session_id):
    created_at_expr = "tnps_responses.created_at"
    row = get_db().execute(
        f"""
        SELECT
            tnps_responses.id,
            tnps_responses.response_date,
            tnps_responses.score,
            tnps_responses.booking_ease_score,
            tnps_responses.punctuality_score,
            tnps_responses.communication_clarity_score,
            tnps_responses.issue_resolved_first_visit,
            tnps_responses.router_optimal_location,
            tnps_responses.environment_clean_order,
            tnps_responses.speedtest_done,
            tnps_responses.comment,
            tnps_responses.customer_name,
            tnps_responses.audit_id,
            tnps_responses.qc_session_id,
            tnps_responses.technician_id,
            {created_at_expr} AS created_at,
            technicians.name AS technician_name,
            technicians.employee_code AS technician_employee_code
        FROM tnps_responses
        LEFT JOIN technicians ON technicians.id = tnps_responses.technician_id
        WHERE tnps_responses.qc_session_id = ?
        ORDER BY tnps_responses.id DESC
        LIMIT 1
        """,
        (qc_session_id,),
    ).fetchone()
    return dict(row) if row else None


def fetch_tnps_technician_rankings(filters=None, min_responses=20, limit=200):
    filters = filters or {}
    where_clauses = ["tnps_responses.technician_id IS NOT NULL"]
    params = []

    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()
    technician_id = filters.get("technician_id")

    if from_date:
        where_clauses.append("tnps_responses.response_date >= ?")
        params.append(from_date)
    if to_date:
        where_clauses.append("tnps_responses.response_date <= ?")
        params.append(to_date)
    if technician_id:
        where_clauses.append("tnps_responses.technician_id = ?")
        params.append(technician_id)

    where_sql = "WHERE " + " AND ".join(where_clauses)

    rows = get_db().execute(
        f"""
        SELECT
            tnps_responses.technician_id,
            technicians.name AS technician_name,
            technicians.employee_code AS technician_employee_code,
            COUNT(*) AS total_responses,
            SUM(CASE WHEN score BETWEEN 9 AND 10 THEN 1 ELSE 0 END) AS promoters_count,
            SUM(CASE WHEN score BETWEEN 0 AND 6 THEN 1 ELSE 0 END) AS detractors_count,
            AVG(score) AS average_score,

            COUNT(booking_ease_score) AS booking_ease_total,
            AVG(booking_ease_score) AS booking_ease_avg,

            COUNT(punctuality_score) AS punctuality_total,
            AVG(punctuality_score) AS punctuality_avg,

            COUNT(communication_clarity_score) AS clarity_total,
            AVG(communication_clarity_score) AS clarity_avg,

            COUNT(issue_resolved_first_visit) AS first_visit_total,
            AVG(issue_resolved_first_visit) AS first_visit_yes_rate
        FROM tnps_responses
        LEFT JOIN technicians ON technicians.id = tnps_responses.technician_id
        {where_sql}
        GROUP BY tnps_responses.technician_id, technicians.name, technicians.employee_code
        """,
        tuple(params),
    ).fetchall()

    result = []
    for row in rows:
        total = row["total_responses"] or 0
        if total < int(min_responses or 0):
            continue
        promoters = row["promoters_count"] or 0
        detractors = row["detractors_count"] or 0
        tnps_score = round(((promoters / total) - (detractors / total)) * 100) if total else 0

        booking_total = row["booking_ease_total"] or 0
        punctuality_total = row["punctuality_total"] or 0
        clarity_total = row["clarity_total"] or 0
        first_visit_total = row["first_visit_total"] or 0

        result.append(
            {
                "technician_id": row["technician_id"],
                "technician_name": row["technician_name"] or "-",
                "technician_employee_code": row["technician_employee_code"] or "-",
                "total_responses": total,
                "tnps_score": tnps_score,
                "average_score": round((row["average_score"] or 0), 2) if total else 0,
                "booking_ease_avg": None if booking_total == 0 else round((row["booking_ease_avg"] or 0), 2),
                "punctuality_avg": None if punctuality_total == 0 else round((row["punctuality_avg"] or 0), 2),
                "clarity_avg": None if clarity_total == 0 else round((row["clarity_avg"] or 0), 2),
                "first_visit_yes_rate": None
                if first_visit_total == 0
                else round(((row["first_visit_yes_rate"] or 0) * 100), 1),
            }
        )

    result.sort(key=lambda r: (r["tnps_score"], -r["total_responses"], r["technician_name"]))
    return result[:limit]


def fetch_recent_audits(limit=5, auditor_user_id=None, supervisor_scope_names=None):
    where_clauses = []
    params = []

    append_audit_visibility_filters(where_clauses, params)
    append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=supervisor_scope_names)

    if auditor_user_id is not None:
        where_clauses.append("audits.auditor_user_id = ?")
        params.append(auditor_user_id)

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)

    params.append(limit)
    rows = get_db().execute(
        f"""
        SELECT
            audits.id,
            audits.audit_date,
            audits.sa_number,
            audits.location,
            audits.installation_type,
            audits.total_score,
            audits.result_status,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            vehicles.plate AS vehicle_plate
        FROM audits
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        ORDER BY audits.created_at DESC
        LIMIT ?
        """,
        tuple(params),
    ).fetchall()
    return [dict(row) for row in rows]


def _news_feed_subqueries(auditor_user_id=None, supervisor_scope_names=None):
    subqueries = []
    sep_dash = " - "

    # Helper para date(timestamptz) → ISO TEXT sin timezone: orden correcto y PG/SQLite compat
    def _iso_txt(expr):
        if is_postgres():
            return f"TO_CHAR(({expr})::timestamptz, 'YYYY-MM-DD HH24:MI:SS')"
        return expr
    # Helper para coalesce de 2 valores que pueden ser timestamptz vs text: primero casteamos ambos a TEXT ISO
    def _ts_coalesce_iso(a_ts, b_text):
        if is_postgres():
            a_iso = f"TO_CHAR(({a_ts})::timestamptz, 'YYYY-MM-DD HH24:MI:SS')"
            b_iso = f"CAST({b_text} AS TEXT)"
            return f"CASE WHEN {a_ts} IS NOT NULL THEN {a_iso} ELSE COALESCE({b_iso}, '') END"
        return f"COALESCE({a_ts}, {b_text}, '')"

    # --- Subquery A: Hallazgos con foto ---
    a_where = []
    a_params = []
    append_audit_visibility_filters(a_where, a_params)
    append_supervisor_scope_filters(a_where, a_params, supervisor_scope_names=supervisor_scope_names)
    if auditor_user_id is not None:
        a_where.append("audits.auditor_user_id = ?")
        a_params.append(auditor_user_id)
    a_where.append("COALESCE(audit_findings.evidence_path, audit_items.photo_path, '') <> ''")
    a_where_sql = ("WHERE " + " AND ".join(a_where)) if a_where else ""
    a_event_ts = _ts_coalesce_iso("audit_findings.created_at", "audits.audit_date")
    a_sql = f"""
        SELECT
            'finding' AS feed_type,
            audit_findings.id AS feed_entity_id,
            COALESCE(audit_findings.evidence_path, audit_items.photo_path, '') AS photo_path,
            COALESCE(technicians.employee_code, '') AS technician_code,
            COALESCE(technicians.name, audits.technician_display_name, '') AS technician_name,
            COALESCE(auditor_users.username, audits.auditor_name, '') AS auditor_name,
            COALESCE(audit_items.non_compliance_reason, audit_items.item_label, '') AS motivo,
            COALESCE(audit_findings.treatment_note, audit_items.item_label, '') AS observacion,
            COALESCE(audit_findings.priority, 'media') AS severity,
            {a_event_ts} AS event_ts
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        INNER JOIN audit_items ON audit_items.id = audit_findings.audit_item_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        {a_where_sql}
    """
    subqueries.append((a_sql, list(a_params)))

    # --- Subquery B: Items de Auditoria NC con foto ---
    b_where = []
    b_params = []
    append_audit_visibility_filters(b_where, b_params)
    append_supervisor_scope_filters(b_where, b_params, supervisor_scope_names=supervisor_scope_names)
    if auditor_user_id is not None:
        b_where.append("audits.auditor_user_id = ?")
        b_params.append(auditor_user_id)
    b_where.append("LOWER(COALESCE(audit_items.status, '')) IN ('no_cumple', 'nc_menor', 'nc_mayor')")
    b_where.append("COALESCE(audit_items.photo_path, '') <> ''")
    b_where.append("audit_findings.id IS NULL")
    b_where_sql = ("WHERE " + " AND ".join(b_where)) if b_where else ""
    concat_expr_obs = f"COALESCE(audit_items.section_title, '') || '{sep_dash}' || COALESCE(audit_items.item_label, '')"
    b_event_ts = _ts_coalesce_iso("audits.created_at", "audits.audit_date")
    b_sql = f"""
        SELECT
            'audit_item' AS feed_type,
            audits.id AS feed_entity_id,
            COALESCE(audit_items.photo_path, '') AS photo_path,
            COALESCE(technicians.employee_code, '') AS technician_code,
            COALESCE(technicians.name, audits.technician_display_name, '') AS technician_name,
            COALESCE(auditor_users.username, audits.auditor_name, '') AS auditor_name,
            COALESCE(audit_items.non_compliance_reason, audit_items.item_label, '') AS motivo,
            {concat_expr_obs} AS observacion,
            COALESCE(audit_findings.priority, 'media') AS severity,
            {b_event_ts} AS event_ts
        FROM audit_items
        INNER JOIN audits ON audits.id = audit_items.audit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        LEFT JOIN audit_findings ON audit_findings.audit_item_id = audit_items.id
        {b_where_sql}
    """
    subqueries.append((b_sql, list(b_params)))

    # --- Subquery C: Items de QC NC con foto ---
    c_where = []
    c_params = []
    c_where.append("COALESCE(qc_sessions.record_scope, ?) = ?")
    c_params.extend([AUDIT_SCOPE_OFFICIAL, AUDIT_SCOPE_OFFICIAL])
    qc_official_from = get_audit_official_from_date()
    if qc_official_from:
        # Ambas fechas casteadas a TEXT ISO para comparar mix de created_at timestamptz y qc_date text
        if is_postgres():
            c_where.append(
                f"CASE WHEN qc_sessions.qc_date IS NOT NULL THEN CAST(qc_sessions.qc_date AS TEXT) ELSE TO_CHAR(qc_sessions.created_at::timestamptz, 'YYYY-MM-DD') END >= ?"
            )
        else:
            c_where.append("COALESCE(qc_sessions.qc_date, DATE(qc_sessions.created_at)) >= ?")
        c_params.append(qc_official_from)
    append_supervisor_scope_filters(c_where, c_params, supervisor_scope_names=supervisor_scope_names, audit_table_alias="qc_sessions")
    if auditor_user_id is not None:
        c_where.append("qc_sessions.auditor_user_id = ?")
        c_params.append(auditor_user_id)
    c_where.append("LOWER(COALESCE(qc_items.status, '')) IN ('nc_menor', 'nc_mayor')")
    c_where.append("COALESCE(qc_items.photo_path, '') <> ''")
    c_where_sql = ("WHERE " + " AND ".join(c_where)) if c_where else ""
    concat_expr_obs_c = f"COALESCE(qc_items.section_title, '') || '{sep_dash}' || COALESCE(qc_items.notes, qc_items.item_label, '')"
    c_severity = "CASE WHEN LOWER(COALESCE(qc_items.status, '')) = 'nc_mayor' THEN 'alta' ELSE 'media' END"
    c_event_ts = _ts_coalesce_iso("qc_sessions.created_at", "qc_sessions.qc_date")
    c_sql = f"""
        SELECT
            'qc_item' AS feed_type,
            qc_sessions.id AS feed_entity_id,
            COALESCE(qc_items.photo_path, '') AS photo_path,
            COALESCE(technicians.employee_code, qc_sessions.technician_employee_code, '') AS technician_code,
            COALESCE(technicians.name, qc_sessions.technician_display_name, '') AS technician_name,
            COALESCE(qc_sessions.auditor_name, '') AS auditor_name,
            COALESCE(qc_items.non_compliance_reason, qc_items.item_label, '') AS motivo,
            {concat_expr_obs_c} AS observacion,
            {c_severity} AS severity,
            {c_event_ts} AS event_ts
        FROM qc_items
        INNER JOIN qc_sessions ON qc_sessions.id = qc_items.qc_session_id
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {c_where_sql}
    """
    subqueries.append((c_sql, list(c_params)))

    return subqueries


def _db_rollback_safe():
    """Best-effort ROLLBACK para curar InFailedSqlTransaction en PG. SQLite no-op."""
    try:
        conn = get_db()
        raw = getattr(conn, "_connection", None)
        if raw is not None and is_postgres():
            try:
                raw.rollback()
            except Exception:
                pass
    except Exception:
        pass


def fetch_news_feed(limit=8, offset=0, auditor_user_id=None, supervisor_scope_names=None):
    try:
        subqueries = _news_feed_subqueries(auditor_user_id=auditor_user_id, supervisor_scope_names=supervisor_scope_names)
    except Exception:
        try:
            current_app.logger.exception("Error al armar subqueries del news feed")
        except Exception:
            pass
        _db_rollback_safe()
        return []
    union_parts = []
    all_params = []
    for sql, params in subqueries:
        union_parts.append(sql)
        all_params.extend(params)
    union_sql = " UNION ALL ".join(union_parts)
    try:
        limit_int = max(1, int(limit or 8))
    except (TypeError, ValueError):
        limit_int = 8
    try:
        offset_int = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset_int = 0
    all_params.extend([limit_int, offset_int])
    try:
        rows = get_db().execute(
            f"""
            SELECT
                feed_type,
                feed_entity_id,
                photo_path,
                technician_code,
                technician_name,
                auditor_name,
                motivo,
                observacion,
                severity,
                event_ts
            FROM (
                {union_sql}
            ) AS news_union
            ORDER BY event_ts DESC
            LIMIT ? OFFSET ?
            """,
            tuple(all_params),
        ).fetchall()
    except Exception:
        try:
            current_app.logger.exception("Error al ejecutar fetch_news_feed")
        except Exception:
            pass
        _db_rollback_safe()
        return []
    return [dict(row) for row in rows]


def count_news_feed(auditor_user_id=None, supervisor_scope_names=None):
    try:
        subqueries = _news_feed_subqueries(auditor_user_id=auditor_user_id, supervisor_scope_names=supervisor_scope_names)
    except Exception:
        try:
            current_app.logger.exception("Error al armar subqueries de count_news_feed")
        except Exception:
            pass
        _db_rollback_safe()
        return 0
    union_parts = []
    all_params = []
    for sql, params in subqueries:
        union_parts.append(sql)
        all_params.extend(params)
    union_sql = " UNION ALL ".join(union_parts)
    try:
        row = get_db().execute(
            f"SELECT COUNT(*) AS total FROM ({union_sql}) AS news_union",
            tuple(all_params),
        ).fetchone()
    except Exception:
        try:
            current_app.logger.exception("Error al ejecutar count_news_feed")
        except Exception:
            pass
        _db_rollback_safe()
        return 0
    try:
        total_raw = None
        if row is not None:
            if isinstance(row, dict):
                total_raw = row.get("total") or row.get(0)
            else:
                total_raw = row[0] if hasattr(row, "__getitem__") and len(row) > 0 else None
        total = int(total_raw or 0)
    except (TypeError, ValueError):
        total = 0
    return total


def to_app_tz_string(value, date_fmt="%d-%m-%Y %H:%M hs", date_only_fmt="%d-%m-%Y"):
    """Convierte un timestamp/datetime ISO (string o datetime) al timezone de la app.

    Origen esperado: strings ISO sin TZ info se interpretan como UTC.
    Filtra casos:
      - 'YYYY-MM-DD' (solo fecha, sin hora) -> se devuelve tal cual en date_only_fmt.
      - 'YYYY-MM-DD HH:MM:SS' (TZ-naive, text ISO UTC o ISO timestamptz tras TO_CHAR sin TZ) -> asumir UTC.
      - Strings con TZ offset (ISO 8601: +00:00 / Z etc) -> respetar TZ.
      - Objetos datetime timezone-aware -> astimezone a la app tz.
      - Cualquier otro fallo -> fallback al string original.
    """
    if value is None:
        return ""
    # Date-only strings: return as-is (ej: audits.audit_date tipo '2026-09-14').
    if isinstance(value, str):
        v = value.strip()
        if not v:
            return ""
        if len(v) == 10 and v[4] == "-" and v[7] == "-":
            try:
                datetime.strptime(v, "%Y-%m-%d")
                return datetime.strptime(v, "%Y-%m-%d").strftime(date_only_fmt)
            except Exception:
                pass
    # Intentar parsear datetime
    parsed = None
    src_tz = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception:
            # Fallbacks comunes: formato SQLite 'YYYY-MM-DD HH:MM:SS'
            try:
                parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
            except Exception:
                return value
    if parsed is None:
        return str(value)
    # Determinar timezone origen
    if getattr(parsed, "tzinfo", None) is None:
        # TZ-naive => asumir UTC (consistente con created_at en PG/SQLite en UTC)
        src_tz = timezone.utc
        parsed_aware = parsed.replace(tzinfo=src_tz)
    else:
        parsed_aware = parsed
    try:
        app_tz = _app_timezone()
    except Exception:
        app_tz = timezone(timedelta(hours=-3))
    try:
        converted = parsed_aware.astimezone(app_tz)
    except Exception:
        return str(value)
    # Si hora es 00:00:00 y el original era solo fecha? -> mostrar solo fecha, sino con hora.
    # (No sabemos el original, pero mostramos el formato completo.
    try:
        return converted.strftime(date_fmt)
    except Exception:
        return str(value)


def count_all_audits(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    where_sql, params = build_audits_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    row = get_db().execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM audits
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        """,
        params,
    ).fetchone()
    if not row:
        return 0
    return int(row["cnt"] if isinstance(row, dict) else row[0] or 0)


def fetch_all_audits(filters=None, auditor_user_id=None, supervisor_scope_names=None, limit=300, offset=0):
    where_sql, params = build_audits_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    filters = filters or {}
    sort_key = (filters.get("sort") or "").strip()
    sort_dir = (filters.get("dir") or "").strip().lower()
    if sort_dir not in {"asc", "desc"}:
        sort_dir = "desc"

    sort_columns = {
        "audit_date": "audits.audit_date",
        "auditor_name": "COALESCE(audits.auditor_name, '')",
        "mobile_code": "COALESCE(mobile_units.mobile_code, '')",
        "technician_name": "COALESCE(technicians.name, audits.technician_display_name, '')",
        "vehicle_plate": "vehicles.plate",
        "location": "audits.location",
        "result_status": "audits.result_status",
        "total_score": "audits.total_score",
    }
    sort_expr = sort_columns.get(sort_key)
    if sort_expr:
        order_sql = f"ORDER BY {sort_expr} {sort_dir.upper()}, audits.created_at DESC"
    else:
        order_sql = "ORDER BY audits.created_at DESC"
    try:
        offset_int = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset_int = 0
    rows = get_db().execute(
        f"""
        SELECT
            audits.id,
            audits.audit_date,
            audits.auditor_name,
            audits.auditor_user_id,
            audits.sa_number,
            audits.location,
            audits.installation_type,
            audits.total_score,
            audits.result_status,
            audits.record_scope,
            audits.audit_scope,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            vehicles.plate AS vehicle_plate
        FROM audits
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        {order_sql}
        LIMIT ? OFFSET ?
        """,
        tuple(list(params) + [int(limit), offset_int]),
    ).fetchall()
    return [dict(row) for row in rows]


def build_audit_picker_where_sql(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    filters = filters or {}
    extra_clauses = []
    extra_params = []

    audit_id_raw = (filters.get("audit_id") or "").strip()
    if audit_id_raw:
        extra_clauses.append("audits.id = ?")
        extra_params.append(audit_id_raw)

    query = (filters.get("q") or "").strip()
    if query:
        like_value = f"%{query}%"
        if is_postgres():
            extra_clauses.append(
                "("
                "COALESCE(audits.sa_number, '') ILIKE ? OR "
                "CAST(audits.id AS TEXT) ILIKE ? OR "
                "COALESCE(mobile_units.mobile_code, '') ILIKE ? OR "
                "COALESCE(technicians.name, audits.technician_display_name, '') ILIKE ? OR "
                "COALESCE(vehicles.plate, '') ILIKE ? OR "
                "COALESCE(audits.location, '') ILIKE ?"
                ")"
            )
            extra_params.extend([like_value] * 6)
        else:
            extra_clauses.append(
                "("
                "LOWER(COALESCE(audits.sa_number, '')) LIKE ? OR "
                "LOWER(CAST(audits.id AS TEXT)) LIKE ? OR "
                "LOWER(COALESCE(mobile_units.mobile_code, '')) LIKE ? OR "
                "LOWER(COALESCE(technicians.name, audits.technician_display_name, '')) LIKE ? OR "
                "LOWER(COALESCE(vehicles.plate, '')) LIKE ? OR "
                "LOWER(COALESCE(audits.location, '')) LIKE ?"
                ")"
            )
            extra_params.extend([like_value.lower()] * 6)

    return build_audits_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
        extra_clauses=extra_clauses,
        extra_params=extra_params,
    )


def count_audit_picker_audits(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    where_sql, params = build_audit_picker_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    row = get_db().execute(
        f"""
        SELECT COUNT(*) AS audits_count
        FROM audits
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        """,
        params,
    ).fetchone()
    if not row:
        return 0
    return row["audits_count"] if isinstance(row, dict) else row[0]


def fetch_audit_picker_audits(filters=None, auditor_user_id=None, supervisor_scope_names=None, limit=25, offset=0):
    where_sql, params = build_audit_picker_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT
            audits.id,
            audits.audit_date,
            audits.sa_number,
            audits.location,
            audits.installation_type,
            audits.total_score,
            audits.result_status,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            vehicles.plate AS vehicle_plate
        FROM audits
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        ORDER BY audits.created_at DESC
        LIMIT ? OFFSET ?
        """,
        tuple(list(params) + [limit, offset]),
    ).fetchall()
    return [dict(row) for row in rows]


def build_audits_where_sql(
    filters=None,
    auditor_user_id=None,
    supervisor_scope_names=None,
    extra_clauses=None,
    extra_params=None,
    exclude_vehicle_scope=False,
):
    filters = filters or {}
    extra_clauses = extra_clauses or []
    extra_params = extra_params or []

    where_clauses = []
    params = []

    if exclude_vehicle_scope:
        where_clauses.append("COALESCE(audits.audit_scope, 'completa') != 'vehiculo'")

    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()
    status = (filters.get("status") or "").strip()
    auditor = (filters.get("auditor") or "").strip()

    include_pruebas = _normalize_bool(filters.get("include_pruebas"))
    append_audit_visibility_filters(where_clauses, params, include_pruebas=include_pruebas)

    if from_date:
        where_clauses.append("audits.audit_date >= ?")
        params.append(from_date)

    if to_date:
        where_clauses.append("audits.audit_date <= ?")
        params.append(to_date)

    if status:
        where_clauses.append("audits.result_status = ?")
        params.append(status)

    if auditor:
        like_value = f"%{auditor}%"
        if is_postgres():
            where_clauses.append("COALESCE(audits.auditor_name, '') ILIKE ?")
            params.append(like_value)
        else:
            where_clauses.append("LOWER(COALESCE(audits.auditor_name, '')) LIKE ?")
            params.append(like_value.lower())

    audit_scope = (filters.get("audit_scope") or "").strip().lower()
    if audit_scope in {"completa", "vehiculo"}:
        where_clauses.append("audits.audit_scope = ?")
        params.append(audit_scope)

    if auditor_user_id is not None:
        where_clauses.append("audits.auditor_user_id = ?")
        params.append(auditor_user_id)

    append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=supervisor_scope_names)

    if extra_clauses:
        where_clauses.extend(extra_clauses)
        params.extend(list(extra_params))

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)

    return where_sql, tuple(params)


def build_audits_where_sql_with_technicians(
    filters=None,
    auditor_user_id=None,
    supervisor_scope_names=None,
    extra_clauses=None,
    extra_params=None,
    exclude_vehicle_scope=False,
):
    filters = filters or {}
    extra_clauses = list(extra_clauses or [])
    extra_params = list(extra_params or [])

    supervisor = (filters.get("supervisor") or "").strip()
    if supervisor:
        if is_postgres():
            extra_clauses.append("COALESCE(technicians.supervisor_name, 'Sin supervisor') ILIKE ?")
            extra_params.append(supervisor)
        else:
            extra_clauses.append("LOWER(COALESCE(technicians.supervisor_name, 'Sin supervisor')) = ?")
            extra_params.append(supervisor.lower())

    return build_audits_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
        extra_clauses=extra_clauses,
        extra_params=extra_params,
        exclude_vehicle_scope=exclude_vehicle_scope,
    )


def fetch_distinct_auditors():
    where_clauses = [
        "COALESCE(users.username, audits.auditor_name) IS NOT NULL",
        "COALESCE(users.username, audits.auditor_name) != ''",
    ]
    params = []
    append_audit_visibility_filters(where_clauses, params)
    where_sql = "WHERE " + " AND ".join(where_clauses)
    rows = get_db().execute(
        f"""
        SELECT DISTINCT COALESCE(users.username, audits.auditor_name) AS auditor_name
        FROM audits
        LEFT JOIN users ON users.id = audits.auditor_user_id
        {where_sql}
        ORDER BY auditor_name ASC
        """,
        tuple(params),
    ).fetchall()
    return [dict(row)["auditor_name"] for row in rows]


def fetch_distinct_finding_locations(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    option_filters = dict(filters or {})
    option_filters["location"] = ""
    where_sql, params = _build_findings_where_sql(
        option_filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT DISTINCT TRIM(COALESCE(audits.location, '')) AS location
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        {where_sql}
        {"AND" if where_sql else "WHERE"} TRIM(COALESCE(audits.location, '')) != ''
        ORDER BY location ASC
        """,
        params,
    ).fetchall()
    return [dict(row)["location"] for row in rows]


def fetch_distinct_finding_auditors(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    option_filters = dict(filters or {})
    option_filters["auditor"] = ""
    where_sql, params = _build_findings_where_sql(
        option_filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT DISTINCT TRIM(COALESCE(auditor_users.username, audits.auditor_name, '')) AS auditor_name
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        {where_sql}
        {"AND" if where_sql else "WHERE"} TRIM(COALESCE(auditor_users.username, audits.auditor_name, '')) != ''
        ORDER BY auditor_name ASC
        """,
        params,
    ).fetchall()
    return [dict(row)["auditor_name"] for row in rows]


def fetch_distinct_finding_supervisors(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    option_filters = dict(filters or {})
    option_filters["technician_supervisor"] = ""
    where_sql, params = _build_findings_where_sql(
        option_filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT DISTINCT TRIM(COALESCE(audits.technician_supervisor_snapshot, technicians.supervisor_name, '')) AS supervisor_name
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        LEFT JOIN users AS owners ON owners.id = audit_findings.owner_user_id
        {where_sql}
        {"AND" if where_sql else "WHERE"} TRIM(COALESCE(audits.technician_supervisor_snapshot, technicians.supervisor_name, '')) != ''
        ORDER BY supervisor_name ASC
        """,
        params,
    ).fetchall()
    return [dict(row)["supervisor_name"] for row in rows]


def fetch_audit_reports_management_summary(filters=None, auditor_user_id=None):
    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    row = get_db().execute(
        f"""
        SELECT
            COUNT(*) AS total_audits,
            SUM(CASE WHEN result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN result_status = 'Critica' THEN 1 ELSE 0 END) AS critical_count,
            SUM(CASE WHEN result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count,
            AVG(total_score) AS average_score
        FROM audits
        {where_sql}
        """,
        params,
    ).fetchone()

    total_audits = row["total_audits"] or 0
    approved_count = row["approved_count"] or 0
    critical_count = row["critical_count"] or 0
    rejected_count = row["rejected_count"] or 0
    average_score = 0 if total_audits == 0 else round((row["average_score"] or 0), 2)
    approval_rate = 0 if total_audits == 0 else round((approved_count / total_audits) * 100)

    return {
        "total_audits": total_audits,
        "approved_count": approved_count,
        "critical_count": critical_count,
        "rejected_count": rejected_count,
        "approval_rate": approval_rate,
        "average_score": average_score,
    }


def fetch_audit_reports_status_breakdown(filters=None, auditor_user_id=None):
    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    rows = get_db().execute(
        f"""
        SELECT
            audits.result_status,
            COUNT(*) AS audits_count,
            AVG(audits.total_score) AS average_score
        FROM audits
        {where_sql}
        GROUP BY audits.result_status
        ORDER BY audits_count DESC, audits.result_status ASC
        """,
        params,
    ).fetchall()

    breakdown = []
    for row in rows:
        breakdown.append(
            {
                "result_status": row["result_status"],
                "audits_count": row["audits_count"] or 0,
                "average_score": round((row["average_score"] or 0), 2),
            }
        )
    return breakdown


def fetch_audit_reports_supervisor_breakdown(filters=None, auditor_user_id=None, limit=500):
    where_sql, params = build_audits_where_sql_with_technicians(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    label_expr = "COALESCE(technicians.supervisor_name, 'Sin supervisor')"
    rows = get_db().execute(
        f"""
        WITH audits_base AS (
            SELECT
                audits.id AS audit_id,
                audits.result_status,
                audits.total_score,
                audits.audit_date,
                {label_expr} AS supervisor_name
            FROM audits
            LEFT JOIN technicians ON technicians.id = audits.technician_id
            {where_sql}
        ),
        supervisor_reasons_per_audit AS (
            SELECT
                audit_items.audit_id,
                SUM(
                    CASE
                        WHEN audit_items.status = 'no_cumple'
                         AND LOWER(COALESCE(audit_items.non_compliance_reason, '')) = 'no_asignado'
                        THEN 1 ELSE 0
                    END
                ) AS no_asignado_items_count,
                MAX(
                    CASE
                        WHEN audit_items.status = 'no_cumple'
                         AND LOWER(COALESCE(audit_items.non_compliance_reason, '')) = 'no_asignado'
                        THEN 1 ELSE 0
                    END
                ) AS audits_with_no_asignado
                ,
                SUM(
                    CASE
                        WHEN audit_items.status = 'no_cumple'
                         AND LOWER(COALESCE(audit_items.non_compliance_reason, '')) = 'vencido'
                        THEN 1 ELSE 0
                    END
                ) AS vencido_items_count,
                MAX(
                    CASE
                        WHEN audit_items.status = 'no_cumple'
                         AND LOWER(COALESCE(audit_items.non_compliance_reason, '')) = 'vencido'
                        THEN 1 ELSE 0
                    END
                ) AS audits_with_vencido
                ,
                SUM(
                    CASE
                        WHEN audit_items.status = 'no_cumple'
                         AND LOWER(COALESCE(audit_items.non_compliance_reason, '')) = 'no_apta_para_el_uso'
                        THEN 1 ELSE 0
                    END
                ) AS no_apta_items_count,
                MAX(
                    CASE
                        WHEN audit_items.status = 'no_cumple'
                         AND LOWER(COALESCE(audit_items.non_compliance_reason, '')) = 'no_apta_para_el_uso'
                        THEN 1 ELSE 0
                    END
                ) AS audits_with_no_apta
            FROM audit_items
            GROUP BY audit_items.audit_id
        )
        SELECT
            audits_base.supervisor_name,
            COUNT(*) AS audits_count,
            SUM(CASE WHEN audits_base.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN audits_base.result_status = 'Critica' THEN 1 ELSE 0 END) AS critical_count,
            SUM(CASE WHEN audits_base.result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count,
            AVG(audits_base.total_score) AS average_score,
            MAX(audits_base.audit_date) AS last_audit_date,
            SUM(COALESCE(supervisor_reasons_per_audit.no_asignado_items_count, 0)) AS no_asignado_items_count,
            SUM(COALESCE(supervisor_reasons_per_audit.audits_with_no_asignado, 0)) AS audits_with_no_asignado,
            SUM(COALESCE(supervisor_reasons_per_audit.vencido_items_count, 0)) AS vencido_items_count,
            SUM(COALESCE(supervisor_reasons_per_audit.audits_with_vencido, 0)) AS audits_with_vencido,
            SUM(COALESCE(supervisor_reasons_per_audit.no_apta_items_count, 0)) AS no_apta_items_count,
            SUM(COALESCE(supervisor_reasons_per_audit.audits_with_no_apta, 0)) AS audits_with_no_apta
        FROM audits_base
        LEFT JOIN supervisor_reasons_per_audit ON supervisor_reasons_per_audit.audit_id = audits_base.audit_id
        GROUP BY audits_base.supervisor_name
        ORDER BY critical_count DESC, rejected_count DESC, audits_count DESC, audits_base.supervisor_name ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    breakdown = []
    for row in rows:
        total = row["audits_count"] or 0
        approved = row["approved_count"] or 0
        critical = row["critical_count"] or 0
        rejected = row["rejected_count"] or 0
        audits_with_no_asignado = row["audits_with_no_asignado"] or 0
        no_asignado_items_count = row["no_asignado_items_count"] or 0
        audits_with_vencido = row["audits_with_vencido"] or 0
        vencido_items_count = row["vencido_items_count"] or 0
        audits_with_no_apta = row["audits_with_no_apta"] or 0
        no_apta_items_count = row["no_apta_items_count"] or 0
        risk_index = (
            0
            if total == 0
            else round(
                (((critical * 2) + rejected + audits_with_no_asignado + audits_with_vencido + audits_with_no_apta) / total)
                * 100,
                1,
            )
        )
        breakdown.append(
            {
                "supervisor_name": row["supervisor_name"] or "Sin supervisor",
                "audits_count": total,
                "approved_count": approved,
                "critical_count": critical,
                "rejected_count": rejected,
                "approval_rate": 0 if total == 0 else round((approved / total) * 100),
                "critical_rate": 0 if total == 0 else round((critical / total) * 100),
                "rejected_rate": 0 if total == 0 else round((rejected / total) * 100),
                "no_asignado_audits": audits_with_no_asignado,
                "no_asignado_rate": 0 if total == 0 else round((audits_with_no_asignado / total) * 100),
                "no_asignado_items_count": no_asignado_items_count,
                "vencido_audits": audits_with_vencido,
                "vencido_rate": 0 if total == 0 else round((audits_with_vencido / total) * 100),
                "vencido_items_count": vencido_items_count,
                "no_apta_audits": audits_with_no_apta,
                "no_apta_rate": 0 if total == 0 else round((audits_with_no_apta / total) * 100),
                "no_apta_items_count": no_apta_items_count,
                "risk_index": risk_index,
                "average_score": 0 if total == 0 else round((row["average_score"] or 0), 2),
                "last_audit_date": row["last_audit_date"],
            }
        )
    return breakdown


def fetch_audit_reports_center_breakdown(filters=None, auditor_user_id=None, limit=500):
    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    label_expr = "COALESCE(technicians.center_name, 'Sin centro')"
    rows = get_db().execute(
        f"""
        SELECT
            {label_expr} AS center_name,
            COUNT(*) AS audits_count,
            SUM(CASE WHEN audits.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN audits.result_status = 'Critica' THEN 1 ELSE 0 END) AS critical_count,
            SUM(CASE WHEN audits.result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count,
            AVG(audits.total_score) AS average_score,
            MAX(audits.audit_date) AS last_audit_date
        FROM audits
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        {where_sql}
        GROUP BY {label_expr}
        ORDER BY audits_count DESC, {label_expr} ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    breakdown = []
    for row in rows:
        total = row["audits_count"] or 0
        approved = row["approved_count"] or 0
        breakdown.append(
            {
                "center_name": row["center_name"] or "Sin centro",
                "audits_count": total,
                "approved_count": approved,
                "critical_count": row["critical_count"] or 0,
                "rejected_count": row["rejected_count"] or 0,
                "approval_rate": 0 if total == 0 else round((approved / total) * 100),
                "average_score": 0 if total == 0 else round((row["average_score"] or 0), 2),
                "last_audit_date": row["last_audit_date"],
            }
        )
    return breakdown


def fetch_audit_reports_company_breakdown(filters=None, auditor_user_id=None, limit=500):
    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    label_expr = "COALESCE(technicians.company_name, 'Sin empresa')"
    rows = get_db().execute(
        f"""
        SELECT
            {label_expr} AS company_name,
            COUNT(*) AS audits_count,
            SUM(CASE WHEN audits.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN audits.result_status = 'Critica' THEN 1 ELSE 0 END) AS critical_count,
            SUM(CASE WHEN audits.result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count,
            AVG(audits.total_score) AS average_score,
            MAX(audits.audit_date) AS last_audit_date
        FROM audits
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        {where_sql}
        GROUP BY {label_expr}
        ORDER BY audits_count DESC, {label_expr} ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    breakdown = []
    for row in rows:
        total = row["audits_count"] or 0
        approved = row["approved_count"] or 0
        breakdown.append(
            {
                "company_name": row["company_name"] or "Sin empresa",
                "audits_count": total,
                "approved_count": approved,
                "critical_count": row["critical_count"] or 0,
                "rejected_count": row["rejected_count"] or 0,
                "approval_rate": 0 if total == 0 else round((approved / total) * 100),
                "average_score": 0 if total == 0 else round((row["average_score"] or 0), 2),
                "last_audit_date": row["last_audit_date"],
            }
        )
    return breakdown


def fetch_audit_reports_technician_ranking(filters=None, auditor_user_id=None, limit=200):
    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    name_expr = "COALESCE(technicians.name, audits.technician_display_name, 'Sin técnico')"
    employee_expr = "COALESCE(technicians.employee_code, audits.technician_employee_code, '')"
    supervisor_expr = "COALESCE(technicians.supervisor_name, '')"
    center_expr = "COALESCE(technicians.center_name, '')"
    company_expr = "COALESCE(technicians.company_name, '')"
    rows = get_db().execute(
        f"""
        SELECT
            {name_expr} AS technician_name,
            {employee_expr} AS technician_employee_code,
            {supervisor_expr} AS supervisor_name,
            {center_expr} AS center_name,
            {company_expr} AS company_name,
            COUNT(*) AS audits_count,
            SUM(CASE WHEN audits.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN audits.result_status = 'Critica' THEN 1 ELSE 0 END) AS critical_count,
            SUM(CASE WHEN audits.result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count,
            AVG(audits.total_score) AS average_score,
            MAX(audits.audit_date) AS last_audit_date
        FROM audits
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        {where_sql}
        GROUP BY {name_expr}, {employee_expr}, {supervisor_expr}, {center_expr}, {company_expr}
        ORDER BY critical_count DESC, audits_count DESC, average_score ASC, {name_expr} ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    ranking = []
    for row in rows:
        total = row["audits_count"] or 0
        approved = row["approved_count"] or 0
        ranking.append(
            {
                "technician_name": row["technician_name"] or "Sin técnico",
                "technician_employee_code": row["technician_employee_code"] or "",
                "supervisor_name": row["supervisor_name"] or "",
                "center_name": row["center_name"] or "",
                "company_name": row["company_name"] or "",
                "audits_count": total,
                "approved_count": approved,
                "critical_count": row["critical_count"] or 0,
                "rejected_count": row["rejected_count"] or 0,
                "approval_rate": 0 if total == 0 else round((approved / total) * 100),
                "average_score": 0 if total == 0 else round((row["average_score"] or 0), 2),
                "last_audit_date": row["last_audit_date"],
            }
        )
    return ranking


def fetch_audit_reports_mobile_ranking(filters=None, auditor_user_id=None, limit=200):
    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    rows = get_db().execute(
        f"""
        SELECT
            COALESCE(mobile_units.mobile_code, 'Sin móvil') AS mobile_code,
            COUNT(*) AS audits_count,
            SUM(CASE WHEN audits.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN audits.result_status = 'Critica' THEN 1 ELSE 0 END) AS critical_count,
            SUM(CASE WHEN audits.result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count,
            AVG(audits.total_score) AS average_score,
            MAX(audits.audit_date) AS last_audit_date
        FROM audits
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        {where_sql}
        GROUP BY COALESCE(mobile_units.mobile_code, 'Sin móvil')
        ORDER BY critical_count DESC, audits_count DESC, average_score ASC, COALESCE(mobile_units.mobile_code, 'Sin móvil') ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    ranking = []
    for row in rows:
        total = row["audits_count"] or 0
        approved = row["approved_count"] or 0
        ranking.append(
            {
                "mobile_code": row["mobile_code"] or "Sin móvil",
                "audits_count": total,
                "approved_count": approved,
                "critical_count": row["critical_count"] or 0,
                "rejected_count": row["rejected_count"] or 0,
                "approval_rate": 0 if total == 0 else round((approved / total) * 100),
                "average_score": 0 if total == 0 else round((row["average_score"] or 0), 2),
                "last_audit_date": row["last_audit_date"],
            }
        )
    return ranking


def fetch_audit_reports_time_series(filters=None, auditor_user_id=None, granularity="month", limit=60):
    normalized = (granularity or "").strip().lower()
    if normalized not in {"month", "week"}:
        raise ValueError("Granularidad no valida. Usa 'month' o 'week'.")

    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)

    if is_postgres():
        if normalized == "month":
            period_key_expr = "to_char(date_trunc('month', audits.audit_date::date), 'YYYY-MM')"
        else:
            period_key_expr = "to_char(date_trunc('week', audits.audit_date::date), 'IYYY-\"W\"IW')"
        period_start_expr = "MIN(audits.audit_date::date)"
    else:
        if normalized == "month":
            period_key_expr = "strftime('%Y-%m', audits.audit_date)"
        else:
            period_key_expr = "strftime('%Y-W%W', audits.audit_date)"
        period_start_expr = "MIN(audits.audit_date)"

    rows = get_db().execute(
        f"""
        SELECT
            {period_key_expr} AS period_key,
            {period_start_expr} AS period_start,
            COUNT(*) AS audits_count,
            SUM(CASE WHEN audits.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN audits.result_status = 'Critica' THEN 1 ELSE 0 END) AS critical_count,
            SUM(CASE WHEN audits.result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count,
            AVG(audits.total_score) AS average_score
        FROM audits
        {where_sql}
        GROUP BY {period_key_expr}
        ORDER BY period_start DESC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()

    series = []
    for row in rows:
        total = row["audits_count"] or 0
        approved = row["approved_count"] or 0
        series.append(
            {
                "period_key": row["period_key"],
                "period_start": row["period_start"],
                "audits_count": total,
                "approved_count": approved,
                "critical_count": row["critical_count"] or 0,
                "rejected_count": row["rejected_count"] or 0,
                "approval_rate": 0 if total == 0 else round((approved / total) * 100),
                "average_score": 0 if total == 0 else round((row["average_score"] or 0), 2),
            }
        )
    return series


def fetch_audit_reports_section_breakdown(filters=None, auditor_user_id=None):
    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    rows = get_db().execute(
        f"""
        SELECT
            audit_items.section_title,
            SUM(CASE WHEN audit_items.status IN ('cumple', 'conforme') THEN 1 ELSE 0 END) AS compliant_count,
            SUM(CASE WHEN audit_items.status IN ('no_cumple', 'nc_menor', 'nc_mayor') THEN 1 ELSE 0 END) AS non_compliant_count,
            SUM(CASE WHEN audit_items.status IN ('no_cumple', 'nc_menor', 'nc_mayor') AND audit_items.is_critical = 1 THEN 1 ELSE 0 END) AS critical_non_compliant_count,
            SUM(CASE WHEN audit_items.status = 'no_aplica' THEN 1 ELSE 0 END) AS not_applicable_count
        FROM audit_items
        INNER JOIN audits ON audits.id = audit_items.audit_id
        {where_sql}
        GROUP BY audit_items.section_title
        ORDER BY non_compliant_count DESC, audit_items.section_title ASC
        """,
        params,
    ).fetchall()

    return [dict(row) for row in rows]


def fetch_audit_reports_critical_findings(filters=None, auditor_user_id=None, limit=500):
    extra_clauses = ["audit_items.status IN ('no_cumple', 'nc_menor', 'nc_mayor')", "audit_items.is_critical = 1"]
    where_sql, params = build_audits_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        extra_clauses=extra_clauses,
        exclude_vehicle_scope=True,
    )

    rows = get_db().execute(
        f"""
        SELECT
            audits.id AS audit_id,
            audits.audit_date,
            audits.auditor_name,
            audits.location,
            audits.installation_type,
            audits.total_score,
            audits.result_status,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            vehicles.plate AS vehicle_plate,
            audit_items.section_title,
            audit_items.item_label,
            audit_items.status,
            audit_items.non_compliance_reason,
            audit_items.notes,
            audit_items.photo_path
        FROM audit_items
        INNER JOIN audits ON audits.id = audit_items.audit_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        ORDER BY audits.audit_date DESC, audits.id DESC, audit_items.id ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_audit_reports_missing_evidence(filters=None, auditor_user_id=None, limit=500):
    optional_reasons = ("olvido", "perdida", "robo", "no_asignado")
    optional_items = ("extintor", "seguro_vehicular", "oblea_gnc", "rto", "botiquin")
    extra_clauses = [
        "audit_items.status IN ('no_cumple', 'nc_menor', 'nc_mayor')",
        "(audit_items.photo_path IS NULL OR COALESCE(audit_items.photo_path, '') = '')",
        "(audit_items.non_compliance_reason IS NULL OR audit_items.non_compliance_reason NOT IN (?, ?, ?, ?))",
        "(audit_items.item_key NOT IN (?, ?, ?, ?, ?))",
    ]
    where_sql, params = build_audits_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        extra_clauses=extra_clauses,
        extra_params=list(optional_reasons) + list(optional_items),
        exclude_vehicle_scope=True,
    )

    rows = get_db().execute(
        f"""
        SELECT
            audits.id AS audit_id,
            audits.audit_date,
            audits.auditor_name,
            audits.location,
            audits.installation_type,
            audits.total_score,
            audits.result_status,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            vehicles.plate AS vehicle_plate,
            audit_items.section_title,
            audit_items.item_label,
            audit_items.non_compliance_reason,
            audit_items.notes
        FROM audit_items
        INNER JOIN audits ON audits.id = audit_items.audit_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        ORDER BY audits.audit_date DESC, audits.id DESC, audit_items.id ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_audit_reports_supervisor_responsibility_detail(filters=None, auditor_user_id=None, limit=2000):
    supervisor_reasons = ("no_asignado", "vencido", "no_apta_para_el_uso")
    extra_clauses = [
        "audit_items.status = 'no_cumple'",
        "LOWER(COALESCE(audit_items.non_compliance_reason, '')) IN (?, ?, ?)",
    ]
    where_sql, params = build_audits_where_sql_with_technicians(
        filters,
        auditor_user_id=auditor_user_id,
        extra_clauses=extra_clauses,
        extra_params=list(supervisor_reasons),
        exclude_vehicle_scope=True,
    )

    supervisor_expr = "COALESCE(technicians.supervisor_name, 'Sin supervisor')"
    technician_name_expr = "COALESCE(technicians.name, audits.technician_display_name, 'Sin técnico')"
    technician_employee_expr = "COALESCE(technicians.employee_code, audits.technician_employee_code, '')"

    rows = get_db().execute(
        f"""
        SELECT
            audits.id AS audit_id,
            audits.audit_date,
            audits.auditor_name,
            audits.installation_type,
            audits.result_status,
            audits.total_score,
            {supervisor_expr} AS supervisor_name,
            {technician_name_expr} AS technician_name,
            {technician_employee_expr} AS technician_employee_code,
            mobile_units.mobile_code,
            vehicles.plate AS vehicle_plate,
            audits.location,
            audit_items.section_title,
            audit_items.item_label,
            audit_items.non_compliance_reason,
            audit_items.notes
        FROM audit_items
        INNER JOIN audits ON audits.id = audit_items.audit_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        ORDER BY audits.audit_date DESC, audits.id DESC, audit_items.id ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_audit_reports_supply_requests_detail(filters=None, auditor_user_id=None, limit=2000):
    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    rows = get_db().execute(
        f"""
        SELECT
            audits.id AS audit_id,
            audits.audit_date,
            audits.auditor_name,
            audits.location,
            audits.installation_type,
            audits.total_score,
            audits.result_status,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            vehicles.plate AS vehicle_plate,
            audit_supply_requests.created_at,
            audit_supply_requests.section_title,
            audit_supply_requests.item_label,
            audit_supply_requests.request_type,
            audit_supply_requests.material_code,
            audit_supply_requests.quantity,
            audit_supply_requests.notes
        FROM audit_supply_requests
        INNER JOIN audits ON audits.id = audit_supply_requests.audit_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        ORDER BY audits.audit_date DESC, audits.id DESC, audit_supply_requests.id ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()

    detail = []
    for row in rows:
        payload = dict(row)
        payload["quantity"] = payload.get("quantity") if payload.get("quantity") is not None else 0
        detail.append(payload)
    return detail


def fetch_audit_reports_supply_requests_summary(filters=None, auditor_user_id=None, limit=2000):
    where_sql, params = build_audits_where_sql(filters, auditor_user_id=auditor_user_id, exclude_vehicle_scope=True)
    rows = get_db().execute(
        f"""
        SELECT
            audit_supply_requests.request_type,
            audit_supply_requests.material_code,
            COUNT(*) AS requests_count,
            COALESCE(SUM(COALESCE(audit_supply_requests.quantity, 0)), 0) AS total_quantity
        FROM audit_supply_requests
        INNER JOIN audits ON audits.id = audit_supply_requests.audit_id
        {where_sql}
        GROUP BY audit_supply_requests.request_type, audit_supply_requests.material_code
        ORDER BY total_quantity DESC, requests_count DESC, audit_supply_requests.material_code ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_audit_detail(audit_id, supervisor_scope_names=None):
    created_at_expr = "audits.created_at"
    where_clauses = ["audits.id = ?"]
    params = [audit_id]
    append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=supervisor_scope_names)
    row = get_db().execute(
        f"""
        SELECT
            audits.id,
            audits.audit_date,
            audits.auditor_name,
            audits.auditor_user_id,
            audits.sa_number,
            audits.auditor_signature_path,
            audits.technician_signature_path,
            audits.technician_display_name,
            audits.technician_employee_code,
            audits.technician_company_snapshot,
            audits.technician_supervisor_snapshot,
            audits.technician_center_snapshot,
            audits.location,
            audits.address,
            audits.installation_type,
            audits.total_score,
            audits.result_status,
            audits.record_scope,
            audits.audit_scope,
            audits.general_notes,
            audits.serialized_stock_status,
            audits.serialized_stock_notes,
            audits.material_stock_status,
            audits.material_stock_notes,
            audits.technician_id,
            {created_at_expr} AS created_at,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            COALESCE(technicians.employee_code, audits.technician_employee_code) AS employee_code,
            COALESCE(audits.technician_company_snapshot, technicians.company_name) AS technician_company,
            COALESCE(audits.technician_supervisor_snapshot, technicians.supervisor_name) AS technician_supervisor,
            COALESCE(audits.technician_center_snapshot, technicians.center_name) AS technician_center,
            vehicles.plate AS vehicle_plate,
            vehicles.brand AS vehicle_brand,
            vehicles.model AS vehicle_model,
            vehicles.unit_number AS vehicle_unit_number,
            vehicles.odometer_km AS vehicle_odometer_km,
            vehicles.extinguisher_expiry AS vehicle_extinguisher_expiry,
            vehicles.insurance_expiry AS vehicle_insurance_expiry,
            vehicles.gnc_expiry AS vehicle_gnc_expiry,
            vehicles.rto_expiry AS vehicle_rto_expiry,
            vehicles.botiquin_expiry AS vehicle_botiquin_expiry
        FROM audits
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        WHERE {' AND '.join(where_clauses)}
        """,
        tuple(params),
    ).fetchone()
    return dict(row) if row else None


def fetch_audit_items(audit_id):
    rows = get_db().execute(
        """
        SELECT
            id,
            section_key,
            section_title,
            item_key,
            item_label,
            status,
            is_critical,
            non_compliance_reason,
            notes,
            photo_path
        FROM audit_items
        WHERE audit_id = ?
        ORDER BY id ASC
        """,
        (audit_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_audit_supply_requests(audit_id):
    created_at_expr = "created_at"
    rows = get_db().execute(
        f"""
        SELECT
            id,
            {created_at_expr} AS created_at,
            section_title,
            item_label,
            request_type,
            material_code,
            quantity,
            notes
        FROM audit_supply_requests
        WHERE audit_id = ?
        ORDER BY id ASC
        """,
        (audit_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_supply_requests_feed(filters=None, auditor_user_id=None, supervisor_scope_names=None, limit=200):
    filters = filters or {}
    where_clauses = []
    params = []

    append_audit_visibility_filters(where_clauses, params, include_pruebas=False)
    append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=supervisor_scope_names)

    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()
    if from_date:
        where_clauses.append("audits.audit_date >= ?")
        params.append(from_date)
    if to_date:
        where_clauses.append("audits.audit_date <= ?")
        params.append(to_date)

    if auditor_user_id is not None:
        where_clauses.append("audits.auditor_user_id = ?")
        params.append(auditor_user_id)

    query = (filters.get("q") or "").strip()
    if query:
        like_value = f"%{query}%"
        if is_postgres():
            where_clauses.append(
                "("
                "COALESCE(audits.sa_number, '') ILIKE ? OR "
                "CAST(audits.id AS TEXT) ILIKE ? OR "
                "COALESCE(mobile_units.mobile_code, '') ILIKE ? OR "
                "COALESCE(technicians.name, audits.technician_display_name, '') ILIKE ? OR "
                "COALESCE(vehicles.plate, '') ILIKE ? OR "
                "COALESCE(audits.location, '') ILIKE ? OR "
                "COALESCE(audit_supply_requests.material_code, '') ILIKE ? OR "
                "COALESCE(audit_supply_requests.item_label, '') ILIKE ? OR "
                "COALESCE(audit_supply_requests.notes, '') ILIKE ?"
                ")"
            )
            params.extend([like_value] * 9)
        else:
            where_clauses.append(
                "("
                "LOWER(COALESCE(audits.sa_number, '')) LIKE ? OR "
                "LOWER(CAST(audits.id AS TEXT)) LIKE ? OR "
                "LOWER(COALESCE(mobile_units.mobile_code, '')) LIKE ? OR "
                "LOWER(COALESCE(technicians.name, audits.technician_display_name, '')) LIKE ? OR "
                "LOWER(COALESCE(vehicles.plate, '')) LIKE ? OR "
                "LOWER(COALESCE(audits.location, '')) LIKE ? OR "
                "LOWER(COALESCE(audit_supply_requests.material_code, '')) LIKE ? OR "
                "LOWER(COALESCE(audit_supply_requests.item_label, '')) LIKE ? OR "
                "LOWER(COALESCE(audit_supply_requests.notes, '')) LIKE ?"
                ")"
            )
            params.extend([like_value.lower()] * 9)

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)

    request_created_at_expr = "audit_supply_requests.created_at"
    rows = get_db().execute(
        f"""
        SELECT
            audit_supply_requests.id,
            {request_created_at_expr} AS created_at,
            audits.id AS audit_id,
            audits.audit_date,
            audits.sa_number,
            audits.location,
            audits.result_status,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            vehicles.plate AS vehicle_plate,
            audit_supply_requests.request_type,
            audit_supply_requests.item_label,
            audit_supply_requests.material_code,
            audit_supply_requests.quantity,
            audit_supply_requests.notes
        FROM audit_supply_requests
        INNER JOIN audits ON audits.id = audit_supply_requests.audit_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        INNER JOIN vehicles ON vehicles.id = audits.vehicle_id
        {where_sql}
        ORDER BY audit_supply_requests.created_at DESC, audit_supply_requests.id DESC
        LIMIT ?
        """,
        tuple(list(params) + [int(limit or 200)]),
    ).fetchall()
    normalized = [dict(row) for row in rows]
    return normalized


def fetch_audit_findings(audit_id):
    created_at_expr = "audit_findings.created_at"
    updated_at_expr = "audit_findings.updated_at"
    responded_at_expr = "audit_findings.responded_at"
    validated_at_expr = "audit_findings.validated_at"
    resolved_at_expr = "audit_findings.resolved_at"
    rows = get_db().execute(
        f"""
        SELECT
            audit_findings.id,
            audit_findings.audit_id,
            audit_findings.audit_item_id,
            audit_findings.supervisor_name,
            audit_findings.item_status,
            audit_findings.finding_status,
            audit_findings.priority,
            audit_findings.response_notes,
            audit_findings.evidence_path,
            audit_findings.validation_status,
            audit_findings.validation_notes,
            {created_at_expr} AS created_at,
            {updated_at_expr} AS updated_at,
            {responded_at_expr} AS responded_at,
            {validated_at_expr} AS validated_at,
            {resolved_at_expr} AS resolved_at,
            audit_items.section_title,
            audit_items.item_label,
            audit_items.is_critical,
            audit_items.non_compliance_reason,
            audit_items.notes AS item_notes,
            owners.username AS owner_username,
            responders.username AS responded_by_username,
            validators.username AS validated_by_username
        FROM audit_findings
        INNER JOIN audit_items ON audit_items.id = audit_findings.audit_item_id
        LEFT JOIN users AS owners ON owners.id = audit_findings.owner_user_id
        LEFT JOIN users AS responders ON responders.id = audit_findings.responded_by_user_id
        LEFT JOIN users AS validators ON validators.id = audit_findings.validated_by_user_id
        WHERE audit_findings.audit_id = ?
        ORDER BY audit_items.section_title ASC, audit_items.item_label ASC, audit_findings.id ASC
        """,
        (audit_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _append_pending_validation_where(where_clauses, params, overdue_only=False):
    where_clauses.append("audit_findings.finding_status = 'resuelto'")
    where_clauses.append("COALESCE(audit_findings.validation_status, '') != 'validado'")
    if not overdue_only:
        return

    cutoff_iso = _pending_validation_cutoff_in_app_tz(_pending_validation_alert_window_days()).isoformat()
    if is_postgres():
        where_clauses.append("audit_findings.resolved_at IS NOT NULL")
        where_clauses.append("(audit_findings.resolved_at AT TIME ZONE 'UTC')::date < ?::date")
        params.append(cutoff_iso)
    else:
        where_clauses.append("date(audit_findings.resolved_at) < date(?)")
        params.append(cutoff_iso)


def _build_findings_where_sql(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    filters = filters or {}
    where_clauses = []
    params = []

    append_audit_visibility_filters(where_clauses, params)

    if auditor_user_id is not None:
        where_clauses.append("audits.auditor_user_id = ?")
        params.append(auditor_user_id)

    append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=supervisor_scope_names)

    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()
    finding_status = (filters.get("finding_status") or "").strip()
    priority = (filters.get("priority") or "").strip()
    validation_status = (filters.get("validation_status") or "").strip()
    audit_id = (filters.get("audit_id") or "").strip()
    mobile_code = (filters.get("mobile_code") or "").strip()
    location = (filters.get("location") or "").strip()
    auditor = (filters.get("auditor") or "").strip()
    owner = (filters.get("owner") or "").strip()
    technician_supervisor = (filters.get("technician_supervisor") or "").strip()
    section_key = (filters.get("section_key") or "").strip()
    q = (filters.get("q") or "").strip()
    effectiveness = (filters.get("effectiveness") or "").strip().lower()
    quick_filter = (filters.get("quick_filter") or "").strip().lower()

    if from_date:
        where_clauses.append("audits.audit_date >= ?")
        params.append(from_date)

    if to_date:
        where_clauses.append("audits.audit_date <= ?")
        params.append(to_date)

    if finding_status:
        where_clauses.append("audit_findings.finding_status = ?")
        params.append(finding_status)

    if priority:
        where_clauses.append("audit_findings.priority = ?")
        params.append(priority)

    if validation_status:
        if validation_status == "__none__":
            where_clauses.append("COALESCE(audit_findings.validation_status, '') = ''")
        else:
            where_clauses.append("audit_findings.validation_status = ?")
            params.append(validation_status)

    if audit_id:
        where_clauses.append("CAST(audit_findings.audit_id AS TEXT) = ?")
        params.append(audit_id)

    if mobile_code:
        where_clauses.append("COALESCE(mobile_units.mobile_code, '') = ?")
        params.append(mobile_code)

    if location:
        where_clauses.append("COALESCE(audits.location, '') = ?")
        params.append(location)

    if auditor:
        where_clauses.append("COALESCE(auditor_users.username, audits.auditor_name, '') = ?")
        params.append(auditor)

    if owner:
        where_clauses.append("COALESCE(owners.username, '') = ?")
        params.append(owner)

    if technician_supervisor:
        where_clauses.append("COALESCE(audits.technician_supervisor_snapshot, technicians.supervisor_name, '') = ?")
        params.append(technician_supervisor)

    if section_key:
        where_clauses.append("COALESCE(audit_items.section_key, '') = ?")
        params.append(section_key)

    if q:
        like_value = f"%{q}%"
        if is_postgres():
            where_clauses.append(
                "("
                "CAST(audit_findings.audit_id AS TEXT) ILIKE ? OR "
                "CAST(audit_findings.id AS TEXT) ILIKE ? OR "
                "COALESCE(mobile_units.mobile_code, '') ILIKE ? OR "
                "COALESCE(audits.location, '') ILIKE ? OR "
                "COALESCE(auditor_users.username, audits.auditor_name, '') ILIKE ? OR "
                "COALESCE(owners.username, '') ILIKE ? OR "
                "COALESCE(audits.technician_supervisor_snapshot, technicians.supervisor_name, '') ILIKE ? OR "
                "COALESCE(technicians.name, audits.technician_display_name, '') ILIKE ? OR "
                "COALESCE(audit_items.section_title, '') ILIKE ? OR "
                "COALESCE(audit_items.item_label, '') ILIKE ? OR "
                "COALESCE(audit_findings.supervisor_name, '') ILIKE ?"
                ")"
            )
            params.extend([like_value] * 11)
        else:
            where_clauses.append(
                "("
                "LOWER(CAST(audit_findings.audit_id AS TEXT)) LIKE ? OR "
                "LOWER(CAST(audit_findings.id AS TEXT)) LIKE ? OR "
                "LOWER(COALESCE(mobile_units.mobile_code, '')) LIKE ? OR "
                "LOWER(COALESCE(audits.location, '')) LIKE ? OR "
                "LOWER(COALESCE(auditor_users.username, audits.auditor_name, '')) LIKE ? OR "
                "LOWER(COALESCE(owners.username, '')) LIKE ? OR "
                "LOWER(COALESCE(audits.technician_supervisor_snapshot, technicians.supervisor_name, '')) LIKE ? OR "
                "LOWER(COALESCE(technicians.name, audits.technician_display_name, '')) LIKE ? OR "
                "LOWER(COALESCE(audit_items.section_title, '')) LIKE ? OR "
                "LOWER(COALESCE(audit_items.item_label, '')) LIKE ? OR "
                "LOWER(COALESCE(audit_findings.supervisor_name, '')) LIKE ?"
                ")"
            )
            lowered = like_value.lower()
            params.extend([lowered] * 11)

    if effectiveness in {"pendiente", "por_vencer", "vencida"}:
        where_clauses.append("COALESCE(audit_findings.validation_status, '') = 'validado'")
        where_clauses.append("COALESCE(audit_findings.effectiveness_status, '') = 'pendiente'")
        where_clauses.append("COALESCE(audit_findings.effectiveness_due_date, '') != ''")

        alert_days = _effectiveness_alert_window_days()
        today_iso = _today_in_app_tz().isoformat()
        end_iso = _date_range_end_in_app_tz(alert_days).isoformat()
        if effectiveness == "vencida":
            if is_postgres():
                where_clauses.append("substring(audit_findings.effectiveness_due_date, 1, 10) ~ '^\\d{4}-\\d{2}-\\d{2}$'")
                where_clauses.append("to_date(substring(audit_findings.effectiveness_due_date, 1, 10), 'YYYY-MM-DD') < ?::date")
                params.append(today_iso)
            else:
                where_clauses.append("date(substr(audit_findings.effectiveness_due_date, 1, 10)) < date(?)")
                params.append(today_iso)
        elif effectiveness == "por_vencer":
            if is_postgres():
                where_clauses.append("substring(audit_findings.effectiveness_due_date, 1, 10) ~ '^\\d{4}-\\d{2}-\\d{2}$'")
                where_clauses.append("to_date(substring(audit_findings.effectiveness_due_date, 1, 10), 'YYYY-MM-DD') >= ?::date")
                where_clauses.append("to_date(substring(audit_findings.effectiveness_due_date, 1, 10), 'YYYY-MM-DD') <= ?::date")
                params.extend([today_iso, end_iso])
            else:
                where_clauses.append("date(substr(audit_findings.effectiveness_due_date, 1, 10)) >= date(?)")
                where_clauses.append("date(substr(audit_findings.effectiveness_due_date, 1, 10)) <= date(?)")
                params.extend([today_iso, end_iso])

    if quick_filter == "active":
        where_clauses.append("audit_findings.finding_status IN ('nuevo', 'respondido', 'resuelto', 'reabierto')")
    elif quick_filter == "high_priority":
        where_clauses.append("audit_findings.priority = 'alta'")
        where_clauses.append("audit_findings.finding_status != 'cerrado_definitivo'")
        where_clauses.append("COALESCE(audit_findings.effectiveness_status, '') != 'eficaz'")
    elif quick_filter == "closed":
        where_clauses.append("audit_findings.priority = 'alta'")
        where_clauses.append(
            "(audit_findings.finding_status = 'cerrado_definitivo' "
            "OR COALESCE(audit_findings.effectiveness_status, '') = 'eficaz')"
        )
    elif quick_filter == "reopened":
        where_clauses.append("audit_findings.finding_status = 'reabierto'")
    elif quick_filter == "pending_validation":
        _append_pending_validation_where(where_clauses, params)
    elif quick_filter == "new":
        where_clauses.append("audit_findings.finding_status = 'nuevo'")
    elif quick_filter == "in_progress":
        where_clauses.append("audit_findings.finding_status = 'respondido'")
    elif quick_filter == "overdue_validation":
        _append_pending_validation_where(where_clauses, params, overdue_only=True)
    elif quick_filter == "overdue_effectiveness":
        filters = dict(filters)
        filters["quick_filter"] = ""
        filters["effectiveness"] = "vencida"
        return _build_findings_where_sql(
            filters,
            auditor_user_id=auditor_user_id,
            supervisor_scope_names=supervisor_scope_names,
        )
    elif quick_filter in {"stale_treatment", "escalated_treatment"}:
        cutoff_iso = _treatment_update_cutoff_in_app_tz(
            _treatment_update_alert_window_days() if quick_filter == "stale_treatment" else _treatment_update_escalation_days()
        ).isoformat()
        where_clauses.append("audit_findings.finding_status = 'respondido'")
        if is_postgres():
            where_clauses.append("(audit_findings.updated_at AT TIME ZONE 'UTC')::date <= ?::date")
        else:
            where_clauses.append("date(audit_findings.updated_at) <= date(?)")
        params.append(cutoff_iso)
    elif quick_filter == "my_day":
        cutoff_iso = _treatment_update_cutoff_in_app_tz(_treatment_update_alert_window_days()).isoformat()
        stale_expr = (
            "(audit_findings.updated_at AT TIME ZONE 'UTC')::date <= ?::date"
            if is_postgres()
            else "date(audit_findings.updated_at) <= date(?)"
        )
        where_clauses.append(
            "("
            "audit_findings.finding_status = 'reabierto' "
            "OR audit_findings.finding_status = 'nuevo' "
            f"OR (audit_findings.finding_status = 'respondido' AND {stale_expr}) "
            "OR (audit_findings.finding_status = 'resuelto' "
            "AND COALESCE(audit_findings.validation_status, '') != 'validado')"
            ")"
        )
        params.append(cutoff_iso)

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)
    return where_sql, tuple(params)


def fetch_finding_stats(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    where_sql, params = _build_findings_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    effectiveness_alert_days = _effectiveness_alert_window_days()
    pending_validation_days = _pending_validation_alert_window_days()
    stale_treatment_days = _treatment_update_alert_window_days()
    escalated_treatment_days = _treatment_update_escalation_days()
    today_iso = _today_in_app_tz().isoformat()
    end_iso = _date_range_end_in_app_tz(effectiveness_alert_days).isoformat()
    pending_validation_cutoff_iso = _pending_validation_cutoff_in_app_tz(pending_validation_days).isoformat()
    stale_treatment_cutoff_iso = _treatment_update_cutoff_in_app_tz(stale_treatment_days).isoformat()
    escalated_treatment_cutoff_iso = _treatment_update_cutoff_in_app_tz(escalated_treatment_days).isoformat()

    if is_postgres():
        stale_treatment_sql = (
            "SUM(CASE WHEN audit_findings.finding_status = 'respondido' "
            "AND (audit_findings.updated_at AT TIME ZONE 'UTC')::date <= ?::date "
            "THEN 1 ELSE 0 END) AS stale_treatment_count"
        )
        escalated_treatment_sql = (
            "SUM(CASE WHEN audit_findings.finding_status = 'respondido' "
            "AND (audit_findings.updated_at AT TIME ZONE 'UTC')::date <= ?::date "
            "THEN 1 ELSE 0 END) AS escalated_treatment_count"
        )
        overdue_effectiveness_sql = (
            "SUM(CASE WHEN COALESCE(audit_findings.validation_status, '') = 'validado' "
            "AND COALESCE(audit_findings.effectiveness_status, '') = 'pendiente' "
            "AND substring(audit_findings.effectiveness_due_date, 1, 10) ~ '^\\d{4}-\\d{2}-\\d{2}$' "
            "AND to_date(substring(audit_findings.effectiveness_due_date, 1, 10), 'YYYY-MM-DD') < ?::date "
            "THEN 1 ELSE 0 END) AS overdue_effectiveness_count"
        )
        due_soon_effectiveness_sql = (
            "SUM(CASE WHEN COALESCE(audit_findings.validation_status, '') = 'validado' "
            "AND COALESCE(audit_findings.effectiveness_status, '') = 'pendiente' "
            "AND substring(audit_findings.effectiveness_due_date, 1, 10) ~ '^\\d{4}-\\d{2}-\\d{2}$' "
            "AND to_date(substring(audit_findings.effectiveness_due_date, 1, 10), 'YYYY-MM-DD') >= ?::date "
            "AND to_date(substring(audit_findings.effectiveness_due_date, 1, 10), 'YYYY-MM-DD') <= ?::date "
            "THEN 1 ELSE 0 END) AS due_soon_effectiveness_count"
        )
        overdue_validation_sql = (
            "SUM(CASE WHEN audit_findings.finding_status = 'resuelto' "
            "AND COALESCE(audit_findings.validation_status, '') != 'validado' "
            "AND audit_findings.resolved_at IS NOT NULL "
            "AND (audit_findings.resolved_at AT TIME ZONE 'UTC')::date < ?::date "
            "THEN 1 ELSE 0 END) AS overdue_validation_count"
        )
    else:
        stale_treatment_sql = (
            "SUM(CASE WHEN audit_findings.finding_status = 'respondido' "
            "AND date(audit_findings.updated_at) <= date(?) "
            "THEN 1 ELSE 0 END) AS stale_treatment_count"
        )
        escalated_treatment_sql = (
            "SUM(CASE WHEN audit_findings.finding_status = 'respondido' "
            "AND date(audit_findings.updated_at) <= date(?) "
            "THEN 1 ELSE 0 END) AS escalated_treatment_count"
        )
        overdue_effectiveness_sql = (
            "SUM(CASE WHEN COALESCE(audit_findings.validation_status, '') = 'validado' "
            "AND COALESCE(audit_findings.effectiveness_status, '') = 'pendiente' "
            "AND COALESCE(audit_findings.effectiveness_due_date, '') != '' "
            "AND date(substr(audit_findings.effectiveness_due_date, 1, 10)) < date(?) "
            "THEN 1 ELSE 0 END) AS overdue_effectiveness_count"
        )
        due_soon_effectiveness_sql = (
            "SUM(CASE WHEN COALESCE(audit_findings.validation_status, '') = 'validado' "
            "AND COALESCE(audit_findings.effectiveness_status, '') = 'pendiente' "
            "AND COALESCE(audit_findings.effectiveness_due_date, '') != '' "
            "AND date(substr(audit_findings.effectiveness_due_date, 1, 10)) >= date(?) "
            "AND date(substr(audit_findings.effectiveness_due_date, 1, 10)) <= date(?) "
            "THEN 1 ELSE 0 END) AS due_soon_effectiveness_count"
        )
        overdue_validation_sql = (
            "SUM(CASE WHEN audit_findings.finding_status = 'resuelto' "
            "AND COALESCE(audit_findings.validation_status, '') != 'validado' "
            "AND date(audit_findings.resolved_at) < date(?) "
            "THEN 1 ELSE 0 END) AS overdue_validation_count"
        )

    row = get_db().execute(
        f"""
        SELECT
            COUNT(*) AS total_findings,
            SUM(CASE WHEN audit_findings.finding_status IN ('nuevo', 'respondido', 'resuelto', 'reabierto') THEN 1 ELSE 0 END) AS active_findings,
            SUM(CASE WHEN audit_findings.finding_status = 'nuevo' THEN 1 ELSE 0 END) AS new_count,
            SUM(CASE WHEN audit_findings.finding_status = 'respondido' THEN 1 ELSE 0 END) AS in_progress_count,
            {stale_treatment_sql},
            {escalated_treatment_sql},
            SUM(CASE WHEN audit_findings.priority = 'alta' AND audit_findings.finding_status != 'cerrado_definitivo' AND COALESCE(audit_findings.effectiveness_status, '') != 'eficaz' THEN 1 ELSE 0 END) AS high_priority_count,
            SUM(CASE WHEN audit_findings.priority = 'alta' AND (audit_findings.finding_status = 'cerrado_definitivo' OR COALESCE(audit_findings.effectiveness_status, '') = 'eficaz') THEN 1 ELSE 0 END) AS high_priority_closed_count,
            SUM(CASE WHEN audit_findings.finding_status = 'reabierto' THEN 1 ELSE 0 END) AS reopened_count,
            SUM(CASE WHEN audit_findings.finding_status = 'resuelto' AND COALESCE(audit_findings.validation_status, '') != 'validado' THEN 1 ELSE 0 END) AS pending_validation_count,
            {overdue_validation_sql},
            {overdue_effectiveness_sql},
            {due_soon_effectiveness_sql},
            SUM(
                CASE
                    WHEN COALESCE(audit_findings.validation_status, '') = 'validado' OR audit_findings.finding_status = 'validado'
                    THEN 1
                    ELSE 0
                END
            ) AS validated_count
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        INNER JOIN audit_items ON audit_items.id = audit_findings.audit_item_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        LEFT JOIN users AS owners ON owners.id = audit_findings.owner_user_id
        {where_sql}
        """,
        (
            stale_treatment_cutoff_iso,
            escalated_treatment_cutoff_iso,
            pending_validation_cutoff_iso,
            today_iso,
            today_iso,
            end_iso,
            *params,
        ),
    ).fetchone()
    total_findings = row["total_findings"] or 0
    validated_count = row["validated_count"] or 0
    validation_rate = 0 if total_findings == 0 else round((validated_count / total_findings) * 100)
    return {
        "total_findings": total_findings,
        "active_findings": row["active_findings"] or 0,
        "new_count": row["new_count"] or 0,
        "in_progress_count": row["in_progress_count"] or 0,
        "stale_treatment_count": row["stale_treatment_count"] or 0,
        "escalated_treatment_count": row["escalated_treatment_count"] or 0,
        "high_priority_count": row["high_priority_count"] or 0,
        "high_priority_closed_count": row["high_priority_closed_count"] or 0,
        "reopened_count": row["reopened_count"] or 0,
        "pending_validation_count": row["pending_validation_count"] or 0,
        "overdue_validation_count": row["overdue_validation_count"] or 0,
        "overdue_effectiveness_count": row["overdue_effectiveness_count"] or 0,
        "due_soon_effectiveness_count": row["due_soon_effectiveness_count"] or 0,
        "pending_validation_alert_days": pending_validation_days,
        "treatment_alert_days": stale_treatment_days,
        "treatment_escalation_days": escalated_treatment_days,
        "validated_count": validated_count,
        "validation_rate": validation_rate,
    }


_FINDING_STATUS_LABELS = {
    "nuevo": "Nuevo",
    "respondido": "En tratamiento",
    "resuelto": "CER-PVE",
    "cerrado_definitivo": "Cerrado definitivo",
    "reabierto": "Reabierto",
}


def _parse_finding_datetime(value):
    """Parsea de forma tolerante los timestamps textuales (UTC) de los hallazgos."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?", text)
    if not match:
        return None
    year, month, day, hour, minute, second = match.groups()
    try:
        return datetime(
            int(year), int(month), int(day),
            int(hour or 0), int(minute or 0), int(second or 0),
        )
    except ValueError:
        return None


def _avg_or_none(values):
    clean = [v for v in values if v is not None]
    if not clean:
        return None
    result = round(sum(clean) / len(clean), 1)
    return result if result else 0.0


def fetch_performance_stats(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    """Métricas de desempeño por auditor y por supervisor responsable del circuito de hallazgos.

    Los cálculos de tiempos se hacen en Python para ser consistentes entre SQLite y PostgreSQL.
    """
    filters = filters or {}
    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()

    stale_days = _treatment_update_alert_window_days()
    escalated_days = _treatment_update_escalation_days()
    today = _today_in_app_tz()
    stale_cutoff = today - timedelta(days=stale_days)
    escalated_cutoff = today - timedelta(days=escalated_days)

    # Hallazgos del período (base para supervisores, tendencia y estados).
    finding_where, finding_params = _build_findings_where_sql(
        {"from_date": from_date, "to_date": to_date},
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    finding_rows = get_db().execute(
        f"""
        SELECT
            audit_findings.id AS finding_id,
            audit_findings.audit_id AS audit_id,
            COALESCE(
                NULLIF(TRIM(audits.technician_supervisor_snapshot), ''),
                NULLIF(TRIM(technicians.supervisor_name), ''),
                'Sin supervisor'
            ) AS supervisor_label,
            audit_findings.finding_status AS finding_status,
            audit_findings.priority AS priority,
            audit_findings.created_at AS created_at,
            audit_findings.updated_at AS updated_at,
            audit_findings.responded_at AS responded_at,
            audit_findings.resolved_at AS resolved_at,
            audit_findings.validation_status AS validation_status,
            audit_findings.effectiveness_status AS effectiveness_status,
            auditor_users.username AS auditor_username,
            audits.auditor_name AS auditor_name
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        INNER JOIN audit_items ON audit_items.id = audit_findings.audit_item_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        LEFT JOIN users AS owners ON owners.id = audit_findings.owner_user_id
        {finding_where}
        """,
        tuple(finding_params),
    ).fetchall()

    # Productividad por auditor (auditorías e ítems auditados).
    audit_where = []
    audit_params = []
    append_audit_visibility_filters(audit_where, audit_params)
    if auditor_user_id is not None:
        audit_where.append("audits.auditor_user_id = ?")
        audit_params.append(auditor_user_id)
    append_supervisor_scope_filters(audit_where, audit_params, supervisor_scope_names=supervisor_scope_names)
    if from_date:
        audit_where.append("audits.audit_date >= ?")
        audit_params.append(from_date)
    if to_date:
        audit_where.append("audits.audit_date <= ?")
        audit_params.append(to_date)
    audit_where_sql = ("WHERE " + " AND ".join(audit_where)) if audit_where else ""
    audit_rows = get_db().execute(
        f"""
        SELECT
            COALESCE(auditor_users.username, audits.auditor_name, '') AS person,
            COUNT(DISTINCT audits.id) AS audits_count,
            COUNT(audit_items.id) AS items_count,
            SUM(CASE WHEN audit_items.status IN ('no_cumple', 'nc_menor', 'nc_mayor') THEN 1 ELSE 0 END) AS nc_count
        FROM audits
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        LEFT JOIN audit_items ON audit_items.audit_id = audits.id
        {audit_where_sql}
        GROUP BY COALESCE(auditor_users.username, audits.auditor_name, '')
        """,
        tuple(audit_params),
    ).fetchall()

    def _empty_auditor(person):
        return {
            "person": person,
            "audits_count": 0,
            "items_count": 0,
            "nc_count": 0,
            "findings_count": 0,
            "high_priority_count": 0,
            "nc_rate": 0,
        }

    auditor_map = {}
    for row in audit_rows:
        person = (row["person"] or "").strip() or "Sin auditor"
        entry = auditor_map.setdefault(person, _empty_auditor(person))
        entry["audits_count"] += int(row["audits_count"] or 0)
        entry["items_count"] += int(row["items_count"] or 0)
        entry["nc_count"] += int(row["nc_count"] or 0)

    def _empty_supervisor(person):
        return {
            "person": person,
            "assigned": 0,
            "responded": 0,
            "pending_first": 0,
            "backlog": 0,
            "stale": 0,
            "escalated": 0,
            "reopened": 0,
            "closed": 0,
            "validated": 0,
            "oldest_open_days": None,
            "first_response_days": [],
            "resolution_days": [],
        }

    supervisor_map = {}
    status_counts = {}
    trend_created = {}
    trend_closed = {}
    all_first_response = []
    all_resolution = []

    for row in finding_rows:
        person = (row["supervisor_label"] or "").strip() or "Sin supervisor"
        entry = supervisor_map.setdefault(person, _empty_supervisor(person))
        entry["assigned"] += 1

        status = (row["finding_status"] or "").strip().lower()
        effectiveness = (row["effectiveness_status"] or "").strip().lower()
        is_closed = status == "cerrado_definitivo" or effectiveness == "eficaz"
        status_counts[status] = status_counts.get(status, 0) + 1

        created_dt = _parse_finding_datetime(row["created_at"])
        responded_dt = _parse_finding_datetime(row["responded_at"])
        resolved_dt = _parse_finding_datetime(row["resolved_at"])
        updated_dt = _parse_finding_datetime(row["updated_at"])

        if responded_dt:
            entry["responded"] += 1
            if created_dt:
                duration = (responded_dt - created_dt).total_seconds() / 86400.0
                entry["first_response_days"].append(duration)
                all_first_response.append(duration)
        else:
            entry["pending_first"] += 1

        if status in ("nuevo", "respondido", "resuelto", "reabierto"):
            entry["backlog"] += 1
            if created_dt:
                age = (today - created_dt.date()).days
                if entry["oldest_open_days"] is None or age > entry["oldest_open_days"]:
                    entry["oldest_open_days"] = age

        if status == "respondido" and updated_dt:
            if updated_dt.date() <= stale_cutoff:
                entry["stale"] += 1
            if updated_dt.date() <= escalated_cutoff:
                entry["escalated"] += 1

        if status == "reabierto":
            entry["reopened"] += 1
        if is_closed:
            entry["closed"] += 1
        if (row["validation_status"] or "").strip().lower() == "validado" or status == "validado":
            entry["validated"] += 1

        if responded_dt and resolved_dt:
            resolution = (resolved_dt - responded_dt).total_seconds() / 86400.0
            entry["resolution_days"].append(resolution)
            all_resolution.append(resolution)

        if created_dt:
            key = created_dt.strftime("%Y-%m")
            trend_created[key] = trend_created.get(key, 0) + 1
        if is_closed:
            closed_dt = resolved_dt or updated_dt
            if closed_dt:
                key = closed_dt.strftime("%Y-%m")
                trend_closed[key] = trend_closed.get(key, 0) + 1

        auditor_person = (row["auditor_username"] or row["auditor_name"] or "").strip() or "Sin auditor"
        auditor_entry = auditor_map.setdefault(auditor_person, _empty_auditor(auditor_person))
        auditor_entry["findings_count"] += 1
        if (row["priority"] or "").strip().lower() == "alta":
            auditor_entry["high_priority_count"] += 1

    auditors = []
    for entry in auditor_map.values():
        items = entry["items_count"]
        entry["nc_rate"] = round((entry["nc_count"] / items) * 100) if items else 0
        auditors.append(entry)
    auditors.sort(key=lambda item: (item["audits_count"], item["findings_count"]), reverse=True)

    supervisors = []
    for entry in supervisor_map.values():
        entry["avg_first_response_days"] = _avg_or_none(entry.pop("first_response_days"))
        entry["avg_resolution_days"] = _avg_or_none(entry.pop("resolution_days"))
        assigned = entry["assigned"]
        entry["reopen_rate"] = round((entry["reopened"] / assigned) * 100) if assigned else 0
        entry["validation_rate"] = round((entry["validated"] / assigned) * 100) if assigned else 0
        supervisors.append(entry)
    supervisors.sort(key=lambda item: (item["backlog"], item["assigned"]), reverse=True)

    total_findings = len(finding_rows)
    total_audits = sum(item["audits_count"] for item in auditors)
    backlog_total = sum(item["backlog"] for item in supervisors)
    reopened_total = sum(item["reopened"] for item in supervisors)
    validated_total = sum(item["validated"] for item in supervisors)
    summary = {
        "total_findings": total_findings,
        "total_audits": total_audits,
        "backlog": backlog_total,
        "pending_first_total": sum(item["pending_first"] for item in supervisors),
        "stale_total": sum(item["stale"] for item in supervisors),
        "escalated_total": sum(item["escalated"] for item in supervisors),
        "reopened_total": reopened_total,
        "closed_total": sum(item["closed"] for item in supervisors),
        "avg_first_response_days": _avg_or_none(all_first_response),
        "avg_resolution_days": _avg_or_none(all_resolution),
        "reopen_rate": round((reopened_total / total_findings) * 100) if total_findings else 0,
        "validation_rate": round((validated_total / total_findings) * 100) if total_findings else 0,
        "treatment_alert_days": stale_days,
        "treatment_escalation_days": escalated_days,
    }

    trend_periods = sorted(set(trend_created) | set(trend_closed))
    trend = [
        {"period": period, "created": trend_created.get(period, 0), "closed": trend_closed.get(period, 0)}
        for period in trend_periods
    ][-12:]

    status_breakdown = [
        {"status": key, "label": _FINDING_STATUS_LABELS.get(key, key.title() or "Sin estado"), "count": count}
        for key, count in sorted(status_counts.items(), key=lambda item: item[1], reverse=True)
    ]

    return {
        "summary": summary,
        "auditors": auditors,
        "supervisors": supervisors,
        "trend": trend,
        "status_breakdown": status_breakdown,
    }


def _technician_coverage_bucket(days_since):
    if days_since is None:
        return "never"
    if days_since <= 30:
        return "0-30"
    if days_since <= 60:
        return "31-60"
    if days_since <= 90:
        return "61-90"
    return "90+"


def _days_since_date(date_str, today):
    if not date_str:
        return None
    try:
        parsed = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None
    return max(0, (today - parsed).days)


def fetch_technician_coverage_stats(auditor_user_id=None, threshold_days=90, filters=None):
    """Cobertura y prioridad de auditoría por técnico.

    La antigüedad ("días sin auditar") y los indicadores de calidad se calculan SIEMPRE
    sobre todas las auditorías oficiales (cualquier auditor), para reflejar cuándo fue
    auditado el técnico por última vez y no solo por el auditor en sesión.

    Para el rol auditor el universo (cartera) son los técnicos activos que ese auditor
    auditó alguna vez; para roles globales (admin/gerente) son todos los técnicos activos.
    Los cálculos de antigüedad se hacen en Python para ser consistentes entre dialectos.

    ``filters`` acepta: ``is_active`` ('1' activos, '0' inactivos, 'all' ambos; por defecto '1'),
    ``q`` (búsqueda por nombre o móvil), ``page`` y ``page_size``. El estado afecta KPIs,
    gráfico y listado; la búsqueda y la paginación afectan solo al listado.
    """
    today = _today_in_app_tz()
    threshold_days = int(threshold_days or 90)
    scope = "auditor" if auditor_user_id is not None else "global"

    filters = filters or {}
    is_active_filter = (filters.get("is_active") or "1").strip()
    search_term = (filters.get("q") or "").strip().upper()
    bucket_filter = (filters.get("bucket") or "").strip()
    try:
        page = max(1, int(filters.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = max(1, min(200, int(filters.get("page_size") or 20)))
    except (TypeError, ValueError):
        page_size = 20

    visibility = []
    visibility_params = []
    append_audit_visibility_filters(visibility, visibility_params)
    audit_join = "audits.technician_id = technicians.id"
    if visibility:
        audit_join += " AND " + " AND ".join(visibility)

    tech_where = []
    if is_active_filter == "1":
        tech_where.append("COALESCE(technicians.is_active, 1) = 1")
    elif is_active_filter == "0":
        tech_where.append("COALESCE(technicians.is_active, 1) = 0")
    tech_where_sql = ("WHERE " + " AND ".join(tech_where)) if tech_where else ""

    rows = get_db().execute(
        f"""
        SELECT
            technicians.id AS technician_id,
            technicians.name AS name,
            technicians.employee_code AS employee_code,
            COALESCE(NULLIF(TRIM(technicians.supervisor_name), ''), 'Sin supervisor') AS supervisor_label,
            MAX(audits.audit_date) AS last_audit_date,
            COUNT(DISTINCT audits.id) AS audits_count,
            COUNT(audit_items.id) AS items_count,
            SUM(CASE WHEN audit_items.status IN ('no_cumple', 'nc_menor', 'nc_mayor') THEN 1 ELSE 0 END) AS nc_count,
            SUM(CASE WHEN audit_items.status = 'nc_mayor' THEN 1 ELSE 0 END) AS critical_count
        FROM technicians
        LEFT JOIN audits ON {audit_join}
        LEFT JOIN audit_items ON audit_items.audit_id = audits.id
        {tech_where_sql}
        GROUP BY technicians.id
        """,
        tuple(visibility_params),
    ).fetchall()

    # Cartera del auditor: técnicos que este auditor auditó alguna vez + su última fecha propia.
    cartera_last_own = None
    if auditor_user_id is not None:
        cartera_where = []
        cartera_params = [auditor_user_id]
        append_audit_visibility_filters(cartera_where, cartera_params)
        cartera_sql = (
            "SELECT audits.technician_id AS technician_id, MAX(audits.audit_date) AS last_own_date "
            "FROM audits WHERE audits.auditor_user_id = ?"
        )
        if cartera_where:
            cartera_sql += " AND " + " AND ".join(cartera_where)
        cartera_sql += " GROUP BY audits.technician_id"
        cartera_last_own = {}
        for row in get_db().execute(cartera_sql, tuple(cartera_params)).fetchall():
            if row["technician_id"] is not None:
                cartera_last_own[row["technician_id"]] = (row["last_own_date"] or "").strip() or None

    # Último resultado por técnico (estado de la auditoría más reciente, de cualquier auditor).
    # Se resuelve en SQL con ROW_NUMBER (una fila por técnico) para no traer todo el histórico.
    detail_where = []
    detail_params = []
    append_audit_visibility_filters(detail_where, detail_params)
    detail_where_sql = ("WHERE " + " AND ".join(detail_where)) if detail_where else ""
    detail_rows = get_db().execute(
        f"""
        SELECT technician_id, audit_date, result_status
        FROM (
            SELECT
                audits.technician_id AS technician_id,
                audits.audit_date AS audit_date,
                audits.result_status AS result_status,
                ROW_NUMBER() OVER (
                    PARTITION BY audits.technician_id
                    ORDER BY audits.audit_date DESC, audits.id DESC
                ) AS rn
            FROM audits
            {detail_where_sql}
        ) ranked
        WHERE rn = 1
        """,
        tuple(detail_params),
    ).fetchall()

    last_result = {}
    for row in detail_rows:
        technician_id = row["technician_id"]
        if technician_id is None:
            continue
        last_result[technician_id] = ((row["audit_date"] or "").strip(), row["result_status"])

    # Último QC por técnico (cualquier auditor, scope oficial).
    qc_where = []
    qc_params = []
    append_qc_visibility_filters(qc_where, qc_params)
    qc_where_sql = ("WHERE " + " AND ".join(qc_where)) if qc_where else ""
    qc_rows = get_db().execute(
        f"""
        SELECT
            qc_sessions.technician_id AS technician_id,
            MAX(qc_sessions.qc_date) AS last_qc_date,
            COUNT(*) AS qc_count
        FROM qc_sessions
        {qc_where_sql}
        GROUP BY qc_sessions.technician_id
        """,
        tuple(qc_params),
    ).fetchall()

    qc_by_technician = {}
    for row in qc_rows:
        technician_id = row["technician_id"]
        if technician_id is None:
            continue
        qc_by_technician[technician_id] = {
            "last_qc_date": (row["last_qc_date"] or "").strip() or None,
            "qc_count": int(row["qc_count"] or 0),
        }

    technicians = []
    bucket_counts = {"0-30": 0, "31-60": 0, "61-90": 0, "90+": 0, "never": 0}
    aging_values = []
    never_audited = 0
    over_threshold = 0

    for row in rows:
        technician_id = row["technician_id"]
        if cartera_last_own is not None and technician_id not in cartera_last_own:
            continue
        last_audit_date = (row["last_audit_date"] or "").strip() or None
        days_since = _days_since_date(last_audit_date, today)
        last_own_audit_date = (
            cartera_last_own.get(technician_id) if cartera_last_own is not None else None
        )
        days_since_own = _days_since_date(last_own_audit_date, today)
        qc_info = qc_by_technician.get(technician_id) or {}
        last_qc_date = qc_info.get("last_qc_date")
        qc_count = int(qc_info.get("qc_count") or 0)
        days_since_qc = _days_since_date(last_qc_date, today)

        items_count = int(row["items_count"] or 0)
        nc_count = int(row["nc_count"] or 0)
        critical_count = int(row["critical_count"] or 0)
        nc_rate = round((nc_count / items_count) * 100) if items_count else 0

        bucket = _technician_coverage_bucket(days_since)
        bucket_counts[bucket] += 1

        if days_since is None:
            never_audited += 1
            priority_label, priority_tone, rank = "Sin auditar", "danger", 0
            reason = "Nunca auditado"
        else:
            aging_values.append(days_since)
            if days_since > threshold_days:
                over_threshold += 1
                priority_label, priority_tone, rank = "Urgente", "danger", 1
            elif days_since > 60:
                priority_label, priority_tone, rank = "Alta", "warning", 2
            elif days_since > 30:
                priority_label, priority_tone, rank = "Media", "neutral", 3
            else:
                priority_label, priority_tone, rank = "Al día", "ok", 4
            reason = f"{days_since} días sin auditar"
        if critical_count:
            reason = f"{reason} · {critical_count} crítica(s) previa(s)"

        last_entry = last_result.get(technician_id)
        technicians.append(
            {
                "technician_id": technician_id,
                "name": (row["name"] or "").strip() or "—",
                "employee_code": (row["employee_code"] or "").strip(),
                "supervisor_label": (row["supervisor_label"] or "").strip() or "Sin supervisor",
                "last_audit_date": last_audit_date,
                "days_since": days_since,
                "last_own_audit_date": last_own_audit_date,
                "days_since_own": days_since_own,
                "last_qc_date": last_qc_date,
                "days_since_qc": days_since_qc,
                "qc_count": qc_count,
                "last_audit_result": last_entry[1] if last_entry else None,
                "audits_count": int(row["audits_count"] or 0),
                "nc_count": nc_count,
                "critical_count": critical_count,
                "nc_rate": nc_rate,
                "priority_label": priority_label,
                "priority_tone": priority_tone,
                "reason": reason,
                "bucket": bucket,
                "_rank": rank,
            }
        )

    technicians.sort(
        key=lambda item: (
            item["_rank"],
            -(item["days_since"] if item["days_since"] is not None else 9999),
            -item["critical_count"],
            -item["nc_rate"],
            item["name"],
        )
    )
    for item in technicians:
        item.pop("_rank", None)

    # KPIs y gráfico: sobre el universo filtrado por estado (sin búsqueda ni paginación).
    summary = {
        "total_technicians": len(technicians),
        "never_audited": never_audited,
        "over_threshold": over_threshold,
        "threshold_days": threshold_days,
        "avg_days_since_audit": _avg_or_none(aging_values),
    }

    buckets = [
        {"key": "0-30", "label": "0-30 días", "count": bucket_counts["0-30"]},
        {"key": "31-60", "label": "31-60 días", "count": bucket_counts["31-60"]},
        {"key": "61-90", "label": "61-90 días", "count": bucket_counts["61-90"]},
        {"key": "90+", "label": "+90 días", "count": bucket_counts["90+"]},
        {"key": "never", "label": "Nunca auditado", "count": bucket_counts["never"]},
    ]

    # Listado: filtro por tramo + búsqueda (nombre o móvil) + paginación.
    listed = technicians
    if bucket_filter:
        listed = [item for item in listed if item["bucket"] == bucket_filter]
    if search_term:
        listed = [
            item
            for item in listed
            if search_term in (item["name"] or "").upper()
            or search_term in (item["employee_code"] or "").upper()
        ]

    listed_total = len(listed)
    page_count = max(1, (listed_total + page_size - 1) // page_size) if listed_total else 1
    if page > page_count:
        page = page_count
    offset = (page - 1) * page_size
    page_rows = listed[offset:offset + page_size]

    has_prev_page = page > 1
    has_next_page = (offset + page_size) < listed_total

    pages_window = []
    if page_count <= 9:
        pages_window = list(range(1, page_count + 1))
    else:
        pages_window.append(1)
        if page - 2 > 2:
            pages_window.append(None)
        start = max(2, page - 2)
        end = min(page_count - 1, page + 2)
        for p in range(start, end + 1):
            pages_window.append(p)
        if page + 2 < page_count - 1:
            pages_window.append(None)
        pages_window.append(page_count)

    return {
        "scope": scope,
        "summary": summary,
        "buckets": buckets,
        "technicians": page_rows,
        "technicians_total": listed_total,
        "page": page,
        "page_size": page_size,
        "page_count": page_count,
        "has_prev_page": has_prev_page,
        "has_next_page": has_next_page,
        "pages_window": pages_window,
    }


def fetch_finding_status_breakdown(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    where_sql, params = _build_findings_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT
            audit_findings.finding_status,
            COUNT(*) AS findings_count
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        INNER JOIN audit_items ON audit_items.id = audit_findings.audit_item_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        LEFT JOIN users AS owners ON owners.id = audit_findings.owner_user_id
        {where_sql}
        GROUP BY audit_findings.finding_status
        """,
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_findings(filters=None, auditor_user_id=None, supervisor_scope_names=None, limit=50, offset=0):
    filters = filters or {}
    created_at_expr = "audit_findings.created_at"
    updated_at_expr = "audit_findings.updated_at"
    where_sql, params = _build_findings_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )

    sort_key = (filters.get("sort") or "").strip()
    sort_dir = (filters.get("dir") or "").strip().lower()
    direction_sql = "ASC" if sort_dir == "asc" else "DESC"

    effectiveness_base = (
        "substring(audit_findings.effectiveness_due_date, 1, 10)"
        if is_postgres()
        else "substr(audit_findings.effectiveness_due_date, 1, 10)"
    )
    effectiveness_fill = "'9999-12-31'" if direction_sql == "ASC" else "''"
    effectiveness_expr = f"COALESCE(NULLIF({effectiveness_base}, ''), {effectiveness_fill})"

    sort_map = {
        "audit_date": "audits.audit_date",
        "mobile_code": "COALESCE(mobile_units.mobile_code, '')",
        "technician_name": "COALESCE(technicians.name, audits.technician_display_name, '')",
        "section_title": "COALESCE(audit_items.section_title, '')",
        "item_label": "COALESCE(audit_items.item_label, '')",
        "non_compliance_reason": "COALESCE(audit_items.non_compliance_reason, '')",
        "supervisor_name": "COALESCE(audit_findings.supervisor_name, '')",
        "priority": "CASE COALESCE(audit_findings.priority, '') WHEN 'alta' THEN 0 WHEN 'media' THEN 1 ELSE 2 END",
        "finding_status": "COALESCE(audit_findings.finding_status, '')",
        "validation_status": "COALESCE(audit_findings.validation_status, '')",
        "effectiveness_due_date": effectiveness_expr,
    }

    order_params = []
    if sort_key == "urgency":
        stale_cutoff = _treatment_update_cutoff_in_app_tz(_treatment_update_alert_window_days()).isoformat()
        escalated_cutoff = _treatment_update_cutoff_in_app_tz(_treatment_update_escalation_days()).isoformat()
        validation_cutoff = _pending_validation_cutoff_in_app_tz(_pending_validation_alert_window_days()).isoformat()
        if is_postgres():
            stale_cond = "(audit_findings.updated_at AT TIME ZONE 'UTC')::date <= ?::date"
            escalated_cond = "(audit_findings.updated_at AT TIME ZONE 'UTC')::date <= ?::date"
            validation_cond = "(audit_findings.resolved_at AT TIME ZONE 'UTC')::date <= ?::date"
        else:
            stale_cond = "date(audit_findings.updated_at) <= date(?)"
            escalated_cond = "date(audit_findings.updated_at) <= date(?)"
            validation_cond = "date(audit_findings.resolved_at) <= date(?)"
        order_by_sql = (
            "CASE "
            "WHEN audit_findings.finding_status = 'reabierto' THEN 0 "
            f"WHEN audit_findings.finding_status = 'respondido' AND {escalated_cond} THEN 1 "
            f"WHEN audit_findings.finding_status = 'respondido' AND {stale_cond} THEN 2 "
            "WHEN audit_findings.finding_status = 'resuelto' "
            "AND COALESCE(audit_findings.validation_status, '') != 'validado' "
            f"AND {validation_cond} THEN 3 "
            "WHEN audit_findings.finding_status = 'nuevo' THEN 4 "
            "WHEN audit_findings.finding_status = 'respondido' THEN 5 "
            "WHEN audit_findings.finding_status = 'resuelto' THEN 6 "
            "ELSE 7 END ASC, "
            "CASE audit_findings.priority WHEN 'alta' THEN 0 WHEN 'media' THEN 1 ELSE 2 END ASC, "
            "audit_findings.created_at ASC, audit_findings.id ASC"
        )
        order_params = [escalated_cutoff, stale_cutoff, validation_cutoff]
    else:
        sort_expr = sort_map.get(sort_key)
        if sort_expr:
            order_by_sql = f"{sort_expr} {direction_sql}, audits.audit_date DESC, audit_findings.updated_at DESC, audit_findings.id DESC"
        else:
            order_by_sql = "audits.audit_date DESC, audit_findings.updated_at DESC, audit_findings.id DESC"

    rows = get_db().execute(
        f"""
        SELECT
            audit_findings.id,
            audit_findings.audit_id,
            audit_findings.supervisor_name,
            audit_findings.item_status,
            audit_findings.finding_status,
            audit_findings.priority,
            audit_findings.validation_status,
            audit_findings.treatment_reason,
            audit_findings.treatment_note,
            audit_findings.treatment_next_step,
            audit_findings.treatment_commitment_date,
            audit_findings.evidence_path,
            audit_findings.effectiveness_due_date,
            audit_findings.effectiveness_status,
            {created_at_expr} AS created_at,
            {updated_at_expr} AS updated_at,
            audits.audit_date,
            COALESCE(auditor_users.username, audits.auditor_name) AS auditor_name,
            audits.result_status,
            audits.location,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            audit_items.section_title,
            audit_items.item_label,
            audit_items.non_compliance_reason,
            owners.username AS owner_username
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        INNER JOIN audit_items ON audit_items.id = audit_findings.audit_item_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        LEFT JOIN users AS owners ON owners.id = audit_findings.owner_user_id
        {where_sql}
        ORDER BY {order_by_sql}
        LIMIT ?
        OFFSET ?
        """,
        tuple(list(params) + order_params + [limit, offset]),
    ).fetchall()
    normalized = [dict(row) for row in rows]
    _annotate_findings_effectiveness(normalized)
    return normalized


def count_findings(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    where_sql, params = _build_findings_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    row = get_db().execute(
        f"""
        SELECT COUNT(*) AS findings_total
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        INNER JOIN audit_items ON audit_items.id = audit_findings.audit_item_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        LEFT JOIN users AS auditor_users ON auditor_users.id = audits.auditor_user_id
        LEFT JOIN users AS owners ON owners.id = audit_findings.owner_user_id
        {where_sql}
        """,
        params,
    ).fetchone()
    return int((row["findings_total"] or 0) if row else 0)


def fetch_finding_detail(finding_id, auditor_user_id=None, supervisor_scope_names=None):
    created_at_expr = "audit_findings.created_at"
    updated_at_expr = "audit_findings.updated_at"
    responded_at_expr = "audit_findings.responded_at"
    validated_at_expr = "audit_findings.validated_at"
    resolved_at_expr = "audit_findings.resolved_at"
    effectiveness_verified_at_expr = "audit_findings.effectiveness_verified_at"
    where_sql, params = _build_findings_where_sql(
        {"finding_id": finding_id},
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    extra_where = "audit_findings.id = ?"
    query_params = [finding_id]
    if where_sql:
        where_sql = where_sql + " AND " + extra_where
        query_params = list(params) + [finding_id]
    else:
        where_sql = "WHERE " + extra_where

    row = get_db().execute(
        f"""
        SELECT
            audit_findings.id,
            audit_findings.audit_id,
            audit_findings.audit_item_id,
            audit_findings.technician_id,
            audit_findings.supervisor_name,
            audit_findings.owner_user_id,
            audit_findings.item_status,
            audit_findings.finding_status,
            audit_findings.priority,
            audit_findings.response_notes,
            audit_findings.treatment_reason,
            audit_findings.treatment_note,
            audit_findings.treatment_next_step,
            audit_findings.treatment_commitment_date,
            audit_findings.evidence_path,
            audit_findings.closure_criteria,
            audit_findings.effectiveness_due_date,
            audit_findings.effectiveness_status,
            audit_findings.effectiveness_notes,
            {effectiveness_verified_at_expr} AS effectiveness_verified_at,
            audit_findings.validation_status,
            audit_findings.validation_notes,
            {created_at_expr} AS created_at,
            {updated_at_expr} AS updated_at,
            {responded_at_expr} AS responded_at,
            {validated_at_expr} AS validated_at,
            {resolved_at_expr} AS resolved_at,
            audits.audit_date,
            audits.auditor_name,
            audits.auditor_user_id,
            audits.sa_number,
            audits.location,
            audits.installation_type,
            audits.result_status,
            audits.total_score,
            audits.technician_company_snapshot,
            audits.technician_supervisor_snapshot,
            audits.technician_center_snapshot,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            COALESCE(technicians.employee_code, audits.technician_employee_code) AS technician_employee_code,
            audit_items.section_key,
            audit_items.section_title,
            audit_items.item_key,
            audit_items.item_label,
            audit_items.is_critical,
            audit_items.non_compliance_reason,
            audit_items.notes AS item_notes,
            audit_items.photo_path,
            owners.username AS owner_username,
            responders.username AS responded_by_username,
            validators.username AS validated_by_username,
            effectiveness_verifiers.username AS effectiveness_verified_by_username
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        INNER JOIN audit_items ON audit_items.id = audit_findings.audit_item_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        LEFT JOIN users AS owners ON owners.id = audit_findings.owner_user_id
        LEFT JOIN users AS responders ON responders.id = audit_findings.responded_by_user_id
        LEFT JOIN users AS validators ON validators.id = audit_findings.validated_by_user_id
        LEFT JOIN users AS effectiveness_verifiers ON effectiveness_verifiers.id = audit_findings.effectiveness_verified_by_user_id
        {where_sql}
        """,
        tuple(query_params),
    ).fetchone()
    result = dict(row) if row else None
    if result:
        _annotate_effectiveness_due(result)
        _annotate_treatment_tracking(result)
        _annotate_finding_state(result)
        result["completion_checklist"] = build_finding_completion_checklist(result)
        result["lifecycle_timeline"] = build_finding_timeline(result)
    return result


def fetch_effectiveness_alerts(auditor_user_id=None, supervisor_scope_names=None, limit=8):
    where_clauses = []
    params = []

    append_audit_visibility_filters(where_clauses, params)
    append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=supervisor_scope_names)

    if auditor_user_id is not None:
        where_clauses.append("audits.auditor_user_id = ?")
        params.append(auditor_user_id)

    where_clauses.append("COALESCE(audit_findings.validation_status, '') = 'validado'")
    where_clauses.append("COALESCE(audit_findings.effectiveness_status, '') = 'pendiente'")
    where_clauses.append("COALESCE(audit_findings.effectiveness_due_date, '') != ''")
    if is_postgres():
        where_clauses.append("substring(audit_findings.effectiveness_due_date, 1, 10) ~ '^\\d{4}-\\d{2}-\\d{2}$'")

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)

    alert_days = _effectiveness_alert_window_days()
    today_iso = _today_in_app_tz().isoformat()
    end_iso = _date_range_end_in_app_tz(alert_days).isoformat()

    if is_postgres():
        overdue_expr = "to_date(substring(audit_findings.effectiveness_due_date, 1, 10), 'YYYY-MM-DD') < ?::date"
        due_soon_expr = (
            "to_date(substring(audit_findings.effectiveness_due_date, 1, 10), 'YYYY-MM-DD') >= ?::date "
            "AND to_date(substring(audit_findings.effectiveness_due_date, 1, 10), 'YYYY-MM-DD') <= ?::date"
        )
        count_params = tuple(list(params) + [today_iso, today_iso, end_iso])
    else:
        overdue_expr = "date(substr(audit_findings.effectiveness_due_date, 1, 10)) < date(?)"
        due_soon_expr = (
            "date(substr(audit_findings.effectiveness_due_date, 1, 10)) >= date(?) "
            "AND date(substr(audit_findings.effectiveness_due_date, 1, 10)) <= date(?)"
        )
        count_params = tuple(list(params) + [today_iso, today_iso, end_iso])

    count_row = get_db().execute(
        f"""
        SELECT
            SUM(CASE WHEN {overdue_expr} THEN 1 ELSE 0 END) AS overdue_count,
            SUM(CASE WHEN {due_soon_expr} THEN 1 ELSE 0 END) AS due_soon_count
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        {where_sql}
        """,
        count_params,
    ).fetchone()

    overdue_count = (count_row.get("overdue_count") if isinstance(count_row, dict) else count_row[0]) or 0
    due_soon_count = (count_row.get("due_soon_count") if isinstance(count_row, dict) else count_row[1]) or 0

    preview_where_sql = where_sql
    preview_params_prefix = list(params) + [today_iso, today_iso, end_iso]
    if preview_where_sql:
        preview_where_sql = preview_where_sql + f" AND ({overdue_expr} OR {due_soon_expr})"
    else:
        preview_where_sql = f"WHERE ({overdue_expr} OR {due_soon_expr})"

    preview_rows = get_db().execute(
        f"""
        SELECT
            audit_findings.id,
            audit_findings.audit_id,
            audits.audit_date,
            mobile_units.mobile_code,
            COALESCE(technicians.name, audits.technician_display_name) AS technician_name,
            audit_items.section_title,
            audit_items.item_label,
            audit_findings.effectiveness_due_date,
            audit_findings.effectiveness_status
        FROM audit_findings
        INNER JOIN audits ON audits.id = audit_findings.audit_id
        INNER JOIN audit_items ON audit_items.id = audit_findings.audit_item_id
        LEFT JOIN mobile_units ON mobile_units.id = audits.mobile_unit_id
        LEFT JOIN technicians ON technicians.id = audits.technician_id
        {preview_where_sql}
        ORDER BY audit_findings.effectiveness_due_date ASC, audit_findings.id ASC
        LIMIT ?
        """,
        tuple(preview_params_prefix + [int(limit or 0) or 8]),
    ).fetchall()

    preview = [dict(row) for row in preview_rows]
    _annotate_findings_effectiveness(preview)

    return {
        "alert_days": alert_days,
        "overdue_count": overdue_count,
        "due_soon_count": due_soon_count,
        "total": overdue_count + due_soon_count,
        "rows": preview,
    }


def _default_effectiveness_due_date_iso():
    days = int(current_app.config.get("FINDING_EFFECTIVENESS_CHECK_DAYS") or 30)
    return (_today_in_app_tz() + timedelta(days=days)).isoformat()


def _normalize_effectiveness_due_date(value):
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise ValueError("La fecha de verificación de eficacia no es válida (usa AAAA-MM-DD).") from exc


def _effectiveness_alert_window_days():
    try:
        return max(1, int(current_app.config.get("FINDING_EFFECTIVENESS_ALERT_DAYS") or 7))
    except (TypeError, ValueError):
        return 7


def _pending_validation_alert_window_days():
    try:
        return max(1, int(current_app.config.get("FINDING_PENDING_VALIDATION_ALERT_DAYS") or 3))
    except (TypeError, ValueError):
        return 3


def _treatment_update_alert_window_days():
    try:
        return max(1, int(current_app.config.get("FINDING_TREATMENT_UPDATE_ALERT_DAYS") or 3))
    except (TypeError, ValueError):
        return 3


def _treatment_update_escalation_days():
    try:
        configured = int(current_app.config.get("FINDING_TREATMENT_UPDATE_ESCALATION_DAYS") or 7)
    except (TypeError, ValueError):
        configured = 7
    return max(_treatment_update_alert_window_days(), configured)


def _treatment_update_cutoff_in_app_tz(days):
    return _today_in_app_tz() - timedelta(days=max(0, int(days or 0)))


def _parse_iso_date(value):
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def _annotate_effectiveness_due(row, today=None):
    if not isinstance(row, dict):
        return row

    today = today or _today_in_app_tz()
    alert_days = _effectiveness_alert_window_days()
    due_date = _parse_iso_date(row.get("effectiveness_due_date"))
    effectiveness_status = (row.get("effectiveness_status") or "").strip().lower()
    finding_status = (row.get("finding_status") or "").strip().lower()

    bucket = "none"
    days_to_due = None

    if effectiveness_status == "eficaz" or finding_status == "cerrado_definitivo":
        bucket = "ok"
    elif due_date:
        days_to_due = (due_date - today).days
        if days_to_due < 0:
            bucket = "overdue"
        elif days_to_due <= alert_days:
            bucket = "due_soon"
        else:
            bucket = "upcoming"

    row["effectiveness_due_bucket"] = bucket
    row["effectiveness_days_to_due"] = days_to_due
    return row


def _annotate_findings_effectiveness(rows):
    if not rows:
        return rows
    today = _today_in_app_tz()
    for row in rows:
        _annotate_effectiveness_due(row, today=today)
        _annotate_treatment_tracking(row, today=today)
        _annotate_finding_state(row)
    return rows


def _parse_db_datetime(value):
    raw = (value or "").strip() if isinstance(value, str) else value
    if not raw:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        text = str(raw).strip()
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                dt = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_app_timezone())


def treatment_reason_label(value):
    normalized = (value or "").strip().lower()
    if not normalized:
        return ""
    return TREATMENT_REASON_LABELS.get(normalized, normalized.replace("_", " ").capitalize())


def _normalize_treatment_reason(value):
    normalized = (value or "").strip().lower()
    if not normalized:
        return None
    if normalized not in TREATMENT_REASON_LABELS:
        raise ValueError("El motivo de tratamiento no es valido.")
    return normalized


def _normalize_treatment_commitment_date(value):
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise ValueError("La fecha compromiso no es valida (usa AAAA-MM-DD).") from exc


def _annotate_treatment_tracking(row, today=None):
    if not isinstance(row, dict):
        return row

    today = today or _today_in_app_tz()
    finding_status = (row.get("finding_status") or "").strip().lower()
    commitment_date = _parse_iso_date(row.get("treatment_commitment_date"))
    last_update_dt = _parse_db_datetime(row.get("updated_at") or row.get("responded_at") or row.get("created_at"))

    days_without_update = None
    if last_update_dt:
        days_without_update = max(0, (today - last_update_dt.date()).days)

    alert_days = _treatment_update_alert_window_days()
    escalation_days = _treatment_update_escalation_days()
    alert_level = "none"
    alert_label = ""
    if finding_status == "respondido" and days_without_update is not None:
        if days_without_update >= escalation_days:
            alert_level = "danger"
            alert_label = "Escalado"
        elif days_without_update >= alert_days:
            alert_level = "warning"
            alert_label = "Sin novedades"

    commitment_bucket = "none"
    commitment_days_to_due = None
    if commitment_date:
        commitment_days_to_due = (commitment_date - today).days
        if commitment_days_to_due < 0:
            commitment_bucket = "overdue"
        elif commitment_days_to_due == 0:
            commitment_bucket = "due_today"
        else:
            commitment_bucket = "upcoming"

    row["treatment_reason_label"] = treatment_reason_label(row.get("treatment_reason"))
    row["treatment_last_update_at"] = last_update_dt.isoformat() if last_update_dt else None
    row["treatment_days_without_update"] = days_without_update
    row["treatment_alert_level"] = alert_level
    row["treatment_alert_label"] = alert_label
    row["treatment_commitment_bucket"] = commitment_bucket
    row["treatment_commitment_days_to_due"] = commitment_days_to_due
    return row


def _annotate_finding_state(row):
    if not isinstance(row, dict):
        return row

    finding_status = (row.get("finding_status") or "").strip().lower()
    validation_status = (row.get("validation_status") or "").strip().lower()
    effectiveness_status = (row.get("effectiveness_status") or "").strip().lower()
    due_bucket = (row.get("effectiveness_due_bucket") or "").strip().lower()

    consolidated_key = "nuevo"
    consolidated_label = "Nuevo"
    consolidated_tone = "neutral"
    next_action = "Responder hallazgo"
    summary = "Pendiente de gestión inicial del supervisor."

    if effectiveness_status == "eficaz" or finding_status == "cerrado_definitivo":
        consolidated_key = "cerrado_definitivo"
        consolidated_label = "Cerrado definitivo"
        consolidated_tone = "ok"
        next_action = "Sin acción pendiente"
        summary = "Hallazgo validado y verificado como eficaz."
    elif finding_status == "reabierto" and effectiveness_status == "no_eficaz":
        consolidated_key = "reabierto_no_eficaz"
        consolidated_label = "Reabierto por no eficacia"
        consolidated_tone = "danger"
        next_action = "Corregir y volver a cerrar"
        summary = "La eficacia fue rechazada y el hallazgo volvió al supervisor."
    elif finding_status == "reabierto" or validation_status == "rechazado":
        consolidated_key = "reabierto"
        consolidated_label = "Reabierto"
        consolidated_tone = "danger"
        next_action = "Corregir y volver a cerrar"
        summary = "El cierre fue rechazado y requiere una nueva gestión."
    elif validation_status == "validado":
        consolidated_key = "validado_pendiente_eficacia"
        consolidated_label = "Validado pendiente eficacia"
        consolidated_tone = "warning"
        if due_bucket == "overdue":
            consolidated_tone = "danger"
            summary = "Hallazgo validado con verificación de eficacia vencida."
        elif due_bucket == "due_soon":
            summary = "Hallazgo validado con verificación de eficacia próxima a vencer."
        else:
            summary = "Hallazgo validado a la espera de verificación de eficacia."
        next_action = "Registrar verificación de eficacia"
    elif finding_status == "resuelto":
        consolidated_key = "cer_pve"
        consolidated_label = "CER-PVE"
        consolidated_tone = "warning"
        next_action = "Validar cierre"
        summary = "El supervisor cerró el hallazgo y queda revisión gerencial."
    elif finding_status == "respondido":
        consolidated_key = "en_tratamiento"
        consolidated_label = "En tratamiento"
        consolidated_tone = "neutral"
        next_action = "Completar cierre"
        if row.get("treatment_alert_level") == "danger":
            consolidated_tone = "danger"
            summary = "El hallazgo sigue en tratamiento y supero el umbral de escalamiento sin novedades."
        elif row.get("treatment_alert_level") == "warning":
            consolidated_tone = "warning"
            summary = "El hallazgo sigue en tratamiento y ya requiere una nueva novedad para mantener trazabilidad."
        else:
            summary = "Existe respuesta del supervisor, pero el cierre aún no está completo."
        if row.get("treatment_reason_label"):
            summary = f"{summary} Motivo actual: {row['treatment_reason_label']}."

    row["consolidated_status_key"] = consolidated_key
    row["consolidated_status_label"] = consolidated_label
    row["consolidated_status_tone"] = consolidated_tone
    row["consolidated_next_action"] = next_action
    row["consolidated_status_summary"] = summary
    return row


def build_finding_completion_checklist(row):
    finding_status = (row.get("finding_status") or "").strip().lower()
    response_ready = bool((row.get("response_notes") or "").strip())
    treatment_reason_ready = bool((row.get("treatment_reason") or "").strip())
    treatment_note_ready = bool((row.get("treatment_note") or "").strip())
    treatment_next_step_ready = bool((row.get("treatment_next_step") or "").strip())
    treatment_commitment_ready = bool((row.get("treatment_commitment_date") or "").strip())
    evidence_ready = bool(row.get("evidence_path"))
    criteria_ready = bool((row.get("closure_criteria") or "").strip())
    due_date_ready = bool((row.get("effectiveness_due_date") or "").strip())
    validation_status = (row.get("validation_status") or "").strip().lower()
    effectiveness_status = (row.get("effectiveness_status") or "").strip().lower()

    checklist = [
        {
            "label": "Respuesta del supervisor",
            "state": "complete" if response_ready else "pending",
            "detail": "Registrada." if response_ready else "Falta documentar la gestión realizada.",
        },
        {
            "label": "Evidencia fotográfica",
            "state": "complete" if evidence_ready else "pending",
            "detail": "Cargada." if evidence_ready else "Falta adjuntar evidencia para cierre.",
        },
        {
            "label": "Criterio de cierre",
            "state": "complete" if criteria_ready else "pending",
            "detail": "Registrado." if criteria_ready else "Falta explicar cómo se corrigió el hallazgo.",
        },
        {
            "label": "Fecha de eficacia",
            "state": "complete" if due_date_ready else "pending",
            "detail": (row.get("effectiveness_due_date") or "").strip() or "Falta programar la verificación de eficacia.",
        },
    ]

    if finding_status == "respondido":
        checklist[1:1] = [
            {
                "label": "Motivo actual",
                "state": "complete" if treatment_reason_ready else "pending",
                "detail": row.get("treatment_reason_label") or "Falta registrar por que sigue en tratamiento.",
            },
            {
                "label": "Ultima novedad",
                "state": "complete" if treatment_note_ready else "pending",
                "detail": "Registrada." if treatment_note_ready else "Falta dejar una novedad de seguimiento.",
            },
            {
                "label": "Proximo paso",
                "state": "complete" if treatment_next_step_ready else "pending",
                "detail": (row.get("treatment_next_step") or "").strip() or "Falta definir la siguiente accion comprometida.",
            },
            {
                "label": "Fecha compromiso",
                "state": "complete" if treatment_commitment_ready else "pending",
                "detail": (row.get("treatment_commitment_date") or "").strip() or "Falta informar cuando deberia haber un nuevo avance.",
            },
        ]

    if validation_status == "validado":
        checklist.append(
            {
                "label": "Validación gerencial",
                "state": "complete",
                "detail": "Cierre validado por gerencia.",
            }
        )
    elif validation_status == "rechazado":
        checklist.append(
            {
                "label": "Validación gerencial",
                "state": "issue",
                "detail": "El cierre fue rechazado y el hallazgo quedó reabierto.",
            }
        )
    else:
        checklist.append(
            {
                "label": "Validación gerencial",
                "state": "pending",
                "detail": "Aún no pasa por revisión gerencial.",
            }
        )

    if effectiveness_status == "eficaz":
        checklist.append(
            {
                "label": "Verificación de eficacia",
                "state": "complete",
                "detail": "La acción correctiva fue eficaz.",
            }
        )
    elif effectiveness_status == "no_eficaz":
        checklist.append(
            {
                "label": "Verificación de eficacia",
                "state": "issue",
                "detail": "La acción correctiva no fue eficaz y el hallazgo se reabrió.",
            }
        )
    elif validation_status == "validado":
        checklist.append(
            {
                "label": "Verificación de eficacia",
                "state": "pending",
                "detail": "Está pendiente el control post-cierre.",
            }
        )
    else:
        checklist.append(
            {
                "label": "Verificación de eficacia",
                "state": "pending",
                "detail": "Se habilita una vez validado el cierre.",
            }
        )

    completed_count = sum(1 for item in checklist if item["state"] == "complete")
    pending_count = len(checklist) - completed_count
    return {
        "items": checklist,
        "completed_count": completed_count,
        "pending_count": pending_count,
        "total_count": len(checklist),
    }


def build_finding_timeline(row):
    validation_status = (row.get("validation_status") or "").strip().lower()
    effectiveness_status = (row.get("effectiveness_status") or "").strip().lower()
    finding_status = (row.get("finding_status") or "").strip().lower()

    timeline = [
        {
            "label": "Creado",
            "date": row.get("created_at"),
            "state": "complete",
            "detail": "Hallazgo generado desde la auditoría.",
        },
        {
            "label": "Respondido",
            "date": row.get("responded_at"),
            "state": "complete" if row.get("responded_at") else ("current" if finding_status in {"respondido", "resuelto", "reabierto", "cerrado_definitivo"} else "pending"),
            "detail": "Gestión documentada por el supervisor.",
        },
        {
            "label": "CER-PVE",
            "date": row.get("resolved_at"),
            "state": "complete" if row.get("resolved_at") and finding_status in {"resuelto", "cerrado_definitivo"} else ("issue" if finding_status == "reabierto" else ("current" if finding_status == "respondido" else "pending")),
            "detail": "Cierre operativo con evidencia y criterio.",
        },
        {
            "label": "Validación",
            "date": row.get("validated_at"),
            "state": "complete" if validation_status == "validado" else ("issue" if validation_status == "rechazado" else ("current" if finding_status == "resuelto" else "pending")),
            "detail": "Revisión final del cierre por gerencia.",
        },
        {
            "label": "Eficacia",
            "date": row.get("effectiveness_verified_at"),
            "state": "complete" if effectiveness_status == "eficaz" else ("issue" if effectiveness_status == "no_eficaz" else ("current" if validation_status == "validado" else "pending")),
            "detail": "Verificación posterior para confirmar efectividad.",
        },
    ]
    return timeline


def update_finding_response(
    finding_id,
    finding_status,
    response_notes,
    treatment_reason,
    treatment_note,
    treatment_next_step,
    treatment_commitment_date,
    evidence_path,
    closure_criteria,
    effectiveness_due_date,
    responded_by_user_id,
):
    safe_status = (finding_status or "").strip().lower()
    if safe_status not in {"respondido", "resuelto"}:
        raise ValueError("El estado de respuesta no es válido.")

    notes_value = (response_notes or "").strip() or None
    if not notes_value:
        raise ValueError("Debes ingresar una respuesta para el hallazgo.")

    existing = get_db().execute(
        """
        SELECT
            finding_status,
            validation_status,
            validation_notes,
            response_notes,
            treatment_reason,
            treatment_note,
            treatment_next_step,
            treatment_commitment_date,
            evidence_path,
            closure_criteria,
            effectiveness_due_date,
            effectiveness_status,
            effectiveness_notes
        FROM audit_findings
        WHERE id = ?
        """,
        (finding_id,),
    ).fetchone()
    if not existing:
        return False

    if isinstance(existing, dict):
        previous_finding_status = (existing.get("finding_status") or "").strip().lower()
        previous_validation_status = (existing.get("validation_status") or "").strip().lower()
        previous_validation_notes = existing.get("validation_notes")
        previous_response_notes = existing.get("response_notes")
        previous_treatment_reason = existing.get("treatment_reason")
        previous_treatment_note = existing.get("treatment_note")
        previous_treatment_next_step = existing.get("treatment_next_step")
        previous_treatment_commitment_date = existing.get("treatment_commitment_date")
        previous_evidence = existing.get("evidence_path")
        previous_criteria = existing.get("closure_criteria")
        previous_due_date = existing.get("effectiveness_due_date")
        previous_effectiveness_status = existing.get("effectiveness_status")
    else:
        previous_finding_status = (existing[0] or "").strip().lower()
        previous_validation_status = (existing[1] or "").strip().lower()
        previous_validation_notes = existing[2]
        previous_response_notes = existing[3]
        previous_treatment_reason = existing[4]
        previous_treatment_note = existing[5]
        previous_treatment_next_step = existing[6]
        previous_treatment_commitment_date = existing[7]
        previous_evidence = existing[8]
        previous_criteria = existing[9]
        previous_due_date = existing[10]
        previous_effectiveness_status = existing[11]

    if previous_validation_status == "validado" or previous_finding_status == "validado":
        raise ValueError("No puedes editar un hallazgo ya validado.")

    reset_cycle = previous_finding_status == "reabierto" or previous_validation_status == "rechazado" or previous_effectiveness_status == "no_eficaz"
    evidence_value = evidence_path if evidence_path is not None else previous_evidence
    criteria_value = (closure_criteria or "").strip() or previous_criteria or None
    due_date_value = _normalize_effectiveness_due_date(effectiveness_due_date)
    treatment_reason_raw = (treatment_reason or "").strip()
    treatment_note_raw = (treatment_note or "").strip()
    treatment_next_step_raw = (treatment_next_step or "").strip()
    treatment_commitment_raw = (treatment_commitment_date or "").strip()
    treatment_reason_value = _normalize_treatment_reason(treatment_reason_raw) if treatment_reason_raw else previous_treatment_reason
    treatment_note_value = treatment_note_raw or previous_treatment_note or None
    treatment_next_step_value = treatment_next_step_raw or previous_treatment_next_step or None
    treatment_commitment_value = (
        _normalize_treatment_commitment_date(treatment_commitment_raw)
        if treatment_commitment_raw
        else previous_treatment_commitment_date
    )
    if not due_date_value and not reset_cycle:
        due_date_value = previous_due_date or None
    effectiveness_status_value = None if reset_cycle else ((previous_effectiveness_status or "").strip() or None)
    validation_status_value = None if reset_cycle else (previous_validation_status or None)
    validation_notes_value = None if reset_cycle else previous_validation_notes

    if safe_status == "respondido" and previous_finding_status != "respondido" and not treatment_note_raw:
        treatment_note_value = None
    elif safe_status != "respondido" and previous_finding_status != "respondido":
        if not treatment_reason_raw:
            treatment_reason_value = None
        if not treatment_note_raw:
            treatment_note_value = None
        if not treatment_next_step_raw:
            treatment_next_step_value = None
        if not treatment_commitment_raw:
            treatment_commitment_value = None

    if safe_status == "respondido":
        if not treatment_reason_value:
            raise ValueError("Debes indicar el motivo actual del tratamiento.")
        if not treatment_next_step_value:
            raise ValueError("Debes indicar el proximo paso comprometido.")
        if not treatment_commitment_value:
            raise ValueError("Debes indicar la fecha compromiso del tratamiento.")

    if safe_status == "resuelto":
        if not evidence_value:
            raise ValueError("Debes adjuntar evidencia fotográfica para marcar el hallazgo como resuelto.")
        if not criteria_value:
            raise ValueError("Debes ingresar el criterio de cierre para marcar el hallazgo como resuelto.")
        if not due_date_value:
            due_date_value = _default_effectiveness_due_date_iso()
        if not effectiveness_status_value:
            effectiveness_status_value = "pendiente"

    changes = []
    if previous_finding_status != safe_status:
        changes.append(f"estado: {previous_finding_status or '-'} -> {safe_status}")
    if (previous_response_notes or "") != (notes_value or ""):
        changes.append("respuesta actualizada")
    if (previous_treatment_reason or "") != (treatment_reason_value or ""):
        changes.append("motivo de tratamiento actualizado")
    if (previous_treatment_note or "") != (treatment_note_value or ""):
        changes.append("novedad actualizada")
    if (previous_treatment_next_step or "") != (treatment_next_step_value or ""):
        changes.append("proximo paso actualizado")
    if (previous_treatment_commitment_date or "") != (treatment_commitment_value or ""):
        changes.append("fecha compromiso actualizada")
    if (previous_criteria or "") != (criteria_value or ""):
        changes.append("criterio de cierre actualizado")
    if (previous_due_date or "") != (due_date_value or ""):
        changes.append("fecha de eficacia actualizada")
    if (previous_evidence or "") != (evidence_value or ""):
        changes.append("evidencia actualizada")

    get_db().execute(
        """
        UPDATE audit_findings
        SET
            finding_status = ?,
            response_notes = ?,
            treatment_reason = ?,
            treatment_note = ?,
            treatment_next_step = ?,
            treatment_commitment_date = ?,
            evidence_path = ?,
            closure_criteria = ?,
            effectiveness_due_date = ?,
            effectiveness_status = ?,
            effectiveness_notes = CASE WHEN ? THEN NULL ELSE effectiveness_notes END,
            validation_status = ?,
            validation_notes = ?,
            validated_by_user_id = CASE WHEN ? THEN NULL ELSE validated_by_user_id END,
            validated_at = CASE WHEN ? THEN NULL ELSE validated_at END,
            effectiveness_verified_by_user_id = CASE WHEN ? THEN NULL ELSE effectiveness_verified_by_user_id END,
            effectiveness_verified_at = CASE WHEN ? THEN NULL ELSE effectiveness_verified_at END,
            responded_by_user_id = ?,
            responded_at = CURRENT_TIMESTAMP,
            resolved_at = CASE WHEN ? = 'resuelto' THEN CURRENT_TIMESTAMP ELSE NULL END,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (
            safe_status,
            notes_value,
            treatment_reason_value,
            treatment_note_value,
            treatment_next_step_value,
            treatment_commitment_value,
            evidence_value,
            criteria_value,
            due_date_value,
            effectiveness_status_value,
            reset_cycle,
            validation_status_value,
            validation_notes_value,
            reset_cycle,
            reset_cycle,
            reset_cycle,
            reset_cycle,
            responded_by_user_id,
            safe_status,
            finding_id,
        ),
    )
    if changes:
        create_finding_event(
            finding_id,
            actor_user_id=responded_by_user_id,
            event_type="respuesta",
            detail="; ".join(changes),
        )
    get_db().commit()
    return True


def add_finding_treatment_update(
    finding_id,
    treatment_reason,
    treatment_note,
    treatment_next_step,
    treatment_commitment_date,
    actor_user_id,
):
    reason_value = _normalize_treatment_reason(treatment_reason)
    note_value = (treatment_note or "").strip() or None
    next_step_value = (treatment_next_step or "").strip() or None
    commitment_value = _normalize_treatment_commitment_date(treatment_commitment_date)

    if not reason_value:
        raise ValueError("Debes indicar el motivo actual del tratamiento.")
    if not note_value:
        raise ValueError("Debes ingresar la novedad actual del tratamiento.")
    if not next_step_value:
        raise ValueError("Debes indicar el proximo paso comprometido.")
    if not commitment_value:
        raise ValueError("Debes indicar la fecha compromiso del tratamiento.")

    existing = get_db().execute(
        """
        SELECT finding_status, validation_status
        FROM audit_findings
        WHERE id = ?
        """,
        (finding_id,),
    ).fetchone()
    if not existing:
        return False

    if isinstance(existing, dict):
        current_status = (existing.get("finding_status") or "").strip().lower()
        current_validation_status = (existing.get("validation_status") or "").strip().lower()
    else:
        current_status = (existing[0] or "").strip().lower()
        current_validation_status = (existing[1] or "").strip().lower()

    if current_validation_status == "validado":
        raise ValueError("No puedes cargar novedades en un hallazgo ya validado.")
    if current_status != "respondido":
        raise ValueError("Solo puedes cargar novedades cuando el hallazgo esta en tratamiento.")

    get_db().execute(
        """
        UPDATE audit_findings
        SET
            treatment_reason = ?,
            treatment_note = ?,
            treatment_next_step = ?,
            treatment_commitment_date = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (reason_value, note_value, next_step_value, commitment_value, finding_id),
    )
    create_finding_event(
        finding_id,
        actor_user_id=actor_user_id,
        event_type="novedad_tratamiento",
        detail=(
            f"Motivo: {treatment_reason_label(reason_value)}; "
            f"Novedad: {note_value}; "
            f"Proximo paso: {next_step_value}; "
            f"Fecha compromiso: {commitment_value}"
        ),
    )
    get_db().commit()
    return True


def validate_finding(finding_id, validated_by_user_id, approved, validation_notes=None):
    existing = get_db().execute(
        """
        SELECT
            finding_status,
            validation_status,
            evidence_path,
            closure_criteria,
            effectiveness_due_date,
            effectiveness_status
        FROM audit_findings
        WHERE id = ?
        """,
        (finding_id,),
    ).fetchone()
    if not existing:
        return False

    if isinstance(existing, dict):
        current_status = (existing.get("finding_status") or "").strip().lower()
        current_validation_status = (existing.get("validation_status") or "").strip().lower()
        evidence_path = existing.get("evidence_path")
        closure_criteria = (existing.get("closure_criteria") or "").strip()
        effectiveness_due_date = (existing.get("effectiveness_due_date") or "").strip()
        effectiveness_status = (existing.get("effectiveness_status") or "").strip()
    else:
        current_status = (existing[0] or "").strip().lower()
        current_validation_status = (existing[1] or "").strip().lower()
        evidence_path = existing[2]
        closure_criteria = (existing[3] or "").strip()
        effectiveness_due_date = (existing[4] or "").strip()
        effectiveness_status = (existing[5] or "").strip()

    due_date_value = effectiveness_due_date or None
    effectiveness_status_value = effectiveness_status or None

    if approved:
        if current_status not in {"resuelto", "validado"}:
            raise ValueError("El hallazgo debe estar en estado resuelto antes de validar el cierre.")
        if not evidence_path:
            raise ValueError("Falta la evidencia fotográfica. Completa la respuesta del supervisor antes de validar.")
        if not closure_criteria:
            raise ValueError("Falta el criterio de cierre. Completa la respuesta del supervisor antes de validar.")
        if not due_date_value:
            due_date_value = _default_effectiveness_due_date_iso()
        if not effectiveness_status_value:
            effectiveness_status_value = "pendiente"

    status = "validado" if approved else "rechazado"
    notes_value = (validation_notes or "").strip() or None

    if approved:
        get_db().execute(
            """
            UPDATE audit_findings
            SET
                validation_status = ?,
                validation_notes = ?,
                validated_by_user_id = ?,
                validated_at = CURRENT_TIMESTAMP,
                effectiveness_due_date = COALESCE(effectiveness_due_date, ?),
                effectiveness_status = COALESCE(NULLIF(effectiveness_status, ''), ?),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                status,
                notes_value,
                validated_by_user_id,
                due_date_value,
                effectiveness_status_value,
                finding_id,
            ),
        )
    else:
        get_db().execute(
            """
            UPDATE audit_findings
            SET
                validation_status = ?,
                validation_notes = ?,
                validated_by_user_id = NULL,
                validated_at = NULL,
                finding_status = ?,
                effectiveness_due_date = NULL,
                effectiveness_status = NULL,
                effectiveness_notes = NULL,
                effectiveness_verified_by_user_id = NULL,
                effectiveness_verified_at = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                status,
                notes_value,
                "reabierto",
                finding_id,
            ),
        )
    create_finding_event(
        finding_id,
        actor_user_id=validated_by_user_id,
        event_type="validacion",
        detail=("validado" if approved else "reabierto") + (f"; notas: {notes_value}" if notes_value else ""),
    )
    get_db().commit()
    return True


def update_finding_effectiveness(
    finding_id,
    effectiveness_status,
    effectiveness_notes,
    verified_by_user_id,
    allow_override=False,
):
    safe_status = (effectiveness_status or "").strip().lower()
    if safe_status not in {"pendiente", "eficaz", "no_eficaz"}:
        raise ValueError("El resultado de eficacia no es válido.")

    notes_value = (effectiveness_notes or "").strip() or None

    existing = get_db().execute(
        "SELECT finding_status, validation_status, effectiveness_status FROM audit_findings WHERE id = ?",
        (finding_id,),
    ).fetchone()
    if not existing:
        return False

    if isinstance(existing, dict):
        current_finding_status = (existing.get("finding_status") or "").strip().lower()
        current_validation_status = (existing.get("validation_status") or "").strip().lower()
        previous_status = (existing.get("effectiveness_status") or "").strip().lower()
    else:
        current_finding_status = (existing[0] or "").strip().lower()
        current_validation_status = (existing[1] or "").strip().lower()
        previous_status = (existing[2] or "").strip().lower()

    is_validated = current_validation_status == "validado" or current_finding_status == "validado"
    if safe_status in {"eficaz", "no_eficaz"} and not is_validated:
        raise ValueError("Solo puedes registrar eficacia una vez que el hallazgo esté validado.")

    if previous_status in {"eficaz", "no_eficaz"} and safe_status != previous_status and not allow_override:
        raise ValueError("La eficacia ya fue registrada y no se puede modificar.")

    if safe_status == "pendiente":
        get_db().execute(
            """
            UPDATE audit_findings
            SET
                effectiveness_status = ?,
                effectiveness_notes = ?,
                finding_status = CASE WHEN finding_status = 'cerrado_definitivo' THEN 'resuelto' ELSE finding_status END,
                effectiveness_verified_by_user_id = NULL,
                effectiveness_verified_at = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            ("pendiente", notes_value, finding_id),
        )
    else:
        if safe_status == "eficaz":
            get_db().execute(
                """
                UPDATE audit_findings
                SET
                    effectiveness_status = ?,
                    effectiveness_notes = ?,
                    finding_status = 'cerrado_definitivo',
                    effectiveness_verified_by_user_id = ?,
                    effectiveness_verified_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (safe_status, notes_value, verified_by_user_id, finding_id),
            )
        else:
            get_db().execute(
                """
                UPDATE audit_findings
                SET
                    effectiveness_status = ?,
                    effectiveness_notes = ?,
                    finding_status = 'reabierto',
                    validation_status = 'rechazado',
                    validated_by_user_id = NULL,
                    validated_at = NULL,
                    effectiveness_due_date = NULL,
                    effectiveness_verified_by_user_id = ?,
                    effectiveness_verified_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (safe_status, notes_value, verified_by_user_id, finding_id),
            )

    if previous_status != safe_status:
        create_finding_event(
            finding_id,
            actor_user_id=verified_by_user_id,
            event_type="eficacia",
            detail=f"{previous_status or '-'} -> {safe_status}",
        )
    get_db().commit()
    return True


def _finding_priority_for_item(item):
    status = str(item.get("status") or "").strip().lower()
    if item.get("is_critical") or status == "nc_mayor":
        return "alta"
    if status == "nc_menor":
        return "media"
    return "media"


def create_audit_findings(audit_id, audit_data, inserted_items, connection=None):
    connection = connection or get_db()
    supervisor_name = normalize_supervisor_scope_name(audit_data.get("technician_supervisor_snapshot"))
    owner_user_id = find_owner_user_id_by_supervisor_name(supervisor_name)
    owner_username = None
    if owner_user_id:
        owner_row = connection.execute("SELECT username FROM users WHERE id = ?", (owner_user_id,)).fetchone()
        if owner_row:
            owner_username = owner_row["username"] if isinstance(owner_row, dict) else owner_row[0]

    finding_rows = []
    for item in inserted_items:
        status = str(item.get("status") or "").strip().lower()
        if status not in {"no_cumple", "nc_menor", "nc_mayor"}:
            continue
        finding_rows.append(
            (
                audit_id,
                item["id"],
                audit_data.get("technician_id"),
                supervisor_name or None,
                owner_user_id,
                item["status"],
                _finding_priority_for_item(item),
            )
        )

    if not finding_rows:
        return 0

    inserted_count = 0
    for finding_row in finding_rows:
        if is_postgres():
            inserted = connection.execute(
                """
                INSERT INTO audit_findings (
                    audit_id,
                    audit_item_id,
                    technician_id,
                    supervisor_name,
                    owner_user_id,
                    item_status,
                    priority
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                finding_row,
            ).fetchone()
            finding_id = inserted["id"] if isinstance(inserted, dict) else inserted[0]
        else:
            cursor = connection.execute(
                """
                INSERT INTO audit_findings (
                    audit_id,
                    audit_item_id,
                    technician_id,
                    supervisor_name,
                    owner_user_id,
                    item_status,
                    priority
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                finding_row,
            )
            finding_id = cursor.lastrowid

        create_finding_event(
            finding_id,
            actor_user_id=None,
            event_type="creacion",
            detail="Hallazgo creado automáticamente desde la auditoría.",
            connection=connection,
        )
        if owner_username:
            create_finding_event(
                finding_id,
                actor_user_id=None,
                event_type="asignacion",
                detail=f"Asignado a {owner_username}.",
                connection=connection,
            )
        inserted_count += 1

    return inserted_count


def create_audit_supply_requests(audit_id, supply_requests):
    if not supply_requests:
        return 0
    connection = get_db()
    connection.executemany(
        """
        INSERT INTO audit_supply_requests (
            audit_id,
            section_key,
            section_title,
            item_key,
            item_label,
            request_type,
            material_code,
            quantity,
            notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                audit_id,
                req["section_key"],
                req["section_title"],
                req["item_key"],
                req["item_label"],
                req["request_type"],
                req["material_code"],
                req.get("quantity"),
                req.get("notes"),
            )
            for req in supply_requests
        ],
    )
    connection.commit()
    return len(supply_requests)


def create_audit(audit_data, items, supply_requests=None):
    try:
        connection = get_db()
        sa_number = (audit_data.get("sa_number") or "").strip() or None
        technician_id = audit_data.get("technician_id")
        audit_date = (audit_data.get("audit_date") or "").strip()
        if sa_number and technician_id is not None and audit_date:
            existing = connection.execute(
                """
                SELECT id FROM audits
                WHERE COALESCE(sa_number, '') = ?
                  AND technician_id = ?
                  AND audit_date = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (sa_number, int(technician_id), audit_date),
            ).fetchone()
            if existing:
                dup_id = existing["id"] if isinstance(existing, dict) else existing[0]
                raise ValueError(
                    f"Ya existe una auditoría registrada con el mismo SA {sa_number}, técnico y fecha (ID {dup_id}). Si se trata de una corrección, editar la existente o mover el duplicado a 'pruebas'."
                )
        insert_sql = """
            INSERT INTO audits (
                audit_date,
                auditor_name,
                auditor_user_id,
                sa_number,
                auditor_signature_path,
                technician_signature_path,
                technician_display_name,
                technician_employee_code,
                technician_company_snapshot,
                technician_supervisor_snapshot,
                technician_center_snapshot,
                location,
                address,
                installation_type,
                total_score,
                result_status,
                record_scope,
                audit_scope,
                general_notes,
                serialized_stock_status,
                serialized_stock_notes,
                material_stock_status,
                material_stock_notes,
                mobile_unit_id,
                technician_id,
                vehicle_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        insert_params = (
            audit_data["audit_date"],
            audit_data["auditor_name"],
            audit_data.get("auditor_user_id"),
            audit_data.get("sa_number"),
            audit_data.get("auditor_signature_path"),
            audit_data.get("technician_signature_path"),
            audit_data.get("technician_display_name"),
            audit_data.get("technician_employee_code"),
            audit_data.get("technician_company_snapshot"),
            audit_data.get("technician_supervisor_snapshot"),
            audit_data.get("technician_center_snapshot"),
            audit_data["location"],
            audit_data.get("address"),
            audit_data["installation_type"],
            audit_data["total_score"],
            audit_data["result_status"],
            normalize_audit_record_scope(audit_data.get("record_scope")),
            normalize_audit_scope(audit_data.get("audit_scope")),
            audit_data["general_notes"],
            audit_data.get("serialized_stock_status"),
            audit_data.get("serialized_stock_notes"),
            audit_data.get("material_stock_status"),
            audit_data.get("material_stock_notes"),
            audit_data["mobile_unit_id"],
            audit_data.get("technician_id"),
            audit_data["vehicle_id"],
        )

        if is_postgres():
            cursor = connection.execute(insert_sql + " RETURNING id", insert_params)
            new_id_row = cursor.fetchone()
            if not new_id_row:
                audit_id = None
            else:
                audit_id = new_id_row["id"] if isinstance(new_id_row, dict) else new_id_row[0]
        else:
            cursor = connection.execute(insert_sql, insert_params)
            audit_id = cursor.lastrowid

        inserted_items = []
        for item in items:
            item_params = (
                audit_id,
                item["section_key"],
                item["section_title"],
                item["item_key"],
                item["item_label"],
                item["status"],
                1 if item["is_critical"] else 0,
                item.get("non_compliance_reason"),
                item["notes"],
                item.get("photo_path"),
            )
            if is_postgres():
                item_cursor = connection.execute(
                    """
                    INSERT INTO audit_items (
                        audit_id,
                        section_key,
                        section_title,
                        item_key,
                        item_label,
                        status,
                        is_critical,
                        non_compliance_reason,
                        notes,
                        photo_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    RETURNING id
                    """,
                    item_params,
                )
                item_row = item_cursor.fetchone()
                item_id = (item_row["id"] if isinstance(item_row, dict) else item_row[0]) if item_row else None
            else:
                item_cursor = connection.execute(
                    """
                    INSERT INTO audit_items (
                        audit_id,
                        section_key,
                        section_title,
                        item_key,
                        item_label,
                        status,
                        is_critical,
                        non_compliance_reason,
                        notes,
                        photo_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    item_params,
                )
                item_id = item_cursor.lastrowid
            inserted_items.append({**item, "id": item_id})
        create_audit_findings(audit_id, audit_data, inserted_items, connection=connection)

        if supply_requests:
            connection.executemany(
                """
                INSERT INTO audit_supply_requests (
                    audit_id,
                    section_key,
                    section_title,
                    item_key,
                    item_label,
                    request_type,
                    material_code,
                    quantity,
                    notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        audit_id,
                        req["section_key"],
                        req["section_title"],
                        req["item_key"],
                        req["item_label"],
                        req["request_type"],
                        req["material_code"],
                        req.get("quantity"),
                        req.get("notes"),
                    )
                    for req in supply_requests
                ],
            )
        connection.commit()
        return audit_id
    except Exception:
        try:
            from flask import current_app
            current_app.logger.exception(
                "create_audit FAILED audit_keys=%s items_len=%s supply_len=%s",
                sorted(list(audit_data.keys())) if audit_data else None,
                len(items) if items is not None else None,
                len(supply_requests) if supply_requests is not None else None,
            )
        except Exception:
            pass
        raise


def update_audit_record_scope(audit_id, record_scope):
    safe_scope = normalize_audit_record_scope(record_scope)
    connection = get_db()
    cursor = connection.execute(
        """
        UPDATE audits
        SET record_scope = ?
        WHERE id = ?
        """,
        (safe_scope, audit_id),
    )
    connection.commit()
    return (cursor.rowcount or 0) > 0


def update_qc_record_scope(qc_session_id, record_scope):
    safe_scope = normalize_audit_record_scope(record_scope)
    connection = get_db()
    cursor = connection.execute(
        """
        UPDATE qc_sessions
        SET record_scope = ?
        WHERE id = ?
        """,
        (safe_scope, qc_session_id),
    )
    connection.commit()
    return (cursor.rowcount or 0) > 0


def update_service_record_scope(service_session_id, record_scope):
    safe_scope = normalize_audit_record_scope(record_scope)
    connection = get_db()
    cursor = connection.execute(
        """
        UPDATE service_sessions
        SET record_scope = ?
        WHERE id = ?
        """,
        (safe_scope, service_session_id),
    )
    connection.commit()
    return (cursor.rowcount or 0) > 0


def _get_qc_critical_item_keys_from_checklist():
    critical_keys = set()
    for section in CHECKLIST_SECTIONS or []:
        if (section or {}).get("key") not in QC_SECTION_KEYS:
            continue
        for item in section.get("items") or []:
            if item and item.get("critical"):
                k = (item.get("key") or "").strip()
                if k:
                    critical_keys.add(k)
    return critical_keys


def backfill_qc_items_is_critical():
    critical_keys = _get_qc_critical_item_keys_from_checklist()
    sorted_all_keys = sorted(QC_SECTION_KEYS)
    connection = get_db()
    placeholders_keys = ",".join("?" for _ in critical_keys) if critical_keys else "''"
    placeholders_sections = ",".join("?" for _ in sorted_all_keys)
    sorted_critical = sorted(critical_keys)

    if is_postgres():
        count_sql = f"SELECT COUNT(*) AS total FROM qc_items WHERE section_key IN ({placeholders_sections})"
    else:
        count_sql = f"SELECT COUNT(*) AS total FROM qc_items WHERE section_key IN ({placeholders_sections})"
    counts = connection.execute(count_sql, sorted_all_keys).fetchone()
    total_qc_items = (counts["total"] if isinstance(counts, dict) else counts[0]) if counts else 0

    updated_rows = 0
    rows_set_critical = 0
    rows_cleared = 0

    if critical_keys:
        set_sql_critical = f"""
            UPDATE qc_items
            SET is_critical = 1
            WHERE section_key IN ({placeholders_sections})
              AND item_key IN ({placeholders_keys})
              AND COALESCE(is_critical, 0) != 1
        """
        cursor_set = connection.execute(set_sql_critical, sorted_all_keys + sorted_critical)
        rows_set_critical = cursor_set.rowcount or 0
        updated_rows += int(rows_set_critical)

    clear_sql = f"""
        UPDATE qc_items
        SET is_critical = 0
        WHERE section_key IN ({placeholders_sections})
    """
    if critical_keys:
        clear_sql += f" AND item_key NOT IN ({placeholders_keys})"
    clear_sql += " AND COALESCE(is_critical, 0) != 0"
    if critical_keys:
        cursor_clear = connection.execute(clear_sql, sorted_all_keys + sorted_critical)
    else:
        cursor_clear = connection.execute(clear_sql, sorted_all_keys)
    rows_cleared = cursor_clear.rowcount or 0
    updated_rows += int(rows_cleared)

    connection.commit()

    return {
        "updated_rows": int(updated_rows),
        "rows_set_critical": int(rows_set_critical),
        "rows_cleared_non_critical": int(rows_cleared),
        "total_qc_items_section": int(total_qc_items),
        "critical_keys_now": sorted_critical,
    }


def backfill_technicians_from_si():
    """Completa la maestra `technicians` con los tecnicos que existen como movil
    en el Sistema Integral (`mobile_units`) pero que faltan en la maestra.

    Ademas:
      * normaliza los `employee_code` con sufijo decimal ('206.0' -> '206'),
      * vincula `mobile_units.technician_id` con el tecnico correspondiente.

    Corrige de raiz los selectores que usan la maestra (QC, Auditoria Service,
    reportes) ya que la pantalla de Auditoria lee `mobile_units` y mostraba
    tecnicos que la maestra no tenia.

    Idempotente. Devuelve contadores + detalle para mostrar en pantalla.
    """
    connection = get_db()

    def _key(value):
        raw = (value or "").strip()
        return normalize_mobile_code(raw) or raw

    def _text(value):
        return " ".join((value or "").split())

    # --- 0) Catalogos del SI (para completar nombre / centro / supervisor) ---
    si_by_tec = {}
    si_by_dni = {}
    centers = {}
    try:
        for row in connection.execute(
            """
            SELECT n_tec, dni, sup, "Centro" AS center_id, nombre, apellido
            FROM si_tecnicos
            """
        ).fetchall():
            data = dict(row)
            if data.get("n_tec") is None:
                continue
            si_by_tec[str(data["n_tec"])] = data
            if data.get("dni") is not None:
                si_by_dni[data["dni"]] = data
        for row in connection.execute(
            'SELECT "Id_Centro", "Descripcion" FROM si_centros'
        ).fetchall():
            data = dict(row)
            centers[data.get("Id_Centro")] = _text(data.get("Descripcion"))
    except Exception:
        _db_rollback_safe()
        si_by_tec, si_by_dni, centers = {}, {}, {}

    created = []
    normalized = []
    duplicates = []
    relinked = 0

    def _master_index():
        index = {}
        for row in connection.execute(
            "SELECT id, name, employee_code FROM technicians ORDER BY id ASC"
        ).fetchall():
            data = dict(row)
            key = _key(data["employee_code"])
            if key and key not in index:
                index[key] = data
        return index

    try:
        # --- 1) Normalizar employee_code ('206.0' -> '206') -----------------
        groups = {}
        for row in connection.execute(
            "SELECT id, name, employee_code FROM technicians ORDER BY id ASC"
        ).fetchall():
            data = dict(row)
            groups.setdefault(_key(data["employee_code"]), []).append(data)

        for key, group in groups.items():
            if not key:
                continue
            # el "keeper" es el que ya tiene el legajo limpio; si no, el mas antiguo
            group.sort(key=lambda r: (0 if (r["employee_code"] or "").strip() == key else 1, r["id"]))
            keeper = group[0]
            for dup in group[1:]:
                duplicates.append(
                    f"{dup['name']} ({dup['employee_code']}) duplica el legajo {key}"
                )
            if (keeper["employee_code"] or "").strip() != key:
                connection.execute(
                    "UPDATE technicians SET employee_code = ? WHERE id = ?",
                    (key, keeper["id"]),
                )
                normalized.append(f"{keeper['name']}: {keeper['employee_code']} -> {key}")

        # --- 2) Crear los tecnicos que faltan -------------------------------
        mobile_rows = [
            dict(row)
            for row in connection.execute(
                """
                SELECT id, mobile_code, technician_id, user_name, warehouse_type, warehouse_description
                FROM mobile_units
                WHERE COALESCE(is_enabled, 1) = 1
                ORDER BY id ASC
                """
            ).fetchall()
        ]

        master = _master_index()
        for row in mobile_rows:
            key = _key(row.get("mobile_code"))
            if not key or key in master:
                continue
            user_name = _text(row.get("user_name"))
            if not user_name:
                continue
            warehouse_type = _text(row.get("warehouse_type")).lower()
            if warehouse_type and warehouse_type not in {"técnico", "tecnico", "movil", "móvil"}:
                continue

            si_row = si_by_tec.get(key) or {}
            name = _text(f"{si_row.get('apellido') or ''} {si_row.get('nombre') or ''}") or user_name

            center = _text(centers.get(si_row.get("center_id")))
            if not center:
                location = connection.execute(
                    """
                    SELECT center_name
                    FROM storage_locations
                    WHERE mobile_unit_id = ? AND COALESCE(is_enabled, 1) = 1
                    ORDER BY CASE WHEN LOWER(COALESCE(warehouse_type, '')) = 'movil' THEN 0 ELSE 1 END,
                             id DESC
                    LIMIT 1
                    """,
                    (row["id"],),
                ).fetchone()
                if location:
                    center = _text(dict(location).get("center_name"))
            if not center:
                center = _text(row.get("warehouse_description")) or "Sin especificar"

            supervisor_name = None
            if si_row.get("sup") is not None:
                supervisor = si_by_dni.get(si_row["sup"])
                if supervisor:
                    supervisor_name = (
                        _text(f"{supervisor.get('apellido') or ''} {supervisor.get('nombre') or ''}") or None
                    )

            connection.execute(
                """
                INSERT INTO technicians (name, employee_code, region, center_name, supervisor_name, is_active)
                VALUES (?, ?, ?, ?, ?, 1)
                """,
                (name, key, center, center, supervisor_name),
            )
            created.append(f"{name} ({key})")

        # --- 3) Vincular los moviles con su tecnico -------------------------
        if created:
            master = _master_index()
        for row in mobile_rows:
            tech = master.get(_key(row.get("mobile_code")))
            if not tech or tech.get("id") is None:
                continue
            if row.get("technician_id") == tech["id"]:
                continue
            connection.execute(
                "UPDATE mobile_units SET technician_id = ? WHERE id = ?",
                (tech["id"], row["id"]),
            )
            relinked += 1

        connection.commit()
    except Exception:
        _db_rollback_safe()
        raise

    return {
        "created": created,
        "created_count": len(created),
        "normalized": normalized,
        "normalized_count": len(normalized),
        "duplicates": duplicates,
        "relinked_count": relinked,
    }


def append_qc_visibility_filters(where_clauses, params, include_pruebas=False, table_alias="qc_sessions"):
    if not _normalize_bool(include_pruebas):
        where_clauses.append(f"COALESCE({table_alias}.record_scope, ?) = ?")
        params.extend([AUDIT_SCOPE_OFFICIAL, AUDIT_SCOPE_OFFICIAL])

        official_from_date = get_audit_official_from_date()
        if official_from_date:
            where_clauses.append(f"{table_alias}.qc_date >= ?")
            params.append(official_from_date)


def build_qc_sessions_where_sql(filters=None, auditor_user_id=None, supervisor_scope_names=None, extra_clauses=None, extra_params=None):
    filters = filters or {}
    where_clauses = []
    params = []
    extra_clauses = list(extra_clauses or [])
    extra_params = list(extra_params or [])

    append_qc_visibility_filters(where_clauses, params, include_pruebas=filters.get("include_pruebas"), table_alias="qc_sessions")
    append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=supervisor_scope_names, audit_table_alias="qc_sessions")

    if auditor_user_id is not None:
        where_clauses.append("qc_sessions.auditor_user_id = ?")
        params.append(auditor_user_id)

    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()
    status = (filters.get("status") or "").strip()
    technician_id = filters.get("technician_id")
    q = (filters.get("q") or "").strip()
    auditor = (filters.get("auditor") or "").strip()
    location = (filters.get("location") or "").strip()
    installation_type = (filters.get("installation_type") or "").strip()
    min_score_raw = (filters.get("min_score") or "").strip()
    max_score_raw = (filters.get("max_score") or "").strip()
    qc_live_installation = _normalize_bool(filters.get("qc_live_installation"))
    supervisor = (filters.get("supervisor") or "").strip()
    center = (filters.get("center") or "").strip()
    has_critical_nc = _normalize_bool(filters.get("has_critical_nc"))

    if from_date:
        where_clauses.append("qc_sessions.qc_date >= ?")
        params.append(from_date)
    if to_date:
        where_clauses.append("qc_sessions.qc_date <= ?")
        params.append(to_date)
    if status:
        where_clauses.append("qc_sessions.result_status = ?")
        params.append(status)
    if technician_id:
        where_clauses.append("qc_sessions.technician_id = ?")
        params.append(technician_id)

    if auditor:
        auditor_value = f"%{auditor}%"
        if is_postgres():
            where_clauses.append("COALESCE(qc_sessions.auditor_name, '') ILIKE ?")
            params.append(auditor_value)
        else:
            where_clauses.append("LOWER(COALESCE(qc_sessions.auditor_name, '')) LIKE ?")
            params.append(auditor_value.lower())

    if location:
        where_clauses.append("COALESCE(qc_sessions.location, '') = ?")
        params.append(location)

    if installation_type:
        where_clauses.append("COALESCE(qc_sessions.installation_type, '') = ?")
        params.append(installation_type)

    if min_score_raw:
        try:
            min_score = float(min_score_raw)
            where_clauses.append("COALESCE(qc_sessions.total_score, 0) >= ?")
            params.append(min_score)
        except ValueError:
            pass
    if max_score_raw:
        try:
            max_score = float(max_score_raw)
            where_clauses.append("COALESCE(qc_sessions.total_score, 0) <= ?")
            params.append(max_score)
        except ValueError:
            pass

    if qc_live_installation:
        where_clauses.append("COALESCE(qc_sessions.qc_live_installation, 0) = 1")

    if supervisor:
        supervisor_value = f"%{supervisor}%"
        if is_postgres():
            where_clauses.append(
                "COALESCE(qc_sessions.technician_supervisor_snapshot, technicians.supervisor_name, '') ILIKE ?"
            )
            params.append(supervisor_value)
        else:
            where_clauses.append(
                "LOWER(COALESCE(qc_sessions.technician_supervisor_snapshot, technicians.supervisor_name, '')) LIKE ?"
            )
            params.append(supervisor_value.lower())

    if center:
        center_value = f"%{center}%"
        if is_postgres():
            where_clauses.append(
                "COALESCE(qc_sessions.technician_center_snapshot, technicians.center_name, '') ILIKE ?"
            )
            params.append(center_value)
        else:
            where_clauses.append(
                "LOWER(COALESCE(qc_sessions.technician_center_snapshot, technicians.center_name, '')) LIKE ?"
            )
            params.append(center_value.lower())

    if has_critical_nc:
        if is_postgres():
            where_clauses.append(
                "EXISTS ("
                "SELECT 1 FROM qc_items "
                "WHERE qc_items.qc_session_id = qc_sessions.id "
                "AND qc_items.is_critical = 1 "
                "AND qc_items.status IN ('nc_menor', 'nc_mayor')"
                ")"
            )
        else:
            where_clauses.append(
                "EXISTS ("
                "SELECT 1 FROM qc_items "
                "WHERE qc_items.qc_session_id = qc_sessions.id "
                "AND qc_items.is_critical = 1 "
                "AND qc_items.status IN ('nc_menor', 'nc_mayor')"
                ")"
            )

    if q:
        like_value = f"%{q}%"
        if is_postgres():
            where_clauses.append(
                "("
                "CAST(qc_sessions.id AS TEXT) ILIKE ? OR "
                "COALESCE(qc_sessions.sa_number, '') ILIKE ? OR "
                "COALESCE(technicians.name, qc_sessions.technician_display_name, '') ILIKE ? OR "
                "COALESCE(qc_sessions.location, '') ILIKE ?"
                ")"
            )
            params.extend([like_value] * 4)
        else:
            where_clauses.append(
                "("
                "CAST(qc_sessions.id AS TEXT) LIKE ? OR "
                "LOWER(COALESCE(qc_sessions.sa_number, '')) LIKE ? OR "
                "LOWER(COALESCE(technicians.name, qc_sessions.technician_display_name, '')) LIKE ? OR "
                "LOWER(COALESCE(qc_sessions.location, '')) LIKE ?"
                ")"
            )
            lowered = like_value.lower()
            params.extend([lowered] * 4)

    if extra_clauses:
        where_clauses.extend(extra_clauses)
        params.extend(extra_params)

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)
    return where_sql, tuple(params)


def fetch_qc_sessions(filters=None, auditor_user_id=None, supervisor_scope_names=None, limit=300, offset=0, extra_clauses=None, extra_params=None):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
        extra_clauses=extra_clauses,
        extra_params=extra_params,
    )
    filters = filters or {}
    sort_key = (filters.get("sort") or "").strip()
    sort_dir = (filters.get("dir") or "").strip().lower()
    if sort_dir not in {"asc", "desc"}:
        sort_dir = "desc"

    sa_number_sort_expr = "COALESCE(qc_sessions.sa_number, '')"
    if is_postgres():
        sa_number_sort_expr = (
            "CASE "
            "WHEN qc_sessions.sa_number ~ '^[0-9]+$' THEN qc_sessions.sa_number::BIGINT "
            "ELSE NULL "
            "END"
        )
    else:
        sa_number_sort_expr = (
            "CASE "
            "WHEN qc_sessions.sa_number IS NOT NULL "
            "AND qc_sessions.sa_number != '' "
            "AND qc_sessions.sa_number NOT GLOB '*[^0-9]*' "
            "THEN CAST(qc_sessions.sa_number AS INTEGER) "
            "ELSE NULL "
            "END"
        )

    sort_columns = {
        "qc_date": "qc_sessions.qc_date",
        "auditor_name": "COALESCE(qc_sessions.auditor_name, '')",
        "sa_number": sa_number_sort_expr,
        "technician_name": "COALESCE(technicians.name, qc_sessions.technician_display_name, '')",
        "location": "COALESCE(qc_sessions.location, '')",
        "result_status": "qc_sessions.result_status",
        "total_score": "qc_sessions.total_score",
    }
    sort_expr = sort_columns.get(sort_key)
    if sort_expr:
        order_sql = f"ORDER BY {sort_expr} {sort_dir.upper()}, qc_sessions.created_at DESC"
    else:
        order_sql = "ORDER BY qc_sessions.created_at DESC"
    created_at_expr = "qc_sessions.created_at"
    try:
        offset_int = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset_int = 0
    rows = get_db().execute(
        f"""
        SELECT
            qc_sessions.id,
            qc_sessions.qc_date,
            qc_sessions.auditor_name,
            qc_sessions.auditor_user_id,
            qc_sessions.sa_number,
            qc_sessions.location,
            qc_sessions.installation_type,
            qc_sessions.total_score,
            qc_sessions.result_status,
            qc_sessions.record_scope,
            qc_sessions.audit_id,
            {created_at_expr} AS created_at,
            COALESCE(technicians.name, qc_sessions.technician_display_name) AS technician_name,
            COALESCE(technicians.employee_code, qc_sessions.technician_employee_code) AS technician_employee_code
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        {order_sql}
        LIMIT ? OFFSET ?
        """,
        tuple(list(params) + [int(limit), offset_int]),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_qc_sessions_for_audit(audit_id, auditor_user_id=None, supervisor_scope_names=None, limit=50):
    where_clauses = ["qc_sessions.audit_id = ?"]
    params = [audit_id]

    append_supervisor_scope_filters(
        where_clauses,
        params,
        supervisor_scope_names=supervisor_scope_names,
        audit_table_alias="qc_sessions",
    )

    if auditor_user_id is not None:
        where_clauses.append("qc_sessions.auditor_user_id = ?")
        params.append(auditor_user_id)

    where_sql = " WHERE " + " AND ".join(where_clauses)
    created_at_expr = "qc_sessions.created_at"
    rows = get_db().execute(
        f"""
        SELECT
            qc_sessions.id,
            qc_sessions.qc_date,
            qc_sessions.total_score,
            qc_sessions.result_status,
            qc_sessions.audit_id,
            {created_at_expr} AS created_at
        FROM qc_sessions
        {where_sql}
        ORDER BY qc_sessions.created_at DESC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    return [dict(row) for row in rows]


def count_qc_sessions(filters=None, auditor_user_id=None, supervisor_scope_names=None, extra_clauses=None, extra_params=None):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
        extra_clauses=extra_clauses,
        extra_params=extra_params,
    )
    row = get_db().execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        """,
        params,
    ).fetchone()
    if not row:
        return 0
    return int(row["cnt"] if isinstance(row, dict) else row[0] or 0)


def fetch_distinct_qc_auditors(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    option_filters = dict(filters or {})
    option_filters["auditor"] = ""
    where_sql, params = build_qc_sessions_where_sql(
        option_filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT DISTINCT TRIM(COALESCE(qc_sessions.auditor_name, '')) AS auditor_name
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        {"AND" if where_sql else "WHERE"} TRIM(COALESCE(qc_sessions.auditor_name, '')) != ''
        ORDER BY auditor_name ASC
        """,
        params,
    ).fetchall()
    return [dict(row)["auditor_name"] for row in rows]


def fetch_distinct_qc_locations(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    option_filters = dict(filters or {})
    option_filters["location"] = ""
    where_sql, params = build_qc_sessions_where_sql(
        option_filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT DISTINCT TRIM(COALESCE(qc_sessions.location, '')) AS location
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        {"AND" if where_sql else "WHERE"} TRIM(COALESCE(qc_sessions.location, '')) != ''
        ORDER BY location ASC
        """,
        params,
    ).fetchall()
    return [dict(row)["location"] for row in rows]


def fetch_distinct_qc_installation_types(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    option_filters = dict(filters or {})
    option_filters["installation_type"] = ""
    where_sql, params = build_qc_sessions_where_sql(
        option_filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT DISTINCT TRIM(COALESCE(qc_sessions.installation_type, '')) AS installation_type
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        {"AND" if where_sql else "WHERE"} TRIM(COALESCE(qc_sessions.installation_type, '')) != ''
        ORDER BY installation_type ASC
        """,
        params,
    ).fetchall()
    return [dict(row)["installation_type"] for row in rows]


def fetch_distinct_qc_supervisors(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    option_filters = dict(filters or {})
    option_filters["supervisor"] = ""
    where_sql, params = build_qc_sessions_where_sql(
        option_filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT DISTINCT TRIM(COALESCE(qc_sessions.technician_supervisor_snapshot, technicians.supervisor_name, '')) AS supervisor_name
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        {"AND" if where_sql else "WHERE"} TRIM(COALESCE(qc_sessions.technician_supervisor_snapshot, technicians.supervisor_name, '')) != ''
        ORDER BY supervisor_name ASC
        """,
        params,
    ).fetchall()
    return [dict(row)["supervisor_name"] for row in rows]


def fetch_distinct_qc_centers(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    option_filters = dict(filters or {})
    option_filters["center"] = ""
    where_sql, params = build_qc_sessions_where_sql(
        option_filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT DISTINCT TRIM(COALESCE(qc_sessions.technician_center_snapshot, technicians.center_name, '')) AS center_name
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        {"AND" if where_sql else "WHERE"} TRIM(COALESCE(qc_sessions.technician_center_snapshot, technicians.center_name, '')) != ''
        ORDER BY center_name ASC
        """,
        params,
    ).fetchall()
    return [dict(row)["center_name"] for row in rows]


def fetch_qc_quick_filter_stats(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    def _count_with_extra(extra_clauses=None, extra_params=None):
        where_sql, params = build_qc_sessions_where_sql(
            filters,
            auditor_user_id=auditor_user_id,
            supervisor_scope_names=supervisor_scope_names,
            extra_clauses=extra_clauses,
            extra_params=extra_params,
        )
        row = get_db().execute(
            f"""
            SELECT COUNT(*) AS cnt
            FROM qc_sessions
            LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
            {where_sql}
            """,
            params,
        ).fetchone()
        if not row:
            return 0
        return int(row["cnt"] if isinstance(row, dict) else row[0] or 0)

    total = _count_with_extra()
    aprobadas = _count_with_extra(["qc_sessions.result_status = ?"], ["Aprobada"])
    aprobadas_obs = _count_with_extra(["qc_sessions.result_status = ?"], ["Aprobada con observaciones"])
    rechazadas = _count_with_extra(["qc_sessions.result_status = ?"], ["Rechazada"])

    nc_critical_extra = [
        (
            "EXISTS ("
            "SELECT 1 FROM qc_items "
            "WHERE qc_items.qc_session_id = qc_sessions.id "
            "AND qc_items.is_critical = 1 "
            "AND qc_items.status IN ('nc_menor', 'nc_mayor')"
            ")"
        )
    ]
    nc_criticas = _count_with_extra(nc_critical_extra)

    en_vivo = _count_with_extra(["COALESCE(qc_sessions.qc_live_installation, 0) = 1"])
    bajo_promedio_extra = [
        "COALESCE(qc_sessions.total_score, 0) < (SELECT COALESCE(AVG(qc_sessions_2.total_score), 0) FROM qc_sessions AS qc_sessions_2 WHERE COALESCE(qc_sessions_2.total_score, 0) > 0)"
    ]
    bajo_promedio = _count_with_extra(bajo_promedio_extra)

    return {
        "total_qc": total,
        "aprobadas": aprobadas,
        "aprobadas_con_obs": aprobadas_obs,
        "rechazadas": rechazadas,
        "nc_criticas": nc_criticas,
        "en_vivo": en_vivo,
        "bajo_promedio": bajo_promedio,
    }


def fetch_qc_session_detail(qc_session_id, supervisor_scope_names=None):
    created_at_expr = "qc_sessions.created_at"
    where_clauses = ["qc_sessions.id = ?"]
    params = [qc_session_id]
    append_supervisor_scope_filters(where_clauses, params, supervisor_scope_names=supervisor_scope_names, audit_table_alias="qc_sessions")
    row = get_db().execute(
        f"""
        SELECT
            qc_sessions.id,
            qc_sessions.qc_date,
            qc_sessions.auditor_name,
            qc_sessions.auditor_user_id,
            qc_sessions.sa_number,
            qc_sessions.technician_display_name,
            qc_sessions.technician_employee_code,
            qc_sessions.technician_company_snapshot,
            qc_sessions.technician_supervisor_snapshot,
            qc_sessions.technician_center_snapshot,
            qc_sessions.technician_id,
            qc_sessions.audit_id,
            qc_sessions.location,
            qc_sessions.address,
            qc_sessions.installation_type,
            qc_sessions.total_score,
            qc_sessions.result_status,
            qc_sessions.record_scope,
            qc_sessions.general_notes,
            qc_sessions.photo_path,
            qc_sessions.qc_live_installation,
            qc_sessions.installation_duration_minutes,
            qc_sessions.cable_type,
            qc_sessions.cable_meters,
            {created_at_expr} AS created_at,
            COALESCE(technicians.name, qc_sessions.technician_display_name) AS technician_name,
            COALESCE(technicians.employee_code, qc_sessions.technician_employee_code) AS employee_code,
            COALESCE(qc_sessions.technician_company_snapshot, technicians.company_name) AS technician_company,
            COALESCE(qc_sessions.technician_supervisor_snapshot, technicians.supervisor_name) AS technician_supervisor,
            COALESCE(qc_sessions.technician_center_snapshot, technicians.center_name) AS technician_center
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        WHERE {' AND '.join(where_clauses)}
        """,
        tuple(params),
    ).fetchone()
    return dict(row) if row else None


def fetch_qc_items(qc_session_id):
    rows = get_db().execute(
        """
        SELECT
            id,
            section_key,
            section_title,
            item_key,
            item_label,
            status,
            is_critical,
            non_compliance_reason,
            notes,
            photo_path
        FROM qc_items
        WHERE qc_session_id = ?
        ORDER BY id ASC
        """,
        (qc_session_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def create_qc_session(qc_data, items):
    connection = get_db()
    sa_number = (qc_data.get("sa_number") or "").strip() or None
    technician_id = qc_data.get("technician_id")
    qc_date = (qc_data.get("qc_date") or "").strip()
    if sa_number and technician_id is not None and qc_date:
        existing = connection.execute(
            """
            SELECT id FROM qc_sessions
            WHERE COALESCE(sa_number, '') = ?
              AND technician_id = ?
              AND qc_date = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (sa_number, int(technician_id), qc_date),
        ).fetchone()
        if existing:
            dup_id = existing["id"] if isinstance(existing, dict) else existing[0]
            raise ValueError(
                f"Ya existe un QC registrado con el mismo SA {sa_number}, técnico y fecha (ID {dup_id}). Si se trata de una corrección, editar el existente o mover el duplicado a 'pruebas'."
            )
    insert_sql = """
        INSERT INTO qc_sessions (
            qc_date,
            auditor_name,
            auditor_user_id,
            sa_number,
            technician_display_name,
            technician_employee_code,
            technician_company_snapshot,
            technician_supervisor_snapshot,
            technician_center_snapshot,
            technician_id,
            audit_id,
            location,
            address,
            installation_type,
            total_score,
            result_status,
            record_scope,
            general_notes,
            photo_path,
            qc_live_installation,
            installation_duration_minutes,
            cable_type,
            cable_meters
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
    insert_params = (
        qc_data["qc_date"],
        qc_data["auditor_name"],
        qc_data.get("auditor_user_id"),
        qc_data.get("sa_number"),
        qc_data.get("technician_display_name"),
        qc_data.get("technician_employee_code"),
        qc_data.get("technician_company_snapshot"),
        qc_data.get("technician_supervisor_snapshot"),
        qc_data.get("technician_center_snapshot"),
        qc_data["technician_id"],
        qc_data.get("audit_id"),
        qc_data["location"],
        qc_data.get("address"),
        qc_data["installation_type"],
        qc_data["total_score"],
        qc_data["result_status"],
        normalize_audit_record_scope(qc_data.get("record_scope")),
        qc_data.get("general_notes"),
        qc_data.get("photo_path"),
        1 if qc_data.get("qc_live_installation") else 0,
        qc_data.get("installation_duration_minutes"),
        qc_data.get("cable_type"),
        qc_data.get("cable_meters"),
    )

    if is_postgres():
        cursor = connection.execute(insert_sql + " RETURNING id", insert_params)
        new_id_row = cursor.fetchone()
        qc_session_id = (new_id_row["id"] if isinstance(new_id_row, dict) else new_id_row[0]) if new_id_row else None
    else:
        cursor = connection.execute(insert_sql, insert_params)
        qc_session_id = cursor.lastrowid

    for item in items:
        item_params = (
            qc_session_id,
            item["section_key"],
            item["section_title"],
            item["item_key"],
            item["item_label"],
            item["status"],
            1 if item.get("is_critical") else 0,
            item.get("non_compliance_reason"),
            item.get("notes"),
            item.get("photo_path"),
        )
        if is_postgres():
            connection.execute(
                """
                INSERT INTO qc_items (
                    qc_session_id,
                    section_key,
                    section_title,
                    item_key,
                    item_label,
                    status,
                    is_critical,
                    non_compliance_reason,
                    notes,
                    photo_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                item_params,
            )
        else:
            connection.execute(
                """
                INSERT INTO qc_items (
                    qc_session_id,
                    section_key,
                    section_title,
                    item_key,
                    item_label,
                    status,
                    is_critical,
                    non_compliance_reason,
                    notes,
                    photo_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                item_params,
            )
    connection.commit()
    return qc_session_id


def append_service_visibility_filters(where_clauses, params, include_pruebas=False, table_alias="service_sessions"):
    if not _normalize_bool(include_pruebas):
        where_clauses.append(f"COALESCE({table_alias}.record_scope, ?) = ?")
        params.extend([AUDIT_SCOPE_OFFICIAL, AUDIT_SCOPE_OFFICIAL])

        official_from_date = get_audit_official_from_date()
        if official_from_date:
            where_clauses.append(f"{table_alias}.service_date >= ?")
            params.append(official_from_date)


def build_service_sessions_where_sql(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    filters = filters or {}
    where_clauses = []
    params = []

    append_service_visibility_filters(
        where_clauses,
        params,
        include_pruebas=filters.get("include_pruebas"),
        table_alias="service_sessions",
    )
    append_supervisor_scope_filters(
        where_clauses,
        params,
        supervisor_scope_names=supervisor_scope_names,
        audit_table_alias="service_sessions",
    )

    if auditor_user_id is not None:
        where_clauses.append("service_sessions.auditor_user_id = ?")
        params.append(auditor_user_id)

    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()
    status = (filters.get("status") or "").strip()
    technician_id = filters.get("technician_id")
    q = (filters.get("q") or "").strip()

    if from_date:
        where_clauses.append("service_sessions.service_date >= ?")
        params.append(from_date)
    if to_date:
        where_clauses.append("service_sessions.service_date <= ?")
        params.append(to_date)
    if status:
        where_clauses.append("service_sessions.result_status = ?")
        params.append(status)
    if technician_id:
        where_clauses.append("service_sessions.technician_id = ?")
        params.append(technician_id)

    if q:
        like_value = f"%{q}%"
        if is_postgres():
            where_clauses.append(
                "("
                "CAST(service_sessions.id AS TEXT) ILIKE ? OR "
                "COALESCE(service_sessions.sa_number, '') ILIKE ? OR "
                "COALESCE(technicians.name, service_sessions.technician_display_name, '') ILIKE ? OR "
                "COALESCE(service_sessions.location, '') ILIKE ?"
                ")"
            )
            params.extend([like_value] * 4)
        else:
            where_clauses.append(
                "("
                "CAST(service_sessions.id AS TEXT) LIKE ? OR "
                "LOWER(COALESCE(service_sessions.sa_number, '')) LIKE ? OR "
                "LOWER(COALESCE(technicians.name, service_sessions.technician_display_name, '')) LIKE ? OR "
                "LOWER(COALESCE(service_sessions.location, '')) LIKE ?"
                ")"
            )
            lowered = like_value.lower()
            params.extend([lowered] * 4)

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)
    return where_sql, tuple(params)


def fetch_service_sessions(filters=None, auditor_user_id=None, supervisor_scope_names=None, limit=300):
    where_sql, params = build_service_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    filters = filters or {}
    sort_key = (filters.get("sort") or "").strip()
    sort_dir = (filters.get("dir") or "").strip().lower()
    if sort_dir not in {"asc", "desc"}:
        sort_dir = "desc"

    sa_number_sort_expr = "COALESCE(service_sessions.sa_number, '')"
    if is_postgres():
        sa_number_sort_expr = (
            "CASE "
            "WHEN service_sessions.sa_number ~ '^[0-9]+$' THEN service_sessions.sa_number::BIGINT "
            "ELSE NULL "
            "END"
        )
    else:
        sa_number_sort_expr = (
            "CASE "
            "WHEN service_sessions.sa_number IS NOT NULL "
            "AND service_sessions.sa_number != '' "
            "AND service_sessions.sa_number NOT GLOB '*[^0-9]*' "
            "THEN CAST(service_sessions.sa_number AS INTEGER) "
            "ELSE NULL "
            "END"
        )

    sort_columns = {
        "service_date": "service_sessions.service_date",
        "auditor_name": "COALESCE(service_sessions.auditor_name, '')",
        "sa_number": sa_number_sort_expr,
        "technician_name": "COALESCE(technicians.name, service_sessions.technician_display_name, '')",
        "location": "COALESCE(service_sessions.location, '')",
        "result_status": "service_sessions.result_status",
        "total_score": "service_sessions.total_score",
        "optical_delta_dbm": "service_sessions.optical_delta_dbm",
    }
    sort_expr = sort_columns.get(sort_key)
    if sort_expr:
        order_sql = f"ORDER BY {sort_expr} {sort_dir.upper()}, service_sessions.created_at DESC"
    else:
        order_sql = "ORDER BY service_sessions.created_at DESC"

    created_at_expr = "service_sessions.created_at"
    rows = get_db().execute(
        f"""
        SELECT
            service_sessions.id,
            service_sessions.service_date,
            service_sessions.auditor_name,
            service_sessions.auditor_user_id,
            service_sessions.sa_number,
            service_sessions.location,
            service_sessions.total_score,
            service_sessions.result_status,
            service_sessions.record_scope,
            service_sessions.optical_delta_dbm,
            {created_at_expr} AS created_at,
            COALESCE(technicians.name, service_sessions.technician_display_name) AS technician_name,
            COALESCE(technicians.employee_code, service_sessions.technician_employee_code) AS technician_employee_code
        FROM service_sessions
        LEFT JOIN technicians ON technicians.id = service_sessions.technician_id
        {where_sql}
        {order_sql}
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_service_session_detail(service_session_id, supervisor_scope_names=None):
    created_at_expr = "service_sessions.created_at"
    where_clauses = ["service_sessions.id = ?"]
    params = [service_session_id]
    append_supervisor_scope_filters(
        where_clauses,
        params,
        supervisor_scope_names=supervisor_scope_names,
        audit_table_alias="service_sessions",
    )
    row = get_db().execute(
        f"""
        SELECT
            service_sessions.id,
            service_sessions.service_date,
            service_sessions.auditor_name,
            service_sessions.auditor_user_id,
            service_sessions.sa_number,
            service_sessions.technician_display_name,
            service_sessions.technician_employee_code,
            service_sessions.technician_company_snapshot,
            service_sessions.technician_supervisor_snapshot,
            service_sessions.technician_center_snapshot,
            service_sessions.technician_id,
            service_sessions.location,
            service_sessions.address,
            service_sessions.optical_expected_dbm,
            service_sessions.optical_measured_dbm,
            service_sessions.optical_delta_dbm,
            service_sessions.total_score,
            service_sessions.result_status,
            service_sessions.record_scope,
            service_sessions.general_notes,
            service_sessions.photo_path,
            {created_at_expr} AS created_at,
            COALESCE(technicians.name, service_sessions.technician_display_name) AS technician_name,
            COALESCE(technicians.employee_code, service_sessions.technician_employee_code) AS employee_code,
            COALESCE(service_sessions.technician_company_snapshot, technicians.company_name) AS technician_company,
            COALESCE(service_sessions.technician_supervisor_snapshot, technicians.supervisor_name) AS technician_supervisor,
            COALESCE(service_sessions.technician_center_snapshot, technicians.center_name) AS technician_center
        FROM service_sessions
        LEFT JOIN technicians ON technicians.id = service_sessions.technician_id
        WHERE {' AND '.join(where_clauses)}
        """,
        tuple(params),
    ).fetchone()
    return dict(row) if row else None


def fetch_service_items(service_session_id):
    rows = get_db().execute(
        """
        SELECT
            id,
            item_key,
            item_label,
            status,
            is_critical,
            notes,
            photo_path
        FROM service_items
        WHERE service_session_id = ?
        ORDER BY id ASC
        """,
        (service_session_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_service_speedtests(service_session_id):
    rows = get_db().execute(
        """
        SELECT
            id,
            space_key,
            space_label,
            download_mbps,
            upload_mbps,
            ping_ms
        FROM service_speedtests
        WHERE service_session_id = ?
        ORDER BY id ASC
        """,
        (service_session_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def create_service_session(service_data, items, speedtests):
    connection = get_db()
    sa_number = (service_data.get("sa_number") or "").strip() or None
    technician_id = service_data.get("technician_id")
    service_date = (service_data.get("service_date") or "").strip()
    if sa_number and technician_id is not None and service_date:
        existing = connection.execute(
            """
            SELECT id FROM service_sessions
            WHERE COALESCE(sa_number, '') = ?
              AND technician_id = ?
              AND service_date = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (sa_number, int(technician_id), service_date),
        ).fetchone()
        if existing:
            dup_id = existing["id"] if isinstance(existing, dict) else existing[0]
            raise ValueError(
                f"Ya existe un service registrado con el mismo SA {sa_number}, técnico y fecha (ID {dup_id}). Si se trata de una corrección, editar el existente o mover el duplicado a 'pruebas'."
            )
    insert_sql = """
        INSERT INTO service_sessions (
            service_date,
            auditor_name,
            auditor_user_id,
            sa_number,
            technician_display_name,
            technician_employee_code,
            technician_company_snapshot,
            technician_supervisor_snapshot,
            technician_center_snapshot,
            technician_id,
            location,
            address,
            optical_expected_dbm,
            optical_measured_dbm,
            optical_delta_dbm,
            total_score,
            result_status,
            record_scope,
            general_notes,
            photo_path
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
    insert_params = (
        service_data["service_date"],
        service_data["auditor_name"],
        service_data.get("auditor_user_id"),
        service_data.get("sa_number"),
        service_data.get("technician_display_name"),
        service_data.get("technician_employee_code"),
        service_data.get("technician_company_snapshot"),
        service_data.get("technician_supervisor_snapshot"),
        service_data.get("technician_center_snapshot"),
        service_data["technician_id"],
        service_data["location"],
        service_data.get("address"),
        service_data.get("optical_expected_dbm"),
        service_data.get("optical_measured_dbm"),
        service_data.get("optical_delta_dbm"),
        service_data["total_score"],
        service_data["result_status"],
        normalize_audit_record_scope(service_data.get("record_scope")),
        service_data.get("general_notes"),
        service_data.get("photo_path"),
    )

    if is_postgres():
        cursor = connection.execute(insert_sql + " RETURNING id", insert_params)
        new_id_row = cursor.fetchone()
        service_session_id = (new_id_row["id"] if isinstance(new_id_row, dict) else new_id_row[0]) if new_id_row else None
    else:
        cursor = connection.execute(insert_sql, insert_params)
        service_session_id = cursor.lastrowid

    for item in items:
        item_params = (
            service_session_id,
            item["item_key"],
            item["item_label"],
            item["status"],
            1 if item.get("is_critical") else 0,
            item.get("notes"),
            item.get("photo_path"),
        )
        connection.execute(
            """
            INSERT INTO service_items (
                service_session_id,
                item_key,
                item_label,
                status,
                is_critical,
                notes,
                photo_path
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            item_params,
        )

    for entry in speedtests:
        speedtest_params = (
            service_session_id,
            entry.get("space_key") or "",
            entry.get("space_label") or "",
            entry.get("download_mbps"),
            entry.get("upload_mbps"),
            entry.get("ping_ms"),
        )
        connection.execute(
            """
            INSERT INTO service_speedtests (
                service_session_id,
                space_key,
                space_label,
                download_mbps,
                upload_mbps,
                ping_ms
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            speedtest_params,
        )

    connection.commit()
    return service_session_id


def fetch_qc_reports_management_summary(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    row = get_db().execute(
        f"""
        SELECT
            COUNT(*) AS total_qc,
            SUM(CASE WHEN qc_sessions.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN qc_sessions.result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count,
            AVG(qc_sessions.total_score) AS average_score
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        """,
        params,
    ).fetchone()

    total_qc = row["total_qc"] or 0
    approved_count = row["approved_count"] or 0
    rejected_count = row["rejected_count"] or 0
    average_score = 0 if total_qc == 0 else round((row["average_score"] or 0), 2)
    approval_rate = 0 if total_qc == 0 else round((approved_count / total_qc) * 100)

    return {
        "total_qc": total_qc,
        "approved_count": approved_count,
        "rejected_count": rejected_count,
        "approval_rate": approval_rate,
        "average_score": average_score,
    }


def fetch_qc_reports_status_breakdown(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT
            qc_sessions.result_status,
            COUNT(*) AS qc_count,
            AVG(qc_sessions.total_score) AS average_score
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        GROUP BY qc_sessions.result_status
        ORDER BY qc_count DESC, qc_sessions.result_status ASC
        """,
        params,
    ).fetchall()

    breakdown = []
    for row in rows:
        breakdown.append(
            {
                "result_status": row["result_status"],
                "qc_count": row["qc_count"] or 0,
                "average_score": round((row["average_score"] or 0), 2),
            }
        )
    return breakdown


def fetch_qc_reports_time_series(filters=None, auditor_user_id=None, supervisor_scope_names=None, granularity=None, limit=120):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    granularity = (granularity or "").strip().lower() or "month"
    if granularity not in {"month", "week"}:
        granularity = "month"
    if granularity == "month":
        period_expr = "SUBSTRING(qc_sessions.qc_date FROM 1 FOR 7)" if is_postgres() else "substr(qc_sessions.qc_date, 1, 7)"
    else:
        if is_postgres():
            period_expr = (
                "TO_CHAR(DATE_TRUNC('week', to_date(SUBSTRING(qc_sessions.qc_date FROM 1 FOR 10), 'YYYY-MM-DD')), 'YYYY-IW')"
            )
        else:
            period_expr = (
                "strftime('%Y-W%W', date(substr(qc_sessions.qc_date, 1, 10)))"
            )
    rows = get_db().execute(
        f"""
        SELECT
            {period_expr} AS period,
            COUNT(*) AS qc_count,
            AVG(qc_sessions.total_score) AS average_score,
            SUM(CASE WHEN qc_sessions.result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        GROUP BY period
        ORDER BY period ASC
        LIMIT ?
        """,
        tuple(list(params) + [limit]),
    ).fetchall()

    series = []
    for row in rows:
        series.append(
            {
                "period": row["period"] or "-",
                "qc_count": row["qc_count"] or 0,
                "average_score": round((row["average_score"] or 0), 2),
                "rejected_count": row["rejected_count"] or 0,
            }
        )
    return series


def fetch_qc_reports_technician_ranking(filters=None, auditor_user_id=None, supervisor_scope_names=None, min_qc=3, sort_by=None, limit=200):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    sort_by = (sort_by or "").strip().lower() or "score_desc"
    allowed_sorts = {"score_desc", "total_desc", "rejected_desc", "last_qc_asc"}
    if sort_by not in allowed_sorts:
        sort_by = "score_desc"
    name_expr = "COALESCE(technicians.name, qc_sessions.technician_display_name, 'Sin tecnico')"
    employee_expr = "COALESCE(technicians.employee_code, qc_sessions.technician_employee_code, '')"
    if sort_by == "score_desc":
        order_sql = f"ORDER BY average_score DESC, total_qc DESC, {name_expr} ASC"
    elif sort_by == "total_desc":
        order_sql = f"ORDER BY total_qc DESC, average_score DESC, {name_expr} ASC"
    elif sort_by == "rejected_desc":
        order_sql = f"ORDER BY rejected_count DESC, average_score ASC, total_qc DESC, {name_expr} ASC"
    else:
        order_sql = f"ORDER BY last_qc_date ASC, total_qc DESC, {name_expr} ASC"
    rows = get_db().execute(
        f"""
        SELECT
            qc_sessions.technician_id,
            {name_expr} AS technician_name,
            {employee_expr} AS technician_employee_code,
            COUNT(*) AS total_qc,
            AVG(qc_sessions.total_score) AS average_score,
            SUM(CASE WHEN qc_sessions.result_status = 'Rechazada' THEN 1 ELSE 0 END) AS rejected_count,
            MAX(qc_sessions.qc_date) AS last_qc_date
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        GROUP BY qc_sessions.technician_id, {name_expr}, {employee_expr}
        HAVING COUNT(*) >= ?
        {order_sql}
        LIMIT ?
        """,
        tuple(list(params) + [int(min_qc), int(limit)]),
    ).fetchall()

    ranking = []
    for row in rows:
        ranking.append(
            {
                "technician_id": row["technician_id"],
                "technician_name": row["technician_name"] or "-",
                "technician_employee_code": row["technician_employee_code"] or "-",
                "total_qc": row["total_qc"] or 0,
                "average_score": round((row["average_score"] or 0), 2),
                "rejected_count": row["rejected_count"] or 0,
                "last_qc_date": row["last_qc_date"] or "-",
            }
        )
    return ranking


def fetch_qc_reports_technician_ranking_by_nc_major(filters=None, auditor_user_id=None, supervisor_scope_names=None, min_qc=3, limit=200):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    name_expr = "COALESCE(technicians.name, qc_sessions.technician_display_name, 'Sin tecnico')"
    employee_expr = "COALESCE(technicians.employee_code, qc_sessions.technician_employee_code, '')"
    rows = get_db().execute(
        f"""
        SELECT
            qc_sessions.technician_id,
            {name_expr} AS technician_name,
            {employee_expr} AS technician_employee_code,
            COUNT(DISTINCT qc_sessions.id) AS total_qc,
            SUM(CASE WHEN qc_items.status = 'nc_mayor' THEN 1 ELSE 0 END) AS nc_mayor_count,
            SUM(CASE WHEN qc_items.status = 'nc_menor' THEN 1 ELSE 0 END) AS nc_menor_count,
            SUM(CASE WHEN qc_items.status IN ('conforme', 'nc_menor', 'nc_mayor') THEN 1 ELSE 0 END) AS evaluated_items_count,
            AVG(qc_sessions.total_score) AS average_score,
            MAX(qc_sessions.qc_date) AS last_qc_date
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        LEFT JOIN qc_items ON qc_items.qc_session_id = qc_sessions.id
        {where_sql}
        GROUP BY qc_sessions.technician_id, {name_expr}, {employee_expr}
        HAVING COUNT(DISTINCT qc_sessions.id) >= ?
        ORDER BY nc_mayor_count DESC, nc_menor_count DESC, average_score ASC, total_qc DESC, {name_expr} ASC
        LIMIT ?
        """,
        tuple(list(params) + [int(min_qc), int(limit)]),
    ).fetchall()

    ranking = []
    for row in rows:
        evaluated = row["evaluated_items_count"] or 0
        nc_mayor = row["nc_mayor_count"] or 0
        nc_menor = row["nc_menor_count"] or 0
        ranking.append(
            {
                "technician_id": row["technician_id"],
                "technician_name": row["technician_name"] or "-",
                "technician_employee_code": row["technician_employee_code"] or "-",
                "total_qc": row["total_qc"] or 0,
                "average_score": round((row["average_score"] or 0), 2),
                "nc_mayor_count": nc_mayor,
                "nc_menor_count": nc_menor,
                "evaluated_items_count": evaluated,
                "nc_mayor_rate": 0 if evaluated == 0 else round((nc_mayor / evaluated) * 100, 1),
                "last_qc_date": row["last_qc_date"] or "-",
            }
        )
    return ranking


def fetch_qc_technician_extra_summary(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    row = get_db().execute(
        f"""
        SELECT
            SUM(CASE WHEN qc_sessions.audit_id IS NOT NULL THEN 1 ELSE 0 END) AS linked_audit_count,
            SUM(CASE WHEN qc_sessions.qc_live_installation = 1 THEN 1 ELSE 0 END) AS live_qc_count,
            AVG(CASE WHEN qc_sessions.qc_live_installation = 1 THEN qc_sessions.installation_duration_minutes ELSE NULL END) AS avg_install_minutes,
            AVG(CASE WHEN qc_sessions.qc_live_installation = 1 THEN qc_sessions.cable_meters ELSE NULL END) AS avg_cable_meters
        FROM qc_sessions
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        """,
        params,
    ).fetchone()

    linked_audit_count = row["linked_audit_count"] or 0
    live_qc_count = row["live_qc_count"] or 0
    avg_install_minutes = None if live_qc_count == 0 else round((row["avg_install_minutes"] or 0), 1)
    avg_cable_meters = None if live_qc_count == 0 else round((row["avg_cable_meters"] or 0), 1)

    return {
        "linked_audit_count": linked_audit_count,
        "live_qc_count": live_qc_count,
        "avg_install_minutes": avg_install_minutes,
        "avg_cable_meters": avg_cable_meters,
    }


def fetch_qc_technician_nc_summary(filters=None, auditor_user_id=None, supervisor_scope_names=None):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    row = get_db().execute(
        f"""
        SELECT
            SUM(CASE WHEN qc_items.status = 'nc_menor' THEN 1 ELSE 0 END) AS nc_menor_count,
            SUM(CASE WHEN qc_items.status = 'nc_mayor' THEN 1 ELSE 0 END) AS nc_mayor_count,
            SUM(CASE WHEN qc_items.status IN ('conforme', 'nc_menor', 'nc_mayor') THEN 1 ELSE 0 END) AS evaluated_items_count
        FROM qc_items
        JOIN qc_sessions ON qc_sessions.id = qc_items.qc_session_id
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        """,
        params,
    ).fetchone()

    evaluated_items_count = row["evaluated_items_count"] or 0
    nc_menor_count = row["nc_menor_count"] or 0
    nc_mayor_count = row["nc_mayor_count"] or 0

    return {
        "evaluated_items_count": evaluated_items_count,
        "nc_menor_count": nc_menor_count,
        "nc_mayor_count": nc_mayor_count,
    }


def fetch_qc_technician_nc_breakdown(filters=None, auditor_user_id=None, supervisor_scope_names=None, limit=60):
    where_sql, params = build_qc_sessions_where_sql(
        filters,
        auditor_user_id=auditor_user_id,
        supervisor_scope_names=supervisor_scope_names,
    )
    rows = get_db().execute(
        f"""
        SELECT
            qc_items.item_key,
            qc_items.item_label,
            SUM(CASE WHEN qc_items.status = 'nc_menor' THEN 1 ELSE 0 END) AS nc_menor_count,
            SUM(CASE WHEN qc_items.status = 'nc_mayor' THEN 1 ELSE 0 END) AS nc_mayor_count,
            SUM(CASE WHEN qc_items.status IN ('conforme', 'nc_menor', 'nc_mayor') THEN 1 ELSE 0 END) AS evaluated_count
        FROM qc_items
        JOIN qc_sessions ON qc_sessions.id = qc_items.qc_session_id
        LEFT JOIN technicians ON technicians.id = qc_sessions.technician_id
        {where_sql}
        GROUP BY qc_items.item_key, qc_items.item_label
        ORDER BY nc_mayor_count DESC, nc_menor_count DESC, evaluated_count DESC, qc_items.item_label ASC
        LIMIT ?
        """,
        tuple(list(params) + [int(limit)]),
    ).fetchall()

    breakdown = []
    for row in rows:
        evaluated = row["evaluated_count"] or 0
        nc_menor = row["nc_menor_count"] or 0
        nc_mayor = row["nc_mayor_count"] or 0
        total_nc = nc_menor + nc_mayor
        breakdown.append(
            {
                "item_key": row["item_key"] or "-",
                "item_label": row["item_label"] or "-",
                "evaluated_count": evaluated,
                "nc_menor_count": nc_menor,
                "nc_mayor_count": nc_mayor,
                "nc_total_count": total_nc,
                "nc_mayor_rate": 0 if evaluated == 0 else round((nc_mayor / evaluated) * 100, 1),
                "nc_total_rate": 0 if evaluated == 0 else round((total_nc / evaluated) * 100, 1),
            }
        )
    return breakdown


def import_technicians(rows):
    connection = get_db()
    created_count = 0
    updated_count = 0
    skipped_rows = []

    for index, row in enumerate(rows, start=2):
        employee_code = (row.get("employee_code") or "").strip()
        if employee_code:
            # Evita legajos como '206.0' (Excel los lee numericos) que no matchean
            # con el codigo de movil del SI ni con los selectores de QC/Auditoria.
            employee_code = normalize_mobile_code(employee_code) or employee_code
        name = (row.get("name") or "").strip()
        region = (row.get("region") or "").strip()

        if not employee_code or not name or not region:
            skipped_rows.append(f"Fila {index}: faltan employee_code, name o region.")
            continue

        payload = (
            name,
            region,
            (row.get("phone") or "").strip(),
            (row.get("commune") or "").strip(),
            (row.get("team") or "").strip(),
            normalize_active_value(row.get("is_active")),
            employee_code,
        )

        exists = connection.execute(
            "SELECT id FROM technicians WHERE employee_code = ?",
            (employee_code,),
        ).fetchone()

        if exists:
            connection.execute(
                """
                UPDATE technicians
                SET name = ?, region = ?, phone = ?, commune = ?, team = ?, is_active = ?
                WHERE employee_code = ?
                """,
                payload,
            )
            updated_count += 1
        else:
            connection.execute(
                """
                INSERT INTO technicians (name, employee_code, region, phone, commune, team, is_active)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    employee_code,
                    region,
                    (row.get("phone") or "").strip(),
                    (row.get("commune") or "").strip(),
                    (row.get("team") or "").strip(),
                    normalize_active_value(row.get("is_active")),
                ),
            )
            created_count += 1

    connection.commit()
    return {
        "created_count": created_count,
        "updated_count": updated_count,
        "skipped_rows": skipped_rows,
    }


def import_technician_information(rows):
    connection = get_db()
    # Asegurarse que vehicle_id exista SOBRE LA MISMA conexion (no abrir conexiones paralelas)
    # Esto corrige el bug de snapshot/transaccion en PostgreSQL connection pools:
    # ALTER TABLE en otra conexion no se ve hasta cerrar la transaccion actual.
    col_vehicle_id_ok = False
    try:
        if is_postgres():
            cur = connection.cursor()
            col_vehicle_id_ok = _try_add_vehicle_id_on(cur)
            cur.close()
        else:
            col_vehicle_id_ok = _try_add_vehicle_id_on(connection)
    except Exception:
        col_vehicle_id_ok = False
    created_count = 0
    updated_count = 0
    skipped_rows = []

    VALID_BLOOD_GROUPS = {"A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"}

    def pick_first(row_data, keys):
        for key in keys:
            value = (row_data.get(key) or "").strip()
            if value:
                return value
        return ""

    def ensure_unique_employee_code(employee_code_base):
        base = (employee_code_base or "").strip()
        if not base:
            base = "AUTO"
        candidate = base
        suffix = 2
        while True:
            existing = connection.execute(
                "SELECT 1 FROM technicians WHERE employee_code = ?",
                (candidate,),
            ).fetchone()
            if not existing:
                return candidate
            candidate = f"{base}-{suffix}"
            suffix += 1

    def parse_company_union(company_raw, union_raw, combined_raw):
        company = (company_raw or "").strip()
        union = (union_raw or "").strip()
        combined = (combined_raw or "").strip()
        if not company and combined:
            separators = ["|", "/", "-", ","]
            parts = [combined]
            for separator in separators:
                if separator in combined:
                    parts = [part.strip() for part in combined.split(separator) if part.strip()]
                    if len(parts) >= 2:
                        break
            if len(parts) >= 2:
                company = parts[0]
                if not union:
                    union = parts[1]
            else:
                company = combined
        return company, union

    def normalize_blood_group(value):
        cleaned = (value or "").strip()
        if not cleaned:
            return None
        compact_no_space = re.sub(r"\s+", "", cleaned.upper())
        if compact_no_space in VALID_BLOOD_GROUPS:
            return compact_no_space
        normalized = compact_no_space
        normalized = normalized.replace("POSITIVO", "+").replace("POS", "+")
        normalized = normalized.replace("NEGATIVO", "-").replace("NEG", "-")
        normalized = normalized.replace("CERO", "0").replace("ZERO", "0")
        if normalized in VALID_BLOOD_GROUPS:
            return normalized
        return None

    def find_vehicle_by_plate(plate_value):
        cleaned = (plate_value or "").strip().upper().replace(" ", "")
        if not cleaned:
            return None
        row_found = connection.execute(
            "SELECT id FROM vehicles WHERE REPLACE(UPPER(plate), ' ', '') = ?",
            (cleaned,),
        ).fetchone()
        if row_found:
            return row_found["id"] if is_postgres() else row_found[0]
        return None

    mobile_keys = [
        "movil",
        "movil_tecnico",
        "mobile_code",
        "numero_de_tecnico",
        "numero_tecnico",
        "nro_tecnico",
        "nro_movil",
        "numero_movil",
    ]
    employee_code_keys = [
        "employee_code",
        "codigo_tecnico",
        "cod_tecnico",
        "tecnico_codigo",
        "legajo",
        "legajo_tecnico",
        "codigo_empleado",
    ]
    technician_name_keys = [
        "titular",
        "nombre_del_tecnico",
        "nombre_tecnico",
        "tecnico",
        "name",
        "nombre",
        "nombre_completo",
    ]
    supervisor_keys = [
        "supervisor",
        "nombre_del_supervisor",
        "supervisor_nombre",
        "responsable",
        "supervisor_name",
    ]
    center_keys = [
        "centro",
        "ubicacion",
        "centro_nombre",
        "location",
        "localidad",
        "center_name",
    ]
    company_keys = [
        "empresa",
        "company",
        "contratista",
        "proveedor",
        "empresa_contratista",
        "company_name",
    ]
    union_keys = [
        "sindicato",
        "union",
        "gremio",
        "union_name",
    ]
    company_union_keys = [
        "empresa_y_sindicato",
        "empresa_sindicato",
        "empresa_y_gremio",
    ]
    phone_keys = [
        "phone",
        "telefono",
        "celular",
        "telefono_tecnico",
        "telefono_celular",
    ]
    commune_keys = [
        "commune",
        "comuna",
        "localidad_comuna",
        "barrio_comuna",
    ]
    team_keys = [
        "team",
        "cuadrilla",
        "equipo",
        "zona",
        "equipo_zona",
        "turno",
    ]
    plate_keys = [
        "plate",
        "patente",
        "dominio",
        "matricula",
        "patente_vehiculo",
        "vehiculo_patente",
    ]
    blood_group_keys = [
        "blood_group",
        "grupo_sanguineo",
        "sangre",
        "factor_sanguineo",
        "grupo_y_factor",
    ]
    art_keys = [
        "art_provider",
        "art",
        "aseguradora",
        "aseguradora_art",
        "art_aseguradora",
    ]
    emergency_number_keys = [
        "emergency_number",
        "numero_emergencia",
        "telefono_emergencia",
        "contacto_emergencia",
        "tel_emergencia",
        "numero_de_emergencia",
    ]
    allergies_keys = [
        "allergies",
        "alergias",
        "preexistentes",
        "enfermedades_preexistentes",
        "alergenos",
        "alergias_preexistentes",
    ]
    is_active_keys = [
        "is_active",
        "activo",
        "estado",
        "habilitado",
    ]

    for index, row in enumerate(rows, start=2):
        mobile_code = normalize_mobile_code(pick_first(row, mobile_keys))
        employee_code = pick_first(row, employee_code_keys)
        technician_name = pick_first(row, technician_name_keys)
        supervisor_name = pick_first(row, supervisor_keys)
        supervisor_id = ensure_supervisor(supervisor_name) if supervisor_name else None
        center_name = pick_first(row, center_keys)
        company_name_raw = pick_first(row, company_keys)
        union_name_raw = pick_first(row, union_keys)
        company_union_raw = pick_first(row, company_union_keys)
        company_name, union_name = parse_company_union(company_name_raw, union_name_raw, company_union_raw)
        phone_value = pick_first(row, phone_keys)
        commune_value = pick_first(row, commune_keys)
        team_value = pick_first(row, team_keys)
        plate_value = pick_first(row, plate_keys)
        blood_group_raw = pick_first(row, blood_group_keys)
        art_provider_value = pick_first(row, art_keys)
        emergency_number_value = pick_first(row, emergency_number_keys)
        allergies_value = pick_first(row, allergies_keys)
        is_active_raw = pick_first(row, is_active_keys)

        normalized_blood_group = normalize_blood_group(blood_group_raw)
        if blood_group_raw and not normalized_blood_group:
            skipped_rows.append(
                f"Fila {index}: grupo sanguineo invalido '{blood_group_raw}'. "
                f"Valores admitidos: {', '.join(sorted(VALID_BLOOD_GROUPS))}."
            )
            continue

        vehicle_id = None
        if plate_value:
            vehicle_id = find_vehicle_by_plate(plate_value)
            if vehicle_id is None:
                skipped_rows.append(
                    f"Fila {index}: no se encontro vehiculo con patente '{plate_value}'. "
                    f"Verificar que exista antes de importar."
                )
                continue

        technician_id = None
        technician_row = None

        if employee_code:
            technician_row = connection.execute(
                "SELECT id, region FROM technicians WHERE employee_code = ?",
                (employee_code,),
            ).fetchone()
            if technician_row:
                technician_id = technician_row["id"] if is_postgres() else technician_row[0]
        elif mobile_code:
            linked = connection.execute(
                "SELECT technician_id FROM mobile_units WHERE mobile_code = ?",
                (mobile_code,),
            ).fetchone()
            linked_id = None
            if linked:
                linked_id = linked["technician_id"] if is_postgres() else linked[0]
            if linked_id:
                technician_id = linked_id

        if technician_id is None and technician_name:
            matches = connection.execute(
                "SELECT id FROM technicians WHERE LOWER(name) = LOWER(?)",
                (technician_name,),
            ).fetchall()
            if len(matches) == 1:
                technician_id = matches[0]["id"] if is_postgres() else matches[0][0]
            elif len(matches) > 1:
                skipped_rows.append(
                    f"Fila {index}: hay mas de un tecnico con nombre '{technician_name}'."
                )
                continue

        region_value = (center_name or "").strip()
        if not region_value:
            region_value = "-"

        safe_active = None
        if is_active_raw:
            safe_active = normalize_active_value(is_active_raw)

        if technician_id is None:
            if not technician_name:
                skipped_rows.append(f"Fila {index}: falta el titular/nombre del tecnico.")
                continue

            base_employee_code = (employee_code or "").strip()
            if not base_employee_code and mobile_code:
                base_employee_code = mobile_code
            if base_employee_code:
                # Normaliza '206.0' -> '206' para que coincida con el codigo de movil.
                base_employee_code = normalize_mobile_code(base_employee_code) or base_employee_code
            if not base_employee_code:
                skipped_rows.append(f"Fila {index}: falta employee_code o movil para generar codigo.")
                continue

            new_employee_code = ensure_unique_employee_code(base_employee_code)
            final_active = 1 if safe_active is None else safe_active
            insert_cols = [
                "name",
                "employee_code",
                "region",
                "phone",
                "commune",
                "team",
                "company_name",
                "union_name",
                "supervisor_name",
                "supervisor_id",
                "center_name",
                "blood_group",
                "allergies",
                "art_provider",
                "emergency_number",
                "is_active",
            ]
            insert_vals = [
                technician_name.strip(),
                new_employee_code,
                region_value,
                phone_value or None,
                commune_value or None,
                team_value or None,
                company_name or None,
                union_name or None,
                supervisor_name or None,
                supervisor_id,
                center_name or None,
                normalized_blood_group,
                allergies_value or None,
                art_provider_value or None,
                emergency_number_value or None,
                final_active,
            ]
            if col_vehicle_id_ok and vehicle_id is not None:
                insert_cols.append("vehicle_id")
                insert_vals.append(vehicle_id)
            placeholders = ", ".join(["?"] * len(insert_cols))
            sql_insert = (
                f"INSERT INTO technicians ({', '.join(insert_cols)}) "
                f"VALUES ({placeholders})"
            )
            connection.execute(sql_insert, insert_vals)
            technician_row = connection.execute(
                "SELECT id FROM technicians WHERE employee_code = ?",
                (new_employee_code,),
            ).fetchone()
            technician_id = technician_row["id"] if is_postgres() else technician_row[0]
            created_count += 1
        else:
            existing_vehicle_id = None
            existing_active = None
            if col_vehicle_id_ok:
                try:
                    existing_row = connection.execute(
                        "SELECT vehicle_id, is_active FROM technicians WHERE id = ?",
                        (technician_id,),
                    ).fetchone()
                    if existing_row:
                        existing_vehicle_id = existing_row["vehicle_id"] if is_postgres() else existing_row[0]
                        existing_active = existing_row["is_active"] if is_postgres() else existing_row[1]
                except Exception:
                    try:
                        if is_postgres():
                            connection.execute("ROLLBACK")
                    except Exception:
                        pass
                    existing_row = connection.execute(
                        "SELECT is_active FROM technicians WHERE id = ?",
                        (technician_id,),
                    ).fetchone()
                    if existing_row:
                        existing_active = existing_row["is_active"] if is_postgres() else existing_row[0]
            else:
                existing_row = connection.execute(
                    "SELECT is_active FROM technicians WHERE id = ?",
                    (technician_id,),
                ).fetchone()
                if existing_row:
                    existing_active = existing_row["is_active"] if is_postgres() else existing_row[0]

            final_vehicle_id = vehicle_id if vehicle_id is not None else existing_vehicle_id
            final_active = safe_active if safe_active is not None else existing_active

            set_clauses = [
                "name = COALESCE(NULLIF(?, ''), name)",
                "company_name = COALESCE(NULLIF(?, ''), company_name)",
                "union_name = COALESCE(NULLIF(?, ''), union_name)",
                "supervisor_name = COALESCE(NULLIF(?, ''), supervisor_name)",
                "supervisor_id = COALESCE(?, supervisor_id)",
                "center_name = COALESCE(NULLIF(?, ''), center_name)",
                "region = CASE "
                "WHEN (region IS NULL OR region = '' OR region = '-') "
                "   THEN COALESCE(NULLIF(?, ''), region) "
                "ELSE region "
                "END",
                "phone = COALESCE(NULLIF(?, ''), phone)",
                "commune = COALESCE(NULLIF(?, ''), commune)",
                "team = COALESCE(NULLIF(?, ''), team)",
                "blood_group = COALESCE(?, blood_group)",
                "allergies = COALESCE(NULLIF(?, ''), allergies)",
                "art_provider = COALESCE(NULLIF(?, ''), art_provider)",
                "emergency_number = COALESCE(NULLIF(?, ''), emergency_number)",
                "is_active = ?",
            ]
            params_update = [
                technician_name,
                company_name,
                union_name,
                supervisor_name,
                supervisor_id,
                center_name,
                region_value,
                phone_value,
                commune_value,
                team_value,
                normalized_blood_group,
                allergies_value,
                art_provider_value,
                emergency_number_value,
                final_active,
            ]
            if col_vehicle_id_ok:
                set_clauses.append("vehicle_id = ?")
                params_update.append(final_vehicle_id)
            params_update.append(technician_id)
            sql_update = (
                "UPDATE technicians SET " + ", ".join(set_clauses) + " WHERE id = ?"
            )
            connection.execute(sql_update, params_update)
            updated_count += 1

        if mobile_code:
            existing_mobile = connection.execute(
                """
                SELECT id, technician_id, user_name
                FROM mobile_units
                WHERE mobile_code = ?
                """,
                (mobile_code,),
            ).fetchone()
            if existing_mobile:
                mobile_id = existing_mobile["id"] if is_postgres() else existing_mobile[0]
                existing_tech_id = existing_mobile["technician_id"] if is_postgres() else existing_mobile[1]
                existing_user_name = existing_mobile["user_name"] if is_postgres() else existing_mobile[2]
                if existing_tech_id != technician_id:
                    connection.execute(
                        "UPDATE mobile_units SET technician_id = ? WHERE id = ?",
                        (technician_id, mobile_id),
                    )
                if technician_name and not (existing_user_name or "").strip():
                    connection.execute(
                        "UPDATE mobile_units SET user_name = ? WHERE id = ?",
                        (technician_name.strip(), mobile_id),
                    )
            else:
                connection.execute(
                    """
                    INSERT INTO mobile_units (
                        mobile_code,
                        technician_id,
                        user_name,
                        warehouse_description,
                        warehouse_type,
                        is_enabled,
                        notes
                    ) VALUES (?, ?, ?, ?, 'movil', 1, '')
                    """,
                    (
                        mobile_code,
                        technician_id,
                        technician_name.strip() if technician_name else "",
                        f"Movil {mobile_code}",
                    ),
                )
                created = connection.execute(
                    "SELECT id FROM mobile_units WHERE mobile_code = ?",
                    (mobile_code,),
                ).fetchone()
                mobile_id = created["id"] if is_postgres() else created[0]

            if center_name:
                exists_storage = connection.execute(
                    """
                    SELECT id
                    FROM storage_locations
                    WHERE center_name = ? AND warehouse_code = ?
                    """,
                    (center_name, mobile_code),
                ).fetchone()
                payload = (
                    mobile_id,
                    f"Movil {mobile_code}",
                    "movil",
                    (technician_name or "").strip() or None,
                    1,
                    center_name,
                    mobile_code,
                )
                if exists_storage:
                    storage_id = exists_storage["id"] if is_postgres() else exists_storage[0]
                    connection.execute(
                        """
                        UPDATE storage_locations
                        SET mobile_unit_id = ?,
                            warehouse_name = ?,
                            warehouse_type = ?,
                            user_name = COALESCE(NULLIF(user_name, ''), NULLIF(?, '')),
                            is_enabled = ?
                        WHERE id = ?
                        """,
                        (
                            payload[0],
                            payload[1],
                            payload[2],
                            payload[3],
                            payload[4],
                            storage_id,
                        ),
                    )
                else:
                    connection.execute(
                        """
                        INSERT INTO storage_locations (
                            mobile_unit_id,
                            center_name,
                            warehouse_code,
                            warehouse_name,
                            warehouse_type,
                            user_name,
                            is_enabled
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            mobile_id,
                            center_name,
                            mobile_code,
                            f"Movil {mobile_code}",
                            "movil",
                            (technician_name or "").strip() or None,
                            1,
                        ),
                    )

    connection.commit()
    return {
        "created_count": created_count,
        "updated_count": updated_count,
        "skipped_rows": skipped_rows,
    }


def import_checklist_del_dia(rows):
    import re

    connection = get_db()
    created_count = 0
    updated_count = 0
    skipped_rows = []

    def pick_first(row_data, keys):
        for key in keys:
            value = (row_data.get(key) or "").strip()
            if value:
                return value
        return ""

    def parse_unit_plate(value):
        cleaned = (value or "").strip().upper()
        if not cleaned:
            return "", ""
        match = re.search(r"(?P<unit>\d{1,4})\s*[-–—/]\s*(?P<plate>[A-Z0-9]{5,10})", cleaned)
        if match:
            return match.group("unit").strip(), match.group("plate").strip()
        return "", cleaned

    def normalize_plate(value):
        return (value or "").strip().upper().replace(" ", "")

    def normalize_km(value):
        raw = (value or "").strip()
        if not raw:
            return None
        digits = "".join(ch for ch in raw if ch.isdigit())
        if digits:
            try:
                return int(digits)
            except ValueError:
                return None
        numeric = normalize_float_value(raw)
        return int(numeric) if numeric is not None else None

    unit_keys = [
        "nro_camioneta",
        "nro_de_camioneta",
        "numero_camioneta",
        "numero",
        "unidad",
        "nro_unidad",
    ]
    plate_keys = [
        "patente",
        "plate",
        "dominio",
        "matricula",
    ]
    combined_vehicle_keys = [
        "nro_camioneta_patente",
        "camioneta",
        "vehiculo",
        "unidad_patente",
    ]
    km_keys = [
        "km",
        "kms",
        "kilometros",
        "kilometraje",
        "odometro",
        "odometer",
    ]
    employee_code_keys = [
        "employee_code",
        "codigo_tecnico",
        "cod_tecnico",
        "tecnico_codigo",
        "legajo",
    ]
    technician_name_keys = [
        "name",
        "tecnico",
        "nombre_tecnico",
        "tecnico_nombre",
        "nombre",
    ]
    company_keys = [
        "empresa",
        "company",
        "compania",
        "contratista",
        "proveedor",
    ]

    for index, row in enumerate(rows, start=2):
        unit_number = pick_first(row, unit_keys)
        plate = pick_first(row, plate_keys)
        combined_vehicle = pick_first(row, combined_vehicle_keys)
        if combined_vehicle and (not unit_number or not plate):
            parsed_unit, parsed_plate = parse_unit_plate(combined_vehicle)
            unit_number = unit_number or parsed_unit
            plate = plate or parsed_plate

        unit_number = normalize_unit_number(unit_number)
        plate = normalize_plate(plate)
        if not plate:
            skipped_rows.append(f"Fila {index}: no se detecto patente.")
            continue

        odometer_km = normalize_km(pick_first(row, km_keys))
        employee_code = pick_first(row, employee_code_keys)
        technician_name = pick_first(row, technician_name_keys)
        company_name = pick_first(row, company_keys)

        vehicle_row = connection.execute(
            "SELECT id FROM vehicles WHERE plate = ?",
            (plate,),
        ).fetchone()

        if vehicle_row:
            connection.execute(
                """
                UPDATE vehicles
                SET unit_number = CASE WHEN ? != '' THEN ? ELSE unit_number END,
                    odometer_km = CASE WHEN ? IS NOT NULL THEN ? ELSE odometer_km END,
                    assigned_employee_code = CASE WHEN ? != '' THEN ? ELSE assigned_employee_code END
                WHERE id = ?
                """,
                (
                    unit_number,
                    unit_number,
                    odometer_km,
                    odometer_km,
                    employee_code,
                    employee_code,
                    vehicle_row["id"],
                ),
            )
            updated_count += 1
        else:
            connection.execute(
                """
                INSERT INTO vehicles (
                    plate,
                    brand,
                    model,
                    year,
                    status,
                    unit_number,
                    odometer_km,
                    assigned_employee_code,
                    review_date,
                    insurance_expiry
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plate,
                    "-",
                    "-",
                    None,
                    "activo",
                    unit_number or None,
                    odometer_km,
                    employee_code or None,
                    "",
                    "",
                ),
            )
            created_count += 1

        if company_name:
            technician_row = None
            if employee_code:
                technician_row = connection.execute(
                    "SELECT id FROM technicians WHERE employee_code = ?",
                    (employee_code,),
                ).fetchone()

            if technician_row is None and technician_name:
                matches = connection.execute(
                    "SELECT id FROM technicians WHERE name = ? COLLATE NOCASE",
                    (technician_name,),
                ).fetchall()
                if len(matches) == 1:
                    technician_row = matches[0]
                elif len(matches) > 1:
                    skipped_rows.append(
                        f"Fila {index}: hay mas de un tecnico con nombre '{technician_name}'."
                    )
                    technician_row = None

            if technician_row is not None:
                connection.execute(
                    """
                    UPDATE technicians
                    SET company_name = CASE WHEN ? != '' THEN ? ELSE company_name END
                    WHERE id = ?
                    """,
                    (
                        company_name,
                        company_name,
                        technician_row["id"],
                    ),
                )

    connection.commit()
    return {
        "created_count": created_count,
        "updated_count": updated_count,
        "skipped_rows": skipped_rows,
    }


def import_novedades_diarias(rows):
    import re

    connection = get_db()
    created_count = 0
    updated_count = 0
    skipped_rows = []

    def pick_first(row_data, keys):
        for key in keys:
            value = (row_data.get(key) or "").strip()
            if value:
                return value
        return ""

    def normalize_placeholder(value):
        cleaned_value = (value or "").strip()
        if cleaned_value in {"-", "--", "n/a", "na"}:
            return ""
        return cleaned_value

    def parse_technician_cell(value):
        cleaned_value = " ".join((value or "").strip().split())
        if not cleaned_value:
            return "", ""

        match = re.match(r"^(?P<code>\d+)\s*-\s*(?P<name>.+)$", cleaned_value)
        if match:
            return match.group("code").strip(), match.group("name").strip()

        match = re.match(r"^(?P<code>\d+)\s+(?P<name>.+)$", cleaned_value)
        if match:
            return match.group("code").strip(), match.group("name").strip()

        return "", cleaned_value

    def find_column(header_keys, exact_keys, contains_fragments):
        for key in exact_keys:
            if key in header_keys:
                return key
        for header_key in header_keys:
            for fragment in contains_fragments:
                if fragment in header_key:
                    return header_key
        return None

    employee_code_keys = [
        "employee_code",
        "codigo_tecnico",
        "cod_tecnico",
        "tecnico_codigo",
        "legajo",
        "legajo_tecnico",
        "codigo_empleado",
        "cod_empleado",
    ]
    technician_name_keys = [
        "name",
        "tecnico",
        "nombre_tecnico",
        "tecnico_nombre",
        "nombre",
        "recurso",
        "tecnico_nombre_apellido",
    ]
    supervisor_keys = [
        "supervisor",
        "supervisora",
        "supervisado_por",
        "supervisor_a_cargo",
        "jefe",
        "lider",
        "encargado",
        "coordinador",
        "responsable",
    ]
    center_keys = [
        "centro",
        "centro_de_trabajo",
        "centro_trabajo",
        "centro_operativo",
        "center",
        "base",
        "base_operativa",
        "sede",
        "sucursal",
        "delegacion",
        "ciudad",
        "region",
    ]

    if not rows:
        raise ValueError("El archivo no contiene filas para importar.")

    ordered_keys = list((rows[0] or {}).keys())
    header_keys = set(ordered_keys)
    supervisor_column = find_column(
        header_keys,
        supervisor_keys,
        ["supervis", "jefe", "lider", "encargad", "coordin", "responsab"],
    )
    center_column = find_column(
        header_keys,
        center_keys,
        ["centro", "base", "sede", "sucursal", "deleg", "ciudad"],
    )

    if supervisor_column is None and center_column is None and len(ordered_keys) < 3:
        sample = sorted(header_keys)[:18]
        raise ValueError(
            "No se detectaron columnas de supervisor/centro en NovDiarias. "
            "Encabezados detectados: " + ", ".join(sample)
        )

    employee_code_column = find_column(
        header_keys,
        employee_code_keys,
        ["employee", "empleado", "codigo", "legajo"],
    )
    technician_name_column = find_column(
        header_keys,
        technician_name_keys,
        ["tecnico", "nombre", "recurso"],
    )

    if (supervisor_column is None or center_column is None) and len(ordered_keys) >= 3:
        technician_name_column = technician_name_column or ordered_keys[0]
        supervisor_column = supervisor_column or ordered_keys[1]
        center_column = center_column or ordered_keys[2]

    if supervisor_column is None and center_column is None:
        sample = sorted(header_keys)[:18]
        raise ValueError(
            "No se detectaron columnas de supervisor/centro en NovDiarias. "
            "Encabezados detectados: " + ", ".join(sample)
        )

    for index, row in enumerate(rows, start=2):
        employee_code = (row.get(employee_code_column) or "").strip() if employee_code_column else ""
        technician_name = (row.get(technician_name_column) or "").strip() if technician_name_column else ""

        supervisor_name = normalize_placeholder((row.get(supervisor_column) or "").strip() if supervisor_column else "")
        supervisor_id = ensure_supervisor(supervisor_name) if supervisor_name else None
        center_name = normalize_placeholder((row.get(center_column) or "").strip() if center_column else "")

        parsed_code, parsed_name = parse_technician_cell(technician_name)
        if not employee_code and parsed_code:
            employee_code = parsed_code
        technician_name = parsed_name or technician_name

        if not supervisor_name and not center_name:
            skipped_rows.append(f"Fila {index}: no trae supervisor ni centro.")
            continue

        technician_row = None
        if employee_code:
            technician_row = connection.execute(
                "SELECT id FROM technicians WHERE employee_code = ?",
                (employee_code,),
            ).fetchone()

            if technician_row is None and employee_code.isdigit():
                variants = [f"TEC-{employee_code}", f"tec-{employee_code}", f"TEC{employee_code}", f"tec{employee_code}"]
                for variant in variants:
                    technician_row = connection.execute(
                        "SELECT id FROM technicians WHERE employee_code = ?",
                        (variant,),
                    ).fetchone()
                    if technician_row is not None:
                        break

        if technician_row is None and technician_name:
            technician_name = " ".join(technician_name.split())
            matches = connection.execute(
                "SELECT id FROM technicians WHERE name = ? COLLATE NOCASE",
                (technician_name,),
            ).fetchall()
            if len(matches) == 1:
                technician_row = matches[0]
            elif len(matches) > 1:
                skipped_rows.append(
                    f"Fila {index}: hay mas de un tecnico con nombre '{technician_name}'."
                )
                continue

        if technician_row is None:
            reference = employee_code or technician_name or "sin identificador"
            skipped_rows.append(f"Fila {index}: no se encontro tecnico ({reference}).")
            continue

        connection.execute(
            """
            UPDATE technicians
            SET supervisor_name = CASE WHEN ? != '' THEN ? ELSE supervisor_name END,
                supervisor_id = CASE WHEN ? IS NOT NULL THEN ? ELSE supervisor_id END,
                center_name = CASE WHEN ? != '' THEN ? ELSE center_name END
            WHERE id = ?
            """,
            (
                supervisor_name,
                supervisor_name,
                supervisor_id if supervisor_id is not None else None,
                supervisor_id,
                center_name,
                center_name,
                technician_row["id"],
            ),
        )
        updated_count += 1

    connection.commit()
    return {
        "created_count": created_count,
        "updated_count": updated_count,
        "skipped_rows": skipped_rows,
    }


def import_vehicles(rows):
    import re

    connection = get_db()
    created_count = 0
    updated_count = 0
    skipped_rows = []

    def pick_first(row_data, keys):
        for key in keys:
            value = (row_data.get(key) or "").strip()
            if value:
                return value
        return ""

    def normalize_plate(value):
        return (value or "").strip().upper().replace(" ", "")

    def parse_unit_plate(value):
        cleaned = (value or "").strip().upper()
        if not cleaned:
            return "", ""
        match = re.search(r"(?P<unit>\d{1,4})\s*[-–—/]\s*(?P<plate>[A-Z0-9]{5,10})", cleaned)
        if match:
            return match.group("unit").strip(), match.group("plate").strip()
        return "", cleaned

    def normalize_km(value):
        raw = (value or "").strip()
        if not raw:
            return None
        digits = "".join(ch for ch in raw if ch.isdigit())
        if digits:
            try:
                return int(digits)
            except ValueError:
                return None
        numeric = normalize_float_value(raw)
        return int(numeric) if numeric is not None else None

    unit_keys = [
        "unit_number",
        "nro_camioneta",
        "nro_de_camioneta",
        "numero_camioneta",
        "numero",
        "unidad",
        "nro_unidad",
    ]
    plate_keys = [
        "plate",
        "patente",
        "dominio",
        "matricula",
    ]
    combined_vehicle_keys = [
        "nro_camioneta_patente",
        "camioneta",
        "vehiculo",
        "unidad_patente",
    ]
    brand_keys = [
        "brand",
        "marca",
    ]
    model_keys = [
        "model",
        "modelo",
    ]
    km_keys = [
        "odometer_km",
        "km",
        "kms",
        "kilometros",
        "kilometraje",
        "odometro",
        "odometer",
    ]

    for index, row in enumerate(rows, start=2):
        unit_number = pick_first(row, unit_keys)
        plate = pick_first(row, plate_keys)
        combined_vehicle = pick_first(row, combined_vehicle_keys)
        if combined_vehicle and (not unit_number or not plate):
            parsed_unit, parsed_plate = parse_unit_plate(combined_vehicle)
            unit_number = unit_number or parsed_unit
            plate = plate or parsed_plate

        unit_number = normalize_unit_number(unit_number)
        plate = normalize_plate(plate)
        if not plate:
            skipped_rows.append(f"Fila {index}: falta patente (plate/patente/dominio).")
            continue

        brand = pick_first(row, brand_keys)
        model = pick_first(row, model_keys)
        year = normalize_integer_value(row.get("year"))
        status = (row.get("status") or "activo").strip().lower()
        odometer_km = normalize_km(pick_first(row, km_keys))
        assigned_employee_code = (row.get("assigned_employee_code") or "").strip()
        review_date = (row.get("review_date") or "").strip()
        insurance_expiry = (row.get("insurance_expiry") or "").strip()

        exists = connection.execute(
            "SELECT id FROM vehicles WHERE plate = ?",
            (plate,),
        ).fetchone()

        if exists:
            connection.execute(
                """
                UPDATE vehicles
                SET brand = CASE WHEN ? != '' AND ? != '-' THEN ? ELSE brand END,
                    model = CASE WHEN ? != '' AND ? != '-' THEN ? ELSE model END,
                    year = COALESCE(?, year),
                    status = CASE WHEN ? != '' THEN ? ELSE status END,
                    unit_number = CASE WHEN ? != '' THEN ? ELSE unit_number END,
                    odometer_km = COALESCE(?, odometer_km),
                    assigned_employee_code = CASE WHEN ? != '' THEN ? ELSE assigned_employee_code END,
                    review_date = CASE WHEN ? != '' THEN ? ELSE review_date END,
                    insurance_expiry = CASE WHEN ? != '' THEN ? ELSE insurance_expiry END
                WHERE plate = ?
                """,
                (
                    brand,
                    brand,
                    brand,
                    model,
                    model,
                    model,
                    year,
                    status,
                    status,
                    unit_number,
                    unit_number,
                    odometer_km,
                    assigned_employee_code,
                    assigned_employee_code,
                    review_date,
                    review_date,
                    insurance_expiry,
                    insurance_expiry,
                    plate,
                ),
            )
            updated_count += 1
        else:
            connection.execute(
                """
                INSERT INTO vehicles (
                    plate,
                    brand,
                    model,
                    year,
                    status,
                    unit_number,
                    odometer_km,
                    assigned_employee_code,
                    review_date,
                    insurance_expiry
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plate,
                    brand or "-",
                    model or "-",
                    year,
                    status or "activo",
                    unit_number or None,
                    odometer_km,
                    assigned_employee_code or None,
                    review_date,
                    insurance_expiry,
                ),
            )
            created_count += 1

    connection.commit()
    return {
        "created_count": created_count,
        "updated_count": updated_count,
        "skipped_rows": skipped_rows,
    }


def import_material_stock(rows, *, import_batch_id=None):
    connection = get_db()
    created_materials = 0
    updated_stock_rows = 0
    skipped_rows = []

    if not rows:
        raise ValueError("El archivo no contiene filas para importar stock.")

    material_column = detect_material_column(rows[0].keys())
    mobile_columns = [
        column
        for column in rows[0].keys()
        if column not in {material_column, "total"}
    ]

    if not mobile_columns:
        raise ValueError("No se detectaron columnas de moviles tecnicos en el archivo.")

    mobile_id_map = {}
    for mobile_code in mobile_columns:
        normalized_mobile_code = normalize_mobile_code(mobile_code)
        if not normalized_mobile_code:
            continue
        mobile_id_map[mobile_code] = ensure_mobile_unit(connection, normalized_mobile_code)

    if import_batch_id and mobile_id_map:
        mobile_ids = list(mobile_id_map.values())
        placeholders = ", ".join(["?"] * len(mobile_ids))
        previous_rows = connection.execute(
            f"""
            SELECT material_id, mobile_unit_id, quantity
            FROM material_stock
            WHERE mobile_unit_id IN ({placeholders})
            """,
            mobile_ids,
        ).fetchall()
        if previous_rows:
            connection.executemany(
                """
                INSERT INTO material_stock_import_backups (batch_id, mobile_unit_id, material_id, quantity)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        import_batch_id,
                        row["mobile_unit_id"],
                        row["material_id"],
                        row["quantity"],
                    )
                    for row in previous_rows
                ],
            )

    connection.executemany(
        "DELETE FROM material_stock WHERE mobile_unit_id = ?",
        [(mobile_id,) for mobile_id in mobile_id_map.values()],
    )

    for index, row in enumerate(rows, start=2):
        material_label = (row.get(material_column) or "").strip()
        if not material_label:
            skipped_rows.append(f"Fila {index}: no tiene nombre de material.")
            continue

        material_code, material_name = split_material_label(material_label)
        material_id, was_created = ensure_material(connection, material_code, material_name)
        if was_created:
            created_materials += 1

        for original_mobile_code, mobile_id in mobile_id_map.items():
            quantity = normalize_float_value(row.get(original_mobile_code))
            if quantity is None or quantity <= 0:
                continue

            connection.execute(
                """
                INSERT INTO material_stock (material_id, mobile_unit_id, quantity)
                VALUES (?, ?, ?)
                ON CONFLICT(material_id, mobile_unit_id)
                DO UPDATE SET quantity = excluded.quantity
                """,
                (material_id, mobile_id, quantity),
            )
            updated_stock_rows += 1

    connection.commit()
    return {
        "created_count": created_materials,
        "updated_count": updated_stock_rows,
        "skipped_rows": skipped_rows,
    }


def import_storage_locations(rows):
    connection = get_db()
    created_count = 0
    updated_count = 0
    skipped_rows = []

    for index, row in enumerate(rows, start=2):
        warehouse_code = (row.get("codigo") or "").strip()
        normalized_code = normalize_mobile_code(warehouse_code)
        if normalized_code:
            warehouse_code = normalized_code
        user_name = (row.get("usuario") or "").strip()
        warehouse_name = (row.get("descripcion") or "").strip()
        center_name = (row.get("centro") or "").strip()

        if not warehouse_code or not warehouse_name or not center_name:
            skipped_rows.append(f"Fila {index}: faltan codigo, descripcion o centro.")
            continue

        mobile_unit_id = ensure_mobile_unit(
            connection,
            warehouse_code,
            user_name=user_name,
            warehouse_description=warehouse_name,
            warehouse_type=(row.get("tipo_de_almacen") or "").strip(),
            is_enabled=normalize_yes_no_value(row.get("habilitado")),
            notes="Importado desde ALMACENES.xlsx",
        )

        exists = connection.execute(
            """
            SELECT id
            FROM storage_locations
            WHERE center_name = ? AND warehouse_code = ?
            """,
            (center_name, warehouse_code),
        ).fetchone()

        payload = (
            mobile_unit_id,
            warehouse_name,
            (row.get("tipo_de_almacen") or "").strip(),
            user_name,
            normalize_yes_no_value(row.get("habilitado")),
            center_name,
            warehouse_code,
        )

        if exists:
            connection.execute(
                """
                UPDATE storage_locations
                SET mobile_unit_id = ?, warehouse_name = ?, warehouse_type = ?, user_name = ?, is_enabled = ?
                WHERE center_name = ? AND warehouse_code = ?
                """,
                payload,
            )
            updated_count += 1
        else:
            connection.execute(
                """
                INSERT INTO storage_locations (
                    mobile_unit_id,
                    center_name,
                    warehouse_code,
                    warehouse_name,
                    warehouse_type,
                    user_name,
                    is_enabled
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mobile_unit_id,
                    center_name,
                    warehouse_code,
                    warehouse_name,
                    (row.get("tipo_de_almacen") or "").strip(),
                    user_name,
                    normalize_yes_no_value(row.get("habilitado")),
                ),
            )
            created_count += 1

    connection.commit()
    return {
        "created_count": created_count,
        "updated_count": updated_count,
        "skipped_rows": skipped_rows,
    }


def import_equipment_inventory(rows, *, import_batch_id=None):
    connection = get_db()
    created_count = 0
    updated_count = 0
    skipped_rows = []

    if not rows:
        raise ValueError("El archivo no contiene filas para importar equipos serializados.")

    warehouse_codes = {
        (row.get("codigo_almacen") or "").strip()
        for row in rows
        if (row.get("codigo_almacen") or "").strip() and (row.get("almacen") or "").strip()
    }

    if import_batch_id and warehouse_codes:
        codes = sorted(warehouse_codes)
        placeholders = ", ".join(["?"] * len(codes))
        previous_rows = connection.execute(
            f"""
            SELECT
                storage_location_id,
                mobile_unit_id,
                center_name,
                warehouse_code,
                warehouse_name,
                material_code,
                material_name,
                serial_number
            FROM equipment_inventory
            WHERE warehouse_code IN ({placeholders})
            """,
            codes,
        ).fetchall()
        if previous_rows:
            connection.executemany(
                """
                INSERT INTO equipment_inventory_import_backups (
                    batch_id,
                    storage_location_id,
                    mobile_unit_id,
                    center_name,
                    warehouse_code,
                    warehouse_name,
                    material_code,
                    material_name,
                    serial_number
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        import_batch_id,
                        row["storage_location_id"],
                        row["mobile_unit_id"],
                        row["center_name"],
                        row["warehouse_code"],
                        row["warehouse_name"],
                        row["material_code"],
                        row["material_name"],
                        row["serial_number"],
                    )
                    for row in previous_rows
                ],
            )

    if warehouse_codes:
        connection.executemany(
            "DELETE FROM equipment_inventory WHERE warehouse_code = ?",
            [(warehouse_code,) for warehouse_code in sorted(warehouse_codes)],
        )

    seen_serials = set()
    for index, row in enumerate(rows, start=2):
        center_name = (row.get("centro") or "").strip()
        warehouse_code = (row.get("codigo_almacen") or "").strip()
        warehouse_name = (row.get("almacen") or "").strip()
        material_code = (row.get("codigo_material") or "").strip()
        material_name = (row.get("material") or "").strip()
        serial_number = (row.get("serial") or "").strip()

        if not warehouse_code or not warehouse_name or not material_code or not material_name or not serial_number:
            skipped_rows.append(
                f"Fila {index}: faltan datos clave de almacen, material o serial."
            )
            continue
        if serial_number in seen_serials:
            skipped_rows.append(f"Fila {index}: serial duplicado {serial_number}.")
            continue
        seen_serials.add(serial_number)

        mobile_unit_id = ensure_mobile_unit(
            connection,
            warehouse_code,
            warehouse_description=warehouse_name,
            notes="Detectado desde StockDeEquipos.xlsx",
        )
        storage_location_id = ensure_storage_location(
            connection,
            mobile_unit_id,
            center_name,
            warehouse_code,
            warehouse_name,
        )

        exists = connection.execute(
            "SELECT id FROM equipment_inventory WHERE serial_number = ?",
            (serial_number,),
        ).fetchone()

        payload = (
            storage_location_id,
            mobile_unit_id,
            center_name,
            warehouse_code,
            warehouse_name,
            material_code,
            material_name,
            serial_number,
        )

        if exists:
            connection.execute(
                """
                UPDATE equipment_inventory
                SET storage_location_id = ?, mobile_unit_id = ?, center_name = ?, warehouse_code = ?, warehouse_name = ?,
                    material_code = ?, material_name = ?
                WHERE serial_number = ?
                """,
                payload,
            )
            updated_count += 1
        else:
            connection.execute(
                """
                INSERT INTO equipment_inventory (
                    storage_location_id,
                    mobile_unit_id,
                    center_name,
                    warehouse_code,
                    warehouse_name,
                    material_code,
                    material_name,
                    serial_number
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                payload,
            )
            created_count += 1

    connection.commit()
    return {
        "created_count": created_count,
        "updated_count": updated_count,
        "skipped_rows": skipped_rows,
    }


_SI_STOCK_DELETE_CHUNK = 500


def _chunked(values, size):
    for start in range(0, len(values), size):
        yield values[start: start + size]


def apply_si_stock_snapshot(almacenes, material_rows, equipment_rows, material_catalog):
    """Aplica un snapshot de stock traído del Sistema Integral.

    Reemplaza el import manual de ALMACENES.xlsx + StockMateriales + StockDeEquipos:

      - `almacenes`      -> mobile_units + storage_locations (móviles y depósitos base)
      - `material_rows`  -> material_stock (cantidad = Stock.Libre, agregada por móvil)
      - `equipment_rows` -> equipment_inventory (seriales vigentes)

    El mismo `almacen.codigo` se repite una vez por centro, por eso el móvil se
    identifica por código y el almacén físico por (centro, código).
    """
    connection = get_db()
    skipped = []

    # --- 1) Almacenes -> mobile_units + storage_locations -----------------
    mobile_info = {}
    for row in almacenes or []:
        codigo = normalize_mobile_code(row.get("codigo"))
        if not codigo:
            continue
        info = mobile_info.setdefault(
            codigo,
            {"user_name": None, "description": None, "type": None, "enabled": 0},
        )
        if info["user_name"] is None and not bool(row.get("base")):
            nombre = (row.get("tec_nombre") or "").strip()
            apellido = (row.get("tec_apellido") or "").strip()
            info["user_name"] = " ".join(part for part in (apellido, nombre) if part) or None
        if info["description"] is None:
            info["description"] = empty_as_none(row.get("Descri")) or codigo
        if info["type"] is None:
            info["type"] = "Depósito base" if bool(row.get("base")) else "Técnico"
        if row.get("habilitado"):
            info["enabled"] = 1

    mobile_by_code = {}
    for codigo, info in mobile_info.items():
        mobile_by_code[codigo] = ensure_mobile_unit(
            connection,
            codigo,
            user_name=info["user_name"],
            warehouse_description=info["description"],
            warehouse_type=info["type"],
            is_enabled=info["enabled"],
            notes="Sincronizado desde el Sistema Integral",
        )

    almacen_index = {}
    for row in almacenes or []:
        almacen_id = row.get("id")
        codigo = normalize_mobile_code(row.get("codigo"))
        if almacen_id is None or not codigo:
            continue
        mobile_unit_id = mobile_by_code.get(codigo)
        if not mobile_unit_id:
            continue
        center_name = empty_as_none(row.get("centro_nombre")) or "Sin centro"
        warehouse_name = empty_as_none(row.get("Descri")) or codigo
        storage_location_id = ensure_storage_location(
            connection, mobile_unit_id, center_name, codigo, warehouse_name
        )
        almacen_index[int(almacen_id)] = {
            "mobile_unit_id": mobile_unit_id,
            "storage_location_id": storage_location_id,
            "warehouse_code": codigo,
            "warehouse_name": warehouse_name,
            "center_name": center_name,
        }

    # --- 2) Materiales (nombre único, igual criterio que el import manual) --
    existing_materials = {
        row["material_name"]: row["id"]
        for row in connection.execute("SELECT id, material_name FROM materials").fetchall()
    }

    def resolve_material(si_material_id):
        code = str(si_material_id)
        name = (material_catalog.get(si_material_id) or "").strip() or f"Material {code}"
        material_id = existing_materials.get(name)
        if material_id is None:
            material_id, _ = ensure_material(connection, code, name)
            existing_materials[name] = material_id
        return material_id, code, name

    # --- 3) Stock de materiales -> material_stock -------------------------
    aggregated_stock = {}
    for row in material_rows or []:
        almacen = almacen_index.get(int(row.get("Almacen") or 0))
        if not almacen:
            skipped.append("Fila de stock con almacén inexistente")
            continue
        try:
            quantity = float(row.get("Libre") or 0)
        except (TypeError, ValueError):
            continue
        if quantity <= 0:
            continue
        material_id, _, _ = resolve_material(int(row.get("Material")))
        key = (material_id, almacen["mobile_unit_id"])
        aggregated_stock[key] = aggregated_stock.get(key, 0.0) + quantity

    mobile_unit_ids = sorted({value for value in mobile_by_code.values() if value})
    for chunk in _chunked(mobile_unit_ids, _SI_STOCK_DELETE_CHUNK):
        placeholders = ", ".join(["?"] * len(chunk))
        connection.execute(
            f"DELETE FROM material_stock WHERE mobile_unit_id IN ({placeholders})",
            tuple(chunk),
        )

    stock_payload = [
        (material_id, mobile_unit_id, quantity)
        for (material_id, mobile_unit_id), quantity in aggregated_stock.items()
    ]
    for chunk in _chunked(stock_payload, _SI_STOCK_DELETE_CHUNK):
        connection.executemany(
            """
            INSERT INTO material_stock (material_id, mobile_unit_id, quantity)
            VALUES (?, ?, ?)
            ON CONFLICT(material_id, mobile_unit_id) DO UPDATE SET quantity = excluded.quantity
            """,
            chunk,
        )

    # --- 4) Equipos serializados -> equipment_inventory -------------------
    serial_payload = []
    seen_serials = set()
    for row in equipment_rows or []:
        almacen = almacen_index.get(int(row.get("Almacen") or 0))
        if not almacen:
            skipped.append("Equipo con almacén inexistente")
            continue
        serial_number = (row.get("serial") or "").strip()
        if not serial_number or serial_number in seen_serials:
            continue
        seen_serials.add(serial_number)
        _, material_code, material_name = resolve_material(int(row.get("material")))
        serial_payload.append(
            (
                almacen["storage_location_id"],
                almacen["mobile_unit_id"],
                almacen["center_name"],
                almacen["warehouse_code"],
                almacen["warehouse_name"],
                material_code,
                material_name,
                serial_number,
            )
        )

    warehouse_codes = sorted({value["warehouse_code"] for value in almacen_index.values()})
    for chunk in _chunked(warehouse_codes, _SI_STOCK_DELETE_CHUNK):
        placeholders = ", ".join(["?"] * len(chunk))
        connection.execute(
            f"DELETE FROM equipment_inventory WHERE warehouse_code IN ({placeholders})",
            tuple(chunk),
        )

    for chunk in _chunked(serial_payload, _SI_STOCK_DELETE_CHUNK):
        connection.executemany(
            """
            INSERT INTO equipment_inventory (
                storage_location_id, mobile_unit_id, center_name, warehouse_code,
                warehouse_name, material_code, material_name, serial_number
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(serial_number) DO UPDATE SET
                storage_location_id = excluded.storage_location_id,
                mobile_unit_id = excluded.mobile_unit_id,
                center_name = excluded.center_name,
                warehouse_code = excluded.warehouse_code,
                warehouse_name = excluded.warehouse_name,
                material_code = excluded.material_code,
                material_name = excluded.material_name
            """,
            chunk,
        )

    connection.commit()
    return {
        "mobile_units": len(mobile_by_code),
        "storage_locations": len(almacen_index),
        "material_stock_rows": len(stock_payload),
        "equipment_rows": len(serial_payload),
        "skipped_rows": skipped[:5],
        "skipped_count": len(skipped),
    }


def create_import_batch(
    import_type,
    import_label,
    *,
    filename=None,
    file_sha256=None,
    uploaded_by_user=None,
    row_count=0,
    can_rollback=0,
    scope=None,
):
    safe_type = (import_type or "").strip()
    safe_label = (import_label or "").strip()
    if not safe_type or not safe_label:
        raise ValueError("Tipo de importación inválido.")

    uploaded_by_user_id = None
    uploaded_by_username = None
    uploaded_by_role = None
    if uploaded_by_user:
        uploaded_by_user_id = uploaded_by_user.get("id")
        uploaded_by_username = uploaded_by_user.get("username")
        uploaded_by_role = uploaded_by_user.get("role")

    scope_json = json.dumps(scope or {}, ensure_ascii=False) if scope is not None else None

    connection = get_db()
    if is_postgres():
        row = connection.execute(
            """
            INSERT INTO import_batches (
                status,
                import_type,
                import_label,
                filename,
                file_sha256,
                uploaded_by_user_id,
                uploaded_by_username,
                uploaded_by_role,
                row_count,
                can_rollback,
                scope_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                "running",
                safe_type,
                safe_label,
                filename,
                file_sha256,
                uploaded_by_user_id,
                uploaded_by_username,
                uploaded_by_role,
                int(row_count or 0),
                1 if can_rollback else 0,
                scope_json,
            ),
        ).fetchone()
        batch_id = row["id"] if isinstance(row, dict) else row[0]
    else:
        cursor = connection.execute(
            """
            INSERT INTO import_batches (
                status,
                import_type,
                import_label,
                filename,
                file_sha256,
                uploaded_by_user_id,
                uploaded_by_username,
                uploaded_by_role,
                row_count,
                can_rollback,
                scope_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "running",
                safe_type,
                safe_label,
                filename,
                file_sha256,
                uploaded_by_user_id,
                uploaded_by_username,
                uploaded_by_role,
                int(row_count or 0),
                1 if can_rollback else 0,
                scope_json,
            ),
        )
        batch_id = cursor.lastrowid

    connection.commit()
    return batch_id


def finalize_import_batch(
    batch_id,
    *,
    status="completed",
    created_count=0,
    updated_count=0,
    skipped_rows=None,
    error_message=None,
):
    connection = get_db()
    skipped_json = None
    if skipped_rows is not None:
        skipped_json = json.dumps(list(skipped_rows or []), ensure_ascii=False)

    connection.execute(
        """
        UPDATE import_batches
        SET status = ?,
            created_count = ?,
            updated_count = ?,
            skipped_rows_json = COALESCE(?, skipped_rows_json),
            error_message = ?
        WHERE id = ?
        """,
        (
            (status or "completed").strip(),
            int(created_count or 0),
            int(updated_count or 0),
            skipped_json,
            (error_message or None),
            int(batch_id),
        ),
    )
    connection.commit()


def fetch_import_batches(limit=50):
    connection = get_db()
    rows = connection.execute(
        """
        SELECT *
        FROM import_batches
        ORDER BY id DESC
        LIMIT ?
        """,
        (int(limit or 50),),
    ).fetchall()
    return [dict(row) for row in rows]


def fetch_import_batch_by_id(batch_id):
    row = get_db().execute(
        "SELECT * FROM import_batches WHERE id = ?",
        (int(batch_id),),
    ).fetchone()
    return dict(row) if row else None


def rollback_import_batch(batch_id, actor_user_id):
    connection = get_db()
    batch = fetch_import_batch_by_id(batch_id)
    if not batch:
        raise ValueError("Importación no encontrada.")
    if not batch.get("can_rollback"):
        raise ValueError("Esta importación no admite reversión.")
    if batch.get("rolled_back_at"):
        raise ValueError("Esta importación ya fue revertida.")
    if (batch.get("status") or "").strip().lower() != "completed":
        raise ValueError("Solo se pueden revertir importaciones completadas.")

    scope = {}
    raw_scope = batch.get("scope_json")
    if raw_scope:
        try:
            parsed = json.loads(raw_scope)
            scope = parsed if isinstance(parsed, dict) else {}
        except Exception:
            scope = {}

    now_value = datetime.utcnow().replace(microsecond=0).isoformat()
    import_type = (batch.get("import_type") or "").strip()

    if import_type == "material_stock":
        mobile_unit_ids = scope.get("mobile_unit_ids") or []
        mobile_codes = scope.get("mobile_codes") or []
        if not mobile_unit_ids and mobile_codes:
            resolved_ids = []
            for raw_code in mobile_codes:
                normalized_code = normalize_mobile_code(raw_code)
                if not normalized_code:
                    continue
                row = connection.execute(
                    "SELECT id FROM mobile_units WHERE mobile_code = ?",
                    (normalized_code,),
                ).fetchone()
                if row:
                    resolved_ids.append(row["id"] if isinstance(row, dict) else row[0])
            mobile_unit_ids = resolved_ids
        if not mobile_unit_ids:
            rows = connection.execute(
                """
                SELECT DISTINCT mobile_unit_id
                FROM material_stock_import_backups
                WHERE batch_id = ?
                """,
                (int(batch_id),),
            ).fetchall()
            mobile_unit_ids = [row["mobile_unit_id"] for row in rows]

        if mobile_unit_ids:
            placeholders = ", ".join(["?"] * len(mobile_unit_ids))
            connection.execute(
                f"DELETE FROM material_stock WHERE mobile_unit_id IN ({placeholders})",
                list(mobile_unit_ids),
            )

        backup_rows = connection.execute(
            """
            SELECT material_id, mobile_unit_id, quantity
            FROM material_stock_import_backups
            WHERE batch_id = ?
            """,
            (int(batch_id),),
        ).fetchall()
        if backup_rows:
            connection.executemany(
                """
                INSERT INTO material_stock (material_id, mobile_unit_id, quantity)
                VALUES (?, ?, ?)
                ON CONFLICT(material_id, mobile_unit_id)
                DO UPDATE SET quantity = excluded.quantity
                """,
                [
                    (
                        row["material_id"],
                        row["mobile_unit_id"],
                        row["quantity"],
                    )
                    for row in backup_rows
                ],
            )

    elif import_type == "equipment_inventory":
        warehouse_codes = scope.get("warehouse_codes") or []
        if warehouse_codes:
            placeholders = ", ".join(["?"] * len(warehouse_codes))
            connection.execute(
                f"DELETE FROM equipment_inventory WHERE warehouse_code IN ({placeholders})",
                list(warehouse_codes),
            )

        backup_rows = connection.execute(
            """
            SELECT
                storage_location_id,
                mobile_unit_id,
                center_name,
                warehouse_code,
                warehouse_name,
                material_code,
                material_name,
                serial_number
            FROM equipment_inventory_import_backups
            WHERE batch_id = ?
            """,
            (int(batch_id),),
        ).fetchall()
        if backup_rows:
            serials = [row["serial_number"] for row in backup_rows if row.get("serial_number")]
            if serials:
                placeholders = ", ".join(["?"] * len(serials))
                connection.execute(
                    f"DELETE FROM equipment_inventory WHERE serial_number IN ({placeholders})",
                    serials,
                )
            connection.executemany(
                """
                INSERT INTO equipment_inventory (
                    storage_location_id,
                    mobile_unit_id,
                    center_name,
                    warehouse_code,
                    warehouse_name,
                    material_code,
                    material_name,
                    serial_number
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(serial_number)
                DO UPDATE SET
                    storage_location_id = excluded.storage_location_id,
                    mobile_unit_id = excluded.mobile_unit_id,
                    center_name = excluded.center_name,
                    warehouse_code = excluded.warehouse_code,
                    warehouse_name = excluded.warehouse_name,
                    material_code = excluded.material_code,
                    material_name = excluded.material_name
                """,
                [
                    (
                        row["storage_location_id"],
                        row["mobile_unit_id"],
                        row["center_name"],
                        row["warehouse_code"],
                        row["warehouse_name"],
                        row["material_code"],
                        row["material_name"],
                        row["serial_number"],
                    )
                    for row in backup_rows
                ],
            )
    else:
        raise ValueError("Tipo de importación no soportado para reversión.")

    connection.execute(
        """
        UPDATE import_batches
        SET status = ?,
            rolled_back_at = ?,
            rolled_back_by_user_id = ?
        WHERE id = ?
        """,
        ("rolled_back", now_value, int(actor_user_id), int(batch_id)),
    )
    connection.commit()


def detect_material_column(fieldnames):
    for candidate in ("material", "material_name"):
        if candidate in fieldnames:
            return candidate
    return next(iter(fieldnames))


def detect_tool_matches(source_names):
    normalized_sources = [normalize_text_value(name) for name in source_names if name]
    matches = {}

    for item_key, rule in TOOL_MATCH_RULES.items():
        matched_name = find_first_keyword_match(normalized_sources, rule["keywords"])
        if matched_name:
            matches[item_key] = {
                "label": rule["label"],
                "status": "detected",
                "matched_name": matched_name,
            }
        else:
            matches[item_key] = {
                "label": rule["label"],
                "status": "missing",
                "matched_name": None,
            }

    matches["orden_kit"] = {
        "label": "Maletin ordenado y completo",
        "status": "manual_review",
        "matched_name": None,
    }
    return matches


def build_mobile_audit_alerts(mobile, summary, tool_matches):
    alerts = []

    critical_tools = ("cortadora", "medidor")
    missing_critical_tools = [
        tool_matches[item_key]["label"]
        for item_key in critical_tools
        if tool_matches.get(item_key, {}).get("status") == "missing"
    ]

    if missing_critical_tools:
        alerts.append(
            {
                "severity": "critical",
                "title": "Herramientas criticas sin evidencia",
                "detail": "No se detectaron: " + ", ".join(missing_critical_tools) + ".",
            }
        )

    if summary["equipment_count"] == 0:
        alerts.append(
            {
                "severity": "warning",
                "title": "Sin equipos serializados",
                "detail": "El movil no tiene equipos serializados cargados en la base.",
            }
        )

    if summary["stock_item_count"] == 0:
        alerts.append(
            {
                "severity": "warning",
                "title": "Sin stock cargado",
                "detail": "No hay materiales o herramientas asociadas al movil en inventario.",
            }
        )
    elif summary["stock_units_count"] < 5:
        alerts.append(
            {
                "severity": "warning",
                "title": "Stock muy bajo",
                "detail": "El movil tiene pocas unidades cargadas y conviene revisar su kit antes de auditar.",
            }
        )

    if not mobile.get("technician_id"):
        alerts.append(
            {
                "severity": "info",
                "title": "Movil sin tecnico vinculado",
                "detail": "La auditoria puede guardarse igual, pero conviene relacionar el movil a un tecnico estable.",
            }
        )

    if not alerts:
        alerts.append(
            {
                "severity": "ok",
                "title": "Contexto operativo consistente",
                "detail": "Se detecta evidencia base para auditar herramientas del movil.",
            }
        )

    return alerts


def find_first_keyword_match(normalized_sources, keywords):
    for source in normalized_sources:
        for keyword in keywords:
            if normalize_text_value(keyword) in source:
                return source
    return None


def normalize_text_value(value):
    normalized = (value or "").strip().lower()
    replacements = (
        ("á", "a"),
        ("é", "e"),
        ("í", "i"),
        ("ó", "o"),
        ("ú", "u"),
        ("ñ", "n"),
    )
    for original, replacement in replacements:
        normalized = normalized.replace(original, replacement)
    return normalized


def get_mobile_unit_id_by_code(mobile_code):
    if not mobile_code:
        return None
    row = get_db().execute(
        "SELECT id FROM mobile_units WHERE mobile_code = ?",
        (mobile_code,),
    ).fetchone()
    if not row:
        return None
    return row["id"] if is_postgres() else row[0]


def ensure_mobile_unit(
    connection,
    mobile_code,
    user_name=None,
    warehouse_description=None,
    warehouse_type=None,
    is_enabled=None,
    notes=None,
):
    existing_row = connection.execute(
        "SELECT id FROM mobile_units WHERE mobile_code = ?",
        (mobile_code,),
    ).fetchone()
    if existing_row:
        connection.execute(
            """
            UPDATE mobile_units
            SET
                user_name = COALESCE(?, user_name),
                warehouse_description = COALESCE(?, warehouse_description),
                warehouse_type = COALESCE(?, warehouse_type),
                is_enabled = COALESCE(?, is_enabled),
                notes = COALESCE(?, notes)
            WHERE id = ?
            """,
            (
                empty_as_none(user_name),
                empty_as_none(warehouse_description),
                empty_as_none(warehouse_type),
                is_enabled,
                empty_as_none(notes),
                existing_row["id"] if is_postgres() else existing_row[0],
            ),
        )
        return existing_row["id"] if is_postgres() else existing_row[0]

    insert_sql = """
        INSERT INTO mobile_units (
            mobile_code,
            user_name,
            warehouse_description,
            warehouse_type,
            is_enabled,
            notes
        ) VALUES (?, ?, ?, ?, ?, ?)
        """
    insert_params = (
        mobile_code,
        empty_as_none(user_name),
        empty_as_none(warehouse_description),
        empty_as_none(warehouse_type),
        1 if is_enabled is None else is_enabled,
        empty_as_none(notes) or "Codigo de movil tecnico importado",
    )
    if is_postgres():
        cursor = connection.execute(insert_sql + " RETURNING id", insert_params)
        row = cursor.fetchone()
        if not row:
            return None
        return row["id"] if isinstance(row, dict) else row[0]
    cursor = connection.execute(insert_sql, insert_params)
    return cursor.lastrowid


def ensure_storage_location(connection, mobile_unit_id, center_name, warehouse_code, warehouse_name):
    existing_row = connection.execute(
        """
        SELECT id
        FROM storage_locations
        WHERE center_name = ? AND warehouse_code = ?
        """,
        (center_name, warehouse_code),
    ).fetchone()
    if existing_row:
        connection.execute(
            """
            UPDATE storage_locations
            SET mobile_unit_id = ?, warehouse_name = COALESCE(?, warehouse_name)
            WHERE id = ?
            """,
            (mobile_unit_id, empty_as_none(warehouse_name), existing_row["id"] if is_postgres() else existing_row[0]),
        )
        return existing_row["id"] if is_postgres() else existing_row[0]

    insert_sql = """
        INSERT INTO storage_locations (
            mobile_unit_id,
            center_name,
            warehouse_code,
            warehouse_name,
            is_enabled
        ) VALUES (?, ?, ?, ?, 1)
        """
    insert_params = (mobile_unit_id, center_name or "Sin centro", warehouse_code, warehouse_name or warehouse_code)
    if is_postgres():
        cursor = connection.execute(insert_sql + " RETURNING id", insert_params)
        row = cursor.fetchone()
        if not row:
            return None
        return row["id"] if isinstance(row, dict) else row[0]
    cursor = connection.execute(insert_sql, insert_params)
    return cursor.lastrowid


def ensure_material(connection, material_code, material_name):
    existing_row = connection.execute(
        "SELECT id FROM materials WHERE material_name = ?",
        (material_name,),
    ).fetchone()
    if existing_row:
        connection.execute(
            "UPDATE materials SET material_code = COALESCE(?, material_code) WHERE id = ?",
            (material_code, existing_row["id"] if is_postgres() else existing_row[0]),
        )
        return (existing_row["id"] if is_postgres() else existing_row[0]), False

    insert_sql = "INSERT INTO materials (material_code, material_name) VALUES (?, ?)"
    insert_params = (material_code, material_name)
    if is_postgres():
        cursor = connection.execute(insert_sql + " RETURNING id", insert_params)
        row = cursor.fetchone()
        if not row:
            return None, True
        return (row["id"] if isinstance(row, dict) else row[0]), True
    cursor = connection.execute(insert_sql, insert_params)
    return cursor.lastrowid, True


def split_material_label(material_label):
    cleaned_label = material_label.strip()
    if cleaned_label.startswith("[") and "]" in cleaned_label:
        material_code, material_name = cleaned_label[1:].split("]", 1)
        return material_code.strip(), material_name.strip()
    return None, cleaned_label


def normalize_mobile_code(value):
    cleaned_value = (value or "").strip()
    if cleaned_value.lower() == "total":
        return None
    if cleaned_value and all(ch.isdigit() or ch in {".", ","} for ch in cleaned_value) and (
        "." in cleaned_value or "," in cleaned_value
    ):
        numeric_value = normalize_float_value(cleaned_value)
        if numeric_value is not None and float(numeric_value).is_integer():
            return str(int(numeric_value))
    return cleaned_value


def normalize_active_value(value):
    normalized = (value or "1").strip().lower()
    return 0 if normalized in {"0", "false", "no", "inactivo"} else 1


def normalize_integer_value(value):
    cleaned_value = (value or "").strip()
    if not cleaned_value:
        return None
    try:
        return int(cleaned_value)
    except ValueError:
        return None


def normalize_float_value(value):
    cleaned_value = (value or "").strip().replace(",", ".")
    if not cleaned_value:
        return None
    try:
        return float(cleaned_value)
    except ValueError:
        return None


def normalize_unit_number(value):
    """Normaliza el numero de unidad a entero en texto ('142.0' -> '142')."""
    raw = str(value if value is not None else "").strip()
    if not raw:
        return ""
    numeric = normalize_float_value(raw)
    if numeric is not None and float(numeric).is_integer():
        return str(int(numeric))
    return raw


def normalize_yes_no_value(value):
    normalized = (value or "").strip().lower()
    if normalized in {"si", "sí", "1", "true", "activo", "habilitado"}:
        return 1
    if normalized in {"no", "0", "false", "inactivo", "deshabilitado"}:
        return 0
    return 1


def empty_as_none(value):
    cleaned_value = (value or "").strip()
    return cleaned_value or None


def fetch_distinct_supervisors():
    rows = get_db().execute(
        """
        SELECT DISTINCT COALESCE(supervisor_name, '') AS supervisor_name
        FROM technicians
        WHERE COALESCE(supervisor_name, '') != ''
        ORDER BY supervisor_name ASC
        """
    ).fetchall()
    return [row["supervisor_name"] for row in rows]


def fetch_distinct_centers():
    rows = get_db().execute(
        """
        SELECT DISTINCT COALESCE(center_name, '') AS center_name
        FROM technicians
        WHERE COALESCE(center_name, '') != ''
        ORDER BY center_name ASC
        """
    ).fetchall()
    return [row["center_name"] for row in rows]


def fetch_distinct_regions():
    rows = get_db().execute(
        """
        SELECT DISTINCT COALESCE(region, '') AS region
        FROM technicians
        WHERE COALESCE(region, '') != ''
        ORDER BY region ASC
        """
    ).fetchall()
    return [row["region"] for row in rows]


def fetch_distinct_companies():
    rows = get_db().execute(
        """
        SELECT DISTINCT COALESCE(company_name, '') AS company_name
        FROM technicians
        WHERE COALESCE(company_name, '') != ''
        ORDER BY company_name ASC
        """
    ).fetchall()
    return [row["company_name"] for row in rows]


def _build_technician_list_where_and_params(
    filters,
    supervisor_scope_names=None,
):
    filters = filters or {}
    where_clauses = ["1=1"]
    params = []

    q = (filters.get("q") or "").strip()
    region = (filters.get("region") or "").strip()
    supervisor = (filters.get("supervisor") or "").strip()
    center = (filters.get("center") or "").strip()
    company = (filters.get("company") or "").strip()
    is_active_raw = filters.get("is_active")

    if is_active_raw is not None and str(is_active_raw) != "":
        try:
            active_val = int(is_active_raw)
            where_clauses.append("technicians.is_active = ?")
            params.append(active_val)
        except (TypeError, ValueError):
            pass

    if q:
        like_value = f"%{q}%"
        if is_postgres():
            where_clauses.append(
                "(technicians.name ILIKE ? OR technicians.employee_code ILIKE ? OR technicians.phone ILIKE ? OR technicians.commune ILIKE ? OR technicians.team ILIKE ?)"
            )
        else:
            where_clauses.append(
                "(LOWER(technicians.name) LIKE ? OR LOWER(technicians.employee_code) LIKE ? OR LOWER(COALESCE(technicians.phone, '')) LIKE ? OR LOWER(COALESCE(technicians.commune, '')) LIKE ? OR LOWER(COALESCE(technicians.team, '')) LIKE ?)"
            )
        params.append(like_value)
        params.append(like_value)
        params.append(like_value)
        params.append(like_value)
        params.append(like_value)

    if region:
        if is_postgres():
            where_clauses.append("technicians.region ILIKE ?")
            params.append(region)
        else:
            where_clauses.append("LOWER(technicians.region) = ?")
            params.append(region.lower())

    if supervisor:
        if is_postgres():
            where_clauses.append("technicians.supervisor_name ILIKE ?")
            params.append(supervisor)
        else:
            where_clauses.append("LOWER(COALESCE(technicians.supervisor_name, '')) = ?")
            params.append(supervisor.lower())

    if center:
        if is_postgres():
            where_clauses.append("technicians.center_name ILIKE ?")
            params.append(center)
        else:
            where_clauses.append("LOWER(COALESCE(technicians.center_name, '')) = ?")
            params.append(center.lower())

    if company:
        if is_postgres():
            where_clauses.append("technicians.company_name ILIKE ?")
            params.append(company)
        else:
            where_clauses.append("LOWER(COALESCE(technicians.company_name, '')) = ?")
            params.append(company.lower())

    if supervisor_scope_names is not None:
        normalized = normalize_supervisor_scope_names(supervisor_scope_names)
        if not normalized:
            where_clauses.append("1 = 0")
        else:
            placeholders = ", ".join(["?"] * len(normalized))
            if is_postgres():
                where_clauses.append(
                    f"UPPER(TRIM(COALESCE(technicians.supervisor_name, ''))) IN ({placeholders})"
                )
            else:
                where_clauses.append(
                    f"UPPER(TRIM(COALESCE(technicians.supervisor_name, ''))) IN ({placeholders})"
                )
            params.extend([s.upper().strip() for s in normalized])

    where_sql = "WHERE " + " AND ".join(where_clauses)
    return where_sql, list(params)


_TECHNICIAN_SORT_WHITELIST = {
    "name": "technicians.name",
    "employee_code": "technicians.employee_code",
    "region": "technicians.region",
    "supervisor_name": "technicians.supervisor_name",
    "center_name": "technicians.center_name",
    "company_name": "technicians.company_name",
    "audits_count": "audits_count",
    "audit_approval_rate": "audit_approval_rate",
    "audit_avg_score": "audit_avg_score",
    "audit_critical_count": "audit_critical_count",
    "qc_count": "qc_count",
    "qc_approval_rate": "qc_approval_rate",
    "qc_avg_score": "qc_avg_score",
    "service_count": "service_count",
    "avg_nps": "avg_nps",
    "last_activity": "last_activity_expr",
    "is_active": "technicians.is_active",
}


def _build_technician_sort_order(sort_by, sort_dir):
    normalized_by = str(sort_by or "").strip().lower() or "name"
    normalized_dir = str(sort_dir or "").strip().lower()
    asc = normalized_dir != "desc"
    col_sql = _TECHNICIAN_SORT_WHITELIST.get(normalized_by, "technicians.name")
    dir_sql = "ASC" if asc else "DESC"
    tiebreaker = "technicians.is_active DESC, technicians.name ASC"
    return f"ORDER BY {col_sql} {dir_sql}, {tiebreaker}"


def fetch_technician_list_summary(
    filters=None,
    auditor_user_id=None,
    supervisor_scope_names=None,
    sort_by=None,
    sort_dir=None,
    limit=500,
    offset=0,
):
    filters = filters or {}
    where_sql, params = _build_technician_list_where_and_params(
        filters, supervisor_scope_names=supervisor_scope_names
    )

    from_date = (filters.get("from_date") or "").strip()
    to_date = (filters.get("to_date") or "").strip()

    audit_date_from = ""
    audit_date_to = ""
    qc_date_from = ""
    qc_date_to = ""
    service_date_from = ""
    service_date_to = ""
    tnps_date_from = ""
    tnps_date_to = ""
    if from_date:
        audit_date_from = "AND audits.audit_date >= ?"
        qc_date_from = "AND qc_sessions.qc_date >= ?"
        service_date_from = "AND service_sessions.service_date >= ?"
        tnps_date_from = "AND tnps_responses.response_date >= ?"
        params.extend([from_date, from_date, from_date, from_date])
    if to_date:
        audit_date_to = "AND audits.audit_date <= ?"
        qc_date_to = "AND qc_sessions.qc_date <= ?"
        service_date_to = "AND service_sessions.service_date <= ?"
        tnps_date_to = "AND tnps_responses.response_date <= ?"
        params.extend([to_date, to_date, to_date, to_date])

    order_sql = _build_technician_sort_order(sort_by, sort_dir)
    round_expr_audit_approval = _round_sql_expr(
        "100.0 * SUM(CASE WHEN audits.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) / COUNT(*)",
        1,
    )
    round_expr_qc_approval = _round_sql_expr(
        "100.0 * SUM(CASE WHEN qc_sessions.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) / COUNT(*)",
        1,
    )

    rows = get_db().execute(
        f"""
        SELECT
            technicians.id,
            technicians.name,
            technicians.employee_code,
            technicians.region,
            technicians.team,
            technicians.company_name,
            technicians.union_name,
            technicians.supervisor_name,
            technicians.center_name,
            technicians.is_active,
            COALESCE(audit_stats.audits_count, 0) AS audits_count,
            COALESCE(audit_stats.average_score, 0) AS audit_avg_score,
            COALESCE(audit_stats.approval_rate, 0) AS audit_approval_rate,
            COALESCE(audit_stats.critical_count, 0) AS audit_critical_count,
            COALESCE(qc_stats.qc_count, 0) AS qc_count,
            COALESCE(qc_stats.average_score, 0) AS qc_avg_score,
            COALESCE(qc_stats.approval_rate, 0) AS qc_approval_rate,
            COALESCE(service_stats.service_count, 0) AS service_count,
            COALESCE(service_stats.average_score, 0) AS service_avg_score,
            COALESCE(tnps_stats.avg_nps, 0) AS avg_nps,
            COALESCE(tnps_stats.nps_count, 0) AS nps_count,
            COALESCE(audit_stats.last_audit_date, '') AS last_audit_date,
            COALESCE(qc_stats.last_qc_date, '') AS last_qc_date,
            COALESCE(service_stats.last_service_date, '') AS last_service_date,
            GREATEST(
                COALESCE(audit_stats.last_audit_date, ''),
                COALESCE(qc_stats.last_qc_date, ''),
                COALESCE(service_stats.last_service_date, '')
            ) AS last_activity_expr
        FROM technicians
        LEFT JOIN (
            SELECT
                audits.technician_id AS tid,
                COUNT(*) AS audits_count,
                AVG(audits.total_score) AS average_score,
                CASE WHEN COUNT(*) = 0 THEN 0 ELSE
                    {round_expr_audit_approval}
                END AS approval_rate,
                SUM(CASE WHEN audits.result_status = 'Critica' THEN 1 ELSE 0 END) AS critical_count,
                MAX(audits.audit_date) AS last_audit_date
            FROM audits
            WHERE audits.technician_id IS NOT NULL
              AND COALESCE(audits.record_scope, 'oficial') = 'oficial'
            {audit_date_from}
            {audit_date_to}
            GROUP BY audits.technician_id
        ) audit_stats ON audit_stats.tid = technicians.id
        LEFT JOIN (
            SELECT
                qc_sessions.technician_id AS tid,
                COUNT(*) AS qc_count,
                AVG(qc_sessions.total_score) AS average_score,
                CASE WHEN COUNT(*) = 0 THEN 0 ELSE
                    {round_expr_qc_approval}
                END AS approval_rate,
                MAX(qc_sessions.qc_date) AS last_qc_date
            FROM qc_sessions
            WHERE 1=1
              AND COALESCE(qc_sessions.record_scope, 'oficial') = 'oficial'
            {qc_date_from}
            {qc_date_to}
            GROUP BY qc_sessions.technician_id
        ) qc_stats ON qc_stats.tid = technicians.id
        LEFT JOIN (
            SELECT
                service_sessions.technician_id AS tid,
                COUNT(*) AS service_count,
                AVG(service_sessions.total_score) AS average_score,
                MAX(service_sessions.service_date) AS last_service_date
            FROM service_sessions
            WHERE 1=1
              AND COALESCE(service_sessions.record_scope, 'oficial') = 'oficial'
            {service_date_from}
            {service_date_to}
            GROUP BY service_sessions.technician_id
        ) service_stats ON service_stats.tid = technicians.id
        LEFT JOIN (
            SELECT
                tnps_responses.technician_id AS tid,
                AVG(tnps_responses.score) AS avg_nps,
                COUNT(*) AS nps_count
            FROM tnps_responses
            WHERE tnps_responses.technician_id IS NOT NULL
            {tnps_date_from}
            {tnps_date_to}
            GROUP BY tnps_responses.technician_id
        ) tnps_stats ON tnps_stats.tid = technicians.id
        {where_sql}
        {order_sql}
        LIMIT ? OFFSET ?
        """,
        tuple(params + [int(limit), max(0, int(offset or 0))]),
    ).fetchall()

    result = []
    for row in rows:
        r = dict(row)

        ec = (r.get("employee_code") or "")
        ec_clean = str(ec).strip()
        if ec_clean:
            try:
                ec_num = float(ec_clean)
                if ec_num.is_integer():
                    ec_clean = str(int(ec_num))
                else:
                    ec_clean = str(ec_num)
            except (TypeError, ValueError):
                pass
        r["employee_code"] = ec_clean

        r["audits_count"] = int(r.get("audits_count") or 0)
        r["qc_count"] = int(r.get("qc_count") or 0)
        r["service_count"] = int(r.get("service_count") or 0)
        r["nps_count"] = int(r.get("nps_count") or 0)
        r["audit_critical_count"] = int(r.get("audit_critical_count") or 0)

        def _fmt_num(v, decimals=1):
            try:
                f = float(v or 0)
            except (TypeError, ValueError):
                f = 0.0
            r_rounded = round(f, decimals)
            if r_rounded == int(r_rounded):
                return int(r_rounded)
            return r_rounded

        r["audit_avg_score"] = _fmt_num(r.get("audit_avg_score"), 1)
        r["qc_avg_score"] = _fmt_num(r.get("qc_avg_score"), 1)
        r["service_avg_score"] = _fmt_num(r.get("service_avg_score"), 1)
        r["avg_nps"] = _fmt_num(r.get("avg_nps"), 1)
        r["audit_approval_rate"] = _fmt_num(r.get("audit_approval_rate"), 1)
        r["qc_approval_rate"] = _fmt_num(r.get("qc_approval_rate"), 1)
        result.append(r)
    return result


def count_technicians_list(
    filters=None,
    auditor_user_id=None,
    supervisor_scope_names=None,
):
    filters = filters or {}
    where_sql, params = _build_technician_list_where_and_params(
        filters, supervisor_scope_names=supervisor_scope_names
    )
    row = get_db().execute(
        f"""
        SELECT COUNT(*) AS c
        FROM technicians
        {where_sql}
        """,
        tuple(params),
    ).fetchone()
    try:
        return int(dict(row or {}).get("c") or 0)
    except (TypeError, ValueError):
        return 0


def fetch_technician_by_id(technician_id):
    try:
        tid = int(technician_id)
    except (TypeError, ValueError):
        return None
    row = get_db().execute(
        """
        SELECT id, name, employee_code, region, phone, commune, team,
               company_name, union_name, supervisor_name, center_name,
               is_active, blood_group, allergies, art_provider,
               emergency_number, profile_photo_path,
               supervisor_id, user_id, badge_share_token
        FROM technicians
        WHERE id = ?
        """,
        (tid,),
    ).fetchone()
    return dict(row) if row else None


def _fmt_num(v, digits=1):
    try:
        if v is None:
            return 0
        fv = float(v)
    except (TypeError, ValueError):
        return 0
    rounded = round(fv, digits)
    if rounded == int(rounded):
        return int(rounded)
    return rounded


def _build_range_params(filters):
    params = []
    audit_from = audit_to = qc_from = qc_to = service_from = service_to = tnps_from = tnps_to = ""
    from_date = (filters or {}).get("from_date") or ""
    to_date = (filters or {}).get("to_date") or ""
    if from_date:
        audit_from = "AND audits.audit_date >= ?"
        qc_from = "AND qc_sessions.qc_date >= ?"
        service_from = "AND service_sessions.service_date >= ?"
        tnps_from = "AND tnps_responses.response_date >= ?"
        params.extend([from_date, from_date, from_date, from_date])
    if to_date:
        audit_to = "AND audits.audit_date <= ?"
        qc_to = "AND qc_sessions.qc_date <= ?"
        service_to = "AND service_sessions.service_date <= ?"
        tnps_to = "AND tnps_responses.response_date <= ?"
        params.extend([to_date, to_date, to_date, to_date])
    return (audit_from, audit_to, qc_from, qc_to, service_from, service_to, tnps_from, tnps_to), params


def fetch_technician_profile_summary(technician_id, filters=None, auditor_user_id=None):
    try:
        tid = int(technician_id)
    except (TypeError, ValueError):
        return None
    (audit_from, audit_to, qc_from, qc_to, service_from, service_to, tnps_from, tnps_to), range_params = _build_range_params(filters)
    from_date = (filters or {}).get("from_date") or ""
    to_date = (filters or {}).get("to_date") or ""
    n_params = 0
    if from_date:
        n_params += 1
    if to_date:
        n_params += 1
    audit_rp = range_params[:n_params]
    qc_rp = range_params[n_params:2 * n_params]
    service_rp = range_params[2 * n_params:3 * n_params]
    tnps_rp = range_params[3 * n_params:4 * n_params]
    round_expr_avg_audit = _round_sql_expr("AVG(audits.total_score)", 1)
    round_expr_avg_qc = _round_sql_expr("AVG(qc_sessions.total_score)", 1)
    round_expr_avg_service = _round_sql_expr("AVG(service_sessions.total_score)", 1)
    round_expr_avg_tnps = _round_sql_expr("AVG(tnps_responses.score)", 1)

    audit_sql = """
        SELECT
            COUNT(*) AS audits_count,
            {round_expr_avg_audit} AS audit_avg_score,
            SUM(CASE WHEN audits.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS audit_approved,
            SUM(CASE WHEN audits.result_status = 'Critica' THEN 1 ELSE 0 END) AS audit_critical,
            MAX(audits.audit_date) AS last_audit_date,
            MIN(audits.audit_date) AS first_audit_date
        FROM audits
        WHERE audits.technician_id = ?
          AND COALESCE(audits.record_scope, 'oficial') = 'oficial'
        {audit_from}
        {audit_to}
    """.format(
        round_expr_avg_audit=round_expr_avg_audit,
        audit_from=audit_from,
        audit_to=audit_to,
    )
    qc_sql = """
        SELECT
            COUNT(*) AS qc_count,
            {round_expr_avg_qc} AS qc_avg_score,
            SUM(CASE WHEN qc_sessions.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) AS qc_approved,
            MAX(qc_sessions.qc_date) AS last_qc_date,
            MIN(qc_sessions.qc_date) AS first_qc_date
        FROM qc_sessions
        WHERE qc_sessions.technician_id = ?
          AND COALESCE(qc_sessions.record_scope, 'oficial') = 'oficial'
        {qc_from}
        {qc_to}
    """.format(
        round_expr_avg_qc=round_expr_avg_qc,
        qc_from=qc_from,
        qc_to=qc_to,
    )
    service_sql = """
        SELECT
            COUNT(*) AS service_count,
            {round_expr_avg_service} AS service_avg_score,
            MAX(service_sessions.service_date) AS last_service_date,
            MIN(service_sessions.service_date) AS first_service_date
        FROM service_sessions
        WHERE service_sessions.technician_id = ?
          AND COALESCE(service_sessions.record_scope, 'oficial') = 'oficial'
        {service_from}
        {service_to}
    """.format(
        round_expr_avg_service=round_expr_avg_service,
        service_from=service_from,
        service_to=service_to,
    )
    tnps_sql = """
        SELECT
            COUNT(*) AS nps_count,
            {round_expr_avg_tnps} AS avg_nps,
            MIN(tnps_responses.response_date) AS first_tnps_date
        FROM tnps_responses
        WHERE tnps_responses.technician_id = ?
        {tnps_from}
        {tnps_to}
    """.format(
        round_expr_avg_tnps=round_expr_avg_tnps,
        tnps_from=tnps_from,
        tnps_to=tnps_to,
    )
    audit_critical_items_sql = """
        SELECT
            audit_items.item_label AS label,
            COUNT(*) AS cnt
        FROM audits
        JOIN audit_items ON audit_items.audit_id = audits.id
        WHERE audits.technician_id = ?
          AND audits.result_status != 'Borrador'
          AND COALESCE(audits.record_scope, 'oficial') = 'oficial'
          AND audit_items.status = 'no_cumple'
        {audit_from}
        {audit_to}
        GROUP BY audit_items.item_label
        ORDER BY cnt DESC, audit_items.item_label ASC
        LIMIT 5
    """.format(audit_from=audit_from, audit_to=audit_to)
    qc_nc_major_items_sql = """
        SELECT
            qc_items.item_label AS label,
            COUNT(*) AS cnt
        FROM qc_sessions
        JOIN qc_items ON qc_items.qc_session_id = qc_sessions.id
        WHERE qc_sessions.technician_id = ?
          AND COALESCE(qc_sessions.record_scope, 'oficial') = 'oficial'
          AND qc_items.status = 'nc_mayor'
        {qc_from}
        {qc_to}
        GROUP BY qc_items.item_label
        ORDER BY cnt DESC, qc_items.item_label ASC
        LIMIT 5
    """.format(qc_from=qc_from, qc_to=qc_to)

    db = get_db()
    audit_row = db.execute(audit_sql, tuple([tid] + list(audit_rp))).fetchone()
    qc_row = db.execute(qc_sql, tuple([tid] + list(qc_rp))).fetchone()
    service_row = db.execute(service_sql, tuple([tid] + list(service_rp))).fetchone()
    tnps_row = db.execute(tnps_sql, tuple([tid] + list(tnps_rp))).fetchone()
    audit_items_rows = db.execute(audit_critical_items_sql, tuple([tid] + list(audit_rp))).fetchall()
    qc_items_rows = db.execute(qc_nc_major_items_sql, tuple([tid] + list(qc_rp))).fetchall()

    a = dict(audit_row or {})
    q = dict(qc_row or {})
    s = dict(service_row or {})
    t = dict(tnps_row or {})

    audits_count = int(a.get("audits_count") or 0)
    qc_count = int(q.get("qc_count") or 0)
    service_count = int(s.get("service_count") or 0)
    audit_approved = int(a.get("audit_approved") or 0)
    qc_approved = int(q.get("qc_approved") or 0)
    audit_critical = int(a.get("audit_critical") or 0)
    nps_count = int(t.get("nps_count") or 0)

    activity_dates = [
        a.get("last_audit_date") or "",
        q.get("last_qc_date") or "",
        s.get("last_service_date") or "",
    ]
    first_candidates = [
        d for d in [
            a.get("first_audit_date") or "",
            q.get("first_qc_date") or "",
            s.get("first_service_date") or "",
            t.get("first_tnps_date") or "",
        ] if d
    ]
    first_activity = min(first_candidates) if first_candidates else ""
    last_activity = ""
    last_non_empty = [x for x in activity_dates if x]
    if last_non_empty:
        last_activity = max(last_non_empty)

    return {
        "audits_count": audits_count,
        "audit_avg_score": _fmt_num(a.get("audit_avg_score"), 1),
        "audit_approval_rate": _fmt_num((100.0 * audit_approved / audits_count) if audits_count else 0, 1),
        "audit_critical_count": audit_critical,
        "audit_rejected_count": max(0, audits_count - audit_approved - audit_critical),
        "last_audit_date": a.get("last_audit_date") or "",
        "qc_count": qc_count,
        "qc_avg_score": _fmt_num(q.get("qc_avg_score"), 1),
        "qc_approval_rate": _fmt_num((100.0 * qc_approved / qc_count) if qc_count else 0, 1),
        "last_qc_date": q.get("last_qc_date") or "",
        "service_count": service_count,
        "service_avg_score": _fmt_num(s.get("service_avg_score"), 1),
        "last_service_date": s.get("last_service_date") or "",
        "nps_count": nps_count,
        "avg_nps": _fmt_num(t.get("avg_nps"), 1),
        "first_activity": first_activity,
        "last_activity": last_activity,
        "top_audit_no_cumple_items": [
            {"label": r["label"], "count": int(r["cnt"] or 0)}
            for r in audit_items_rows
        ],
        "top_qc_nc_mayor_items": [
            {"label": r["label"], "count": int(r["cnt"] or 0)}
            for r in qc_items_rows
        ],
    }


def fetch_technician_profile_benchmarks(technician_id, filters=None, auditor_user_id=None):
    tech = fetch_technician_by_id(technician_id)
    if not tech:
        return None
    supervisor = (tech.get("supervisor_name") or "").strip()
    center = (tech.get("center_name") or "").strip()
    region = (tech.get("region") or "").strip()
    company = (tech.get("company_name") or "").strip()

    peer_where = "1=1"
    peer_params = []
    scope_hint = "Empresa"
    if supervisor:
        peer_where = "UPPER(TRIM(COALESCE(technicians.supervisor_name, ''))) = UPPER(?)"
        peer_params = [supervisor]
        scope_hint = "Supervisor"
    elif center:
        peer_where = "UPPER(TRIM(COALESCE(technicians.center_name, ''))) = UPPER(?)"
        peer_params = [center]
        scope_hint = "Centro"
    elif region:
        peer_where = "UPPER(TRIM(COALESCE(technicians.region, ''))) = UPPER(?)"
        peer_params = [region]
        scope_hint = "Región"
    elif company:
        peer_where = "UPPER(TRIM(COALESCE(technicians.company_name, ''))) = UPPER(?)"
        peer_params = [company]
        scope_hint = "Empresa"

    (audit_from, audit_to, qc_from, qc_to, service_from, service_to, tnps_from, tnps_to), range_params = _build_range_params(filters)
    from_date = (filters or {}).get("from_date") or ""
    to_date = (filters or {}).get("to_date") or ""
    n_params = 0
    if from_date:
        n_params += 1
    if to_date:
        n_params += 1
    audit_rp = range_params[:n_params]
    qc_rp = range_params[n_params:2 * n_params]
    service_rp = range_params[2 * n_params:3 * n_params]
    tnps_rp = range_params[3 * n_params:4 * n_params]

    db = get_db()
    peers_ids_sql = f"""
        SELECT DISTINCT technicians.id
        FROM technicians
        WHERE {peer_where}
          AND technicians.is_active = 1
    """
    peer_rows = db.execute(peers_ids_sql, tuple(peer_params)).fetchall()
    peer_ids = [r["id"] for r in peer_rows]
    if int(tech["id"]) not in peer_ids:
        peer_ids.append(int(tech["id"]))
    peers_count = len(peer_ids)

    def _avg_over_peers(base_agg_sql, peer_ids, extra_params):
        if not peer_ids:
            return None
        placeholders = ",".join(["?"] * len(peer_ids))
        sql = base_agg_sql.format(peer_ids_where=f"IN ({placeholders})")
        params = list(peer_ids) + list(extra_params)
        row = db.execute(sql, tuple(params)).fetchone()
        return dict(row or {}) if row else {}

    round_expr_bm_audit_avg = _round_sql_expr("AVG(audits.total_score)", 1)
    round_expr_bm_qc_avg = _round_sql_expr("AVG(qc_sessions.total_score)", 1)
    round_expr_bm_service_avg = _round_sql_expr("AVG(service_sessions.total_score)", 1)
    round_expr_bm_tnps_avg = _round_sql_expr("AVG(tnps_responses.score)", 1)

    audit_agg_sql = """
        SELECT
            COUNT(DISTINCT audits.id) AS total_count,
            COUNT(DISTINCT audits.technician_id) AS tech_count,
            {round_expr_bm_audit_avg} AS avg_score,
            1.0 * SUM(CASE WHEN audits.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS approval_rate
        FROM audits
        WHERE audits.technician_id {peer_ids_where}
          AND COALESCE(audits.record_scope, 'oficial') = 'oficial'
        {audit_from}
        {audit_to}
    """.format(
        round_expr_bm_audit_avg=round_expr_bm_audit_avg,
        audit_from=audit_from,
        audit_to=audit_to,
        peer_ids_where="{peer_ids_where}",
    )
    qc_agg_sql = """
        SELECT
            COUNT(DISTINCT qc_sessions.id) AS total_count,
            COUNT(DISTINCT qc_sessions.technician_id) AS tech_count,
            {round_expr_bm_qc_avg} AS avg_score,
            1.0 * SUM(CASE WHEN qc_sessions.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS approval_rate
        FROM qc_sessions
        WHERE qc_sessions.technician_id {peer_ids_where}
          AND COALESCE(qc_sessions.record_scope, 'oficial') = 'oficial'
        {qc_from}
        {qc_to}
    """.format(
        round_expr_bm_qc_avg=round_expr_bm_qc_avg,
        qc_from=qc_from,
        qc_to=qc_to,
        peer_ids_where="{peer_ids_where}",
    )
    service_agg_sql = """
        SELECT
            COUNT(DISTINCT service_sessions.id) AS total_count,
            COUNT(DISTINCT service_sessions.technician_id) AS tech_count,
            {round_expr_bm_service_avg} AS avg_score
        FROM service_sessions
        WHERE service_sessions.technician_id {peer_ids_where}
          AND COALESCE(service_sessions.record_scope, 'oficial') = 'oficial'
        {service_from}
        {service_to}
    """.format(
        round_expr_bm_service_avg=round_expr_bm_service_avg,
        service_from=service_from,
        service_to=service_to,
        peer_ids_where="{peer_ids_where}",
    )
    tnps_agg_sql = """
        SELECT
            COUNT(*) AS total_count,
            {round_expr_bm_tnps_avg} AS avg_score
        FROM tnps_responses
        WHERE tnps_responses.technician_id {peer_ids_where}
        {tnps_from}
        {tnps_to}
    """.format(
        round_expr_bm_tnps_avg=round_expr_bm_tnps_avg,
        tnps_from=tnps_from,
        tnps_to=tnps_to,
        peer_ids_where="{peer_ids_where}",
    )

    a_bm = _avg_over_peers(audit_agg_sql, peer_ids, audit_rp) or {}
    q_bm = _avg_over_peers(qc_agg_sql, peer_ids, qc_rp) or {}
    s_bm = _avg_over_peers(service_agg_sql, peer_ids, service_rp) or {}
    t_bm = _avg_over_peers(tnps_agg_sql, peer_ids, tnps_rp) or {}

    return {
        "scope_hint": scope_hint,
        "scope_value": supervisor or center or region or company or "-",
        "peers_count": peers_count,
        "audit_avg_score": _fmt_num(a_bm.get("avg_score"), 1),
        "audit_approval_rate": _fmt_num(100.0 * float(a_bm.get("approval_rate") or 0), 1),
        "qc_avg_score": _fmt_num(q_bm.get("avg_score"), 1),
        "qc_approval_rate": _fmt_num(100.0 * float(q_bm.get("approval_rate") or 0), 1),
        "service_avg_score": _fmt_num(s_bm.get("avg_score"), 1),
        "avg_nps": _fmt_num(t_bm.get("avg_score"), 1),
    }


def fetch_technician_recent_audits(technician_id, filters=None, limit=8):
    try:
        tid = int(technician_id)
    except (TypeError, ValueError):
        return []
    (audit_from, audit_to, _, _, _, _, _, _), range_params = _build_range_params(filters)
    from_date = (filters or {}).get("from_date") or ""
    to_date = (filters or {}).get("to_date") or ""
    n_params = 0
    if from_date:
        n_params += 1
    if to_date:
        n_params += 1
    audit_rp = range_params[:n_params]

    rows = get_db().execute(
        f"""
        SELECT
            audits.id,
            audits.audit_date,
            audits.result_status,
            audits.total_score,
            audits.technician_display_name,
            audits.auditor_name,
            audits.sa_number,
            audits.location,
            audits.installation_type
        FROM audits
        WHERE audits.technician_id = ?
          AND COALESCE(audits.record_scope, 'oficial') = 'oficial'
        {audit_from}
        {audit_to}
        ORDER BY audits.audit_date DESC, audits.id DESC
        LIMIT ?
        """,
        tuple([tid] + list(audit_rp) + [int(limit)]),
    ).fetchall()
    return [dict(r) for r in rows]


def fetch_technician_recent_qc(technician_id, filters=None, limit=8):
    try:
        tid = int(technician_id)
    except (TypeError, ValueError):
        return []
    (_, _, qc_from, qc_to, _, _, _, _), range_params = _build_range_params(filters)
    from_date = (filters or {}).get("from_date") or ""
    to_date = (filters or {}).get("to_date") or ""
    n_params = 0
    if from_date:
        n_params += 1
    if to_date:
        n_params += 1
    qc_rp = range_params[n_params:2 * n_params]

    rows = get_db().execute(
        f"""
        SELECT
            qc_sessions.id,
            qc_sessions.qc_date,
            qc_sessions.result_status,
            qc_sessions.total_score,
            qc_sessions.installation_type,
            qc_sessions.technician_display_name,
            qc_sessions.auditor_name,
            qc_sessions.sa_number,
            qc_sessions.location
        FROM qc_sessions
        WHERE qc_sessions.technician_id = ?
          AND COALESCE(qc_sessions.record_scope, 'oficial') = 'oficial'
        {qc_from}
        {qc_to}
        ORDER BY qc_sessions.qc_date DESC, qc_sessions.id DESC
        LIMIT ?
        """,
        tuple([tid] + list(qc_rp) + [int(limit)]),
    ).fetchall()
    return [dict(r) for r in rows]


def fetch_technician_recent_service(technician_id, filters=None, limit=8):
    try:
        tid = int(technician_id)
    except (TypeError, ValueError):
        return []
    (_, _, _, _, service_from, service_to, _, _), range_params = _build_range_params(filters)
    from_date = (filters or {}).get("from_date") or ""
    to_date = (filters or {}).get("to_date") or ""
    n_params = 0
    if from_date:
        n_params += 1
    if to_date:
        n_params += 1
    service_rp = range_params[2 * n_params:3 * n_params]

    rows = get_db().execute(
        f"""
        SELECT
            service_sessions.id,
            service_sessions.service_date,
            service_sessions.result_status,
            service_sessions.total_score,
            service_sessions.technician_display_name,
            service_sessions.auditor_name,
            service_sessions.sa_number,
            service_sessions.location,
            service_sessions.optical_delta_dbm,
            service_sessions.record_scope
        FROM service_sessions
        WHERE service_sessions.technician_id = ?
          AND COALESCE(service_sessions.record_scope, 'oficial') = 'oficial'
        {service_from}
        {service_to}
        ORDER BY service_sessions.service_date DESC, service_sessions.id DESC
        LIMIT ?
        """,
        tuple([tid] + list(service_rp) + [int(limit)]),
    ).fetchall()
    return [dict(r) for r in rows]


def _period_key_expr(date_col, granularity="month"):
    normalized = (granularity or "month").strip().lower()
    if normalized == "week":
        if is_postgres():
            return (
                "to_char(date_trunc('week', CASE WHEN " + date_col + " IS NULL OR TRIM(" + date_col + ") = '' THEN NULL ELSE " + date_col + "::date END), 'IYYY-\"W\"IW')"
            )
        return "strftime('%Y-W%W', CASE WHEN COALESCE(" + date_col + ", '') = '' THEN NULL ELSE " + date_col + " END)"
    if is_postgres():
        return (
            "to_char(date_trunc('month', CASE WHEN " + date_col + " IS NULL OR TRIM(" + date_col + ") = '' THEN NULL ELSE " + date_col + "::date END), 'YYYY-MM')"
        )
    return "strftime('%Y-%m', CASE WHEN COALESCE(" + date_col + ", '') = '' THEN NULL ELSE " + date_col + " END)"


def _round_sql_expr(value_expr, ndigits=1):
    try:
        n = int(ndigits)
    except (TypeError, ValueError):
        n = 1
    n_str = str(n)
    if is_postgres():
        return "ROUND((" + value_expr + ")::numeric, " + n_str + ")"
    return "ROUND(" + value_expr + ", " + n_str + ")"


def fetch_technician_monthly_series(technician_id, filters=None, granularity="month", limit=18):
    try:
        tid = int(technician_id)
    except (TypeError, ValueError):
        return []
    (audit_from, audit_to, qc_from, qc_to, service_from, service_to, tnps_from, tnps_to), range_params = _build_range_params(filters)
    from_date = (filters or {}).get("from_date") or ""
    to_date = (filters or {}).get("to_date") or ""
    n_params = 0
    if from_date:
        n_params += 1
    if to_date:
        n_params += 1
    audit_rp = range_params[:n_params]
    qc_rp = range_params[n_params:2 * n_params]
    service_rp = range_params[2 * n_params:3 * n_params]
    tnps_rp = range_params[3 * n_params:4 * n_params]

    audit_period = _period_key_expr("audits.audit_date", granularity)
    qc_period = _period_key_expr("qc_sessions.qc_date", granularity)
    service_period = _period_key_expr("service_sessions.service_date", granularity)
    tnps_period = _period_key_expr("tnps_responses.response_date", granularity)
    round_expr_audit_avg = _round_sql_expr("AVG(audits.total_score)", 1)
    round_expr_qc_avg = _round_sql_expr("AVG(qc_sessions.total_score)", 1)
    round_expr_service_avg = _round_sql_expr("AVG(service_sessions.total_score)", 1)
    round_expr_tnps_avg = _round_sql_expr("AVG(tnps_responses.score)", 1)

    audit_sql = """
        SELECT
            {audit_period} AS period_key,
            COUNT(*) AS audits_count,
            {round_expr_audit_avg} AS audit_avg_score,
            1.0 * SUM(CASE WHEN audits.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS audit_approval_rate,
            SUM(CASE WHEN audits.result_status = 'Critica' THEN 1 ELSE 0 END) AS audit_critical_count
        FROM audits
        WHERE audits.technician_id = ?
          AND COALESCE(audits.record_scope, 'oficial') = 'oficial'
        {audit_from}
        {audit_to}
        GROUP BY period_key
    """.format(
        audit_period=audit_period,
        audit_from=audit_from,
        audit_to=audit_to,
        round_expr_audit_avg=round_expr_audit_avg,
    )
    qc_sql = """
        SELECT
            {qc_period} AS period_key,
            COUNT(*) AS qc_count,
            {round_expr_qc_avg} AS qc_avg_score,
            1.0 * SUM(CASE WHEN qc_sessions.result_status IN ('Aprobada', 'Aprobada con observaciones') THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS qc_approval_rate
        FROM qc_sessions
        WHERE qc_sessions.technician_id = ?
          AND COALESCE(qc_sessions.record_scope, 'oficial') = 'oficial'
        {qc_from}
        {qc_to}
        GROUP BY period_key
    """.format(
        qc_period=qc_period,
        qc_from=qc_from,
        qc_to=qc_to,
        round_expr_qc_avg=round_expr_qc_avg,
    )
    service_sql = """
        SELECT
            {service_period} AS period_key,
            COUNT(*) AS service_count,
            {round_expr_service_avg} AS service_avg_score
        FROM service_sessions
        WHERE service_sessions.technician_id = ?
          AND COALESCE(service_sessions.record_scope, 'oficial') = 'oficial'
        {service_from}
        {service_to}
        GROUP BY period_key
    """.format(
        service_period=service_period,
        service_from=service_from,
        service_to=service_to,
        round_expr_service_avg=round_expr_service_avg,
    )
    tnps_sql = """
        SELECT
            {tnps_period} AS period_key,
            COUNT(*) AS nps_count,
            {round_expr_tnps_avg} AS avg_nps
        FROM tnps_responses
        WHERE tnps_responses.technician_id = ?
        {tnps_from}
        {tnps_to}
        GROUP BY period_key
    """.format(
        tnps_period=tnps_period,
        tnps_from=tnps_from,
        tnps_to=tnps_to,
        round_expr_tnps_avg=round_expr_tnps_avg,
    )

    db = get_db()
    a_rows = db.execute(audit_sql, tuple([tid] + list(audit_rp))).fetchall()
    q_rows = db.execute(qc_sql, tuple([tid] + list(qc_rp))).fetchall()
    s_rows = db.execute(service_sql, tuple([tid] + list(service_rp))).fetchall()
    t_rows = db.execute(tnps_sql, tuple([tid] + list(tnps_rp))).fetchall()

    merged = {}
    def _merge_rows(rows, source):
        for r in rows:
            d = dict(r)
            pk = d.pop("period_key")
            if pk not in merged:
                merged[pk] = {
                    "period_key": pk,
                    "audits_count": 0, "audit_avg_score": None, "audit_approval_rate": None, "audit_critical_count": 0,
                    "qc_count": 0, "qc_avg_score": None, "qc_approval_rate": None,
                    "service_count": 0, "service_avg_score": None,
                    "nps_count": 0, "avg_nps": None,
                }
            for k, v in d.items():
                if v is None or v == "":
                    continue
                merged[pk][k] = _fmt_num(v, 1) if k in (
                    "audit_avg_score", "qc_avg_score", "service_avg_score", "avg_nps"
                ) else (
                    _fmt_num(100.0 * float(v), 1) if k in ("audit_approval_rate", "qc_approval_rate") else int(v)
                )

    _merge_rows(a_rows, "audit")
    _merge_rows(q_rows, "qc")
    _merge_rows(s_rows, "service")
    _merge_rows(t_rows, "tnps")

    series = sorted(merged.values(), key=lambda x: x["period_key"])
    if limit and len(series) > limit:
        series = series[-limit:]
    return series


def _shift_dates(from_date, to_date, days):
    try:
        from datetime import datetime, timedelta
        fmt = "%Y-%m-%d"
        if not from_date or not to_date:
            return "", ""
        start = datetime.strptime(str(from_date), fmt)
        end = datetime.strptime(str(to_date), fmt)
        shift = timedelta(days=days)
        return (start - shift).strftime(fmt), (end - shift).strftime(fmt)
    except Exception:
        return "", ""


def fetch_technician_period_over_period(technician_id, filters=None):
    from_date = (filters or {}).get("from_date") or ""
    to_date = (filters or {}).get("to_date") or ""
    all_time = bool((filters or {}).get("all_time"))

    current_filters = dict(filters or {})
    if all_time or not from_date or not to_date:
        prev_filters = {"from_date": "", "to_date": "", "all_time": 0}
        current_summary = fetch_technician_profile_summary(technician_id, filters={"from_date": "", "to_date": ""})
        previous_summary = None
    else:
        try:
            from datetime import datetime
            fmt = "%Y-%m-%d"
            start = datetime.strptime(str(from_date), fmt)
            end = datetime.strptime(str(to_date), fmt)
            span_days = max(1, (end - start).days + 1)
            prev_from, prev_to = _shift_dates(from_date, to_date, span_days)
            prev_filters = {"from_date": prev_from, "to_date": prev_to}
            current_summary = fetch_technician_profile_summary(technician_id, filters=current_filters)
            previous_summary = fetch_technician_profile_summary(technician_id, filters=prev_filters)
        except Exception:
            current_summary = fetch_technician_profile_summary(technician_id, filters=current_filters)
            previous_summary = None

    if not current_summary:
        current_summary = {}
    if not previous_summary:
        previous_summary = {}

    kpis = [
        ("audits_count", "Auditorías", "cnt", None),
        ("audit_avg_score", "Score Audit prom.", "score", None),
        ("audit_approval_rate", "% Aprob. Audit", "pct", None),
        ("audit_critical_count", "Críticas Audit", "cnt_down_better"),
        ("qc_count", "QC", "cnt", None),
        ("qc_avg_score", "Score QC prom.", "score", None),
        ("qc_approval_rate", "% Aprob. QC", "pct", None),
        ("service_count", "Service", "cnt", None),
        ("service_avg_score", "Score Service prom.", "score", None),
        ("nps_count", "Respuestas NPS", "cnt", None),
        ("avg_nps", "NPS prom.", "nps", None),
    ]

    rows = []
    for key, label, kind, *_rest in kpis:
        cur_raw = current_summary.get(key)
        prev_raw = previous_summary.get(key)
        try:
            cur = float(cur_raw) if cur_raw not in (None, "", []) else None
        except (TypeError, ValueError):
            cur = None
        try:
            prev = float(prev_raw) if prev_raw not in (None, "", []) else None
        except (TypeError, ValueError):
            prev = None
        delta_val = None
        delta_pct = None
        if cur is not None and prev is not None and prev != 0:
            delta_val = cur - prev
            delta_pct = (delta_val / prev) * 100.0
        rows.append({
            "key": key,
            "label": label,
            "kind": kind,
            "current": _fmt_num(cur, 1) if cur is not None else "-",
            "previous": _fmt_num(prev, 1) if prev is not None else "-",
            "delta_val": ("{0:+.1f}".format(delta_val) if delta_val is not None else "-"),
            "delta_pct": ("{0:+.1f}%".format(delta_pct) if delta_pct is not None else "-"),
            "status": _delta_status(cur, prev, kind),
        })
    return {
        "current_filters": current_filters,
        "previous_filters": prev_filters if not (all_time or not from_date or not to_date) else {"label": "Sin comparar (Todo histórico)"},
        "rows": rows,
    }


def _delta_status(cur, prev, kind):
    if cur is None or prev is None:
        return "neutral"
    if kind == "cnt_down_better":
        if cur < prev:
            return "ok"
        if cur > prev:
            return "danger"
        return "neutral"
    if cur > prev:
        return "ok"
    if cur < prev:
        return "danger"
    return "neutral"


def _human_age_es(date_from_str, date_to_str):
    try:
        from datetime import datetime
        fmt = "%Y-%m-%d"
        if not date_from_str or not date_to_str:
            return ""
        d1 = datetime.strptime(str(date_from_str)[:10], fmt)
        d2 = datetime.strptime(str(date_to_str)[:10], fmt)
        if d2 < d1:
            d1, d2 = d2, d1
        years = d2.year - d1.year
        months = d2.month - d1.month
        days = (d2 - d2.replace(day=1)).days + 1 - ((d1 - d1.replace(day=1)).days + 1 - 1)
        if d2.day < d1.day:
            months -= 1
        if months < 0:
            years -= 1
            months += 12
        total_days = max(0, (d2 - d1).days)
        total_months = max(0, years * 12 + months)
        if total_days < 45:
            label = "{0} días".format(total_days)
        elif total_months < 24:
            label = "{0} mes{1}".format(total_months, "es" if total_months != 1 else "")
        else:
            if months == 0:
                label = "{0} año{1}".format(years, "s" if years != 1 else "")
            else:
                label = "{0} año{1} {2} mes{3}".format(
                    years, "s" if years != 1 else "",
                    months, "es" if months != 1 else "",
                )
        return {
            "label": label,
            "total_days": total_days,
            "total_months": total_months,
            "years": years,
            "months": months,
        }
    except Exception:
        return ""


def _days_between(from_str, to_str):
    try:
        from datetime import datetime
        fmt = "%Y-%m-%d"
        if not from_str or not to_str:
            return None
        d1 = datetime.strptime(str(from_str)[:10], fmt)
        d2 = datetime.strptime(str(to_str)[:10], fmt)
        return (d2 - d1).days
    except Exception:
        return None


def fetch_technician_historical_profile(technician_id, filters=None):
    try:
        tid = int(technician_id)
    except (TypeError, ValueError):
        return {}
    lifetime_summary = fetch_technician_profile_summary(tid, filters={"from_date": "", "to_date": ""}) or {}
    monthly = fetch_technician_monthly_series(tid, filters={"from_date": "", "to_date": ""}, granularity="month", limit=36) or []

    today_str = _fmt_today_iso()
    first_activity = lifetime_summary.get("first_activity") or ""
    last_activity = lifetime_summary.get("last_activity") or ""
    last_audit = lifetime_summary.get("last_audit_date") or ""
    last_qc = lifetime_summary.get("last_qc_date") or ""
    last_service = lifetime_summary.get("last_service_date") or ""

    age = _human_age_es(first_activity, today_str) if first_activity else ""
    age_label = age["label"] if isinstance(age, dict) else (age or "")
    total_months = (age["total_months"] if isinstance(age, dict) else 0) or 1

    a_cum = 0
    qc_cum = 0
    sv_cum = 0
    peak_audit = None
    peak_qc = None
    peak_service = None
    worst_approval_audit = None
    worst_approval_qc = None

    audits_total = int(lifetime_summary.get("audits_count") or 0)
    qc_total = int(lifetime_summary.get("qc_count") or 0)
    service_total = int(lifetime_summary.get("service_count") or 0)
    nps_total = int(lifetime_summary.get("nps_count") or 0)

    for m in monthly:
        a = int(m.get("audits_count") or 0)
        q = int(m.get("qc_count") or 0)
        s = int(m.get("service_count") or 0)
        a_cum += a
        qc_cum += q
        sv_cum += s
        if peak_audit is None or a > peak_audit.get("value", 0):
            peak_audit = {"period": m.get("period_key"), "value": a}
        if peak_qc is None or q > peak_qc.get("value", 0):
            peak_qc = {"period": m.get("period_key"), "value": q}
        if peak_service is None or s > peak_service.get("value", 0):
            peak_service = {"period": m.get("period_key"), "value": s}
        a_appr = m.get("audit_approval_rate")
        q_appr = m.get("qc_approval_rate")
        if a_appr is not None and a_appr != "" and a > 0:
            try:
                v = float(a_appr)
                if worst_approval_audit is None or v < worst_approval_audit.get("value", 999):
                    worst_approval_audit = {"period": m.get("period_key"), "value": v, "formatted": _fmt_num(v, 1)}
            except (TypeError, ValueError):
                pass
        if q_appr is not None and q_appr != "" and q > 0:
            try:
                v = float(q_appr)
                if worst_approval_qc is None or v < worst_approval_qc.get("value", 999):
                    worst_approval_qc = {"period": m.get("period_key"), "value": v, "formatted": _fmt_num(v, 1)}
            except (TypeError, ValueError):
                pass

    avg_per_month = {
        "audits": _fmt_num((1.0 * audits_total / total_months) if total_months else 0, 1),
        "qc": _fmt_num((1.0 * qc_total / total_months) if total_months else 0, 1),
        "service": _fmt_num((1.0 * service_total / total_months) if total_months else 0, 1),
        "nps": _fmt_num((1.0 * nps_total / total_months) if total_months else 0, 1),
    }

    days_since_last_activity = _days_between(last_activity, today_str) if last_activity else None
    days_since_last_audit = _days_between(last_audit, today_str) if last_audit else None
    days_since_last_qc = _days_between(last_qc, today_str) if last_qc else None
    days_since_last_service = _days_between(last_service, today_str) if last_service else None

    critical_total = int(lifetime_summary.get("audit_critical_count") or 0)
    audit_critical_rate = (
        _fmt_num(100.0 * critical_total / audits_total, 1) if audits_total else "0"
    )

    return {
        "lifetime_summary": lifetime_summary,
        "monthly_series": monthly,
        "age": {
            "first": first_activity,
            "last": last_activity,
            "label": age_label,
            "total_days": age["total_days"] if isinstance(age, dict) else 0,
            "total_months": total_months,
        },
        "volumes": {
            "audits_total": audits_total,
            "qc_total": qc_total,
            "service_total": service_total,
            "nps_total": nps_total,
            "avg_per_month": avg_per_month,
        },
        "quality": {
            "audit_avg_score": lifetime_summary.get("audit_avg_score"),
            "qc_avg_score": lifetime_summary.get("qc_avg_score"),
            "service_avg_score": lifetime_summary.get("service_avg_score"),
            "avg_nps": lifetime_summary.get("avg_nps"),
            "audit_approval_rate": lifetime_summary.get("audit_approval_rate"),
            "qc_approval_rate": lifetime_summary.get("qc_approval_rate"),
            "audit_critical_count": critical_total,
            "audit_critical_rate": audit_critical_rate,
            "audit_rejected_count": int(lifetime_summary.get("audit_rejected_count") or 0),
        },
        "peaks": {
            "audit": peak_audit,
            "qc": peak_qc,
            "service": peak_service,
            "worst_audit_approval": worst_approval_audit,
            "worst_qc_approval": worst_approval_qc,
        },
        "streaks": {
            "days_since_last_activity": days_since_last_activity,
            "days_since_last_audit": days_since_last_audit,
            "days_since_last_qc": days_since_last_qc,
            "days_since_last_service": days_since_last_service,
            "last_audit_date": last_audit,
            "last_qc_date": last_qc,
            "last_service_date": last_service,
        },
        "today": today_str,
    }


def _fmt_today_iso():
    try:
        from datetime import datetime
        return datetime.today().strftime("%Y-%m-%d")
    except Exception:
        return ""


_TRUCK_PLATE_CSV_CACHE = None
_TRUCK_PLATE_CSV_MTIME = None


def _project_root_dir():
    try:
        base = os.path.dirname(os.path.abspath(current_app.root_path))
        if os.path.basename(base) in ("SoftBerardi",):
            return base
        return current_app.root_path
    except Exception:
        return os.path.abspath(".")


def load_truck_plate_map():
    global _TRUCK_PLATE_CSV_CACHE, _TRUCK_PLATE_CSV_MTIME
    candidates = []
    try:
        candidates.append(os.path.join(_project_root_dir(), "..", "archivo de datos", "nro_camioneta_patente.csv"))
    except Exception:
        pass
    try:
        candidates.append(os.path.join(_project_root_dir(), "_external", "archivo de datos", "nro_camioneta_patente.csv"))
    except Exception:
        pass
    try:
        candidates.append(os.path.join(os.path.dirname(_project_root_dir()), "archivo de datos", "nro_camioneta_patente.csv"))
    except Exception:
        pass
    candidates.append(os.path.abspath(os.path.join(os.path.dirname(_project_root_dir()), "archivo de datos", "nro_camioneta_patente.csv")))
    path = None
    mtime = None
    for c in candidates:
        try:
            if os.path.isfile(c):
                path = c
                mtime = os.path.getmtime(c)
                break
        except Exception:
            continue
    if path is None:
        return {}
    if _TRUCK_PLATE_CSV_CACHE is not None and _TRUCK_PLATE_CSV_MTIME is not None and _TRUCK_PLATE_CSV_MTIME == mtime:
        return _TRUCK_PLATE_CSV_CACHE
    result = {}
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            header_seen = False
            for row in reader:
                if not row:
                    continue
                raw = (row[0] or "").strip()
                if not raw:
                    continue
                if not header_seen and raw.lower() in ("nro_camioneta_patente", "nro camioneta patente", "legajo_patente", "legajo patente"):
                    header_seen = True
                    continue
                header_seen = True
                if " - " in raw:
                    left, right = raw.split(" - ", 1)
                elif "-" in raw and len(raw) < 30:
                    left, right = raw.split("-", 1)
                else:
                    continue
                legajo = (left or "").strip()
                plate = (right or "").strip().upper()
                if not legajo or not plate:
                    continue
                try:
                    legajo_norm = str(int(float(legajo)))
                except Exception:
                    legajo_norm = legajo
                result.setdefault(legajo_norm, {"truck_number": legajo_norm, "plate": plate, "source": path})
                if legajo != legajo_norm:
                    result.setdefault(legajo, {"truck_number": legajo, "plate": plate, "source": path})
    except Exception:
        return {}
    _TRUCK_PLATE_CSV_CACHE = result
    _TRUCK_PLATE_CSV_MTIME = mtime
    return result


def lookup_vehicle_for_technician(technician):
    if not technician:
        return None
    try:
        code = None
        if isinstance(technician, dict):
            code = str(technician.get("employee_code") or "")
        else:
            code = str(getattr(technician, "employee_code", None) or "")
        code = code.strip()
        if not code:
            return None
        m = load_truck_plate_map() or {}
        if code in m:
            return dict(m[code])
        try:
            code_int = str(int(float(code)))
            if code_int in m:
                return dict(m[code_int])
        except Exception:
            pass
        code_clean = "".join(ch for ch in code if ch.isdigit())
        if code_clean and code_clean in m:
            return dict(m[code_clean])
        return None
    except Exception:
        return None


def fetch_technician_distribution_ranking(technician_id, filters=None, auditor_user_id=None):
    if not technician_id:
        return {"scope_rows": [], "peer_count": 0, "scope_label": ""}
    try:
        from app import is_postgres as _is_pg
    except Exception:
        _is_pg = lambda: False
    tech_row = fetch_technician_by_id(technician_id) or {}
    if isinstance(tech_row, dict):
        supervisor = (tech_row.get("supervisor_name") or "").strip()
        center = (tech_row.get("center_name") or "").strip()
        region = (tech_row.get("region") or "").strip()
    else:
        supervisor = (getattr(tech_row, "supervisor_name", None) or "").strip()
        center = (getattr(tech_row, "center_name", None) or "").strip()
        region = (getattr(tech_row, "region", None) or "").strip()
    scopes = []
    if supervisor:
        scopes.append(("Supervisor", "supervisor_name", supervisor))
    if center:
        scopes.append(("Centro", "center_name", center))
    if region:
        scopes.append(("Región", "region", region))
    scopes.append(("Empresa", "company_name", (tech_row.get("company_name") if isinstance(tech_row, dict) else getattr(tech_row, "company_name", None)) or ""))
    kpis = [
        ("audit_avg_score", "Score Audit", "score", "AVG(audits.total_score)"),
        ("qc_avg_score", "Score QC", "score", "AVG(qc_sessions.total_score)"),
        ("avg_nps", "NPS", "nps", "AVG(tnps_responses.score)"),
    ]
    out_rows = []
    db = get_db()
    (audit_from, audit_to, qc_from, qc_to, service_from, service_to, tnps_from, tnps_to), range_params = _build_range_params(filters or {})
    n_params = len(range_params) // 4
    def _run_agg(col_name, col_value, kpi_sql, kpi_key):
        try:
            if kpi_key.startswith("audit") or kpi_key == "audit_avg_score":
                base_sql = """
                    SELECT
                        technicians.id AS tid,
                        COALESCE({kpi_sql}, 0) AS kpi_val
                    FROM technicians
                    LEFT JOIN audits ON audits.technician_id = technicians.id
                    WHERE technicians.{col_name} {op} ?
                      AND COALESCE(audits.record_scope, 'oficial') = 'oficial'
                    {audit_from}
                    {audit_to}
                    GROUP BY technicians.id
                    HAVING COUNT(audits.id) > 0
                """ if kpi_key == "audit_avg_score" else None
                if kpi_key == "audit_avg_score":
                    sql = base_sql.format(
                        kpi_sql=kpi_sql,
                        col_name=col_name,
                        op=("=" if col_value is not None and str(col_value).strip() != "" else "IS NOT"),
                        audit_from=audit_from, audit_to=audit_to,
                    )
                    params = [col_value] + list(range_params[:n_params])
                rows = db.execute(sql, tuple(params)).fetchall()
            elif kpi_key == "qc_avg_score":
                sql = """
                    SELECT
                        technicians.id AS tid,
                        COALESCE({kpi_sql}, 0) AS kpi_val
                    FROM technicians
                    LEFT JOIN qc_sessions ON qc_sessions.technician_id = technicians.id
                    WHERE technicians.{col_name} = ?
                      AND COALESCE(qc_sessions.record_scope, 'oficial') = 'oficial'
                    {qc_from}
                    {qc_to}
                    GROUP BY technicians.id
                    HAVING COUNT(qc_sessions.id) > 0
                """.format(
                    kpi_sql=kpi_sql,
                    col_name=col_name,
                    qc_from=qc_from, qc_to=qc_to,
                )
                params = [col_value] + list(range_params[n_params:2*n_params])
                rows = db.execute(sql, tuple(params)).fetchall()
            else:
                sql = """
                    SELECT
                        technicians.id AS tid,
                        COALESCE({kpi_sql}, 0) AS kpi_val
                    FROM technicians
                    LEFT JOIN tnps_responses ON tnps_responses.technician_id = technicians.id
                    WHERE technicians.{col_name} = ?
                    {tnps_from}
                    {tnps_to}
                    GROUP BY technicians.id
                    HAVING COUNT(tnps_responses.id) > 0
                """.format(
                    kpi_sql=kpi_sql,
                    col_name=col_name,
                    tnps_from=tnps_from, tnps_to=tnps_to,
                )
                params = [col_value] + list(range_params[3*n_params:4*n_params])
                rows = db.execute(sql, tuple(params)).fetchall()
            arr = []
            for r in rows:
                v = r["kpi_val"] if isinstance(r, dict) else r[1]
                arr.append((int(r["tid"]) if isinstance(r, dict) else int(r[0]), float(v) if v is not None else 0.0))
            return arr
        except Exception:
            return []
    for (scope_label, col_name, col_value) in scopes:
        if not col_value:
            continue
        peer_count_scope = 0
        try:
            pc_row = db.execute("SELECT COUNT(*) AS c FROM technicians WHERE {c} = ?".format(c=col_name), (col_value,)).fetchone()
            peer_count_scope = pc_row["c"] if isinstance(pc_row, dict) else pc_row[0]
        except Exception:
            peer_count_scope = 0
        for (kpi_key, kpi_label, kpi_kind, kpi_sql) in kpis:
            tech_val = None
            try:
                s = fetch_technician_profile_summary(technician_id, filters=filters or {}, auditor_user_id=auditor_user_id) or {}
                tech_val = s.get(kpi_key)
            except Exception:
                tech_val = None
            if tech_val is None or tech_val == "":
                continue
            peers = _run_agg(col_name, col_value, kpi_sql, kpi_key)
            if not peers:
                out_rows.append({
                    "scope_label": scope_label, "scope_value": col_value,
                    "kpi_key": kpi_key, "kpi_label": kpi_label,
                    "technician_value": tech_val, "peer_avg": None, "delta": None,
                    "rank": None, "total_peers": peer_count_scope, "quintile": None, "pct_better": None,
                })
                continue
            vals = sorted([v for (_, v) in peers], reverse=True)
            try:
                tech_val_f = float(tech_val)
            except Exception:
                tech_val_f = 0.0
            avg_peer = sum(vals) / float(len(vals)) if vals else 0.0
            n_better = sum(1 for v in vals if v > tech_val_f)
            pct_better = (100.0 * n_better / float(len(vals))) if vals else 0.0
            rank = n_better + 1
            quintile = 1
            if len(vals) >= 2:
                pct_rank = 100.0 * (rank - 1) / float(len(vals))
                if pct_rank < 20: quintile = 1
                elif pct_rank < 40: quintile = 2
                elif pct_rank < 60: quintile = 3
                elif pct_rank < 80: quintile = 4
                else: quintile = 5
            delta = tech_val_f - avg_peer
            out_rows.append({
                "scope_label": scope_label, "scope_value": col_value,
                "kpi_key": kpi_key, "kpi_label": kpi_label,
                "technician_value": tech_val_f,
                "peer_avg": (round(avg_peer, 1) if avg_peer is not None else None),
                "delta": (round(delta, 1) if delta is not None else None),
                "rank": rank, "total_peers": len(vals),
                "quintile": quintile,
                "pct_better": round(pct_better, 0),
            })
    return {"scope_rows": out_rows, "peer_count": (sum(1 for r in out_rows if r["total_peers"]))}


def fetch_technician_findings_trend(technician_id, filters=None, limit_months=6):
    if not technician_id:
        return {"audit_findings": [], "qc_findings": [], "months": [], "today": _fmt_today_iso()}
    (audit_from, audit_to, qc_from, qc_to, service_from, service_to, tnps_from, tnps_to), range_params = _build_range_params(filters or {})
    audit_period = _period_key_expr("audits.audit_date", "month")
    qc_period = _period_key_expr("qc_sessions.qc_date", "month")
    try:
        tid = int(technician_id)
    except Exception:
        return {"audit_findings": [], "qc_findings": [], "months": [], "today": _fmt_today_iso()}
    db = get_db()
    audit_sql = """
        SELECT
            {ap} AS period_key,
            audit_items.item_label AS item_label,
            COUNT(*) AS cnt
        FROM audits
        JOIN audit_items ON audit_items.audit_id = audits.id
        WHERE audits.technician_id = ?
          AND COALESCE(audits.record_scope, 'oficial') = 'oficial'
          AND audit_items.status = 'no_cumple'
        {af}
        {at}
        GROUP BY period_key, audit_items.item_label
        ORDER BY period_key DESC, cnt DESC
    """.format(ap=audit_period, af=audit_from, at=audit_to)
    qc_sql = """
        SELECT
            {qp} AS period_key,
            qc_items.item_label AS item_label,
            COUNT(*) AS cnt
        FROM qc_sessions
        JOIN qc_items ON qc_items.qc_session_id = qc_sessions.id
        WHERE qc_sessions.technician_id = ?
          AND COALESCE(qc_sessions.record_scope, 'oficial') = 'oficial'
          AND qc_items.status = 'nc_mayor'
        {qf}
        {qt}
        GROUP BY period_key, qc_items.item_label
        ORDER BY period_key DESC, cnt DESC
    """.format(qp=qc_period, qf=qc_from, qt=qc_to)
    try:
        audit_rows = db.execute(audit_sql, (tid,) + tuple(range_params[:(len(range_params)//4)])).fetchall()
    except Exception:
        audit_rows = []
    try:
        qc_rows = db.execute(qc_sql, (tid,) + tuple(range_params[(len(range_params)//4) : 2*(len(range_params)//4)])).fetchall()
    except Exception:
        qc_rows = []

    def _last_n_month_keys(n):
        out = []
        try:
            from datetime import date
            anchor = date.today().replace(day=1)
            for _i in range(max(1, int(n))):
                y = anchor.year
                m = anchor.month
                out.append("%04d-%02d" % (y, m))
                if anchor.month == 1:
                    anchor = anchor.replace(year=anchor.year - 1, month=12)
                else:
                    anchor = anchor.replace(month=anchor.month - 1)
        except Exception:
            return []
        out.reverse()
        return out

    expected_months = _last_n_month_keys(limit_months)

    def _rows_to_findings(rows_in, months_axis):
        by_item = {}
        for r in rows_in:
            pk = r["period_key"] if isinstance(r, dict) else r[0]
            label = r["item_label"] if isinstance(r, dict) else r[1]
            cnt = r["cnt"] if isinstance(r, dict) else r[2]
            try:
                cnt = int(cnt)
            except Exception:
                cnt = 0
            by_item.setdefault(label, {})[pk] = cnt
        months = list(months_axis) if months_axis else []
        result = []
        for item, monthly in by_item.items():
            total = sum(monthly.values())
            if total <= 0:
                continue
            series = []
            prev_val = None
            up_streak = 0
            last_2_up = False
            for m in months:
                v = monthly.get(m, 0)
                series.append({"period": m, "count": v})
                if prev_val is not None and v > prev_val:
                    up_streak += 1
                    if up_streak >= 2:
                        last_2_up = True
                elif prev_val is not None and v < prev_val:
                    up_streak = 0
                else:
                    pass
                prev_val = v
            if len(series) >= 2 and series[-2]["count"] > 0 and series[-1]["count"] > series[-2]["count"]:
                last_2_up = True
            max_cnt = max((s["count"] for s in series), default=0)
            trend = "stable"
            if last_2_up:
                trend = "up"
            elif len(series) >= 3 and series[-1]["count"] < series[-2]["count"]:
                trend = "down"
            if max_cnt == 0:
                continue
            result.append({
                "item": item,
                "total": total,
                "max_count": max_cnt,
                "series_months": list(months),
                "series_counts": [s["count"] for s in series],
                "trend": trend,
            })
        result.sort(key=lambda x: (-x["total"], -x["max_count"]))
        return result[:10], months
    audit_findings, aud_months = _rows_to_findings(audit_rows, expected_months)
    qc_findings, qc_months = _rows_to_findings(qc_rows, expected_months)
    all_months = sorted(set((aud_months or []) + (qc_months or [])) + list(expected_months or []), key=lambda x: x)
    seen = set()
    ordered_all = []
    for m in (list(expected_months) + sorted(set((aud_months or []) + (qc_months or [])))):
        if m in seen:
            continue
        seen.add(m)
        ordered_all.append(m)
    ordered_all.sort()
    if not ordered_all:
        ordered_all = list(expected_months or [])
    return {
        "audit_findings": audit_findings,
        "qc_findings": qc_findings,
        "months": ordered_all[-limit_months:] if ordered_all else [],
        "today": _fmt_today_iso(),
    }


def fetch_technician_pdf_data(technician_id, filters=None, auditor_user_id=None):
    if not technician_id:
        return None
    technician = fetch_technician_by_id(technician_id)
    if not technician:
        return None

    def _safe(cb, default=None):
        try:
            out = cb()
        except Exception:
            out = None
        if default is None:
            return out
        if isinstance(default, dict) and (out is None or not isinstance(out, dict)):
            return dict(default)
        if isinstance(default, list) and (out is None or not isinstance(out, list)):
            return list(default)
        return out

    summary = _safe(lambda: fetch_technician_profile_summary(technician_id, filters=filters, auditor_user_id=auditor_user_id), {}) or {}
    benchmarks = _safe(lambda: fetch_technician_profile_benchmarks(technician_id, filters=filters, auditor_user_id=auditor_user_id), {}) or {}
    recent_audits = _safe(lambda: fetch_technician_recent_audits(technician_id, filters=filters, limit=8), []) or []
    recent_qc = _safe(lambda: fetch_technician_recent_qc(technician_id, filters=filters, limit=8), []) or []
    recent_service = _safe(lambda: fetch_technician_recent_service(technician_id, filters=filters, limit=8), []) or []
    monthly_series = _safe(lambda: fetch_technician_monthly_series(technician_id, filters=filters, granularity="month", limit=18), []) or []
    pvp = _safe(lambda: fetch_technician_period_over_period(technician_id, filters=filters), {}) or {}
    historic = _safe(lambda: fetch_technician_historical_profile(technician_id, filters=filters), {}) or {}
    vehicle = _safe(lambda: lookup_vehicle_for_technician(technician), {}) or {}
    distribution = _safe(lambda: fetch_technician_distribution_ranking(technician_id, filters=filters, auditor_user_id=auditor_user_id), {}) or {}
    findings_trend = _safe(lambda: fetch_technician_findings_trend(technician_id, filters=filters, limit_months=6), {}) or {}

    historic = historic or {}
    historic.setdefault("today", "")
    historic.setdefault("age", {})
    historic["age"].setdefault("first", "")
    historic["age"].setdefault("last", "")
    historic["age"].setdefault("label", "")
    historic["age"].setdefault("total_days", None)
    historic["age"].setdefault("total_months", None)
    historic["age"].setdefault("years", None)
    historic["age"].setdefault("months", None)
    historic.setdefault("volumes", {})
    historic["volumes"].setdefault("audits_total", 0)
    historic["volumes"].setdefault("qc_total", 0)
    historic["volumes"].setdefault("service_total", 0)
    historic["volumes"].setdefault("nps_total", 0)
    historic["volumes"].setdefault("avg_per_month", {})
    historic["volumes"]["avg_per_month"].setdefault("audits", 0)
    historic["volumes"]["avg_per_month"].setdefault("qc", 0)
    historic["volumes"]["avg_per_month"].setdefault("service", 0)
    historic["volumes"]["avg_per_month"].setdefault("nps", 0)
    historic.setdefault("quality", {})
    historic["quality"].setdefault("audit_avg_score", None)
    historic["quality"].setdefault("qc_avg_score", None)
    historic["quality"].setdefault("service_avg_score", None)
    historic["quality"].setdefault("avg_nps", None)
    historic["quality"].setdefault("audit_approval_rate", 0)
    historic["quality"].setdefault("qc_approval_rate", 0)
    historic["quality"].setdefault("audit_critical_count", 0)
    historic["quality"].setdefault("audit_critical_rate", 0)
    historic["quality"].setdefault("audit_rejected_count", 0)
    historic.setdefault("peaks", {})
    historic["peaks"].setdefault("audit", None)
    historic["peaks"].setdefault("qc", None)
    historic["peaks"].setdefault("service", None)
    historic["peaks"].setdefault("worst_audit_approval", None)
    historic["peaks"].setdefault("worst_qc_approval", None)
    historic.setdefault("streaks", {})
    historic["streaks"].setdefault("days_since_last_activity", None)
    historic["streaks"].setdefault("days_since_last_audit", None)
    historic["streaks"].setdefault("days_since_last_qc", None)
    historic["streaks"].setdefault("days_since_last_service", None)
    historic["streaks"].setdefault("last_audit_date", "")
    historic["streaks"].setdefault("last_qc_date", "")
    historic["streaks"].setdefault("last_service_date", "")
    historic.setdefault("monthly_series", [])
    historic.setdefault("lifetime_summary", {})

    pvp = pvp or {}
    pvp.setdefault("rows", [])
    pvp.setdefault("previous_range_label", "")
    pvp.setdefault("current_range_label", "")

    summary = summary or {}
    summary.setdefault("top_audit_no_cumple_items", [])
    summary.setdefault("top_qc_nc_mayor_items", [])

    vehicle = vehicle or {}
    vehicle.setdefault("truck_number", None)
    vehicle.setdefault("plate", None)
    vehicle.setdefault("source", None)

    distribution = distribution or {}
    distribution.setdefault("scope_rows", [])
    distribution.setdefault("peer_count", 0)
    distribution.setdefault("scope_label", "")

    findings_trend = findings_trend or {}
    findings_trend.setdefault("audit_findings", [])
    findings_trend.setdefault("qc_findings", [])
    findings_trend.setdefault("months", [])
    findings_trend.setdefault("today", "")

    def _max_date(*args):
        best = None
        for v in args:
            if not v:
                continue
            try:
                if best is None or str(v) > str(best):
                    best = v
            except Exception:
                continue
        return best or ""

    last_activity = _max_date(
        (summary or {}).get("last_audit_date"),
        (summary or {}).get("last_qc_date"),
        (summary or {}).get("last_service_date"),
        (historic or {}).get("streaks", {}).get("last_audit_date"),
        (historic or {}).get("streaks", {}).get("last_qc_date"),
        (historic or {}).get("streaks", {}).get("last_service_date"),
        (historic or {}).get("age", {}).get("last"),
    )
    first_activity = _max_date.__wrapped__ if False else None
    try:
        candidates_first = [
            (historic or {}).get("age", {}).get("first"),
            (summary or {}).get("first_audit_date"),
            (summary or {}).get("first_qc_date"),
            (summary or {}).get("first_service_date"),
        ]
        best_first = None
        for v in candidates_first:
            if not v:
                continue
            try:
                if best_first is None or str(v) < str(best_first):
                    best_first = v
            except Exception:
                continue
        first_activity = best_first or ""
    except Exception:
        first_activity = ""
    age_label = ((historic or {}).get("age") or {}).get("label") or ""

    return {
        "technician": dict(technician) if not isinstance(technician, dict) else technician,
        "filters": dict(filters or {}),
        "summary": summary or {},
        "benchmarks": benchmarks or {},
        "recent_audits": recent_audits,
        "recent_qc": recent_qc,
        "recent_service": recent_service,
        "monthly_series": monthly_series,
        "pvp": pvp or {},
        "historic": historic or {},
        "vehicle": vehicle or {},
        "distribution": distribution or {},
        "findings_trend": findings_trend or {},
        "last_activity": last_activity or "",
        "first_activity": first_activity or "",
        "age_label": age_label or "",
    }


def ensure_supervisor(name):
    cleaned = " ".join((name or "").strip().split())
    if not cleaned:
        return None
    connection = get_db()
    row = connection.execute(
        "SELECT id, is_active FROM supervisors WHERE name = ?",
        (cleaned,),
    ).fetchone()
    if row:
        sid = row["id"] if isinstance(row, dict) else row[0]
        is_active = row["is_active"] if isinstance(row, dict) else row[1]
        if not is_active:
            connection.execute("UPDATE supervisors SET is_active = 1 WHERE id = ?", (sid,))
            connection.commit()
        return sid
    try:
        if is_postgres():
            cursor = connection.execute(
                "INSERT INTO supervisors (name, is_active) VALUES (%s, %s) RETURNING id",
                (cleaned, 1),
            )
            r = cursor.fetchone()
            connection.commit()
            return (r["id"] if isinstance(r, dict) else r[0]) if r else None
        cursor = connection.execute(
            "INSERT INTO supervisors (name, is_active) VALUES (?, ?)",
            (cleaned, 1),
        )
        connection.commit()
        return cursor.lastrowid
    except Exception as exc:
        msg = str(exc).lower()
        if "unique" in msg or "duplicate" in msg:
            row2 = connection.execute(
                "SELECT id FROM supervisors WHERE name = ?",
                (cleaned,),
            ).fetchone()
            return (row2["id"] if isinstance(row2, dict) else row2[0]) if row2 else None
        raise


def parse_unit_plate(value):
    import re
    cleaned = " ".join((value or "").strip().upper().split())
    if not cleaned:
        return "", ""
    match = re.search(r"(?P<unit>\d{1,4})\s*[-–—/]\s*(?P<plate>[A-Z0-9]{5,10})", cleaned)
    if match:
        return match.group("unit").strip(), match.group("plate").strip()
    if cleaned.isdigit() and len(cleaned) <= 4:
        return cleaned, ""
    return "", cleaned


def create_supervisor(name, region=None, phone=None, email=None, is_active=1):
    cleaned_name = " ".join((name or "").strip().split())
    if not cleaned_name:
        raise ValueError("El nombre del supervisor es obligatorio.")
    safe_region = (region or "").strip() or None
    safe_phone = (phone or "").strip() or None
    safe_email = (email or "").strip() or None
    safe_active = 1 if _normalize_bool(is_active) else 0
    connection = get_db()
    try:
        if is_postgres():
            cursor = connection.execute(
                """
                INSERT INTO supervisors (name, region, phone, email, is_active)
                VALUES (%s, %s, %s, %s, %s) RETURNING id
                """,
                (cleaned_name, safe_region, safe_phone, safe_email, safe_active),
            )
            row = cursor.fetchone()
            connection.commit()
            return (row["id"] if isinstance(row, dict) else row[0]) if row else None
        cursor = connection.execute(
            """
            INSERT INTO supervisors (name, region, phone, email, is_active)
            VALUES (?, ?, ?, ?, ?)
            """,
            (cleaned_name, safe_region, safe_phone, safe_email, safe_active),
        )
        connection.commit()
        return cursor.lastrowid
    except Exception as exc:
        msg = str(exc).lower()
        if "unique" in msg or "duplicate" in msg:
            raise ValueError("Ya existe un supervisor con ese nombre.") from exc
        raise


def update_supervisor(supervisor_id, name=None, region=None, phone=None, email=None, is_active=None, rename_technicians=True, only_active_technicians=True):
    existing = fetch_supervisor_by_id(supervisor_id)
    if not existing:
        raise ValueError("Supervisor no encontrado.")
    old_name = existing.get("name")
    cleaned_name = " ".join((name or existing.get("name") or "").strip().split()) or None
    if not cleaned_name:
        raise ValueError("El nombre del supervisor no puede estar vacío.")
    safe_region = (region if region is not None else existing.get("region"))
    safe_phone = (phone if phone is not None else existing.get("phone"))
    safe_email = (email if email is not None else existing.get("email"))
    if is_active is None:
        safe_active = existing.get("is_active")
    else:
        safe_active = 1 if _normalize_bool(is_active) else 0
    connection = get_db()
    try:
        connection.execute(
            """
            UPDATE supervisors
            SET name = ?, region = ?, phone = ?, email = ?, is_active = ?
            WHERE id = ?
            """,
            (cleaned_name, safe_region, safe_phone, safe_email, safe_active, supervisor_id),
        )
        if cleaned_name and old_name and cleaned_name != old_name and rename_technicians:
            if only_active_technicians:
                connection.execute(
                    """
                    UPDATE technicians
                    SET supervisor_name = ?, supervisor_id = ?
                    WHERE COALESCE(supervisor_name, '') = ? AND COALESCE(is_active, 1) = 1
                    """,
                    (cleaned_name, supervisor_id, old_name),
                )
            else:
                connection.execute(
                    """
                    UPDATE technicians
                    SET supervisor_name = ?, supervisor_id = ?
                    WHERE COALESCE(supervisor_name, '') = ?
                    """,
                    (cleaned_name, supervisor_id, old_name),
                )
        elif cleaned_name and old_name and cleaned_name != old_name:
            connection.execute(
                """
                UPDATE technicians
                SET supervisor_id = ?
                WHERE COALESCE(supervisor_name, '') = ?
                """,
                (supervisor_id, old_name),
            )
        connection.commit()
        return True
    except Exception as exc:
        msg = str(exc).lower()
        if "unique" in msg or "duplicate" in msg:
            raise ValueError("Ya existe un supervisor con ese nombre.") from exc
        raise


def fetch_supervisor_by_id(supervisor_id):
    row = get_db().execute(
        "SELECT * FROM supervisors WHERE id = ?",
        (int(supervisor_id),),
    ).fetchone()
    return dict(row) if row else None


def fetch_supervisors(q=None, is_active=None, limit=100, offset=0):
    params = []
    clauses = []
    if q and q.strip():
        clauses.append("name LIKE ?")
        params.append("%" + q.strip() + "%")
    if is_active is not None:
        clauses.append("is_active = ?")
        params.append(1 if _normalize_bool(is_active) else 0)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"""
        SELECT
            s.*,
            (
                SELECT COUNT(*) FROM technicians t
                WHERE t.supervisor_id = s.id AND COALESCE(t.is_active, 1) = 1
            ) AS active_technicians_count
        FROM supervisors s
        {where}
        ORDER BY s.is_active DESC, s.name ASC
        LIMIT ? OFFSET ?
    """
    params.extend([int(limit or 100), int(offset or 0)])
    rows = get_db().execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def count_supervisors(q=None, is_active=None):
    params = []
    clauses = []
    if q and q.strip():
        clauses.append("name LIKE ?")
        params.append("%" + q.strip() + "%")
    if is_active is not None:
        clauses.append("is_active = ?")
        params.append(1 if _normalize_bool(is_active) else 0)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    row = get_db().execute(f"SELECT COUNT(*) AS c FROM supervisors {where}", params).fetchone()
    return int((row["c"] if isinstance(row, dict) else row[0]) or 0)


def fetch_active_supervisors():
    rows = get_db().execute(
        """
        SELECT id, name, region, phone, email, is_active
        FROM supervisors
        WHERE is_active = 1
        ORDER BY name ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def toggle_supervisor_active(supervisor_id):
    connection = get_db()
    connection.execute(
        """
        UPDATE supervisors
        SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END
        WHERE id = ?
        """,
        (int(supervisor_id),),
    )
    connection.commit()
    return fetch_supervisor_by_id(supervisor_id)


def create_vehicle(
    plate,
    brand,
    model,
    year=None,
    status="activo",
    unit_number=None,
    odometer_km=None,
    assigned_employee_code=None,
    review_date=None,
    insurance_expiry=None,
    extinguisher_expiry=None,
    gnc_expiry=None,
    rto_expiry=None,
    botiquin_expiry=None,
):
    safe_plate = "".join((plate or "").strip().upper().split())
    if not safe_plate:
        raise ValueError("La patente es obligatoria.")
    safe_brand = " ".join((brand or "").strip().split())
    if not safe_brand:
        safe_brand = "Sin marca"
    safe_model = " ".join((model or "").strip().split())
    if not safe_model:
        safe_model = "Sin modelo"
    safe_year = normalize_integer_value(year)
    safe_status = " ".join((status or "activo").strip().lower().split()) or "activo"
    safe_unit = (unit_number or "").strip() or None
    safe_km = normalize_integer_value(odometer_km)
    safe_emp_code = (assigned_employee_code or "").strip() or None
    safe_review = (review_date or "").strip() or None
    safe_insurance = (insurance_expiry or "").strip() or None
    safe_ext = (extinguisher_expiry or "").strip() or None
    safe_gnc = (gnc_expiry or "").strip() or None
    safe_rto = (rto_expiry or "").strip() or None
    safe_bot = (botiquin_expiry or "").strip() or None
    connection = get_db()
    try:
        if is_postgres():
            cursor = connection.execute(
                """
                INSERT INTO vehicles (
                    plate, brand, model, year, status, unit_number, odometer_km,
                    assigned_employee_code, review_date, insurance_expiry,
                    extinguisher_expiry, gnc_expiry, rto_expiry, botiquin_expiry
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
                """,
                (
                    safe_plate, safe_brand, safe_model, safe_year, safe_status,
                    safe_unit, safe_km, safe_emp_code, safe_review, safe_insurance,
                    safe_ext, safe_gnc, safe_rto, safe_bot,
                ),
            )
            row = cursor.fetchone()
            connection.commit()
            return (row["id"] if isinstance(row, dict) else row[0]) if row else None
        cursor = connection.execute(
            """
            INSERT INTO vehicles (
                plate, brand, model, year, status, unit_number, odometer_km,
                assigned_employee_code, review_date, insurance_expiry,
                extinguisher_expiry, gnc_expiry, rto_expiry, botiquin_expiry
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                safe_plate, safe_brand, safe_model, safe_year, safe_status,
                safe_unit, safe_km, safe_emp_code, safe_review, safe_insurance,
                safe_ext, safe_gnc, safe_rto, safe_bot,
            ),
        )
        connection.commit()
        return cursor.lastrowid
    except Exception as exc:
        msg = str(exc).lower()
        if "unique" in msg or "duplicate" in msg:
            raise ValueError("Ya existe un vehículo con esa patente.") from exc
        raise


def update_vehicle(
    vehicle_id,
    plate=None,
    brand=None,
    model=None,
    year=None,
    status=None,
    unit_number=None,
    odometer_km=None,
    assigned_employee_code=None,
    review_date=None,
    insurance_expiry=None,
    extinguisher_expiry=None,
    gnc_expiry=None,
    rto_expiry=None,
    botiquin_expiry=None,
):
    existing = fetch_vehicle_by_id(vehicle_id)
    if not existing:
        raise ValueError("Vehículo no encontrado.")
    if plate is None:
        safe_plate = existing.get("plate")
    else:
        safe_plate = "".join((plate or "").strip().upper().split())
        if not safe_plate:
            raise ValueError("La patente no puede quedar vacía.")
    safe_brand = " ".join((brand if brand is not None else existing.get("brand") or "").strip().split()) or existing.get("brand")
    safe_model = " ".join((model if model is not None else existing.get("model") or "").strip().split()) or existing.get("model")
    safe_year = normalize_integer_value(year if year is not None else existing.get("year"))
    if status is None:
        safe_status = existing.get("status") or "activo"
    else:
        safe_status = " ".join((status or "activo").strip().lower().split()) or "activo"
    safe_unit = (unit_number if unit_number is not None else existing.get("unit_number"))
    safe_km = normalize_integer_value(odometer_km if odometer_km is not None else existing.get("odometer_km"))
    if assigned_employee_code is None:
        safe_emp_code = existing.get("assigned_employee_code")
    else:
        safe_emp_code = (assigned_employee_code or "").strip() or None
    safe_review = (review_date if review_date is not None else existing.get("review_date"))
    safe_insurance = (insurance_expiry if insurance_expiry is not None else existing.get("insurance_expiry"))
    safe_ext = (extinguisher_expiry if extinguisher_expiry is not None else existing.get("extinguisher_expiry"))
    safe_gnc = (gnc_expiry if gnc_expiry is not None else existing.get("gnc_expiry"))
    safe_rto = (rto_expiry if rto_expiry is not None else existing.get("rto_expiry"))
    safe_bot = (botiquin_expiry if botiquin_expiry is not None else existing.get("botiquin_expiry"))
    connection = get_db()
    try:
        connection.execute(
            """
            UPDATE vehicles
            SET plate=?, brand=?, model=?, year=?, status=?, unit_number=?,
                odometer_km=?, assigned_employee_code=?, review_date=?,
                insurance_expiry=?, extinguisher_expiry=?, gnc_expiry=?,
                rto_expiry=?, botiquin_expiry=?
            WHERE id=?
            """,
            (
                safe_plate, safe_brand, safe_model, safe_year, safe_status,
                safe_unit, safe_km, safe_emp_code, safe_review, safe_insurance,
                safe_ext, safe_gnc, safe_rto, safe_bot, int(vehicle_id),
            ),
        )
        connection.commit()
        return True
    except Exception as exc:
        msg = str(exc).lower()
        if "unique" in msg or "duplicate" in msg:
            raise ValueError("Ya existe un vehículo con esa patente.") from exc
        raise


def fetch_vehicle_by_id(vehicle_id):
    row = get_db().execute("SELECT * FROM vehicles WHERE id = ?", (int(vehicle_id),)).fetchone()
    if not row:
        return None
    r = dict(row)
    emp = (r.get("assigned_employee_code") or "").strip()
    if emp:
        tech_row = get_db().execute(
            "SELECT id, name, employee_code FROM technicians WHERE employee_code = ?",
            (emp,),
        ).fetchone()
        if tech_row:
            r["assigned_technician"] = dict(tech_row)
    return r


def fetch_vehicle_by_plate(plate):
    safe_plate = "".join((plate or "").strip().upper().split())
    if not safe_plate:
        return None
    row = get_db().execute("SELECT * FROM vehicles WHERE plate = ?", (safe_plate,)).fetchone()
    return dict(row) if row else None


def fetch_vehicles(q=None, status=None, assigned=None, limit=None, offset=0, sort_by=None, sort_dir=None, include_assigned_technician_name=True):
    params = []
    clauses = []
    if q and q.strip():
        clauses.append("(plate LIKE ? OR COALESCE(unit_number, '') LIKE ? OR brand LIKE ? OR model LIKE ?)")
        like = "%" + q.strip() + "%"
        params.extend([like, like, like, like])
    if status and status.strip():
        clauses.append("status = ?")
        params.append(status.strip().lower())
    if assigned == "yes":
        clauses.append("COALESCE(assigned_employee_code, '') != ''")
    elif assigned == "no":
        clauses.append("COALESCE(assigned_employee_code, '') = ''")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    allowed_sort = {"plate", "unit_number", "brand", "model", "year", "status", "assigned_employee_code"}
    sort_column = sort_by if sort_by in allowed_sort else "is_active_sort, unit_number_sort"
    sort_d = "DESC" if (sort_dir or "").lower() == "desc" else "ASC"
    order_parts = []
    if sort_by in allowed_sort:
        order_parts.append(f"{sort_column} {sort_d}")
    order_parts.append("CASE status WHEN 'activo' THEN 0 ELSE 1 END ASC")
    # El CAST debe tolerar valores no enteros (ej. '142.0', 'S/N', 'M-01'): en
    # Postgres un CAST directo a INTEGER aborta la transaccion y devuelve 500.
    if is_postgres():
        order_parts.append(
            "CASE WHEN unit_number ~ '^[0-9]+([.][0-9]+)?$' "
            "THEN CAST(unit_number AS DOUBLE PRECISION) END ASC NULLS LAST, unit_number ASC"
        )
    else:
        order_parts.append("CAST(unit_number AS INTEGER) ASC, unit_number ASC")
    order_parts.append("plate ASC")
    technician_alias = ""
    if include_assigned_technician_name:
        technician_alias = """,
            (SELECT t.name FROM technicians t WHERE t.employee_code = v.assigned_employee_code AND COALESCE(t.is_active, 1) = 1 LIMIT 1) AS assigned_technician_name"""
    sql = f"""
        SELECT v.*
               {technician_alias}
        FROM vehicles v
        {where}
        ORDER BY {", ".join(order_parts)}
        {{limit_clause}}
    """
    if not is_postgres():
        sql = sql.replace("NULLS LAST", "")
    if limit is not None:
        sql = sql.format(limit_clause="LIMIT ? OFFSET ?")
        params.extend([int(limit), int(offset or 0)])
    else:
        sql = sql.format(limit_clause="")
    rows = get_db().execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def count_vehicles(q=None, status=None, assigned=None):
    params = []
    clauses = []
    if q and q.strip():
        clauses.append("(plate LIKE ? OR COALESCE(unit_number, '') LIKE ? OR brand LIKE ? OR model LIKE ?)")
        like = "%" + q.strip() + "%"
        params.extend([like, like, like, like])
    if status and status.strip():
        clauses.append("status = ?")
        params.append(status.strip().lower())
    if assigned == "yes":
        clauses.append("COALESCE(assigned_employee_code, '') != ''")
    elif assigned == "no":
        clauses.append("COALESCE(assigned_employee_code, '') = ''")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    row = get_db().execute(f"SELECT COUNT(*) AS c FROM vehicles {where}", params).fetchone()
    return int((row["c"] if isinstance(row, dict) else row[0]) or 0)


def toggle_vehicle_active(vehicle_id):
    connection = get_db()
    connection.execute(
        """
        UPDATE vehicles
        SET status = CASE WHEN status = 'activo' THEN 'inactivo' ELSE 'activo' END
        WHERE id = ?
        """,
        (int(vehicle_id),),
    )
    connection.commit()
    return fetch_vehicle_by_id(vehicle_id)


def assign_vehicle_to_technician(vehicle_id, employee_code):
    safe_code = (employee_code or "").strip() or None
    connection = get_db()
    connection.execute(
        "UPDATE vehicles SET assigned_employee_code = ? WHERE id = ?",
        (safe_code, int(vehicle_id)),
    )
    connection.commit()
    return fetch_vehicle_by_id(vehicle_id)


def create_technician(
    employee_code,
    name,
    region,
    phone=None,
    commune=None,
    team=None,
    company_name=None,
    union_name=None,
    supervisor_name=None,
    supervisor_id=None,
    center_name=None,
    is_active=1,
    blood_group=None,
    allergies=None,
    art_provider=None,
    emergency_number=None,
    profile_photo_path=None,
):
    safe_code = " ".join((employee_code or "").strip().split())
    if not safe_code:
        raise ValueError("El legajo (employee_code) es obligatorio.")
    safe_name = " ".join((name or "").strip().split())
    if not safe_name:
        raise ValueError("El nombre del técnico es obligatorio.")
    safe_region = " ".join((region or "").strip().split())
    if not safe_region:
        raise ValueError("La región es obligatoria.")
    safe_phone = (phone or "").strip() or None
    safe_commune = (commune or "").strip() or None
    safe_team = (team or "").strip() or None
    safe_company = (company_name or "").strip() or None
    safe_union = (union_name or "").strip() or None
    safe_center = (center_name or "").strip() or None
    safe_supervisor_name = " ".join((supervisor_name or "").strip().split()) or None
    safe_supervisor_id = int(supervisor_id) if supervisor_id not in (None, "") else None
    safe_active = 1 if _normalize_bool(is_active) else 0
    safe_blood_group = (blood_group or "").strip() or None
    safe_allergies = (allergies or "").strip() or None
    safe_art_provider = (art_provider or "").strip() or None
    safe_emergency_number = (emergency_number or "").strip() or None
    safe_profile_photo = (profile_photo_path or "").strip() or None
    if safe_supervisor_id and not safe_supervisor_name:
        row = get_db().execute("SELECT name FROM supervisors WHERE id = ?", (safe_supervisor_id,)).fetchone()
        if row:
            safe_supervisor_name = row["name"] if isinstance(row, dict) else row[0]
    elif safe_supervisor_name and not safe_supervisor_id:
        safe_supervisor_id = ensure_supervisor(safe_supervisor_name)
    connection = get_db()
    try:
        if is_postgres():
            cursor = connection.execute(
                """
                INSERT INTO technicians (
                    employee_code, name, region, phone, commune, team,
                    company_name, union_name, supervisor_name, supervisor_id,
                    center_name, is_active, blood_group, allergies,
                    art_provider, emergency_number, profile_photo_path
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
                """,
                (
                    safe_code, safe_name, safe_region, safe_phone, safe_commune, safe_team,
                    safe_company, safe_union, safe_supervisor_name, safe_supervisor_id,
                    safe_center, safe_active, safe_blood_group, safe_allergies,
                    safe_art_provider, safe_emergency_number, safe_profile_photo,
                ),
            )
            row = cursor.fetchone()
            connection.commit()
            return (row["id"] if isinstance(row, dict) else row[0]) if row else None
        cursor = connection.execute(
            """
            INSERT INTO technicians (
                employee_code, name, region, phone, commune, team,
                company_name, union_name, supervisor_name, supervisor_id,
                center_name, is_active, blood_group, allergies,
                art_provider, emergency_number, profile_photo_path
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                safe_code, safe_name, safe_region, safe_phone, safe_commune, safe_team,
                safe_company, safe_union, safe_supervisor_name, safe_supervisor_id,
                safe_center, safe_active, safe_blood_group, safe_allergies,
                safe_art_provider, safe_emergency_number, safe_profile_photo,
            ),
        )
        connection.commit()
        return cursor.lastrowid
    except Exception as exc:
        msg = str(exc).lower()
        if "unique" in msg or "duplicate" in msg:
            raise ValueError("Ya existe un técnico con ese legajo.") from exc
        raise


def update_technician(
    technician_id,
    employee_code=None,
    name=None,
    region=None,
    phone=None,
    commune=None,
    team=None,
    company_name=None,
    union_name=None,
    supervisor_name=None,
    supervisor_id=None,
    center_name=None,
    is_active=None,
    blood_group=None,
    allergies=None,
    art_provider=None,
    emergency_number=None,
    profile_photo_path=None,
    clear_profile_photo=False,
):
    existing = fetch_technician_by_id(technician_id)
    if not existing:
        raise ValueError("Técnico no encontrado.")
    if employee_code is None:
        safe_code = existing.get("employee_code")
    else:
        safe_code = " ".join((employee_code or "").strip().split())
        if not safe_code:
            raise ValueError("El legajo no puede quedar vacío.")
    safe_name = " ".join((name if name is not None else existing.get("name") or "").strip().split()) or existing.get("name")
    safe_region = " ".join((region if region is not None else existing.get("region") or "").strip().split()) or existing.get("region")
    if not safe_region:
        raise ValueError("La región no puede quedar vacía.")
    safe_phone = (phone if phone is not None else existing.get("phone"))
    safe_commune = (commune if commune is not None else existing.get("commune"))
    safe_team = (team if team is not None else existing.get("team"))
    safe_company = (company_name if company_name is not None else existing.get("company_name"))
    safe_union = (union_name if union_name is not None else existing.get("union_name"))
    safe_center = (center_name if center_name is not None else existing.get("center_name"))
    if supervisor_id is None and supervisor_name is None:
        safe_supervisor_id = existing.get("supervisor_id")
        safe_supervisor_name = existing.get("supervisor_name")
    else:
        safe_supervisor_id = int(supervisor_id) if supervisor_id not in (None, "") else None
        safe_supervisor_name = " ".join((supervisor_name or "").strip().split()) or None
        if safe_supervisor_id and not safe_supervisor_name:
            row = get_db().execute("SELECT name FROM supervisors WHERE id = ?", (safe_supervisor_id,)).fetchone()
            if row:
                safe_supervisor_name = row["name"] if isinstance(row, dict) else row[0]
        elif safe_supervisor_name and not safe_supervisor_id:
            safe_supervisor_id = ensure_supervisor(safe_supervisor_name)
    if is_active is None:
        safe_active = existing.get("is_active")
    else:
        safe_active = 1 if _normalize_bool(is_active) else 0
    safe_blood_group = None
    if blood_group is not None:
        safe_blood_group = (blood_group or "").strip() or None
    else:
        safe_blood_group = existing.get("blood_group")
    safe_allergies = None
    if allergies is not None:
        safe_allergies = (allergies or "").strip() or None
    else:
        safe_allergies = existing.get("allergies")
    safe_art_provider = None
    if art_provider is not None:
        safe_art_provider = (art_provider or "").strip() or None
    else:
        safe_art_provider = existing.get("art_provider")
    safe_emergency_number = None
    if emergency_number is not None:
        safe_emergency_number = (emergency_number or "").strip() or None
    else:
        safe_emergency_number = existing.get("emergency_number")
    if clear_profile_photo:
        safe_profile_photo = None
    elif profile_photo_path is not None:
        safe_profile_photo = (profile_photo_path or "").strip() or None
    else:
        safe_profile_photo = existing.get("profile_photo_path")
    connection = get_db()
    try:
        connection.execute(
            """
            UPDATE technicians
            SET employee_code=?, name=?, region=?, phone=?, commune=?, team=?,
                company_name=?, union_name=?, supervisor_name=?, supervisor_id=?,
                center_name=?, is_active=?, blood_group=?, allergies=?,
                art_provider=?, emergency_number=?, profile_photo_path=?
            WHERE id=?
            """,
            (
                safe_code, safe_name, safe_region, safe_phone, safe_commune, safe_team,
                safe_company, safe_union, safe_supervisor_name, safe_supervisor_id,
                safe_center, safe_active, safe_blood_group, safe_allergies,
                safe_art_provider, safe_emergency_number, safe_profile_photo,
                int(technician_id),
            ),
        )
        connection.commit()
        return True
    except Exception as exc:
        msg = str(exc).lower()
        if "unique" in msg or "duplicate" in msg:
            raise ValueError("Ya existe un técnico con ese legajo.") from exc
        raise


def fetch_technician_by_employee_code(code):
    safe_code = " ".join((code or "").strip().split())
    if not safe_code:
        return None
    row = get_db().execute(
        "SELECT * FROM technicians WHERE employee_code = ?",
        (safe_code,),
    ).fetchone()
    return dict(row) if row else None


def toggle_technician_active(technician_id):
    connection = get_db()
    connection.execute(
        """
        UPDATE technicians
        SET is_active = CASE WHEN COALESCE(is_active, 1) = 1 THEN 0 ELSE 1 END
        WHERE id = ?
        """,
        (int(technician_id),),
    )
    connection.commit()
    return fetch_technician_by_id(technician_id)


def ensure_technician_badge_token(technician_id):
    existing = fetch_technician_by_id(technician_id)
    if not existing:
        return None
    token = existing.get("badge_share_token")
    if token:
        return token
    token = generate_badge_share_token()
    connection = get_db()
    connection.execute(
        "UPDATE technicians SET badge_share_token = ? WHERE id = ?",
        (token, int(technician_id)),
    )
    connection.commit()
    return token


def regenerate_technician_badge_token(technician_id):
    token = generate_badge_share_token()
    connection = get_db()
    connection.execute(
        "UPDATE technicians SET badge_share_token = ? WHERE id = ?",
        (token, int(technician_id)),
    )
    connection.commit()
    return token


def fetch_technician_by_badge_share_token(token):
    safe_token = str(token or "").strip().upper()
    if not safe_token:
        return None
    row = get_db().execute(
        "SELECT * FROM technicians WHERE badge_share_token = ?",
        (safe_token,),
    ).fetchone()
    return dict(row) if row else None


def get_or_create_technician_user(technician, default_password, must_change=True):
    if not technician:
        return None
    existing_user = fetch_user_by_technician_id(technician["id"])
    if existing_user:
        if not existing_user.get("is_active"):
            return None
        return existing_user

    code = (technician.get("employee_code") or "").strip()
    if not code:
        return None
    username = code
    try:
        user_id = create_user(
            username=username,
            password=default_password,
            role="technician",
            is_active=1,
            technician_id=technician["id"],
            must_change_password=1 if must_change else 0,
        )
    except ValueError:
        return fetch_user_by_username(username)
    return fetch_user_by_id(user_id)


def create_badge_delivery(
    technician_id,
    initiated_by_user_id=None,
    client_phone=None,
    delivery_channel="whatsapp_webshare",
):
    technician = fetch_technician_by_id(technician_id)
    token = technician.get("badge_share_token") if technician else None
    if not token:
        token = ensure_technician_badge_token(technician_id)

    phone_norm = (client_phone or "").strip() or None
    channel_norm = (delivery_channel or "unknown").strip().lower()

    try:
        tid = int(technician_id)
        connection = get_db()
        ph_pg = "%s" if is_postgres() else "?"
        rows = connection.execute(
            f"""
            SELECT id, created_at
            FROM technician_badge_deliveries
            WHERE technician_id = {ph_pg}
              AND delivery_channel = {ph_pg}
              AND COALESCE(client_phone, '') = COALESCE({ph_pg}, COALESCE(client_phone, ''))
              AND share_confirmed_at IS NULL
              AND share_cancelled_at IS NULL
              AND created_at >= datetime('now', '-120 seconds')
            ORDER BY COALESCE(created_at, '1970-01-01') DESC
            LIMIT 1
            """,
            (tid, channel_norm, phone_norm if phone_norm else None),
        ).fetchall()
        if rows:
            r = rows[0] if isinstance(rows[0], dict) else dict(rows[0])
            return {
                "id": int(r.get("id")),
                "technician_id": technician_id,
                "badge_share_token": token,
                "deduplicated": True,
            }
    except Exception:
        pass

    now_expr = "CURRENT_TIMESTAMP"
    insert_sql = """
        INSERT INTO technician_badge_deliveries
            (technician_id, badge_share_token, initiated_by_user_id, client_phone, delivery_channel, share_confirmed_at, share_cancelled_at)
        VALUES (?, ?, ?, ?, ?, NULL, NULL)
    """
    params = (
        int(technician_id),
        token,
        initiated_by_user_id,
        phone_norm,
        channel_norm,
    )
    connection = get_db()
    if is_postgres():
        cursor = connection.execute(insert_sql + " RETURNING id", params)
        row = cursor.fetchone()
        delivery_id = (row["id"] if isinstance(row, dict) else row[0]) if row else None
    else:
        cursor = connection.execute(insert_sql, params)
        delivery_id = cursor.lastrowid
    connection.commit()
    return {
        "id": delivery_id,
        "technician_id": technician_id,
        "badge_share_token": token,
    }


def confirm_badge_delivery_share(delivery_id):
    if not delivery_id:
        return
    now_expr = "CURRENT_TIMESTAMP"
    get_db().execute(
        f"UPDATE technician_badge_deliveries SET share_confirmed_at = {now_expr} WHERE id = ? AND share_confirmed_at IS NULL",
        (int(delivery_id),),
    ).connection.commit()


def cancel_badge_delivery_share(delivery_id):
    if not delivery_id:
        return
    now_expr = "CURRENT_TIMESTAMP"
    get_db().execute(
        f"UPDATE technician_badge_deliveries SET share_cancelled_at = {now_expr} WHERE id = ? AND share_cancelled_at IS NULL",
        (int(delivery_id),),
    ).connection.commit()


def record_badge_view(technician_id=None, badge_share_token=None, ip=None, user_agent=None, view_type=None):
    token = (badge_share_token or "").strip().upper() or None
    ip_h = hash_ip(ip)
    ua = str(user_agent or "")[:300] or None
    vt = str(view_type or "")[:80] or None
    db = get_db()
    try:
        db.execute(
            """
            INSERT INTO technician_badge_views (technician_id, badge_share_token, ip_hash, user_agent)
            VALUES (?, ?, ?, ?)
            """,
            (technician_id, token, ip_h, ua),
        )
        db.commit()
    except Exception:
        try: db.rollback()
        except Exception: pass
        from flask import current_app
        try:
            current_app.logger.warning("record_badge_view INSERT falló (ignorando). tech=%s token=%s vt=%s", technician_id, (token or "")[:20], vt)
        except Exception:
            pass


def _norm_str(s, max_len=None):
    v = str(s or "").strip().lower()
    while "  " in v:
        v = v.replace("  ", " ")
    v = v.replace(",", "").replace("-", "").replace(".", "")
    if max_len:
        v = v[:max_len]
    return v or None


def find_existing_client_confirmation(badge_share_token, client_name=None, client_phone=None, window_hours=24, exclude_delivery_id=None):
    token = (badge_share_token or "").strip().upper() or None
    if not token:
        return None
    name_norm = _norm_str(client_name, 200)
    phone_norm = _norm_str(client_phone, 60)
    if not name_norm and not phone_norm:
        return None
    cutoff = (datetime.utcnow() - timedelta(hours=window_hours)).strftime("%Y-%m-%d %H:%M:%S")
    ph = "%s" if is_postgres() else "?"
    where = [
        f"badge_share_token = {ph}",
        "delivery_channel = 'client_confirmation_public'",
        f"client_confirmed_at >= {ph}",
    ]
    args = [token, cutoff]
    or_terms = []
    if name_norm:
        or_terms.append(f"LOWER(TRIM(COALESCE(client_name, ''))) = {ph}")
        args.append(name_norm)
    if phone_norm:
        or_terms.append(f"LOWER(TRIM(COALESCE(client_phone, ''))) = {ph}")
        args.append(phone_norm)
    if not or_terms:
        return None
    where.append("(" + " OR ".join(or_terms) + ")")
    if exclude_delivery_id:
        try:
            where.append(f"id != {ph}")
            args.append(int(exclude_delivery_id))
        except (TypeError, ValueError):
            pass
    sql = f"""
        SELECT id, technician_id, badge_share_token, client_name, client_company, client_phone, client_confirmed_at, created_at
        FROM technician_badge_deliveries
        WHERE {" AND ".join(where)}
        ORDER BY client_confirmed_at DESC
        LIMIT 1
    """
    try:
        row = get_db().execute(sql, args).fetchone()
    except Exception:
        return None
    return dict(row) if row else None


def confirm_badge_client_for_token(badge_share_token, client_name, client_company=None, client_phone=None, ip=None, user_agent=None, desired_delivery_id=None):
    token = (badge_share_token or "").strip().upper() or None
    if not token:
        return None
    tech = fetch_technician_by_badge_share_token(token)
    if not tech:
        return None
    tech_id = int(tech["id"])
    already_confirmed = False
    # Ensure columns en technician_badge_deliveries (evita SQL error "no such column")
    try:
        db = get_db()
        if not is_postgres():
            add_column_if_missing(db, "technician_badge_deliveries", "client_ip_hash", "TEXT")
            add_column_if_missing(db, "technician_badge_deliveries", "client_user_agent", "TEXT")
            add_column_if_missing(db, "technician_badge_deliveries", "share_confirmed_at", "TEXT")
            add_column_if_missing(db, "technician_badge_deliveries", "share_cancelled_at", "TEXT")
            add_column_if_missing(db, "technician_badge_deliveries", "delivery_channel", "TEXT")
        else:
            try: db.execute("ALTER TABLE technician_badge_deliveries ADD COLUMN IF NOT EXISTS client_ip_hash TEXT")
            except Exception: pass
            try: db.execute("ALTER TABLE technician_badge_deliveries ADD COLUMN IF NOT EXISTS client_user_agent TEXT")
            except Exception: pass
            try: db.execute("ALTER TABLE technician_badge_deliveries ADD COLUMN IF NOT EXISTS share_confirmed_at TEXT")
            except Exception: pass
            try: db.execute("ALTER TABLE technician_badge_deliveries ADD COLUMN IF NOT EXISTS share_cancelled_at TEXT")
            except Exception: pass
            try: db.execute("ALTER TABLE technician_badge_deliveries ADD COLUMN IF NOT EXISTS delivery_channel TEXT")
            except Exception: pass
        db.commit()
    except Exception:
        from flask import current_app
        current_app.logger.exception("ensure_columns technician_badge_deliveries falló")
    name = str(client_name or "").strip()[:200] or None
    company = str(client_company or "").strip()[:250] or None
    phone = str(client_phone or "").strip()[:60] or None
    if not name:
        return None

    desired_id_int = None
    try:
        desired_id_int = int(desired_delivery_id) if desired_delivery_id is not None else None
    except (TypeError, ValueError):
        desired_id_int = None

    # Si viene delivery_id explícito, verificar primero si ESTA delivery ya está confirmada (más restrictivo)
    if desired_id_int:
        ph = "%s" if is_postgres() else "?"
        try:
            row = get_db().execute(
                f"SELECT id, technician_id, client_confirmed_at FROM technician_badge_deliveries WHERE id = {ph}",
                (desired_id_int,),
            ).fetchone()
            if row:
                d_row = dict(row)
                if int(d_row.get("technician_id") or 0) == tech_id and d_row.get("client_confirmed_at"):
                    already_confirmed = True
                    return {
                        "delivery_id": desired_id_int,
                        "client_confirmed_at": d_row["client_confirmed_at"],
                        "technician_id": tech_id,
                        "already_confirmed": True,
                        "existing": d_row,
                    }
        except Exception:
            pass

    # ================================================================
    # BUG 13 FIX: Buscar confirmación previa SÓLO si NO hay delivery explícita (legacy)
    # Cuando desired_id_int viene por ?d=140 → queremos confirmar ESTA entrega exacta,
    # aunque el cliente ya haya confirmado OTRA entrega (#107) hace horas.
    # La otra entrega pertenece a otra OT y es irrelevante para la actual.
    # ================================================================
    if not desired_id_int:
        existing = find_existing_client_confirmation(
            token,
            client_name=name,
            client_phone=phone,
            window_hours=24,
            exclude_delivery_id=None,
        )
        if existing:
            already_confirmed = True
            from flask import current_app
            current_app.logger.info(
                "confirm_badge_client_for_token LEGACY_MODE (sin delivery_id): found existing id=%s tech=%s name=%s",
                existing.get("id"), tech_id, (name or "")[:60],
            )
            return {
                "delivery_id": int(existing["id"]),
                "client_confirmed_at": existing["client_confirmed_at"],
                "technician_id": tech_id,
                "already_confirmed": True,
                "existing": existing,
            }
    else:
        # Modo explícito desired_id_int: SOLO usamos find_existing para info/log, NUNCA para early return.
        # La confirmación de una entrega distinta NO cancela la necesidad de actualizar la delivery actual
        desired_check_row = None
        try:
            ph = "%s" if is_postgres() else "?"
            desired_check_row = dict(get_db().execute(
                f"SELECT id, client_confirmed_at FROM technician_badge_deliveries WHERE id = {ph} AND technician_id = {ph}",
                (desired_id_int, tech_id),
            ).fetchone() or {})
        except Exception:
            desired_check_row = {}
        if not desired_check_row:
            # Delivery deseada no existe para este técnico → fallthrough a insert legacy
            from flask import current_app
            current_app.logger.warning(
                "confirm_badge_client_for_token DELIVERY_DESADA_NO_EXISTE tech=%s desired_id=%s name=%s",
                tech_id, desired_id_int, (name or "")[:60],
            )
        else:
            existing_other = find_existing_client_confirmation(
                token,
                client_name=name,
                client_phone=phone,
                window_hours=24,
                exclude_delivery_id=desired_id_int,
            )
            if existing_other:
                from flask import current_app
                current_app.logger.info(
                    "confirm_badge_client_for_token MODO_DESIRED tech=%s desired=%s detectó confirmación OTRA entrega id=%s (%s) → CONTINUAMOS flujo normal para confirmar desired (NO early return BUG13 FIX)",
                    tech_id, desired_id_int, existing_other.get("id"), existing_other.get("client_confirmed_at"),
                )

    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    db = get_db()
    ph = "%s" if is_postgres() else "?"
    ip_hash = hash_ip(ip) if ip else None
    ua = (user_agent or "").strip() or None
    delivery_id = None

    # RUTA ESPECÍFICA (delivery_id informado): actualizar SOLAMENTE esa delivery, sin bulk update
    if desired_id_int:
        try:
            cur = db.execute(
                f"""
                UPDATE technician_badge_deliveries
                   SET client_name = {ph},
                       client_company = {ph},
                       client_confirmed_at = {ph},
                       client_phone = COALESCE({ph}, client_phone),
                       client_ip_hash = COALESCE({ph}, client_ip_hash),
                       client_user_agent = COALESCE({ph}, client_user_agent),
                       delivery_channel = CASE
                           WHEN delivery_channel IS NULL OR delivery_channel = ''
                           THEN 'client_confirmation_public'
                           ELSE delivery_channel
                       END
                 WHERE id = {ph}
                   AND technician_id = {ph}
                """,
                (name, company, now, phone, ip_hash, ua, desired_id_int, tech_id),
            )
            db.commit()
            delivery_id = desired_id_int
        except Exception:
            db.rollback()
            from flask import current_app
            current_app.logger.exception("confirm_badge_client_for_token UPDATE delivery_id=%s falló", desired_id_int)
            delivery_id = None

    # RUTA RETROCOMPATIBLE (sin delivery_id): insert + bulk update 72h
    if not delivery_id:
        cur = db.execute(
            f"""
            INSERT INTO technician_badge_deliveries
                (technician_id, badge_share_token, delivery_channel,
                 client_phone, client_name, client_company, client_confirmed_at,
                 client_ip_hash, client_user_agent)
            VALUES ({ph}, {ph}, 'client_confirmation_public', {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
            """,
            (tech_id, token, phone, name, company, now, ip_hash, ua),
        )
        delivery_id = cur.lastrowid
        if is_postgres() and (not delivery_id or delivery_id == 0):
            try:
                delivery_id = (db.execute("SELECT LASTVAL() AS id").fetchone() or {}).get("id")
            except Exception:
                delivery_id = None
        db.commit()

        # Propagación bulk 72h solo si no había delivery_id
        window = (datetime.utcnow() - timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S")
        try:
            db.execute(
                f"""
                UPDATE technician_badge_deliveries
                   SET client_name = {ph},
                       client_company = {ph},
                       client_confirmed_at = {ph},
                       client_phone = COALESCE({ph}, client_phone),
                       client_ip_hash = COALESCE({ph}, client_ip_hash),
                       client_user_agent = COALESCE({ph}, client_user_agent)
                 WHERE technician_id = {ph}
                   AND COALESCE(created_at, '1970-01-01') >= {ph}
                   AND (client_confirmed_at IS NULL OR client_confirmed_at = '')
                   AND id != {ph}
                """,
                (name, company, now, phone, ip_hash, ua, tech_id, window, int(delivery_id or 0)),
            )
            db.commit()
        except Exception:
            db.rollback()
            from flask import current_app
            current_app.logger.exception("confirm_badge_client_for_token UPDATE bulk falló tech=%s", tech_id)

    try:
        record_badge_view(
            technician_id=tech_id,
            badge_share_token=token,
            ip=ip,
            user_agent=user_agent,
            view_type="client_confirmation",
        )
    except Exception:
        try:
            from flask import current_app
            current_app.logger.exception("record_badge_view exception (non-fatal, continuing) tech=%s token=%s", tech_id, token)
        except Exception:
            pass
    # ===== VINCULACIÓN CON LA OT (ESTE ERA EL BUG CRÍTICO: NUNCA SE LLAMABA A AUTO_LINK) =====
    linked_order_id = None
    try:
        if delivery_id:
            from flask import current_app
            current_app.logger.info(
                "confirm_badge_client_for_token tech=%s delivery=%s desired_id=%s: invocando auto_link (delivery_id_final=%s)",
                tech_id, delivery_id, desired_id_int, delivery_id,
            )
            linked_order_id = auto_link_client_confirmation_to_order(tech_id, delivery_id, 72)
            if linked_order_id:
                current_app.logger.info(
                    "confirm_badge_client_for_token AUTO_LINK OK: delivery=%s -> order_id=%s",
                    delivery_id, linked_order_id,
                )
            else:
                try:
                    current_app.logger.warning(
                        "confirm_badge_client_for_token AUTO_LINK DEVOLVIÓ NONE: delivery=%s no se vinculó a ninguna OT. tech=%s desired_id=%s already=%s name=%s phone=%s",
                        delivery_id, tech_id, desired_id_int, ("1" if already_confirmed else "0"), (name or '')[:60], (phone or '')[:30],
                    )
                except Exception:
                    pass
    except Exception:
        from flask import current_app
        current_app.logger.exception("confirm_badge_client_for_token auto_link exception tech=%s delivery=%s", tech_id, delivery_id)
    ret = {
        "delivery_id": delivery_id,
        "client_confirmed_at": now,
        "technician_id": tech_id,
        "already_confirmed": False,
        "linked_order_id": linked_order_id,
    }
    current_app.logger.info("confirm_badge_client_for_token FINAL return: %s", ret)
    return ret


def fetch_badge_deliveries_for_technician(technician_id, limit=25):
    try:
        tid = int(technician_id)
    except Exception:
        return []
    rows = get_db().execute(
        """
        SELECT id, created_at, delivery_channel, initiated_by_user_id,
               client_phone, share_confirmed_at, share_cancelled_at,
               client_name, client_company, client_confirmed_at, badge_share_token
        FROM technician_badge_deliveries
        WHERE technician_id = ?
        ORDER BY COALESCE(created_at, '1970-01-01') DESC
        LIMIT ?
        """,
        (tid, int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]


def count_badge_stats_for_technician(technician_id):
    try:
        tid = int(technician_id)
    except Exception:
        return {"deliveries": 0, "client_confirmed": 0, "views": 0, "confirmed_last_7d": 0, "views_last_7d": 0}
    db = get_db()
    total_del = db.execute(
        "SELECT COUNT(*) AS c FROM technician_badge_deliveries WHERE technician_id = ?",
        (tid,),
    ).fetchone()["c"]
    total_conf = db.execute(
        "SELECT COUNT(*) AS c FROM technician_badge_deliveries WHERE technician_id = ? AND client_confirmed_at IS NOT NULL",
        (tid,),
    ).fetchone()["c"]
    total_views = db.execute(
        "SELECT COUNT(*) AS c FROM technician_badge_views WHERE technician_id = ?",
        (tid,),
    ).fetchone()["c"]
    last_7d = (datetime.utcnow() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    conf_l7 = db.execute(
        "SELECT COUNT(*) AS c FROM technician_badge_deliveries WHERE technician_id = ? AND client_confirmed_at >= ?",
        (tid, last_7d),
    ).fetchone()["c"]
    views_l7 = db.execute(
        "SELECT COUNT(*) AS c FROM technician_badge_views WHERE technician_id = ? AND viewed_at >= ?",
        (tid, last_7d),
    ).fetchone()["c"]
    return {
        "deliveries": int(total_del or 0),
        "client_confirmed": int(total_conf or 0),
        "views": int(total_views or 0),
        "confirmed_last_7d": int(conf_l7 or 0),
        "views_last_7d": int(views_l7 or 0),
    }


# -----------------------------------------------------------------------------
# Technician Orders (OT) — CRUD + search
# -----------------------------------------------------------------------------

def _order_cols_sqlite():
    return "id, created_at, updated_at, technician_id, ot_number, client_name, client_address, client_phone, notes, badge_delivery_id, photo_1_path, photo_2_path, photo_3_path, edoc_pdf_path"


def _row_to_order(row):
    if not row:
        return None
    d = dict(row) if not isinstance(row, dict) else row
    for k in ("id", "technician_id", "badge_delivery_id"):
        if d.get(k) is not None:
            try:
                d[k] = int(d[k])
            except (TypeError, ValueError):
                pass
    return d


def create_technician_order(technician_id, ot_number, client_name=None, client_address=None, client_phone=None, notes=None, badge_delivery_id=None):
    try:
        tid = int(technician_id)
    except (TypeError, ValueError):
        raise ValueError("Técnico inválido.")
    ot = str(ot_number or "").strip()
    if len(ot) < 3:
        raise ValueError("El número de OT debe tener al menos 3 caracteres.")
    if len(ot) > 64:
        raise ValueError("El número de OT es demasiado largo.")
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    ph = "%s" if is_postgres() else "?"
    db = get_db()
    # pre check unique (no rompe Integrity a nivel user)
    dup = db.execute(
        f"SELECT id FROM technician_orders WHERE technician_id = {ph} AND UPPER(TRIM(ot_number)) = {ph} LIMIT 1",
        (tid, ot.upper()),
    ).fetchone()
    if dup:
        raise ValueError("Ya existe una Orden con ese número de OT para este técnico.")
    cur = db.execute(
        f"""
        INSERT INTO technician_orders
            (created_at, updated_at, technician_id, ot_number, client_name, client_address, client_phone, notes, badge_delivery_id)
        VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
        """,
        (now, now, tid, ot,
         str(client_name or "").strip()[:200] or None,
         str(client_address or "").strip()[:250] or None,
         str(client_phone or "").strip()[:60] or None,
         (str(notes or "").strip()[:2000] or None),
         badge_delivery_id),
    )
    db.commit()
    return int(cur.lastrowid)


def update_technician_order(order_id, technician_id=None, **fields):
    try:
        oid = int(order_id)
    except (TypeError, ValueError):
        raise ValueError("Orden inválida.")
    allowed = {"client_name", "client_address", "client_phone", "notes", "badge_delivery_id",
               "photo_1_path", "photo_2_path", "photo_3_path", "edoc_pdf_path"}
    updates = {k: fields[k] for k in fields if k in allowed}
    if not updates:
        return False
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    updates["updated_at"] = now
    ph = "%s" if is_postgres() else "?"
    sets = ", ".join(f"{k} = {ph}" for k in updates.keys())
    params = list(updates.values())
    params.append(oid)
    where = f"id = {ph}"
    if technician_id is not None:
        try:
            tid = int(technician_id)
            params.append(tid)
            where += f" AND technician_id = {ph}"
        except (TypeError, ValueError):
            return False
    db = get_db()
    cur = db.execute(f"UPDATE technician_orders SET {sets} WHERE {where}", params)
    db.commit()
    return (cur.rowcount or 0) > 0


def fetch_technician_order_by_id(order_id):
    try:
        oid = int(order_id)
    except (TypeError, ValueError):
        return None
    row = get_db().execute(
        f"SELECT {_order_cols_sqlite()} FROM technician_orders WHERE id = ?",
        (oid,),
    ).fetchone()
    return _row_to_order(row)


def fetch_technician_order_by_ot(ot_number, technician_id=None):
    ot = str(ot_number or "").strip()
    if not ot:
        return None
    ph = "%s" if is_postgres() else "?"
    sql = f"SELECT {_order_cols_sqlite()} FROM technician_orders WHERE UPPER(TRIM(ot_number)) = {ph}"
    args = [ot.upper()]
    if technician_id is not None:
        try:
            args.append(int(technician_id))
        except (TypeError, ValueError):
            return None
        sql += f" AND technician_id = {ph}"
    sql += " ORDER BY created_at DESC LIMIT 1"
    row = get_db().execute(sql, args).fetchone()
    return _row_to_order(row)


def _apply_supervisor_orders_scope(sql_base, params, supervisor_scope_names):
    if supervisor_scope_names is None:
        return sql_base, params
    ph = "%s" if is_postgres() else "?"
    has_where = " WHERE " in sql_base
    if has_where:
        connector = " AND"
    else:
        connector = " WHERE"
    if not supervisor_scope_names:
        sql_base += f"{connector} 1 = 0"
        return sql_base, params
    placeholders = ",".join([ph] * len(supervisor_scope_names))
    params.extend(list(supervisor_scope_names))
    sql_base += (
        f"{connector} EXISTS (SELECT 1 FROM technicians t WHERE t.id = technician_orders.technician_id"
        f" AND UPPER(TRIM(COALESCE(t.supervisor_name,''))) IN ({placeholders}))"
    )
    return sql_base, params


def list_technician_orders(technician_id=None, q=None, ot_number=None, page=1, per_page=20,
                           supervisor_scope_names=None):
    page = max(1, int(page or 1))
    per_page = min(200, max(1, int(per_page or 20)))
    offset = (page - 1) * per_page
    ph = "%s" if is_postgres() else "?"
    params = []
    where = []
    if technician_id is not None:
        try:
            where.append(f"technician_id = {ph}")
            params.append(int(technician_id))
        except (TypeError, ValueError):
            return {"rows": [], "total": 0, "page": page, "per_page": per_page}
    ot_exact = str(ot_number or "").strip()
    if ot_exact:
        where.append(f"UPPER(TRIM(ot_number)) LIKE {ph}")
        params.append(f"%{ot_exact.upper()}%")
    qq = str(q or "").strip()
    if qq:
        like = f"%{qq.upper()}%"
        where.append(
            f"("
            f"UPPER(TRIM(ot_number)) LIKE {ph} OR "
            f"UPPER(TRIM(COALESCE(client_name,''))) LIKE {ph} OR "
            f"UPPER(TRIM(COALESCE(client_address,''))) LIKE {ph} OR "
            f"UPPER(TRIM(COALESCE(client_phone,''))) LIKE {ph}"
            f")"
        )
        params.extend([like, like, like, like])
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    base_sql = f"FROM technician_orders {where_sql}"
    base_sql, params_count = _apply_supervisor_orders_scope(base_sql, params, supervisor_scope_names)
    total_row = get_db().execute(f"SELECT COUNT(*) AS c {base_sql}", params_count).fetchone()
    total = int(total_row["c"]) if total_row else 0
    # scope params are appended twice → use params_count list for the next query too
    rows_sql = f"""
        SELECT {_order_cols_sqlite()},
               (SELECT t.name FROM technicians t WHERE t.id = technician_orders.technician_id) AS technician_name,
               (SELECT t.employee_code FROM technicians t WHERE t.id = technician_orders.technician_id) AS technician_employee_code
        {base_sql}
        ORDER BY created_at DESC
        LIMIT {ph} OFFSET {ph}
    """
    rows_params = list(params_count) + [per_page, offset]
    rows = get_db().execute(rows_sql, rows_params).fetchall()
    return {
        "rows": [_row_to_order(r) for r in (rows or [])],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": ((total + per_page - 1) // per_page) if total else 0,
    }


def fetch_technician_orders_stats(technician_id):
    try:
        tid = int(technician_id)
    except Exception:
        return {"total": 0, "with_photos": 0, "with_edoc": 0, "last_30d": 0}
    last_30d = (datetime.utcnow() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    row = get_db().execute(
        """
        SELECT
          COUNT(*) AS c,
          SUM(CASE WHEN (photo_1_path IS NOT NULL AND photo_2_path IS NOT NULL AND photo_3_path IS NOT NULL) THEN 1 ELSE 0 END) AS cp,
          SUM(CASE WHEN edoc_pdf_path IS NOT NULL THEN 1 ELSE 0 END) AS ce,
          SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS c30
        FROM technician_orders WHERE technician_id = ?
        """,
        (last_30d, tid),
    ).fetchone()
    return {
        "total": int(row["c"] or 0) if row else 0,
        "with_photos": int(row["cp"] or 0) if row else 0,
        "with_edoc": int(row["ce"] or 0) if row else 0,
        "last_30d": int(row["c30"] or 0) if row else 0,
    }


def _complete_flag_sqlite():
    return "CASE WHEN (photo_1_path IS NOT NULL AND photo_2_path IS NOT NULL AND photo_3_path IS NOT NULL AND edoc_pdf_path IS NOT NULL) THEN 1 ELSE 0 END"


def fetch_orders_today_summary(supervisor_scope_names=None, technician_id=None):
    """
    Devuelve un resumen de lo hecho HOY por los técnicos (dentro de scope supervisor):
      total_orders: ordenes creadas HOY
      total_completed:  ordenes COMPLETAS (3 fotos + E-DOC) HOY
      total_incomplete: ordenes INCOMPLETAS HOY
      active_technicians: cuantos tecnicos distintos cargaron al menos 1 orden HOY
    """
    ph = "%s" if is_postgres() else "?"
    # Date trunc compatible dual: SQLite DATE() works on 'YYYY-MM-DD HH:MM:SS' strings, Postgres DATE() same.
    date_today_str = datetime.utcnow().strftime("%Y-%m-%d")
    params = []
    base = " FROM technician_orders WHERE (DATE(created_at) = DATE(" + ph + "))"
    params.append(date_today_str)
    if technician_id is not None:
        try:
            base += f" AND technician_id = {ph}"
            params.append(int(technician_id))
        except (TypeError, ValueError):
            pass
    # Scope supervisor
    if supervisor_scope_names is not None:
        if not supervisor_scope_names:
            base += " AND 1 = 0"
        else:
            placeholders = ",".join([ph] * len(supervisor_scope_names))
            params.extend(list(supervisor_scope_names))
            base += (
                f" AND EXISTS (SELECT 1 FROM technicians t WHERE t.id = technician_orders.technician_id"
                f" AND UPPER(TRIM(COALESCE(t.supervisor_name,''))) IN ({placeholders}))"
            )
    row = get_db().execute(
        f"SELECT COUNT(*) AS total, "
        f"  SUM({_complete_flag_sqlite()}) AS completed, "
        f"  COUNT(DISTINCT technician_id) AS techs "
        f"{base}",
        params,
    ).fetchone()
    total = int(row["total"] or 0) if row else 0
    completed = int(row["completed"] or 0) if row else 0
    techs = int(row["techs"] or 0) if row else 0
    return {
        "total_orders": total,
        "total_completed": completed,
        "total_incomplete": max(0, total - completed),
        "active_technicians": techs,
        "day": date_today_str,
    }


def _normalize_legajo(value):
    """Normaliza un legajo a string entero, sin decimales ('206.0' -> '206')."""
    raw = str(value or "").strip()
    if raw.endswith(".0"):
        raw = raw[:-2]
    return raw


def sync_si_orders_for_technician_day(technician_id, day=None):
    """Auto-asigna al técnico las OT del Sistema Integral del día.

    Toma el legajo del técnico (technicians.employee_code) y busca en
    si_ot_realizadas las OT con tecA = legajo para el día indicado. Por cada OT
    que todavía no tenga fila en technician_orders se crea una (sin pisar datos
    ya editados por el técnico). Devuelve las technician_orders del técnico de ese día.
    """
    try:
        tid = int(technician_id)
    except (TypeError, ValueError):
        return []
    tech = fetch_technician_by_id(tid)
    if not tech:
        return []
    legajo = _normalize_legajo(tech.get("employee_code"))
    if not legajo:
        return []

    if not day:
        day = datetime.utcnow().strftime("%Y-%m-%d")
    day = str(day)[:10]

    db = get_db()
    ph = "%s" if is_postgres() else "?"

    # OT del SI asignadas al técnico (tecA = legajo) para el día.
    try:
        si_rows = db.execute(
            f"""
            SELECT n_ot, direccion, cliente_nombre, cliente_tel
            FROM si_ot_realizadas
            WHERE CAST(tecA AS TEXT) = {ph}
              AND CAST(fecha_tec AS TEXT) LIKE {ph}
            """,
            (legajo, f"{day}%"),
        ).fetchall()
    except Exception:
        _db_rollback_safe()
        si_rows = []

    if si_rows:
        for row in si_rows:
            n_ot = str(row["n_ot"] or "").strip()
            if not n_ot:
                continue
            try:
                # create_technician_order ya valida y evita duplicados por (técnico, OT).
                create_technician_order(
                    technician_id=tid,
                    ot_number=n_ot,
                    client_name=(str(row["cliente_nombre"] or "").strip() or None),
                    client_address=(str(row["direccion"] or "").strip() or None),
                    client_phone=(str(row["cliente_tel"] or "").strip() or None),
                )
            except ValueError:
                # OT ya existente para el técnico (o número inválido): se omite.
                continue
            except Exception:
                _db_rollback_safe()

    # Devolver las OT del técnico del día.
    try:
        rows = db.execute(
            f"""
            SELECT {_order_cols_sqlite()}
            FROM technician_orders
            WHERE technician_id = {ph} AND CAST(created_at AS TEXT) LIKE {ph}
            ORDER BY id DESC
            """,
            (tid, f"{day}%"),
        ).fetchall()
    except Exception:
        _db_rollback_safe()
        return []
    return [_row_to_order(r) for r in (rows or [])]


def fetch_orders_grouped_by_technician(today_only=True, q=None, ot_number=None, supervisor_scope_names=None, technician_id=None, page=1, per_page=50, date_from=None, date_to=None, status_filter=None):
    """
    Devuelve una LISTA GRUPAL:
      [ { technician_id, name, employee_code, total_orders, completed_orders, incomplete_orders,
          day_groups: [ { date_str, date_label, total_orders, completed_orders, incomplete_orders, rows: [...] } ],
          rows: [...] (legacy, todos los rows del técnico para vistas antiguas)
        }, ... ]

    Comportamiento filtro HOY por defecto (today_only=True):
      - Solo ordenes donde DATE(created_at) = HOY
      - PERO si hay busqueda por ot_number EXACTO (o LIKE match solo a OTs de dias anteriores),
        entonces se IGNORA el filtro today_only (el supervisor buscaba una OT archivada).

    Filtros avanzados adicionales:
      - date_from (YYYY-MM-DD): fecha mínima
      - date_to   (YYYY-MM-DD): fecha máxima
      - status_filter: "all" | "complete" | "incomplete"
    """
    page = max(1, int(page or 1))
    per_page = min(1000, max(1, int(per_page or 50)))
    ph = "%s" if is_postgres() else "?"
    date_today_str = datetime.utcnow().strftime("%Y-%m-%d")

    def _norm_date(s):
        if not s:
            return None
        s = str(s).strip()
        if len(s) >= 10:
            s = s[:10]
        import re
        if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
            return s
        return None

    date_from_norm = _norm_date(date_from)
    date_to_norm = _norm_date(date_to)
    status_norm = None
    if status_filter and str(status_filter).lower() in ("complete", "incomplete"):
        status_norm = str(status_filter).lower()

    # Primero determinamos si user BUSCA ALGO FUERA DE HOY → en ese caso hay que DESACTIVAR today_only
    force_disable_today = False
    ot_norm = str(ot_number or "").strip()
    q_norm = str(q or "").strip()
    # Si hay filtros de fecha explícitos → forzamos desactivar today_only
    if date_from_norm or date_to_norm:
        force_disable_today = True
    if status_norm:
        force_disable_today = True or force_disable_today
    if (ot_norm or q_norm) and today_only and not force_disable_today:
        q_search = f"%{(ot_norm or q_norm).upper()}%"
        search_sql = (
            f"FROM technician_orders WHERE ("
            f"UPPER(TRIM(ot_number)) LIKE {ph} OR "
            f"UPPER(TRIM(COALESCE(client_name,''))) LIKE {ph} OR "
            f"UPPER(TRIM(COALESCE(client_address,''))) LIKE {ph} OR "
            f"UPPER(TRIM(COALESCE(client_phone,''))) LIKE {ph}"
            f")"
        )
        params_search_in = [q_search, q_search, q_search, q_search]
        params_in_today = list(params_search_in) + [date_today_str]
        row_in = get_db().execute(
            f"SELECT COUNT(*) AS c {search_sql} AND (DATE(created_at) = DATE({ph}))", params_in_today
        ).fetchone()
        cnt_in = int(row_in["c"] or 0) if row_in else 0
        row_all = get_db().execute(f"SELECT COUNT(*) AS c {search_sql}", params_search_in).fetchone()
        cnt_all = int(row_all["c"] or 0) if row_all else 0
        if cnt_in == 0 and cnt_all > 0:
            force_disable_today = True

    effective_today_only = bool(today_only) and not force_disable_today

    # Base query filter
    filters = []
    params = []
    if effective_today_only:
        filters.append(f"DATE(created_at) = DATE({ph})")
        params.append(date_today_str)
    else:
        if date_from_norm:
            filters.append(f"DATE(created_at) >= DATE({ph})")
            params.append(date_from_norm)
        if date_to_norm:
            filters.append(f"DATE(created_at) <= DATE({ph})")
            params.append(date_to_norm)
    if technician_id is not None:
        try:
            filters.append(f"technician_id = {ph}")
            params.append(int(technician_id))
        except (TypeError, ValueError):
            pass
    if ot_norm:
        filters.append(f"UPPER(TRIM(ot_number)) LIKE {ph}")
        params.append(f"%{ot_norm.upper()}%")
    elif q_norm:
        like = f"%{q_norm.upper()}%"
        filters.append(
            f"("
            f"UPPER(TRIM(ot_number)) LIKE {ph} OR "
            f"UPPER(TRIM(COALESCE(client_name,''))) LIKE {ph} OR "
            f"UPPER(TRIM(COALESCE(client_address,''))) LIKE {ph} OR "
            f"UPPER(TRIM(COALESCE(client_phone,''))) LIKE {ph}"
            f")"
        )
        params.extend([like, like, like, like])

    where_sql = ("WHERE " + " AND ".join(filters)) if filters else ""
    sql_base = f"FROM technician_orders {where_sql}"
    sql_base, params_count = _apply_supervisor_orders_scope(sql_base, params, supervisor_scope_names)

    rows_sql = f"""
        SELECT {_order_cols_sqlite()},
               (SELECT t.name FROM technicians t WHERE t.id = technician_orders.technician_id) AS technician_name,
               (SELECT t.employee_code FROM technicians t WHERE t.id = technician_orders.technician_id) AS technician_employee_code,
               DATE(created_at) AS date_group_key
        {sql_base}
        ORDER BY DATE(created_at) DESC, created_at DESC
        LIMIT {ph}
    """
    rows_params = list(params_count) + [per_page]
    rows = get_db().execute(rows_sql, rows_params).fetchall()
    orders_raw = [dict(r) for r in (rows or [])]

    # Pre-computar is_complete y filtrar por status_filter (post-fetch para SQLite/PG compat)
    orders = []
    for r in orders_raw:
        o = _row_to_order(r)
        o["date_group_key"] = r.get("date_group_key") or (str(o.get("created_at") or "")[:10])
        is_complete = bool(o.get("photo_1_path") and o.get("photo_2_path") and o.get("photo_3_path") and o.get("edoc_pdf_path"))
        o["_is_complete"] = is_complete
        if status_norm == "complete" and not is_complete:
            continue
        if status_norm == "incomplete" and is_complete:
            continue
        orders.append(o)

    # Agrupar por TECHNICIAN_ID
    groups = {}
    order_ids = []
    for o in orders:
        order_ids.append(o["id"])
        tid = int(o["technician_id"] or 0)
        g = groups.get(tid)
        if not g:
            g = {
                "technician_id": tid,
                "technician_name": o.get("technician_name") or "",
                "technician_employee_code": o.get("technician_employee_code") or "",
                "rows": [],
                "day_groups": {},
                "total_orders": 0,
                "completed_orders": 0,
                "incomplete_orders": 0,
            }
            groups[tid] = g
        is_complete = o["_is_complete"]
        g["rows"].append(o)
        g["total_orders"] += 1
        if is_complete:
            g["completed_orders"] += 1
        else:
            g["incomplete_orders"] += 1
        # Sub-grupo por DÍA dentro del técnico
        dk = str(o.get("date_group_key") or "")[:10] or "Sin fecha"
        dg = g["day_groups"].get(dk)
        if not dg:
            dg = {
                "date_str": dk,
                "date_label": _pretty_date_label(dk),
                "total_orders": 0,
                "completed_orders": 0,
                "incomplete_orders": 0,
                "rows": [],
            }
            g["day_groups"][dk] = dg
        dg["rows"].append(o)
        dg["total_orders"] += 1
        if is_complete:
            dg["completed_orders"] += 1
        else:
            dg["incomplete_orders"] += 1

    # Convert day_groups dict → list ordered by date desc
    for g in groups.values():
        day_list = sorted(g["day_groups"].values(), key=lambda d: d["date_str"], reverse=True)
        g["day_groups"] = day_list

    # Convert dict groups to list (preserve creation order: order by most orders desc then name alpha)
    group_list = sorted(
        groups.values(),
        key=lambda g: (-int(g["total_orders"]), (g["technician_name"] or "").lower()),
    )

    # Conteos globales (count total with filters)
    total_row = get_db().execute(f"SELECT COUNT(*) AS c {sql_base}", params_count).fetchone()
    total_rows_all = int(total_row["c"] or 0) if total_row else 0
    summary_total = 0
    summary_completed = 0
    for g in group_list:
        summary_total += g["total_orders"]
        summary_completed += g["completed_orders"]

    return {
        "today_only_active": effective_today_only,
        "day": date_today_str,
        "groups": group_list,
        "total_orders": summary_total,
        "total_completed": summary_completed,
        "total_incomplete": max(0, summary_total - summary_completed),
        "active_technicians": len(group_list),
        "total_rows_db": total_rows_all,
        "technician_id_filter": technician_id,
        "filters_applied": {
            "date_from": date_from_norm,
            "date_to": date_to_norm,
            "status": status_norm,
        },
    }


def _pretty_date_label(date_str):
    """Convierte YYYY-MM-DD a una etiqueta legible tipo 'Hoy', 'Ayer', 'Lun 02 Sep'."""
    sep = "-"
    if not date_str or len(date_str) < 10:
        return date_str or "Sin fecha"
    try:
        from datetime import datetime as _dt
        d = _dt.strptime(date_str[:10], "%Y-%m-%d").date()
        today = datetime.utcnow().date()
        delta = (today - d).days
        if delta == 0:
            return f"Hoy {sep} {date_str}"
        if delta == 1:
            return f"Ayer {sep} {date_str}"
        es_days = ["Lun", "Mar", "Mie", "Jue", "Vie", "Sab", "Dom"]
        es_months = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
        wd = es_days[d.weekday()]
        mn = es_months[d.month - 1]
        return f"{wd} {d.day:02d} {mn} {sep} {date_str}"
    except Exception:
        return date_str


def auto_link_client_confirmation_to_order(technician_id, badge_delivery_id, window_hours=72):
    """
    Después de que el cliente confirma la credencial, asociamos automáticamente la confirmación
    a la OT. Orden de búsqueda:
      a) CASO A (estricto, preferido): Ya existe una OT con technician_orders.badge_delivery_id == badge_delivery_id
         ⇒ esa es la OT correcta, la devolvemos y autopropagamos campos vacíos.
      b) CASO B (fallback suave SIN contaminar): Si el caso A no matchea, buscamos LA ÚLTIMA OT del técnico
         (dentro de window_hours) que AÚN NO TIENE badge_delivery_id ASIGNADA y ADEMÁS client_name está vacío
         ⇒ asignarle badge_delivery_id y propagar campos. Es la OT más probablemente nueva.

    Además: si la confirmación trae datos de cliente (nombre/empresa/teléfono), los propagamos
    AUTOMÁTICAMENTE a la technician_orders vinculada, SÓLO si la OT no tenía ya esos campos cargados
    (no sobreescribimos datos que el técnico cargó manualmente).

    Devuelve el order_id vinculado (o None).
    """
    try:
        tid = int(technician_id)
        did = int(badge_delivery_id)
    except (TypeError, ValueError):
        return None
    ph = "%s" if is_postgres() else "?"
    db = get_db()

    # Levantar datos de la confirmación (badge delivery con client_confirmed_at)
    delivery_data = db.execute(
        f"SELECT client_name, client_company, client_phone, client_confirmed_at FROM technician_badge_deliveries WHERE id = {ph} AND technician_id = {ph} LIMIT 1",
        (did, tid),
    ).fetchone()
    delivery_info = dict(delivery_data) if delivery_data else {}
    d_name = (delivery_info.get("client_name") or "").strip()
    d_addr = (delivery_info.get("client_company") or "").strip()
    d_phone = (delivery_info.get("client_phone") or "").strip()
    if not (d_name or d_addr or d_phone):
        return None

    window = (datetime.utcnow() - timedelta(hours=window_hours)).strftime("%Y-%m-%d %H:%M:%S")

    def _apply_update(rd, order_id):
        if not rd or not order_id:
            return None
        updates = {}
        ot_name = (rd.get("client_name") or "").strip()
        ot_addr = (rd.get("client_address") or "").strip()
        ot_phone = (rd.get("client_phone") or "").strip()
        keys_rd = list(rd.keys())
        ot_bdid = rd.get("badge_delivery_id") if ("badge_delivery_id" in keys_rd) else None
        override_bdid = (rd.get("__override_bdid") is True)
        if d_name and not ot_name:
            updates["client_name"] = d_name[:200]
        if d_addr and not ot_addr:
            updates["client_address"] = d_addr[:250]
        if d_phone and not ot_phone:
            updates["client_phone"] = d_phone[:60]
        # REGLAS badge_delivery_id:
        # 1) Si override_bdid=True (CASO C1): la OT ya tenía bdid PERO esa delivery no tiene confirmación -> sobrescribir si did distinto.
        # 2) Si bdid es NULL/0/empty y did existe: asignar normal.
        needs_set_bdid = False
        if override_bdid:
            try:
                cur_i = int(ot_bdid or 0)
                new_i = int(did or 0)
                if new_i > 0 and cur_i != new_i:
                    needs_set_bdid = True
            except Exception:
                needs_set_bdid = False
        else:
            if (ot_bdid is None or ot_bdid == 0 or str(ot_bdid).strip() == "") and did:
                needs_set_bdid = True
        if needs_set_bdid:
            try:
                updates["badge_delivery_id"] = int(did)
            except Exception:
                pass
        if updates:
            try:
                update_technician_order(order_id, technician_id=tid, **updates)
            except Exception:
                get_db().rollback() if False else None
        return order_id

    # CASO A (estricto): badge_delivery_id coincide exacto (se compartió credencial DESDE la OT)
    found = db.execute(
        f"SELECT id, client_name, client_address, client_phone, badge_delivery_id FROM technician_orders WHERE technician_id = {ph} AND badge_delivery_id = {ph} ORDER BY created_at DESC LIMIT 1",
        (tid, did),
    ).fetchone()
    if found:
        return _apply_update(dict(found), int(found["id"]))

    # CASO B (fallback suave): última OT del técnico, última semana, SIN badge_delivery_id y SIN client_name
    try:
        rows = db.execute(
            f"""
            SELECT id, client_name, client_address, client_phone, badge_delivery_id
              FROM technician_orders
             WHERE technician_id = {ph}
               AND COALESCE(created_at, '1970-01-01') >= {ph}
             ORDER BY
               CASE WHEN badge_delivery_id IS NULL OR badge_delivery_id = '' OR badge_delivery_id = 0 THEN 0 ELSE 1 END ASC,
               CASE WHEN client_name IS NULL OR client_name = '' THEN 0 ELSE 1 END ASC,
               created_at DESC
             LIMIT 3
            """,
            (tid, window),
        ).fetchall()
        for row in rows:
            rd = dict(row)
            ot_bdid = rd.get("badge_delivery_id")
            ot_name = (rd.get("client_name") or "").strip()
            # Asignar sólo si la OT no tenía badge_delivery_id vinculado (evitar sobrescribir otra OT confirmada)
            if ot_bdid is None or str(ot_bdid).strip() == "" or int(ot_bdid or 0) == 0:
                if not ot_name or not (rd.get("client_address") or "").strip():
                    return _apply_update(rd, int(rd["id"]))
    except Exception:
        from flask import current_app
        current_app.logger.exception("auto_link fallback falló tech=%s delivery=%s", tid, did)

    # CASO C (muy agresivo): la OT ya tiene badge_delivery_id PERO la delivery asignada NO tiene client_confirmed_at
    # o la OT simplemente no tiene client_name/client_address → reasignar A ESTA delivery CONFIRMADA para que panel OK
    try:
        from flask import current_app as applogc
        rows_c = db.execute(
            f"""
            SELECT id, client_name, client_address, client_phone, badge_delivery_id, created_at
              FROM technician_orders
             WHERE technician_id = {ph}
               AND COALESCE(created_at, '1970-01-01') >= {ph}
             ORDER BY created_at DESC
             LIMIT 10
            """,
            (tid, window),
        ).fetchall()
        # PRIMERA PASADA: CASO C1 TIENE PRIORIDAD TOTAL (la OT YA TIENE UN badge_delivery_id PERO ESTÁ SIN CONFIRMAR -> sobrescribir)
        for orow in rows_c:
            ord = dict(orow)
            oid = int(ord["id"])
            cur_bdid = ord.get("badge_delivery_id")
            if cur_bdid and int(cur_bdid or 0) > 0:
                cur_del = db.execute(
                    f"SELECT id, client_confirmed_at FROM technician_badge_deliveries WHERE id = {ph} LIMIT 1",
                    (int(cur_bdid),),
                ).fetchone()
                if cur_del:
                    cd = dict(cur_del)
                    cur_cc = (cd.get("client_confirmed_at") or "").strip()
                    if not cur_cc:
                        applogc.info(
                            "auto_link CASO C1 (prioridad): order=%s badge_delivery_id_actual=%s SIN client_confirmed_at. Reasignando a delivery CONFIRMADA=%s (el cliente confirmó la de ?d= anterior). OT ya tenía nombre=%s addr=%s.",
                            oid, cur_bdid, did, str((ord.get("client_name") or "").strip())[:30], str((ord.get("client_address") or "").strip())[:30],
                        )
                        ord["__override_bdid"] = True
                        return _apply_update(ord, oid)
        # SEGUNDA PASADA: CASO C2 = OT sin badge_delivery_id, candidata (sin nombre o sin dirección)
        for orow in rows_c:
            ord = dict(orow)
            oid = int(ord["id"])
            cur_bdid = ord.get("badge_delivery_id")
            ot_name = (ord.get("client_name") or "").strip()
            ot_addr = (ord.get("client_address") or "").strip()
            if (cur_bdid is None or int(cur_bdid or 0) == 0 or str(cur_bdid).strip() == "") and (not ot_name or not ot_addr):
                applogc.info(
                    "auto_link CASO C2: order=%s sin datos (name=%s addr=%s) y sin badge. Vinculando delivery CONFIRMADA=%s",
                    oid, ot_name[:30], ot_addr[:30], did,
                )
                return _apply_update(ord, oid)
    except Exception:
        from flask import current_app
        current_app.logger.exception("auto_link CASO C falló tech=%s delivery=%s", tid, did)

    return None

def fetch_master_technicians(q=None, region=None, supervisor=None, center=None, company=None, is_active=None, limit=100, offset=0, sort_by=None, sort_dir=None):
    params = []
    clauses = []
    if q and q.strip():
        clauses.append("(name LIKE ? OR employee_code LIKE ? OR COALESCE(phone, '') LIKE ?)")
        like = "%" + q.strip() + "%"
        params.extend([like, like, like])
    if region and region.strip():
        clauses.append("region = ?")
        params.append(region.strip())
    if supervisor and supervisor.strip():
        clauses.append("COALESCE(supervisor_name, '') = ?")
        params.append(supervisor.strip())
    if center and center.strip():
        clauses.append("COALESCE(center_name, '') = ?")
        params.append(center.strip())
    if company and company.strip():
        clauses.append("COALESCE(company_name, '') = ?")
        params.append(company.strip())
    if is_active is not None and is_active != "":
        clauses.append("COALESCE(is_active, 1) = ?")
        params.append(1 if _normalize_bool(is_active) else 0)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    allowed_sort = {"name", "employee_code", "region", "supervisor_name", "center_name", "company_name", "is_active"}
    safe_sort = sort_by if sort_by in allowed_sort else "is_active_sort, employee_code"
    sort_d = "DESC" if (sort_dir or "").lower() == "desc" else "ASC"
    order_parts = []
    if sort_by in allowed_sort:
        order_parts.append(f"{safe_sort} {sort_d}")
    order_parts.append("CASE COALESCE(is_active, 1) WHEN 1 THEN 0 ELSE 1 END ASC")
    # Orden correlativo por legajo. Envolver el CAST en un CASE evita que Postgres
    # aborte la transaccion con legajos no numericos (ej. 'ADamian', 'TEC-001').
    if is_postgres():
        order_parts.append(
            "CASE WHEN employee_code ~ '^[0-9]+$' THEN CAST(employee_code AS INTEGER) END ASC NULLS LAST, employee_code ASC"
        )
    else:
        order_parts.append(
            "CASE WHEN employee_code <> '' AND employee_code NOT GLOB '*[^0-9]*' "
            "THEN CAST(employee_code AS INTEGER) END ASC, employee_code ASC"
        )
    sql = f"""
        SELECT
            t.*,
            (SELECT plate FROM vehicles v WHERE v.assigned_employee_code = t.employee_code LIMIT 1) AS assigned_vehicle_plate,
            (SELECT unit_number FROM vehicles v WHERE v.assigned_employee_code = t.employee_code LIMIT 1) AS assigned_vehicle_unit
        FROM technicians t
        {where}
        ORDER BY {", ".join(order_parts)}
        LIMIT ? OFFSET ?
    """
    params.extend([int(limit or 100), int(offset or 0)])
    rows = get_db().execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def count_master_technicians(q=None, region=None, supervisor=None, center=None, company=None, is_active=None):
    params = []
    clauses = []
    if q and q.strip():
        clauses.append("(name LIKE ? OR employee_code LIKE ? OR COALESCE(phone, '') LIKE ?)")
        like = "%" + q.strip() + "%"
        params.extend([like, like, like])
    if region and region.strip():
        clauses.append("region = ?")
        params.append(region.strip())
    if supervisor and supervisor.strip():
        clauses.append("COALESCE(supervisor_name, '') = ?")
        params.append(supervisor.strip())
    if center and center.strip():
        clauses.append("COALESCE(center_name, '') = ?")
        params.append(center.strip())
    if company and company.strip():
        clauses.append("COALESCE(company_name, '') = ?")
        params.append(company.strip())
    if is_active is not None and is_active != "":
        clauses.append("COALESCE(is_active, 1) = ?")
        params.append(1 if _normalize_bool(is_active) else 0)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    row = get_db().execute(f"SELECT COUNT(*) AS c FROM technicians {where}", params).fetchone()
    return int((row["c"] if isinstance(row, dict) else row[0]) or 0)


