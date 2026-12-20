# TiDB primary with a local MySQL replica

## Target layout

```text
Customer website and application writes
                 |
                 v
             TiDB Cloud
                 |
      TiCDC changefeed (one way)
                 |
                 v
          Local MySQL replica

Admin/delivery offline edits -> existing durable action queue -> TiDB -> TiCDC -> MySQL
```

TiDB is the only writable application database. The hosted website and any online
portals connect through `DATABASE_URL` to TiDB. Local MySQL receives a delayed copy
of TiDB data for local reads and recovery. Do not point application writes at the
replica: TiCDC is one-way, so edits made directly on MySQL will not return to TiDB.

The existing offline action queue is a separate SQLite file. It queues supported
admin and delivery actions while disconnected, then applies them to TiDB after
connectivity returns. TiCDC then copies those committed changes to MySQL. This queue
does not replace database replication.

## Replication setup

1. Confirm that the TiDB deployment supports TiCDC changefeeds to a MySQL sink. TiDB
   Cloud documents this sink for Dedicated clusters; verify the required cluster
   version and availability in the account before setup.
2. Make the local MySQL service reachable from the TiDB changefeed service over a
   secured network path. The current Docker Compose port mapping exposes MySQL on the
   developer machine; it does not by itself make that machine reachable from TiDB
   Cloud. Prefer a managed/private network endpoint or a secured network tunnel.
3. Create a dedicated MySQL replication account with only the privileges needed to
   create/alter replicated tables and apply row inserts, updates, and deletes. Keep
   its password in the TiDB changefeed configuration, not in the repository.
4. Initialize the local replica from a consistent TiDB snapshot and align the
   changefeed start timestamp with that snapshot. Do not start incremental-only
   replication against an empty database and expect older rows to appear.
5. Create a TiCDC changefeed from the bakery schema in TiDB to the local MySQL
   database. Include all application tables that the website uses. Exclude TiDB
   system schemas. Confirm that DDL migrations are applied and replicated in the
   same order before enabling local reads.
6. Monitor changefeed state and replication lag. Treat a paused or failed changefeed
   as a stale replica; the website continues to use TiDB.

TiDB's official TiCDC guide covers MySQL sinks and changefeed setup:
<https://docs.pingcap.com/tidbcloud/changefeed-sink-to-mysql/>

The full-data plus incremental migration sequence is described at:
<https://docs.pingcap.com/tidb/stable/migrate-from-tidb-to-mysql/>

## Application configuration

Keep `DATABASE_URL` pointed at TiDB for every writable application deployment.
Keep the local MySQL replication credentials separate from the Flask application's
database configuration; the application must not dual-write to the replica.

For Docker Compose, run the TiDB-primary overlay after setting `DATABASE_URL` in
`.env` to the TiDB connection string:

```bash
docker compose -f docker-compose.yml -f docker-compose.tidb-primary.yml up --build
```

This directs all app containers and migrations to TiDB. The regular Compose file
without the overlay remains the standalone local-MySQL development setup.

The local Docker MySQL service in `docker-compose.yml` can be used as the replica
target only after a secure route from TiDB Cloud to that host has been configured.
By default it is a developer-local service, not a cloud-reachable replica endpoint.

## Before enabling the changefeed

- Confirm TiDB deployment type and cluster version.
- Provide a secure, reachable MySQL sink endpoint, database name, and TLS settings.
- Confirm that the local MySQL instance is empty or safe to initialize from TiDB.
- Decide whether local portals should continue reading TiDB online or switch to the
  replica for read-only access. Offline actions still queue and replay to TiDB.

