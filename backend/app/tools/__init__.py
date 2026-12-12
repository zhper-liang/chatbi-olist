"""Core analytical tools: AST SQL Guard, dataset handles, and safe SQL execution."""

from app.tools.datasets import (
    DatasetHandle,
    load_dataset_dataframe,
    load_dataset_handle,
    save_dataset_dataframe,
)
from app.tools.sql_exec import execute_safe_sql
from app.tools.sql_guard import (
    ALLOWED_TABLES,
    SqlGuardError,
    SqlGuardResult,
    validate_and_rewrite_sql,
)

__all__ = [
    "ALLOWED_TABLES",
    "SqlGuardError",
    "SqlGuardResult",
    "validate_and_rewrite_sql",
    "DatasetHandle",
    "save_dataset_dataframe",
    "load_dataset_dataframe",
    "load_dataset_handle",
    "execute_safe_sql",
]
