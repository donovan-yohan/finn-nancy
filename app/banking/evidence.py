"""Disclosure-safe categories and private optional evidence for Plaid observations."""
from __future__ import annotations

import json
import re
import unicodedata

# Category identifiers only, from Plaid's documented v1 and v2 taxonomy.
# https://plaid.com/documents/pfc-taxonomy-all.csv
_DETAILS = {
    'INCOME': (
        'CHILD_SUPPORT CONTRACTOR DIVIDENDS GIG_ECONOMY INTEREST_EARNED LONG_TERM_DISABILITY MILITARY '
        'OTHER OTHER_INCOME RENTAL RETIREMENT_PENSION SALARY TAX_REFUND UNEMPLOYMENT WAGES '
    ),
    'LOAN_DISBURSEMENTS': (
        'AUTO CASH_ADVANCES EWA MORTGAGE OTHER_DISBURSEMENT PERSONAL STUDENT '
    ),
    'TRANSFER_IN': (
        'ACCOUNT_TRANSFER CASH_ADVANCES_AND_LOANS DEPOSIT INVESTMENT_AND_RETIREMENT_FUNDS '
        'OTHER_TRANSFER_IN SAVINGS TRANSFER_IN_FROM_APPS WIRE '
    ),
    'LOAN_PAYMENTS': (
        'BNPL CAR_PAYMENT CASH_ADVANCES CREDIT_CARD_PAYMENT EWA MORTGAGE_PAYMENT OTHER_PAYMENT '
        'PERSONAL_LOAN_PAYMENT STUDENT_LOAN_PAYMENT '
    ),
    'TRANSFER_OUT': (
        'ACCOUNT_TRANSFER CRYPTO INVESTMENT_AND_RETIREMENT_FUNDS OTHER_TRANSFER_OUT SAVINGS '
        'TRANSFER_OUT_FROM_APPS WIRE WITHDRAWAL '
    ),
    'BANK_FEES': (
        'ATM_FEES CASH_ADVANCE FOREIGN_TRANSACTION_FEES INSUFFICIENT_FUNDS INTEREST_CHARGE LATE_FEES '
        'OTHER_BANK_FEES OVERDRAFT_FEES '
    ),
    'ENTERTAINMENT': (
        'CASINOS_AND_GAMBLING MUSIC_AND_AUDIO OTHER_ENTERTAINMENT '
        'SPORTING_EVENTS_AMUSEMENT_PARKS_AND_MUSEUMS TV_AND_MOVIES VIDEO_GAMES '
    ),
    'FOOD_AND_DRINK': (
        'BEER_WINE_AND_LIQUOR COFFEE FAST_FOOD GROCERIES OTHER_FOOD_AND_DRINK RESTAURANT '
        'VENDING_MACHINES '
    ),
    'GENERAL_MERCHANDISE': (
        'BOOKSTORES_AND_NEWSSTANDS CLOTHING_AND_ACCESSORIES CONVENIENCE_STORES DEPARTMENT_STORES '
        'DISCOUNT_STORES ELECTRONICS GIFTS_AND_NOVELTIES OFFICE_SUPPLIES ONLINE_MARKETPLACES '
        'OTHER_GENERAL_MERCHANDISE PET_SUPPLIES SPORTING_GOODS SUPERSTORES TOBACCO_AND_VAPE '
    ),
    'HOME_IMPROVEMENT': (
        'FURNITURE HARDWARE OTHER_HOME_IMPROVEMENT REPAIR_AND_MAINTENANCE SECURITY '
    ),
    'MEDICAL': (
        'DENTAL_CARE EYE_CARE NURSING_CARE OTHER_MEDICAL PHARMACIES_AND_SUPPLEMENTS PRIMARY_CARE '
        'VETERINARY_SERVICES '
    ),
    'PERSONAL_CARE': (
        'GYMS_AND_FITNESS_CENTERS HAIR_AND_BEAUTY LAUNDRY_AND_DRY_CLEANING OTHER_PERSONAL_CARE '
    ),
    'GENERAL_SERVICES': (
        'ACCOUNTING_AND_FINANCIAL_PLANNING AUTOMOTIVE CHILDCARE CONSULTING_AND_LEGAL EDUCATION INSURANCE '
        'OTHER_GENERAL_SERVICES POSTAGE_AND_SHIPPING STORAGE '
    ),
    'GOVERNMENT_AND_NON_PROFIT': (
        'DONATIONS GOVERNMENT_DEPARTMENTS_AND_AGENCIES OTHER_GOVERNMENT_AND_NON_PROFIT TAX_PAYMENT '
    ),
    'TRANSPORTATION': (
        'BIKES_AND_SCOOTERS GAS OTHER_TRANSPORTATION PARKING PUBLIC_TRANSIT TAXIS_AND_RIDE_SHARES TOLLS '
    ),
    'TRAVEL': (
        'FLIGHTS LODGING OTHER_TRAVEL RENTAL_CARS '
    ),
    'RENT_AND_UTILITIES': (
        'GAS_AND_ELECTRICITY INTERNET_AND_CABLE OTHER_UTILITIES RENT SEWAGE_AND_WASTE_MANAGEMENT '
        'TELEPHONE WATER '
    ),
    'OTHER': (
        'OTHER '
    ),
}
_DETAIL_PARENTS = {f'{primary}_{detail}': primary for primary, details in _DETAILS.items() for detail in details.split()}
_CONFIDENCES = frozenset({'VERY_HIGH', 'HIGH', 'MEDIUM', 'LOW', 'UNKNOWN'})
_COUNTERPARTY_TYPES = frozenset({'merchant', 'financial_institution', 'payment_app',
                                 'marketplace', 'payment_terminal', 'income_source'})


def _enum(value, choices):
    if value is None:
        return None
    return value if isinstance(value, str) and value in choices else 'UNKNOWN'


def category(value):
    value = value if isinstance(value, dict) else {}
    primary = _enum(value.get('primary'), _DETAILS)
    detailed = _enum(value.get('detailed'), _DETAIL_PARENTS)
    if detailed and detailed != 'UNKNOWN' and primary not in (None, _DETAIL_PARENTS[detailed]):
        detailed = 'UNKNOWN'
    return {'primary': primary, 'detailed': detailed,
            'confidence_level': _enum(value.get('confidence_level'), _CONFIDENCES)}


def project_category(row, *, key='suggestion_json'):
    """Replace the internal JSON at the disclosure boundary, including legacy rows."""
    raw = row.pop(key)
    try:
        projected = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        projected = None
    row['provider_category'] = category(projected)
    return row


def _private_text(value, limit):
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        return None
    # Do not retain control/format characters (including bidi marks) or surrogates.
    if any(unicodedata.category(ch) in {'Cc', 'Cf', 'Cs', 'Zl', 'Zp'} for ch in value):
        return None
    return value.strip() or None


def _entity_id(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:@-]{1,256}', value) else None


def private_observation_evidence(raw):
    """A bounded allowlist, never a full provider object; absent values are not evidence."""
    counterparties = []
    rows = raw.get('counterparties')
    if isinstance(rows, list):
        for row in rows[:16]:
            if not isinstance(row, dict):
                continue
            kind = _enum(row.get('type'), _COUNTERPARTY_TYPES)
            if kind in (None, 'UNKNOWN'):
                continue
            name, entity_id = _private_text(row.get('name'), 512), _entity_id(row.get('entity_id'))
            if name or entity_id:
                counterparties.append({'type': kind, 'name': name, 'entity_id': entity_id,
                                       'confidence_level': _enum(row.get('confidence_level'), _CONFIDENCES)})
    return (_entity_id(raw.get('merchant_entity_id')), _private_text(raw.get('original_description'), 2000),
            json.dumps(counterparties, separators=(',', ':'), ensure_ascii=False) if counterparties else None)
