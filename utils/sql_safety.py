"""Shared helpers for building safe MySQL DDL fragments.

These helpers are only meant for identifiers that have already been validated
against the real schema (e.g. via ``sqlalchemy.inspect``). Quoting an
identifier doubles embedded backticks so the name cannot break out of the
identifier quoting.
"""

import re

# Integer types whose MySQL ``SHOW COLUMNS`` output may carry a display width
# (``tinyint(4)``) that the schema definition usually omits (``TINYINT``).
_INT_DISPLAY_WIDTH_RE = re.compile(
    r'\b(TINYINT|SMALLINT|MEDIUMINT|INT|INTEGER|BIGINT)\s*\(\s*\d+\s*\)'
)


def normalize_column_type(type_str) -> str:
    """Normalize a MySQL column type string for equality comparison.

    ``SHOW COLUMNS`` may report a display width for integer types
    (``tinyint(4)``) while the schema definition omits it (``TINYINT``), so a
    raw string compare would report a false difference and trigger a needless
    ``ALTER TABLE ... MODIFY COLUMN`` on every startup. This upper-cases and
    collapses whitespace, then drops the integer display width only. Lengths
    for non-integer types (``varchar(255)``) and other modifiers (``UNSIGNED``,
    ``ZEROFILL``, ...) are kept, so genuine type differences are still detected.
    """
    text = re.sub(r"\s+", " ", str(type_str or "").strip()).upper()
    text = _INT_DISPLAY_WIDTH_RE.sub(r"\1", text)
    return text.replace("INTEGER", "INT")


def quote_ident(name) -> str:
    """Quote a MySQL identifier with backticks, doubling embedded backticks."""
    if not isinstance(name, str) or not name:
        raise ValueError("Invalid SQL identifier")
    return "`" + name.replace("`", "``") + "`"
