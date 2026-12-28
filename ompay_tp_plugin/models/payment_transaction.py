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

    # === CRUD METHODS === #

    @api.model_create_multi
    def create(self, vals_list):
        """Override of `payment` to give each OMPAY payment the reference OMPAY will know it by.

        OMPAY needs references to be unique across all its merchants, while Odoo's (an order or
        invoice number) is only unique within one database. It is set when the transaction is
        created, so that sending the same transaction twice sends the same reference, which OMPAY
        then refuses instead of charging twice.
        """
        txs = super().create(vals_list)
        for tx in txs.filtered(lambda t: t.provider_code == 'ompay'):
            # OMPAY takes 100 characters, and prefixes and suffixes the reference of a refund.
            # Safe to replay: it only completes the transaction created just above.
            tx.with_context(payment_safe_write=True).write({
                'ompay_reference': f'{tx.reference[:80]}-{secrets.token_hex(4)}',
            })
        return txs

    def _ompay_get_reference(self):
        """Return the reference to use with OMPAY.

        Payments made before `ompay_reference` existed were sent under the Odoo reference.

        Note: `self.ensure_one()`

        :rtype: str
        """
        self.ensure_one()
        return self.ompay_reference or self.reference

    # === BUSINESS METHODS - PAYMENT FLOW === #

    def _get_specific_rendering_values(self, processing_values):
        """Override of `payment` to return the OMPAY-hosted payment page URL.

        Only the Bank Hosted flow goes through here. Merchant Hosted collects the
        card in an inline form and is started from the controller instead.
        """
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider_code != 'ompay':
            return res

        payment_data = self._ompay_create_payment()
        redirect_url = payment_data.get('redirect_url')
        if not redirect_url:
            raise ValidationError(_("OMPAY did not return a payment page to redirect to."))

        return {'api_url': redirect_url}

    def _ompay_create_payment(self, card=None, browser=None):
        """Create the transaction at OMPAY and store its identifier.

        Passing `card` selects the Merchant Hosted endpoint; omitting it selects
        Bank Hosted. An empty card still selects Merchant Hosted, and OMPAY refuses it: it must
        never turn into a Bank Hosted payment page the customer did not ask for.

        Note: `self.ensure_one()`

        :param dict card: The card details, for the Merchant Hosted flow only.
        :param dict browser: The 3-D Secure 2 browser fingerprint.
        :return: The payment data returned by OMPAY.
        :rtype: dict
        :raise ValidationError: If the request fails.
        """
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

        # Odoo 20's transaction-level helper only passes the reference along: it does not mark the
        # transaction as errored when the request fails. A failure raises, and the transaction
        # stays draft. For a card, `_ompay_pay_with_card` then finds out whether OMPAY took it.
        payment_data = self._send_api_request('POST', endpoint, json=payload)

        if transaction_id := payment_data.get('transaction_id'):
            # Odoo 20 refuses direct writes to a payment transaction unless the update can be
            # replayed. This one can: it only keeps the identifier so the polling job can find a
            # customer who never comes back, and if a rollback loses it OMPAY can still be asked by
            # reference number.
            self.with_context(payment_safe_write=True).write({'provider_reference': transaction_id})

        return payment_data

    def _ompay_pay_with_card(self, card, browser):
        """Send a card to OMPAY and return where the customer goes next (Merchant Hosted).

        The answer is recorded before returning, so the transaction leaves "draft" and the same
        form cannot be submitted twice.

        Note: `self.ensure_one()`

        :param dict card: The sanitized card details.
        :param dict browser: The sanitized 3-D Secure 2 browser data, with the cardholder's IP.
        :return: The URL to send the customer to.
        :rtype: str
        :raise ValidationError: If OMPAY did not take the payment, so the customer can try again.
        """
        self.ensure_one()

        try:
            payment_data = self._ompay_create_payment(card=card, browser=browser)
        except ValidationError as creation_error:
            # The request may have reached OMPAY and charged the card although the answer never
            # came back (a time-out, a dropped connection, a request that was replayed and got
            # DUPLICATE_ENTRY). Telling the customer "failed" would be a guess that ends with a
            # payment nobody follows up, and a second charge when they try again, so OMPAY is asked.
            self._record(self._ompay_recover_after_failed_creation(creation_error))
            return '/payment/status'

        # 3-D Secure: the customer finishes on an OMPAY-hosted OTP page.
        if redirect_url := payment_data.get('redirect_url'):
            self._record(payment_data)
            return redirect_url

        # Frictionless authorisation: confirm the outcome before trusting it.
        try:
            payment_data = self._ompay_fetch_payment_data()
        except ValidationError:
            payment_data = self._ompay_in_flight_data()  # The polling job resolves it.
        self._record(payment_data)
        return '/payment/status'

    def _ompay_recover_after_failed_creation(self, creation_error):
        """Find out what OMPAY did with a card whose creation request failed.

        :param ValidationError creation_error: Why the creation request failed.
        :return: What to record: OMPAY's answer when it knows the payment, otherwise a
                 placeholder for the polling job to resolve.
        :rtype: dict
        :raise ValidationError: `creation_error`, if nothing can have been charged (OMPAY has no
                                payment with this reference, or rejects the key the card was sent
                                with), so that the customer can try again.
        """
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
        """Return payment data for a payment whose outcome could not be read right now.

        Recording it moves the transaction out of "draft" and into the polling job's care.

        :rtype: dict
        """
        return {
            'transaction_id': self.provider_reference or None,
            'reference_number': self._ompay_get_reference(),
            'status': 'PROCESSING',
        }

    def _ompay_fetch_payment_data(self):
        """Fetch the authoritative status of this transaction from OMPAY.

        OMPAY sends no webhooks, and the redirect back from the payment page
        carries no status, so this server-to-server lookup is the only trustworthy
        source of an outcome.

        Note: `self.ensure_one()`

        :return: The payment data returned by OMPAY.
        :rtype: dict
        :raise ValidationError: If the request fails.
        """
        self.ensure_one()

        if self.provider_reference:
            payload = {'transaction_id': self.provider_reference}
        else:
            payload = {'reference_number': self._ompay_get_reference()}

        # Deliberately the provider-level helper rather than the transaction one:
        # a transient failure to *read* a status must not mark the payment as
        # failed. Callers decide what to do when this raises.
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

        provider = self.provider_id
        currency_code = self.currency_id.name

        # The refund transaction carries a negative amount; OMPAY expects a positive one.
        payload = {'amount': provider._ompay_round_amount(abs(self.amount), currency_code)}

        payment_data = self._send_api_request(
            'POST', const.ENDPOINT_REFUND % source_tx.provider_reference, json=payload
        )

        # The refund transaction is updated by the processing job, which reads OMPAY's answer in
        # `_apply_updates` (Odoo 20 refuses direct state changes outside of it).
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
        """Override of `payment` to extract the amount and currency from the payment data.

        A success needs an amount and a currency. A refund, whose amount is the one we sent, is
        lenient.
        """
        if self.provider_code != 'ompay':
            return super()._extract_amount_data(payment_data)

        if self.operation == 'refund':
            # A refund answer carries the amount but not the currency, which is the one we asked in.
            amount = payment_data.get('refund_amount')
            currency_code = self.currency_id.name
            if amount is None:
                return None
        else:
            amount = payment_data.get('amount')
            currency_code = payment_data.get('currency')

        try:
            # The inquiry endpoint may return the amount as a string.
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

        if self.operation == 'refund' and ('refunded' in payment_data or 'refund_status' in payment_data):
            return self._ompay_apply_refund_updates(payment_data)

        if payment_data.get('ompay_never_received'):  # Recorded by the polling job.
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
            # OMPAY closed the payment itself because the bank never answered. The customer may
            # have been charged: OMPAY reviews it and either confirms the payment or returns the
            # money. This is not a final failure, so keep waiting and let the polling resolve it.
            self._ompay_hold_for_review()
        elif status in const.PAYMENT_STATUS_MAPPING['error']:
            self._set_error(_(
                "OMPAY declined the payment: %s",
                payment_data.get('error_message') or _("no reason given"),
            ))
        elif status in const.PAYMENT_STATUS_MAPPING['cancel']:
            if self.state == 'done':
                # Odoo cannot move a confirmed payment backwards, so leave a trail for
                # the merchant to reconcile by hand.
                self._log_message_on_linked_documents(_(
                    "OMPAY reports this payment as REVERSED. Review the order and refund"
                    " or reconcile it manually."
                ))
            else:
                self._set_canceled(_("The payment was reversed at OMPAY."))
        else:
            self._set_error(_("Unknown payment status received from OMPAY: %s", status))

    def _ompay_hold_for_review(self):
        """Keep a payment pending, with a note not to charge the customer again.

        Most often the payment is already pending by now (OMPAY said PROCESSING when the customer
        came back, and gave up on the bank six minutes later), and Odoo only moves a payment to
        pending from draft, so the note is written here.
        """
        note = self._ompay_held_note()
        if self.state == 'draft':
            self._set_pending(state_message=note)
        elif self.state == 'pending' and self.state_message != note:
            self.state_message = note  # The processing job runs with `payment_safe_write`.
            self._log_message_on_linked_documents(note)

    def _ompay_held_note(self):
        """Return the note left on a payment OMPAY is reviewing.

        :rtype: str
        """
        return _(
            "OMPAY could not confirm this payment with the bank and is reviewing it. Do not"
            " charge the customer again; this updates by itself once OMPAY has decided."
        )

    def _ompay_apply_refund_updates(self, payment_data):
        """Update a refund transaction from OMPAY's answer to the refund request.

        :param dict payment_data: The answer to `POST /transactions/:id/refund`.
        """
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
        """Return whether OMPAY marks a FAILED result as not yet settled.

        `outcome_unconfirmed` is present on a FAILED status that is OMPAY's own decision, not
        the bank's answer, and disappears once OMPAY has confirmed the payment or returned the money.

        :param dict payment_data: The payment data returned by OMPAY.
        :rtype: bool
        """
        return bool(payment_data.get('outcome_unconfirmed'))

    def _ompay_has_news(self, payment_data):
        """Return whether recording this answer could change the transaction.

        A payment that is pending and has just been told it is still pending, or is still held for
        review with the note already written, learns nothing, and recording the answer anyway
        would only add a row for the processing job to chew through.

        Note: `self.ensure_one()`

        :param dict payment_data: The payment data returned by OMPAY.
        :rtype: bool
        """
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
        """Return whether a failed poll shows that OMPAY never received this payment.

        Only an answer from the environment the payment was made in counts.

        Note: `self.ensure_one()`

        :param ValidationError error: Why the inquiry failed.
        :rtype: bool
        """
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
        """Return the OMPAY transactions the polling job still has to ask about.

        - A transaction OMPAY knows by its own identifier and the customer never finished:
          abandoned after `POLL_ABANDONED_AFTER_DAYS`. One that never reached OMPAY (an inline
          form that was never submitted, say) has nothing to ask about and is left out, which also
          keeps such drafts from crowding out payments that really are in flight.
        - A pending transaction, with or without an OMPAY identifier (a card whose answer was
          lost is asked about by reference): followed for `POLL_PENDING_FOR_DAYS`.

        :rtype: recordset of `payment.transaction`
        """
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
        """Resolve OMPAY transactions that never reached a final state.

        Without webhooks, a customer who closes the browser on the OMPAY payment
        page leaves the transaction pending forever. This sweep asks OMPAY for the
        real outcome so a paid order is never left looking unpaid.

        Each transaction is handled, and saved, on its own: one answer that cannot be read must
        not hold back the others, nor cost the ones already resolved.
        """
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
            except Exception:  # noqa: BLE001 - whatever it is, the next transaction still waits
                _logger.exception("Could not poll OMPAY transaction %s.", tx.reference)
            if not IrCron._commit_progress(processed=1):
                return  # The cron job might be killed soon; the rest waits for the next run.

    def _ompay_poll(self):
        """Ask OMPAY about this transaction and queue the answer if it has anything new.

        Odoo 20 does not process payment data on the spot: it records it, and its processing job
        applies it, one transaction at a time, right after the polling job.

        Note: `self.ensure_one()`
        """
        self.ensure_one()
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
            return  # Genuinely still in flight; leave it alone.
        if self._ompay_has_news(payment_data):
            self._record(payment_data)
