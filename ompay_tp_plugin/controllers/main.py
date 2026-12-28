# Part of the OMPAY payment provider for Odoo.

import pprint

from odoo import _, http
from odoo.exceptions import ValidationError
from odoo.http import request

from odoo.addons.payment.controllers.payment_status import PaymentStatus
from odoo.addons.payment.logging import get_payment_logger
from odoo.addons.ompay_tp_plugin import const


_logger = get_payment_logger(__name__, const.SENSITIVE_KEYS)

# Digits typed on an Arabic keyboard (U+0660-0669 and U+06F0-06F9) read as 0-9. Both ranges end in
# the value of the digit, so the last hexadecimal figure of the code point is the digit itself.
ARABIC_DIGITS = {
    code: str(code % 16) for code in (*range(0x660, 0x66A), *range(0x6F0, 0x6FA))
}
ASCII_DIGITS = '0123456789'


def only_digits(value):
    """Return the ASCII digits of a value, however they were typed.

    `str.isdigit()` would let digits of any script through; OMPAY expects 0-9.

    :param value: What the browser sent.
    :rtype: str
    """
    return ''.join(c for c in str(value or '').translate(ARABIC_DIGITS) if c in ASCII_DIGITS)


class OMPayController(http.Controller):
    _return_url = '/payment/ompay/return'
    _merchant_hosted_url = '/payment/ompay/merchant_hosted'

    @http.route(_return_url, type='http', auth='public', methods=['GET'])
    def ompay_return_from_checkout(self, **data):
        """Process the customer's return from an OMPAY-hosted page.

        OMPAY appends `transaction_id` and `reference_number` to the return URL and
        nothing else. A status sitting in the query string is visible to — and
        forgeable by — the customer, so the query string is used only to identify
        which transaction to ask about. The outcome is always resolved by a
        server-to-server status inquiry.

        :param dict data: The query string parameters appended by OMPAY.
        """
        _logger.info("Handling redirection from OMPAY with data:\n%s", pprint.pformat(data))

        tx_sudo = request.env['payment.transaction'].sudo()._search_by_reference('ompay', data)
        # A refund or a finished payment has nothing left to learn from OMPAY, and only a payment
        # OMPAY has given an identifier has something to confirm here.
        if (
            not tx_sudo
            or not tx_sudo.provider_reference
            or tx_sudo.operation == 'refund'
            or tx_sudo.state in ('done', 'cancel')
        ):
            return request.redirect('/payment/status')

        try:
            payment_data = tx_sudo._ompay_fetch_payment_data()
        except ValidationError:
            # Leave the transaction pending; the polling cron will resolve it.
            _logger.warning(
                "Could not confirm OMPAY transaction %s on return.", tx_sudo.reference
            )
            return request.redirect('/payment/status')

        # Odoo 20 records the data and processes it right after, in its processing job; the
        # status page the customer lands on waits for that to finish.
        if tx_sudo._ompay_has_news(payment_data):
            tx_sudo._record(payment_data)
        return request.redirect('/payment/status')

    @http.route(_merchant_hosted_url, type='jsonrpc', auth='public')
    def ompay_merchant_hosted_payment(self, reference, card, browser=None):
        """Submit a card collected by the inline form to OMPAY.

        :param str reference: The reference of the transaction being paid.
        :param dict card: The card details collected by the inline form.
        :param dict browser: The 3-D Secure 2 browser fingerprint.
        :return: The URL to send the customer to next.
        :rtype: dict
        """
        tx_sudo = self._get_checkout_transaction(reference)

        card = self._sanitize_card(card)
        if not const.CARD_DIGIT_FIELDS.keys() <= card.keys():
            raise ValidationError(_(
                "Please enter your full card number, expiry date and security code."
            ))

        # 3-D Secure 2 needs the cardholder's IP address as the server sees it, which the browser
        # cannot know about itself, so whatever the browser sent for it is replaced. OMPAY warns
        # that leaving it out can make the authentication fail.
        browser = self._sanitize_browser(browser)
        browser['ip'] = request.httprequest.remote_addr

        return {'redirect_url': tx_sudo._ompay_pay_with_card(card, browser)}

    @staticmethod
    def _get_checkout_transaction(reference):
        """Return the transaction of the current checkout, or refuse.

        :param str reference: The reference of the transaction, as sent by the browser.
        :return: The transaction, in sudo mode.
        :rtype: payment.transaction
        :raise ValidationError: If the payment cannot be submitted.
        """
        refusal = ValidationError(_(
            "This payment can no longer be submitted. Please go back and start the payment again."
        ))
        if not isinstance(reference, str):
            raise refusal
        tx_sudo = request.env['payment.transaction'].sudo().search([
            ('provider_code', '=', 'ompay'), ('reference', '=', reference),
        ])
        if (
            not tx_sudo
            or tx_sudo.id != request.session.get(PaymentStatus.MONITORED_TX_ID_KEY)
            or tx_sudo.operation != 'online_direct'
            or tx_sudo.provider_id.ompay_flow != 'merchant_hosted'
            or tx_sudo.state != 'draft'
            or tx_sudo.provider_reference
            or tx_sudo.payment_data_ids
        ):
            raise refusal
        tx_sudo._ensure_provider_is_active()  # An archived provider takes no payments.
        return tx_sudo

    @staticmethod
    def _sanitize_card(card):
        """Strip the card payload down to the fields OMPAY expects.

        Anything else the browser sent is dropped rather than forwarded, and a field that does not
        look right is left out, so the caller can tell the card is incomplete.

        :param dict card: The raw card details from the inline form.
        :return: The sanitized card details.
        :rtype: dict
        """
        if not isinstance(card, dict):
            return {}
        sanitized = {}
        for key, (shortest, longest) in const.CARD_DIGIT_FIELDS.items():
            digits = only_digits(card.get(key))
            if shortest <= len(digits) <= longest:
                sanitized[key] = digits
        if 'exp_month' in sanitized:
            if 1 <= int(sanitized['exp_month']) <= 12:
                sanitized['exp_month'] = sanitized['exp_month'].zfill(2)
            else:
                del sanitized['exp_month']
        holder_name = ''.join(c for c in str(card.get('holder_name') or '') if c.isprintable())
        if holder_name := holder_name.strip()[:const.HOLDER_NAME_MAX_LENGTH].strip():
            sanitized['holder_name'] = holder_name
        return sanitized

    @staticmethod
    def _sanitize_browser(browser):
        """Keep the 3-D Secure 2 browser fields the checkout script collects, and nothing else.

        :param dict browser: The raw browser data from the inline form.
        :return: The sanitized browser data, without the cardholder's address.
        :rtype: dict
        """
        if not isinstance(browser, dict):
            return {}
        sanitized = {}
        for key in const.BROWSER_TEXT_FIELDS:
            value = browser.get(key)
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                sanitized[key] = str(value)[:const.BROWSER_VALUE_MAX_LENGTH]
        for key in const.BROWSER_FLAG_FIELDS:
            if isinstance(browser.get(key), bool):
                sanitized[key] = browser[key]
        return sanitized
