import logging
import sqlite3
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from cloudwatch_signoz.aws import Instance, Sample
from cloudwatch_signoz.restart import BRT, EbsRestart
from cloudwatch_signoz.signoz import otlp_payload


def test_daily_restart_resumes_after_stop_and_reports_client(tmp_path, monkeypatch, caplog):
    now = datetime(2026, 12, 11, 6, 10, tzinfo=BRT)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    class Cycles(Event):
        def __init__(self, count):
            super().__init__()
            self.count = count

        def wait(self, timeout=None):
            self.count -= 1
            if not self.count:
                self.set()

    monkeypatch.setattr("cloudwatch_signoz.restart.datetime", Clock)
    target = SimpleNamespace(account="123", region="sa-east-1")
    client = Mock(target=target)
    caplog.set_level(logging.INFO, logger="cloudwatch_signoz.restart")
    candidates = [
        Sample("123", "sa-east-1", Instance("i-ok", "t3a.micro", name="customer-host", user_id="customer"),
               50, now, "EBSIOBalance%"),
        Sample("123", "sa-east-1", Instance("i-high", "t3.micro"), 50.1, now, "EBSIOBalance%"),
        Sample("123", "sa-east-1", Instance("i-large", "t3.small"), 0, now, "EBSIOBalance%"),
        Sample("123", "sa-east-1", Instance("i-stale", "t3.micro"), 0,
               now - timedelta(minutes=16), "EBSIOBalance%"),
    ]
    client.collect.return_value = candidates
    client.discover_restart_candidates.return_value = [sample.instance for sample in candidates]
    state = "running"
    client.restart_instance_status.side_effect = lambda _: (state, "t3a.micro", "ebs")
    sink = Mock()
    path = tmp_path / "restart.db"

    EbsRestart(path, [client], sink).run(Cycles(2))
    assert "candidates=4 samples=4 eligible=1 queued=1" in caplog.text
    client.ec2.stop_instances.assert_called_once_with(InstanceIds=["i-ok"])
    client.ec2.start_instances.assert_not_called()

    now += timedelta(minutes=1)
    state = "stopping"
    EbsRestart(path, [client], sink).run(Cycles(1))
    client.ec2.start_instances.assert_not_called()

    state = "stopped"
    EbsRestart(path, [client], sink).run(Cycles(2))
    client.ec2.start_instances.assert_called_once_with(InstanceIds=["i-ok"])
    sink.send.assert_not_called()

    state = "running"
    EbsRestart(path, [client], sink).run(Cycles(3))
    sink.send.assert_called_once()
    payload = otlp_payload(sink.send.call_args.args[0])
    metric = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]
    assert metric["name"] == "aws.ec2.ebs_restart"
    attributes = metric["gauge"]["dataPoints"][0]["attributes"]
    assert {item["key"]: item["value"]["stringValue"] for item in attributes} == {
        "cloud.account.id": "123",
        "cloud.region": "sa-east-1",
        "host.id": "i-ok",
        "host.name": "customer-host",
        "aws.ec2.instance.type": "t3a.micro",
        "aws.ec2.tag.UserID": "customer",
        "restart.result": "success",
    }

    now -= timedelta(minutes=1)
    EbsRestart(path, [client], sink).run(Cycles(3))
    client.ec2.stop_instances.assert_called_once()

    now += timedelta(days=1)
    client.discover_restart_candidates.return_value = []
    client.collect.return_value = []
    EbsRestart(path, [client], sink).run(Cycles(1))
    assert "candidates=0 samples=0 eligible=0 queued=0" in caplog.text


def test_emergency_restart_any_hour_requires_fresh_low_sample(tmp_path, monkeypatch):
    now = datetime(2026, 12, 23, 14, 0, tzinfo=BRT)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("cloudwatch_signoz.restart.datetime", Clock)
    client = Mock(target=SimpleNamespace(account="123", region="sa-east-1"))
    instance = Instance("i-critical", "t3.micro")
    client.discover_restart_candidates.return_value = [instance]
    restart = EbsRestart(tmp_path / "restart.db", [client], Mock())
    with sqlite3.connect(restart.path) as db:
        db.row_factory = sqlite3.Row
        restart.initialize(db)
        # A daily restart already completed this morning.
        db.execute("""
            INSERT INTO restart (day, account, region, instance_id, phase, finished_at)
            VALUES (?, ?, ?, ?, 'success', ?)
        """, (now.date().isoformat(), "123", "sa-east-1", instance.instance_id,
              (now - timedelta(hours=7)).isoformat()))
        db.commit()

        for balance in (50, 2):
            client.collect.return_value = [Sample("123", "sa-east-1", instance, balance,
                                                 now, "EBSIOBalance%")]
            restart.select(db, client, now, daily=False)
        assert db.execute("SELECT count(*) FROM restart").fetchone()[0] == 1

        client.collect.return_value = [Sample("123", "sa-east-1", instance, 1.9,
                                             now, "EBSIOBalance%")]
        restart.select(db, client, now, daily=False)
        restart.select(db, client, now, daily=False)
        row = db.execute("SELECT rowid, * FROM restart WHERE reason='emergency'").fetchone()
        assert row["deadline"] == (now + timedelta(minutes=5)).isoformat()
        client.restart_instance_status.return_value = ("running", "t3.micro", "ebs")
        restart.step(db, row["rowid"], client)
        restart.step(db, row["rowid"], client)
        client.ec2.stop_instances.assert_called_once_with(InstanceIds=["i-critical"])
        client.restart_instance_status.return_value = ("stopped", "t3.micro", "ebs")
        restart.step(db, row["rowid"], client)
        restart.step(db, row["rowid"], client)
        client.ec2.start_instances.assert_called_once_with(InstanceIds=["i-critical"])
        now += timedelta(minutes=1)
        client.restart_instance_status.return_value = ("running", "t3.micro", "ebs")
        restart.step(db, row["rowid"], client)

        restart.select(db, client, now, daily=False)
        assert db.execute("SELECT count(*) FROM restart").fetchone()[0] == 2
        now += timedelta(minutes=5)
        client.collect.return_value = [Sample("123", "sa-east-1", instance, 0,
                                             now, "EBSIOBalance%")]
        restart.select(db, client, now, daily=False)
        assert db.execute("SELECT count(*) FROM restart").fetchone()[0] == 3


def test_restart_state_migration_preserves_pending_operations(tmp_path):
    restart = EbsRestart(tmp_path / "restart.db", [], Mock())
    with sqlite3.connect(restart.path) as db:
        db.execute("""
            CREATE TABLE restart (
                day TEXT, account TEXT, region TEXT, instance_id TEXT,
                instance_type TEXT, name TEXT, user_id TEXT,
                phase TEXT, deadline TEXT, finished_at TEXT, sent INTEGER DEFAULT 0,
                PRIMARY KEY (day, account, region, instance_id)
            )
        """)
        db.execute("""
            INSERT INTO restart (day, account, region, instance_id, phase)
            VALUES ('2026-12-23', '123', 'sa-east-1', 'i-pending', 'start')
        """)
        db.commit()
        restart.initialize(db)
        restart.initialize(db)
        assert db.execute("SELECT instance_id, phase, reason, sent FROM restart").fetchall() == [
            ("i-pending", "start", "daily", 0)
        ]


def test_emergency_schedule_keeps_daily_window(tmp_path, monkeypatch):
    now = datetime(2026, 12, 23, 6, 8, tzinfo=BRT)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    class SimulatedStop(Event):
        def wait(self, timeout=None):
            nonlocal now
            now += timedelta(seconds=timeout)
            if now >= datetime(2026, 12, 23, 6, 16, tzinfo=BRT):
                self.set()

    monkeypatch.setattr("cloudwatch_signoz.restart.datetime", Clock)
    client = Mock(target=SimpleNamespace(account="123", region="sa-east-1"))
    restart = EbsRestart(tmp_path / "restart.db", [client], Mock())
    restart.select = Mock()
    restart.run(SimulatedStop())
    assert [(call.args[2].strftime("%H:%M"), call.kwargs["daily"])
            for call in restart.select.call_args_list] == [
        ("06:08", False), ("06:10", True), ("06:15", False)
    ]
