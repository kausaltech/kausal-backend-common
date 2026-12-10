"""
Per-field SQL query counts and execution times, for finding slow parts of GraphQL operations.

When the `GRAPHQL_ANALYZE_PERF` environment variable is set, the schema adds
`PerfProfilerExtension` to every synchronous operation. It charges every SQL query,
and all elapsed time, to the response field that caused it, and reports the results
in the response's `extensions.perfProfile`.

Execution of an HTTP operation is synchronous and depth-first: a field's resolver
runs, its value is completed (which runs the resolvers of its subfields), and only
then does the next sibling start. So the field whose resolver was entered last is
the one whose work is going on, and each query, and the time until the next field
starts, is charged to it. What happens before the first resolver (authentication,
plan context) is reported under `outsideResolvers`, and so is the time after the
last field's work, when the other extensions finish.

A resolver that returns a lazy list QuerySet would have it evaluated by graphql-core
only after the resolver returns. The extension evaluates it inside the resolver, so
that the queries (and any prefetches) are charged to the field that returned it.

The profiler's own bookkeeping makes the operation somewhat slower, and its time is
charged to the fields too. Compare fields with each other, not with unprofiled runs.
"""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypedDict, override

from django.db import connections
from django.db.models import QuerySet
from graphql import GraphQLNonNull, is_list_type
from strawberry.extensions import SchemaExtension

from kausal_common.deployment import env_bool
from kausal_common.strawberry.context import GraphQLContext

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from graphql import GraphQLResolveInfo
    from graphql.pyutils import Path


ENABLE_ENV_VAR = 'GRAPHQL_ANALYZE_PERF'
RESULTS_KEY = 'perfProfile'
MAX_REPEATED_SQL = 3
MAX_SQL_LENGTH = 1000
MIN_REPORTED_TIME_MS = 1.0
"""Fields that made no queries are reported only if they took at least this long, subfields included."""

_PLACEHOLDER_LIST_RE = re.compile(r'%s(?:\s*,\s*%s)+')

type ResponsePath = tuple[str, ...]


def perf_profiling_enabled() -> bool:
    return env_bool(ENABLE_ENV_VAR, default=False)


def get_response_path(path: Path | None) -> ResponsePath:
    """Return the response keys leading to a field, without list indices."""
    keys: list[str] = []
    while path is not None:
        if isinstance(path.key, str):
            keys.append(path.key)
        path = path.prev
    keys.reverse()
    return tuple(keys)


def returns_list(info: GraphQLResolveInfo) -> bool:
    return_type = info.return_type
    if isinstance(return_type, GraphQLNonNull):
        return_type = return_type.of_type
    return is_list_type(return_type)


def normalize_sql(sql: str) -> str:
    """Make queries that differ only by the length of an `IN (...)` list compare equal."""
    sql = _PLACEHOLDER_LIST_RE.sub('%s, ...', sql)
    if len(sql) > MAX_SQL_LENGTH:
        sql = sql[:MAX_SQL_LENGTH] + '…'
    return sql


def _ms(ns: int) -> float:
    return round(ns / 1_000_000, 1)


@dataclass
class Stats:
    calls: int = 0
    queries: int = 0
    time_ns: int = 0
    sql_time_ns: int = 0
    sql: Counter[str] = field(default_factory=Counter)


class RepeatedSQL(TypedDict):
    count: int
    sql: str


class OutsideResolversReport(TypedDict):
    queries: int
    timeMs: float
    sqlTimeMs: float


class FieldReport(TypedDict):
    path: str
    calls: int
    """How many times the field was resolved (once per list item of its ancestors)."""
    queries: int
    """Queries charged to the field itself."""
    totalQueries: int
    """Queries charged to the field and to every field below it."""
    timeMs: float
    """Time charged to the field itself, its SQL queries included."""
    totalTimeMs: float
    """Time charged to the field and to every field below it."""
    sqlTimeMs: float
    """Time the field's own SQL queries took."""
    nPlusOne: bool
    """The field was resolved more than once and made a query for at least every other resolution."""
    repeatedSql: list[RepeatedSQL]


class PerfProfileReport(TypedDict):
    totalQueries: int
    totalTimeMs: float
    outsideResolvers: OutsideResolversReport
    fields: list[FieldReport]
    """Sorted by `totalTimeMs`, slowest first."""


class PerfProfilerExtension(SchemaExtension):
    current_path: ResponsePath | None
    """The field whose work is going on, or None before the first resolver."""
    switched_at: int
    fields: dict[ResponsePath, Stats]
    outside: Stats

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.current_path = None
        self.switched_at = time.perf_counter_ns()
        self.fields = {}
        self.outside = Stats()

    def current_stats(self) -> Stats:
        if self.current_path is None:
            return self.outside
        return self.fields[self.current_path]

    def switch_to(self, path: ResponsePath | None) -> None:
        """Charge the time since the last switch to the current field, and make `path` current."""
        now = time.perf_counter_ns()
        self.current_stats().time_ns += now - self.switched_at
        self.switched_at = now
        self.current_path = path

    def record_query(self, execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any) -> Any:
        stats = self.current_stats()
        stats.queries += 1
        stats.sql[normalize_sql(sql)] += 1
        started_at = time.perf_counter_ns()
        try:
            return execute(sql, params, many, context)
        finally:
            stats.sql_time_ns += time.perf_counter_ns() - started_at

    @override
    def on_operation(self) -> Generator[None]:
        ctx = self.execution_context.context
        if isinstance(ctx, GraphQLContext):
            # Keeps the execution cache from serving or storing this operation.
            ctx.graphql_perf_profiling = True
        self.switched_at = time.perf_counter_ns()
        with ExitStack() as stack:
            for conn in connections.all():
                stack.enter_context(conn.execute_wrapper(self.record_query))
            yield None
        self.switch_to(None)

    @override
    def on_execute(self) -> Generator[None]:
        yield None
        # What follows the last field's work belongs to the operation, not to the field.
        self.switch_to(None)

    @override
    def resolve(self, _next: Callable[..., Any], root: Any, info: GraphQLResolveInfo, *args: Any, **kwargs: Any) -> Any:
        path = get_response_path(info.path)
        stats = self.fields.get(path)
        if stats is None:
            stats = self.fields[path] = Stats()
        stats.calls += 1
        # Not switched back when the resolver returns: completing the value (and running
        # the subfields' resolvers) still belongs to this field until another field starts.
        self.switch_to(path)
        result = _next(root, info, *args, **kwargs)
        if isinstance(result, QuerySet) and returns_list(info):
            result = list(result)
        return result

    def build_report(self) -> PerfProfileReport:
        total_queries: dict[ResponsePath, int] = defaultdict(int)
        total_time: dict[ResponsePath, int] = defaultdict(int)
        for path, stats in self.fields.items():
            for depth in range(1, len(path) + 1):
                total_queries[path[:depth]] += stats.queries
                total_time[path[:depth]] += stats.time_ns

        min_time_ns = MIN_REPORTED_TIME_MS * 1_000_000
        reports: list[FieldReport] = []
        for path, stats in self.fields.items():
            if not total_queries[path] and total_time[path] < min_time_ns:
                continue
            reports.append(
                FieldReport(
                    path='.'.join(path),
                    calls=stats.calls,
                    queries=stats.queries,
                    totalQueries=total_queries[path],
                    timeMs=_ms(stats.time_ns),
                    totalTimeMs=_ms(total_time[path]),
                    sqlTimeMs=_ms(stats.sql_time_ns),
                    nPlusOne=stats.calls > 1 and stats.queries * 2 >= stats.calls,
                    repeatedSql=[
                        RepeatedSQL(count=count, sql=sql) for sql, count in stats.sql.most_common(MAX_REPEATED_SQL) if count > 1
                    ],
                )
            )
        reports.sort(key=lambda r: (-r['totalTimeMs'], r['path']))

        all_stats = [self.outside, *self.fields.values()]
        return PerfProfileReport(
            totalQueries=sum(s.queries for s in all_stats),
            totalTimeMs=_ms(sum(s.time_ns for s in all_stats)),
            outsideResolvers=OutsideResolversReport(
                queries=self.outside.queries,
                timeMs=_ms(self.outside.time_ns),
                sqlTimeMs=_ms(self.outside.sql_time_ns),
            ),
            fields=reports,
        )

    @override
    def get_results(self) -> dict[str, Any]:
        return {RESULTS_KEY: self.build_report()}
