"""Discover Django's model schema without querying the database."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.apps import AppConfig, apps
from django.db import models
from django.db.models.fields.reverse_related import ForeignObjectRel
from django.utils.encoding import force_str
from django.utils.translation import override
from pydantic import BaseModel, Field, JsonValue

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.providers import LocalProvider
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from kausal_common.users import user_or_none

if TYPE_CHECKING:
    from collections.abc import Sequence


class DjangoApp(BaseModel):
    app_label: str
    name: str
    description: str | None = Field(default=None, exclude_if=lambda value: value is None)
    first_party: bool
    model_count: int


class DjangoApps(BaseModel):
    apps: list[DjangoApp]


class ModelRelation(BaseModel):
    field: str
    target_model: str
    reverse: bool = False


class ModelRelationships(BaseModel):
    foreign_keys: list[ModelRelation] = Field(default_factory=list)
    one_to_one: list[ModelRelation] = Field(default_factory=list)
    many_to_many: list[ModelRelation] = Field(default_factory=list)
    other: list[ModelRelation] = Field(default_factory=list)


class ModelSummary(BaseModel):
    model_label: str
    table: str
    description: str | None = Field(default=None, exclude_if=lambda value: value is None)
    relationships: ModelRelationships


class DjangoModels(BaseModel):
    models: list[ModelSummary]


class ColumnJoin(BaseModel):
    column: str
    target_table: str
    target_column: str


class Relationship(BaseModel):
    target_model: str | None
    reverse: bool = False
    joins: list[ColumnJoin] = Field(default_factory=list)
    through_model: str | None = None
    through_table: str | None = None
    through_source_column: str | None = None
    through_target_column: str | None = None


class FieldDescription(BaseModel):
    name: str
    type: str
    column: str | None
    table: str | None
    null: bool | None
    primary_key: bool
    verbose_name: str
    help_text: str
    max_length: int | None = None
    choices: list[tuple[JsonValue, str]] = Field(default_factory=list)
    relationship: Relationship | None = None


class ModelDescription(ModelSummary):
    concrete_model: str
    proxy: bool
    managed: bool
    auto_created: bool
    fields: list[FieldDescription]


class DjangoModelDescriptions(BaseModel):
    models: list[ModelDescription]
    notes: list[str] = Field(
        default_factory=lambda: [
            'This describes registered Django models, not the live database or SQL permissions.',
            'Raw SQL bypasses model managers, queryset filters, Python properties, and application permissions.',
            'Fields with no column are virtual fields or relationships, not SQL columns.',
        ]
    )


def require_superuser() -> None:
    user = user_or_none(get_http_request().scope.get('user'))
    if user is None or not user.is_active or not user.is_superuser:
        raise ToolError('Django model discovery requires an active superuser.')


def _result(data: BaseModel, text: str) -> ToolResult:
    return ToolResult(content=[TextContent(text=text)], structured_content=data.model_dump(mode='json'))


def _summary(model: type[models.Model]) -> ModelSummary:
    meta = model._meta
    relationships = ModelRelationships()
    for field in sorted(meta.get_fields(include_hidden=True), key=lambda field: field.name):
        if not field.is_relation or field.related_model is None:
            continue
        reverse = isinstance(field, ForeignObjectRel)
        forward = field.field if isinstance(field, ForeignObjectRel) else field
        if isinstance(forward, models.OneToOneField):
            group = relationships.one_to_one
        elif isinstance(forward, models.ManyToManyField):
            group = relationships.many_to_many
        elif isinstance(forward, models.ForeignKey):
            group = relationships.foreign_keys
        else:
            group = relationships.other
        group.append(ModelRelation(field=field.name, target_model=field.related_model._meta.label, reverse=reverse))
    description = _first_docstring_line(model)
    # Django supplies a constructor signature when no model docstring exists.
    generated_doc = f'{model.__name__}({", ".join(field.name for field in meta.fields)})'
    if description == generated_doc:
        description = None
    return ModelSummary(
        model_label=meta.label,
        table=meta.db_table,
        description=description,
        relationships=relationships,
    )


def _relationship(field: models.Field | ForeignObjectRel) -> Relationship | None:
    if not field.is_relation:
        return None
    target = field.related_model
    reverse = isinstance(field, ForeignObjectRel)
    result = Relationship(target_model=target._meta.label if target else None, reverse=reverse)
    forward = field.field if isinstance(field, ForeignObjectRel) else field
    if isinstance(forward, models.ManyToManyField):
        through = forward.remote_field.through
        assert through is not None
        result.through_model = through._meta.label
        result.through_table = through._meta.db_table
        source = forward.m2m_column_name()
        destination = forward.m2m_reverse_name()
        result.through_source_column, result.through_target_column = (destination, source) if reverse else (source, destination)
    elif isinstance(forward, models.ForeignKey):
        for left, right in forward.related_fields:
            source, destination = (right, left) if reverse else (left, right)
            assert source.column is not None
            assert destination.column is not None
            result.joins.append(
                ColumnJoin(
                    column=source.column,
                    target_table=destination.model._meta.db_table,
                    target_column=destination.column,
                )
            )
    return result


def _describe(model: type[models.Model]) -> ModelDescription:
    fields = []
    for field in model._meta.get_fields(include_hidden=True):
        column = field.column if field.concrete else None
        fields.append(
            FieldDescription(
                name=field.name,
                type=type(field).__name__,
                column=column,
                table=field.model._meta.db_table if column else None,
                null=field.null if column else None,
                primary_key=bool(getattr(field, 'primary_key', False)),
                verbose_name=force_str(getattr(field, 'verbose_name', field.name)),
                help_text=force_str(getattr(field, 'help_text', '')),
                max_length=getattr(field, 'max_length', None),
                choices=[(value, force_str(label)) for value, label in field.flatchoices]
                if isinstance(field, models.Field) and field.choices
                else [],
                relationship=_relationship(field),
            )
        )
    concrete_model = model._meta.concrete_model
    assert concrete_model is not None
    return ModelDescription(
        **_summary(model).model_dump(),
        concrete_model=concrete_model._meta.label,
        proxy=model._meta.proxy,
        managed=model._meta.managed,
        auto_created=bool(model._meta.auto_created),
        fields=fields,
    )


def _field_text(field: FieldDescription) -> list[str]:
    options = []
    if field.column:
        options.append(f'column={field.table}.{field.column}')
        options.append(f'null={field.null}')
    else:
        options.append('no SQL column')
    if field.primary_key:
        options.append('primary_key=True')
    if field.max_length is not None:
        options.append(f'max_length={field.max_length}')
    if field.choices:
        options.append(f'choices={field.choices!r}')
    lines = [f'  {field.name} = {field.type}({", ".join(options)})']
    if field.help_text:
        lines.append(f'    {field.help_text}')
    relation = field.relationship
    if relation is None:
        return lines
    lines.append(f'    {"reverse relation" if relation.reverse else "relation"}: {relation.target_model}')
    lines.extend(f'    {join.column} -> {join.target_table}.{join.target_column}' for join in relation.joins)
    if relation.through_model:
        lines.append(
            f'    through {relation.through_model} [{relation.through_table}]: '
            f'source={relation.through_source_column}, target={relation.through_target_column}'
        )
    return lines


def _description_text(data: DjangoModelDescriptions) -> str:
    lines = list(data.notes)
    for model in data.models:
        lines.extend(['', f'{model.model_label} [table: {model.table}]'])
        if model.description:
            lines.append(model.description)
        if model.proxy:
            lines.append(f'  proxy of {model.concrete_model}')
        for field in model.fields:
            lines.extend(_field_text(field))
    return '\n'.join(lines)


def _select_apps(app_labels: list[str] | None, first_party_names: frozenset[str]) -> list[AppConfig]:
    if app_labels is None:
        return [app for app in apps.get_app_configs() if _is_first_party(app, first_party_names)]
    selected = []
    for label in dict.fromkeys(app_labels):
        try:
            selected.append(apps.get_app_config(label))
        except LookupError as exc:
            raise ToolError(f'Unknown app label {label!r}. Use list_django_apps(include_third_party=True).') from exc
    return selected


def _is_first_party(app: AppConfig, names: frozenset[str]) -> bool:
    return app.name in names or app.name == 'kausal_common' or app.name.startswith('kausal_common.')


def _first_docstring_line(cls: type) -> str | None:
    doc = cls.__dict__.get('__doc__')
    return doc.strip().splitlines()[0].strip() if doc and doc.strip() else None


def _app_description(app: AppConfig) -> str | None:
    # Use only the concrete config's own documentation, not an inherited
    # AppConfig docstring describing Django's configuration machinery.
    return _first_docstring_line(type(app)) if type(app) is not AppConfig else None


def _summary_text(model: ModelSummary) -> str:
    heading = f'{model.model_label} [{model.table}]'
    if model.description:
        heading += f': {model.description}'
    lines = [heading]
    for label, relations in [
        ('FKs', model.relationships.foreign_keys),
        ('One-to-one', model.relationships.one_to_one),
        ('M2Ms', model.relationships.many_to_many),
        ('Other relations', model.relationships.other),
    ]:
        if relations:
            lines.append(
                f'  {label}: '
                + ', '.join(
                    f'{relation.field} -> {relation.target_model}' + (' (reverse)' if relation.reverse else '')
                    for relation in relations
                )
            )
    return '\n'.join(lines)


def create_django_models_provider(*, first_party_apps: Sequence[str]) -> LocalProvider:
    """
    Create schema discovery tools for a project's installed apps.

    Supply AppConfig names (e.g. ``actions`` or ``kausal_common.datasets``).
    Explicit app/model selections can also discover third-party apps. The
    first-party classification controls defaults, not authorization.
    """
    provider = LocalProvider()
    first_party_names = frozenset(first_party_apps)
    annotations = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @provider.tool(output_schema=DjangoApps.model_json_schema(), annotations=annotations)
    def list_django_apps(include_third_party: bool = False) -> ToolResult:
        """List Django apps with models and their descriptions; defaults to first-party apps."""
        require_superuser()
        with override('en'):
            data = DjangoApps(
                apps=[
                    DjangoApp(
                        app_label=app.label,
                        name=app.name,
                        description=_app_description(app),
                        first_party=_is_first_party(app, first_party_names),
                        model_count=len(list(app.get_models(include_auto_created=True))),
                    )
                    for app in sorted(apps.get_app_configs(), key=lambda app: app.label)
                    if include_third_party or _is_first_party(app, first_party_names)
                ]
            )
            data.apps = [app for app in data.apps if app.model_count]
        return _result(
            data,
            '\n'.join(
                f'{app.app_label}' + (f': {app.description}' if app.description else '') + f' ({app.model_count} models; '
                f'{"first-party" if app.first_party else "third-party"})'
                for app in data.apps
            )
            or 'No matching apps.',
        )

    @provider.tool(output_schema=DjangoModels.model_json_schema(), annotations=annotations)
    def list_django_models(app_labels: list[str] | None = None, search: str | None = None) -> ToolResult:
        """List model labels, SQL tables and relationship targets. Explicit app_labels may include third-party apps."""
        require_superuser()
        selected = _select_apps(app_labels, first_party_names)
        with override('en'):
            summaries = [_summary(model) for app in selected for model in app.get_models(include_auto_created=True)]
        if search:
            summaries = [
                item
                for item in summaries
                if search.casefold() in f'{item.model_label} {item.table} {item.description or ""}'.casefold()
            ]
        data = DjangoModels(models=sorted(summaries, key=lambda model: model.model_label))
        return _result(
            data,
            '\n'.join(_summary_text(model) for model in data.models) or 'No matching models.',
        )

    @provider.tool(output_schema=DjangoModelDescriptions.model_json_schema(), annotations=annotations)
    def describe_django_models(model_labels: list[str]) -> ToolResult:
        """Describe qualified Django models, including physical columns, choices, inheritance and join tables."""
        require_superuser()
        descriptions = []
        with override('en'):
            for label in dict.fromkeys(model_labels):
                try:
                    model = apps.get_model(label)
                except (LookupError, ValueError) as exc:
                    raise ToolError(f'Unknown model label {label!r}. Use list_django_models to find qualified labels.') from exc
                descriptions.append(_describe(model))
        data = DjangoModelDescriptions(models=descriptions)
        return _result(data, _description_text(data))

    return provider
