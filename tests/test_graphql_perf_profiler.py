from __future__ import annotations

import strawberry as sb
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.http import HttpRequest

import pytest

from kausal_common.strawberry.context import GraphQLContext
from kausal_common.strawberry.perf_profiler import (
    ENABLE_ENV_VAR,
    PerfProfilerExtension,
    normalize_sql,
    perf_profiling_enabled,
)

pytestmark = pytest.mark.django_db


def run_sql(*statements: str) -> None:
    with connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)


@sb.type
class Item:
    id: int

    @sb.field
    def detail(self) -> int:
        # One query per item: the N+1 pattern.
        run_sql('SELECT 1')
        return self.id

    @sb.field
    def plain(self) -> int:
        return self.id


@sb.type
class ContentTypeNode:
    model: str


@sb.type
class ProfiledQuery:
    @sb.field
    def items(self) -> list[Item]:
        run_sql('SELECT 2')
        return [Item(id=i) for i in range(3)]

    @sb.field
    def content_types(self) -> list[ContentTypeNode]:
        # Lazy: graphql-core would only evaluate it after the resolver has returned.
        return ContentType.objects.all()  # type: ignore[return-value]


def execute(query: str):
    schema = sb.Schema(query=ProfiledQuery, extensions=[PerfProfilerExtension])
    result = schema.execute_sync(query, context_value=GraphQLContext(request=HttpRequest(), response=None))
    assert not result.errors
    assert result.extensions is not None
    return result.extensions['perfProfile']


def test_counts_queries_per_field():
    report = execute('{ items { detail plain } aliased: items { plain } }')
    fields = {f['path']: f for f in report['fields']}
    assert report['totalQueries'] == 5
    assert report['outsideResolvers']['queries'] == 0

    items = fields['items']
    assert (items['calls'], items['queries'], items['totalQueries']) == (1, 1, 4)
    assert not items['nPlusOne']

    detail = fields['items.detail']
    assert (detail['calls'], detail['queries'], detail['totalQueries']) == (3, 3, 3)
    assert detail['nPlusOne']
    assert detail['repeatedSql'] == [{'count': 3, 'sql': 'SELECT 1'}]

    # Response keys, not field names; fields without queries are left out.
    assert fields['aliased']['totalQueries'] == 1
    assert 'items.plain' not in fields
    assert report['fields'][0]['path'] == 'items'


def test_charges_time_to_fields(monkeypatch: pytest.MonkeyPatch):
    import time

    @sb.type
    class SlowQuery:
        @sb.field
        def slow(self) -> int:
            time.sleep(0.02)
            return 1

        @sb.field
        def fast(self) -> int:
            return 1

    schema = sb.Schema(query=SlowQuery, extensions=[PerfProfilerExtension])
    result = schema.execute_sync('{ slow fast }', context_value=GraphQLContext(request=HttpRequest(), response=None))
    assert result.extensions is not None
    report = result.extensions['perfProfile']
    fields = {f['path']: f for f in report['fields']}
    assert fields['slow']['timeMs'] >= 20
    assert fields['slow']['totalTimeMs'] == fields['slow']['timeMs']
    # Fields with no queries are reported only if they took a noticeable time.
    assert 'fast' not in fields
    assert report['totalTimeMs'] >= fields['slow']['timeMs']


def test_lazy_queryset_is_charged_to_its_field():
    report = execute('{ contentTypes { model } }')
    fields = {f['path']: f for f in report['fields']}
    assert fields['contentTypes']['queries'] == 1
    ct_model = fields.get('contentTypes.model')
    if ct_model:
        assert ct_model['queries'] == 0


def test_normalize_sql_collapses_in_lists():
    assert normalize_sql('SELECT * FROM t WHERE id IN (%s, %s, %s)') == 'SELECT * FROM t WHERE id IN (%s, ...)'
    assert normalize_sql('SELECT * FROM t WHERE id IN (%s)') == 'SELECT * FROM t WHERE id IN (%s)'


@pytest.mark.parametrize(('value', 'expected'), [('1', True), ('true', True), ('0', False), (None, False)])
def test_perf_profiling_enabled(monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool):
    if value is None:
        monkeypatch.delenv(ENABLE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(ENABLE_ENV_VAR, value)
    assert perf_profiling_enabled() is expected
