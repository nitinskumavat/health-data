# Scaling to 5M records per tenant

The design stays simple: pollers put work on an SQS queue, workers merge it into Postgres, and
the API reads from Postgres.

**The real limit is the source.** Atlasyn allows 10 requests a second at 50 rows a page, so
reading 5M records takes almost three hours. A full pull can't keep data fresh within minutes.
We need Atlasyn to offer "changed since" queries or push updates. Until then, a nightly full
pull is the safety net.

**Queue.** One small poller per feed (50 to 400 feeds) sends each page to SQS. Workers merge
each page with a single insert-or-update statement. The newest event always wins, so message
order doesn't matter and SQS is enough; Kafka isn't needed.

**Backpressure.** If the queue backs up past a set limit, pollers skip their next run. Each
feed stays under 10 requests a second, and a 429 pauses that feed for as long as Atlasyn asks.
Workers write in small batches, so agent lookups never wait behind a long write.

**Retries.** A failed message is retried with growing waits. After five failures it moves to a
dead-letter queue and shows up in the admin view. Retrying is safe because every row is checked
by its hash, so processing a page twice changes nothing.

**Autoscaling on Kubernetes.** Workers scale on queue length and the age of the oldest message
(using KEDA). The API scales on CPU and response time, to keep lookups under 200 ms. Database
connections cap the worker count.

**What Postgres gives up.** One primary database takes all writes, so very large tenants will
eventually need their own database. Reads run a few minutes behind the source. Every source row
is kept for audit, so storage keeps growing and old data must be archived.
