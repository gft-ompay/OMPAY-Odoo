from unittest.mock import patch

from odoo.addons.payment.tests.http_common import PaymentHttpCommon

CARD_ROUTE = '/payment/ompay/merchant_hosted'


class OmpayCommon(PaymentHttpCommon):
    """A published Merchant Hosted provider, and a browser that checks out with it.

    OMPAY itself is never called: the tests stand in for its answers.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = cls._prepare_provider('ompay', update_values={
            'ompay_api_key': 'test-key',
            'ompay_api_secret': 'test-secret',
            'ompay_flow': 'merchant_hosted',
            'ompay_pci_ack': True,
            'is_published': True,
        })
        cls.payment_method = cls.env.ref('payment.payment_method_card')
        cls.payment_method_id = cls.payment_method.id
        cls.payment_method_code = cls.payment_method.code
        cls.currency = cls._enable_currency('OMR')
        cls.amount = 15.75  # Three decimals, like every Omani amount.
        cls.Transaction = cls.env.registry['payment.transaction']

    def _card(self, **values):
        return {
            'number': '4111111111111111', 'exp_month': '12', 'exp_year': '2030', 'cvv': '123',
            'holder_name': "Test Holder", **values,
        }

    def _start_checkout(self):
        """Create a transaction the way the payment form does, in this browser's session."""
        values = self._prepare_transaction_values(self.payment_method_id, None, 'direct')
        return self._get_tx(self._portal_transaction(**values)['reference'])

    def _submit_card(self, tx, **params):
        """Send a card for `tx` the way the checkout script does, and return the route's result."""
        return self.make_jsonrpc_request(
            self._build_url(CARD_ROUTE), {'reference': tx.reference, 'card': self._card(), **params})

    def _refusal_of(self, reference):
        """Send a card and return the message of the error the route answers with."""
        answer = self.url_open(self._build_url(CARD_ROUTE), json={
            'id': 0, 'jsonrpc': '2.0', 'method': 'call',
            'params': {'reference': reference, 'card': self._card()},
        }).json()
        self.assertIn('error', answer, "the card should have been refused")
        return answer['error']['data']['message']

    def _patch_create(self, **kwargs):
        """Stand in for OMPAY's answer to the card."""
        return patch.object(self.Transaction, '_ompay_create_payment', autospec=True, **kwargs)
