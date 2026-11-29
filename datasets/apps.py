from __future__ import annotations

from django.apps import AppConfig


class DatasetsConfig(AppConfig):
    """Datasets, schemas, metrics, dimensions, data points, and source references."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'kausal_common.datasets'
    label = 'datasets'
