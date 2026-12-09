import json
import unittest

from fastapi import HTTPException

from app.idempotency import begin, finish, request_hash


class FakeTransaction:
    def __init__(self):
        self.records = {}
        self.next_id = 1

    def run(self, sql, args=()):
        if sql.startswith("UPDATE api_idempotency_keys"):
            response, record_id = args
            record = next(value for value in self.records.values() if value["id"] == record_id)
            record["response"] = json.loads(response)
        return 1

    def one(self, sql, args=()):
        if sql.startswith("INSERT INTO api_idempotency_keys"):
            management_id, user_id, endpoint, key, digest = args
            scope = (management_id, user_id, endpoint, key)
            if scope in self.records:
                return None
            record_id = self.next_id
            self.next_id += 1
            self.records[scope] = {"id": record_id, "request_hash": digest, "response": None}
            return {"id": record_id}
        if sql.startswith("SELECT id,request_hash,response"):
            management_id, user_id, endpoint, key = args
            record = self.records.get((management_id, user_id, endpoint, key))
            return record
        raise AssertionError(f"Unexpected SQL: {sql}")


class TestIdempotency(unittest.TestCase):
    user = {"management": 4, "id": 9}

    def test_hash_is_independent_of_object_key_order(self):
        self.assertEqual(request_hash({"amount": "50.00", "method": "cash"}),
                         request_hash({"method": "cash", "amount": "50.00"}))

    def test_hash_changes_when_payload_changes(self):
        self.assertNotEqual(request_hash({"amount": "50.00", "method": "cash"}),
                            request_hash({"amount": "60.00", "method": "cash"}))

    def test_retry_replays_original_response_without_creating_another_record(self):
        tx = FakeTransaction()
        cached, record_id = begin(tx, self.user, "POST /api/payments", "retry-1",
                                  {"amount": "50.00", "method": "cash"})
        self.assertIsNone(cached)
        finish(tx, record_id, {"id": 101, "receipt_number": "SP-000101"})

        replay, second_id = begin(tx, self.user, "POST /api/payments", "retry-1",
                                  {"method": "cash", "amount": "50.00"})
        self.assertEqual(replay, {"id": 101, "receipt_number": "SP-000101"})
        self.assertIsNone(second_id)
        self.assertEqual(len(tx.records), 1)

    def test_key_cannot_be_reused_for_a_different_payload(self):
        tx = FakeTransaction()
        _, record_id = begin(tx, self.user, "POST /api/payments", "retry-2",
                              {"amount": "50.00", "method": "cash"})
        finish(tx, record_id, {"id": 102})
        with self.assertRaises(HTTPException) as error:
            begin(tx, self.user, "POST /api/payments", "retry-2",
                  {"amount": "75.00", "method": "cash"})
        self.assertEqual(error.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
