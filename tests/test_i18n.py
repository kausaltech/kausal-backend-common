from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils import translation
from pydantic import ConfigDict, PrivateAttr

import pytest

from kausal_common.i18n import helpers, pydantic
from kausal_common.i18n.pydantic import I18nBaseModel, TranslatedString, set_i18n_context

if TYPE_CHECKING:
    from modeltrans.fields import TranslationField

# FIXME: This is useless for these tests, but is needed for the moment so that these tests can be run in Paths environment
pytestmark = pytest.mark.django_db


class CopyModel(I18nBaseModel):
    label: TranslatedString
    description: TranslatedString
    count: int
    _state: list[str] = PrivateAttr(default_factory=list)


class FrozenCopyModel(CopyModel):
    model_config = ConfigDict(frozen=True)


@pytest.mark.parametrize('model_class', [CopyModel, FrozenCopyModel])
def test_model_copy_normalizes_only_updated_i18n_fields(model_class):
    with set_i18n_context('en', ['de']):
        original = model_class(label='Original', description='Untouched', count=1)
        copied = original.model_copy(update={'label': {'en': 'Updated', 'de': 'Aktualisiert'}, 'count': 'trusted'})

    assert copied.label.i18n == {'en': 'Updated', 'de': 'Aktualisiert'}
    assert copied.description is original.description
    assert copied.count == 'trusted'
    assert original.label.i18n == {'en': 'Original'}
    assert original.count == 1


def test_model_copy_preserves_deep_copy_and_private_attribute_semantics():
    with set_i18n_context('en', []):
        original = FrozenCopyModel(
            label=TranslatedString('Original'),
            description=TranslatedString('Untouched'),
            count=1,
        )
    original._state.append('private')

    copied = original.model_copy(update={'label': 'Updated'}, deep=True)

    assert copied.label.i18n == {'en': 'Updated'}
    assert copied._state == ['private']
    assert copied._state is not original._state


def test_model_copy_accepts_language_suffixed_i18n_updates():
    with set_i18n_context('en', ['de']):
        original = FrozenCopyModel(
            label=TranslatedString('Original'),
            description=TranslatedString('Untouched'),
            count=1,
        )
        copied = original.model_copy(update={'label_en': 'Updated', 'label_de': 'Aktualisiert'})

    assert copied.label.i18n == {'en': 'Updated', 'de': 'Aktualisiert'}
    assert not hasattr(copied, 'label_en')


@pytest.mark.parametrize(
    ('language_code', 'is_valid'),
    [
        ('', False),
        ('fin', False),
        ('eng-us', False),
        ('en-usa', False),
        ('en--us', False),
        ('en-_us', False),
        ('en-u', False),
        ('enus', False),
        ('en', True),
        ('EN', True),
        ('en-us', True),
        ('en-US', True),
        ('en_us', True),
        ('en_US', True),
        ('EN-us', True),
        ('EN-US', True),
        ('EN_us', True),
        ('EN_US', True),
        ('mww', True),
        ('MWW', True),
    ],
)
def test_convert_language_code_input_validation(language_code, is_valid):
    """Test that trying to convert invalid language code raises an error."""
    if is_valid:
        # Valid codes simply pass
        helpers.convert_language_code(language_code, 'kausal')
    else:
        # Invalid codes raise an error
        with pytest.raises(ValueError, match=f"'{language_code}' is not a valid language code."):
            helpers.convert_language_code(language_code, 'kausal')


@pytest.mark.parametrize(
    ('output_format', 'is_valid'),
    [
        ('', False),
        ('invalid', False),
        ('kausal', True),
        ('django', True),
        ('modeltrans', True),
        ('next.js', True),
        ('wagtail', True),
        ('weblate', True),
    ],
)
def test_convert_language_code_format_validation(output_format, is_valid):
    """Test that trying to convert a language code to an invalid language code format raises an error."""
    if is_valid:
        # Valid formats simply pass
        helpers.convert_language_code('en', output_format)
    else:
        # Invalid formats raise an error
        with pytest.raises(ValueError, match=f"'{output_format}' is not a valid language code format. Valid formats are"):
            helpers.convert_language_code('en', output_format)


@pytest.mark.parametrize(
    ('language_code', 'output_format', 'wanted_result'),
    [
        ('EN', 'kausal', 'en'),
        ('EN_us', 'kausal', 'en-US'),
        ('FI', 'django', 'fi'),
        ('FI_SV', 'django', 'fi-sv'),
        ('FI', 'modeltrans', 'fi'),
        ('FI-SV', 'modeltrans', 'fi_sv'),
        ('EN', 'next.js', 'en'),
        ('EN_us', 'next.js', 'en-US'),
        ('EN', 'wagtail', 'en'),
        ('EN_us', 'wagtail', 'en-US'),
        ('mww', 'kausal', 'mww'),
        ('MWW', 'django', 'mww'),
        ('MWW', 'modeltrans', 'mww'),
        # Weblate spells a locale the way a POSIX locale directory does, which is what its
        # `language_code_style = 'linux'` expects of a filename.
        ('en', 'weblate', 'en'),
        ('EN', 'weblate', 'en'),
        ('es-us', 'weblate', 'es_US'),
        ('es_US', 'weblate', 'es_US'),
        ('sv-fi', 'weblate', 'sv_FI'),
        ('de-CH', 'weblate', 'de_CH'),
        ('MWW', 'weblate', 'mww'),
    ],
)
def test_convert_language_code(language_code, output_format, wanted_result):
    """Test converting language code to wanted format."""
    result = helpers.convert_language_code(language_code, output_format)
    assert result == wanted_result


class ModeltransRow:
    """
    Duck-types the two attributes the modeltrans readers take off a model row.

    A real `TranslationField` model would drag a product's app registry into a
    shared test, and the readers only ever touch the plain field and `i18n`.
    """

    i18n: dict[str, str] | TranslationField

    def __init__(self, i18n: dict[str, str], **fields: str) -> None:
        self.i18n = i18n
        for name, value in fields.items():
            setattr(self, name, value)


@pytest.mark.parametrize(
    ('language', 'modeltrans_suffix'),
    [
        ('fi', 'fi'),
        # A locale with a region subtag spells its modeltrans key with two underscores, so a
        # reader that splits on the last one mistakes the region for the whole language.
        ('es-US', 'es_us'),
        ('sv-FI', 'sv_fi'),
    ],
)
def test_translated_string_from_modeltrans_reads_every_stored_language(language, modeltrans_suffix):
    row = ModeltransRow(
        name='Avoided emissions',
        i18n={f'name_{modeltrans_suffix}': 'Emisiones evitadas'},
    )

    ts = pydantic.get_translated_string_from_modeltrans(row, 'name', 'en')

    assert ts.i18n == {'en': 'Avoided emissions', language: 'Emisiones evitadas'}


@pytest.mark.parametrize('language', ['fi', 'es-US'])
def test_modeltrans_attrs_and_translated_string_round_trip(language):
    """The writer's key spelling is the only thing the reader is allowed to expect."""
    with set_i18n_context('en', [language]):
        original = TranslatedString(**{'en': 'Avoided emissions', language: 'Emisiones evitadas'})

    field_val, i18n = pydantic.get_modeltrans_attrs_from_str(original, 'name', 'en')
    row = ModeltransRow(name=field_val, i18n=i18n)

    assert pydantic.get_translated_string_from_modeltrans(row, 'name', 'en').i18n == original.i18n


def test_translated_string_from_modeltrans_ignores_another_fields_keys():
    """`name` and `short_name` share a suffix, so neither may pick up the other's translations."""
    row = ModeltransRow(
        name='Avoided emissions',
        short_name='Avoided',
        i18n={'name_es_us': 'Emisiones evitadas', 'short_name_es_us': 'Evitadas'},
    )

    assert pydantic.get_translated_string_from_modeltrans(row, 'name', 'en').i18n == {
        'en': 'Avoided emissions',
        'es-US': 'Emisiones evitadas',
    }
    assert pydantic.get_translated_string_from_modeltrans(row, 'short_name', 'en').i18n == {
        'en': 'Avoided',
        'es-US': 'Evitadas',
    }


def test_translated_string_from_modeltrans_leaves_out_an_empty_primary_language():
    """A text written only in another language's tab must not read back as None in the primary one."""
    row = ModeltransRow(description='', i18n={'description_fi': 'Kuvaus'})

    ts = pydantic.get_translated_string_from_modeltrans(row, 'description', 'en')

    assert ts.i18n == {'fi': 'Kuvaus'}
    with translation.override('en'):
        assert str(ts) == 'Kuvaus'
    with translation.override('fi'):
        assert str(ts) == 'Kuvaus'


def test_str_skips_a_none_value_stored_for_the_active_language():
    """Snapshots stored before the reader fix still hold None for the primary language."""
    ts = TranslatedString(default_language='en', en=None, fi='Kuvaus')  # type: ignore[call-overload]

    with translation.override('en'):
        assert str(ts) == 'Kuvaus'


def test_str_of_a_string_with_no_text_is_empty():
    ts = TranslatedString(default_language='en', en=None)  # type: ignore[call-overload]

    with translation.override('en'):
        assert str(ts) == ''


def test_modeltrans_attrs_without_primary_text_keep_the_translation():
    """The non-strict writer leaves the column empty, keeps the translation and does not modify its input."""
    with set_i18n_context('en', ['fi']):
        ts = TranslatedString(default_language='en', fi='Kuvaus')

    field_val, i18n = pydantic.get_modeltrans_attrs_from_str(ts, 'description', 'en', strict=False)

    assert field_val == ''
    assert i18n == {'description_fi': 'Kuvaus'}
    assert ts.i18n == {'fi': 'Kuvaus'}
    row = ModeltransRow(description=field_val, i18n=i18n)
    assert pydantic.get_translated_string_from_modeltrans(row, 'description', 'en').i18n == {'fi': 'Kuvaus'}


def test_with_translation_preserves_other_languages():
    with set_i18n_context('en', ['de']):
        original = TranslatedString('Energy', de='Energie')

    updated = original.with_translation('de', 'Strom')

    assert updated.i18n == {'en': 'Energy', 'de': 'Strom'}
    assert updated.default_language == 'en'
    # The original is untouched.
    assert original.i18n == {'en': 'Energy', 'de': 'Energie'}


def test_with_translation_normalizes_language_code():
    with set_i18n_context('en', []):
        original = TranslatedString('Energy')

    updated = original.with_translation('de-ch', 'Strom')

    assert updated.i18n == {'en': 'Energy', 'de-CH': 'Strom'}


def test_with_translation_without_default_language_adopts_the_language():
    original = TranslatedString(de='Energie')
    assert original.default_language == 'de'

    updated = original.with_translation('en', 'Energy')

    assert updated.i18n == {'de': 'Energie', 'en': 'Energy'}
    assert updated.default_language == 'de'


class JsonModeModel(I18nBaseModel):
    name: TranslatedString | str
    label: TranslatedString | None = None


@pytest.mark.parametrize('payload', ['{"name": {"fi": "Nimi"}, "label": {"fi": "Otsikko"}}', '{"name": "plain"}'])
def test_i18n_model_validates_from_json_text(payload):
    """
    ``model_validate_json`` must accept what ``model_validate`` accepts.

    ``I18nBaseModel.convert_i18n_fields`` builds ``TranslatedString`` instances
    before field validation, and in JSON mode Pydantic kept using the JSON
    branch of the old ``json_or_python_schema``, which had no instance check.
    """
    import json

    with set_i18n_context('fi', []):
        from_json = JsonModeModel.model_validate_json(payload)
        from_dict = JsonModeModel.model_validate(json.loads(payload))

    assert from_json.model_dump(mode='json') == from_dict.model_dump(mode='json')
    assert isinstance(from_json.name, TranslatedString)
