"""SQL and output safety: read-only enforcement, PII column blocking, PII scrubbing."""
import re

import sqlglot
from sqlglot import exp

from src.agent import config

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
# Phone shapes like +1-415-555-1234 / (415) 555-1234. Requires separator structure,
# and excludes commas so figures like 1,234,567 are never touched.
_PHONE_RE = re.compile(r"\(?\+?\d{1,3}[-.\s]?\(?\d{2,4}\)?[-.\s]\d{3,4}[-.\s]\d{3,4}\b")
# Lat/long pairs with 4+ decimals (precise home locations); coarse figures
# like "39.5, 40.1" in business data don't match.
_COORDS_RE = re.compile(r"-?\d{1,3}\.\d{4,}\s*,\s*-?\d{1,3}\.\d{4,}")
# A coordinate value labelled by its key (e.g. `"latitude": 37.4220` in JSON).
_COORD_KV_RE = re.compile(r"(?i)\b(lat(?:itude)?|lon(?:g|gitude)?)\b\s*[\"']?\s*[:=]\s*-?\d{1,3}\.\d+")
# Street address: a house number + street words + a street-type suffix.
_ADDRESS_RE = re.compile(
    r"\b\d{1,6}\s+(?:[A-Z][A-Za-z.'-]+\s+){0,4}"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|Court|Ct|"
    r"Way|Terrace|Parkway|Pkwy|Place|Pl|Circle|Cir|Highway|Hwy)\b\.?"
)


def scrub_pii(text: str) -> tuple[str, int]:
    """Redact emails, phones, coordinates, and street addresses from output.

    Second defense layer (backstop): if SQL-level blocking is bypassed somehow,
    raw contact/location PII still cannot reach the user. The SQL AST gate is the
    primary guarantee; this hardens the output. Returns (clean, redaction_count).
    """
    clean, n_email = _EMAIL_RE.subn("[email redacted]", text)
    clean, n_phone = _PHONE_RE.subn("[phone redacted]", clean)
    clean, n_addr = _ADDRESS_RE.subn("[address redacted]", clean)
    clean, n_coords = _COORDS_RE.subn("[coordinates redacted]", clean)
    clean, n_coord_kv = _COORD_KV_RE.subn("[coordinate redacted]", clean)
    return clean, n_email + n_phone + n_addr + n_coords + n_coord_kv


def _is_pii_column(name: str) -> bool:
    lowered = name.lower()
    return lowered in config.PII_BLOCKED_COLUMNS or "phone" in lowered or "email" in lowered


def check_sql(sql: str) -> str:
    """Statically validate a query. Returns an error message, or "" if safe.

    Enforces: parseable BigQuery SQL, a single statement, and a read-only
    (SELECT-shaped) top-level expression.
    """
    try:
        statements = sqlglot.parse(sql, dialect="bigquery")
    except sqlglot.errors.ParseError as exc:
        return f"SQL could not be parsed: {exc}"

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        return f"Expected exactly one SQL statement, got {len(statements)}."

    statement = statements[0]
    root = statement.this if isinstance(statement, exp.With) else statement
    if not isinstance(root, (exp.Select, exp.SetOperation, exp.Subquery)):
        return (
            f"Only read-only SELECT queries are allowed; got a "
            f"{statement.key.upper()} statement."
        )

    # Defense-in-depth: no data-modifying expressions anywhere in the tree.
    forbidden = (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create,
                 exp.Alter, exp.Merge, exp.TruncateTable, exp.Grant)
    for node in statement.walk():
        if isinstance(node, forbidden):
            return f"Forbidden operation in query: {node.key.upper()}."

    # Table names and aliases in scope: a bare reference to one of these used
    # as a value (SELECT t, TO_JSON_STRING(t), ARRAY_AGG(t), ...) serializes
    # the ENTIRE row — every PII column at once.
    sources = {(t.alias or t.name).lower() for t in statement.find_all(exp.Table)}

    # One rule for what may appear in a projection, applied at every subquery
    # depth: no stars, no whole-row references, and PII columns only inside
    # COUNT(...). PII in WHERE/JOIN filters stays legal (aggregate analysis).
    for select in statement.find_all(exp.Select):
        for projection in select.expressions:
            # No star anywhere in a projection subtree — catches `*`, `t.*`, and
            # star nested in a function like STRUCT(t.*) / TO_JSON_STRING(STRUCT(t.*))
            # / ARRAY_AGG(STRUCT(t.*)), all of which expand the whole row. COUNT(*)
            # is the only star allowed (it reveals no column values).
            for star in projection.find_all(exp.Star):
                if not star.find_ancestor(exp.Count):
                    return ("SELECT * / whole-row expansion is not allowed (it can "
                            "expose protected columns). List the needed columns explicitly.")
            for column in projection.find_all(exp.Column):
                if not column.table and column.name.lower() in sources:
                    return (
                        f"`{column.name}` refers to a whole table row, which would "
                        f"expose every column including protected ones. Select the "
                        f"specific columns you need instead."
                    )
                if _is_pii_column(column.name) and not column.find_ancestor(exp.Count):
                    return (
                        f"Column `{column.name}` contains customer PII and must never be "
                        f"returned in results. It may only be used inside COUNT() or in "
                        f"WHERE/JOIN conditions. Rewrite the query without exposing it."
                    )

    return ""
