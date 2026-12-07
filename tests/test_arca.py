import io
import json
import unittest
from datetime import datetime, timezone
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from mostrador.arca import ArcaClient, ArcaError, ArcaProblem, Station, StationStore
from mostrador.credentials import CREDENTIAL_TARGET, CredentialError
from mostrador.fiados import CUSTOMERS, FiadosClient


class ArcaTest(unittest.TestCase):
    def test_station_origin_is_https_and_cannot_include_credentials_or_a_route(self):
        for origin in (
            "http://test.interna", "https://user:password@test.interna", "https://test.interna/login",
            "https://test.interna/?token=x", "https://test.interna/#x", "https://test.interna:0",
            "https://test.interna:99999", "https://test.interna\\another",
        ):
            with self.subTest(origin=origin), self.assertRaises(CredentialError):
                Station.parse("Puesto", origin, "A" * 43)
        station = Station.parse("Puesto", "HTTPS://TEST.INTERNA:443/", "A" * 43)
        self.assertEqual(station.origin, "https://test.interna")
        self.assertNotIn(station.token, repr(station))

    def test_station_binding_is_saved_in_a_separate_generic_credential(self):
        store = StationStore()
        station = Station.parse("Puesto", "https://test.interna", "T" * 43)
        with patch("mostrador.arca.write_generic") as write:
            store.write(station)
        target, label, stored = write.call_args.args
        self.assertNotEqual(target, CREDENTIAL_TARGET)
        self.assertEqual(label, station.label)
        with patch("mostrador.arca.read_generic", return_value=stored) as read:
            self.assertEqual(store.read(), station)
        read.assert_called_once_with(target)

    def test_refresh_rejects_identity_changes_and_login_token_is_opaque(self):
        client = ArcaClient(Station.parse("Puesto", "https://test.interna", "A" * 43), Path("unused"))
        token = "B" * 43
        info = {
            "station_id": str(uuid4()), "operator_id": str(uuid4()),
            "permissions": ["read_credit"], "expires_at": datetime.now(timezone.utc).isoformat(),
            "cash_register_id": None, "active_cash_shift": None,
        }
        with patch.object(client, "request", side_effect=[
            dict(info, operator_token=token), info, dict(info, station_id=str(uuid4())),
        ]):
            session = client.login("operador", "contraseña")
            self.assertNotIn(token, repr(session))
            self.assertEqual(client.refresh(session), session)
            with self.assertRaises(ArcaError) as error:
                client.refresh(session)
        self.assertIs(error.exception.problem, ArcaProblem.RESPONSE)

    def test_error_body_is_never_read_or_used_in_the_message(self):
        secret = "C" * 43
        body = json.dumps({"message": secret}).encode()
        raw = f"HTTP/1.1 401 {secret}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
        response = HTTPResponse(SimpleNamespace(makefile=lambda *_: io.BytesIO(raw)))
        response.begin()
        with (
            response,
            patch.object(response, "read", side_effect=AssertionError("El cliente leyó el cuerpo del error")),
            self.assertRaises(ArcaError) as error,
        ):
            ArcaClient._read_response(response, 200)
        self.assertIs(error.exception.problem, ArcaProblem.AUTH)
        self.assertNotIn(secret, str(error.exception))

    def test_fiados_recognizes_conflict_without_exposing_response_text(self):
        response = Mock(status=409)
        response.getheader.return_value = "application/json"
        response.read.return_value = b'{"code":"customer_conflict","message":"private-data"}'
        transport = Mock()
        transport.request.side_effect = lambda *args, **kwargs: ArcaClient._read_response(
            response, args[2], kwargs["errors"])
        api = FiadosClient(transport, SimpleNamespace(token="operator"))
        with self.assertRaises(ArcaError) as error:
            api.create_customer({"operation_id": str(uuid4())})
        self.assertIs(error.exception.problem, ArcaProblem.CUSTOMER_CONFLICT)
        self.assertNotIn("private-data", str(error.exception))

    def test_fiados_search_encodes_query_and_preserves_the_opaque_cursor(self):
        transport = Mock()
        transport.request.return_value = {"items": [], "next_cursor": None}
        api = FiadosClient(transport, SimpleNamespace(token="operator"))
        self.assertEqual(api.search("Díaz & Sur", "cursor/+?"), ([], None))
        method, path, status = transport.request.call_args.args
        self.assertEqual((method, path, status), ("GET", CUSTOMERS + "?q=D%C3%ADaz+%26+Sur&cursor=cursor%2F%2B%3F", 200))
        self.assertEqual(transport.request.call_args.kwargs["operator_token"], "operator")

    def test_fiados_rejects_a_receipt_for_a_different_command(self):
        transport = Mock()
        transport.request.return_value = {
            "operation_id": str(uuid4()), "operation_type": "create_customer", "resource_id": 4,
        }
        api = FiadosClient(transport, SimpleNamespace(token="operator"))
        with self.assertRaises(ArcaError) as error:
            api.create_customer({"operation_id": str(uuid4())})
        self.assertIs(error.exception.problem, ArcaProblem.RESPONSE)
