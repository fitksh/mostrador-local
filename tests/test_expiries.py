from threading import Event, get_ident
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from mostrador.arca import ArcaError, ArcaProblem, POS_PREFIX
from mostrador.cart_window import SalePanel
from mostrador.expiries import ExpiryChecks, expiry_message


NOTICE = {"presentation_id": "42", "count": 2, "expires_on": "2026-12-18", "days": 3}
EMPTY = {"presentation_id": "42", "count": 0, "expires_on": None, "days": None}


class ExpiryTests(TestCase):
    def setUp(self):
        self.arca = Mock()
        self.arca.online_session.token = "test"
        self.arca.online_session.info.permissions = {"read_expiries"}
        self.request = self.arca.client.request
        self.request.return_value = NOTICE
        self.show = Mock()
        self.after = Mock()
        self.checks = ExpiryChecks(self.arca, self.after, self.show)
        self.checks.keep("a", {42})

    def finish(self):
        queue = self.checks.pending[42]
        queue.put(queue.get(timeout=2))
        self.after.call_args.args[1]()

    def test_unit_weight_and_open_line(self):
        panel = Mock()
        for grams in (None, 250):
            panel.cart.lines = [SimpleNamespace(product=SimpleNamespace(id=42), description="Pan", net_grams=grams)]
            SalePanel.added(panel, 0)
            panel.expiries.check.assert_called_once_with(42)
            panel.expiries.check.reset_mock()
        panel.cart.lines = [SimpleNamespace(product=None, description="Varios")]
        SalePanel.added(panel, 0)
        panel.expiries.check.assert_not_called()

    def test_messages(self):
        self.assertEqual(expiry_message(EMPTY, 42), "")
        self.assertIn("vence hoy", expiry_message(dict(NOTICE, days=0), 42))
        self.assertIn("lote vencido", expiry_message(dict(NOTICE, days=-1), 42))
        self.assertIn("18/12", expiry_message(dict(NOTICE, days=7), 42))
        for bad in (dict(NOTICE, days=8), dict(NOTICE, presentation_id="43"), dict(NOTICE, count=-1)):
            with self.assertRaises(ValueError):
                expiry_message(bad, 42)

    def test_worker_does_not_block_or_touch_ui_and_coalesces_requests(self):
        release = Event()
        worker = []

        def fetch(*args, **kwargs):
            worker.append(get_ident())
            if not release.wait(2):
                raise TimeoutError
            return NOTICE

        self.request.side_effect = fetch
        self.checks.check(42)
        self.checks.check(42)
        self.after.call_args.args[1]()
        self.show.assert_not_called()
        release.set()
        self.finish()
        self.assertNotEqual(worker, [get_ident()])
        self.request.assert_called_once_with("GET", POS_PREFIX + "expiries/42", 200,
                                             operator_token="test", timeout=2)
        self.show.assert_called_once_with(42, "Revisá la fecha: un lote vence el 18/12")

    @patch("mostrador.expiries.monotonic")
    def test_cache_including_empty_result(self, now):
        now.return_value = 0
        self.request.return_value = EMPTY
        self.checks.check(42)
        self.finish()
        now.return_value = 150
        self.checks.check(42)
        self.request.assert_called_once()
        self.show.assert_called_with(42, "")
        now.return_value = 181
        self.checks.check(42)
        self.finish()
        self.assertEqual(self.request.call_count, 2)

    def test_removed_product_changed_order_and_logout(self):
        self.checks.check(42)
        self.checks.keep("a", set())
        self.after.call_args.args[1]()
        self.checks.check(42)
        self.checks.keep("b", {42})
        self.after.call_args.args[1]()
        self.checks.check(42)
        self.arca.online_session = None
        self.finish()
        self.show.assert_not_called()

    def test_no_permission_or_session(self):
        self.arca.online_session.info.permissions = {"sell"}
        self.checks.check(42)
        self.show.assert_called_with(42, None)
        self.arca.online_session = None
        self.checks.check(43)
        self.show.assert_called_with(43, None)
        self.request.assert_not_called()

    def test_unavailable_only_one_indicator(self):
        panel = Mock()
        panel.expiries = self.checks
        panel.expiry_status.winfo_manager.side_effect = ["", "grid"]
        for product in (42, 43):
            self.checks.publish(product, None)
            SalePanel.update_expiry_status(panel)
        panel.expiry_status.grid.assert_called_once()
        self.checks.keep("a", set())
        SalePanel.update_expiry_status(panel)
        panel.expiry_status.grid_remove.assert_called_once()

    def test_connectivity_and_older_server_errors(self):
        for problem in (ArcaProblem.CONNECTION, ArcaProblem.TIMEOUT, ArcaProblem.AUTH,
                        ArcaProblem.FORBIDDEN, ArcaProblem.ROUTE):
            with self.subTest(problem=problem):
                self.checks.cache.clear()
                self.request.side_effect = ArcaError(problem)
                self.checks.check(42)
                self.finish()
                self.show.assert_called_once_with(42, None)
                self.show.reset_mock()
