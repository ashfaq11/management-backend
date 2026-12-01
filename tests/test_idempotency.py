import unittest

from app.idempotency import request_hash


class TestIdempotencyHash(unittest.TestCase):
    def test_hash_is_independent_of_object_key_order(self):
        self.assertEqual(request_hash({"amount":"50.00","method":"cash"}),
                         request_hash({"method":"cash","amount":"50.00"}))

    def test_hash_changes_when_payload_changes(self):
        self.assertNotEqual(request_hash({"amount":"50.00","method":"cash"}),
                            request_hash({"amount":"60.00","method":"cash"}))

    def test_nested_payload_is_canonical(self):
        self.assertEqual(request_hash({"payments":[{"method":"upi","amount":"10"}]}),
                         request_hash({"payments":[{"amount":"10","method":"upi"}]}))
