"""Persist and acknowledge the catalog observation for each ARCA station."""

import json
from contextlib import closing
from datetime import datetime, timedelta, timezone

from mostrador.arca import POS_PREFIX, ArcaError, ArcaProblem


CATALOG_STATUS_PATH = POS_PREFIX + "catalog/status"
HEARTBEAT = timedelta(minutes=5)


def create_catalog_report_schema(db):
    db.execute("""
        CREATE TABLE catalog_report (
            origin TEXT NOT NULL,
            station_id TEXT NOT NULL,
            report_seq INTEGER NOT NULL,
            observation TEXT,
            pending INTEGER NOT NULL,
            PRIMARY KEY (origin, station_id)
        )
    """)


class CatalogReporter:
    def __init__(self, catalog, outbox):
        self.catalog = catalog
        self.outbox = outbox
        self.station = None

    def send(self, client, session):
        station_id = str(session.info.station_id)
        station = client.station.origin, station_id
        if self.station != station:
            receipt = client.request("GET", CATALOG_STATUS_PATH, 200, operator_token=session.token, allow_null=True)
            if receipt is not None:
                self._advance(station, self._receipt_seq(receipt), recover=True)
            self.station = station

        report = self._observe(station)
        if report is None:
            return
        try:
            receipt = client.request("PUT", CATALOG_STATUS_PATH, 200, operator_token=session.token,
                                     body=report, error_details=True)
        except ArcaError as error:
            if error.code == "report_seq_conflict" or error.status == 422:
                self._advance(station, report["report_seq"], discard=True)
                self.station = None
            raise
        self._advance(station, self._receipt_seq(receipt, minimum=report["report_seq"]))

    @staticmethod
    def _receipt_seq(receipt, *, minimum=1):
        sequence = receipt.get("report_seq")
        if type(sequence) is not int or sequence < minimum:
            raise ArcaError(ArcaProblem.RESPONSE)
        return sequence

    def _advance(self, station, sequence, *, recover=False, discard=False):
        with closing(self.outbox.drafts.connect()) as db, db:
            db.execute("""
                INSERT INTO catalog_report VALUES (?, ?, ?, NULL, 0)
                ON CONFLICT(origin, station_id) DO UPDATE SET
                    report_seq = excluded.report_seq,
                    observation = CASE WHEN excluded.report_seq > catalog_report.report_seq OR ?
                                       THEN NULL ELSE catalog_report.observation END,
                    pending = 0
                WHERE excluded.report_seq > catalog_report.report_seq
                    OR (excluded.report_seq = catalog_report.report_seq AND ?)
            """, (*station, sequence, discard, not recover))

    def _observe(self, station):
        with closing(self.outbox.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("""
                SELECT report_seq, observation, pending FROM catalog_report WHERE origin = ? AND station_id = ?
            """, station).fetchone()
            sequence, previous, pending = saved or (0, None, False)
            previous = json.loads(previous) if previous else None
            if pending:
                return previous

            revision, applied_at, labels = self.catalog.applied_status()
            sales = self.outbox.pending_count(db, station[1])
            now = datetime.now(timezone.utc)
            if applied_at is not None:
                now = max(now, datetime.fromisoformat(applied_at))
            state = {"catalog_revision": revision, "applied_at": applied_at,
                     "pending_sales": sales, "pending_labels": labels}
            if previous and all(previous[key] == value for key, value in state.items()):
                if now - datetime.fromisoformat(previous["observed_at"]) < HEARTBEAT:
                    return None
            report = dict(state, report_seq=sequence + 1, observed_at=now.isoformat())
            db.execute("""
                INSERT INTO catalog_report VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(origin, station_id) DO UPDATE SET report_seq = excluded.report_seq,
                    observation = excluded.observation, pending = 1
            """, (*station, report["report_seq"], json.dumps(report)))
        return report
