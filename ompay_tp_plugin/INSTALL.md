# OMPAY Payment Gateway — Installation

Accept card payments in Odoo 20 through OMPAY.

## Before you start

You need:

- **Odoo 20.0**, self-hosted or on Odoo.sh.
  Odoo Online (SaaS) cannot install this module — Odoo does not permit
  third-party modules containing Python code on their hosted platform.
- An **OMPAY merchant account** with your API Key and API Secret. Sandbox and
  production use different pairs.
- Access to your Odoo server's **addons directory**.
- Behind a reverse proxy (nginx, say), `proxy_mode = True` in Odoo's configuration. The
  Merchant Hosted flow sends the cardholder's address to OMPAY for 3-D Secure, and without it
  that address would be the proxy's.

## 1. Install the module

**Self-hosted**

1. Extract this archive so the `ompay_tp_plugin` folder sits inside your addons
   path, for example `/opt/odoo/addons/ompay_tp_plugin`.
2. Restart the Odoo service.
3. In Odoo, enable Developer Mode (Settings → General Settings → Developer
   Tools), then go to **Apps** and click **Update Apps List**.
4. Search for **OMPAY**, and click **Install**.

**Odoo.sh**

1. Add the `ompay_tp_plugin` folder to your project's Git repository.
2. Commit and push. Odoo.sh rebuilds automatically.
3. Go to **Apps**, search for **OMPAY**, and click **Install**.

## 2. Enter your credentials

Go to **Accounting › Configuration › Online Payments** and open **OMPAY**. (With only the
Invoicing app installed, it is **Invoicing › Configuration › Online Payments**.)

| Field | What to enter |
|---|---|
| API Key | The key OMPAY issued you |
| API Secret | The secret OMPAY issued you |
| Checkout Flow | **Bank Hosted** (recommended) |

Leave **Live** unticked for now. While it is off the provider talks to the
OMPAY sandbox (the form shows a *Test Mode* ribbon); ticking it uses the live API. Sandbox and
production use different credentials, so make sure the pair you paste matches the mode you are in.

Then click the **Unpublished** button at the top of the form so it reads **Published**, which
is what makes the provider appear at checkout for your customers. (Staff users see unpublished
providers at checkout; customers do not. Odoo also publishes the provider by itself when you tick
**Live**, and unpublishes it when you untick it.) OMPAY cannot be published until both the key and
the secret are filled in.

## 3. Check your currency

OMPAY settles in Omani Rial, which uses **three decimal places**.

Go to **Accounting › Configuration › Accounting › Currencies**, open **OMR**, and confirm
Rounding is `0.001` and Decimal Places is `3`. If it is set to 2, every amount
will round differently from what OMPAY charges.

## 4. Test before going live

With sandbox credentials and **Live** unticked:

1. Create a customer invoice, post it, and open its payment link as the customer.
2. Choose OMPAY and pay with the sandbox card that needs no code:
   `4111 1111 1111 1111`, expiry `12/30`, security code `123`. The invoice
   should become paid.
3. Pay another invoice with the 3-D Secure card: `4641 5600 3095 3343`, expiry
   `05/32`, security code `878`, one-time code `1234`.
4. Start a payment and close the browser on the OMPAY page. The payment stays
   pending until the scheduled action **OMPAY: Poll pending transactions**
   resolves it (every 30 minutes). You can run it by hand from
   Settings → Technical → Automation → Scheduled Actions (Developer Mode shows the Technical menu).
5. Refund the first payment from its payment transaction (the **Refund** button). If OMPAY's
   bank refuses a refund on the day of the purchase, the error shows OMPAY's reason; the
   round trip is proven either way, and you can retry the next day.

These test cards come from OMPAY's sandbox documentation. The card flows run
against a real bank integration, so the sandbox's "amounts ending in 00 decline"
rule, which the Odoo 19 guide described, applies only to OMPAY's card-less test
endpoint and not to this module. Ask OMPAY for further decline test cases.

## 5. Go live

1. Replace the sandbox API Key and Secret with your production pair.
2. Tick **Live**. Odoo publishes the provider at the same time, so customers see OMPAY at once.
3. Make one small real payment and refund it to confirm the round trip.

## About the two checkout flows

**Bank Hosted** sends the customer to a secure OMPAY page to enter their card.
Card data never reaches your server, which keeps you in the lightest PCI DSS
scope (SAQ A). This is the right choice for almost every merchant.

**Merchant Hosted** renders the card form on your own checkout and sends the
card number through your server. This places your business in **PCI DSS SAQ D**,
the heaviest compliance tier. The module will not run this flow until you tick
the PCI acknowledgement in the provider settings. Do not enable it unless your
business has completed SAQ D certification.

Each flow is a separate capability on your OMPAY account. If a payment is
rejected with a `402` error, the flow is not enabled for you — contact OMPAY.

## How a payment is followed up

OMPAY sends no notifications of its own, so Odoo asks. When the customer returns from OMPAY's
page, Odoo asks OMPAY what happened; the customer coming back is not taken as proof. If they
never come back, the scheduled action **OMPAY: Poll pending transactions** asks every 30
minutes:

- about a payment the customer opened and never finished, for **7 days**;
- about a **Pending** payment, for **60 days**. That includes a card payment whose answer was
  lost on the way (Odoo asks OMPAY by its reference, then keeps it pending until OMPAY answers)
  and a payment OMPAY is reviewing.

A payment that is still Pending after 60 days is no longer asked about. Look it up in the OMPAY
dashboard and settle it in Odoo by hand.

## What it does not do

- No saved cards and no automatic charging: each invoice is paid by the customer
  through its payment link.
- No same-day void (OMPAY's `reverse` call). A refund is sent instead; some banks
  refuse a refund on the purchase day, and the error says so. Void such a payment
  from the OMPAY dashboard, and then **cancel the payment in Odoo by hand and reopen the invoice**:
  as far as OMPAY's guide shows, a voided payment is not reported back to Odoo, so it stays
  *Confirmed* there.
- Wallets (Apple Pay, Samsung Pay) and payment links are not used.

## Troubleshooting

| Symptom | Cause |
|---|---|
| OMPAY missing at checkout | Not **Published** (only customers are affected; staff still see it), a restriction on the **Restrictions** tab (minimum or maximum amount, currency, country), or the **Card** payment method switched off on the **Payment Methods** tab. Merchant Hosted without the PCI acknowledgement cannot be saved |
| "OMPAY rejected the API key or secret" | Empty or wrong credentials, or credentials that do not match the mode — sandbox keys while **Live** is unticked, production keys when it is ticked |
| Refund stays **Pending** | OMPAY did not confirm it in time. It updates by itself, so do not refund again. Behind a reverse proxy, allow a request 120 seconds (`proxy_read_timeout` in nginx) |
| `402` on payment | The flow or the card's BIN range is not enabled on your OMPAY account |
| After paying, the customer lands on a page that does not load | The address OMPAY sends customers back to is built from the `web.base.url` system parameter (Settings → Technical → Parameters → System Parameters). It must be the public address customers use, with `https://` in production |
| "This payment can no longer be submitted" on the card form | The card form (Merchant Hosted) takes one payment per checkout. Go back to the invoice and start the payment again; if you were taken to a bank page already, finish there |
| OMPAY shows a longer reference than Odoo | Expected: OMPAY receives the Odoo reference followed by a dash and eight characters, so that it is unique |
| Payment stuck pending | Run the **OMPAY: Poll pending transactions** scheduled action. A payment marked "OMPAY could not confirm this payment" is under OMPAY's review: do not charge the customer again, it updates by itself |

## Support

pgsupport@ompay.com · https://ompay.om
