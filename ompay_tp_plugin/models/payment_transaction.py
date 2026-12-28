# Part of the OMPAY payment provider for Odoo.

import secrets
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.fields import Domain
from odoo.tools import urls

from odoo.addons.payment.logging import get_payment_logger
from odoo.addons.ompay_tp_plugin import const


_logger = get_payment_logger(__name__, const.SENSITIVE_KEYS)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    ompay_reference = fields.Char(
        string="OMPAY Reference",
        help="The reference OMPAY knows this payment by.",
        readonly=True,
        copy=False,
        index='btree_not_null',
    )
    ompay_known_refunds = fields.Char(readonly=True, copy=False)

    # === CRUD METHODS === #

    @api.model_create_multi
    def create(self, vals_list):
        """Override of `payment` to set the OMPAY reference."""
        txs = super().create(vals_list)
        for tx in txs.filtered(lambda t: t.provider_code == 'ompay'):
            tx.with_context(payment_safe_write=True).write({
                'ompay_reference': f'{tx.reference[:80]}-{secrets.token_hex(4)}',
            })
        return txs

    def _ompay_get_reference(self):
        """Return the reference to use with OMPAY."""
        self.ensure_one()
        return self.ompay_reference or self.reference

    # === BUSINESS METHODS - PAYMENT FLOW === #

    def _get_specific_rendering_values(self, processing_values):
        """Override of `payment` to return the OMPAY-hosted payment page URL."""
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider_code != 'ompay':
            return res

        payment_data = self._ompay_create_payment()
        redirect_url = payment_data.get('redirect_url')
        if not redirect_url:
            raise ValidationError(_("OMPAY did not return a payment page to redirect to."))

        return {'api_url': redirect_url}

    def _ompay_create_payment(self, card=None, browser=None):
        """Create the transaction at OMPAY and store its identifier."""
        self.ensure_one()

        provider = self.provider_id
        currency_code = self.currency_id.name
        base_url = provider.get_base_url()

        payload = {
            'amount': provider._ompay_round_amount(self.amount, currency_code),
            'currency': currency_code,
            'reference_number': self._ompay_get_reference(),
            'return_url': urls.urljoin(base_url, '/payment/ompay/return'),
        }

        if card is not None:
            endpoint = const.ENDPOINT_MERCHANT_HOSTED
            payload['card'] = card
            payload['browser'] = browser or {}
        else:
            endpoint = const.ENDPOINT_BANK_HOSTED

        payment_data = self._send_api_request('POST', endpoint, json=payload)

        if transaction_id := payment_data.get('transaction_id'):
            self.with_context(payment_safe_write=True).write({'provider_reference': transaction_id})

        return payment_data

    def _ompay_pay_with_card(self, card, browser):
        """Send a card to OMPAY and return where the customer goes next (Merchant Hosted)."""
        self.ensure_one()

        try:
            payment_data = self._ompay_create_payment(card=card, browser=browser)
        except ValidationError as creation_error:
            self._record(self._ompay_recover_after_failed_creation(creation_error))
            return '/payment/status'

        if redirect_url := payment_data.get('redirect_url'):
            self._record(payment_data)
            return redirect_url

        try:
            payment_data = self._ompay_fetch_payment_data()
        except ValidationError:
            payment_data = self._ompay_in_flight_data()
        self._record(payment_data)
        return '/payment/status'

    def _ompay_recover_after_failed_creation(self, creation_error):
        """Look up a card payment whose request failed."""
        try:
            return self._ompay_fetch_payment_data()
        except ValidationError as inquiry_error:
            if self._ompay_error_is(inquiry_error, 'TRANSACTION_NOT_FOUND', 'INVALID_CREDENTIALS'):
                raise creation_error from None
            _logger.warning(
                "Could not tell whether OMPAY took the card for transaction %s (%s; then %s). It is"
                " kept pending for the polling job.", self.reference, creation_error, inquiry_error,
            )
            return self._ompay_in_flight_data()

    @staticmethod
    def _ompay_error_is(error, *codes):
        """Return whether a failed request was answered with one of these OMPAY error codes."""
        return any(const.ERROR_MESSAGES[code] in str(error) for code in codes)

    def _ompay_in_flight_data(self):
        """Return payment data for a payment whose outcome could not be read right now."""
        return {
            'transaction_id': self.provider_reference or None,
            'reference_number': self._ompay_get_reference(),
            'status': 'PROCESSING',
        }

    def _ompay_fetch_payment_data(self):
        """Fetch the authoritative status of this transaction from OMPAY."""
        self.ensure_one()

        if self.provider_reference:
            payload = {'transaction_id': self.provider_reference}
        else:
            payload = {'reference_number': self._ompay_get_reference()}

        return self.provider_id._send_api_request(
            'POST', const.ENDPOINT_INQUIRY, json=payload, reference=self.reference
        )

    def _send_refund_request(self):
        """Override of `payment` to send a refund request to OMPAY."""
        if self.provider_code != 'ompay':
            return super()._send_refund_request()

        source_tx = self.source_transaction_id
        if not source_tx.provider_reference:
            raise ValidationError(_("This transaction has no OMPAY reference to refund."))
        if source_tx.child_transaction_ids.filtered(
            lambda t: t != self and t.operation == 'refund' and t.state in ('draft', 'pending')
        ):
            raise ValidationError(_(
                "An earlier refund of this payment is still waiting for OMPAY. Wait until it is"
                " settled before refunding again."
            ))

        provider = self.provider_id
        amount = provider._ompay_round_amount(abs(self.amount), self.currency_id.name)
        known = provider._ompay_fetch_refunds(source_tx.provider_reference, reference=self.reference)
        known_ids = ' '.join(str(refund.get('id')) for refund in known)
        self.with_context(payment_safe_write=True).write({'ompay_known_refunds': known_ids})

        payment_data = provider._ompay_request_refund(
            source_tx.provider_reference, amount, reference=self.reference
        )
        if payment_data is None:
            payment_data = {'ompay_refund_unconfirmed': True}
        self._record(payment_data)

    # === BUSINESS METHODS - PAYMENT DATA === #

    @api.model
    def _extract_reference(self, provider_code, payment_data):
        """Override of `payment` to extract the reference from the payment data."""
        if provider_code != 'ompay':
            return super()._extract_reference(provider_code, payment_data)
        return payment_data.get('reference_number')

    @api.model
    def _search_by_reference(self, provider_code, payment_data):
        """Override of `payment` to search by the reference OMPAY knows the payment by."""
        if provider_code != 'ompay':
            return super()._search_by_reference(provider_code, payment_data)

        reference = self._extract_reference(provider_code, payment_data)
        if not reference:
            _logger.warning("Received OMPAY payment data with a missing reference.")
            return self.browse()
        return self.search([
            ('provider_code', '=', 'ompay'),
            '|',
                ('ompay_reference', '=', reference),
                '&', ('ompay_reference', '=', False), ('reference', '=', reference),
        ], limit=1)

    def _extract_amount_data(self, payment_data):
        """Override of `payment` to extract the amount and currency."""
        if self.provider_code != 'ompay':
            return super()._extract_amount_data(payment_data)

        if self.operation == 'refund':
            amount = payment_data.get('refund_amount')
            currency_code = self.currency_id.name
            if amount is None:
                return None
        else:
            amount = payment_data.get('amount')
            currency_code = payment_data.get('currency')

        try:
            amount = float(amount)
        except (TypeError, ValueError):
            amount = None

        precision_digits = 3 if (currency_code or '').upper() in const.THREE_DECIMAL_CURRENCIES else 2
        return {
            'amount': amount,
            'currency_code': currency_code or None,
            'precision_digits': precision_digits,
        }

    def _apply_updates(self, payment_data):
        """Override of `payment` to update the transaction based on the payment data."""
        if self.provider_code != 'ompay':
            return super()._apply_updates(payment_data)

        if self.operation == 'refund' and payment_data.get('ompay_refund_unconfirmed'):
            return self._ompay_hold_refund()
        if self.operation == 'refund' and ('refunded' in payment_data or 'refund_status' in payment_data):
            return self._ompay_apply_refund_updates(payment_data)

        if payment_data.get('ompay_never_received'):
            self._set_error(_(
                "OMPAY has no record of this payment, so the card was not charged. Please pay"
                " again."
            ))
            return

        if transaction_id := payment_data.get('transaction_id'):
            self.provider_reference = transaction_id

        status = (payment_data.get('status') or '').upper()
        if not status:
            self._set_error(_("OMPAY returned no payment status."))
        elif status in const.PAYMENT_STATUS_MAPPING['pending']:
            self._set_pending()
        elif status in const.PAYMENT_STATUS_MAPPING['done']:
            self._set_done()
        elif status in const.PAYMENT_STATUS_MAPPING['error'] and self._ompay_is_unconfirmed(payment_data):
            self._ompay_hold_for_review()
        elif status in const.PAYMENT_STATUS_MAPPING['error']:
            self._set_error(_(
                "OMPAY declined the payment: %s",
                payment_data.get('error_message') or _("no reason given"),
            ))
        elif status in const.PAYMENT_STATUS_MAPPING['cancel']:
            if self.state == 'done':
                self._log_message_on_linked_documents(_(
                    "OMPAY reports this payment as REVERSED. Review the order and refund"
                    " or reconcile it manually."
                ))
            else:
                self._set_canceled(_("The payment was reversed at OMPAY."))
        else:
            self._set_error(_("Unknown payment status received from OMPAY: %s", status))

    def _ompay_hold_for_review(self):
        """Keep a payment pending while OMPAY reviews it."""
        note = self._ompay_held_note()
        if self.state == 'draft':
            self._set_pending(state_message=note)
        elif self.state == 'pending' and self.state_message != note:
            self.state_message = note
            self._log_message_on_linked_documents(note)

    def _ompay_held_note(self):
        """Return the note left on a payment OMPAY is reviewing."""
        return _(
            "OMPAY could not confirm this payment with the bank and is reviewing it. Do not"
            " charge the customer again; this updates by itself once OMPAY has decided."
        )

    def _ompay_hold_refund(self):
        """Keep a refund pending."""
        self.ensure_one()
        note = _(
            "OMPAY has not confirmed this refund, and it may have been made. Do not send it again;"
            " this updates by itself."
        )
        self._set_pending(state_message=note)
        self._log_message_on_linked_documents(note)

    def _ompay_find_refund(self, refunds):
        """Return OMPAY's entry for this refund, or None."""
        self.ensure_one()
        taken = set((self.ompay_known_refunds or '').split())
        taken.update(
            tx.provider_reference for tx in self.source_transaction_id.child_transaction_ids
            if tx != self and tx.provider_reference
        )
        for refund in refunds:
            if (
                refund.get('transaction_type') == 'REFUND'
                and str(refund.get('id')) not in taken
                and self.currency_id.compare_amounts(
                    float(refund.get('amount') or 0), abs(self.amount)
                ) == 0
            ):
                return refund
        return None

    def _ompay_poll_refund(self):
        """Poll a pending refund."""
        self.ensure_one()
        try:
            refunds = self.provider_id._ompay_fetch_refunds(
                self.source_transaction_id.provider_reference, reference=self.reference
            )
        except ValidationError as error:
            _logger.warning("Could not poll OMPAY refund %s: %s", self.reference, error)
            return

        refund = self._ompay_find_refund(refunds)
        if refund is None:
            grace = timedelta(hours=const.POLL_NOT_RECEIVED_AFTER_HOURS)
            if self.create_date >= fields.Datetime.now() - grace:
                return
            answer = {'error_message': _(
                "OMPAY has no record of this refund, so nothing was refunded. It can be sent again."
            )}
        else:
            status = (refund.get('status') or '').upper()
            if status in const.PAYMENT_STATUS_MAPPING['pending']:
                return
            answer = {
                'refund_transaction_id': refund.get('id'),
                'refund_status': status,
                'refunded': status in const.PAYMENT_STATUS_MAPPING['done'],
                'refund_amount': refund.get('amount'),
            }
        self._record(dict(answer, refunded=answer.get('refunded', False)))

    def _ompay_apply_refund_updates(self, payment_data):
        """Update a refund transaction from OMPAY's answer to the refund request."""
        if refund_transaction_id := payment_data.get('refund_transaction_id'):
            self.provider_reference = refund_transaction_id

        refund_status = (payment_data.get('refund_status') or '').upper()
        if payment_data.get('refunded') and refund_status == 'SUCCESSFUL':
            self._set_done()
            remaining = payment_data.get('refundable_remaining')
            if remaining is not None:
                self._log_message_on_linked_documents(_(
                    "OMPAY refund completed. Remaining refundable amount: %s.", remaining
                ))
        else:
            self._set_error(
                payment_data.get('error_message') or _("OMPAY declined the refund.")
            )

    @staticmethod
    def _ompay_is_unconfirmed(payment_data):
        """Return whether OMPAY marks a FAILED result as not yet settled."""
        return bool(payment_data.get('outcome_unconfirmed'))

    def _ompay_has_news(self, payment_data):
        """Return whether recording this answer could change the transaction."""
        self.ensure_one()
        if self.state != 'pending':
            return True
        status = (payment_data.get('status') or '').upper()
        if status in const.PAYMENT_STATUS_MAPPING['pending']:
            return False
        if (
            status in const.PAYMENT_STATUS_MAPPING['error']
            and self._ompay_is_unconfirmed(payment_data)
            and self.state_message == self._ompay_held_note()
        ):
            return False
        return True

    # === BUSINESS METHODS - RECONCILIATION === #

    def _ompay_was_never_received(self, error):
        """Return whether OMPAY never received this payment."""
        self.ensure_one()
        grace = timedelta(hours=const.POLL_NOT_RECEIVED_AFTER_HOURS)
        return (
            self.state == 'pending'
            and not self.provider_reference
            and self.is_live == self.provider_id._ompay_is_production()
            and self.create_date < fields.Datetime.now() - grace
            and self._ompay_error_is(error, 'TRANSACTION_NOT_FOUND')
        )

    @api.model
    def _ompay_polled_transactions(self):
        """Return the OMPAY transactions the polling job still has to ask about."""
        now = fields.Datetime.now()
        abandoned_before = now - timedelta(days=const.POLL_ABANDONED_AFTER_DAYS)
        pending_before = now - timedelta(days=const.POLL_PENDING_FOR_DAYS)
        return self.search(
            Domain('provider_code', '=', 'ompay') & (
                (
                    Domain('state', '=', 'draft')
                    & Domain('provider_reference', '!=', False)
                    & Domain('create_date', '>=', abandoned_before)
                ) | (
                    Domain('state', '=', 'pending')
                    & Domain('create_date', '>=', pending_before)
                )
            ),
            order='create_date desc',
        )

    @api.model
    def _cron_ompay_poll_pending_transactions(self):
        """Resolve OMPAY transactions that never reached a final state."""
        transactions = self._ompay_polled_transactions()
        if not transactions:
            return

        _logger.info("Polling %d pending OMPAY transaction(s).", len(transactions))

        IrCron = self.env['ir.cron']
        IrCron._commit_progress(remaining=len(transactions))
        for tx in transactions:
            try:
                with self.env.cr.savepoint():
                    tx._ompay_poll()
            except Exception:  # noqa: BLE001
                _logger.exception("Could not poll OMPAY transaction %s.", tx.reference)
            if not IrCron._commit_progress(processed=1):
                return

    def _ompay_poll(self):
        """Ask OMPAY about this transaction and queue the answer if it has anything new."""
        self.ensure_one()
        if self.operation == 'refund':
            self._ompay_poll_refund()
            return
        try:
            payment_data = self._ompay_fetch_payment_data()
        except ValidationError as error:
            if self._ompay_was_never_received(error):
                self._record({
                    'reference_number': self._ompay_get_reference(),
                    'ompay_never_received': True,
                })
            else:
                _logger.warning("Could not poll OMPAY transaction %s: %s", self.reference, error)
            return

        status = (payment_data.get('status') or '').upper()
        if status in const.PAYMENT_STATUS_MAPPING['pending']:
            return
        if self._ompay_has_news(payment_data):
            self._record(payment_data)
