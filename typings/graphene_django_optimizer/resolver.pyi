from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from django.db.models import Prefetch

class noop: ...  # noqa: N801 type stubs

F = TypeVar('F', bound=Callable)  # noqa: PYI001 type stubs

type SelectRelatedVal = str
type SelectRelated = SelectRelatedVal | Callable[[Any], str]
type PrefetchRelatedVal = str | Prefetch
# A callable is given the field's `info` and arguments, and may return one value or several. In a
# sequence, only plain values are allowed: the optimizer does not call callables inside it.
type PrefetchRelated = PrefetchRelatedVal | Callable[[Any], PrefetchRelatedVal | Sequence[PrefetchRelatedVal]]

def resolver_hints(
    model_field: str | Sequence[str] | None = None,
    select_related: SelectRelated | Sequence[SelectRelated] | type[noop] = ...,
    prefetch_related: PrefetchRelated | Sequence[PrefetchRelatedVal] | type[noop] = ...,
    only: Sequence[str] | type[noop] = ...,
) -> Callable[[F], F]: ...
