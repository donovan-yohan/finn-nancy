"""Synthetic request bodies at the purchase-label API boundary."""
import pytest
from pydantic import ValidationError

from app.api.enrichment import MetadataCommand


BASE = dict(operation_key='generated:label-1', expected_revision='a' * 64, split_id=1)
RECEIPT = dict(kind='receipt', reference='r:1.0_a-b', reason='The receipt names this shop.')
RULE = dict(kind='rule', reference='rule:2', reason='The household rule covers this item.')
ANNOTATION = dict(action='annotate', merchant='Generated Café', provenance={'merchant': RECEIPT})


@pytest.mark.parametrize('fields', [
    dict(action='set', merchant='Generated Café'),
    dict(action='set', category_id=2),
    dict(action='set', merchant='Generated Café', category_id=2),
    dict(action='undo'),
    ANNOTATION,
    dict(action='annotate', category_id=2, provenance={'category_id': RULE}),
    dict(action='annotate', merchant='É' * 160, category_id=2, provenance={
        'merchant': dict(kind='order', reference='x' * 120, reason='é' * 320), 'category_id': RULE,
    }),
])
def test_record_receives_only_supplied_fields_as_plain_values(fields):
    payload = {**BASE, **fields}
    body = MetadataCommand.model_validate(payload)
    assert body.model_dump(exclude_unset=True) == payload


@pytest.mark.parametrize('fields', [
    dict(action='set'),
    dict(action='set', merchant=None, category_id=2),
    dict(action='set', merchant='Shop', provenance=None),
    dict(action='set', merchant='Shop', provenance={'merchant': RECEIPT}),
    dict(action='undo', merchant='Shop'),
    dict(action='undo', category_id=None),
    dict(action='undo', provenance=None),
    dict(action='undo', provenance={'merchant': RECEIPT}),
    dict(action='annotate', provenance={}),
    dict(action='annotate', merchant='Shop'),
    dict(ANNOTATION, provenance=None),
    dict(ANNOTATION, provenance=[]),
    dict(ANNOTATION, provenance={}),
    dict(ANNOTATION, provenance={'category_id': RULE}),
    dict(ANNOTATION, provenance={'merchant': RECEIPT, 'category_id': RULE}),
    dict(ANNOTATION, provenance={'merchant': RECEIPT, 'amount': RULE}),
    dict(ANNOTATION, category_id=2),
    dict(ANNOTATION, category_id=None, provenance={'merchant': RECEIPT, 'category_id': RULE}),
    dict(ANNOTATION, merchant='x' * 161),
    dict(ANNOTATION, actor='client'),
    dict(ANNOTATION, amount=100),
    dict(ANNOTATION, split_id=True),
    dict(ANNOTATION, operation_key='bad/key'),
    dict(ANNOTATION, expected_revision='a' * 63),
])
def test_actions_reject_unexpected_fields_or_missing_support(fields):
    with pytest.raises(ValidationError):
        MetadataCommand.model_validate({**BASE, **fields})


@pytest.mark.parametrize('category', [None, True, '2', 2.0, 0, -1, 2**63])
def test_annotated_category_requires_a_positive_sqlite_id(category):
    with pytest.raises(ValidationError):
        MetadataCommand.model_validate(dict(BASE, action='annotate', category_id=category,
                                            provenance={'category_id': RULE}))


@pytest.mark.parametrize('proof', [
    None, 'receipt', [], {},
    dict(reference='r', reason='Seller'),
    dict(kind='order', reason='Seller'),
    dict(kind='receipt', reference='r'),
    dict(RECEIPT, actor='client'),
    dict(RECEIPT, kind='claim'),
    dict(RECEIPT, kind=True),
    dict(RECEIPT, reference=1),
    dict(RECEIPT, reference=''),
    dict(RECEIPT, reference=':receipt'),
    dict(RECEIPT, reference='file/path'),
    dict(RECEIPT, reference='x\n'),
    dict(RECEIPT, reference='x' * 121),
    dict(RECEIPT, reason='x' * 321),
])
def test_provenance_requires_a_strict_complete_object(proof):
    with pytest.raises(ValidationError):
        MetadataCommand.model_validate({**BASE, **ANNOTATION, 'provenance': {'merchant': proof}})


@pytest.mark.parametrize('field', ['merchant', 'reason'])
@pytest.mark.parametrize('text', [None, 1, '', ' ', ' start', 'end ', 'a\nb', 'a\x00b', 'a\u200bb'])
def test_annotation_text_must_be_nonblank_printable_and_already_trimmed(field, text):
    if field == 'merchant':
        fields = dict(ANNOTATION, merchant=text)
    else:
        fields = dict(ANNOTATION, provenance={'merchant': dict(RECEIPT, reason=text)})
    with pytest.raises(ValidationError):
        MetadataCommand.model_validate({**BASE, **fields})
