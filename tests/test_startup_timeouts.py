"""Regression tests for slow startup requests; all network operations are mocked."""
import json
import unittest
from unittest.mock import Mock, patch

import requests
import urllib3
from urllib3.exceptions import ReadTimeoutError

from psa_car_controller.psa.RemoteClient import RemoteClient
from psa_car_controller.psa.RemoteCredentials import RemoteCredentials
from psa_car_controller.psacc.application.charge_control import ChargeControl
from psa_car_controller.psacc.application.psa_client import PSAClient


class VehicleListTest(unittest.TestCase):
    def setUp(self):
        self.client = PSAClient.__new__(PSAClient)
        self.client.vehicles_list = Mock()
        self.client.api = Mock()
        self.pool = urllib3.PoolManager()
        self.api = self.client.api.return_value
        self.api.api_client.rest_client.pool_manager = self.pool

    def test_vehicle_list_timeout_keeps_saved_list(self):
        def request_list(_request_timeout):
            self.assertEqual(_request_timeout, 20)
            return self.pool.request("GET", "https://example.invalid/vehicles",
                                     timeout=urllib3.Timeout(total=_request_timeout))

        self.api.get_vehicles_by_device.side_effect = request_list
        failure = ReadTimeoutError(None, "/vehicles", "test")
        with patch.object(urllib3.HTTPSConnectionPool, "_make_request", side_effect=failure) as send:
            self.assertIs(self.client.get_vehicles(), self.client.vehicles_list)
            self.assertEqual(send.call_count, 2)
        self.client.vehicles_list.save_cars.assert_not_called()

    def test_empty_response_preserves_saved_list(self):
        self.api.get_vehicles_by_device.return_value = None
        self.assertIs(self.client.get_vehicles(), self.client.vehicles_list)
        self.client.vehicles_list.save_cars.assert_not_called()

    def test_successful_vehicle_list_is_saved(self):
        self.api.get_vehicles_by_device.return_value.embedded.vehicles = []
        self.assertIs(self.client.get_vehicles(), self.client.vehicles_list)
        self.api.get_vehicles_by_device.assert_called_once_with(_request_timeout=20)
        self.client.vehicles_list.save_cars.assert_called_once()


def response(status, data):
    res = requests.Response()
    res.status_code = status
    res._content = json.dumps(data).encode()
    return res


class RemoteStartupTest(unittest.TestCase):
    def setUp(self):
        self.manager = Mock()
        self.manager.refresh_token_now.return_value = True
        self.remote = RemoteClient(Mock(client_id="test", realm="test"), [],
                                   self.manager, RemoteCredentials("old"))
        self.remote.mqtt_client = Mock()
        self.remote.get_otp_code = Mock(return_value="test-otp")
        self.remote.load_otp = Mock(return_value=True)

    def test_remote_refresh_uses_longer_timeout(self):
        self.manager.post.return_value = response(200, {"access_token": "access", "refresh_token": "new"})
        self.assertTrue(self.remote._refresh_remote_token())
        self.assertEqual(self.manager.post.call_args.kwargs["timeout"], 30)
        self.assertEqual(self.remote.remoteCredentials.refresh_token, "new")
        self.remote.get_otp_code.assert_not_called()

    def test_remote_refresh_timeout_does_not_replay_or_use_otp(self):
        self.manager.post.side_effect = requests.exceptions.ReadTimeout("test")
        self.assertFalse(self.remote._refresh_remote_token())
        self.manager.post.assert_called_once()
        self.remote.get_otp_code.assert_not_called()
        self.assertEqual(self.remote.remoteCredentials.refresh_token, "old")

    def test_otp_grant_uses_longer_timeout(self):
        self.manager.post.side_effect = [
            response(400, {"error": "invalid_grant"}),
            response(200, {"access_token": "access", "refresh_token": "new"}),
        ]
        self.assertTrue(self.remote._refresh_remote_token())
        self.remote.get_otp_code.assert_called_once()
        self.assertEqual(self.manager.post.call_count, 2)
        self.assertEqual([x.kwargs["timeout"] for x in self.manager.post.call_args_list], [30, 30])
        self.assertEqual(self.remote.remoteCredentials.refresh_token, "new")

    def test_otp_read_timeout_does_not_replay_and_mqtt_stays_off(self):
        self.manager.post.side_effect = [
            response(400, {"error": "invalid_grant"}),
            requests.exceptions.ReadTimeout("test"),
        ]
        with patch("psa_car_controller.psa.RemoteClient.mqtt.Client") as factory:
            self.assertFalse(self.remote.start())
            factory.return_value.connect.assert_not_called()
        self.assertIsNone(self.remote.mqtt_client)
        self.remote.get_otp_code.assert_called_once()
        self.assertEqual(self.manager.post.call_count, 2)
        self.assertFalse(self.remote.publish(Mock()))
        self.assertEqual(self.manager.post.call_count, 2)

    def test_server_error_or_rate_limit_does_not_use_otp(self):
        for code in (429, 500, 503):
            with self.subTest(code=code):
                self.manager.post.return_value = response(code, {})
                self.assertFalse(self.remote._refresh_remote_token())
        self.remote.get_otp_code.assert_not_called()


class ChargeControlTest(unittest.TestCase):
    def test_disconnected_mqtt_does_not_issue_commands(self):
        psacc = Mock()
        control = ChargeControl(psacc, "test", 80, None)
        for mqtt in (None, Mock(**{"is_connected.return_value": False})):
            psacc.remote_client.mqtt_client = mqtt
            control.process()
        psacc.vehicles_list.get_car_by_vin.assert_not_called()
        psacc.remote_client.charge_now.assert_not_called()
