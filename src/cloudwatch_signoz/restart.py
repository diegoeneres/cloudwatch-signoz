from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from threading import Event

from botocore.exceptions import ClientError

from .aws import EBS_RESTART_TYPES, Instance, Sample

LOG = logging.getLogger(__name__)
BRT = timezone(timedelta(hours=-3), "BRT")
MAX_SAMPLE_AGE = timedelta(minutes=15)
EMERGENCY_INTERVAL = timedelta(minutes=5)


class EbsRestart:
    def __init__(self, path, clients, signoz):
        self.path = path
        self.clients = {(client.target.account, client.target.region): client for client in clients}
        self.signoz = signoz

    @staticmethod
    def initialize(db) -> None:
        with db:
            db.execute("BEGIN IMMEDIATE")
            columns = db.execute("PRAGMA table_info(restart)").fetchall()
            legacy = bool(columns) and "reason" not in {column[1] for column in columns}
            if legacy:
                db.execute("ALTER TABLE restart RENAME TO restart_legacy")
            db.execute("""
                CREATE TABLE IF NOT EXISTS restart (
                    day TEXT, account TEXT, region TEXT, instance_id TEXT,
                    instance_type TEXT, name TEXT, user_id TEXT,
                    phase TEXT, deadline TEXT, finished_at TEXT, sent INTEGER DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT 'daily'
                )
            """)
            if legacy:
                db.execute("""
                    INSERT INTO restart
                    (day, account, region, instance_id, instance_type, name, user_id,
                     phase, deadline, finished_at, sent)
                    SELECT day, account, region, instance_id, instance_type, name, user_id,
                           phase, deadline, finished_at, sent FROM restart_legacy
                """)
                db.execute("DROP TABLE restart_legacy")
            db.execute("""
                CREATE INDEX IF NOT EXISTS restart_instance
                ON restart (account, region, instance_id, day)
            """)

    def run(self, stop: Event) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            self.initialize(db)
            scanned = None
            next_emergency = datetime.min.replace(tzinfo=BRT)
            while not stop.is_set():
                now = datetime.now(BRT)
                day = now.date().isoformat()
                daily = (now.hour, now.minute) == (6, 10) and scanned != day
                if daily or now >= next_emergency:
                    if daily:
                        scanned = day
                    next_emergency = now + EMERGENCY_INTERVAL
                    for client in self.clients.values():
                        if stop.is_set():
                            break
                        try:
                            self.select(db, client, now, daily=daily)
                        except Exception:
                            LOG.exception("ebs_restart_selection_failed account=%s region=%s",
                                          client.target.account, client.target.region)
                self.advance(db, stop)
                stop.wait(10)

    def select(self, db, client, now: datetime, *, daily: bool = True) -> None:
        candidates = client.discover_restart_candidates()
        samples = client.collect(candidates, int(MAX_SAMPLE_AGE.total_seconds()), ("EBSIOBalance%",))
        deadline = (now.replace(hour=6, minute=15, second=0, microsecond=0)
                    if daily else now + EMERGENCY_INTERVAL).isoformat()
        eligible = queued = 0
        with db:
            for sample in samples:
                instance = sample.instance
                age = datetime.now(timezone.utc) - sample.timestamp
                if (sample.metric != "EBSIOBalance%" or instance.instance_type not in EBS_RESTART_TYPES
                        or not timedelta(0) <= age <= MAX_SAMPLE_AGE or not 0 <= sample.value <= 50):
                    continue
                emergency = sample.value < 2
                if not daily and not emergency:
                    continue
                reason = "emergency" if emergency else "daily"
                eligible += 1
                inserted = db.execute("""
                    INSERT INTO restart
                    (day, account, region, instance_id, instance_type, name, user_id, phase, deadline, reason)
                    SELECT ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?
                    WHERE NOT EXISTS (
                        SELECT 1 FROM restart WHERE account=? AND region=? AND instance_id=?
                        AND (
                            finished_at IS NULL
                            OR (? = 'daily' AND day = ?)
                            OR julianday(finished_at) >= julianday(?)
                        )
                    )
                """, (now.date().isoformat(), sample.account, sample.region, instance.instance_id,
                      instance.instance_type, instance.name, instance.user_id, deadline, reason,
                      sample.account, sample.region, instance.instance_id,
                      reason, now.date().isoformat(), sample.timestamp.isoformat()))
                queued += inserted.rowcount
        LOG.info(
            "ebs_restart_selection_completed day=%s account=%s region=%s candidates=%d "
            "samples=%d eligible=%d queued=%d mode=%s",
            now.date().isoformat(), client.target.account, client.target.region,
            len(candidates), len(samples), eligible, queued, "daily" if daily else "emergency",
        )

    def advance(self, db, stop: Event) -> None:
        rows = db.execute("SELECT rowid, * FROM restart WHERE finished_at IS NULL").fetchall()
        for row in rows:
            if stop.is_set():
                break
            client = self.clients.get((row["account"], row["region"]))
            try:
                if client is not None:
                    self.step(db, row["rowid"], client)
            except Exception:
                LOG.exception("ebs_restart_step_failed account=%s region=%s instance=%s phase=%s",
                              row["account"], row["region"], row["instance_id"], row["phase"])
        if not stop.is_set():
            self.publish(db)

    def publish(self, db) -> None:
        rows = db.execute("""
            SELECT rowid, * FROM restart WHERE sent=0 AND finished_at IS NOT NULL
            ORDER BY finished_at LIMIT 500
        """).fetchall()
        if not rows:
            return
        try:
            self.signoz.send([
                Sample(
                    row["account"], row["region"],
                    Instance(row["instance_id"], row["instance_type"], row["name"], row["user_id"]),
                    1.0, datetime.fromisoformat(row["finished_at"]), "EbsRestart", row["phase"],
                )
                for row in rows
            ])
        except Exception:
            LOG.exception("ebs_restart_metric_send_failed")
            return
        with db:
            db.executemany("UPDATE restart SET sent=1 WHERE rowid=?", [(row["rowid"],) for row in rows])

    def step(self, db, rowid: int, client) -> None:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM restart WHERE rowid=?", (rowid,)).fetchone()
            if row["finished_at"] is not None:
                return
            phase = row["phase"]
            instance_id = row["instance_id"]
            now = datetime.now(timezone.utc)
            try:
                state, instance_type, root_device = client.restart_instance_status(instance_id)
            except ClientError as error:
                if error.response["Error"]["Code"] != "InvalidInstanceID.NotFound":
                    raise
                state, instance_type, root_device = "terminated", "", ""
            if state in {"terminated", "shutting-down"} or (
                instance_type not in EBS_RESTART_TYPES or root_device != "ebs"
            ):
                phase = "failed"
            elif phase == "ready":
                phase = ("stop" if state == "running" and now < datetime.fromisoformat(row["deadline"])
                         else "failed")
            elif phase == "stop":
                if state == "running" and now < datetime.fromisoformat(row["deadline"]):
                    try:
                        client.ec2.stop_instances(InstanceIds=[instance_id])
                    except ClientError as error:
                        if error.response["Error"]["Code"] not in {
                            "UnauthorizedOperation", "OperationNotPermitted"
                        }:
                            raise
                        LOG.warning("ebs_restart_stop_denied instance=%s", instance_id)
                        phase = "failed"
                    else:
                        phase = "stopping"
                elif state == "stopping":
                    phase = "stopping"
                elif state == "stopped":
                    phase = "start"
                elif now >= datetime.fromisoformat(row["deadline"]):
                    phase = "failed"
            elif state == "stopped":
                if phase == "stopping":
                    # Persist the start phase before sending the request.
                    phase = "start"
                else:
                    client.ec2.start_instances(InstanceIds=[instance_id])
            elif phase == "start" and state == "running":
                phase = "success"
            elif phase == "stopping" and state == "running" and now >= datetime.fromisoformat(row["deadline"]):
                phase = "failed"
            finished_at = now.isoformat() if phase in {"success", "failed"} else None
            db.execute("UPDATE restart SET phase=?, finished_at=? WHERE rowid=?",
                       (phase, finished_at, rowid))
