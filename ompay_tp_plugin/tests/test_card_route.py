from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.ompay_tp_plugin.tests.common import OmpayCommon

REFUSAL = "can no longer be submitted"
OTP = {'redirect_url': 'https://pay.example/otp'}


@tagged('post_install', '-at_install')
class TestCardRoute(OmpayCommon):

    def test_the_checkout_that_created_a_payment_can_pay_it_by_card(self):
        tx = self._start_checkout()
        with self._patch_create(return_value=OTP) as create:
            self.assertEqual(self._submit_card(tx), OTP)
        create.assert_called_once()

    @mute_logger('odoo.http')
    def test_refusals(self):
        other = self._create_transaction('direct')
        self._start_checkout()
        with self._patch_create(return_value=OTP) as create:
            refusals = {
                self._refusal_of(reference)
                for reference in (other.reference, 'no-such-reference', 42)
            }
        create.assert_not_called()
        self.assertEqual(len(refusals), 1)
        self.assertIn(REFUSAL, refusals.pop())

    @mute_logger('odoo.http')
    def test_submitted_payment_is_refused(self):
        tx = self._start_checkout()
        tx.provider_reference = 'ompay-tx-1'  # Waiting on the 3-D Secure page.
        with self._patch_create(return_value=OTP) as create:
            self.assertIn(REFUSAL, self._refusal_of(tx.reference))
        create.assert_not_called()

    def test_request_log(self):
        payload = {'reference_number': 'REF', 'card': self._card(holder_name="Test O'Holder")}
        with self.assertLogs('odoo.addons.payment.models.payment_provider', level='INFO') as logs:
            self.provider._log_request('POST', 'https://api.example', payload, reference='REF')
        logged = '\n'.join(logs.output)
        self.assertIn('REF', logged)
        self.assertNotIn("O'Holder", logged)
        self.assertNotIn('4111111111111111', logged)
