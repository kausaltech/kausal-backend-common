from __future__ import annotations

from types import SimpleNamespace

from django.apps import AppConfig
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.test.utils import isolate_apps

import pytest
from asgiref.sync import async_to_sync
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from jsonschema import validate

from kausal_common.mcp import django_models


@pytest.fixture
def discovery(monkeypatch):
    with isolate_apps('django.contrib.contenttypes', 'django.contrib.messages', 'kausal_common.mcp.tests') as registry:
        assert registry is not None
        registry.register_model('contenttypes', ContentType)

        class Parent(models.Model):  # noqa: DJ008 - schema-only fixture
            """
            Records from an external system.

            Additional implementation details should not be listed.
            """

            code = models.CharField(max_length=20, unique=True, db_column='external_code', help_text='External identifier')
            status = models.CharField(max_length=10, choices=[('a', 'Active'), ('i', 'Inactive')])

            class Meta:
                app_label = 'tests'
                db_table = 'discovery_parent'

        class Child(models.Model):  # noqa: DJ008 - schema-only fixture
            parent = models.ForeignKey(Parent, to_field='code', db_column='parent_code', on_delete=models.CASCADE)
            parents = models.ManyToManyField(Parent, related_name='linked_children')

            class Meta:
                app_label = 'tests'

        class Inherited(Parent):  # noqa: DJ008 - schema-only fixture
            detail = models.TextField(null=True)

            class Meta:
                app_label = 'tests'

        class Proxy(Parent):  # noqa: DJ008 - schema-only fixture
            class Meta:
                app_label = 'tests'
                proxy = True

        monkeypatch.setattr(django_models, 'apps', registry)
        request = SimpleNamespace(scope={'user': SimpleNamespace(is_authenticated=True, is_active=True, is_superuser=True)})
        monkeypatch.setattr(django_models, 'get_http_request', lambda: request)
        provider = django_models.create_django_models_provider(first_party_apps=['kausal_common.mcp.tests'])
        yield provider, request


def call(provider, name, **arguments):
    tool = async_to_sync(provider.get_tool)(name)
    assert tool is not None
    result = async_to_sync(tool.run)(arguments)
    validate(result.structured_content, tool.output_schema)
    assert result.content[0].text
    return result.structured_content


def test_app_and_model_selection(discovery):
    provider, _ = discovery
    assert [app['app_label'] for app in call(provider, 'list_django_apps')['apps']] == ['tests']
    all_apps = call(provider, 'list_django_apps', include_third_party=True)['apps']
    assert {app['app_label'] for app in all_apps} == {'tests', 'contenttypes'}
    assert all('first_party' in app for app in all_apps)
    assert all(model['model_label'].startswith('tests.') for model in call(provider, 'list_django_models')['models'])
    third_party = call(provider, 'list_django_models', app_labels=['contenttypes'])['models']
    assert [model['model_label'] for model in third_party] == ['contenttypes.ContentType']
    assert call(provider, 'list_django_models', app_labels=[])['models'] == []
    assert len(call(provider, 'list_django_models', search='EXTERNAL_NOT_FOUND')['models']) == 0
    assert [model['model_label'] for model in call(provider, 'list_django_models', search='tests.Proxy')['models']] == [
        'tests.Proxy'
    ]


def test_app_descriptions_use_only_the_concrete_configs_first_docstring_line(discovery, monkeypatch):
    provider, _ = discovery
    app = django_models.apps.get_app_config('tests')

    class DescribedConfig(AppConfig):
        """
        Example data for schema discovery.

        This additional detail should not appear in the app list.
        """

    described = DescribedConfig(app.name, app.module)
    described.apps = app.apps
    described.models = app.models
    monkeypatch.setitem(django_models.apps.app_configs, 'tests', described)
    tool = async_to_sync(provider.get_tool)('list_django_apps')
    result = async_to_sync(tool.run)({})
    description = result.structured_content['apps'][0]['description']
    assert description == 'Example data for schema discovery.'
    assert description in result.content[0].text
    assert 'additional detail' not in result.content[0].text

    class UndocumentedConfig(DescribedConfig):
        pass

    undocumented = UndocumentedConfig(app.name, app.module)
    assert django_models._app_description(undocumented) is None
    assert django_models._app_description(app) is None


def test_missing_descriptions_are_omitted_from_text_and_json(discovery):
    provider, _ = discovery
    result = call(provider, 'list_django_apps')
    assert 'description' not in result['apps'][0]
    assert 'verbose_name' not in result['apps'][0]
    tool = async_to_sync(provider.get_tool)('list_django_apps')
    assert async_to_sync(tool.run)({}).content[0].text.startswith('tests (')

    listed = call(provider, 'list_django_models')['models']
    child = next(model for model in listed if model['model_label'] == 'tests.Child')
    assert 'description' not in child
    assert 'verbose_name' not in child
    assert django_models._summary_text(django_models.ModelSummary.model_validate(child)).splitlines()[0] == (
        'tests.Child [tests_child]'
    )


def test_model_docstrings_and_grouped_relationships(discovery):
    provider, _ = discovery
    listed = {model['model_label']: model for model in call(provider, 'list_django_models')['models']}
    assert listed['tests.Parent']['description'] == 'Records from an external system.'
    assert 'description' not in listed['tests.Proxy']
    assert [relation for relation in listed['tests.Child']['relationships']['foreign_keys'] if not relation['reverse']] == [
        {'field': 'parent', 'target_model': 'tests.Parent', 'reverse': False},
    ]
    assert listed['tests.Child']['relationships']['many_to_many'] == [
        {'field': 'parents', 'target_model': 'tests.Parent', 'reverse': False},
    ]
    assert listed['tests.Inherited']['relationships']['one_to_one'] == [
        {'field': 'parent_ptr', 'target_model': 'tests.Parent', 'reverse': False},
    ]
    assert {'field': 'inherited', 'target_model': 'tests.Inherited', 'reverse': True} in (
        listed['tests.Parent']['relationships']['one_to_one']
    )
    tool = async_to_sync(provider.get_tool)('list_django_models')
    text = async_to_sync(tool.run)({'search': 'tests.Child'}).content[0].text
    assert 'FKs:' in text
    assert 'parent -> tests.Parent' in text
    assert 'M2Ms: parents -> tests.Parent' in text
    assert 'related:' not in text
    assert call(provider, 'list_django_models', search='external system')['models'][0]['model_label'] == 'tests.Parent'


def test_model_less_first_party_apps_are_omitted(discovery):
    _, _request = discovery
    provider = django_models.create_django_models_provider(first_party_apps=['django.contrib.messages'])
    labels = {app['app_label'] for app in call(provider, 'list_django_apps')['apps']}
    assert 'messages' not in labels


def test_physical_columns_choices_inheritance_and_proxy(discovery):
    provider, _ = discovery
    result = call(provider, 'describe_django_models', model_labels=['tests.Parent', 'tests.Inherited', 'tests.Proxy'])
    parent, inherited, proxy = result['models']
    fields = {field['name']: field for field in parent['fields']}
    assert fields['code']['column'] == 'external_code'
    assert fields['code']['help_text'] == 'External identifier'
    assert fields['status']['choices'] == [['a', 'Active'], ['i', 'Inactive']]
    inherited_fields = {field['name']: field for field in inherited['fields']}
    assert inherited_fields['code']['table'] == 'discovery_parent'
    assert inherited_fields['detail']['table'] == 'tests_inherited'
    assert inherited_fields['detail']['null'] is True
    assert proxy['proxy'] is True
    assert proxy['concrete_model'] == 'tests.Parent'
    assert proxy['table'] == 'discovery_parent'


def test_foreign_keys_and_many_to_many_tables(discovery):
    provider, _ = discovery
    child, parent = call(provider, 'describe_django_models', model_labels=['tests.Child', 'tests.Parent'])['models']
    fields = {field['name']: field for field in child['fields']}
    assert fields['parent']['relationship']['joins'] == [
        {
            'column': 'parent_code',
            'target_table': 'discovery_parent',
            'target_column': 'external_code',
        }
    ]
    m2m = fields['parents']['relationship']
    assert fields['parents']['column'] is None
    assert m2m['through_table'] == 'tests_child_parents'
    assert (m2m['through_source_column'], m2m['through_target_column']) == ('child_id', 'parent_id')
    reverse = next(field for field in parent['fields'] if field['name'] == 'linked_children')['relationship']
    assert reverse['reverse'] is True
    assert (reverse['through_source_column'], reverse['through_target_column']) == ('parent_id', 'child_id')
    through = call(provider, 'describe_django_models', model_labels=[m2m['through_model']])['models'][0]
    assert through['auto_created'] is True
    assert {'child_id', 'parent_id'} <= {field['column'] for field in through['fields']}


@pytest.mark.parametrize(
    ('name', 'arguments'),
    [
        ('list_django_models', {'app_labels': ['missing']}),
        ('describe_django_models', {'model_labels': ['missing.Model']}),
        ('describe_django_models', {'model_labels': ['NotQualified']}),
    ],
)
def test_unknown_labels(discovery, name, arguments):
    provider, _ = discovery
    with pytest.raises(ToolError, match='Unknown'):
        call(provider, name, **arguments)


@pytest.mark.parametrize(
    ('name', 'arguments'),
    [
        ('list_django_apps', {}),
        ('list_django_models', {}),
        ('describe_django_models', {'model_labels': ['tests.Parent']}),
    ],
)
@pytest.mark.parametrize(
    'user',
    [
        None,
        SimpleNamespace(is_authenticated=False),
        SimpleNamespace(is_authenticated=True, is_active=True, is_superuser=False),
        SimpleNamespace(is_authenticated=True, is_active=False, is_superuser=True),
    ],
)
def test_permissions(discovery, name, arguments, user):
    provider, request = discovery
    request.scope['user'] = user
    with pytest.raises(ToolError, match='active superuser'):
        call(provider, name, **arguments)


def test_providers_merge_and_return_both_representations(discovery):
    provider, _ = discovery
    server = FastMCP('discovery-test')

    @server.tool
    def existing_tool() -> str:
        return 'existing'

    server.add_provider(provider)

    async def check():
        async with Client(server) as client:
            tools = await client.list_tools()
            assert {tool.name for tool in tools} == {
                'existing_tool',
                'list_django_apps',
                'list_django_models',
                'describe_django_models',
            }
            result = await client.call_tool('describe_django_models', {'model_labels': ['tests.Parent']})
            assert result.structured_content['models'][0]['model_label'] == 'tests.Parent'
            assert 'external_code' in result.content[0].text

    async_to_sync(check)()
