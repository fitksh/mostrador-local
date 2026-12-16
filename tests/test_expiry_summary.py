from datetime import date, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from mostrador.arca import ArcaError, ArcaProblem, POS_PREFIX
from mostrador.expiries import ExpirySummary, UNAVAILABLE, parse_summary, pill_text, relative_day


def item(days):
    expiry = date(2026, 12, 16) + timedelta(days=days)
    return dict(name="Pan", presentation="500 g", lot="A", days=days, expires_on=expiry.isoformat())


def response(*days):
    return dict(days_limit=15, total=len(days), items=list(map(item, days)))


class SummaryTests(TestCase):
    def test_validation(self):
        self.assertEqual(parse_summary(response()), ([[], [], [], []], 0))
        self.assertEqual(parse_summary(dict(response(*([1] * 100)), total=108))[1], 8)
        for bad in (None, [], {}, dict(response(), days_limit=15.0), dict(response(), total=False),
                    dict(response(), total=1), dict(response(0), total=0), dict(response(), items={}),
                    response(*([1] * 101)), response(16), response(2, 1),
                    dict(response(1, 2), items=[item(1), dict(item(2), days=3)])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_summary(bad)
        for change in (dict(name=" "), dict(days=True), dict(days=1.0), dict(lot=None),
                       dict(presentation=3), dict(expires_on="20261217"), dict(expires_on="2026-02-29")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_summary(dict(response(1), items=[dict(item(1), **change)]))

    def test_groups_and_text(self):
        groups, _ = parse_summary(response(-2, -1, 0, 1, 7, 8, 15))
        self.assertEqual(list(map(len, groups)), [2, 1, 2, 2])
        self.assertEqual(pill_text(groups), ("2 vencidos · 5 por vencer", "error"))
        self.assertEqual(pill_text(parse_summary(response(0, 1, 15))[0]), ("3 por vencer", "warn"))
        self.assertEqual([relative_day(d) for d in (-2, -1, 0, 1, 5)],
                         ["Venció hace 2 días", "Venció hace 1 día", "Hoy", "Mañana", "En 5 días"])

    def setUp(self):
        self.counter = Mock()
        self.counter.root.grab_current.return_value = None
        self.counter.cart_window.cart.lines = []
        self.arca = self.counter.arca
        self.arca.logout_pending = False
        self.arca.online_session = self.arca.session
        self.arca.session.token = "uno"
        self.arca.session.info.permissions = {"read_expiries"}
        self.request = self.arca.client.request
        self.request.return_value = response(1)
        self.summary = ExpirySummary(self.counter)
        self.summary.show = Mock()
        self.summary.render = Mock()

    def finish(self):
        queue = self.summary.pending
        queue.put(queue.get(timeout=2))
        self.counter.root.after.call_args.args[1]()

    @patch("mostrador.expiries.monotonic")
    def test_login_refresh_manual_and_logout(self, now):
        now.return_value = 0
        self.summary.sync()
        self.finish()
        self.request.assert_called_once_with("GET", POS_PREFIX + "expiries", 200,
                                             operator_token="uno", timeout=3)
        self.summary.show.assert_called_once()
        self.summary.sync()
        self.request.assert_called_once()
        now.return_value = 1800
        self.summary.sync()
        self.finish()
        self.summary.show.assert_called_once()
        self.summary.open()
        self.finish()
        self.assertEqual(self.request.call_count, 3)
        self.assertEqual(self.summary.show.call_count, 2)
        self.summary.window = window = Mock()
        self.arca.session = self.arca.online_session = None
        self.summary.sync()
        window.destroy.assert_called_once()
        self.assertIsNone(self.summary.data)
        self.counter.expiry_pill.pack_forget.assert_called()

    def test_operator_changed_during_request(self):
        self.summary.sync()
        self.arca.session.token = "dos"
        self.finish()
        self.counter.expiry_pill.show.assert_not_called()
        self.summary.show.assert_not_called()
        self.finish()
        self.summary.show.assert_called_once()

    def test_no_permission(self):
        self.arca.session.info.permissions = set()
        self.summary.sync()
        self.summary.show.assert_not_called()
        self.summary.open()
        self.request.assert_not_called()
        self.summary.show.assert_called_once()
        self.summary.body = Mock()
        self.summary.body.winfo_children.return_value = []
        self.summary.canvas = Mock()
        self.summary.label = Mock()
        ExpirySummary.render(self.summary)
        self.assertEqual(self.summary.label.call_args.args[1], UNAVAILABLE)

    def test_error_or_empty(self):
        for result in (ArcaError(ArcaProblem.ROUTE), TimeoutError(), {}, response()):
            self.request.side_effect = [result]
            self.arca.session.token += "x"
            self.summary.sync()
            self.finish()
        self.counter.expiry_pill.show.assert_not_called()
        self.summary.show.assert_not_called()

    def test_cart_or_modal_only_pill(self):
        for modal in (False, True):
            self.arca.session.token += "x"
            self.summary.sync()
            self.counter.cart_window.cart.lines = [] if modal else [Mock()]
            self.counter.root.grab_current.return_value = Mock() if modal else None
            self.finish()
            self.counter.cart_window.cart.lines = []
            self.summary.sync()
        self.summary.show.assert_not_called()
        self.assertEqual(self.counter.expiry_pill.show.call_count, 2)

    def test_scanner(self):
        self.summary.window = window = Mock()
        self.assertEqual(self.summary.key(SimpleNamespace(char="7")), "break")
        window.destroy.assert_called_once()
        self.counter.cart_window.focus_search.assert_called_once()
        self.counter.cart_window.search.insert.assert_called_once_with(0, "7")
