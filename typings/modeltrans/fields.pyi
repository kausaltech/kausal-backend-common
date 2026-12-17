from collections.abc import Generator, Sequence
from typing import Literal

from django.db.models import Field, JSONField
from django_stubs_ext import StrPromise

class TranslatedVirtualField(Field):
    original_field: Field
    language: str | None
    default_language_field: str | None
    blank: bool
    null: bool
    serialize: bool
    concrete: Literal[False]  # ty: ignore[incompatible-mutable-override]

    @property
    def original_name(self) -> str: ...

class TranslationField(JSONField):
    description: str | StrPromise
    fields: Sequence[str]
    default_language_field: str | None

    def __init__(
        self,
        fields: Sequence[str] | None = ...,
        default_language_field: str | None = ...,
        required_languages: list[str] | dict | None = ...,
        virtual_fields: bool = ...,
        fallback_language_field: str | None = ...,
        *args,
        **kwargs,
    ) -> None: ...
    def get_translated_fields(self) -> Generator[TranslatedVirtualField]: ...
