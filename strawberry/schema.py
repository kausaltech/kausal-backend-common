from __future__ import annotations

import sys
from abc import ABC
from typing import TYPE_CHECKING, Annotated, Any, override

import strawberry
from django.conf import settings
from django.core.exceptions import PermissionDenied
from graphql import DirectiveLocation, GraphQLError
from strawberry.extensions.context import ExecutingContextManager
from strawberry.extensions.runner import SchemaExtensionsRunner

import sentry_sdk
from loguru import logger
from rich.console import Console
from rich.syntax import Syntax

from kausal_common.graphene.merged_schema import GrapheneStrawberrySchema
from kausal_common.models.types import copy_signature
from kausal_common.sentry.spans import mark_application_error
from kausal_common.strawberry.context import GraphQLContext

if TYPE_CHECKING:
    from strawberry.extensions import SchemaExtension as StrawberrySchemaExtension
    from strawberry.types import ExecutionContext


logger = logger.bind(name='graphql', markup=True)


class ExceptionSafeExecutingContextManager(ExecutingContextManager):
    """Unwind entered execution hooks if a later hook fails during setup."""

    @override
    def __enter__(self) -> None:
        try:
            super().__enter__()
        except BaseException as error:
            self.exit_stack.__exit__(type(error), error, error.__traceback__)
            raise

    @override
    async def __aenter__(self) -> None:
        try:
            await super().__aenter__()
        except BaseException as error:
            await self.async_exit_stack.__aexit__(type(error), error, error.__traceback__)
            raise


class ExceptionSafeSchemaExtensionsRunner(SchemaExtensionsRunner):
    @override
    def executing(self) -> ExceptionSafeExecutingContextManager:
        return ExceptionSafeExecutingContextManager(self.extensions)


@strawberry.directive(
    locations=[DirectiveLocation.QUERY, DirectiveLocation.MUTATION],
    name='locale',
    description='Select locale in which to return data',
)
def locale_directive(info: strawberry.Info, lang: Annotated[str, strawberry.argument(description='Selected language')]):  # pyright: ignore[reportUnusedParameter]
    # Query-level directives do not yet execute in Strawberry
    pass


class Schema(ABC, GrapheneStrawberrySchema):
    @copy_signature(GrapheneStrawberrySchema.__init__)
    def __init__(self, *args, **kwargs: Any):
        FEDERATION_VERSIONS: Any
        try:
            from strawberry.federation.versions import FEDERATION_VERSIONS  # type: ignore
        except ImportError:
            FEDERATION_VERSIONS = None

        directives = [
            *kwargs.pop('directives', []),
            locale_directive,
        ]
        kwargs['directives'] = directives
        if FEDERATION_VERSIONS is None:
            kwargs['enable_federation_2'] = True
        else:
            kwargs['federation_version'] = '2.11'
        super().__init__(*args, **kwargs)

    @override
    def get_extensions(self, sync: bool = False) -> list[StrawberrySchemaExtension]:
        from strawberry.extensions.parser_cache import ParserCache
        from strawberry.extensions.validation_cache import ValidationCache

        from .perf_profiler import PerfProfilerExtension, perf_profiling_enabled

        extensions = super().get_extensions(sync=sync)
        if sync and perf_profiling_enabled():
            # First, so that its operation hook also sees the queries of the other extensions.
            extensions.insert(0, PerfProfilerExtension())
        extensions.extend([
            ParserCache(maxsize=100),
            ValidationCache(maxsize=100),
        ])
        return extensions

    @override
    def create_extensions_runner(
        self,
        execution_context: ExecutionContext,
        extensions: list[StrawberrySchemaExtension],
    ) -> SchemaExtensionsRunner:
        return ExceptionSafeSchemaExtensionsRunner(
            execution_context=execution_context,
            extensions=extensions,
        )

    @staticmethod
    def _record_errors_on_request_span(execution_context: ExecutionContext, *, server_error: bool) -> None:
        """
        Mark the request's span with the operation's outcome.

        Like an HTTP 4xx, an error caused by the request (invalid input, authentication,
        permissions) leaves the span's status ok, so that the failure rate counts only
        faults on our side; the outcome attribute still says the operation failed.

        The status itself cannot be set here; see `mark_application_error()`.
        """
        ctx = execution_context.context
        if not isinstance(ctx, GraphQLContext) or ctx.sentry_request_span is None:
            return
        span = ctx.sentry_request_span
        span.set_attribute('graphql.operation.outcome', 'error')
        if server_error:
            mark_application_error(span)

    @override
    def process_errors(self, errors: list[GraphQLError], execution_context: ExecutionContext | None = None) -> None:
        errors_sent = 0
        errors_printed = 0
        server_error = False
        for error in errors:
            path_str = '.'.join(str(part) for part in error.path) if error.path else 'unknown'
            if isinstance(error.original_error, (GraphQLError, PermissionDenied)):
                logger.bind(graphql_path=path_str).warning('Client-side GraphQL error: {}', error.message)
                continue
            if error.original_error is not None:
                # An exception from our code, as opposed to a GraphQLError raised on purpose or
                # a parse or validation error.
                server_error = True
            logger.opt(exception=error.original_error).bind(graphql_path=path_str).error(error)
            errors_printed += 1
            if error.original_error and errors_sent < 5:
                sentry_sdk.capture_exception(error.original_error)
                errors_sent += 1

        if errors and execution_context is not None:
            self._record_errors_on_request_span(execution_context, server_error=server_error)

        print_to_console = settings.DEBUG or ('pytest' in sys.modules)

        if errors and execution_context and execution_context.query and print_to_console and errors_printed:
            console = Console()
            syntax = Syntax(execution_context.query, 'graphql')
            console.print(syntax)
            if execution_context.variables:
                console.print('Variables:', execution_context.variables)
