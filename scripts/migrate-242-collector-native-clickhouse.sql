-- A site must explicitly enable native reporting. The controller validates all device IDs.
ALTER TABLE zenplus.collector_batches ADD COLUMN IF NOT EXISTS project UInt8 DEFAULT 0;
ALTER TABLE zenplus.collector_batches MODIFY SETTING non_replicated_deduplication_window=20000;

CREATE MATERIALIZED VIEW IF NOT EXISTS zenplus.collector_interface_mv TO zenplus.snmp_if_metrics AS
WITH JSONExtractRaw(item,'data') AS d
SELECT toUUIDOrZero(JSONExtractString(d,'device')) AS device_id,
    toUInt32(JSONExtractUInt(d,'index')) AS if_index,
    toDateTime64(JSONExtractUInt(item,'at'),3,'UTC') AS timestamp,
    JSONExtractUInt(d,'in_octets') AS in_octets,
    JSONExtractUInt(d,'out_octets') AS out_octets,
    JSONExtractUInt(d,'in_errors') AS in_errors,
    JSONExtractUInt(d,'out_errors') AS out_errors,
    JSONExtractUInt(d,'in_discards') AS in_discards,
    JSONExtractUInt(d,'out_discards') AS out_discards,
    toUInt8(JSONExtractUInt(d,'oper')) AS oper_status,
    JSONExtractFloat(d,'in_bps') AS in_bps, JSONExtractFloat(d,'out_bps') AS out_bps,
    toString(sensor_id) AS poller_id
FROM zenplus.collector_batches ARRAY JOIN JSONExtractArrayRaw(records) AS item
WHERE project=1 AND role='interfaces' AND JSONHas(d,'in_bps') AND JSONHas(d,'out_bps');

CREATE MATERIALIZED VIEW IF NOT EXISTS zenplus.collector_trap_mv TO zenplus.snmp_traps AS
WITH JSONExtractRaw(item,'data') AS d, JSONExtractString(item,'source') AS ip
SELECT toUUIDOrNull(JSONExtractString(d,'device')) AS device_id,
    toIPv4OrZero(ip) AS source_ip, ip AS source_ip_text,
    JSONExtractString(d,'trap') AS trap_oid, JSONExtractRaw(d,'oids') AS bindings,
    'info' AS severity, 'Remote SNMP trap' AS message,
    toDateTime64(JSONExtractUInt(item,'at'),3,'UTC') AS timestamp, toString(sensor_id) AS poller_id
FROM zenplus.collector_batches ARRAY JOIN JSONExtractArrayRaw(records) AS item
WHERE project=1 AND role='traps';

CREATE MATERIALIZED VIEW IF NOT EXISTS zenplus.collector_flow_mv TO zenplus.flow_records AS
WITH JSONExtractRaw(item,'data') AS d, JSONExtractString(item,'source') AS exporter,
    JSONExtractString(d,'src') AS src, JSONExtractString(d,'dst') AS dst
SELECT toDateTime64(JSONExtractUInt(item,'at'),3,'UTC') AS timestamp, received_at,
    toString(sensor_id) AS collector_id,
    toIPv4OrZero(exporter) AS exporter_ip, toIPv6OrZero(exporter) AS exporter_ip6,
    toIPv4OrZero(src) AS src_addr, toIPv4OrZero(dst) AS dst_addr,
    toIPv6OrZero(src) AS src_addr6, toIPv6OrZero(dst) AS dst_addr6,
    toUInt8(if(position(src,':')>0,6,4)) AS ip_version,
    if(role='sflow','sflow',if(JSONExtractUInt(d,'version')=10,'ipfix','netflow')) AS export_protocol,
    JSONExtractUInt(d,'version') AS flow_version,
    JSONExtractUInt(d,'sequence') AS flow_sequence,
    JSONExtractUInt(d,'sample') AS sampling_interval,
    JSONExtractUInt(d,'packets') AS packets,
    JSONExtractUInt(d,'bytes') AS bytes,
    JSONExtractUInt(d,'sport') AS src_port,
    JSONExtractUInt(d,'dport') AS dst_port,
    JSONExtractUInt(d,'proto') AS protocol,
    JSONExtractUInt(d,'input') AS input_if,
    JSONExtractUInt(d,'output') AS output_if,
    JSONExtractUInt(d,'domain') AS observation_domain,
    JSONExtractUInt(d,'flags') AS tcp_flags,
    JSONExtractUInt(d,'tos') AS tos,
    least(input_if,65535) AS input_snmp, least(output_if,65535) AS output_snmp
FROM zenplus.collector_batches ARRAY JOIN JSONExtractArrayRaw(records) AS item
WHERE project=1 AND role IN ('sflow','netflow');
