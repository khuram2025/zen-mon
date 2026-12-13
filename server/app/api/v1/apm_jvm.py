"""OTLP/HTTP JVM diagnostics. Only an allowlist of numeric metrics survives."""
from __future__ import annotations

import asyncio
import json
import math
import time
from collections import Counter

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.apm import authenticate_ingest_key
from app.api.v1.apm_ingest import decode_content_encoding
from app.api.v1.rum import _redis_client
from app.core.database import get_db

router = APIRouter(tags=["APM JVM"])


def _attrs(row):
    return {x.get("key"): x.get("value", {}).get("stringValue") for x in row.get("attributes", [])}


def _decode(raw, encoding, protobuf, env):
    decoded = decode_content_encoding(raw, encoding)
    if len(decoded) > 4 * 1024 * 1024:
        raise ValueError("metrics payload too large")
    if protobuf:
        data = MessageToDict(ExportMetricsServiceRequest.FromString(decoded))
    else:
        data = json.loads(decoded)
    samples = {}
    now = time.time()
    for resource in data.get("resourceMetrics", []):
        attrs = _attrs(resource.get("resource", {}))
        service = attrs.get("service.name")
        supplied = attrs.get("deployment.environment.name") or attrs.get("deployment.environment")
        if not service or len(service) > 255 or (supplied and supplied != env):
            raise ValueError("invalid service or environment")
        values = Counter()
        for scope in resource.get("scopeMetrics", []):
            for metric in scope.get("metrics", []):
                name = metric.get("name")
                if name not in {"jvm.memory.used", "jvm.thread.count", "jvm.gc.duration"}:
                    continue
                series = metric.get("gauge") or metric.get("sum") or metric.get("histogram") or {}
                for point in series.get("dataPoints", []):
                    if abs(int(point.get("timeUnixNano", 0)) / 1e9 - now) > 300:
                        continue
                    if name == "jvm.gc.duration":
                        values["gc_count"] += int(point.get("count", 0))
                        values["gc_ms"] += round(float(point.get("sum", 0)) * 1000, 2)
                    else:
                        value = float(point.get("asInt", point.get("asDouble", 0)))
                        if name == "jvm.thread.count":
                            values["threads"] += value
                        elif _attrs(point).get("jvm.memory.type") == "heap":
                            values["heap_bytes"] += value
        if not all(math.isfinite(v) and 0 <= v < 1e20 for v in values.values()):
            raise ValueError("invalid JVM metric")
        if values:
            samples[service] = {**values, "received": int(now)}
    if len(samples) > 100:
        raise ValueError("too many services")
    return samples


async def jvm_snapshot(service_id):
    try:
        client = await _redis_client()
        raw = await client.get(f"zp:apm:jvm:{service_id}") if client is not None else None
        return json.loads(raw) if raw else None
    except Exception:
        return None


@router.post("/api/v1/apm/jvm/metrics")
async def metrics(request: Request, authorization: str | None = Header(None), db: AsyncSession = Depends(get_db)):
    key = await authenticate_ingest_key(authorization or "", db, kind="sdk")
    if not key.get("env_name"):
        raise HTTPException(403, "An environment-specific SDK key is required")
    content = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    protobuf = content in {"application/x-protobuf", "application/protobuf"}
    if not protobuf and content != "application/json":
        raise HTTPException(415, "Expected OTLP protobuf or JSON")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 4 * 1024 * 1024:
            raise HTTPException(413, "Metrics batch exceeds 4 MiB")
        raw.extend(chunk)
    try:
        samples = await asyncio.to_thread(_decode, bytes(raw), request.headers.get("content-encoding"),
                                          protobuf, key["env_name"])
    except (ValueError, TypeError, LookupError, AttributeError, DecodeError, OverflowError) as exc:
        raise HTTPException(400, "Invalid OTLP JVM batch or environment") from exc
    if samples:
        rows = (await db.execute(text("""
            SELECT name,id FROM apm_services WHERE env_id=:env AND name=ANY(CAST(:names AS text[]))
        """), {"env": key["env_id"], "names": list(samples)})).all()
        if len(rows) != len(samples):
            raise HTTPException(422, "Register each application and environment before sending JVM metrics")
        try:
            client = await _redis_client()
            pipe = client.pipeline(transaction=False)
            for name, service_id in rows:
                pipe.set(f"zp:apm:jvm:{service_id}", json.dumps(samples[name]), ex=900)
            await pipe.execute()
        except Exception as exc:
            raise HTTPException(503, "JVM diagnostics storage unavailable") from exc
    return Response(content=b"" if protobuf else b"{}", media_type=content)
