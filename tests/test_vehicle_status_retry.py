"""Regression tests for the vehicle status request budget."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import urllib3
from urllib3.exceptions import ReadTimeoutError

from psa_car_controller.psacc.application.psa_client import PSAClient


class VehicleStatusTest(unittest.TestCase):
    def setUp(self):
        self.car = SimpleNamespace(vin="test", vehicle_id="fake", status=None)
        self.client = PSAClient.__new__(PSAClient)
        self.client.vehicles_list = Mock()
        self.client.vehicles_list.get_car_by_vin.return_value = self.car
        self.client._status_locks = {}
        self.client._status_retry_at = {}
        self.client._record_enabled = False
        self.client.remote_client = Mock()
        self.client.api = Mock()
        self.api = self.client.api.return_value
        self.pool = urllib3.PoolManager()
        self.api.api_client.rest_client.pool_manager = self.pool

    def test_timeout_budget_and_recovery(self):
        def request_status(vehicle_id, _request_timeout):
            self.assertEqual(_request_timeout, 20)
            return self.pool.request("GET", "https://example.invalid/status",
                                     timeout=urllib3.Timeout(total=_request_timeout))

        self.car.status = object()
        self.api.get_vehicle_status.side_effect = request_status
        failure = ReadTimeoutError(None, "/status", "test")
        with patch.object(urllib3.HTTPSConnectionPool, "_make_request", side_effect=failure) as send:
            self.assertIsNone(self.client.get_vehicle_info("test"))
            self.assertEqual(send.call_count, 2)
            self.assertIsNone(self.client.get_vehicle_info("test", cache=True))
            self.assertEqual(send.call_count, 2)
        self.client.remote_client.apply_lock_state.assert_not_called()
        self.client._status_retry_at["test"] = 0
        self.api.get_vehicle_status.side_effect = None
        self.assertIs(self.client.get_vehicle_info("test"), self.api.get_vehicle_status.return_value)
        self.client.remote_client.apply_lock_state.assert_called_once_with(self.car)

    def test_cached_status(self):
        self.car.status = object()
        self.assertIs(self.client.get_vehicle_info("test", cache=True), self.car.status)
        self.client.api.assert_not_called()

    def test_busy_vehicle(self):
        import threading
        lock = self.client._status_locks["test"] = threading.Lock()
        with lock:
            self.assertIsNone(self.client.get_vehicle_info("test"))
        self.client.api.assert_not_called()
