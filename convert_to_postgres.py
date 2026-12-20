#!/usr/bin/env python3
"""
Convert quran.sql (MySQL dump) to PostgreSQL with schema improvements.
Line-based streaming parser — handles multi-line INSERT statements.

This is a PostgreSQL port of convert_to_sqlite.py, targeting the same
enriched schema (surahs, ayahs, juzs, hizbs, editions, ayah_edition).

Requires: psycopg2 (pip install psycopg2-binary)

Connection settings can be overridden via environment variables:
  PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import TypeAlias

import psycopg2
from psycopg2.extensions import connection as Connection, cursor as Cursor

SQL_FILE: str = "quran.sql"

PGConfig: TypeAlias = dict[str, str]

PG_CONFIG: PGConfig = {
    "host": os.environ.get("PGHOST", "localhost"),
    "port": os.environ.get("PGPORT", "5432"),
    "user": os.environ.get("PGUSER", "postgres"),
    "password": os.environ.get("PGPASSWORD", "postgres"),
    "dbname": os.environ.get("PGDATABASE", "quran"),
}

# A parsed SQL scalar value: NULL, string, int, or float.
SqlValue: TypeAlias = None | str | int | float
SqlRow: TypeAlias = tuple[SqlValue, ...]


def create_postgres_schema(db: Connection) -> None:
    """Create the improved PostgreSQL schema."""
    cur: Cursor = db.cursor()
    try:
        cur.execute("""
            DROP TABLE IF EXISTS ayah_edition CASCADE;
            DROP TABLE IF EXISTS editions CASCADE;
            DROP TABLE IF EXISTS pages CASCADE;
            DROP TABLE IF EXISTS ayahs CASCADE;
            DROP TABLE IF EXISTS hizbs CASCADE;
            DROP TABLE IF EXISTS juzs CASCADE;
            DROP TABLE IF EXISTS surahs CASCADE;
            DROP VIEW IF EXISTS surah_stats CASCADE;
            DROP VIEW IF EXISTS ayah_with_translation CASCADE;

            CREATE TABLE surahs (
                id INTEGER PRIMARY KEY,
                number INTEGER NOT NULL,
                name_ar TEXT NOT NULL,
                name_en TEXT NOT NULL,
                name_en_translation TEXT NOT NULL,
                type TEXT NOT NULL CHECK(type IN ('meccan', 'medinan', 'Meccan', 'Medinan')),
                created_at TIMESTAMP,
                updated_at TIMESTAMP
            );

            CREATE TABLE juzs (
                id INTEGER PRIMARY KEY,
                juz_number INTEGER NOT NULL UNIQUE,
                name_ar TEXT NOT NULL,
                start_ayah_id INTEGER NOT NULL,
                end_ayah_id INTEGER NOT NULL
            );

            CREATE TABLE hizbs (
                id INTEGER PRIMARY KEY,
                hizb_number INTEGER NOT NULL UNIQUE,
                juz_id INTEGER NOT NULL REFERENCES juzs(id),
                name_ar TEXT NOT NULL,
                start_ayah_id INTEGER NOT NULL,
                end_ayah_id INTEGER NOT NULL
            );

            CREATE TABLE ayahs (
                id INTEGER PRIMARY KEY,
                number INTEGER NOT NULL,
                text TEXT NOT NULL,
                number_in_surah INTEGER NOT NULL,
                page INTEGER NOT NULL,
                surah_id INTEGER NOT NULL REFERENCES surahs(id),
                -- Quarter of a hizb (rub' al-hizb), 1-240. The source dump
                -- misnames this after the hizb, of which there are only 60.
                rub_id INTEGER NOT NULL CHECK(rub_id BETWEEN 1 AND 240),
                juz_id INTEGER NOT NULL REFERENCES juzs(id),
                sajda SMALLINT NOT NULL DEFAULT 0 CHECK(sajda IN (0, 1)),
                created_at TIMESTAMP,
                updated_at TIMESTAMP
            );

            CREATE TABLE pages (
                id INTEGER PRIMARY KEY CHECK(id BETWEEN 1 AND 604),
                page_number INTEGER NOT NULL UNIQUE CHECK(page_number BETWEEN 1 AND 604),
                start_ayah_id INTEGER NOT NULL REFERENCES ayahs(id),
                end_ayah_id INTEGER NOT NULL REFERENCES ayahs(id),
                CHECK(start_ayah_id <= end_ayah_id)
            );

            CREATE TABLE editions (
                id INTEGER PRIMARY KEY,
                identifier TEXT NOT NULL UNIQUE,
                language TEXT NOT NULL,
                name TEXT NOT NULL,
                english_name TEXT NOT NULL,
                format TEXT NOT NULL,
                type TEXT NOT NULL,
                created_at TIMESTAMP,
                updated_at TIMESTAMP
            );

            CREATE TABLE ayah_edition (
                id INTEGER PRIMARY KEY,
                ayah_id INTEGER NOT NULL REFERENCES ayahs(id),
                edition_id INTEGER NOT NULL REFERENCES editions(id),
                data TEXT NOT NULL,
                is_audio SMALLINT NOT NULL DEFAULT 0 CHECK(is_audio IN (0, 1)),
                created_at TIMESTAMP,
                updated_at TIMESTAMP
            );

            CREATE INDEX idx_ayahs_surah_id ON ayahs(surah_id);
            CREATE INDEX idx_ayahs_juz_id ON ayahs(juz_id);
            CREATE INDEX idx_ayahs_rub_id ON ayahs(rub_id);
            CREATE INDEX idx_ayahs_page ON ayahs(page);
            CREATE INDEX idx_ayahs_number_in_surah ON ayahs(surah_id, number_in_surah);
            CREATE INDEX idx_ayahs_sajda ON ayahs(sajda) WHERE sajda = 1;
            CREATE INDEX idx_ayah_edition_ayah ON ayah_edition(ayah_id);
            CREATE INDEX idx_ayah_edition_edition ON ayah_edition(edition_id);
            CREATE INDEX idx_ayah_edition_lookup ON ayah_edition(ayah_id, edition_id);
        """)
    finally:
        cur.close()


def parse_sql_value(v: str) -> SqlValue:
    """Parse a single SQL value string into a Python type."""
    v = v.strip()
    if v == "NULL":
        return None
    if (v.startswith("'") and v.endswith("'")) or (
        v.startswith('"') and v.endswith('"')
    ):
        s: str = v[1:-1]
        s = s.replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\")
        s = s.replace("\\n", "\n").replace("\\r", "\r").replace("\\t", "\t")
        # Handle BOM at start of first value
        if s.startswith("\ufeff"):
            s = s[1:]
        return s
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        pass
    return v


def parse_insert_row(line: str, _col_names: list[str]) -> SqlRow:
    """Parse a single (...) row from an INSERT VALUES clause into a tuple."""
    # Remove leading ( and trailing ), then split by , while handling quotes
    line = line.strip()
    if line.startswith("("):
        line = line[1:]
    if line.endswith(");") or line.endswith(");\n"):
        line = line[:-2].strip()
    elif line.endswith(")"):
        line = line[:-1]

    values: list[SqlValue] = []
    current: str = ""
    in_quotes: bool = False
    quote_char: str | None = None
    escape_next: bool = False

    for ch in line:
        if escape_next:
            current += ch
            escape_next = False
            continue
        if ch == "\\":
            current += ch
            escape_next = True
            continue
        if in_quotes:
            current += ch
            if ch == quote_char:
                in_quotes = False
        else:
            if ch in ("'", '"'):
                in_quotes = True
                quote_char = ch
                current += ch
            elif ch == ",":
                values.append(parse_sql_value(current))
                current = ""
            else:
                current += ch

    if current.strip():
        values.append(parse_sql_value(current.strip()))

    return tuple(values)


def column_map(col_str: str) -> list[str]:
    """Extract column names from INSERT column specification."""
    clean: list[str] = [c.strip("` ") for c in col_str.split(",")]
    return clean


# A single yielded unit from the streaming parser: table name, its column
# names (in INSERT order), and the batch of parsed rows for that statement.
InsertBatch: TypeAlias = tuple[str, list[str], list[SqlRow]]


def stream_inserts(filepath: str) -> Iterator[InsertBatch]:
    """Yield (table_name, columns, [rows]) tuples from a MySQL dump file."""
    in_insert: bool = False
    current_table: str | None = None
    current_columns: list[str] = []
    current_rows: list[SqlRow] = []

    insert_pattern: re.Pattern[str] = re.compile(
        r"INSERT INTO `([^`]+)` \((.*?)\) VALUES", re.IGNORECASE
    )

    with open(filepath, encoding="utf-8-sig") as f:
        for line in f:
            line = line.rstrip("\n")

            if in_insert:
                # Check if this is the end of the INSERT
                stripped: str = line.strip()
                if stripped.endswith(");"):
                    # Remove trailing );
                    value = stripped[:-2].strip()
                    if value.startswith("("):
                        row = parse_insert_row(value, current_columns)
                        current_rows.append(row)
                    if current_table is None:
                        raise RuntimeError("INSERT ended without an active table")
                    yield (current_table, current_columns, current_rows)
                    current_rows = []
                    in_insert = False
                    current_table = None
                    current_columns = []
                elif stripped.endswith("),"):
                    value = stripped[:-2].strip()
                    if value.startswith("("):
                        row = parse_insert_row(value, current_columns)
                        current_rows.append(row)
                elif stripped.startswith("(") and stripped.endswith(")"):
                    row = parse_insert_row(stripped, current_columns)
                    current_rows.append(row)
                else:
                    # Could be continuation of a single row
                    pass

            # Check for new INSERT statement
            m = insert_pattern.search(line)
            if m and not in_insert:
                current_table = m.group(1)
                current_columns_raw = m.group(2)
                current_columns = [
                    c.strip("` ") for c in current_columns_raw.split(",")
                ]
                current_rows = []
                in_insert = True

                # Check if values start on the same line
                after_values = line[m.end() :].strip()
                if after_values.startswith("("):
                    if after_values.endswith(");"):
                        row = parse_insert_row(after_values, current_columns)
                        current_rows.append(row)
                        if current_table is None:
                            raise RuntimeError("INSERT ended without an active table")
                        yield (current_table, current_columns, current_rows)
                        current_rows = []
                        in_insert = False
                        current_table = None
                        current_columns = []
                    elif after_values.endswith("),"):
                        row = parse_insert_row(after_values, current_columns)
                        current_rows.append(row)
                    elif after_values.endswith(")"):
                        row = parse_insert_row(after_values, current_columns)
                        current_rows.append(row)

    # Yield any remaining
    if in_insert and current_rows:
        if current_table is None:
            raise RuntimeError("trailing INSERT rows without an active table")
        yield (current_table, current_columns, current_rows)


def populate_lookup_tables(db: Connection) -> None:
    """Populate juzs and hizbs lookup tables."""
    juzs_data: list[tuple[int, int, str, int, int]] = [
        (1, 1, "الجزء الأول", 1, 148),
        (2, 2, "الجزء الثاني", 149, 259),
        (3, 3, "الجزء الثالث", 260, 385),
        (4, 4, "الجزء الرابع", 386, 516),
        (5, 5, "الجزء الخامس", 517, 640),
        (6, 6, "الجزء السادس", 641, 750),
        (7, 7, "الجزء السابع", 751, 899),
        (8, 8, "الجزء الثامن", 900, 1041),
        (9, 9, "الجزء التاسع", 1042, 1230),
        (10, 10, "الجزء العاشر", 1231, 1414),
        (11, 11, "الجزء الحادي عشر", 1415, 1597),
        (12, 12, "الجزء الثاني عشر", 1598, 1773),
        (13, 13, "الجزء الثالث عشر", 1774, 1934),
        (14, 14, "الجزء الرابع عشر", 1935, 2078),
        (15, 15, "الجزء الخامس عشر", 2079, 2213),
        (16, 16, "الجزء السادس عشر", 2214, 2395),
        (17, 17, "الجزء السابع عشر", 2396, 2548),
        (18, 18, "الجزء الثامن عشر", 2549, 2722),
        (19, 19, "الجزء التاسع عشر", 2723, 2889),
        (20, 20, "الجزء العشرون", 2890, 3050),
        (21, 21, "الجزء الحادي والعشرون", 3051, 3187),
        (22, 22, "الجزء الثاني والعشرون", 3188, 3325),
        (23, 23, "الجزء الثالث والعشرون", 3326, 3495),
        (24, 24, "الجزء الرابع والعشرون", 3496, 3667),
        (25, 25, "الجزء الخامس والعشرون", 3668, 3838),
        (26, 26, "الجزء السادس والعشرون", 3839, 4006),
        (27, 27, "الجزء السابع والعشرون", 4007, 4203),
        (28, 28, "الجزء الثامن والعشرون", 4204, 4405),
        (29, 29, "الجزء التاسع والعشرون", 4406, 4602),
        (30, 30, "الجزء الثلاثون", 4603, 6236),
    ]
    hizbs_data: list[tuple[int, int, int, str, int, int]] = [
        (1, 1, 1, "الحزب الأول", 1, 74),
        (2, 2, 1, "الحزب الثاني", 75, 148),
        (3, 3, 2, "الحزب الثالث", 149, 202),
        (4, 4, 2, "الحزب الرابع", 203, 259),
        (5, 5, 3, "الحزب الخامس", 260, 321),
        (6, 6, 3, "الحزب السادس", 322, 385),
        (7, 7, 4, "الحزب السابع", 386, 450),
        (8, 8, 4, "الحزب الثامن", 451, 516),
        (9, 9, 5, "الحزب التاسع", 517, 577),
        (10, 10, 5, "الحزب العاشر", 578, 640),
        (11, 11, 6, "الحزب الحادي عشر", 641, 694),
        (12, 12, 6, "الحزب الثاني عشر", 695, 750),
        (13, 13, 7, "الحزب الثالث عشر", 751, 826),
        (14, 14, 7, "الحزب الرابع عشر", 827, 899),
        (15, 15, 8, "الحزب الخامس عشر", 900, 969),
        (16, 16, 8, "الحزب السادس عشر", 970, 1041),
        (17, 17, 9, "الحزب السابع عشر", 1042, 1134),
        (18, 18, 9, "الحزب الثامن عشر", 1135, 1230),
        (19, 19, 10, "الحزب التاسع عشر", 1231, 1321),
        (20, 20, 10, "الحزب العشرون", 1322, 1414),
        (21, 21, 11, "الحزب الحادي والعشرون", 1415, 1505),
        (22, 22, 11, "الحزب الثاني والعشرون", 1506, 1597),
        (23, 23, 12, "الحزب الثالث والعشرون", 1598, 1684),
        (24, 24, 12, "الحزب الرابع والعشرون", 1685, 1773),
        (25, 25, 13, "الحزب الخامس والعشرون", 1774, 1852),
        (26, 26, 13, "الحزب السادس والعشرون", 1853, 1934),
        (27, 27, 14, "الحزب السابع والعشرون", 1935, 2005),
        (28, 28, 14, "الحزب الثامن والعشرون", 2006, 2078),
        (29, 29, 15, "الحزب التاسع والعشرون", 2079, 2144),
        (30, 30, 15, "الحزب الثلاثون", 2145, 2213),
        (31, 31, 16, "الحزب الحادي والثلاثون", 2214, 2303),
        (32, 32, 16, "الحزب الثاني والثلاثون", 2304, 2395),
        (33, 33, 17, "الحزب الثالث والثلاثون", 2396, 2470),
        (34, 34, 17, "الحزب الرابع والثلاثون", 2471, 2548),
        (35, 35, 18, "الحزب الخامس والثلاثون", 2549, 2634),
        (36, 36, 18, "الحزب السادس والثلاثون", 2635, 2722),
        (37, 37, 19, "الحزب السابع والثلاثون", 2723, 2804),
        (38, 38, 19, "الحزب الثامن والثلاثون", 2805, 2889),
        (39, 39, 20, "الحزب التاسع والثلاثون", 2890, 2968),
        (40, 40, 20, "الحزب الأربعون", 2969, 3050),
        (41, 41, 21, "الحزب الحادي والأربعون", 3051, 3117),
        (42, 42, 21, "الحزب الثاني والأربعون", 3118, 3187),
        (43, 43, 22, "الحزب الثالث والأربعون", 3188, 3253),
        (44, 44, 22, "الحزب الرابع والأربعون", 3254, 3325),
        (45, 45, 23, "الحزب الخامس والأربعون", 3326, 3409),
        (46, 46, 23, "الحزب السادس والأربعون", 3410, 3495),
        (47, 47, 24, "الحزب السابع والأربعون", 3496, 3580),
        (48, 48, 24, "الحزب الثامن والأربعون", 3581, 3667),
        (49, 49, 25, "الحزب التاسع والأربعون", 3668, 3749),
        (50, 50, 25, "الحزب الخمسون", 3750, 3838),
        (51, 51, 26, "الحزب الحادي والخمسون", 3839, 3919),
        (52, 52, 26, "الحزب الثاني والخمسون", 3920, 4006),
        (53, 53, 27, "الحزب الثالث والخمسون", 4007, 4101),
        (54, 54, 27, "الحزب الرابع والخمسون", 4102, 4203),
        (55, 55, 28, "الحزب الخامس والخمسون", 4204, 4300),
        (56, 56, 28, "الحزب السادس والخمسون", 4301, 4405),
        (57, 57, 29, "الحزب السابع والخمسون", 4406, 4503),
        (58, 58, 29, "الحزب الثامن والخمسون", 4504, 4602),
        (59, 59, 30, "الحزب التاسع والخمسون", 4603, 5415),
        (60, 60, 30, "الحزب الستون", 5416, 6236),
    ]
    cur: Cursor = db.cursor()
    try:
        cur.executemany("INSERT INTO juzs VALUES (%s,%s,%s,%s,%s)", juzs_data)
        cur.executemany("INSERT INTO hizbs VALUES (%s,%s,%s,%s,%s,%s)", hizbs_data)
    finally:
        cur.close()


def populate_pages(db: Connection) -> None:
    """Derive the 604-page Mushaf lookup from the source ayahs.page values."""
    cur: Cursor = db.cursor()
    try:
        cur.execute("""
            INSERT INTO pages (id, page_number, start_ayah_id, end_ayah_id)
            SELECT page, page, MIN(id), MAX(id)
            FROM ayahs
            GROUP BY page
            ORDER BY page
        """)
        cur.execute("SELECT COUNT(*) FROM ayahs")
        ayah_count: tuple[int] | None = cur.fetchone()
        if ayah_count is None:
            raise RuntimeError("COUNT(*) query returned no rows")
        if ayah_count != (6236,):
            return

        cur.execute("""
            SELECT COUNT(*), MIN(page_number), MAX(page_number), COUNT(DISTINCT page_number)
            FROM pages
        """)
        mapping: tuple[int, int, int, int] | None = cur.fetchone()
        if mapping != (604, 1, 604, 604):
            raise ValueError(
                "expected a complete 604-page Mushaf mapping from ayahs.page, "
                f"got {mapping}"
            )
    finally:
        cur.close()


TABLE_ORDER: list[str] = ["surahs", "ayahs", "editions", "ayah_edition"]

# Columns the enriched model renames on the way in. Stating them here is what
# lets the INSERT name its columns instead of relying on the dump listing them
# in the same order as CREATE TABLE.
COLUMN_RENAMES: dict[str, str] = {
    "hizb_id": "rub_id",  # values are rub' al-hizb quarters, 1-240
    "englishName": "english_name",
}

IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def target_columns(table: str, columns: list[str]) -> list[str]:
    """Map dump column names onto target ones, rejecting anything unusable.

    The names are interpolated into SQL, so they are validated rather than
    trusted: a malformed or hostile dump fails here instead of producing a
    statement nobody intended.
    """
    mapped = [COLUMN_RENAMES.get(c, c) for c in columns]
    bad = [c for c in mapped if not IDENTIFIER.match(c)]
    if bad:
        raise ValueError(f"invalid column name(s) for {table}: {bad}")
    return mapped


def stream_inserts_in_dependency_order(filepath: str) -> Iterator[InsertBatch]:
    """Yield supported INSERT batches in foreign-key dependency order.

    The MySQL dump places child tables before their parents. Re-reading the
    streaming source once per table keeps memory bounded while allowing
    PostgreSQL to enforce its foreign keys throughout the import.
    """
    for target_table in TABLE_ORDER:
        for table, columns, rows in stream_inserts(filepath):
            if table == target_table:
                yield table, columns, rows


def convert() -> None:
    source = Path(SQL_FILE)
    if not source.is_file():
        raise FileNotFoundError(
            f"MySQL dump not found: {source}. Extract data/quran.sql.zip first."
        )

    print("Connecting to PostgreSQL...")
    db: Connection = psycopg2.connect(
        host=PG_CONFIG["host"],
        port=PG_CONFIG["port"],
        user=PG_CONFIG["user"],
        password=PG_CONFIG["password"],
        dbname=PG_CONFIG["dbname"],
    )

    try:
        print("Creating PostgreSQL database with improved schema...")
        create_postgres_schema(db)
        print("  Populating juzs and hizbs lookup tables...")
        populate_lookup_tables(db)

        cur: Cursor = db.cursor()
        try:
            table_counts: dict[str, int] = {t: 0 for t in TABLE_ORDER}

            print(f"Reading {source}...")
            for table, columns, rows in stream_inserts_in_dependency_order(str(source)):
                if rows:
                    target: list[str] = target_columns(table, columns)
                    placeholders: str = ",".join(["%s"] * len(target))
                    insert_sql: str = (
                        f"INSERT INTO {table} ({','.join(target)}) "  # noqa: S608
                        f"VALUES ({placeholders})"
                    )

                    cur.executemany(insert_sql, rows)
                    table_counts[table] += len(rows)
                    if (
                        table_counts[table] <= len(rows)
                        or table_counts[table] % 5000 == 0
                    ):
                        print(f"  {table}: {table_counts[table]} rows...")

            print("  Populating pages lookup table...")
            populate_pages(db)

            cur.execute("""
                CREATE OR REPLACE VIEW surah_stats AS
                SELECT s.id, s.name_ar, s.name_en, s.name_en_translation, s.type,
                       COUNT(a.id) as ayat_count,
                       MIN(a.id) as start_ayah_id,
                       MAX(a.id) as end_ayah_id
                FROM surahs s
                JOIN ayahs a ON a.surah_id = s.id
                GROUP BY s.id
            """)

            cur.execute("""
                CREATE OR REPLACE VIEW ayah_with_translation AS
                SELECT a.id, a.surah_id, a.number_in_surah, a.text as arabic,
                       ae.data as translation, e.language, e.name as edition_name
                FROM ayahs a
                JOIN ayah_edition ae ON ae.ayah_id = a.id
                JOIN editions e ON e.id = ae.edition_id
            """)

            print(
                f"\nDatabase populated: {PG_CONFIG['dbname']} @ "
                f"{PG_CONFIG['host']}:{PG_CONFIG['port']}"
            )
            for table in TABLE_ORDER:
                cur.execute(f"SELECT COUNT(*) FROM {table}")  # noqa: S608
                result: tuple[int] | None = cur.fetchone()
                if result is None:
                    raise RuntimeError(f"COUNT(*) query failed for {table}")
                print(f"  {table}: {result[0]} rows")

            cur.execute("SELECT COUNT(*) FROM ayahs WHERE sajda = 1")
            sajdah_result: tuple[int] | None = cur.fetchone()
            if sajdah_result is None:
                raise RuntimeError("COUNT(*) query failed for sajda ayahs")

            cur.execute("SELECT COUNT(*) FROM juzs")
            juz_result: tuple[int] | None = cur.fetchone()
            if juz_result is None:
                raise RuntimeError("COUNT(*) query failed for juzs")

            cur.execute("SELECT COUNT(*) FROM hizbs")
            hizb_result: tuple[int] | None = cur.fetchone()
            if hizb_result is None:
                raise RuntimeError("COUNT(*) query failed for hizbs")

            cur.execute("SELECT COUNT(*) FROM pages")
            page_result: tuple[int] | None = cur.fetchone()
            if page_result is None:
                raise RuntimeError("COUNT(*) query failed for pages")

            print(
                f"  Sajdah ayahs: {sajdah_result[0]}, "
                f"Juzs: {juz_result[0]}, Hizbs: {hizb_result[0]}, "
                f"Pages: {page_result[0]}"
            )
            db.commit()

            # Give the planner statistics for the freshly loaded tables
            # rather than waiting for autovacuum to get to them.
            print("  Analyzing...")
            cur.execute("ANALYZE")
            db.commit()
        finally:
            cur.close()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    print("\nDone!")


if __name__ == "__main__":
    convert()
