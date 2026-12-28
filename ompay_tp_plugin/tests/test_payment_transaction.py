from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.ompay_tp_plugin import const
from odoo.addons.ompay_tp_plugin.tests.common import OmpayCommon, fake_response


@tagged('post_install', '-at_install')
class TestPaymentTransaction(OmpayCommon):

    @property
    def Transaction(self):
        return self.env.registry['payment.transaction']

    def _apply(self, tx, payment_data):
        """Apply payment data the way the processing job does."""
        tx.with_context(payment_safe_write=True)._process(payment_data)

    def _recorded(self, tx):
        """The payloads queued for `tx`, oldest first."""
        return self.env['payment.data'].search([('transaction_id', '=', tx.id)]).mapped('payload')

    # === Starting a payment === #

    def test_bank_hosted_payment_is_created_at_ompay(self):
        tx = self._create_transaction('redirect')
        answer = {
            'transaction_id': self.transaction_id, 'status': 'PROCESSING',
            'redirect_url': 'https://pay.example/T1',
        }
        with patch.object(self.Transaction, '_send_api_request', autospec=True,
                          return_value=answer) as send:
            values = tx._get_specific_rendering_values({})
        self.assertEqual(values, {'api_url': 'https://pay.example/T1'})
        self.assertEqual(tx.provider_reference, self.transaction_id)
        _tx, method, endpoint = send.call_args.args
        payload = send.call_args.kwargs['json']
        self.assertEqual((method, endpoint), ('POST', '/transactions/bank-hosted'))
        self.assertEqual(payload['amount'], 15.75)
        self.assertEqual(payload['currency'], 'OMR')
        self.assertEqual(payload['reference_number'], tx.ompay_reference)
        self.assertTrue(payload['return_url'].endswith('/payment/ompay/return'))
        self.assertNotIn('card', payload)

    def test_no_payment_page_is_an_error(self):
        tx = self._create_transaction('redirect')
        with patch.object(self.Transaction, '_send_api_request', autospec=True,
                          return_value={'transaction_id': 'T1', 'status': 'PROCESSING'}):
            with self.assertRaises(ValidationError):
                tx._get_specific_rendering_values({})

    def test_a_card_payment_goes_to_the_merchant_hosted_endpoint_with_its_browser(self):
        tx = self._create_transaction('direct')
        card = self._card()
        browser = {'userAgent': 'UA', 'ip': '203.0.113.9'}
        with patch.object(self.Transaction, '_send_api_request', autospec=True,
                          return_value={'transaction_id': 'T1', 'status': 'PROCESSING'}) as send:
            tx._ompay_create_payment(card=card, browser=browser)
        _tx, method, endpoint = send.call_args.args
        payload = send.call_args.kwargs['json']
        self.assertEqual((method, endpoint), ('POST', '/transactions/merchant-hosted'))
        self.assertEqual(payload['card'], card)
        self.assertEqual(payload['browser'], browser, "the cardholder's address is passed on")
        self.assertEqual(tx.provider_reference, 'T1')

    def test_an_empty_card_never_becomes_a_bank_hosted_payment(self):
        tx = self._create_transaction('direct')
        with patch.object(self.Transaction, '_send_api_request', autospec=True,
                          return_value={'transaction_id': 'T1'}) as send:
            tx._ompay_create_payment(card={}, browser={})
        self.assertEqual(send.call_args.args[2], '/transactions/merchant-hosted')

    def test_the_outcome_is_asked_for_with_exactly_one_identifier(self):
        tx = self._create_transaction('redirect')
        answer = fake_response({'success': True, 'data': self._inquiry(tx)})
        with patch('requests.request', return_value=answer) as request:
            tx._ompay_fetch_payment_data()  # OMPAY's own identifier is not known yet
            self._update_transaction(tx, provider_reference='T-1')
            tx._ompay_fetch_payment_data()
        by_reference, by_identifier = request.call_args_list
        self.assertEqual(by_reference.args, (
            'POST', 'https://api.sandbox.truepay.ompay.om/api/v1/transactions/inquiry'))
        self.assertEqual(by_reference.kwargs['json'], {'reference_number': tx.ompay_reference})
        self.assertEqual(by_identifier.kwargs['json'], {'transaction_id': 'T-1'})

    # === Paying with a card === #

    def test_a_card_that_needs_3d_secure_sends_the_customer_to_the_otp_page(self):
        tx = self._create_transaction('direct')
        otp = {
            'transaction_id': self.transaction_id, 'status': 'PROCESSING',
            'otp_required': True, 'redirect_url': 'https://pay.example/otp',
        }
        with patch.object(self.Transaction, '_ompay_create_payment', autospec=True,
                          return_value=otp):
            url = tx._ompay_pay_with_card(self._card(), {'ip': '203.0.113.9'})
        self.assertEqual(url, 'https://pay.example/otp')
        self.assertEqual(self._recorded(tx), [otp])

    def test_a_card_without_3d_secure_is_confirmed_before_it_is_trusted(self):
        self._disable_process_patcher()
        tx = self._create_transaction('direct')
        # The creation answer is not what settles the payment: the inquiry is.
        created = {'transaction_id': self.transaction_id, 'status': 'SUCCESSFUL', 'amount': 1.0}
        confirmed = self._inquiry(tx, status='FAILED', error_message="Declined by the bank")
        with (
            patch.object(self.Transaction, '_ompay_create_payment', autospec=True,
                         return_value=created),
            patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                         return_value=confirmed),
        ):
            url = tx._ompay_pay_with_card(self._card(), {})
        self.assertEqual(url, '/payment/status')
        self.assertEqual(self._recorded(tx), [confirmed])
        self._run_processing()
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'error')

    @mute_logger('odoo.addons.ompay_tp_plugin.models.payment_transaction')
    def test_a_card_whose_status_cannot_be_read_is_kept_pending(self):
        self._disable_process_patcher()
        tx = self._create_transaction('direct')
        with (
            patch.object(self.Transaction, '_ompay_create_payment', autospec=True,
                         return_value={'transaction_id': self.transaction_id, 'status': 'SUCCESSFUL'}),
            patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                         side_effect=ValidationError("unreachable")),
        ):
            url = tx._ompay_pay_with_card(self._card(), {})
        self.assertEqual(url, '/payment/status')
        self._run_processing()
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'pending', "the polling job takes it from here")

    def test_a_card_whose_answer_was_lost_is_not_forgotten(self):
        """The request may have reached OMPAY and charged the card: ask before saying it failed."""
        self._disable_process_patcher()
        tx = self._create_transaction('direct')
        lost = ValidationError("Could not establish the connection to the payment provider.")
        known = self._inquiry(tx, status='SUCCESSFUL')
        with (
            patch.object(self.Transaction, '_ompay_create_payment', autospec=True, side_effect=lost),
            patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                         return_value=known),
        ):
            url = tx._ompay_pay_with_card(self._card(), {})
        self.assertEqual(url, '/payment/status')
        self.assertEqual(self._recorded(tx), [known])
        self._run_processing()
        tx.invalidate_recordset()
        self.assertEqual((tx.state, tx.provider_reference), ('done', self.transaction_id))

    @mute_logger('odoo.addons.payment.models.payment_provider')
    def test_a_card_that_never_reached_ompay_can_be_tried_again(self):
        """For a payment it has never seen, OMPAY answers an inquiry with 404 TRANSACTION_NOT_FOUND."""
        tx = self._create_transaction('direct')
        rejected = ValidationError("Could not establish the connection to the payment provider.")
        unknown = fake_response({
            'success': False, 'error': 'TRANSACTION_NOT_FOUND', 'message': "Unknown id/reference",
        }, 404)
        with (
            patch.object(self.Transaction, '_ompay_create_payment', autospec=True,
                         side_effect=rejected),
            patch('requests.request', return_value=unknown),
        ):
            with self.assertRaises(ValidationError) as caught:
                tx._ompay_pay_with_card(self._card(), {})
        self.assertIs(caught.exception, rejected, "the customer is told why the payment failed")
        self.assertFalse(self._recorded(tx), "nothing was charged, nothing is left to follow up")

    @mute_logger('odoo.addons.payment.models.payment_provider')
    def test_a_rejected_api_key_is_an_error_not_a_pending_payment(self):
        tx = self._create_transaction('direct')
        rejected = ValidationError("The payment provider rejected the request.")
        unauthorized = fake_response({'success': False, 'error': 'INVALID_CREDENTIALS'}, 401)
        with (
            patch.object(self.Transaction, '_ompay_create_payment', autospec=True,
                         side_effect=rejected),
            patch('requests.request', return_value=unauthorized),
        ):
            with self.assertRaises(ValidationError) as caught:
                tx._ompay_pay_with_card(self._card(), {})
        self.assertIs(caught.exception, rejected)
        self.assertFalse(self._recorded(tx))

    @mute_logger('odoo.addons.ompay_tp_plugin.models.payment_transaction')
    def test_a_card_that_may_or_may_not_have_reached_ompay_is_kept_pending(self):
        self._disable_process_patcher()
        tx = self._create_transaction('direct')
        lost = ValidationError("Could not establish the connection to the payment provider.")
        with (
            patch.object(self.Transaction, '_ompay_create_payment', autospec=True, side_effect=lost),
            patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                         side_effect=ValidationError("still unreachable")),
        ):
            url = tx._ompay_pay_with_card(self._card(), {})
        self.assertEqual(url, '/payment/status')
        self._run_processing()
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'pending')

    # === Applying what OMPAY answers === #

    def test_every_status_maps_to_a_state(self):
        self._disable_process_patcher()
        cases = [
            ({'status': 'SUCCESSFUL'}, 'done'),
            ({'status': 'PROCESSING'}, 'pending'),
            ({'status': 'PENDING'}, 'pending'),
            ({'status': 'FAILED', 'error_message': "Declined by the bank"}, 'error'),
            ({'status': 'FAILED', 'outcome_unconfirmed': True}, 'pending'),
            ({'status': 'REVERSED'}, 'cancel'),
            ({'status': 'SOMETHING_NEW'}, 'error'),
            ({'status': ''}, 'error'),
        ]
        for index, (changes, expected) in enumerate(cases):
            with self.subTest(changes=changes):
                tx = self._create_transaction('redirect', reference=f'ompay-status-{index}')
                self._apply(tx, self._inquiry(tx, **changes))
                self.assertEqual(tx.state, expected)

    def test_the_decline_reason_is_kept(self):
        self._disable_process_patcher()
        tx = self._create_transaction('redirect')
        self._apply(tx, self._inquiry(tx, status='FAILED', error_message="Insufficient funds"))
        self.assertIn("Insufficient funds", tx.state_message)

    def test_an_unconfirmed_failure_can_still_turn_into_a_success(self):
        """OMPAY may confirm a payment its own timeout had closed: it must not be written off."""
        self._disable_process_patcher()
        tx = self._create_transaction('redirect')
        self._apply(tx, self._inquiry(tx, status='FAILED', outcome_unconfirmed=True))
        self.assertEqual(tx.state, 'pending')
        self._apply(tx, self._inquiry(tx, status='SUCCESSFUL'))
        self.assertEqual(tx.state, 'done')

    def test_a_payment_already_pending_gets_the_note_when_ompay_holds_it(self):
        """The usual order: still processing when the customer comes back, closed by OMPAY later."""
        self._disable_process_patcher()
        tx = self._create_transaction('redirect')
        self._apply(tx, self._inquiry(tx, status='PROCESSING'))
        self.assertEqual(tx.state, 'pending')
        self.assertFalse(tx.state_message)
        held = self._inquiry(tx, status='FAILED', outcome_unconfirmed=True)
        with patch.object(self.Transaction, '_log_message_on_linked_documents',
                          autospec=True) as log:
            self._apply(tx, held)
            self._apply(tx, held)
        self.assertEqual(tx.state, 'pending')
        self.assertIn("Do not charge the customer again", tx.state_message)
        self.assertEqual(log.call_count, 1, "the note is left once, not at every answer")

    def test_a_confirmed_payment_reported_reversed_is_left_for_a_person(self):
        self._disable_process_patcher()
        tx = self._create_transaction('redirect')
        self._apply(tx, self._inquiry(tx, status='SUCCESSFUL'))
        with patch.object(self.Transaction, '_log_message_on_linked_documents',
                          autospec=True) as log:
            self._apply(tx, self._inquiry(tx, status='REVERSED'))
        self.assertEqual(tx.state, 'done', "Odoo cannot move a confirmed payment backwards")
        self.assertIn("REVERSED", log.call_args.args[1])

    def test_amount_and_currency_are_checked(self):
        self._disable_process_patcher()
        for changes in ({'amount': 15.74}, {'currency': 'USD'}):
            with self.subTest(changes=changes):
                tx = self._create_transaction(
                    'redirect', reference=f"ompay-check-{'-'.join(changes)}")
                self._apply(tx, self._inquiry(tx, **changes))
                self.assertEqual(tx.state, 'error')

    def test_amount_data(self):
        self._disable_process_patcher()
        for index, changes in enumerate(
            ({'amount': None}, {'amount': 'a lot'}, {'amount': 0}, {'currency': None})
        ):
            with self.subTest(changes=changes):
                tx = self._create_transaction('redirect', reference=f'ompay-gap-{index}')
                self._apply(tx, self._inquiry(tx, **changes))
                self.assertEqual(tx.state, 'error')
                self.assertIn("missing", tx.state_message)

    def test_an_amount_sent_as_text_is_understood(self):
        self._disable_process_patcher()
        tx = self._create_transaction('redirect')
        self._apply(tx, self._inquiry(tx, amount='15.750'))
        self.assertEqual(tx.state, 'done')

    def test_the_transaction_is_found_by_the_reference_number(self):
        tx = self._create_transaction('redirect')
        found = self.env['payment.transaction']._search_by_reference(
            'ompay', {'reference_number': tx.ompay_reference})
        self.assertEqual(found, tx)

    def test_a_payment_without_an_ompay_reference_is_still_found(self):
        tx = self._create_transaction('redirect', reference='ompay-old')
        self._update_transaction(tx, ompay_reference=False)
        self.assertEqual(tx._ompay_get_reference(), 'ompay-old')
        found = self.env['payment.transaction']._search_by_reference(
            'ompay', {'reference_number': 'ompay-old'})
        self.assertEqual(found, tx)

    def test_every_payment_gets_a_reference_of_its_own_for_ompay(self):
        first = self._create_transaction('redirect', reference='A')
        second = self._create_transaction('redirect', reference='B')
        self.assertRegex(first.ompay_reference, r'^A-[0-9a-f]{8}$')
        self.assertNotEqual(first.ompay_reference[2:], second.ompay_reference[2:])
        long = self._create_transaction('redirect', reference='X' * 120)
        self.assertEqual(len(long.ompay_reference), 89)

    # === Refunds === #

    def _paid_transaction(self):
        tx = self._create_transaction('redirect', provider_reference=self.transaction_id)
        return self._update_transaction(tx, state='done')

    def test_a_refund_is_sent_then_applied_by_the_processing_job(self):
        self._disable_process_patcher()
        source = self._paid_transaction()
        answer = {
            'refunded': True, 'refund_status': 'SUCCESSFUL', 'refund_transaction_id': 'R1',
            'refund_amount': 5.0, 'refundable_remaining': 10.75,
        }
        with patch.object(self.Transaction, '_send_api_request', autospec=True,
                          return_value=answer) as send:
            refund = source._refund(amount_to_refund=5.0)
        _tx, method, endpoint = send.call_args.args
        self.assertEqual((method, endpoint), ('POST', '/transactions/ompay-tx-1/refund'))
        self.assertEqual(send.call_args.kwargs['json'], {'amount': 5.0}, "OMPAY wants it positive")
        self.assertEqual(refund.state, 'draft', "the answer is queued, not applied on the spot")

        self._run_processing()
        refund.invalidate_recordset()
        self.assertEqual(refund.state, 'done')
        self.assertEqual(refund.provider_reference, 'R1')

    def test_a_declined_refund_shows_the_reason(self):
        self._disable_process_patcher()
        source = self._paid_transaction()
        answer = {
            'refunded': False, 'refund_status': 'FAILED',
            'error_message': "Not refundable on the day of purchase",
        }
        with patch.object(self.Transaction, '_send_api_request', autospec=True, return_value=answer):
            refund = source._refund(amount_to_refund=5.0)
        self._run_processing()
        refund.invalidate_recordset()
        self.assertEqual(refund.state, 'error')
        self.assertIn("Not refundable", refund.state_message)

    def test_a_refund_rejected_by_the_api_ends_in_error(self):
        source = self._paid_transaction()
        with patch.object(self.Transaction, '_send_api_request', autospec=True,
                          side_effect=ValidationError("The payment provider rejected the request.")):
            refund = source._refund(amount_to_refund=5.0)
        self.assertEqual(refund.state, 'error')

    # === Polling === #

    def _poll(self, answers):
        """Run the polling job with OMPAY's `answers` (by reference); return the references asked."""
        asked = []

        def fetch(tx):
            asked.append(tx.reference)
            answer = answers[tx.reference]
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                          side_effect=fetch):
            self._run_polling_job()
        return asked

    def test_the_polling_job_resolves_payments_the_customer_walked_away_from(self):
        self._disable_process_patcher()
        paid = self._create_transaction('redirect', reference='ompay-paid', provider_reference='T-paid')
        open_ = self._create_transaction('redirect', reference='ompay-open', provider_reference='T-open')
        in_review = self._update_transaction(
            self._create_transaction('redirect', reference='ompay-review', provider_reference='T-review'),
            state='pending')
        self._create_transaction('redirect', reference='ompay-never-sent')  # never reached OMPAY
        asked = self._poll({
            'ompay-paid': self._inquiry(paid, status='SUCCESSFUL'),
            'ompay-open': self._inquiry(open_, status='PROCESSING'),
            'ompay-review': self._inquiry(in_review, status='FAILED', outcome_unconfirmed=True),
        })

        self.assertCountEqual(asked, ['ompay-paid', 'ompay-open', 'ompay-review'])
        recorded = self.env['payment.data'].search([]).transaction_id
        self.assertEqual(
            recorded, paid | in_review,
            "a settled payment, and a held one that has not been given its note yet")
        self._run_processing()
        for tx in (paid, open_, in_review):
            tx.invalidate_recordset()
        self.assertEqual((paid.state, open_.state, in_review.state), ('done', 'draft', 'pending'))

    def test_the_polling_job_notes_a_held_payment_once(self):
        self._disable_process_patcher()
        tx = self._update_transaction(
            self._create_transaction('redirect', provider_reference='T-1'), state='pending')
        held = self._inquiry(tx, status='FAILED', outcome_unconfirmed=True)
        self._poll({tx.reference: held})
        self.assertEqual(len(self._recorded(tx)), 1)
        self._run_processing()
        tx.invalidate_recordset()
        self.assertIn("Do not charge the customer again", tx.state_message)

        self._poll({tx.reference: held})
        self.assertFalse(self._recorded(tx), "nothing new to say, nothing recorded")

    def test_a_pending_card_payment_without_an_ompay_identifier_is_asked_about_by_reference(self):
        """A card whose answer was lost: OMPAY may know it though Odoo never learnt its identifier."""
        self._disable_process_patcher()
        tx = self._update_transaction(
            self._create_transaction('direct', reference='ompay-lost'), state='pending')
        self.assertFalse(tx.provider_reference)
        asked = self._poll({'ompay-lost': self._inquiry(tx, status='SUCCESSFUL')})
        self.assertEqual(asked, ['ompay-lost'])
        self._run_processing()
        tx.invalidate_recordset()
        self.assertEqual((tx.state, tx.provider_reference), ('done', self.transaction_id))

    def test_the_polling_job_closes_a_payment_ompay_never_received(self):
        self._disable_process_patcher()
        tx = self._update_transaction(self._create_transaction('direct'), state='pending')
        not_found = ValidationError(const.ERROR_MESSAGES['TRANSACTION_NOT_FOUND'])
        self._poll({tx.reference: not_found})
        self.assertFalse(self._recorded(tx), "too recent to decide")
        self._age(tx, 1)
        self._poll({tx.reference: not_found})
        self._run_processing()
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'error')

    def test_the_polling_job_stops_asking_after_a_while(self):
        """A customer who walked away is forgotten after a week; a held payment much later."""
        self._disable_process_patcher()
        cases = [  # (name, state, days old, asked about)
            ('abandoned-6', 'draft', 6, True),
            ('abandoned-8', 'draft', 8, False),
            ('held-59', 'pending', 59, True),
            ('held-61', 'pending', 61, False),
        ]
        answers = {}
        for name, state, days, _asked in cases:
            tx = self._create_transaction('redirect', reference=name, provider_reference=f'T-{name}')
            self._update_transaction(tx, state=state)
            self._age(tx, days)
            answers[name] = self._inquiry(tx, status='PROCESSING')
        asked = self._poll(answers)
        self.assertCountEqual(asked, [name for name, _state, _days, wanted in cases if wanted])

    @mute_logger('odoo.addons.ompay_tp_plugin.models.payment_transaction')
    def test_one_unreachable_lookup_does_not_stop_the_sweep(self):
        self._disable_process_patcher()
        first = self._create_transaction('redirect', reference='ompay-first', provider_reference='T-1')
        second = self._create_transaction('redirect', reference='ompay-second', provider_reference='T-2')
        self._poll({
            'ompay-first': ValidationError("Could not establish the connection to the payment provider."),
            'ompay-second': self._inquiry(second, status='SUCCESSFUL'),
        })
        self._run_processing()
        for tx in (first, second):
            tx.invalidate_recordset()
        self.assertEqual((first.state, second.state), ('draft', 'done'))

    @mute_logger('odoo.addons.ompay_tp_plugin.models.payment_transaction')
    def test_an_answer_that_cannot_be_read_does_not_stop_the_sweep_either(self):
        """Not every failure is a `ValidationError`: a reply that is not JSON, say."""
        self._disable_process_patcher()
        first = self._create_transaction('redirect', reference='ompay-first', provider_reference='T-1')
        second = self._create_transaction('redirect', reference='ompay-second', provider_reference='T-2')
        self._poll({
            'ompay-first': ValueError("Expecting value: line 1 column 1 (char 0)"),
            'ompay-second': self._inquiry(second, status='SUCCESSFUL'),
        })
        self._run_processing()
        for tx in (first, second):
            tx.invalidate_recordset()
        self.assertEqual((first.state, second.state), ('draft', 'done'))
