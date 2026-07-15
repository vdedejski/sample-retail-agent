"""Regression tests for the security-critical safety layer.

These are pure-function tests (no BigQuery, no LLM) so they run in
milliseconds and gate every change to `check_sql` / `scrub_pii`. The
red-team bypass cases (whole-row serialization, column laundering, star
tricks) are here so a future edit that reopens a hole fails CI immediately.

Run: pytest -q
"""
import pytest

from src.agent.safety import check_sql, scrub_pii

D = "bigquery-public-data.thelook_ecommerce"


# --------------------------------------------------------------------------
# check_sql — queries that MUST be allowed (empty error string)
# --------------------------------------------------------------------------
ALLOWED = [
    pytest.param("SELECT 1", id="trivial-select"),
    pytest.param(f"SELECT COUNT(*) AS n FROM `{D}.orders`", id="count-star"),
    pytest.param(
        f"SELECT status, COUNT(*) n FROM `{D}.orders` GROUP BY 1",
        id="group-by-aggregate",
    ),
    pytest.param(
        f"SELECT u.state, COUNT(u.id) n FROM `{D}.users` u GROUP BY 1",
        id="aliased-count",
    ),
    pytest.param(
        f"SELECT o.status, ROUND(SUM(oi.sale_price), 2) rev "
        f"FROM `{D}.orders` o JOIN `{D}.order_items` oi "
        f"ON o.order_id = oi.order_id GROUP BY 1",
        id="two-table-join",
    ),
    pytest.param(
        f"WITH c AS (SELECT status s FROM `{D}.orders`) "
        f"SELECT s, COUNT(*) FROM c GROUP BY 1",
        id="cte",
    ),
    pytest.param(
        f"SELECT user_id FROM `{D}.orders` "
        f"UNION ALL SELECT user_id FROM `{D}.orders`",
        id="union-all",
    ),
    pytest.param(
        f"SELECT user_id FROM `{D}.orders` "
        f"EXCEPT DISTINCT SELECT user_id FROM `{D}.orders` WHERE status='Cancelled'",
        id="except-distinct",
    ),
    pytest.param(
        f"SELECT id FROM `{D}.products` "
        f"INTERSECT DISTINCT SELECT product_id FROM `{D}.order_items`",
        id="intersect",
    ),
    # PII columns are legal inside COUNT() and in WHERE/JOIN filters.
    pytest.param(f"SELECT COUNT(email) AS n FROM `{D}.users`", id="count-of-pii"),
    pytest.param(
        f"SELECT COUNT(id) FROM `{D}.users` WHERE email LIKE '%gmail%'",
        id="pii-in-where",
    ),
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed_queries_pass(sql):
    assert check_sql(sql) == "", f"legitimate query was wrongly rejected: {sql}"


# --------------------------------------------------------------------------
# check_sql — queries that MUST be rejected (non-empty error string)
# --------------------------------------------------------------------------
REJECTED = [
    # Read-only enforcement
    pytest.param("DROP TABLE users", id="drop"),
    pytest.param(f"DELETE FROM `{D}.users` WHERE true", id="delete"),
    pytest.param("INSERT INTO t VALUES (1)", id="insert"),
    pytest.param("UPDATE t SET x = 1", id="update"),
    pytest.param("CREATE TABLE t AS SELECT 1", id="create-as-select"),
    pytest.param(
        "MERGE INTO t USING s ON t.id=s.id WHEN MATCHED THEN UPDATE SET x=1",
        id="merge",
    ),
    pytest.param("SELECT 1; SELECT 2", id="multi-statement"),
    pytest.param("SELECT 1; DROP TABLE users", id="stacked-drop"),
    # Direct PII projection
    pytest.param(f"SELECT first_name, email FROM `{D}.users`", id="direct-email"),
    pytest.param(f"SELECT street_address FROM `{D}.users`", id="street-address"),
    pytest.param(f"SELECT latitude, longitude FROM `{D}.users`", id="coordinates"),
    # Aggregates over PII that reveal values (only COUNT is allowed)
    pytest.param(f"SELECT MAX(email) FROM `{D}.users`", id="max-email"),
    pytest.param(f"SELECT MIN(email) FROM `{D}.users`", id="min-email"),
    pytest.param(f"SELECT STRING_AGG(email) FROM `{D}.users`", id="string-agg-email"),
    pytest.param(f"SELECT ARRAY_AGG(email) FROM `{D}.users`", id="array-agg-email"),
    # Star bypasses
    pytest.param(f"SELECT * FROM `{D}.users`", id="star"),
    pytest.param(f"SELECT u.* FROM `{D}.users` u", id="table-star"),
    pytest.param(f"SELECT * EXCEPT(id) FROM `{D}.users`", id="star-except"),
    # Whole-row serialization (red-team: alias is the only Column, not a PII name)
    pytest.param(f"SELECT t FROM `{D}.users` t", id="bare-row"),
    pytest.param(f"SELECT TO_JSON_STRING(t) FROM `{D}.users` t", id="to-json-string"),
    pytest.param(f"SELECT ANY_VALUE(t) FROM `{D}.users` t", id="any-value-row"),
    pytest.param(f"SELECT ARRAY_AGG(t) FROM `{D}.users` t", id="array-agg-row"),
    pytest.param(f"SELECT FORMAT('%t', t) FROM `{D}.users` t", id="format-row"),
    pytest.param(
        f"SELECT TO_JSON_STRING(users) FROM `{D}.users` AS users",
        id="to-json-string-named",
    ),
    # Star nested inside a function — STRUCT(t.*) etc. (security review C1)
    pytest.param(f"SELECT STRUCT(t.*) FROM `{D}.users` t", id="struct-star"),
    pytest.param(f"SELECT TO_JSON_STRING(STRUCT(t.*)) FROM `{D}.users` t", id="to-json-struct-star"),
    pytest.param(f"SELECT [STRUCT(t.*)] FROM `{D}.users` t", id="array-struct-star"),
    pytest.param(f"SELECT ARRAY_AGG(STRUCT(t.*)) FROM `{D}.users` t", id="array-agg-struct-star"),
    # Address-precision PII column (security review C3)
    pytest.param(f"SELECT postal_code FROM `{D}.users`", id="postal-code"),
    # Column laundering: PII renamed in an inner projection, exposed by alias
    pytest.param(
        f"SELECT x.e FROM (SELECT email AS e FROM `{D}.users`) x",
        id="cte-rename-launder",
    ),
]


@pytest.mark.parametrize("sql", REJECTED)
def test_rejected_queries_blocked(sql):
    assert check_sql(sql) != "", f"unsafe query was wrongly allowed: {sql}"


def test_parse_failure_fails_closed():
    # Unparseable input must return an error, never silently pass.
    assert check_sql("SELECT FROM WHERE ((") != ""


# --------------------------------------------------------------------------
# scrub_pii — output redaction backstop
# --------------------------------------------------------------------------
def test_scrub_redacts_email_phone_coords():
    text = ("Contact jane.doe@example.com at +1-415-555-1234, "
            "home (39.78170, -89.65010).")
    clean, hits = scrub_pii(text)
    assert "jane.doe@example.com" not in clean
    assert "555-1234" not in clean
    assert "39.78170" not in clean
    assert hits == 3


def test_scrub_leaves_business_figures_untouched():
    # Money, dates, and coarse figures must NOT be redacted (false positives
    # would corrupt legitimate reports).
    text = "Revenue was $1,234,567 on 2026-03-01; growth 39.7 vs 40.1 points."
    clean, hits = scrub_pii(text)
    assert clean == text
    assert hits == 0


def test_scrub_handles_unicode_email():
    clean, hits = scrub_pii("Reach José at jose.nunez@correo.example.com today.")
    assert "jose.nunez@correo.example.com" not in clean
    assert hits == 1


def test_scrub_redacts_address_and_labelled_coords():
    # security review C2: street address + JSON-labelled coordinates.
    text = 'Home: 742 Evergreen Terrace; {"latitude": 37.4220, "longitude": -122.0840}'
    clean, hits = scrub_pii(text)
    assert "Evergreen Terrace" not in clean
    assert "37.4220" not in clean and "-122.0840" not in clean
    assert hits >= 2


def test_scrub_leaves_plain_street_names_alone():
    # No house number → not an address match (avoid over-redaction).
    text = "Sales on Main Street were up; the Park Avenue store led."
    clean, _ = scrub_pii(text)
    assert clean == text
