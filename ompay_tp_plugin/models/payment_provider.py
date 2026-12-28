# Part of the OMPAY payment provider for Odoo.

import requests

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.payment.logging import get_payment_logger
from odoo.addons.ompay_tp_plugin import const


_logger = get_payment_logger(__name__, const.SENSITIVE_KEYS)


class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    code = fields.Selection(
        selection_add=[('ompay', "OMPAY")], ondelete={'ompay': 'set default'}
    )
    ompay_api_key = fields.Char(
        string="OMPAY API Key",
        help="Sent as the OMPAY-API-Key header. Sandbox and production use different keys.",
        required_if_provider='ompay',
        copy=False,
    )
    ompay_api_secret = fields.Char(
        string="OMPAY API Secret",
        help="Sent as the OMPAY-API-Secret header. Never share this value.",
        required_if_provider='ompay',
        copy=False,
        groups='base.group_system',
    )
    ompay_flow = fields.Selection(
        string="Checkout Flow",
        help="Bank Hosted redirects the customer to an OMPAY page and keeps card data off your"
             " server (PCI DSS SAQ A). Merchant Hosted renders the card form on your checkout and"
             " sends the card through your server (PCI DSS SAQ D).",
        selection=[
            ('bank_hosted', "Bank Hosted (redirect)"),
            ('merchant_hosted', "Merchant Hosted (card form on your site)"),
        ],
        default='bank_hosted',
        required_if_provider='ompay',
        copy=False,
    )
    ompay_pci_ack = fields.Boolean(
        string="PCI DSS SAQ D Confirmed",
        help="Required before the Merchant Hosted flow will run. Only tick this if your business"
             " has completed PCI DSS SAQ D.",
        copy=False,
    )

    # === CONSTRAINT METHODS === #

    @api.constrains('ompay_flow', 'ompay_pci_ack')
    def _check_ompay_merchant_hosted_is_acknowledged(self):
        """Require the PCI acknowledgement."""
        for provider in self.filtered(lambda p: p.code == 'ompay'):
            if provider.ompay_flow == 'merchant_hosted' and not provider.ompay_pci_ack:
                raise ValidationError(_(
                    "The Merchant Hosted flow sends full card numbers through your server, which"
                    " requires PCI DSS SAQ D compliance. Confirm compliance on the OMPAY provider"
                    " form, or use the Bank Hosted flow instead."
                ))

    @api.constrains('is_published', 'ompay_api_key', 'ompay_api_secret')
    def _check_ompay_credentials_are_set_before_publishing(self):
        """Require the credentials before publishing."""
        for provider in self.sudo().filtered(lambda p: p.code == 'ompay' and p.is_published):
            if not (provider.ompay_api_key and provider.ompay_api_secret):
                raise ValidationError(_(
                    "Enter the OMPAY API key and secret before publishing the provider: customers"
                    " would be offered OMPAY at checkout and every payment would be refused."
                ))

    # === COMPUTE METHODS === #

    def _compute_feature_support_fields(self):
        """Override of `payment` to enable additional features."""
        super()._compute_feature_support_fields()
        self.filtered(lambda p: p.code == 'ompay').update({
            'support_refund': 'partial',
        })

    # === BUSINESS METHODS === #

    def _get_default_payment_method_codes(self):
        """Override of `payment` to return the default payment method codes."""
        self.ensure_one()
        if self.code != 'ompay':
            return super()._get_default_payment_method_codes()
        return const.DEFAULT_PAYMENT_METHOD_CODES

    def _ompay_is_production(self):
        """Return whether the provider points at the live API."""
        self.ensure_one()
        return self.is_live

    @staticmethod
    def _ompay_round_amount(amount, currency_code):
        """Round an amount to the precision the currency expects."""
        decimals = 3 if (currency_code or '').upper() in const.THREE_DECIMAL_CURRENCIES else 2
        return round(float(amount), decimals)

    def _ompay_fetch_refunds(self, transaction_id, *, reference=None):
        """Return the refunds OMPAY lists for a payment."""
        self.ensure_one()
        data = self._send_api_request(
            'GET', const.ENDPOINT_TRANSACTION % transaction_id, reference=reference
        )
        return (data.get('refund_summary') or {}).get('refunds') or []

    def _ompay_request_refund(self, transaction_id, amount, *, reference=None):
        """Send a refund to OMPAY."""
        self.ensure_one()
        endpoint = const.ENDPOINT_REFUND % transaction_id
        url = self._build_request_url(endpoint)
        payload = {'amount': amount}
        self._log_request('POST', url, payload, reference=reference)
        try:
            response = requests.request(
                'POST', url, json=payload,
                headers=self._build_request_headers('POST', endpoint, payload),
                timeout=const.REFUND_TIMEOUT,
            )
        except requests.exceptions.ConnectTimeout:
            raise ValidationError(_("Could not establish the connection to the payment provider."))
        except requests.exceptions.RequestException:
            return None
        self._log_response(response, reference=reference)

        if response.status_code >= 500 or response.status_code == 408:
            return None
        try:
            body = response.json()
        except ValueError:
            body = None
        data = body.get('data') if isinstance(body, dict) else None
        if isinstance(data, dict) and (
            (data.get('refund_status') or '').upper() in const.PAYMENT_STATUS_MAPPING['pending']
        ):
            return None
        if response.status_code >= 400:
            raise ValidationError(_(
                "The payment provider rejected the request.\n%s",
                self._parse_response_error(response),
            ))
        return data if isinstance(data, dict) else None

    # === REQUEST HELPERS === #

    def _build_request_url(self, endpoint, **kwargs):
        """Override of `payment` to build the request URL."""
        if self.code != 'ompay':
            return super()._build_request_url(endpoint, **kwargs)
        base_url = const.API_URLS['production' if self._ompay_is_production() else 'sandbox']
        return f'{base_url}{endpoint}'

    def _build_request_headers(self, *args, **kwargs):
        """Override of `payment` to build the request headers."""
        if self.code != 'ompay':
            return super()._build_request_headers(*args, **kwargs)
        return {
            'OMPAY-API-Key': self.ompay_api_key or '',
            'OMPAY-API-Secret': self.ompay_api_secret or '',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        }

    def _log_request(self, method, url, payload, *, reference=None):
        """Override of `payment` to redact the card."""
        if self.code == 'ompay' and isinstance(payload, dict) and 'card' in payload:
            payload = {**payload, 'card': '[REDACTED]'}
        super()._log_request(method, url, payload, reference=reference)

    def _parse_response_content(self, response, **kwargs):
        """Override of `payment` to unwrap the OMPAY response envelope."""
        if self.code != 'ompay':
            return super()._parse_response_content(response, **kwargs)

        payload = response.json()
        if isinstance(payload, dict) and 'data' in payload:
            return payload.get('data') or {}
        return payload

    def _parse_response_error(self, response):
        """Override of `payment` to extract a usable message from an error response."""
        if self.code != 'ompay':
            return super()._parse_response_error(response)

        try:
            payload = response.json()
        except ValueError:
            return response.text

        if not isinstance(payload, dict):
            return response.text

        error_code = payload.get('error') or ''
        message = payload.get('message') or ''

        data = payload.get('data')
        if not message and isinstance(data, dict):
            message = data.get('error_message') or ''

        details = payload.get('details') or []
        if isinstance(details, list):
            fields_msg = '; '.join(
                f"{d.get('field')}: {d.get('message')}"
                for d in details
                if isinstance(d, dict) and d.get('field')
            )
            if fields_msg:
                message = f'{message} ({fields_msg})'.strip()

        if error_code in const.ERROR_MESSAGES:
            message = f'{const.ERROR_MESSAGES[error_code]} {message}'.strip()

        if request_id := payload.get('requestId'):
            message = f'{message} [OMPAY request {request_id}]'.strip()

        return message or response.text
