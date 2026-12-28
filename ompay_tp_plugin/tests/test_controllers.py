from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.payment.tests.http_common import PaymentHttpCommon
from odoo.addons.ompay_tp_plugin.controllers.main import OMPayController
from odoo.addons.ompay_tp_plugin.tests.common import OmpayCommon

CARD_ROUTE = '/payment/ompay/merchant_hosted'
REFUSAL = "This payment can no longer be submitted"


@tagged('post_install', '-at_install')
class TestControllers(PaymentHttpCommon, OmpayCommon):

    @property
    def Transaction(self):
        return self.env.registry['payment.transaction']

    def _return_url(self, tx, **extra):
        query = '&'.join(f'{k}={v}' for k, v in dict(
            transaction_id=self.transaction_id, reference_number=tx.ompay_reference, **extra).items())
        return f"{self._build_url('/payment/ompay/return')}?{query}"

    # === Return from the OMPAY page === #

    def test_a_return_for_an_unknown_payment_goes_to_the_status_page(self):
        response = self.url_open(
            f"{self._build_url('/payment/ompay/return')}?reference_number=nobody&transaction_id=x",
            allow_redirects=False)
        self.assertIn('/payment/status', response.headers['Location'])

    def test_the_return_records_what_ompay_says_not_what_the_url_says(self):
        self._disable_process_patcher()
        tx = self._create_transaction('redirect', provider_reference=self.transaction_id)
        declined = self._inquiry(tx, status='FAILED', error_message="Declined")
        with patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                          return_value=declined):
            # The customer edits the address bar to claim success.
            response = self.url_open(self._return_url(tx, status='SUCCESSFUL'), allow_redirects=False)
        self.assertIn('/payment/status', response.headers['Location'])
        self._run_processing()
        tx.invalidate_recordset()
        self.assertEqual(tx.state, 'error')

    @mute_logger('odoo.addons.ompay_tp_plugin.controllers.main')
    def test_a_return_when_ompay_is_unreachable_leaves_the_payment_for_the_polling_job(self):
        tx = self._create_transaction('redirect', provider_reference=self.transaction_id)
        with patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                          side_effect=ValidationError("unreachable")):
            response = self.url_open(self._return_url(tx), allow_redirects=False)
        self.assertIn('/payment/status', response.headers['Location'])
        self.assertFalse(self.env['payment.data'].search([('transaction_id', '=', tx.id)]))

    def test_a_return_for_a_finished_payment_or_a_refund_costs_no_request_to_ompay(self):
        paid = self._update_transaction(
            self._create_transaction('redirect', reference='ompay-done',
                                     provider_reference=self.transaction_id), state='done')
        refund = self._update_transaction(
            self._create_transaction('redirect', reference='ompay-refund', operation='refund',
                                     amount=-5.0, source_transaction_id=paid.id,
                                     provider_reference=self.transaction_id), state='pending')
        reversed_ = self._update_transaction(
            self._create_transaction('redirect', reference='ompay-void',
                                     provider_reference=self.transaction_id), state='cancel')
        for tx in (paid, refund, reversed_):
            with self.subTest(reference=tx.reference):
                # (Answering like OMPAY, so that a call that does happen fails the test cleanly.)
                with patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                                  return_value=self._inquiry(tx, status='SUCCESSFUL')) as fetch:
                    response = self.url_open(self._return_url(tx), allow_redirects=False)
                self.assertIn('/payment/status', response.headers['Location'])
                fetch.assert_not_called()
                self.assertFalse(self.env['payment.data'].search([('transaction_id', '=', tx.id)]))

    def test_a_return_for_a_payment_ompay_gave_no_identifier_costs_no_request(self):
        tx = self._create_transaction('redirect')
        with patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                          return_value=self._inquiry(tx)) as fetch:
            self.url_open(self._return_url(tx), allow_redirects=False)
        fetch.assert_not_called()

    def test_a_return_that_changes_nothing_is_not_recorded(self):
        """The customer reloading the page while OMPAY is still working adds nothing to process."""
        tx = self._update_transaction(
            self._create_transaction('redirect', provider_reference=self.transaction_id),
            state='pending')
        with patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                          return_value=self._inquiry(tx, status='PROCESSING')):
            self.url_open(self._return_url(tx), allow_redirects=False)
        self.assertFalse(self.env['payment.data'].search([('transaction_id', '=', tx.id)]))

    # === Card form on the shop (Merchant Hosted) === #

    def _merchant_hosted(self):
        self.provider.write({'ompay_flow': 'merchant_hosted', 'ompay_pci_ack': True})

    def _start_checkout(self, flow='direct'):
        """Create a transaction the way the payment form does, in this browser's session."""
        self.provider.is_published = True  # An anonymous visitor only sees published providers.
        values = self._prepare_transaction_values(self.payment_method_id, None, flow)
        processing_values = self._portal_transaction(**values)
        return self.env['payment.transaction'].search(
            [('reference', '=', processing_values['reference'])])

    def _forbid_card_submission(self):
        """Stand in for OMPAY in a test where no card may be sent.

        The stand-in answers like OMPAY would, so a card that does get through makes the test fail
        on `assert_not_called()`; an unconfigured mock would answer with something the route chokes
        on, and the test would hang instead of failing.
        """
        return patch.object(
            self.Transaction, '_ompay_create_payment', autospec=True,
            return_value={'transaction_id': 'T-forbidden', 'status': 'PROCESSING',
                          'redirect_url': 'https://pay.example/forbidden'})

    def _submit_card(self, tx, **params):
        """Send a card for `tx` the way the checkout script does; return the route's result."""
        return self.make_jsonrpc_request(
            CARD_ROUTE, dict({'reference': tx.reference, 'card': self._card()}, **params))

    def _refusal_of(self, reference, **params):
        """Send a card and return the message of the error the route answers with.

        (`make_jsonrpc_request` only keeps the name of the exception, not what it says.)
        """
        params.setdefault('card', self._card())
        response = self.opener.post(self._build_url(CARD_ROUTE), json={
            'id': 0, 'jsonrpc': '2.0', 'method': 'call',
            'params': dict(params, reference=reference),
        }, timeout=12)
        answer = response.json()
        self.assertIn('error', answer, "the card should have been refused")
        return answer['error']['data']['message']

    def test_merchant_hosted_sends_a_clean_card_and_the_cardholder_ip(self):
        self._merchant_hosted()
        tx = self._start_checkout()
        otp = {
            'transaction_id': self.transaction_id, 'status': 'PROCESSING',
            'otp_required': True, 'redirect_url': 'https://pay.example/otp',
        }
        with patch.object(self.Transaction, '_ompay_create_payment', autospec=True,
                          return_value=otp) as create:
            result = self._submit_card(
                tx,
                card={
                    'number': '4111 1111-1111 1111', 'exp_month': '12', 'exp_year': '2030',
                    'cvv': '12a3', 'holder_name': ' Sara ', 'unexpected': 'dropped',
                },
                browser={'ip': '6.6.6.6', 'userAgent': 'UA', 'unexpected': 'dropped'},
            )
        self.assertEqual(result, {'redirect_url': 'https://pay.example/otp'})
        self.assertEqual(create.call_args.kwargs['card'], {
            'number': '4111111111111111', 'exp_month': '12', 'exp_year': '2030',
            'cvv': '123', 'holder_name': 'Sara',
        })
        self.assertEqual(
            create.call_args.kwargs['browser'], {'ip': '127.0.0.1', 'userAgent': 'UA'},
            "the cardholder's address comes from the server, not from the browser's claim")
        self.assertEqual(
            self.env['payment.data'].search([('transaction_id', '=', tx.id)]).payload, otp,
            "OMPAY's answer is queued for the processing job")

    def test_a_card_with_no_3d_secure_page_ends_on_the_status_page(self):
        self._merchant_hosted()
        tx = self._start_checkout()
        created = {'transaction_id': self.transaction_id, 'status': 'SUCCESSFUL'}
        confirmed = self._inquiry(tx)
        with (
            patch.object(self.Transaction, '_ompay_create_payment', autospec=True,
                         return_value=created),
            patch.object(self.Transaction, '_ompay_fetch_payment_data', autospec=True,
                         return_value=confirmed),
        ):
            result = self._submit_card(tx)
        self.assertEqual(result, {'redirect_url': '/payment/status'})
        self.assertEqual(
            self.env['payment.data'].search([('transaction_id', '=', tx.id)]).payload, confirmed)

    @mute_logger('odoo.http')
    def test_refusals(self):
        self._merchant_hosted()
        stranger_tx = self._create_transaction('direct')  # not created by this browser's checkout
        mine = self._start_checkout()
        with self._forbid_card_submission() as create:
            messages = {
                reference: self._refusal_of(reference)
                for reference in (stranger_tx.reference, 'no-such-reference', mine.reference + '-x', 42)
            }
        create.assert_not_called()
        self.assertEqual(
            set(messages.values()), {messages['no-such-reference']},)
        self.assertIn(REFUSAL, messages['no-such-reference'])

    @mute_logger('odoo.http')
    def test_only_the_latest_checkout_of_a_browser_can_send_a_card(self):
        self._merchant_hosted()
        first, second = self._start_checkout(), self._start_checkout()
        with self._forbid_card_submission() as create:
            self.assertIn(REFUSAL, self._refusal_of(first.reference))
        create.assert_not_called()
        with patch.object(self.Transaction, '_ompay_create_payment', autospec=True,
                          return_value={'redirect_url': 'https://pay.example/otp'}):
            self.assertEqual(
                self._submit_card(second), {'redirect_url': 'https://pay.example/otp'})

    @mute_logger('odoo.http')
    def test_merchant_hosted_is_refused_while_bank_hosted_is_selected(self):
        tx = self._start_checkout()  # the provider is Bank Hosted
        with self._forbid_card_submission() as create:
            message = self._refusal_of(tx.reference)
        create.assert_not_called()
        self.assertIn(REFUSAL, message)

    @mute_logger('odoo.http')
    def test_a_payment_already_submitted_is_refused(self):
        self._merchant_hosted()
        tx = self._start_checkout()
        for changes in ({'state': 'pending'}, {'provider_reference': self.transaction_id}):
            with self.subTest(changes=changes):
                self._update_transaction(tx, **changes)
                with self._forbid_card_submission() as create:
                    message = self._refusal_of(tx.reference)
                create.assert_not_called()
                self.assertIn(REFUSAL, message)
                self._update_transaction(tx, state='draft', provider_reference=False)

    @mute_logger('odoo.http')
    def test_a_payment_whose_answer_is_waiting_to_be_processed_is_refused(self):
        """Until the processing job has run the transaction is still draft: the queue shows it."""
        self._merchant_hosted()
        tx = self._start_checkout()
        tx._record(self._inquiry(tx, status='PROCESSING'))
        with self._forbid_card_submission() as create:
            self.assertIn(REFUSAL, self._refusal_of(tx.reference))
        create.assert_not_called()

    @mute_logger('odoo.http')
    def test_an_archived_provider_takes_no_more_cards(self):
        self._merchant_hosted()
        tx = self._start_checkout()
        self.provider.active = False
        with self._forbid_card_submission() as create:
            self._refusal_of(tx.reference)
        create.assert_not_called()

    @mute_logger('odoo.http')
    def test_an_incomplete_card_is_refused_before_anything_is_sent(self):
        self._merchant_hosted()
        tx = self._start_checkout()
        for card in (
            {}, None, 'not a card', self._card(cvv=''), self._card(number='4111'),
            self._card(exp_month='13'), self._card(exp_year='x'), self._card(number='４１１１１１１１１１１１１１１１'),
        ):
            with self.subTest(card=card):
                with self._forbid_card_submission() as create:
                    message = self._refusal_of(tx.reference, card=card)
                create.assert_not_called()
                self.assertIn("full card number", message)
        self.assertEqual(tx.state, 'draft', "the customer can correct the card and try again")

    def test_the_card_is_cleaned_before_it_is_forwarded(self):
        clean = OMPayController._sanitize_card
        arabic = '٤١١١ ١١١١ ١١١١ ١١١١'  # Eastern Arabic-Indic digits
        persian = '۱۲'                    # Extended Arabic-Indic digits
        self.assertEqual(
            clean({'number': arabic, 'exp_month': persian, 'exp_year': '٢٠٣٠', 'cvv': '١٢٣'}),
            {'number': '4111111111111111', 'exp_month': '12', 'exp_year': '2030', 'cvv': '123'})
        self.assertEqual(clean(self._card(exp_month='3'))['exp_month'], '03')
        # Digits of other scripts and symbols are not digits to OMPAY.
        self.assertNotIn('number', clean(self._card(number='４１１１１１１１１１１１１１１１')))
        self.assertNotIn('cvv', clean(self._card(cvv='²³¹')))
        # Too long, wrong type, control characters.
        self.assertNotIn('number', clean(self._card(number='1' * 20)))
        self.assertEqual(clean(self._card(holder_name='A' * 200))['holder_name'], 'A' * 60)
        self.assertEqual(clean(self._card(holder_name='Sa\x00ra\n'))['holder_name'], 'Sara')
        self.assertNotIn('holder_name', clean(self._card(holder_name='   ')))
        self.assertEqual(clean(['not', 'a', 'dict']), {})

    def test_only_the_browser_data_the_checkout_script_collects_is_forwarded(self):
        with self.subTest("whitelist"):
            clean = OMPayController._sanitize_browser
            sent = {
                'userAgent': 'UA', 'language': 'ar-OM', 'colorDepth': 24, 'tz': '-240',
                'javaEnabled': False, 'javascriptEnabled': True,
                'ip': '6.6.6.6', 'extra': 'dropped', 'screenWidth': {'nested': 'dropped'},
            }
            self.assertEqual(clean(sent), {
                'userAgent': 'UA', 'language': 'ar-OM', 'colorDepth': '24', 'tz': '-240',
                'javaEnabled': False, 'javascriptEnabled': True,
            })
        with self.subTest("long values and wrong types"):
            self.assertEqual(len(clean({'userAgent': 'x' * 5000})['userAgent']), 512)
            self.assertEqual(clean({'javaEnabled': 'yes'}), {})
            self.assertEqual(clean(None), {})
