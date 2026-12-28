from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged

from odoo.addons.payment.const import SENSITIVE_KEYS
from odoo.addons.ompay_tp_plugin import const
from odoo.addons.ompay_tp_plugin.tests.common import OmpayCommon, fake_response


@tagged('post_install', '-at_install')
class TestPaymentProvider(OmpayCommon):

    def test_the_live_switch_picks_sandbox_or_production(self):
        self.provider.is_live = False
        self.assertEqual(
            self.provider._build_request_url('/transactions/inquiry'),
            'https://api.sandbox.truepay.ompay.om/api/v1/transactions/inquiry',
        )
        self.provider.is_live = True
        self.assertEqual(
            self.provider._build_request_url('/transactions/inquiry'),
            'https://api.truepay.ompay.om/api/v1/transactions/inquiry',
        )

    def test_headers_carry_the_key_pair(self):
        headers = self.provider._build_request_headers('POST', '/transactions/inquiry', {})
        self.assertEqual(headers['OMPAY-API-Key'], 'test-key')
        self.assertEqual(headers['OMPAY-API-Secret'], 'test-secret')

    def test_installation_leaves_a_ready_provider(self):
        self.assertEqual(self.provider.ompay_flow, 'bank_hosted')
        self.assertTrue(self.payment_method.active, "the card method is switched on at install")
        self.assertEqual(self.payment_method.support_refund, 'partial')
        self.assertEqual(self.provider.support_refund, 'partial')

    def test_ompay_is_not_published_without_its_credentials(self):
        """Odoo only asks for them on a live provider, but a published one with none fails at checkout."""
        for missing in ({'ompay_api_key': False}, {'ompay_api_secret': False}):
            with self.subTest(missing=missing):
                self.provider.write(dict(missing, is_published=False))
                with self.assertRaises(ValidationError):
                    self.provider.is_published = True
                self.provider.write({'ompay_api_key': 'test-key', 'ompay_api_secret': 'test-secret'})
        self.provider.is_published = True
        with self.assertRaises(ValidationError):
            self.provider.ompay_api_key = False

    def test_merchant_hosted_needs_the_pci_acknowledgement(self):
        with self.assertRaises(ValidationError):
            self.provider.ompay_flow = 'merchant_hosted'
        self.provider.write({'ompay_flow': 'merchant_hosted', 'ompay_pci_ack': True})
        self.assertEqual(self.provider.ompay_flow, 'merchant_hosted')

    def test_omr_amounts_keep_three_decimals(self):
        self.assertEqual(self.provider._ompay_round_amount(15.7549, 'OMR'), 15.755)
        self.assertEqual(self.provider._ompay_round_amount(15.7549, 'USD'), 15.75)

    def test_the_response_envelope_is_unwrapped(self):
        content = self.provider._parse_response_content(
            fake_response({'success': True, 'data': {'transaction_id': 'T1'}}))
        self.assertEqual(content, {'transaction_id': 'T1'})

    def test_errors_tell_the_merchant_what_to_do(self):
        message = self.provider._parse_response_error(fake_response({
            'success': False, 'error': 'INVALID_CREDENTIALS', 'message': "Bad key",
            'requestId': 'req-9',
        }, 401))
        self.assertIn("rejected the API key", message)
        self.assertIn("Bad key", message)
        self.assertIn("req-9", message)

        message = self.provider._parse_response_error(fake_response({
            'success': False, 'error': 'VALIDATION_ERROR', 'message': "Invalid request",
            'details': [{'field': 'amount', 'message': "must be positive"}],
        }, 400))
        self.assertIn("amount: must be positive", message)

        message = self.provider._parse_response_error(fake_response({
            'success': False, 'data': {'error_message': "Refund not allowed on the purchase day"},
        }, 422))
        self.assertIn("Refund not allowed on the purchase day", message)

    def test_request_log(self):
        self.assertLessEqual({'card', 'number', 'cvv', 'exp_month', 'exp_year'}, SENSITIVE_KEYS)
        payload = {'amount': 1.0, 'card': {'number': '4111111111111111', 'cvv': '987'}}
        with (
            patch('requests.request', return_value=fake_response({'success': True, 'data': {}})),
            self.assertLogs('odoo.addons.payment.models.payment_provider', level='INFO') as logs,
        ):
            self.provider._send_api_request(
                'POST', '/transactions/merchant-hosted', json=payload, reference='R-1')
        output = '\n'.join(logs.output)
        self.assertIn('R-1', output, "the request is logged")
        self.assertNotIn('4111111111111111', output)
        self.assertNotIn("'987'", output)

    def test_request_log_redaction(self):
        card = {
            'number': '4111111111111111', 'cvv': '987', 'exp_month': '12', 'exp_year': '2030',
            'holder_name': "Sa'id Al-Balushi",
        }
        with (
            patch('requests.request',
                  return_value=fake_response({'success': True, 'data': {}})) as request,
            self.assertLogs('odoo.addons.payment.models.payment_provider', level='INFO') as logs,
        ):
            self.provider._send_api_request(
                'POST', '/transactions/merchant-hosted',
                json={'amount': 1.0, 'card': card, 'browser': {'userAgent': 'UA'}}, reference='R-2')
        output = '\n'.join(logs.output)
        self.assertIn('[REDACTED]', output)
        self.assertIn('UA', output, "what is not secret is still logged")
        for secret in ('4111111111111111', '987', "Sa'id", "Balushi"):
            self.assertNotIn(secret, output)
        self.assertEqual(
            request.call_args.kwargs['json']['card'], card, "only the log is redacted, not the call")

    def test_a_copy_of_a_merchant_hosted_provider_starts_bank_hosted(self):
        """Odoo copies the providers when it creates a company: the copy must be valid as it is."""
        self.provider.write({'ompay_flow': 'merchant_hosted', 'ompay_pci_ack': True})
        copy = self.provider.copy({'name': "OMPAY (copy)"})
        self.assertEqual(copy.ompay_flow, 'bank_hosted')
        self.assertFalse(copy.ompay_pci_ack)

    def test_not_found_has_its_own_message(self):
        """The Merchant Hosted route recognises it in the error text to tell "never received"."""
        message = self.provider._parse_response_error(fake_response({
            'success': False, 'error': 'TRANSACTION_NOT_FOUND', 'message': "Unknown id/reference",
        }, 404))
        self.assertIn(const.ERROR_MESSAGES['TRANSACTION_NOT_FOUND'], message)

    def test_the_card_form_is_shown_for_merchant_hosted_only(self):
        """The checkout script reads the presence of this element as "Merchant Hosted"."""
        def render():
            return str(self.env['ir.qweb']._render('ompay_tp_plugin.inline_form', {
                'provider_sudo': self.provider, 'provider_id': self.provider.id,
            })).strip()

        self.assertFalse(render(), "Bank Hosted collects nothing here")
        self.provider.write({'ompay_flow': 'merchant_hosted', 'ompay_pci_ack': True})
        html = render()
        self.assertIn(f'id="o_ompay_inline_form_{self.provider.id}"', html)
        for field in ('number', 'holder', 'expiry', 'cvv'):
            self.assertIn(f'id="o_ompay_card_{field}_{self.provider.id}"', html)
        self.assertNotIn(' name=', html, "nothing in it can be submitted with the page")

    def test_the_bank_hosted_form_goes_to_the_payment_page(self):
        html = str(self.env['ir.qweb']._render(
            'ompay_tp_plugin.redirect_form', {'api_url': 'https://pay.example/T1'}))
        self.assertIn('action="https://pay.example/T1"', html)
