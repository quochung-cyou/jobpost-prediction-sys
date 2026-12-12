CREATE DATABASE IF NOT EXISTS warehouse;

CREATE TABLE IF NOT EXISTS warehouse.label_events
(
    event_id          String,                          -- label:<label id> | review:<review id>
    kind              LowCardinality(String),          -- label | review
    job_id            String,
    label_id          UInt64,
    review_id         Nullable(UInt64),
    label             LowCardinality(String),          -- VIOLATING | ALLOWED | NEEDS_REVIEW (a review: the label reviewed)
    policy_sections   Array(LowCardinality(String)),   -- cited sections (a review: the analyst's)
    policy_version    LowCardinality(String),
    policy_epoch      UInt32,
    decided_by        LowCardinality(String),          -- e.g. tier2:claude-opus-5-5
    tier              LowCardinality(String),          -- tier0 | tier1 | tier2 | hold | ...
    confidence        Float64,
    risk_score        Nullable(Float64),               -- tier-0 risk
    cost_usd          Float64,                         -- model cost of the label
    tier1_cost_usd    Float64,
    tier2_cost_usd    Float64,
    tier0_latency_ms  Nullable(Float64),               -- NULL: the tier did not run
    tier1_latency_ms  Nullable(Float64),
    tier2_latency_ms  Nullable(Float64),
    engine_latency_ms Nullable(Float64),
    queue_wait_ms     Nullable(Float64),
    e2e_latency_ms    Nullable(Float64),               -- enqueue -> label written
    tiers             Array(LowCardinality(String)),   -- the tiers that ran
    cause             LowCardinality(String),          -- label | relabel | reuse | seed | review
    current           UInt8,                           -- the label became the posting's current label
    held              UInt8,                           -- stored beside a reviewed current label, which stayed current
    effective_label   LowCardinality(String),          -- what distribution acts on after the event ('' while pending)
    origin            String,
    lane              LowCardinality(String),
    source            LowCardinality(String),
    submitted_at      Nullable(DateTime64(3, 'UTC')),
    labeled_at        DateTime64(3, 'UTC'),
    event_at          DateTime64(3, 'UTC'),            -- labeled_at for a label, the review time for a review
    engine_hash       String,
    verdict           LowCardinality(String),          -- reviews: the analyst's label ('' for labels)
    overturned        UInt8,                           -- reviews: the analyst's label differs from the model's
    note_length       UInt32,                          -- reviews: characters in the note (never the note)
    kafka_partition   UInt32,
    kafka_offset      UInt64,
    ingested_at       DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree
PARTITION BY toYYYYMM(event_at)
ORDER BY (kind, event_id);

CREATE TABLE IF NOT EXISTS warehouse.label_events_errors
(
    received_at DateTime64(3, 'UTC') DEFAULT now64(3),
    topic       String,
    partition   UInt32,
    offset      UInt64,
    error       String,
    raw         String
)
ENGINE = MergeTree
ORDER BY (received_at, topic, partition, offset)
TTL toDateTime(received_at) + INTERVAL 30 DAY;

CREATE TABLE IF NOT EXISTS warehouse.label_events_queue
(
    raw String
)
ENGINE = Kafka
SETTINGS
    kafka_broker_list = 'kafka:9092',
    kafka_topic_list = 'labeler.label-events',
    kafka_group_name = 'clickhouse-warehouse',
    kafka_format = 'JSONAsString',
    kafka_num_consumers = 1,
    kafka_handle_error_mode = 'stream';

CREATE MATERIALIZED VIEW IF NOT EXISTS warehouse.label_events_mv TO warehouse.label_events AS
WITH JSONExtractRaw(raw, 'payload', 'payload') AS p
SELECT
    JSONExtractString(p, 'event_id')                                          AS event_id,
    JSONExtractString(p, 'kind')                                              AS kind,
    JSONExtractString(p, 'job_id')                                            AS job_id,
    JSONExtractUInt(p, 'label_id')                                            AS label_id,
    JSONExtract(p, 'review_id', 'Nullable(UInt64)')                           AS review_id,
    JSONExtractString(p, 'label')                                             AS label,
    JSONExtract(p, 'policy_sections', 'Array(String)')                        AS policy_sections,
    JSONExtractString(p, 'policy_version')                                    AS policy_version,
    toUInt32(JSONExtractUInt(p, 'policy_epoch'))                              AS policy_epoch,
    JSONExtractString(p, 'decided_by')                                        AS decided_by,
    JSONExtractString(p, 'tier')                                              AS tier,
    JSONExtractFloat(p, 'confidence')                                         AS confidence,
    JSONExtract(p, 'risk_score', 'Nullable(Float64)')                         AS risk_score,
    JSONExtractFloat(p, 'cost_usd')                                           AS cost_usd,
    JSONExtractFloat(p, 'tier1_cost_usd')                                     AS tier1_cost_usd,
    JSONExtractFloat(p, 'tier2_cost_usd')                                     AS tier2_cost_usd,
    JSONExtract(p, 'tier0_latency_ms', 'Nullable(Float64)')                   AS tier0_latency_ms,
    JSONExtract(p, 'tier1_latency_ms', 'Nullable(Float64)')                   AS tier1_latency_ms,
    JSONExtract(p, 'tier2_latency_ms', 'Nullable(Float64)')                   AS tier2_latency_ms,
    JSONExtract(p, 'engine_latency_ms', 'Nullable(Float64)')                  AS engine_latency_ms,
    JSONExtract(p, 'queue_wait_ms', 'Nullable(Float64)')                      AS queue_wait_ms,
    JSONExtract(p, 'e2e_latency_ms', 'Nullable(Float64)')                     AS e2e_latency_ms,
    JSONExtract(p, 'tiers', 'Array(String)')                                  AS tiers,
    JSONExtractString(p, 'cause')                                             AS cause,
    JSONExtractBool(p, 'current')                                             AS current,
    JSONExtractBool(p, 'held')                                                AS held,
    JSONExtractString(p, 'effective_label')                                   AS effective_label,
    JSONExtractString(p, 'origin')                                            AS origin,
    JSONExtractString(p, 'lane')                                              AS lane,
    JSONExtractString(p, 'source')                                            AS source,
    parseDateTime64BestEffortOrNull(JSONExtractString(p, 'submitted_at'), 3, 'UTC') AS submitted_at,
    parseDateTime64BestEffort(JSONExtractString(p, 'labeled_at'), 3, 'UTC')   AS labeled_at,
    parseDateTime64BestEffort(JSONExtractString(p, 'event_at'), 3, 'UTC')     AS event_at,
    JSONExtractString(p, 'engine_hash')                                       AS engine_hash,
    JSONExtractString(p, 'verdict')                                           AS verdict,
    JSONExtractBool(p, 'overturned')                                          AS overturned,
    toUInt32(JSONExtractUInt(p, 'note_length'))                               AS note_length,
    _partition                                                                AS kafka_partition,
    _offset                                                                   AS kafka_offset
FROM warehouse.label_events_queue
WHERE _error = ''
  AND JSONExtractString(raw, 'type') = 'label_event'
  AND JSONExtractString(raw, 'payload', 'type') IN ('label.written', 'review.written')
  AND JSONExtractString(raw, 'payload', 'payload', 'event_id') != ''
  AND JSONExtractString(raw, 'payload', 'payload', 'labeled_at') != ''
  AND JSONExtractString(raw, 'payload', 'payload', 'event_at') != '';

CREATE MATERIALIZED VIEW IF NOT EXISTS warehouse.label_events_errors_mv TO warehouse.label_events_errors AS
SELECT
    _topic                                                         AS topic,
    _partition                                                     AS partition,
    _offset                                                        AS offset,
    if(_error != '', _error, 'not a label_event envelope of a typed event, or a warehouse record without event_id, labeled_at or event_at') AS error,
    if(_error != '', _raw_message, raw)                            AS raw
FROM warehouse.label_events_queue
WHERE _error != ''
   OR JSONExtractString(raw, 'type') != 'label_event'
   OR JSONExtractString(raw, 'payload', 'type') = ''
   OR (JSONExtractString(raw, 'payload', 'type') IN ('label.written', 'review.written')
       AND (JSONExtractString(raw, 'payload', 'payload', 'event_id') = ''
            OR JSONExtractString(raw, 'payload', 'payload', 'labeled_at') = ''
            OR JSONExtractString(raw, 'payload', 'payload', 'event_at') = ''));

CREATE VIEW IF NOT EXISTS warehouse.labels AS
SELECT * FROM warehouse.label_events FINAL WHERE kind = 'label';

CREATE VIEW IF NOT EXISTS warehouse.reviews AS
SELECT * FROM warehouse.label_events FINAL WHERE kind = 'review';
