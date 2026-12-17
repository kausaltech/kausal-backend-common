from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import time
from abc import ABC, abstractmethod
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Any, override

from django.core.cache import cache
from django.db import connections
from django.http.request import HttpRequest
from strawberry.channels import ChannelsRequest, GraphQLWSConsumer
from strawberry.exceptions import StrawberryGraphQLError
from strawberry.extensions import SchemaExtension as StrawberrySchemaExtension
from strawberry.types.graphql import OperationType

import meteorjson
import sentry_sdk
from loguru import logger
from sentry_sdk import metrics
from sentry_sdk.traces import SegmentNameSource

from kausal_common.deployment import env_bool, get_deployment_build_id
from kausal_common.strawberry.context import GraphQLContext
from kausal_common.users import user_or_none

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from django.contrib.sessions.backends.base import SessionBase
    from graphql import ExecutionResult

    from kausal_common.asgi.types import ASGICommonScope

    from users.models import User

    from .schema import Schema


logger = logger.bind(name='graphql', markup=True)


@dataclasses.dataclass
class GraphQLPerfNode:
    id: str


class SchemaExtension[Ctx: GraphQLContext](StrawberrySchemaExtension):
    context_class: type[Ctx]

    def __init__(self, *, context_class: type[Ctx] | None = None, **kwargs):
        super().__init__(**kwargs)
        if getattr(self, 'context_class', None) is None:
            if context_class is None:
                raise ValueError('context_class must be set')
            self.context_class = context_class

    def get_ws_consumer(self) -> GraphQLWSConsumer:
        ctx = self.get_context()
        assert isinstance(ctx.request, GraphQLWSConsumer)
        return ctx.request

    def get_http_request(self) -> HttpRequest:
        ctx = self.get_context()
        assert isinstance(ctx.request, HttpRequest)
        return ctx.request

    def get_user(self) -> User | None:
        ctx = self.get_context()
        request = ctx.request
        if isinstance(request, HttpRequest):
            return user_or_none(request.user)
        scope = ctx.get_scope()
        return user_or_none(scope.get('user'))

    def get_session(self) -> SessionBase | None:
        ctx = self.get_context()
        request = ctx.request
        if isinstance(request, HttpRequest):
            return request.session

        scope: ASGICommonScope
        scope = ctx.get_scope()
        return scope.get('session')

    def get_request_headers(self) -> Mapping[str, str]:
        ctx = self.get_context()
        if isinstance(ctx.request, (HttpRequest, ChannelsRequest)):
            return ctx.request.headers
        scope = ctx.get_scope()
        headers_list = scope.get('headers', [])
        headers = {key.decode('utf8'): value.decode('utf8') for key, value in headers_list}
        return headers

    def get_context(self) -> Ctx:
        ctx = self.execution_context.context
        assert isinstance(ctx, self.context_class)
        return ctx

    def get_schema(self) -> Schema:
        from .schema import Schema

        assert isinstance(self.execution_context.schema, Schema)
        return self.execution_context.schema


class LoggingTracingExtension(SchemaExtension[GraphQLContext]):
    def get_log_context(self) -> dict[str, Any]:
        exec_ctx = self.execution_context
        log_ctx: dict[str, Any] = {}
        log_ctx['graphql.operation.name'] = exec_ctx.operation_name or '<unnamed>'
        log_ctx['graphql.operation.type'] = exec_ctx.operation_type.value
        return log_ctx

    def get_op_type(self, lower_case: bool = False) -> str:
        exec_ctx = self.execution_context
        op_type: str
        match exec_ctx.operation_type:
            case OperationType.QUERY:
                op_type = 'Query'
            case OperationType.MUTATION:
                op_type = 'Mutation'
            case OperationType.SUBSCRIPTION:
                op_type = 'Subscription'
            case _:
                op_type = 'Unknown'
        return op_type.lower() if lower_case else op_type

    def configure_root_transaction(self) -> None:
        exec_ctx = self.execution_context
        name = exec_ctx.operation_name or '<unnamed>'

        # Error events take their transaction name from the scope, which copied it from the
        # request's segment span when the ASGI middleware started it. set_transaction_name()
        # renames both, and the custom source keeps the ASGI event processor from replacing
        # it with the request URL.
        sentry_sdk.get_current_scope().set_transaction_name(name, source=SegmentNameSource.CUSTOM)

        span = self.get_context().sentry_request_span
        if span is None:
            return

        span.set_attribute('graphql.operation.name', name)
        span.set_attribute('graphql.operation.type', self.get_op_type(lower_case=True))

        if sentry_sdk.get_client().spotlight:
            span.set_attribute('graphql.document', exec_ctx.query or '')
            span.set_attribute('graphql.variables', meteorjson.dumps(exec_ctx.variables or {}).decode('utf8'))

        ctx = self.get_context()
        if ctx.referer:
            span.set_attribute('http.request.header.referer', ctx.referer)
        if ctx.user is not None:
            token_auth = ctx.get_token_auth()
            if token_auth is not None and token_auth.token_type:
                span.set_attribute('auth.method', token_auth.token_type)
            else:
                span.set_attribute('auth.method', 'session')

    def on_operation(self) -> Generator[None]:
        # A request can be rejected before it is validated: authentication runs in
        # on_operation, and a document that does not parse never reaches validation. Name the
        # segment now if the client named the operation; on_validate fills in the rest.
        name = self.execution_context.operation_name
        if name:
            sentry_sdk.get_current_scope().set_transaction_name(name, source=SegmentNameSource.CUSTOM)
        # No child span has been opened yet, so the current span is the request's own.
        # Schema.process_errors() records the outcome on it once errors are known.
        span = sentry_sdk.get_current_span()
        self.get_context().sentry_request_span = span
        if span is not None:
            span.set_attribute('graphql.operation.outcome', 'success')
        yield None

    def on_validate(self) -> Generator[None]:
        """
        Configure the Sentry root transaction for the GraphQL operation.

        It's done at on_validate(), because by now the query has been parsed.
        """
        self.configure_root_transaction()
        yield None

    def on_execute(self) -> Generator[None]:
        exec_ctx = self.execution_context
        op_type = self.get_op_type()
        if exec_ctx.operation_name:
            span_name = f'{exec_ctx.operation_name}'
        else:
            span_name = f'{op_type} <unnamed>'

        query = self.execution_context.query
        if env_bool('LOG_GRAPHQL_QUERIES', default=False) and query:
            from rich.console import Console
            from rich.syntax import Syntax

            console = Console()
            syntax = Syntax(code=query, lexer='graphql')
            console.print(syntax)
            console.print('Variables:')
            console.print(json.dumps(self.execution_context.variables, indent=2))

        with (
            sentry_sdk.start_span(name=span_name, attributes={'sentry.op': 'graphql.execute'}),
            logger.contextualize(**self.get_log_context()),
            self.collect_execution_metrics(),
        ):
            yield None

    @contextmanager
    def collect_execution_metrics(self) -> Generator[None]:
        exec_ctx = self.execution_context
        ctx = self.get_context()
        sql_queries = 0

        def count_query(execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any) -> Any:
            nonlocal sql_queries
            sql_queries += 1
            return execute(sql, params, many, context)

        # Django connections and their execute wrappers are thread-local. Async
        # resolvers may dispatch ORM work to other threads, so don't report a
        # misleading partial SQL count for async execution.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            count_sql = True
        else:
            count_sql = False

        with ExitStack() as stack:
            _rich_traceback_omit = True
            if count_sql:
                for connection in connections.all():
                    stack.enter_context(connection.execute_wrapper(count_query))
            started_at = time.perf_counter_ns()
            failed = False
            try:
                yield None
            except BaseException:
                failed = True
                raise
            finally:
                duration_ms = (time.perf_counter_ns() - started_at) / 1_000_000
                # Cache extensions run inside this hook and may short-circuit
                # resolver execution by setting execution_context.result.
                if not ctx.graphql_cache_hit and exec_ctx.operation_type != OperationType.SUBSCRIPTION:
                    attributes = {
                        **ctx.get_metric_attributes(),
                        'graphql.operation.type': exec_ctx.operation_type.value,
                        'graphql.operation.name': exec_ctx.operation_name or '<unnamed>',
                        'graphql.operation.outcome': 'error'
                        if failed or (exec_ctx.result and exec_ctx.result.errors)
                        else 'success',
                    }
                    metrics.distribution('graphql.execute.duration', duration_ms, unit='millisecond', attributes=attributes)
                    if count_sql:
                        metrics.count('graphql.execute.sql_queries', sql_queries, attributes=attributes)
                        metrics.distribution('graphql.execute.sql_queries_per_operation', sql_queries, attributes=attributes)


class ExecutionCacheExtension[Ctx: GraphQLContext](SchemaExtension[Ctx], ABC):
    def log(self, level: str, msg, *args, depth: int = 0, **kwargs):
        exec_ctx = self.execution_context
        op_name = exec_ctx.operation_name or '<unnamed>'
        op_type = exec_ctx.operation_type.value
        log = logger.opt(depth=1 + depth)
        log.log(level, 'GQL [blue]%s[/] [bright_magenta]%s[/]: %s' % (op_type, op_name, msg), *args, **kwargs)

    def set_reason(self, reason: str) -> None:
        ctx = self.get_context()
        ctx.graphql_no_cache_reason = reason

    @abstractmethod
    def get_cache_key_parts(self) -> list[str] | None: ...

    def get_uncacheable_reason(self) -> str | None:
        """Return why the operation must not be cached, or None if it may be."""
        if self.get_context().graphql_perf_profiling:
            # A cached result would have nothing to profile, and the profile must not be cached.
            return 'performance is being profiled'
        if env_bool('DISABLE_GRAPHQL_CACHE', default=False):
            return 'cache disabled by env variable'
        if self.execution_context.operation_type != OperationType.QUERY:
            return 'not a query'
        if self.get_user() is not None:
            return 'user authenticated'
        return None

    def get_cache_key(self):
        exec_ctx = self.execution_context
        if not exec_ctx.query:
            return None

        reason = self.get_uncacheable_reason()
        if reason is not None:
            self.set_reason(reason)
            return None

        other_parts = self.get_cache_key_parts()
        if other_parts is None:
            return None

        m = hashlib.md5(usedforsecurity=False)
        # Include build ID in the cache key to invalidate the cache when a new version is deployed.
        if build_id := get_deployment_build_id():
            m.update(build_id.encode('utf8'))

        if exec_ctx.operation_name:
            m.update(exec_ctx.operation_name.encode('utf8'))
        if exec_ctx.variables:
            m.update(json.dumps(exec_ctx.variables, sort_keys=True, ensure_ascii=True).encode('ascii'))
        m.update(exec_ctx.query.encode('utf8'))
        key = m.hexdigest()
        parts = [key]

        m = hashlib.md5(usedforsecurity=False)
        for part in other_parts:
            m.update(part.encode('utf8'))
        parts.append(m.hexdigest())
        return ':'.join(parts)

    def get_from_cache(self, key):
        return cache.get(key)

    def store_to_cache(self, key, result):
        return cache.set(key, result, timeout=30 * 60)

    @override
    def on_execute(self) -> Generator[None]:
        exec_ctx = self.execution_context
        ctx = self.get_context()

        def enter(id: str):  # noqa: ANN202
            return ctx.graphql_perf.exec_node(GraphQLPerfNode(id))

        span = sentry_sdk.get_current_span()

        with (
            enter('get query cache key'),
            sentry_sdk.start_span(name='get query cache key', attributes={'sentry.op': 'graphql.cache.key'}),
        ):
            cache_key = self.get_cache_key()

        result: ExecutionResult | None = None
        if cache_key is not None:
            with sentry_sdk.start_span(name='get query cache value', attributes={'sentry.op': 'graphql.cache.get'}):
                result = self.get_from_cache(cache_key)

        cache_reason = ''
        if cache_key is None:
            cache_res = 'disabled'
            color = 'bright_magenta'
            if ctx.graphql_no_cache_reason:
                cache_reason = f' ({ctx.graphql_no_cache_reason})'
        elif result is None:
            cache_res = 'miss'
            color = 'yellow'
        else:
            cache_res = 'hit'
            color = 'green'

        if span is not None:
            span.set_attribute('cache', cache_res)

        self.log('INFO', 'cache [%s]%s[/]%s' % (color, cache_res, cache_reason))
        if result is not None:
            ctx.graphql_cache_hit = True
            exec_ctx.result = result
        else:
            ctx.graphql_cache_key = cache_key

        yield None

    @override
    def get_results(self) -> dict[str, Any]:
        # Since there is no hook for extensions to process final results,
        # we need to do the cache store here.
        result = self.execution_context.result
        exec_ctx = self.get_context()
        if result is None or result.errors or exec_ctx.graphql_cache_key is None:
            return {}
        self.store_to_cache(exec_ctx.graphql_cache_key, result)
        return {}


class AuthenticationExtension[Ctx: GraphQLContext](SchemaExtension[Ctx], ABC):
    @override
    def on_operation(self) -> Generator[None]:
        ctx = self.get_context()
        token_auth = ctx.get_token_auth()
        if token_auth is not None and token_auth.error:
            raise StrawberryGraphQLError(
                str(token_auth.error),
                extensions={'code': 'UNAUTHENTICATED'},
            )
        yield
