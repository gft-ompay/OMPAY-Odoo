/** OMPAY payment form handling. */

import { patch } from '@web/core/utils/patch';
import { rpc, RPCError } from '@web/core/network/rpc';
import { _t } from '@web/core/l10n/translation';

import { PaymentForm } from '@payment/interactions/payment_form';

patch(PaymentForm.prototype, {

    // #=== DOM MANIPULATION ===#

    /** Switch to the direct flow when OMPAY is configured for Merchant Hosted. */
    async _prepareInlineForm(providerId, providerCode, paymentOptionId, paymentMethodCode, flow) {
        if (providerCode !== 'ompay') {
            await super._prepareInlineForm(...arguments);
            return;
        }
        if (flow === 'token') {
            return;
        }

        const inlineForm = document.getElementById(`o_ompay_inline_form_${providerId}`);
        if (!inlineForm) {
            return;
        }

        this._ompayBindInputFormatting(providerId);
        this._setPaymentFlow('direct');
    },

    /** Format the card number and expiry as the customer types. */
    _ompayBindInputFormatting(providerId) {
        const numberInput = document.getElementById(`o_ompay_card_number_${providerId}`);
        const expiryInput = document.getElementById(`o_ompay_card_expiry_${providerId}`);
        const cvvInput = document.getElementById(`o_ompay_card_cvv_${providerId}`);

        if (numberInput && !numberInput.dataset.ompayBound) {
            numberInput.dataset.ompayBound = '1';
            numberInput.addEventListener('input', () => {
                const digits = numberInput.value.replace(/\D/g, '').slice(0, 19);
                numberInput.value = digits.replace(/(.{4})/g, '$1 ').trim();
            });
        }

        if (expiryInput && !expiryInput.dataset.ompayBound) {
            expiryInput.dataset.ompayBound = '1';
            expiryInput.addEventListener('input', () => {
                const digits = expiryInput.value.replace(/\D/g, '').slice(0, 4);
                expiryInput.value = digits.length < 3
                    ? digits
                    : `${digits.slice(0, 2)} / ${digits.slice(2)}`;
            });
        }

        if (cvvInput && !cvvInput.dataset.ompayBound) {
            cvvInput.dataset.ompayBound = '1';
            cvvInput.addEventListener('input', () => {
                cvvInput.value = cvvInput.value.replace(/\D/g, '').slice(0, 4);
            });
        }
    },

    // #=== PAYMENT FLOW ===#

    /** Send the collected card to the server, then follow OMPAY's instruction. */
    async _processDirectFlow(providerCode, paymentOptionId, paymentMethodCode, processingValues) {
        if (providerCode !== 'ompay') {
            await super._processDirectFlow(...arguments);
            return;
        }

        const providerId = processingValues.provider_id;
        const card = this._ompayCollectCard(providerId);
        if (!card) {
            this._displayErrorDialog(
                _t("Incomplete card details"),
                _t("Please enter your full card number, expiry date and security code."),
            );
            this._enableButton();
            return;
        }

        try {
            const { redirect_url } = await rpc('/payment/ompay/merchant_hosted', {
                reference: processingValues.reference,
                card: card,
                browser: this._ompayCollectBrowserData(),
            });
            window.location = redirect_url;
        } catch (error) {
            if (error instanceof RPCError) {
                this._displayErrorDialog(_t("Payment processing failed"), error.data.message);
                this._enableButton();
            } else {
                throw error;
            }
        }
    },

    /** Read and validate the card fields. */
    _ompayCollectCard(providerId) {
        const value = id => (document.getElementById(id)?.value || '').trim();

        const number = value(`o_ompay_card_number_${providerId}`).replace(/\D/g, '');
        const expiry = value(`o_ompay_card_expiry_${providerId}`).replace(/\D/g, '');
        const cvv = value(`o_ompay_card_cvv_${providerId}`).replace(/\D/g, '');
        const holderName = value(`o_ompay_card_holder_${providerId}`);

        if (number.length < 12 || number.length > 19 || expiry.length < 4 || cvv.length < 3) {
            return null;
        }

        return {
            number: number,
            exp_month: expiry.slice(0, 2),
            exp_year: `20${expiry.slice(2, 4)}`,
            cvv: cvv,
            holder_name: holderName,
        };
    },

    /** Collect the browser characteristics 3-D Secure 2 requires. */
    _ompayCollectBrowserData() {
        return {
            userAgent: navigator.userAgent,
            acceptHeader: 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            language: navigator.language || 'en-US',
            colorDepth: String(window.screen?.colorDepth || 24),
            screenWidth: String(window.screen?.width || 1920),
            screenHeight: String(window.screen?.height || 1080),
            tz: String(new Date().getTimezoneOffset()),
            javaEnabled: false,
            javascriptEnabled: true,
        };
    },

});
