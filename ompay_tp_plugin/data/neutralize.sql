-- disable OMPAY payment provider
UPDATE payment_provider
   SET ompay_api_key = NULL,
       ompay_api_secret = NULL;

UPDATE payment_provider
   SET is_published = FALSE
 WHERE code = 'ompay';
