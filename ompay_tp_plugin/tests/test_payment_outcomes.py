import json
from unittest.mock import patch
from urllib.parse import urlencode

import requests

from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.ompay_tp_plugin import const
from odoo.addons.ompay_tp_plugin.tests.common import OmpayCommon

OMPAY_REQUEST = 'odoo.addons.payment.models.payment_provider.requests.request'
QUIET = (
    'odoo.addons.payment.models.payment_provider',
    'odoo.addons.ompay_tp_plugin.models.payment_transaction',
    'odoo.http',
)


@tagged('post_install', '-at_install')
class TestPaymentOutcomes(OmpayCommon):

    def _inquiry(self, tx, **values):
        """What OMPAY's inquiry answers for `tx` once it has been paid."""
        return {
            'transaction_id': 'ompay-tx-1', 'reference_number': tx.ompay_reference,
            'status': 'SUCCESSFUL', 'amount': '15.750', 'currency': 'OMR', **values,
        }

    def _answer(self, payload, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(payload).encode()
        return response

    def _age(self, tx, days):
        tx.flush_recordset()
        self.env.cr.execute(
            "UPDATE payment_transaction SET create_date = create_date - %s * interval '1 day'"
            " WHERE id = %s", (days, tx.id))
        tx.invalidate_recordset(['create_date'])

    # === A card whose answer is lost === #

    @mute_logger(*QUIET)
    def test_a_lost_answer_is_settled_by_asking_ompay(self):
        tx = self._start_checkout()
        answers = [
            requests.exceptions.Timeout(),
            self._answer({'success': True, 'data': self._inquiry(tx)}),
        ]
        with patch(OMPAY_REQUEST, side_effect=answers):
            self.assertEqual(self._submit_card(tx), {'redirect_url': '/payment/status'})
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'done')

    @mute_logger(*QUIET)
    def test_a_lost_answer_that_cannot_be_checked_stays_pending(self):
        tx = self._start_checkout()
        with patch(OMPAY_REQUEST, side_effect=requests.exceptions.Timeout()):
            self.assertEqual(self._submit_card(tx), {'redirect_url': '/payment/status'})
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'pending')

    @mute_logger(*QUIET)
    def test_a_card_ompay_never_received_can_be_tried_again(self):
        tx = self._start_checkout()
        answers = [
            requests.exceptions.ConnectionError(),
            self._answer({'success': False, 'error': 'TRANSACTION_NOT_FOUND'}, 404),
        ]
        with patch(OMPAY_REQUEST, side_effect=answers):
            self.assertIn("Could not establish the connection", self._refusal_of(tx.reference))
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'draft')

    @mute_logger(*QUIET)
    def test_a_rejected_api_key_is_an_error_not_a_pending_payment(self):
        tx = self._start_checkout()
        rejected = {'success': False, 'error': 'INVALID_CREDENTIALS'}
        answers = [self._answer(rejected, 401), self._answer(rejected, 401)]
        with patch(OMPAY_REQUEST, side_effect=answers):
            self.assertIn("rejected the API key", self._refusal_of(tx.reference))
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'draft')

    def test_the_cardholders_address_is_the_one_the_server_sees(self):
        tx = self._start_checkout()
        with self._patch_create(return_value={'redirect_url': 'https://pay.example/otp'}) as create:
            self._submit_card(tx, browser={'ip': '6.6.6.6', 'userAgent': 'UA'})
        self.assertEqual(create.call_args.kwargs['browser'], {'ip': '127.0.0.1', 'userAgent': 'UA'})

    # === The reference OMPAY knows a payment by === #

    def test_every_payment_gets_a_reference_of_its_own_for_ompay(self):
        first = self._create_transaction('direct', reference='A')
        second = self._create_transaction('direct', reference='B')
        self.assertRegex(first.ompay_reference, r'^A-[0-9a-f]{8}$')
        self.assertNotEqual(first.ompay_reference[2:], second.ompay_reference[2:])
        long = self._create_transaction('direct', reference='X' * 120)
        self.assertEqual(len(long.ompay_reference), 89)

    @mute_logger(*QUIET)
    def test_a_payment_sent_twice_is_recognised_as_the_same_one(self):
        tx = self._start_checkout()
        answers = [
            self._answer({'success': False, 'error': 'DUPLICATE_ENTRY'}, 409),
            self._answer({'success': True, 'data': self._inquiry(tx)}),
        ]
        with patch(OMPAY_REQUEST, side_effect=answers) as ompay:
            self.assertEqual(self._submit_card(tx), {'redirect_url': '/payment/status'})
        sent = [call.kwargs['json']['reference_number'] for call in ompay.call_args_list]
        self.assertEqual(sent, [tx.ompay_reference, tx.ompay_reference])
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'done')

    @mute_logger(*QUIET)
    def test_the_return_from_ompay_finds_the_payment_by_ompays_reference(self):
        tx = self._create_transaction('redirect', provider_reference='ompay-tx-1')
        query = urlencode({'reference_number': tx.ompay_reference})
        answer = self._answer({'success': True, 'data': self._inquiry(tx)})
        with patch(OMPAY_REQUEST, return_value=answer):
            self.url_open(
                self._build_url(f'/payment/ompay/return?{query}'), allow_redirects=False)
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'done')

    def test_a_payment_made_before_the_upgrade_is_still_found(self):
        tx = self._create_transaction('redirect', reference='OLD')
        tx.ompay_reference = False
        self.assertEqual(tx._ompay_get_reference(), 'OLD')
        found = self.env['payment.transaction']._search_by_reference(
            'ompay', {'reference_number': 'OLD'})
        self.assertEqual(found, tx)

    # === A payment OMPAY never received === #

    @mute_logger(*QUIET)
    def test_polling_closes_a_payment_ompay_never_received(self):
        tx = self._create_transaction('direct')
        tx._set_pending()
        not_found = ValidationError(const.ERROR_MESSAGES['TRANSACTION_NOT_FOUND'])
        with (
            patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                         side_effect=not_found),
            patch.object(self.env.cr, 'commit'),
        ):
            self.env['payment.transaction']._cron_ompay_poll_pending_transactions()
            self.assertEqual(tx.state, 'pending')  # Too recent to decide.
            self._age(tx, 1)
            self.env['payment.transaction']._cron_ompay_poll_pending_transactions()
        self.assertEqual(tx.state, 'error')

    # === A failure OMPAY has not confirmed === #

    def test_an_unconfirmed_failure_stays_pending_with_a_note(self):
        tx = self._create_transaction('direct', provider_reference='ompay-tx-1')
        tx._process('ompay', self._inquiry(tx, status='PROCESSING'))
        tx._process('ompay', self._inquiry(tx, status='FAILED', outcome_unconfirmed=True))
        self.assertEqual(tx.state, 'pending')
        self.assertIn("Do not charge the customer again", tx.state_message)

    def test_a_confirmed_failure_is_final(self):
        tx = self._create_transaction('direct', provider_reference='ompay-tx-1')
        tx._process('ompay', self._inquiry(tx, status='FAILED'))
        self.assertEqual(tx.state, 'error')

    # === The amount === #

    def test_amount_data(self):
        for missing in ('amount', 'currency'):
            with self.subTest(missing=missing):
                tx = self._create_transaction(
                    'direct', reference=missing, provider_reference='ompay-tx-1')
                tx._process('ompay', self._inquiry(tx, **{missing: None}))
                self.assertEqual(tx.state, 'error')

    def test_amount_mismatch(self):
        tx = self._create_transaction('direct', provider_reference='ompay-tx-1')
        tx._process('ompay', self._inquiry(tx, amount='1.000'))
        self.assertEqual(tx.state, 'error')

    def test_a_payment_still_in_progress_needs_no_amount(self):
        tx = self._create_transaction('direct', provider_reference='ompay-tx-1')
        tx._process('ompay', self._inquiry(tx, status='PROCESSING', amount=None, currency=None))
        self.assertEqual(tx.state, 'pending')

    # === The polling job === #

    def test_the_polling_job_follows_every_payment_that_can_still_change(self):
        lost = self._create_transaction('direct', reference='LOST')  # No OMPAY identifier.
        lost._set_pending()
        reviewed = self._create_transaction(
            'direct', reference='REVIEWED', provider_reference='ompay-tx-2')
        reviewed._set_pending()
        self._age(reviewed, 30)
        unsent = self._create_transaction('direct', reference='UNSENT')
        with (
            patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                         side_effect=self._inquiry),
            patch.object(self.env.cr, 'commit'),
        ):
            self.env['payment.transaction']._cron_ompay_poll_pending_transactions()
        self.assertEqual((lost.state, reviewed.state, unsent.state), ('done', 'done', 'draft'))
