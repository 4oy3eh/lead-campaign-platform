"""WZ 2025 run locks and the analysis service row.
"""

from __future__ import annotations

from psycopg2.extras import Json

from database.wz.base import WzStoreBase


class WzServiceLocks(WzStoreBase):
    """Session-level run locks and the ``wz_service`` request and state row."""

    #: Upper half of the session-level advisory lock a process holds on a WZ
    #: run configuration while it judges or submits for it. Two ``run``
    #: invocations of one configuration both read the queue before either
    #: records anything, so both would send (and pay for) the same documents.
    #: 0x575A524C spells "WZRL"; the lower half comes from the config_key.
    _WZ_RUN_LOCK = 0x575A524C

    @classmethod
    def _wz_run_lock_key(cls, config_key: str) -> int:
        """The bigint advisory lock key of a run configuration."""
        import hashlib

        low = int.from_bytes(
            hashlib.sha256(config_key.encode("utf-8")).digest()[:4], "big"
        )
        return (cls._WZ_RUN_LOCK << 32) | low

    def _wz_lock_call(self, function: str, config_key: str) -> bool:
        """Run one advisory-lock function and end the transaction it opened.

        Session-level advisory locks outlive the transaction, so ending it
        (as every WZ write does) keeps or releases nothing by accident.
        """
        with self._db.write_lock:
            cursor = self._db.connection.cursor()
            try:
                cursor.execute(
                    f"SELECT {function}(%s)", (self._wz_run_lock_key(config_key),)
                )
                result = bool(cursor.fetchone()[0])
                self._db.connection.commit()
                return result
            except BaseException:
                try:
                    self._db.connection.rollback()
                except Exception:
                    pass
                raise
            finally:
                cursor.close()

    def try_lock_wz_run(self, config_key: str) -> bool:
        """Claim a run configuration for this session, without waiting.

        A session-level advisory lock: it holds until :meth:`unlock_wz_run`
        or until the connection ends, so a crashed process frees it. A
        session that holds it already gets it again (and must release it as
        often).

        Args:
            config_key: The run's ``config_key``; the run need not exist yet.

        Returns:
            True when this session holds the lock now; False when another
            session does.
        """
        return self._wz_lock_call("pg_try_advisory_lock", config_key)

    def unlock_wz_run(self, config_key: str) -> bool:
        """Release one hold of :meth:`try_lock_wz_run`.

        Returns:
            False when this session did not hold the lock.
        """
        return self._wz_lock_call("pg_advisory_unlock", config_key)

    def wz_run_lock_holder(self, config_key: str) -> dict | None:
        """Which session holds a run configuration's lock, if any.

        Args:
            config_key: The run's ``config_key``.

        Returns:
            ``pid``, ``application_name``, ``client_addr`` and
            ``backend_start`` of the holder (None values where the server
            does not show them to this user), or None when nobody holds it.
        """
        key = self._wz_run_lock_key(config_key)
        rows = self._wz_read(
            """
            SELECT l.pid, a.application_name, host(a.client_addr) AS client_addr,
                   a.backend_start
            FROM pg_catalog.pg_locks l
            LEFT JOIN pg_catalog.pg_stat_activity a ON a.pid = l.pid
            WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
              AND l.classid = %s::bigint::oid AND l.objid = %s::bigint::oid
              AND l.database = (SELECT oid FROM pg_catalog.pg_database
                                WHERE datname = current_database())
            """,
            (key >> 32, key & 0xFFFFFFFF),
            dict_rows=True,
        )
        return rows[0] if rows else None

    # =========================================================================
    # WZ analysis service (enrichment.wz_classifier.service)
    # =========================================================================

    #: Advisory lock a running service holds for its whole life: one service
    #: per database. 0x575A5356 spells "WZSV".
    _WZ_SERVICE_LOCK = 0x575A5356

    #: Values the service reports in ``wz_service.state``.
    WZ_SERVICE_STATES: tuple[str, ...] = (
        "idle", "starting", "running", "stopping", "restarting", "stopped", "finished",
        "failed",
    )

    #: Columns :meth:`report_wz_service` may set.
    _WZ_SERVICE_REPORTED: tuple[str, ...] = (
        "state", "pid", "host", "started_at", "snapshot", "companies_updated",
        "spent_usd", "last_error",
    )

    def request_wz_service(self, selection: dict, budget_usd: float,
                           judge_profile: str) -> None:
        """Ask for the analysis to run: a new request, spending from zero.

        Args:
            selection: ``WZSelection`` fields as JSON-ready values.
            budget_usd: Budget for the whole request, across restarts.
            judge_profile: A key of ``batch.JUDGE_PROFILES``.
        """
        with self._wz_transaction() as cursor:
            cursor.execute(
                """
                INSERT INTO wz_service (id, desired, selection, budget_usd,
                                        judge_profile, requested_at, spent_usd,
                                        last_error, updated_at)
                VALUES (1, 'run', %s, %s, %s, clock_timestamp(), 0, NULL,
                        clock_timestamp())
                ON CONFLICT (id) DO UPDATE SET
                    desired = 'run', selection = EXCLUDED.selection,
                    budget_usd = EXCLUDED.budget_usd,
                    judge_profile = EXCLUDED.judge_profile,
                    requested_at = EXCLUDED.requested_at, spent_usd = 0,
                    last_error = NULL, updated_at = EXCLUDED.updated_at
                """,
                (Json(selection), budget_usd, judge_profile),
            )

    def set_wz_service_desired(self, desired: str) -> None:
        """Ask a running analysis to stop, or a stopped one to continue.

        Args:
            desired: ``run`` (continue the current request) or ``stop``.

        Raises:
            ValueError: Anything else.
        """
        if desired not in ("run", "stop"):
            raise ValueError(f"desired must be 'run' or 'stop', not {desired!r}")
        with self._wz_transaction() as cursor:
            cursor.execute(
                "UPDATE wz_service SET desired = %s, updated_at = clock_timestamp() "
                "WHERE id = 1", (desired,))

    def get_wz_service(self) -> dict | None:
        """The service row, with the server's view of its age.

        Returns:
            The row plus ``heartbeat_age_s`` (seconds since the last
            heartbeat, None before the first) and ``alive`` (a service process
            holds the service lock now); None when the table does not exist
            yet or holds no row.
        """
        with self._wz_transaction() as cursor:
            cursor.execute("SELECT to_regclass('wz_service') IS NOT NULL")
            if not cursor.fetchone()[0]:
                return None
            cursor.execute(
                """
                SELECT s.*,
                       EXTRACT(EPOCH FROM clock_timestamp() - s.heartbeat_at)
                           AS heartbeat_age_s,
                       EXISTS (SELECT 1 FROM pg_catalog.pg_locks l
                               WHERE l.locktype = 'advisory' AND l.granted
                                 AND l.objsubid = 1 AND l.classid = 0
                                 AND l.objid = %s::bigint::oid
                                 AND l.database = (
                                     SELECT oid FROM pg_catalog.pg_database
                                     WHERE datname = current_database()))
                           AS alive
                FROM wz_service s WHERE s.id = 1
                """,
                (self._WZ_SERVICE_LOCK,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            names = [column.name for column in cursor.description]
        service = dict(zip(names, row))
        for key in ("budget_usd", "spent_usd", "heartbeat_age_s"):
            if service.get(key) is not None:
                service[key] = float(service[key])
        return service

    def report_wz_service(self, heartbeat: bool = True, **fields) -> None:
        """Write what the running service reports.

        Args:
            heartbeat: Also stamp ``heartbeat_at``.
            **fields: Columns of :attr:`_WZ_SERVICE_REPORTED`; ``snapshot``
                is a dict.

        Raises:
            ValueError: An unknown column or state.
        """
        unknown = set(fields) - set(self._WZ_SERVICE_REPORTED)
        if unknown:
            raise ValueError(f"not reported by the service: {sorted(unknown)}")
        if "state" in fields and fields["state"] not in self.WZ_SERVICE_STATES:
            raise ValueError(f"unknown service state {fields['state']!r}")
        values = {key: Json(value) if key == "snapshot" else value
                  for key, value in fields.items()}
        sets = [f"{key} = %s" for key in values] + ["updated_at = clock_timestamp()"]
        if heartbeat:
            sets.append("heartbeat_at = clock_timestamp()")
        with self._wz_transaction() as cursor:
            cursor.execute(
                f"UPDATE wz_service SET {', '.join(sets)} WHERE id = 1",
                tuple(values.values()))

    def try_lock_wz_service(self) -> bool:
        """Claim the service lock for this session, without waiting.

        Held until the connection ends, so a crashed service frees it.

        Returns:
            True when this session holds it now; False when another does.
        """
        rows = self._wz_read("SELECT pg_try_advisory_lock(%s::bigint)",
                             (self._WZ_SERVICE_LOCK,))
        self._db.connection.commit()
        return bool(rows[0][0])
