/**
 * OMPAY payment form handling.
 *
 * Bank Hosted needs nothing here: Odoo's default redirect flow submits the form
 * built by the `redirect_form` template. Merchant Hosted collects the card in the
 * inline form and hands it to the server, which calls the OMPAY API.
 */

import { patch } from '@web/core/utils/patch';
import { rpc, RPCError } from '@web/core/network/rpc';
import { _t } from '@web/core/l10n/translation';

import { PaymentForm } from '@payment/interactions/payment_form';

/**
 * Keep the digits of what was typed, whatever the keyboard.
 *
 * Digits typed on an Arabic keyboard (U+0660-0669 and U+06F0-06F9) are turned into 0-9 first;
 * otherwise a plain "anything but 0-9" filter would erase them as they are entered. Both ranges
 * end in the value of the digit, so the last hexadecimal figure of the character is the digit.
 *
 * @param {string} text - What the customer typed.
 * @return {string} Only the characters 0-9.
 */
const onlyDigits = text => text
    .replace(/[٠-٩۰-۹]/g, char => String(char.charCodeAt(0) & 0xF))
    .replace(/\D/g, '');

patch(PaymentForm.prototype, {

    // #=== DOM MANIPULATION ===#

    /**
     * Switch to the direct flow when OMPAY is configured for Merchant Hosted.
     *
     * The inline form is only rendered for Merchant Hosted, so its presence is
     * what distinguishes the two flows on the client.
     *
     * @override method from @payment/interactions/payment_form
     * @param {number} providerId - The id of the selected payment option's provider.
     * @param {string} providerCode - The code of the selected payment option's provider.
     * @param {number} paymentOptionId - The id of the selected payment option.
     * @param {string} paymentMethodCode - The code of the selected payment method, if any.
     * @param {string} flow - The online payment flow of the selected payment option.
     * @return {void}
     */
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
            return;  // Bank Hosted: let Odoo run its standard redirect flow.
        }

        this._ompayBindInputFormatting(providerId);
        this._setPaymentFlow('direct');
    },

    /**
     * Format the card number and expiry as the customer types.
     *
     * @param {number} providerId - The id of the selected payment option's provider.
     * @return {void}
     */
    _ompayBindInputFormatting(providerId) {
        const numberInput = document.getElementById(`o_ompay_card_number_${providerId}`);
        const expiryInput = document.getElementById(`o_ompay_card_expiry_${providerId}`);
        const cvvInput = document.getElementById(`o_ompay_card_cvv_${providerId}`);

        if (numberInput && !numberInput.dataset.ompayBound) {
            numberInput.dataset.ompayBound = '1';
            numberInput.addEventListener('input', () => {
                const digits = onlyDigits(numberInput.value).slice(0, 19);
                numberInput.value = digits.replace(/(.{4})/g, '$1 ').trim();
            });
        }

        if (expiryInput && !expiryInput.dataset.ompayBound) {
            expiryInput.dataset.ompayBound = '1';
            expiryInput.addEventListener('input', () => {
                const digits = onlyDigits(expiryInput.value).slice(0, 4);
                expiryInput.value = digits.length < 3
                    ? digits
                    : `${digits.slice(0, 2)} / ${digits.slice(2)}`;
            });
        }

        if (cvvInput && !cvvInput.dataset.ompayBound) {
            cvvInput.dataset.ompayBound = '1';
            cvvInput.addEventListener('input', () => {
                cvvInput.value = onlyDigits(cvvInput.value).slice(0, 4);
            });
        }
    },

    // #=== PAYMENT FLOW ===#

    /**
     * Check the card before Odoo creates a transaction for it.
     *
     * Odoo creates the transaction first and only then hands over to `_processDirectFlow`, so a
     * card that is incomplete would leave a transaction nobody can pay, and a note on the invoice,
     * for every click on Pay. Checking here leaves nothing behind.
     *
     * @override method from @payment/interactions/payment_form
     * @param {string} providerCode - The code of the selected payment option's provider.
     * @param {number} paymentOptionId - The id of the selected payment option.
     * @param {string} paymentMethodCode - The code of the selected payment method, if any.
     * @param {string} flow - The payment flow of the selected payment option.
     * @return {void}
     */
    async _initiatePaymentFlow(providerCode, paymentOptionId, paymentMethodCode, flow) {
        if (providerCode === 'ompay' && flow === 'direct'
                && !this._ompayCollectCard(this.paymentContext.providerId)) {
            this._ompayShowIncompleteCard();
            return;
        }
        await super._initiatePaymentFlow(...arguments);
    },

    /**
     * Tell the customer the card details are not complete and let them try again.
     *
     * @return {void}
     */
    _ompayShowIncompleteCard() {
        this._displayErrorDialog(
            _t("Incomplete card details"),
            _t("Please enter your full card number, expiry date and security code."),
        );
        this._enableButton();
    },

    /**
     * Send the collected card to the server, then follow OMPAY's instruction.
     *
     * OMPAY answers with an OTP page to visit when 3-D Secure is required, and
     * otherwise the server confirms the outcome before replying.
     *
     * @override method from @payment/interactions/payment_form
     * @param {string} providerCode - The code of the selected payment option's provider.
     * @param {number} paymentOptionId - The id of the selected payment option.
     * @param {string} paymentMethodCode - The code of the selected payment method, if any.
     * @param {object} processingValues - The processing values of the transaction.
     * @return {void}
     */
    async _processDirectFlow(providerCode, paymentOptionId, paymentMethodCode, processingValues) {
        if (providerCode !== 'ompay') {
            await super._processDirectFlow(...arguments);
            return;
        }

        const providerId = processingValues.provider_id;
        const card = this._ompayCollectCard(providerId);
        if (!card) {  // Already checked before the transaction was created; the form has not changed.
            this._ompayShowIncompleteCard();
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

    /**
     * Read and validate the card fields.
     *
     * @param {number} providerId - The id of the selected payment option's provider.
     * @return {object|null} The card details, or null when they are incomplete.
     */
    _ompayCollectCard(providerId) {
        const value = id => (document.getElementById(id)?.value || '').trim();

        const number = onlyDigits(value(`o_ompay_card_number_${providerId}`));
        const expiry = onlyDigits(value(`o_ompay_card_expiry_${providerId}`));
        const cvv = onlyDigits(value(`o_ompay_card_cvv_${providerId}`));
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

    /**
     * Collect the browser characteristics 3-D Secure 2 requires.
     *
     * @return {object} The browser fingerprint.
     */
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
