"""PostgreSQL AST SQL Guard (SSOT Section 10).

Enforces read-only analytical query safety over the 4 pre-aggregated `dw.*` views:
1. Single `SELECT` or `SetOperation` (`UNION`/`INTERSECT`/`EXCEPT`) only; blocks multi-statements,
   DML, DDL, `SELECT INTO`, locking clauses, `WITH RECURSIVE`, and CTE-embedded DML.
2. Strict table allowlist (`dw.order_detail`, `dw.order_item_detail`, `dw.review_detail`,
   `dw.seller_detail`) with explicit lexical scope exemption for CTE aliases (`exp.CTE`) and
   derived subqueries; blocks `olist.*`, `app.*`, `pg_*`, `information_schema`, `pg_catalog`.
3. Strict function allowlist handling both specialized `sqlglot` AST nodes and `exp.Anonymous`
   (including `dw.sim_now()`), blocking `pg_sleep`, `set_config`, `current_setting`, `dblink`,
   `lo_*`, `pg_read_file`, `pg_ls_dir`, `txid_*`, `query_to_xml`, `NOW()`/`CURRENT_DATE`, etc.
4. Structural bounds: subquery nesting depth <= 4, JOIN count <= 6.
5. Clamps LIMIT (default 1000, max 10000), emitting `safe_sql` (`LIMIT N`) and `exec_sql`
   (`LIMIT N + 1`) for exact truncation detection without emitting SQL comments.
"""

from __future__ import annotations

import sqlglot
from pydantic import BaseModel
from sqlglot import exp
from sqlglot.errors import ParseError, SqlglotError

ALLOWED_TABLES: frozenset[str] = frozenset(
    {
        "dw.order_detail",
        "dw.order_item_detail",
        "dw.review_detail",
        "dw.seller_detail",
    }
)

MAX_SQL_LENGTH = 20_000
MAX_SUBQUERY_DEPTH = 4
MAX_JOIN_COUNT = 6

# Forbidden statement / clause AST types anywhere in the tree (including inside CTEs/subqueries)
_FORBIDDEN_NODE_NAMES: tuple[str, ...] = (
    "Command",
    "Insert",
    "Update",
    "Delete",
    "Merge",
    "Create",
    "Drop",
    "Alter",
    "TruncateTable",
    "Copy",
    "Grant",
    "Revoke",
    "Set",
    "Use",
    "Transaction",
    "Commit",
    "Rollback",
    "Analyze",
    "Explain",
    "Into",
    "Lock",
    "Returning",
    "Pragma",
    "Attach",
    "Detach",
    "Cache",
    "Refresh",
    "LoadData",
    "Kill",
    "Execute",
    "Prepare",
    "Declare",
    "Show",
    "Describe",
    "Call",
    "Comment",
    "Do",
)
FORBIDDEN_AST_TYPES: tuple[type[exp.Expr], ...] = tuple(
    cls
    for name in _FORBIDDEN_NODE_NAMES
    if isinstance((cls := getattr(exp, name, None)), type) and issubclass(cls, exp.Expr)
)

# SQL syntax nodes that inherit from exp.Func in sqlglot (not real callable SQL functions)
_SYNTAX_FUNC_NAMES: tuple[str, ...] = (
    "And",
    "Or",
    "Xor",
    "Case",
    "If",
    "Cast",
    "TryCast",
    "Exists",
    "Array",
    "ArrayContainsAll",
    "ArrayOverlaps",
    "ArrayContains",
    "RegexpLike",
    "RegexpILike",
)

# Specialized sqlglot AST nodes explicitly allowed by the function allowlist
_ALLOWED_FUNC_NODE_NAMES: tuple[str, ...] = (
    # Aggregates
    "Count",
    "Sum",
    "Avg",
    "Min",
    "Max",
    "ArrayAgg",
    "GroupConcat",
    "PercentileCont",
    "PercentileDisc",
    "Stddev",
    "StddevPop",
    "StddevSamp",
    "Variance",
    "VariancePop",
    "LogicalOr",
    "LogicalAnd",
    "Corr",
    "CountIf",
    # Date & time (NO CurrentDate / CurrentTimestamp / NOW() — must use dw.sim_now())
    "TimestampTrunc",
    "DateTrunc",
    "Extract",
    "TimeToStr",
    "StrToDate",
    "StrToTime",
    "DateFromParts",
    "DateAdd",
    "DateSub",
    "DateDiff",
    "TimeDiff",
    # Null handling, comparison & math
    "Coalesce",
    "Nullif",
    "Greatest",
    "Least",
    "Round",
    "Abs",
    "Pow",
    "Sqrt",
    "Floor",
    "Ceil",
    "Ln",
    "Log",
    "Exp",
    "Sign",
    "Trunc",
    # String
    "Lower",
    "Upper",
    "Trim",
    "Substring",
    "Length",
    "Concat",
    "ConcatWs",
    "Replace",
    "SplitPart",
    "StrPosition",
    "Left",
    "Right",
    "Initcap",
    "Reverse",
    # Array
    "Unnest",
    "ArraySize",
    "ArrayToString",
    "ArrayDistinct",
    "ArrayConcat",
    "ArrayPosition",
    # Window
    "RowNumber",
    "Rank",
    "DenseRank",
    "Lag",
    "Lead",
    "FirstValue",
    "LastValue",
    "NthValue",
    "Ntile",
    "PercentRank",
    "CumeDist",
)

ALLOWED_FUNC_TYPES: tuple[type[exp.Expr], ...] = tuple(
    cls
    for name in (*_SYNTAX_FUNC_NAMES, *_ALLOWED_FUNC_NODE_NAMES)
    if isinstance((cls := getattr(exp, name, None)), type) and issubclass(cls, exp.Expr)
)

# Unqualified exp.Anonymous function names explicitly allowed
ALLOWED_ANONYMOUS_FUNCS: frozenset[str] = frozenset(
    {
        # Aggregates
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "array_agg",
        "string_agg",
        "percentile_cont",
        "percentile_disc",
        "stddev",
        "stddev_samp",
        "stddev_pop",
        "variance",
        "var_samp",
        "var_pop",
        "bool_and",
        "bool_or",
        "corr",
        # Date / time
        "date_trunc",
        "extract",
        "date_part",
        "to_char",
        "to_date",
        "age",
        "make_date",
        # Null / math / cast
        "coalesce",
        "nullif",
        "greatest",
        "least",
        "round",
        "abs",
        "power",
        "sqrt",
        "floor",
        "ceil",
        "ceiling",
        "trunc",
        "mod",
        "ln",
        "log",
        "exp",
        "sign",
        "width_bucket",
        # String
        "lower",
        "upper",
        "trim",
        "btrim",
        "ltrim",
        "rtrim",
        "substring",
        "length",
        "char_length",
        "character_length",
        "concat",
        "concat_ws",
        "replace",
        "split_part",
        "position",
        "strpos",
        "left",
        "right",
        "initcap",
        "lpad",
        "rpad",
        "reverse",
        # Array
        "unnest",
        "array_length",
        "cardinality",
        "array_to_string",
        "array_position",
        # Window
        "row_number",
        "rank",
        "dense_rank",
        "lag",
        "lead",
        "first_value",
        "last_value",
        "nth_value",
        "ntile",
        "percent_rank",
        "cume_dist",
    }
)

# Specialized AST types for real-time clock functions (explicit hint to use dw.sim_now())
_CLOCK_FUNC_TYPES: tuple[type[exp.Expr], ...] = tuple(
    cls
    for name in ("CurrentDate", "CurrentTimestamp", "CurrentTime", "Localtime", "Localtimestamp")
    if isinstance((cls := getattr(exp, name, None)), type) and issubclass(cls, exp.Expr)
)

# Explicitly allowed schema-qualified functions: (schema, func_name) -> expected arg count (None = any)
ALLOWED_QUALIFIED_FUNCS: dict[tuple[str, str], int | None] = {
    ("dw", "sim_now"): 0,
}


class SqlGuardError(ValueError):
    """Raised when SQL violates read-only AST security policy."""


class SqlGuardResult(BaseModel):
    safe_sql: str
    exec_sql: str
    limit: int
    tables: list[str]


def _extract_func_name(node: exp.Anonymous) -> str:
    raw = node.this.name if isinstance(node.this, exp.Identifier) else str(node.this or "")
    return raw.strip('"').lower()


def _in_scope_cte_names(node: exp.Expr) -> set[str]:
    """Return lowercase CTE alias names lexically visible at `node`."""
    names: set[str] = set()
    cur: exp.Expr | None = node
    prev: exp.Expr | None = None
    while cur is not None:
        with_clause = cur.args.get("with_") if isinstance(cur, (exp.Select, exp.SetOperation)) else None
        if isinstance(with_clause, exp.With):
            for cte in with_clause.expressions:
                if not isinstance(cte, exp.CTE):
                    continue
                # If we are currently inside this CTE's body, only prior CTEs are in scope
                if prev is with_clause and _is_descendant(node, cte):
                    break
                alias = cte.alias_or_name
                if alias:
                    names.add(alias.strip('"').lower())
        prev = cur
        cur = cur.parent
    return names


def _is_descendant(node: exp.Expr, ancestor: exp.Expr) -> bool:
    cur: exp.Expr | None = node
    while cur is not None:
        if cur is ancestor:
            return True
        cur = cur.parent
    return False


def _compute_max_subquery_depth(root: exp.Expr) -> int:
    """Compute maximum nesting depth of Select subqueries / CTEs relative to top-level query."""
    max_depth = 0
    for sel in root.find_all(exp.Select):
        depth = 0
        cur = sel.parent
        while cur is not None:
            if isinstance(cur, exp.Select):
                depth += 1
            elif isinstance(cur, exp.CTE):
                # Count a CTE attached directly to a SetOperation (which has no enclosing Select)
                with_parent = cur.parent.parent if cur.parent is not None else None
                if isinstance(with_parent, exp.SetOperation):
                    depth += 1
            cur = cur.parent
        if depth > max_depth:
            max_depth = depth
    return max_depth


def _validate_structure_and_forbidden_nodes(stmt: exp.Expr) -> None:
    if not isinstance(stmt, (exp.Select, exp.SetOperation)):
        raise SqlGuardError(
            f"仅允许单条 SELECT 或集合查询（UNION/INTERSECT/EXCEPT），禁止 {type(stmt).__name__} 语句。"
            f" (Only single SELECT / SetOperation queries are allowed; got {type(stmt).__name__}.)"
        )

    for node in stmt.walk():
        if isinstance(node, FORBIDDEN_AST_TYPES):
            if isinstance(node, exp.Into):
                raise SqlGuardError(
                    "禁止使用 SELECT ... INTO 语句，仅允许只读查询。"
                    " (SELECT INTO is forbidden; read-only SELECT queries only.)"
                )
            if isinstance(node, exp.Lock):
                raise SqlGuardError(
                    "禁止使用行锁子句（FOR UPDATE / FOR SHARE），仅允许只读查询。"
                    " (Row locking clauses FOR UPDATE / FOR SHARE are forbidden.)"
                )
            raise SqlGuardError(
                f"检测到被禁止的 SQL 结构或写操作：{type(node).__name__}，仅允许只读查询 dw.* 视图。"
                f" (Forbidden SQL construct or write operation: {type(node).__name__}.)"
            )

        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise SqlGuardError(
                "禁止使用 WITH RECURSIVE 递归 CTE（存在死循环风险），请改用普通 CTE。"
                " (WITH RECURSIVE is forbidden; please use non-recursive CTEs.)"
            )

    # Extra explicit check for SELECT INTO in case dialect stores it in args
    if stmt.args.get("into") is not None:
        raise SqlGuardError(
            "禁止使用 SELECT ... INTO 语句，仅允许只读查询。"
            " (SELECT INTO is forbidden; read-only SELECT queries only.)"
        )


def _validate_tables(stmt: exp.Expr) -> list[str]:
    referenced: list[str] = []
    seen: set[str] = set()

    for table in stmt.find_all(exp.Table):
        # Table-valued expressions such as FROM UNNEST(...) or FROM dblink(...)
        if isinstance(table.this, exp.Func):
            # Allowed table-valued functions are validated in _validate_functions;
            # reject anything other than UNNEST as a table source explicitly.
            if not isinstance(table.this, exp.Unnest):
                fn_label = (
                    _extract_func_name(table.this)
                    if isinstance(table.this, exp.Anonymous)
                    else type(table.this).__name__
                )
                raise SqlGuardError(
                    f"禁止在 FROM/JOIN 中调用表值函数 '{fn_label}'（仅允许 UNNEST）。"
                    f" (Table-valued function '{fn_label}' is not allowed in FROM/JOIN; only UNNEST is permitted.)"
                )
            continue

        if table.catalog:
            raise SqlGuardError(
                f"禁止跨数据库/目录查询 '{table.sql(dialect='postgres')}'，仅允许查询 dw.* 视图。"
                f" (Cross-catalog table access is forbidden; use dw.* views only.)"
            )

        schema = (table.db or "").strip('"').lower()
        name = (table.name or "").strip('"').lower()

        if not name:
            # Derived/anonymous placeholder without a relation name (e.g. subquery wrapper)
            continue

        # Exempt unqualified CTE aliases that are lexically in scope
        if not schema and name in _in_scope_cte_names(table):
            continue

        full_name = f"{schema}.{name}" if schema else name
        if full_name not in ALLOWED_TABLES:
            allowed_list = ", ".join(sorted(ALLOWED_TABLES))
            if schema == "olist":
                hint = (
                    f"禁止直接查询原始表 '{full_name}'，请改用预聚合视图：{allowed_list}。"
                    f" (Direct access to raw table '{full_name}' is forbidden; use {allowed_list}.)"
                )
            elif schema in {"app", "pg_catalog", "information_schema"} or name.startswith("pg_"):
                hint = (
                    f"禁止访问应用内部表或系统目录 '{full_name}'，仅允许查询：{allowed_list}。"
                    f" (Access to internal/system relation '{full_name}' is forbidden; allowed views: {allowed_list}.)"
                )
            else:
                hint = (
                    f"表或视图 '{full_name}' 不在白名单内，请使用带 dw. 前缀的合法视图：{allowed_list}。"
                    f" (Table '{full_name}' is not allowed; please query one of: {allowed_list}.)"
                )
            raise SqlGuardError(hint)

        if full_name not in seen:
            seen.add(full_name)
            referenced.append(full_name)

    return referenced


def _validate_functions(stmt: exp.Expr) -> None:
    # Check schema-qualified calls (Dot where expression is a Func/Anonymous)
    allowed_qualified_nodes: set[int] = set()
    for dot in stmt.find_all(exp.Dot):
        if isinstance(dot.expression, exp.Func):
            qualifier = dot.this.sql(dialect="postgres").strip('"').lower()
            if isinstance(dot.expression, exp.Anonymous):
                fname = _extract_func_name(dot.expression)
                arg_count = len(dot.expression.expressions)
            else:
                fname = (dot.expression.sql_name() or type(dot.expression).__name__).lower()
                arg_count = len(list(dot.expression.iter_expressions()))

            key = (qualifier, fname)
            if key in ALLOWED_QUALIFIED_FUNCS:
                expected_args = ALLOWED_QUALIFIED_FUNCS[key]
                if expected_args is not None and arg_count != expected_args:
                    raise SqlGuardError(
                        f"函数 {qualifier}.{fname}() 需要 {expected_args} 个参数，实际传入 {arg_count} 个。"
                        f" (Function {qualifier}.{fname}() expects {expected_args} arguments.)"
                    )
                allowed_qualified_nodes.add(id(dot.expression))
            else:
                raise SqlGuardError(
                    f"禁止调用带 Schema 限定函数 '{qualifier}.{fname}()'，仅允许 dw.sim_now()。"
                    f" (Schema-qualified function '{qualifier}.{fname}()' is forbidden; only dw.sim_now() is allowed.)"
                )

    for node in stmt.walk():
        if not isinstance(node, exp.Func):
            continue

        if id(node) in allowed_qualified_nodes:
            continue

        if isinstance(node, exp.Anonymous):
            fname = _extract_func_name(node)
            if fname in {"now", "clock_timestamp", "statement_timestamp", "transaction_timestamp"}:
                raise SqlGuardError(
                    f"禁止使用系统实时时钟函数 '{fname}()'，请改用模拟时钟函数 dw.sim_now()。"
                    f" (Real-time clock function '{fname}()' is forbidden; use dw.sim_now() instead.)"
                )
            if fname not in ALLOWED_ANONYMOUS_FUNCS:
                raise SqlGuardError(
                    f"禁止调用函数 '{fname}()'，该函数不在安全白名单内。"
                    f" (Function '{fname}()' is not in the security allowlist.)"
                )
            continue

        if isinstance(node, _CLOCK_FUNC_TYPES):
            fn_label = node.sql_name() or type(node).__name__
            raise SqlGuardError(
                f"禁止使用 '{fn_label}'，为保持数据回放口径一致，请改用 dw.sim_now()。"
                f" ('{fn_label}' is forbidden; use dw.sim_now() for consistent simulation clock queries.)"
            )

        if not isinstance(node, ALLOWED_FUNC_TYPES):
            fn_label = (node.sql_name() or type(node).__name__).upper()
            raise SqlGuardError(
                f"禁止调用函数或表达式 '{fn_label}'，该函数不在安全白名单内。"
                f" (Function '{fn_label}' is not in the security allowlist.)"
            )


def _extract_and_clamp_limit(
    stmt: exp.Select | exp.SetOperation,
    *,
    default_limit: int,
    max_limit: int,
) -> int:
    """Validate and clamp top-level LIMIT/FETCH, also clamping excessive inner numeric limits."""
    top_limit = stmt.args.get("limit")

    # Inspect nested LIMIT/FETCH clauses (subqueries/CTEs) for abuse
    for node in stmt.walk():
        if node is stmt or node is top_limit:
            continue
        if isinstance(node, (exp.Limit, exp.Fetch)):
            inner_val = _parse_limit_node(node, default_limit=default_limit, max_limit=max_limit)
            if inner_val > max_limit:
                node.replace(exp.Limit(expression=exp.Literal.number(max_limit)))

    if top_limit is None:
        return min(default_limit, max_limit)

    raw_limit = _parse_limit_node(top_limit, default_limit=default_limit, max_limit=max_limit)
    return min(raw_limit, max_limit)


def _parse_limit_node(
    limit_node: exp.Expr,
    *,
    default_limit: int,
    max_limit: int,
) -> int:
    if isinstance(limit_node, exp.Limit):
        expr = limit_node.expression
    elif isinstance(limit_node, exp.Fetch):
        expr = limit_node.args.get("count")
        if expr is None:
            return 1
    else:
        raise SqlGuardError(
            "不支持的 LIMIT 语法，请使用非负整数常量 LIMIT N。"
            " (Unsupported LIMIT syntax; please use a non-negative integer constant.)"
        )

    if isinstance(expr, exp.Literal) and expr.is_int:
        value = int(expr.this)
        if value < 0:
            raise SqlGuardError(
                "LIMIT 不能为负数，请指定 0 到 10000 之间的整数。"
                " (LIMIT cannot be negative.)"
            )
        return value

    # Reject dynamic expressions, subqueries, negative numbers, LIMIT ALL / LIMIT NULL
    expr_sql = expr.sql(dialect="postgres") if isinstance(expr, exp.Expr) else str(expr)
    if isinstance(expr, exp.Neg):
        raise SqlGuardError(
            f"LIMIT 不能为负数（{expr_sql}），请指定非负整数。"
            f" (Negative LIMIT '{expr_sql}' is forbidden.)"
        )
    raise SqlGuardError(
        f"不支持非整数或无界 LIMIT（{expr_sql}），请使用具体整数（最大 {max_limit}，默认 {default_limit}）。"
        f" (Dynamic or unbounded LIMIT '{expr_sql}' is forbidden; use an integer constant <= {max_limit}.)"
    )


def validate_and_rewrite_sql(
    raw_sql: str,
    *,
    default_limit: int = 1000,
    max_limit: int = 10000,
) -> SqlGuardResult:
    """Validate SQL via PostgreSQL AST allowlists and rewrite LIMIT to N and N+1."""
    if not isinstance(raw_sql, str) or not raw_sql.strip():
        raise SqlGuardError("SQL 语句不能为空。(SQL query cannot be empty.)")

    if "\x00" in raw_sql:
        raise SqlGuardError("SQL 语句包含非法空字节。(SQL contains forbidden NUL byte.)")

    if len(raw_sql) > MAX_SQL_LENGTH:
        raise SqlGuardError(
            f"SQL 语句长度超过上限（{MAX_SQL_LENGTH} 字符）。"
            f" (SQL length exceeds maximum allowed {MAX_SQL_LENGTH} characters.)"
        )

    if default_limit < 0 or max_limit < 1 or default_limit > max_limit:
        raise ValueError("Invalid default_limit / max_limit configuration")

    try:
        statements = sqlglot.parse(raw_sql, read="postgres")
    except (ParseError, SqlglotError) as exc:
        raise SqlGuardError(
            f"PostgreSQL 语法解析失败：{exc}。请确认使用标准 PostgreSQL 17 语法查询 dw.* 视图。"
            f" (PostgreSQL syntax parse error: {exc}.)"
        ) from exc

    # Reject multi-statements while allowing a single optional trailing semicolon
    non_empty = [s for s in statements if s is not None and not isinstance(s, exp.Semicolon)]
    if len(non_empty) == 0:
        raise SqlGuardError("SQL 语句不能为空。(SQL query cannot be empty.)")
    if len(non_empty) > 1:
        raise SqlGuardError(
            "禁止一次执行多条 SQL 语句（检测到分号分隔的多语句），请仅提交单条 SELECT 查询。"
            " (Multiple SQL statements are forbidden; submit a single SELECT query.)"
        )
    # Also reject empty double-semicolon chains such as "SELECT ...; ;"
    if len(statements) > 2:
        raise SqlGuardError(
            "禁止包含多余分号或多语句结构，请仅提交单条 SELECT 查询。"
            " (Extra semicolons / multi-statement syntax is forbidden.)"
        )

    stmt = non_empty[0]

    # (a) Single Select / SetOperation & no DML/DDL/INTO/Lock/Command/WITH RECURSIVE
    _validate_structure_and_forbidden_nodes(stmt)
    assert isinstance(stmt, (exp.Select, exp.SetOperation))

    # (b) Table allowlist with scoped CTE alias exemption
    tables = _validate_tables(stmt)

    # (c) Function allowlist (specialized AST nodes + exp.Anonymous + dw.sim_now())
    _validate_functions(stmt)

    # (d) Subquery nesting depth <= 4 & JOIN count <= 6
    depth = _compute_max_subquery_depth(stmt)
    if depth > MAX_SUBQUERY_DEPTH:
        raise SqlGuardError(
            f"子查询嵌套深度为 {depth}，超过上限 {MAX_SUBQUERY_DEPTH}，请使用扁平 CTE 简化查询。"
            f" (Subquery nesting depth {depth} exceeds max {MAX_SUBQUERY_DEPTH}.)"
        )

    join_count = sum(1 for _ in stmt.find_all(exp.Join))
    if join_count > MAX_JOIN_COUNT:
        raise SqlGuardError(
            f"JOIN 数量为 {join_count}，超过上限 {MAX_JOIN_COUNT}，请直接利用预聚合的 dw.* 宽表视图。"
            f" (JOIN count {join_count} exceeds max {MAX_JOIN_COUNT}.)"
        )

    # (e) Clamp LIMIT and produce safe_sql (LIMIT N) and exec_sql (LIMIT N + 1)
    effective_limit = _extract_and_clamp_limit(
        stmt,
        default_limit=default_limit,
        max_limit=max_limit,
    )

    safe_ast = stmt.copy()
    safe_ast.set("limit", exp.Limit(expression=exp.Literal.number(effective_limit)))
    safe_sql = safe_ast.sql(dialect="postgres", comments=False)

    exec_ast = stmt.copy()
    exec_ast.set("limit", exp.Limit(expression=exp.Literal.number(effective_limit + 1)))
    exec_sql = exec_ast.sql(dialect="postgres", comments=False)

    return SqlGuardResult(
        safe_sql=safe_sql,
        exec_sql=exec_sql,
        limit=effective_limit,
        tables=tables,
    )
