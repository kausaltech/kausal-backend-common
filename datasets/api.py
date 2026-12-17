from __future__ import annotations

import typing
import warnings
from typing import Any
from uuid import UUID

# from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Model, Q
from django.db.models.query import prefetch_related_objects
from modeltrans.conf import get_available_languages
from modeltrans.translator import get_i18n_field
from modeltrans.utils import build_localized_fieldname
from rest_framework import permissions, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework_nested.routers import NestedSimpleRouter

from kausal_common.api.bulk import BulkListSerializer, BulkModelViewSet
from kausal_common.users import user_or_anon, user_or_bust

# from users.models import User
from .models import (
    DataPoint,
    DataPointComment,
    Dataset,
    DatasetMetric,
    DatasetSchema,
    DatasetSchemaDimension,
    DatasetSourceReference,
    DataSource,
    Dimension,
    DimensionCategory,
)

if typing.TYPE_CHECKING:
    from rest_framework.fields import Field
    from rest_framework.routers import SimpleRouter

    from .models import DatasetMetricComputation

router = DefaultRouter()
all_routers: list[SimpleRouter] = []


def get_item_with_deprecated_fallback(
    mapping: typing.Mapping[str, typing.Any],
    key: str,
    deprecated_key: str,
    fail_if_not_exists: bool = True,
    default=None,
):
    if key in mapping:
        return mapping[key]
    if deprecated_key in mapping:
        msg = f"The key '{deprecated_key}' is deprecated and will be removed in a future version. Please use '{key}' instead."
        warnings.warn(
            msg,
            DeprecationWarning,
            stacklevel=2,
        )
        return mapping[deprecated_key]
    if fail_if_not_exists:
        raise KeyError(f'Found neither {key} nor deprecated {deprecated_key}')
    return default


class UuidBasedBulkListSerializer[M: Model](BulkListSerializer[M]):
    update_lookup_field = 'uuid'


class UuidSlugRelatedField[M: Model](serializers.SlugRelatedField[M]):
    """
    SlugRelatedField for UUIDs.

    When we use `SlugRelatedField` to refer to a UUID, `SlugRelatedField.to_representation()` would return that UUID as
    a `UUID` object. However, `to_representation()` seems to be supposed to return a primitive type according to the DRF
    documentation. Or at least something that the renderer (e.g., JSONRenderer) can handle.

    https://www.django-rest-framework.org/api-guide/serializers/

    > Takes the object instance that requires serialization, and should return a primitive representation. Typically
    > this means returning a structure of built-in Python datatypes.

    In some places, we use `UUIDField`, whose `to_representation()` method gives us a string. If now we used
    `SlugRelatedField` in other places, we would get `UUID` objects there. This mix of types may lead to problems with,
    e.g., `BulkListSerializer`, which may be unable to find objects because it expects them to be identified by a value
    of a different type.
    """

    def __init__(self, slug_field=None, **kwargs):
        if slug_field is None:
            slug_field = 'uuid'
        super().__init__(slug_field=slug_field, **kwargs)

    def to_representation(self, obj):
        uuid = super().to_representation(obj)
        assert isinstance(uuid, UUID)  # otherwise you shouldn't use this class for the field
        return str(uuid)


class I18nFieldSerializerMixin:
    Meta: object

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        i18n_field = get_i18n_field(self.Meta.model)  # type: ignore[attr-defined]
        if i18n_field:
            for source_field in i18n_field.fields:
                if source_field not in self.Meta.fields:  # type: ignore[attr-defined]
                    continue
                # When reading, serialize the field using `<x>_i18n` to display the value in currently active language.
                current_language_field = build_localized_fieldname(source_field, 'i18n')
                self.fields[source_field] = serializers.CharField(  # type: ignore[attr-defined]
                    source=current_language_field,
                    read_only=True,
                )
                # Require language to be explicit when writing to a translatable field. That is, when writing, we expect
                # that `<x>_en` is present, for example; `<x>` should not work.
                for lang in get_available_languages():
                    translated_field = build_localized_fieldname(source_field, lang)
                    self.fields[translated_field] = serializers.CharField(  # type: ignore[attr-defined]
                        write_only=True,
                        required=False,
                    )


class DimensionCategorySerializer(I18nFieldSerializerMixin, serializers.ModelSerializer[DimensionCategory]):
    dimension = UuidSlugRelatedField(read_only=True)  # type: ignore[var-annotated]
    label = serializers.CharField(source='label_i18n')  # type: ignore[assignment]

    class Meta:
        model = DimensionCategory
        fields = ['uuid', 'label', 'dimension']


class DataPointBulkListSerializer(UuidBasedBulkListSerializer[DataPoint]):
    child: DataPointSerializer  # type: ignore[assignment]

    def validate(self, attrs: list[dict[str, typing.Any]]) -> list[dict[str, typing.Any]]:
        attrs = super().validate(attrs)
        dataset_uuid = self.context['view'].kwargs.get('dataset_uuid')
        if dataset_uuid is None:
            return attrs

        instances = [self.objs_by_id[obj_id] for obj_id in self.obj_ids] if self.instance is not None else [None] * len(attrs)
        concrete_instances = [instance for instance in instances if instance is not None]
        if concrete_instances:
            prefetch_related_objects(concrete_instances, 'dimension_categories')
        dataset = Dataset.objects.select_related('schema').get(uuid=dataset_uuid)
        schema = dataset.schema
        assert schema is not None
        seen: set[tuple[UUID, object, tuple[UUID, ...]]] = set()
        child = typing.cast('DataPointSerializer', self.child)
        for item, instance in zip(attrs, instances, strict=True):
            key = child.coordinate_key_for_validated_data(item, schema=schema, instance=instance)
            if key in seen:
                raise serializers.ValidationError(DataPointSerializer.duplicate_error_message)
            seen.add(key)
        return attrs


class DataPointSerializer(serializers.ModelSerializer[DataPoint]):
    duplicate_error_message = 'A data point with this date, dimension category, and metric combination already exists.'

    dataset = UuidSlugRelatedField[Dataset](read_only=True)
    dimension_categories = UuidSlugRelatedField[DimensionCategory](
        # FIXME: Restrict queryset to dimension categories available to the dataset
        many=True,
        queryset=DimensionCategory.objects.all(),
    )
    metric = UuidSlugRelatedField[DatasetMetric](many=False, queryset=DatasetMetric.objects.all())
    value = serializers.DecimalField(max_digits=32, decimal_places=16, coerce_to_string=False, allow_null=True)

    class Meta:
        model = DataPoint
        fields = ['uuid', 'dataset', 'dimension_categories', 'date', 'value', 'metric']
        list_serializer_class = DataPointBulkListSerializer

    def coordinate_key_for_validated_data(
        self,
        data: dict[str, typing.Any],
        *,
        schema: DatasetSchema,
        instance: DataPoint | None = None,
    ) -> tuple[UUID, object, tuple[UUID, ...]]:
        instance = instance or typing.cast('DataPoint | None', self.instance)
        date = data.get('date') if 'date' in data else (instance.date if instance is not None else None)
        metric = data.get('metric') if 'metric' in data else (instance.metric if instance is not None else None)
        dimension_categories = (
            data.get('dimension_categories')
            if 'dimension_categories' in data
            else list(instance.dimension_categories.all())
            if instance is not None
            else None
        )

        if date is None or metric is None or dimension_categories is None:
            raise serializers.ValidationError(self.duplicate_error_message)

        normalized_date: object = date.year
        if schema.time_resolution == schema.TimeResolution.MONTHLY:
            normalized_date = (date.year, date.month)
        category_uuids = tuple(sorted(dc.uuid for dc in dimension_categories))
        return metric.uuid, normalized_date, category_uuids

    def validate(self, data):
        """
        Validate that no duplicate data point exists.

        Conditions are: the same date, dimension category, and metric combination.
        """
        dataset = self.context['view'].kwargs.get('dataset_uuid')
        if dataset is None:
            return data

        instance = self.instance if isinstance(self.instance, DataPoint) else None
        date = data.get('date') if 'date' in data else (instance.date if instance is not None else None)
        dimension_categories = (
            data.get('dimension_categories')
            if 'dimension_categories' in data
            else list(instance.dimension_categories.all())
            if instance is not None
            else None
        )
        metric = data.get('metric') if 'metric' in data else (instance.metric if instance is not None else None)

        if date is None or dimension_categories is None or metric is None:
            return data

        # For each data point, find all points in the same dataset with the same date
        # based on the resolution
        dataset_object = Dataset.objects.get(uuid=dataset)
        schema = dataset_object.schema
        assert schema is not None
        filter_kwargs: dict[str, object] = {
            'dataset__uuid': dataset,
            'date__year': date.year,
            'metric': metric,
        }
        if schema.time_resolution == schema.TimeResolution.MONTHLY:
            filter_kwargs['date__month'] = date.month
        existing_points = DataPoint.objects.filter(**filter_kwargs).prefetch_related('dimension_categories')
        if instance is not None:
            existing_points = existing_points.exclude(pk=instance.pk)

        if not existing_points.exists():
            return data

        dimension_category_uuids = set(dc.uuid for dc in dimension_categories)

        for point in existing_points:
            point_categories = set(dc.uuid for dc in point.dimension_categories.all())
            if point_categories == dimension_category_uuids:
                raise serializers.ValidationError(self.duplicate_error_message)

        return data

    def create(self, validated_data):
        dimension_categories = validated_data.pop('dimension_categories')
        data_point = super().create(validated_data)
        dataset = data_point.dataset
        assert dataset == validated_data['dataset']

        schema = dataset.schema
        assert schema is not None
        schema_dimensions = list(schema.dimensions.all())
        categories_lists = [schema_dimension.dimension.categories.all() for schema_dimension in schema_dimensions]
        allowed_dimension_categories = [category for categories_list in categories_lists for category in categories_list]
        for dimension_category in dimension_categories:
            # TODO: Do proper validation instead
            assert dimension_category in allowed_dimension_categories
            data_point.dimension_categories.add(dimension_category)
        metric = validated_data.pop('metric')
        assert metric in schema.metrics.all()
        return data_point


class DataPointViewSet(BulkModelViewSet[DataPoint]):
    pagination_class = PageNumberPagination
    lookup_field = 'uuid'
    serializer_class = DataPointSerializer
    permission_classes = (permissions.DjangoModelPermissions,)

    def _lock_dataset_for_write(self) -> Dataset:
        locked_dataset = getattr(self, '_locked_dataset', None)
        if locked_dataset is not None:
            return typing.cast('Dataset', locked_dataset)
        dataset_uuid = self.kwargs['dataset_uuid']
        return Dataset.objects.select_for_update().get(uuid=dataset_uuid)

    def _with_locked_dataset(self, callback: typing.Callable[[], Response]) -> Response:
        if hasattr(self, '_locked_dataset'):
            return callback()
        with transaction.atomic():
            self._locked_dataset = self._lock_dataset_for_write()
            try:
                return callback()
            finally:
                del self._locked_dataset

    def create(self, request, *args, **kwargs):
        return self._with_locked_dataset(lambda: super(DataPointViewSet, self).create(request, *args, **kwargs))

    def update(self, request, *args, **kwargs):
        return self._with_locked_dataset(lambda: super(DataPointViewSet, self).update(request, *args, **kwargs))

    def partial_update(self, request, *args, **kwargs):
        return self._with_locked_dataset(lambda: super(DataPointViewSet, self).partial_update(request, *args, **kwargs))

    def patch(self, request, *args, **kwargs):
        return self.partial_bulk_update(request, *args, **kwargs)

    def put(self, request, *args, **kwargs):
        return self.bulk_update(request, *args, **kwargs)

    def bulk_update(self, request, *args, **kwargs):
        return self._with_locked_dataset(lambda: super(DataPointViewSet, self).bulk_update(request, *args, **kwargs))

    def partial_bulk_update(self, request, *args, **kwargs):
        return self._with_locked_dataset(lambda: super(DataPointViewSet, self).partial_bulk_update(request, *args, **kwargs))

    def destroy(self, request, *args, **kwargs):
        return self._with_locked_dataset(lambda: super(DataPointViewSet, self).destroy(request, *args, **kwargs))

    def get_queryset(self):
        # assert isinstance(self.request.user, User | AnonymousUser)  # to satisfy type checker
        # TODO: check that we don't allow editing instances for which we only have view permissions
        user = user_or_anon(self.request.user)
        qs = DataPoint.permission_policy().instances_user_has_permission_for(user, 'view')
        return qs.filter(dataset__uuid=self.kwargs['dataset_uuid'])

    def perform_create(self, serializer):
        dataset = self._lock_dataset_for_write()
        user = user_or_bust(self.request.user)
        serializer.save(dataset=dataset, last_modified_by=user)
        dataset.last_modified_by = user
        dataset.save()
        dataset.clear_scope_instance_cache()

    def perform_update(self, serializer):
        user = self.request.user
        instance = serializer.save(last_modified_by=user)
        if isinstance(instance, list):
            # Actually the datasets should be all the same as we're specifying a dataset in the URL. This fact is also
            # used by perform_create(), which gets the dataset not from the saved instances but from `self.kwargs`. But
            # who knows, maybe at some point we'll change this view set.
            datasets = {i.dataset for i in instance}
        else:
            datasets = {instance.dataset}
        for dataset in datasets:
            dataset.last_modified_by = self.request.user
            dataset.save()
            dataset.clear_scope_instance_cache()

    def perform_destroy(self, instance):
        dataset = instance.dataset
        dataset.last_modified_by = self.request.user
        dataset.save()
        dataset.clear_scope_instance_cache()

        instance.delete()


class DatasetMetricSerializer(I18nFieldSerializerMixin, serializers.ModelSerializer[DatasetMetric]):
    schema: UuidSlugRelatedField[DatasetSchema] = UuidSlugRelatedField(read_only=True)  # pyright: ignore
    label = serializers.CharField(source='label_i18n')  # type: ignore[assignment]
    unit = serializers.CharField(source='unit_i18n', required=False)
    is_computed = serializers.SerializerMethodField()
    is_virtual = serializers.SerializerMethodField()
    computed_by = serializers.SerializerMethodField()

    class Meta:
        model = DatasetMetric
        fields = ['uuid', 'schema', 'label', 'unit', 'order', 'is_computed', 'is_virtual', 'computed_by']

    def get_is_computed(self, obj: DatasetMetric) -> bool:
        return obj.is_computed

    def get_is_virtual(self, obj: DatasetMetric) -> bool:
        return False

    def get_computed_by(self, obj: DatasetMetric) -> dict[str, list[str | None] | str] | None:
        if not obj.is_computed:
            return None
        computation: DatasetMetricComputation = obj.computed_by  # type: ignore[attr-defined]
        operand_a_uuid = str(computation.operand_a.uuid) if computation.operand_a else None
        return {
            'operand_uuids': [operand_a_uuid, str(computation.operand_b.uuid)],
            'operation': computation.operation,
        }


class DatasetMetricViewSet(viewsets.ReadOnlyModelViewSet[DatasetMetric]):
    queryset = DatasetMetric.objects.all()
    lookup_field = 'uuid'
    serializer_class = DatasetMetricSerializer
    permission_classes = (permissions.DjangoModelPermissions,)


class DimensionSerializer(I18nFieldSerializerMixin, serializers.ModelSerializer[Dimension]):
    categories = DimensionCategorySerializer(many=True, required=False)
    name = serializers.CharField(source='name_i18n')

    class Meta:
        model = Dimension
        fields = ['uuid', 'name', 'categories']


class DatasetSchemaDimensionSerializer(serializers.ModelSerializer[DatasetSchemaDimension]):
    dimension = DimensionSerializer(many=False, required=False)

    class Meta:
        model = DatasetSchemaDimension
        fields = ['order', 'dimension']


class DatasetSchemaSerializer(I18nFieldSerializerMixin, serializers.ModelSerializer[DatasetSchema]):
    dimensions = DatasetSchemaDimensionSerializer(
        many=True,
        required=False,
    )
    metrics = DatasetMetricSerializer(many=True, required=False, read_only=True)
    category_domain = serializers.SerializerMethodField()

    class Meta:
        model = DatasetSchema
        fields = ['uuid', 'time_resolution', 'name', 'dimensions', 'metrics', 'start_date', 'category_domain']

    def get_category_domain(self, instance: DatasetSchema) -> dict:
        return instance.category_domain.model_dump(mode='json')

    def to_representation(self, instance: DatasetSchema) -> dict:
        data = super().to_representation(instance)
        dataset = self.context.get('dataset')
        if dataset is None:
            return data
        from .config import dataset_config

        get_virtual = getattr(dataset_config, 'get_virtual_metrics_for_schema', None)
        if get_virtual is None:
            return data
        virtual_metrics = get_virtual(dataset)
        if not virtual_metrics:
            return data
        # Build a map of null operand_a replacements (virtual metric UUID keyed by dataset)
        virtual_uuid_map: dict[str, str] = {}
        for vm in virtual_metrics:
            virtual_uuid_map[str(dataset.uuid)] = vm['uuid']
        # Prepend virtual metrics
        data['metrics'] = virtual_metrics + data['metrics']
        # Replace null operand_uuids with the virtual metric UUID
        virtual_uuid = virtual_uuid_map.get(str(dataset.uuid))
        if virtual_uuid:
            for metric_data in data['metrics']:
                computed_by = metric_data.get('computed_by')
                if computed_by and computed_by.get('operand_uuids'):
                    computed_by['operand_uuids'] = [virtual_uuid if op is None else op for op in computed_by['operand_uuids']]
        return data


class DatasetSchemaViewSet(viewsets.ModelViewSet[DatasetSchema]):
    lookup_field = 'uuid'
    serializer_class = DatasetSchemaSerializer
    permission_classes = (permissions.DjangoModelPermissions,)

    def get_queryset(self):
        # assert isinstance(self.request.user, User | AnonymousUser)  # to satisfy type checker
        # TODO: check that we don't allow editing instances for which we only have view permissions
        user = user_or_anon(self.request.user)
        return (
            DatasetSchema
            .permission_policy()
            .instances_user_has_permission_for(user, 'view')
            .prefetch_related(
                'metrics__computed_by__operand_a',
                'metrics__computed_by__operand_b',
            )
        )

    def get_serializer_context(self):
        import contextlib

        ctx = dict(super().get_serializer_context())
        dataset_uuid = self.request.query_params.get('dataset')
        if dataset_uuid:
            with contextlib.suppress(Dataset.DoesNotExist):
                ctx['dataset'] = Dataset.objects.get(uuid=dataset_uuid)
        elif (
            self.kwargs.get(self.lookup_field)
            and self.request.query_params.get('scope_content_type_id')
            and self.request.query_params.get('scope_id')
        ):
            # For new (unsaved) datasets, build a lightweight stand-in
            # so the serializer can resolve virtual metrics from scope params.
            from types import SimpleNamespace

            schema = self.get_object()
            ctx['dataset'] = SimpleNamespace(
                schema=schema,
                scope_content_type_id=int(self.request.query_params['scope_content_type_id']),
                scope_id=int(self.request.query_params['scope_id']),
                uuid=None,
            )
        return ctx

    @action(detail=True, methods=['get'], url_path='virtual_data')
    def virtual_data(self, request, uuid=None):
        """Return data points for virtual metrics, resolved via dataset_config."""
        from .config import dataset_config

        scope_ct_id = request.query_params.get('scope_content_type_id')
        scope_id = request.query_params.get('scope_id')
        if not scope_ct_id or not scope_id:
            return Response([])

        from types import SimpleNamespace

        schema = self.get_object()
        fake_dataset = SimpleNamespace(
            schema=schema,
            scope_content_type_id=int(scope_ct_id),
            scope_id=int(scope_id),
            uuid=None,
        )
        get_values = getattr(dataset_config, 'get_virtual_metric_data', None)
        if get_values is None:
            return Response([])
        data = get_values(fake_dataset)
        return Response(data)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.datasets.exists():
            raise serializers.ValidationError(
                'Other resources have references to this dataset schema. Please delete those other resources first.'
            )
        return super().destroy(request, *args, **kwargs)


class DatasetScopeContentTypeField(serializers.StringRelatedField):
    def to_internal_value(self, data):
        app_label, model = data
        content_type = ContentType.objects.get(app_label=app_label, model=model)
        return content_type.pk


class DatasetSerializer(I18nFieldSerializerMixin, serializers.ModelSerializer):
    data_points: Field = UuidSlugRelatedField(read_only=True, many=True)
    schema = UuidSlugRelatedField[DatasetSchema](queryset=DatasetSchema.objects.all())
    scope_content_type = DatasetScopeContentTypeField(read_only=True)

    scope_content_type_id = serializers.PrimaryKeyRelatedField(
        queryset=ContentType.objects.all(),
        source='scope_content_type',
        write_only=True,
        required=False,
    )

    scope_id = serializers.IntegerField(required=False, allow_null=True)

    class Meta:
        model = Dataset
        fields = [
            'uuid',
            'identifier',
            'schema',
            'data_points',
            'scope_id',
            'scope_content_type',
            'scope_content_type_id',
        ]
        read_only_fields = ['identifier']


class ComputedDataPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    value = serializers.FloatField(allow_null=True)
    metric = UuidSlugRelatedField[DatasetMetric](read_only=True)
    dimension_categories = UuidSlugRelatedField[DimensionCategory](read_only=True, many=True)


class DatasetViewSet(viewsets.ModelViewSet[Dataset]):
    lookup_field = 'uuid'
    serializer_class = DatasetSerializer
    permission_classes = (permissions.DjangoModelPermissions,)

    def get_queryset(self):
        # assert isinstance(self.request.user, User | AnonymousUser)  # to satisfy type checker
        # TODO: check that we don't allow editing instances for which we only have view permissions
        user = user_or_anon(self.request.user)
        qs = Dataset.permission_policy().instances_user_has_permission_for(user, 'view')
        identifier = self.request.query_params.get('identifier')
        if identifier:
            qs = qs.filter(identifier=identifier)
        return qs

    @action(detail=True, methods=['get'], url_path='computed_data_points')
    def computed_data_points(self, request, uuid=None):
        from .computation import compute_dataset_values

        dataset = self.get_object()
        computed = compute_dataset_values(dataset)
        data = ComputedDataPointSerializer(computed, many=True).data
        return Response(data)

    @action(detail=True, methods=['get'], url_path='virtual_data')
    def virtual_data(self, request, uuid=None):
        """Return data points for virtual metrics, resolved via dataset_config."""
        from .config import dataset_config

        dataset = self.get_object()
        get_values = getattr(dataset_config, 'get_virtual_metric_data', None)
        if get_values is None:
            return Response([])
        data = get_values(dataset)
        return Response(data)


class DimensionViewSet(viewsets.ModelViewSet):
    queryset = Dimension.objects.all()
    lookup_field = 'uuid'
    serializer_class = DimensionSerializer
    permission_classes = (permissions.DjangoModelPermissions,)


class DimensionCategoryViewSet(viewsets.ModelViewSet):
    lookup_field = 'uuid'
    serializer_class = DimensionCategorySerializer
    permission_classes = (permissions.DjangoModelPermissions,)

    def get_queryset(self):
        return DimensionCategory.objects.filter(dimension__uuid=self.kwargs['dimension_uuid'])

    def perform_create(self, serializer):
        dimension_uuid = self.kwargs['dimension_uuid']
        dimension = Dimension.objects.get(uuid=dimension_uuid)
        serializer.save(dimension=dimension)


class UserSerializer(serializers.Serializer):
    full_name = serializers.SerializerMethodField()

    def get_full_name(self, instance):
        return instance.get_full_name()


class DataPointCommentSerializer(serializers.ModelSerializer):
    data_point: UuidSlugRelatedField[DataPoint] = UuidSlugRelatedField(read_only=True)  # pyright: ignore
    created_by = UserSerializer(read_only=True)
    last_modified_by = UserSerializer(read_only=True)
    resolved_by = UserSerializer(read_only=True)

    class Meta:
        model = DataPointComment
        fields = [
            'uuid',
            'data_point',
            'text',
            'is_sticky',
            'is_review',
            'review_state',
            'resolved_at',
            'resolved_by',
            'created_at',
            'created_by',
            'last_modified_at',
            'last_modified_by',
        ]
        read_only_fields = [
            'uuid',
            'resolved_at',
            'resolved_by',
            'created_at',
            'created_by',
            'last_modified_at',
            'last_modified_by',
        ]


class DataPointCommentViewSet(viewsets.ModelViewSet):
    pagination_class = None
    lookup_field = 'uuid'
    serializer_class = DataPointCommentSerializer
    permission_classes = (permissions.DjangoModelPermissions,)

    def get_queryset(self):
        data_point_uuid = get_item_with_deprecated_fallback(self.kwargs, 'data_point_uuid', 'datapoint_uuid')
        return DataPointComment.objects.filter(data_point__uuid=data_point_uuid)

    def perform_create(self, serializer):
        data_point_uuid = get_item_with_deprecated_fallback(self.kwargs, 'data_point_uuid', 'datapoint_uuid')
        data_point = DataPoint.objects.get(uuid=data_point_uuid)
        serializer.save(data_point=data_point, created_by=self.request.user, last_modified_by=self.request.user)

    def perform_update(self, serializer):
        serializer.save(last_modified_by=self.request.user)

    def perform_destroy(self, instance: DataPointComment):
        user = user_or_bust(self.request.user)
        instance.soft_delete(user)


class DatasetCommentsViewSet(viewsets.ReadOnlyModelViewSet):
    pagination_class = None
    serializer_class = DataPointCommentSerializer
    permission_classes = (permissions.DjangoModelPermissions,)

    def get_queryset(self):
        return DataPointComment.objects.filter(data_point__dataset__uuid=self.kwargs['dataset_uuid']).select_related(
            'data_point', 'created_by', 'last_modified_by', 'resolved_by'
        )


class BaseSourceReferenceSerializer(serializers.ModelSerializer[DatasetSourceReference]):
    data_point = UuidSlugRelatedField[DataPoint](queryset=DataPoint.objects.all(), required=False)
    dataset = UuidSlugRelatedField[Dataset](queryset=Dataset.objects.all(), required=False)
    data_source = UuidSlugRelatedField[DataSource](queryset=DataSource.objects.all())

    def to_internal_value(self, data: dict[str, typing.Any]) -> dict[str, Any]:
        data = dict(data)
        # The parameters in the context come from the API endpoint URL
        dataset_uuid = self.context.get('dataset_uuid')
        data_point_uuid = get_item_with_deprecated_fallback(
            self.context, 'data_point_uuid', 'datapoint_uuid', fail_if_not_exists=False
        )

        if dataset_uuid != data.get('dataset', dataset_uuid):
            raise serializers.ValidationError('Dataset UUID in payload different from that in the URL path')
        if data_point_uuid != get_item_with_deprecated_fallback(
            data, 'data_point', 'datapoint', fail_if_not_exists=False, default=data_point_uuid
        ):
            raise serializers.ValidationError('DataPoint UUID in payload different from that in the URL path')

        # Exactly one of the two, which is what `validate` below has always said and what
        # `DatasetSourceReference` now enforces. The data-point endpoint is nested under a
        # dataset, so `dataset_uuid` is always in context there -- setting it as well would
        # write the URL's shape into the row, and the reference would then also read as a
        # dataset-level one, claiming the whole dataset came from that source.
        if data_point_uuid:
            data['data_point'] = data_point_uuid
            data.pop('dataset', None)
        elif dataset_uuid:
            data['dataset'] = dataset_uuid
        return super().to_internal_value(data)

    def validate(self, data):
        if 'data_point' not in data and 'dataset' not in data:
            raise serializers.ValidationError('Please supply either data_point or dataset as reference target')
        return data

    class Meta:
        model = DatasetSourceReference
        fields = ['uuid', 'data_point', 'dataset', 'data_source']


class DataPointSourceReferenceViewSet(viewsets.ModelViewSet):
    pagination_class = None
    lookup_field = 'uuid'
    serializer_class = BaseSourceReferenceSerializer
    permission_classes = (permissions.DjangoModelPermissions,)

    def get_queryset(self):
        data_point_uuid = get_item_with_deprecated_fallback(self.kwargs, 'data_point_uuid', 'datapoint_uuid')
        return DatasetSourceReference.objects.filter(data_point__uuid=data_point_uuid).select_related('data_source')

    def get_serializer_context(self) -> dict[str, str]:
        context = dict(super().get_serializer_context())
        context['dataset_uuid'] = self.kwargs['dataset_uuid']
        data_point_uuid = get_item_with_deprecated_fallback(self.kwargs, 'data_point_uuid', 'datapoint_uuid')
        context['data_point_uuid'] = data_point_uuid
        return context


class DatasetSourceReferenceViewSet(viewsets.ModelViewSet[DatasetSourceReference]):
    pagination_class = None
    lookup_field = 'uuid'
    serializer_class = BaseSourceReferenceSerializer
    permission_classes = (permissions.DjangoModelPermissions,)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name='reference_target',
                description=(
                    "Type of entity the sources are linked to ('dataset', 'data_point', or 'all'). Defaults to 'dataset'."
                ),
                type=OpenApiTypes.STR,
                enum=['dataset', 'data_point', 'all'],
                default='dataset',
                required=False,
            )
        ],
        description='List all sources for a dataset with optional filtering by reference target.',
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        dataset_uuid = self.kwargs['dataset_uuid']
        reference_target = self.request.query_params.get('reference_target', 'dataset')

        if reference_target == 'data_point':
            return DatasetSourceReference.objects.filter(data_point__dataset__uuid=dataset_uuid).select_related(
                'data_point', 'data_source'
            )
        if reference_target == 'all':
            return DatasetSourceReference.objects.filter(
                Q(dataset__uuid=dataset_uuid) | Q(data_point__dataset__uuid=dataset_uuid)
            ).select_related('data_point', 'data_source')
        return DatasetSourceReference.objects.filter(dataset__uuid=dataset_uuid)

    def get_serializer_context(self) -> dict[str, str]:
        context = dict(super().get_serializer_context())
        context['dataset_uuid'] = self.kwargs.get('dataset_uuid')
        data_point_uuid = get_item_with_deprecated_fallback(
            self.kwargs,
            'data_point_uuid',
            'datapoint_uuid',
            fail_if_not_exists=False,
        )
        context['data_point_uuid'] = data_point_uuid
        return context


class DataSourceSerializer(serializers.ModelSerializer):
    label = serializers.SerializerMethodField()  # type: ignore[assignment]

    content_type_app = serializers.CharField(write_only=True, required=True)
    content_type_model = serializers.CharField(write_only=True, required=True)
    object_id = serializers.IntegerField(write_only=True, required=True)

    def get_label(self, instance):
        return instance.get_label()

    def create(self, validated_data):
        content_type_app = validated_data.pop('content_type_app', None)
        content_type_model = validated_data.pop('content_type_model', None)
        object_id = validated_data.pop('object_id', None)

        try:
            content_type = ContentType.objects.get(app_label=content_type_app, model=content_type_model)
        except ContentType.DoesNotExist:
            raise serializers.ValidationError(
                f'ContentType with app_label={content_type_app} and model={content_type_model} does not exist'
            ) from None

        data_source = DataSource.objects.create(**validated_data, scope_content_type=content_type, scope_id=object_id)

        return data_source

    class Meta:
        model = DataSource
        fields = [
            'uuid',
            'name',
            'edition',
            'authority',
            'description',
            'url',
            'label',
            'content_type_app',
            'content_type_model',
            'object_id',
        ]
        read_only_fields = ['uuid']


class DataSourceViewSet(viewsets.ModelViewSet):
    lookup_field = 'uuid'
    serializer_class = DataSourceSerializer
    permission_classes = (permissions.DjangoModelPermissions,)

    def get_queryset(self):
        content_type_app = self.request.query_params.get('content_type_app')
        content_type_model = self.request.query_params.get('content_type_model')
        object_id = self.request.query_params.get('object_id')
        has_any_scope_param = any([content_type_app, content_type_model, object_id])
        has_all_scope_params = all([content_type_app, content_type_model, object_id])
        if has_any_scope_param and not has_all_scope_params:
            raise Exception('Must specify either all or none of content_type_app, content_type_model and object_id')

        object_id = typing.cast('str', object_id)
        user = user_or_anon(self.request.user)
        qs = DataSource.permission_policy().instances_user_has_permission_for(user, 'view')

        if has_any_scope_param:
            # Deliberately not catching ContentType.DoesNotExist because this should cause an HTTP error code IMO
            content_type = ContentType.objects.get(app_label=content_type_app, model=content_type_model)
            qs = qs.filter(
                scope_content_type=content_type,
                scope_id=object_id,
            )

        if 'uuid' in self.kwargs:
            qs = qs.filter(uuid=self.kwargs['uuid'])
        return qs


router.register(r'dataset_schemas', DatasetSchemaViewSet, basename='datasetschema')
router.register(r'datasets', DatasetViewSet, basename='dataset')
router.register(r'dimensions', DimensionViewSet, basename='dimension')

dataset_router = NestedSimpleRouter(router, r'datasets', lookup='dataset')
dimension_router = NestedSimpleRouter(router, parent_prefix=r'dimensions', lookup='dimension')

dataset_router.register(r'data_points', DataPointViewSet, basename='datapoint')
dimension_router.register(r'categories', DimensionCategoryViewSet, basename='category')

datasetschema_router = NestedSimpleRouter(router, r'dataset_schemas', lookup='datasetschema')
datasetschema_router.register(r'metrics', DatasetMetricViewSet, basename='datasetmetric')

datapoint_router = NestedSimpleRouter(dataset_router, r'data_points', lookup='datapoint')
datapoint_router.register(r'comments', DataPointCommentViewSet, basename='datapointcomment')
dataset_router.register(r'comments', DatasetCommentsViewSet, basename='datasetcomment')

datapoint_router.register(r'sources', DataPointSourceReferenceViewSet, basename='datapointsource')
dataset_router.register(r'sources', DatasetSourceReferenceViewSet, basename='datasetsource')

router.register(r'data_sources', DataSourceViewSet, basename='datasource')

all_routers.append(dataset_router)
all_routers.append(dimension_router)
all_routers.append(datasetschema_router)
all_routers.append(datapoint_router)
