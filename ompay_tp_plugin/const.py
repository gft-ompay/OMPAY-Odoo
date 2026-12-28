# Part of the OMPAY payment provider for Odoo.

from odoo.addons.payment.const import SENSITIVE_KEYS as PAYMENT_SENSITIVE_KEYS

# Keys that must never reach a log file.
SENSITIVE_KEYS = {
    'card',
    'number',
    'cvv',
    'exp_month',
    'exp_year',
    'holder_name',
    'token',
    'saved_card',
    'dpan',
    'cryptogram',
}
PAYMENT_SENSITIVE_KEYS.update(SENSITIVE_KEYS)

# API base URLs.
API_URLS = {
    'production': 'https://api.truepay.ompay.om/api/v1',
    'sandbox': 'https://api.sandbox.truepay.ompay.om/api/v1',
}

# Endpoints.
ENDPOINT_BANK_HOSTED = '/transactions/bank-hosted'
ENDPOINT_MERCHANT_HOSTED = '/transactions/merchant-hosted'
ENDPOINT_INQUIRY = '/transactions/inquiry'
ENDPOINT_REFUND = '/transactions/%s/refund'
ENDPOINT_TRANSACTION = '/transactions/%s'

# Seconds to wait for a refund.
REFUND_TIMEOUT = 90

# OMPAY status to Odoo state.
PAYMENT_STATUS_MAPPING = {
    'pending': ('PENDING', 'PROCESSING'),
    'done': ('SUCCESSFUL',),
    'cancel': ('REVERSED',),
    'error': ('FAILED',),
}

# Three-decimal currencies.
THREE_DECIMAL_CURRENCIES = ('OMR', 'BHD', 'KWD', 'JOD', 'TND', 'IQD', 'LYD')


# Default payment method codes.
DEFAULT_PAYMENT_METHOD_CODES = (
    'card',
)

# Card fields and their accepted lengths.
CARD_DIGIT_FIELDS = {
    'number': (12, 19),
    'exp_month': (1, 2),
    'exp_year': (2, 4),
    'cvv': (3, 4),
}
HOLDER_NAME_MAX_LENGTH = 60

# Browser data fields.
BROWSER_TEXT_FIELDS = (
    'userAgent', 'acceptHeader', 'language', 'colorDepth', 'screenWidth', 'screenHeight', 'tz',
)
BROWSER_FLAG_FIELDS = ('javaEnabled', 'javascriptEnabled')
BROWSER_VALUE_MAX_LENGTH = 512

# Polling limits.
POLL_ABANDONED_AFTER_DAYS = 7
POLL_PENDING_FOR_DAYS = 60
POLL_NOT_RECEIVED_AFTER_HOURS = 1

# Error messages.
ERROR_MESSAGES = {
    'MERCHANT_CAPABILITY_DISABLED': (
        "This payment flow, or the card's BIN range, is not enabled on your OMPAY account."
        " Ask OMPAY to enable it."
    ),
    'DUPLICATE_ENTRY': (
        "A transaction with this reference already exists at OMPAY."
    ),
    'TRANSACTION_NOT_FOUND': (
        "OMPAY has no payment with this reference."
    ),
    'INVALID_CREDENTIALS': (
        "OMPAY rejected the API key or secret. Check that the credentials match the"
        " environment: a provider that is not Live needs sandbox keys, and a Live"
        " provider needs production keys."
    ),
}
