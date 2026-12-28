import json

import requests

from odoo.addons.payment.tests.common import PaymentCommon


def fake_response(payload, status=200):
    """A `requests` response carrying `payload` as JSON, the way OMPAY answers."""
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    return response


class OmpayCommon(PaymentCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.currency_omr = cls._enable_currency('OMR')
        cls.ompay = cls._prepare_provider('ompay', update_values={
            'ompay_api_key': 'test-key',
            'ompay_api_secret': 'test-secret',
        })
        cls.provider = cls.ompay
        cls.payment_method = cls.ompay._get_pm_from_code('card')
        cls.payment_method_id = cls.payment_method.id
        cls.payment_method_code = cls.payment_method.code
        cls.currency = cls.currency_omr
        cls.amount = 15.75          # three decimals, like every Omani amount
        cls.transaction_id = 'ompay-tx-1'

    def _inquiry(self, tx, **overrides):
        """What `POST /inquiry` answers for `tx` once it has been paid."""
        return dict({
            'transaction_id': self.transaction_id,
            'reference_number': tx.ompay_reference,
            'status': 'SUCCESSFUL',
            'amount': 15.75,
            'currency': 'OMR',
        }, **overrides)

    def _card(self, **overrides):
        """A card as the browser sends it, before the server has looked at it."""
        return dict({
            'number': '4111111111111111', 'exp_month': '12', 'exp_year': '2030',
            'cvv': '123', 'holder_name': "Sara",
        }, **overrides)

    def _run_polling_job(self):
        """Run the polling job the way Odoo does, through its scheduled action.

        The job saves its progress as it goes, which a test is not allowed to do on its own.
        """
        self._run_cron_job('ompay_tp_plugin.cron_poll_pending_transactions')

    def _age(self, tx, days):
        """Make `tx` look `days` old (the creation date is not something the ORM lets us set)."""
        self.env.cr.execute(
            "UPDATE payment_transaction SET create_date = now() at time zone 'UTC'"
            " - %s * interval '1 day' WHERE id = %s", (days, tx.id))
        tx.invalidate_recordset(['create_date'])
        return tx
