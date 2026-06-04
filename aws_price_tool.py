#!/usr/bin/env python3
"""
Fetch, cache, and use AWS public price lists for local resource cost analysis.

The tool intentionally uses only Python's standard library so it can run on a
fresh workstation without package installation.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import textwrap
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


PRICE_BASE_URL = "https://pricing.us-east-1.amazonaws.com"
DEFAULT_CACHE_DIR = Path(".aws-price-cache")
DEFAULT_HOURS_PER_MONTH = 730
MAX_FULL_OUTPUT_LINES = 2000
TRUNCATED_OUTPUT_LINES = 100
DEFAULT_SCAN_SERVICES = ["ec2", "ebs", "rds", "s3", "lambda", "prepaid"]
DEFAULT_RESOURCE_CACHE_HOURS = 6
DEFAULT_PRICE_CACHE_HOURS = 24
DEFAULT_AWS_CONNECT_TIMEOUT = 3
DEFAULT_AWS_READ_TIMEOUT = 12
DEFAULT_AWS_MAX_ATTEMPTS = 1

OFFER_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}
PRICE_LOOKUP_CACHE: dict[
    tuple[str, str, tuple[tuple[str, str | None], ...]],
    tuple[str, str, str, str, float],
] = {}

SERVICE_ALIASES = {
    "ec2": "AmazonEC2",
    "ebs": "AmazonEC2",
    "rds": "AmazonRDS",
    "s3": "AmazonS3",
    "lambda": "AWSLambda",
    "elb": "AWSELB",
    "elbv2": "AWSELB",
    "cloudfront": "AmazonCloudFront",
    "dynamodb": "AmazonDynamoDB",
}

REGION_LOCATION_OVERRIDES = {
    "us-east-1": "US East (N. Virginia)",
    "us-east-2": "US East (Ohio)",
    "us-west-1": "US West (N. California)",
    "us-west-2": "US West (Oregon)",
    "af-south-1": "Africa (Cape Town)",
    "ap-east-1": "Asia Pacific (Hong Kong)",
    "ap-south-1": "Asia Pacific (Mumbai)",
    "ap-south-2": "Asia Pacific (Hyderabad)",
    "ap-southeast-1": "Asia Pacific (Singapore)",
    "ap-southeast-2": "Asia Pacific (Sydney)",
    "ap-southeast-3": "Asia Pacific (Jakarta)",
    "ap-southeast-4": "Asia Pacific (Melbourne)",
    "ap-southeast-5": "Asia Pacific (Malaysia)",
    "ap-southeast-7": "Asia Pacific (Thailand)",
    "ap-northeast-1": "Asia Pacific (Tokyo)",
    "ap-northeast-2": "Asia Pacific (Seoul)",
    "ap-northeast-3": "Asia Pacific (Osaka)",
    "ca-central-1": "Canada (Central)",
    "ca-west-1": "Canada West (Calgary)",
    "eu-central-1": "EU (Frankfurt)",
    "eu-central-2": "Europe (Zurich)",
    "eu-west-1": "EU (Ireland)",
    "eu-west-2": "EU (London)",
    "eu-west-3": "Europe (Paris)",
    "eu-south-1": "Europe (Milan)",
    "eu-south-2": "Europe (Spain)",
    "eu-north-1": "EU (Stockholm)",
    "il-central-1": "Israel (Tel Aviv)",
    "me-central-1": "Middle East (UAE)",
    "me-south-1": "Middle East (Bahrain)",
    "sa-east-1": "South America (Sao Paulo)",
    "us-gov-east-1": "AWS GovCloud (US-East)",
    "us-gov-west-1": "AWS GovCloud (US-West)",
}


class ToolError(Exception):
    pass


@dataclass
class PriceMatch:
    service: str
    region: str
    description: str
    unit: str
    usd: float
    usage_amount: float
    monthly_usd: float
    sku: str


@dataclass
class PeriodCost:
    full_month: float = 0.0
    month_to_date: float = 0.0
    today_to_now: float = 0.0
    today_projected: float = 0.0


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def iso_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat()
    text = str(value).strip()
    return text or None


def parse_datetime(value: Any) -> dt.datetime | None:
    text = iso_or_none(value)
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def month_bounds(moment: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def day_bounds(moment: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + dt.timedelta(days=1)


def hours_between(start: dt.datetime, end: dt.datetime) -> float:
    return max((end - start).total_seconds() / 3600, 0.0)


def normalize_service(value: str) -> str:
    return SERVICE_ALIASES.get(value.lower(), value)


def cache_path(cache_dir: Path, service: str, region: str | None = None) -> Path:
    if region:
        return cache_dir / service / f"{region}.json"
    return cache_dir / service / "global.json"


def meta_path(cache_dir: Path, service: str, region: str | None = None) -> Path:
    if region:
        return cache_dir / service / f"{region}.meta.json"
    return cache_dir / service / "global.meta.json"


def resource_cache_path(cache_dir: Path, service: str, region: str | None = None) -> Path:
    safe_region = region or "global"
    return cache_dir / "resources" / service / f"{safe_region}.json"


def is_fresh_timestamp(value: Any, max_age_hours: float) -> bool:
    if max_age_hours <= 0:
        return False
    timestamp = parse_datetime(value)
    if not timestamp:
        return False
    age = dt.datetime.now(dt.timezone.utc) - timestamp
    return age.total_seconds() <= max_age_hours * 3600


def read_cached_resource_shard(
    cache_dir: Path,
    service: str,
    region: str | None,
    max_age_hours: float,
) -> list[dict[str, Any]] | None:
    path = resource_cache_path(cache_dir, service, region)
    if not path.exists():
        return None
    data = read_json(path)
    if not isinstance(data, dict) or not is_fresh_timestamp(data.get("scannedAt"), max_age_hours):
        return None
    resources = data.get("resources")
    if not isinstance(resources, list):
        return None
    return [item for item in resources if isinstance(item, dict)]


def write_cached_resource_shard(
    cache_dir: Path,
    service: str,
    region: str | None,
    resources: list[dict[str, Any]],
) -> None:
    write_json(
        resource_cache_path(cache_dir, service, region),
        {"scannedAt": now_iso(), "service": service, "region": region, "resources": resources},
    )


def price_cache_is_fresh(cache_dir: Path, service: str, region: str | None, max_age_hours: float) -> bool:
    path = cache_path(cache_dir, service, region)
    meta = meta_path(cache_dir, service, region)
    if not path.exists() or not meta.exists():
        return False
    data = read_json(meta)
    return isinstance(data, dict) and is_fresh_timestamp(data.get("updatedAt"), max_age_hours)


def read_cached_regions(cache_dir: Path, max_age_hours: float) -> list[str] | None:
    path = cache_dir / "resources" / "regions.json"
    if not path.exists():
        return None
    data = read_json(path)
    if not isinstance(data, dict) or not is_fresh_timestamp(data.get("scannedAt"), max_age_hours):
        return None
    regions = data.get("regions")
    if not isinstance(regions, list):
        return None
    return [str(region) for region in regions if region]


def write_cached_regions(cache_dir: Path, regions: list[str]) -> None:
    write_json(cache_dir / "resources" / "regions.json", {"scannedAt": now_iso(), "regions": regions})


def fetch_json(url: str, timeout: int) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": "local-aws-price-tool/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ToolError(f"HTTP {exc.code}: {url}") from exc
    except urllib.error.URLError as exc:
        raise ToolError(f"Network error: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise ToolError(f"Invalid JSON from {url}: {exc}") from exc


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
    tmp_path.replace(path)


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    key_map = {
        "aws_access_key_id": "AWS_ACCESS_KEY_ID",
        "aws_secret_access_key": "AWS_SECRET_ACCESS_KEY",
        "aws_session_token": "AWS_SESSION_TOKEN",
        "aws_default_region": "AWS_DEFAULT_REGION",
        "aws_region": "AWS_DEFAULT_REGION",
    }
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            env_key = key_map.get(key.lower(), key)
            os.environ.setdefault(env_key, value)


def import_boto3() -> Any:
    try:
        import boto3  # type: ignore
    except ImportError as exc:
        raise ToolError("AWS resource scan requires boto3. Install it with: python3 -m pip install boto3") from exc
    return boto3


def create_aws_session(env_file: Path, profile: str | None, region: str | None) -> Any:
    load_env_file(env_file)
    boto3 = import_boto3()
    session_args: dict[str, str] = {}
    if profile:
        session_args["profile_name"] = profile
    session_args["region_name"] = region or os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
    return boto3.Session(**session_args)


def aws_client(session: Any, service: str, region: str | None = None) -> Any:
    try:
        from botocore.config import Config  # type: ignore
    except ImportError:
        config = None
    else:
        config = Config(
            connect_timeout=DEFAULT_AWS_CONNECT_TIMEOUT,
            read_timeout=DEFAULT_AWS_READ_TIMEOUT,
            retries={"max_attempts": DEFAULT_AWS_MAX_ATTEMPTS, "mode": "standard"},
        )
    kwargs: dict[str, Any] = {}
    if region:
        kwargs["region_name"] = region
    if config is not None:
        kwargs["config"] = config
    return session.client(service, **kwargs)


def offer_region_url(service: str, region: str) -> str:
    return f"{PRICE_BASE_URL}/offers/v1.0/aws/{service}/current/{region}/index.json"


def offer_global_url(service: str) -> str:
    return f"{PRICE_BASE_URL}/offers/v1.0/aws/{service}/current/index.json"


def update_price_cache(
    services: Iterable[str],
    regions: Iterable[str],
    cache_dir: Path,
    timeout: int,
    include_global: bool,
    max_age_hours: float = 0,
    force: bool = True,
) -> list[str]:
    lines: list[str] = []
    for service in [normalize_service(item) for item in services]:
        selected_regions = list(regions)
        if include_global or not selected_regions:
            url = offer_global_url(service)
            if not force and price_cache_is_fresh(cache_dir, service, None, max_age_hours):
                lines.append(f"cached service={service} scope=global")
                continue
            data = fetch_json(url, timeout)
            write_json(cache_path(cache_dir, service), data)
            write_json(
                meta_path(cache_dir, service),
                {"service": service, "region": None, "source": url, "updatedAt": now_iso()},
            )
            lines.append(f"updated service={service} scope=global products={len(data.get('products', {}))}")

        for region in selected_regions:
            url = offer_region_url(service, region)
            if not force and price_cache_is_fresh(cache_dir, service, region, max_age_hours):
                lines.append(f"cached service={service} region={region}")
                continue
            data = fetch_json(url, timeout)
            write_json(cache_path(cache_dir, service, region), data)
            write_json(
                meta_path(cache_dir, service, region),
                {"service": service, "region": region, "source": url, "updatedAt": now_iso()},
            )
            lines.append(f"updated service={service} region={region} products={len(data.get('products', {}))}")
    return lines


def paginate(client: Any, operation: str, **kwargs: Any) -> Iterable[dict[str, Any]]:
    if client.can_paginate(operation):
        paginator = client.get_paginator(operation)
        yield from paginator.paginate(**kwargs)
        return
    method = getattr(client, operation)
    yield method(**kwargs)


def discover_regions(session: Any, fallback_region: str) -> list[str]:
    client = aws_client(session, "ec2", fallback_region)
    response = client.describe_regions(AllRegions=False)
    return sorted(region["RegionName"] for region in response.get("Regions", []))


def scan_ec2_instances(session: Any, region: str) -> list[dict[str, Any]]:
    client = aws_client(session, "ec2", region)
    resources: list[dict[str, Any]] = []
    filters = [{"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}]
    for page in paginate(client, "describe_instances", Filters=filters):
        for reservation in page.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                state = (instance.get("State") or {}).get("Name", "unknown")
                platform = instance.get("PlatformDetails") or instance.get("Platform") or "Linux/UNIX"
                operating_system = "Windows" if "windows" in str(platform).lower() else "Linux"
                tenancy = (instance.get("Placement") or {}).get("Tenancy", "default")
                resources.append(
                    {
                        "service": "ec2",
                        "resourceType": "instance",
                        "resourceId": instance.get("InstanceId"),
                        "region": region,
                        "instanceType": instance.get("InstanceType"),
                        "operatingSystem": operating_system,
                        "tenancy": "Shared" if tenancy == "default" else str(tenancy).title(),
                        "preInstalledSw": "NA",
                        "capacitystatus": "Used",
                        "state": state,
                        "billingModel": "postpaid",
                        "createdAt": iso_or_none(instance.get("LaunchTime")),
                        "quantity": 1,
                        "hours": DEFAULT_HOURS_PER_MONTH if state == "running" else 0,
                    }
                )
    return resources


def scan_ebs_volumes(session: Any, region: str) -> list[dict[str, Any]]:
    client = aws_client(session, "ec2", region)
    resources: list[dict[str, Any]] = []
    for page in paginate(client, "describe_volumes"):
        for volume in page.get("Volumes", []):
            volume_api_name = volume.get("VolumeType")
            resources.append(
                {
                    "service": "ec2",
                    "resourceType": "ebs-volume",
                    "resourceId": volume.get("VolumeId"),
                    "region": region,
                    "volumeType": "General Purpose" if volume_api_name in {"gp2", "gp3"} else None,
                    "volumeApiName": volume_api_name,
                    "sizeGb": volume.get("Size", 0),
                    "iops": volume.get("Iops"),
                    "throughput": volume.get("Throughput"),
                    "state": volume.get("State"),
                    "billingModel": "postpaid",
                    "createdAt": iso_or_none(volume.get("CreateTime")),
                    "quantity": 1,
                }
            )
    return resources


def rds_engine_name(engine: str | None) -> str | None:
    if not engine:
        return None
    mapping = {
        "mysql": "MySQL",
        "postgres": "PostgreSQL",
        "mariadb": "MariaDB",
        "oracle-se2": "Oracle",
        "oracle-ee": "Oracle",
        "sqlserver-ex": "SQL Server",
        "sqlserver-web": "SQL Server",
        "sqlserver-se": "SQL Server",
        "sqlserver-ee": "SQL Server",
    }
    return mapping.get(engine, engine)


def rds_license_model(value: str | None) -> str:
    if not value:
        return "No license required"
    lowered = value.lower()
    if lowered in {"general-public-license", "postgresql-license"}:
        return "No license required"
    if lowered == "license-included":
        return "License included"
    if lowered == "bring-your-own-license":
        return "Bring your own license"
    return value


def scan_rds_instances(session: Any, region: str) -> list[dict[str, Any]]:
    client = aws_client(session, "rds", region)
    resources: list[dict[str, Any]] = []
    for page in paginate(client, "describe_db_instances"):
        for instance in page.get("DBInstances", []):
            resources.append(
                {
                    "service": "rds",
                    "resourceType": "db-instance",
                    "resourceId": instance.get("DBInstanceIdentifier"),
                    "region": region,
                    "dbInstanceClass": instance.get("DBInstanceClass"),
                    "databaseEngine": rds_engine_name(instance.get("Engine")),
                    "deploymentOption": "Multi-AZ" if instance.get("MultiAZ") else "Single-AZ",
                    "licenseModel": rds_license_model(instance.get("LicenseModel")),
                    "storageGb": instance.get("AllocatedStorage"),
                    "state": instance.get("DBInstanceStatus"),
                    "billingModel": "postpaid",
                    "createdAt": iso_or_none(instance.get("InstanceCreateTime")),
                    "quantity": 1,
                    "hours": DEFAULT_HOURS_PER_MONTH if instance.get("DBInstanceStatus") == "available" else 0,
                }
            )
    return resources


def bucket_region(client: Any, bucket_name: str) -> str:
    response = client.get_bucket_location(Bucket=bucket_name)
    location = response.get("LocationConstraint")
    if location in (None, ""):
        return "us-east-1"
    if location == "EU":
        return "eu-west-1"
    return str(location)


def scan_s3_buckets(session: Any) -> list[dict[str, Any]]:
    client = aws_client(session, "s3")
    resources: list[dict[str, Any]] = []
    for bucket in client.list_buckets().get("Buckets", []):
        name = bucket.get("Name")
        if not name:
            continue
        try:
            region = bucket_region(client, name)
        except Exception as exc:
            region = "unknown"
            error = str(exc)
        else:
            error = None
        resources.append(
            {
                "service": "s3",
                "resourceType": "bucket",
                "resourceId": name,
                "region": region,
                "storageClass": "General Purpose",
                "sizeGb": 0,
                "quantity": 1,
                "billingModel": "postpaid",
                "createdAt": iso_or_none(bucket.get("CreationDate")),
                "scanNote": "S3 bucket size is not collected by ListBuckets; add sizeGb from inventory or CloudWatch for cost.",
                "scanError": error,
            }
        )
    return resources


def scan_lambda_functions(session: Any, region: str) -> list[dict[str, Any]]:
    client = aws_client(session, "lambda", region)
    resources: list[dict[str, Any]] = []
    for page in paginate(client, "list_functions"):
        for fn in page.get("Functions", []):
            resources.append(
                {
                    "service": "lambda",
                    "resourceType": "function",
                    "resourceId": fn.get("FunctionName"),
                    "region": region,
                    "memoryMb": fn.get("MemorySize"),
                    "timeoutSeconds": fn.get("Timeout"),
                    "runtime": fn.get("Runtime"),
                    "billingModel": "postpaid",
                    "createdAt": None,
                    "quantity": 0,
                    "scanNote": "Lambda cost needs request count and duration metrics; inventory only is recorded here.",
                }
            )
    return resources


def scan_ec2_reserved_instances(session: Any, region: str) -> list[dict[str, Any]]:
    client = aws_client(session, "ec2", region)
    resources: list[dict[str, Any]] = []
    for page in paginate(client, "describe_reserved_instances"):
        for item in page.get("ReservedInstances", []):
            state = item.get("State")
            if state not in {"active", "payment-pending", "retired"}:
                continue
            start = parse_datetime(item.get("Start"))
            duration_hours = to_float(item.get("Duration"), 0) / 3600
            end = start + dt.timedelta(hours=duration_hours) if start and duration_hours else None
            fixed_price = to_float(item.get("FixedPrice"), 0)
            usage_price = to_float(item.get("UsagePrice"), 0)
            recurring = sum(
                to_float(charge.get("Amount"), 0)
                for charge in item.get("RecurringCharges", [])
                if charge.get("Frequency") == "Hourly"
            )
            resources.append(
                {
                    "service": "ec2",
                    "resourceType": "reserved-instance",
                    "resourceId": item.get("ReservedInstancesId"),
                    "region": region,
                    "instanceType": item.get("InstanceType"),
                    "state": state,
                    "billingModel": "prepaid",
                    "paymentOption": item.get("OfferingType"),
                    "createdAt": iso_or_none(start),
                    "endAt": iso_or_none(end),
                    "durationHours": duration_hours,
                    "upfrontUsd": fixed_price,
                    "hourlyCommitmentUsd": usage_price + recurring,
                    "quantity": item.get("InstanceCount", 1),
                }
            )
    return resources


def scan_rds_reserved_instances(session: Any, region: str) -> list[dict[str, Any]]:
    client = aws_client(session, "rds", region)
    resources: list[dict[str, Any]] = []
    for page in paginate(client, "describe_reserved_db_instances"):
        for item in page.get("ReservedDBInstances", []):
            state = item.get("State")
            start = parse_datetime(item.get("StartTime"))
            duration_hours = to_float(item.get("Duration"), 0) / 3600
            end = start + dt.timedelta(hours=duration_hours) if start and duration_hours else None
            recurring = sum(
                to_float(charge.get("RecurringChargeAmount"), 0)
                for charge in item.get("RecurringCharges", [])
                if charge.get("RecurringChargeFrequency") == "Hourly"
            )
            resources.append(
                {
                    "service": "rds",
                    "resourceType": "reserved-db-instance",
                    "resourceId": item.get("ReservedDBInstanceId"),
                    "region": region,
                    "dbInstanceClass": item.get("DBInstanceClass"),
                    "databaseEngine": rds_engine_name(item.get("ProductDescription")),
                    "state": state,
                    "billingModel": "prepaid",
                    "paymentOption": item.get("OfferingType"),
                    "createdAt": iso_or_none(start),
                    "endAt": iso_or_none(end),
                    "durationHours": duration_hours,
                    "upfrontUsd": to_float(item.get("FixedPrice"), 0),
                    "hourlyCommitmentUsd": to_float(item.get("UsagePrice"), 0) + recurring,
                    "quantity": item.get("DBInstanceCount", 1),
                }
            )
    return resources


def scan_savings_plans(session: Any, region: str) -> list[dict[str, Any]]:
    client = aws_client(session, "savingsplans", region)
    resources: list[dict[str, Any]] = []
    for page in paginate(client, "describe_savings_plans", states=["active", "queued"]):
        for item in page.get("savingsPlans", []):
            resources.append(
                {
                    "service": "savingsplans",
                    "resourceType": "savings-plan",
                    "resourceId": item.get("savingsPlanId"),
                    "region": region,
                    "state": item.get("state"),
                    "billingModel": "prepaid",
                    "paymentOption": item.get("paymentOption"),
                    "createdAt": iso_or_none(item.get("start")),
                    "endAt": iso_or_none(item.get("end")),
                    "upfrontUsd": to_float(item.get("upfrontPaymentAmount"), 0),
                    "hourlyCommitmentUsd": to_float(item.get("commitment"), 0),
                    "quantity": 1,
                    "description": item.get("description") or item.get("savingsPlanType"),
                }
            )
    return resources


def scan_aws_resources(
    env_file: Path,
    profile: str | None,
    regions: list[str],
    excluded_regions: list[str],
    services: list[str],
    cache_dir: Path,
    resource_cache_hours: float,
    full_refresh: bool,
    cache_lines: list[str] | None = None,
) -> list[dict[str, Any]]:
    cache_lines = cache_lines if cache_lines is not None else []
    default_region = regions[0] if regions else os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
    session = create_aws_session(env_file, profile, default_region)
    selected_services = {service.lower() for service in services}
    resources: list[dict[str, Any]] = []
    if regions:
        selected_regions = regions
    else:
        try:
            selected_regions = discover_regions(session, default_region)
        except Exception as exc:
            selected_regions = [default_region]
            resources.append(
                {
                    "service": "ec2",
                    "resourceType": "scan-error",
                    "resourceId": "discover-regions",
                    "region": default_region,
                    "quantity": 0,
                    "scanError": f"failed to discover enabled regions, fell back to {default_region}: {exc}",
                }
            )
    selected_regions = exclude_regions(selected_regions, excluded_regions)

    if "s3" in selected_services:
        cached = None if full_refresh else read_cached_resource_shard(cache_dir, "s3", None, resource_cache_hours)
        if cached is not None:
            resources.extend(cached)
            cache_lines.append(f"resource_cache hit service=s3 scope=global resources={len(cached)}")
        else:
            try:
                scanned = scan_s3_buckets(session)
            except Exception as exc:
                scanned = [
                    {
                        "service": "s3",
                        "resourceType": "scan-error",
                        "resourceId": "s3",
                        "region": "global",
                        "quantity": 0,
                        "scanError": str(exc),
                    }
                ]
            resources.extend(scanned)
            if has_non_error_resources(scanned):
                write_cached_resource_shard(cache_dir, "s3", None, scanned)
            cache_lines.append(f"resource_cache miss service=s3 scope=global resources={len(scanned)}")

    for region in selected_regions:
        regional_scanners = {
            "ec2": scan_ec2_instances,
            "ebs": scan_ebs_volumes,
            "rds": scan_rds_instances,
            "lambda": scan_lambda_functions,
        }
        for service, scanner in regional_scanners.items():
            if service not in selected_services:
                continue
            cached = None if full_refresh else read_cached_resource_shard(cache_dir, service, region, resource_cache_hours)
            if cached is not None:
                resources.extend(cached)
                cache_lines.append(f"resource_cache hit service={service} region={region} resources={len(cached)}")
                continue
            try:
                scanned = scanner(session, region)
            except Exception as exc:
                scanned = [
                    {
                        "service": service,
                        "resourceType": "scan-error",
                        "resourceId": service,
                        "region": region,
                        "quantity": 0,
                        "scanError": str(exc),
                    }
                ]
            resources.extend(scanned)
            if has_non_error_resources(scanned):
                write_cached_resource_shard(cache_dir, service, region, scanned)
            cache_lines.append(f"resource_cache miss service={service} region={region} resources={len(scanned)}")
        if "prepaid" in selected_services:
            prepaid_scanners = {
                "ec2-reserved": scan_ec2_reserved_instances,
                "rds-reserved": scan_rds_reserved_instances,
            }
            for service, scanner in prepaid_scanners.items():
                cached = None if full_refresh else read_cached_resource_shard(cache_dir, service, region, resource_cache_hours)
                if cached is not None:
                    resources.extend(cached)
                    cache_lines.append(f"resource_cache hit service={service} region={region} resources={len(cached)}")
                    continue
                try:
                    scanned = scanner(session, region)
                except Exception as exc:
                    scanned = [
                        {
                            "service": service,
                            "resourceType": "scan-error",
                            "resourceId": service,
                            "region": region,
                            "quantity": 0,
                            "billingModel": "prepaid",
                            "scanError": str(exc),
                        }
                    ]
                resources.extend(scanned)
                if has_non_error_resources(scanned):
                    write_cached_resource_shard(cache_dir, service, region, scanned)
                cache_lines.append(f"resource_cache miss service={service} region={region} resources={len(scanned)}")
    if "prepaid" in selected_services:
        cached = None if full_refresh else read_cached_resource_shard(cache_dir, "savingsplans", None, resource_cache_hours)
        if cached is not None:
            resources.extend(cached)
            cache_lines.append(f"resource_cache hit service=savingsplans scope=global resources={len(cached)}")
        else:
            try:
                scanned = scan_savings_plans(session, default_region)
            except Exception as exc:
                scanned = [
                    {
                        "service": "savingsplans",
                        "resourceType": "scan-error",
                        "resourceId": "savingsplans",
                        "region": default_region,
                        "quantity": 0,
                        "billingModel": "prepaid",
                        "scanError": str(exc),
                    }
                ]
            resources.extend(scanned)
            if has_non_error_resources(scanned):
                write_cached_resource_shard(cache_dir, "savingsplans", None, scanned)
            cache_lines.append(f"resource_cache miss service=savingsplans scope=global resources={len(scanned)}")
    return resources


def summarize_scan(resources: list[dict[str, Any]]) -> list[str]:
    lines = ["service\tresource_type\tbilling\tregion\tresource_id\tstate\tcreated_at\tdetails"]
    for item in resources:
        details = []
        for key in (
            "instanceType",
            "volumeApiName",
            "sizeGb",
            "dbInstanceClass",
            "databaseEngine",
            "memoryMb",
            "paymentOption",
            "hourlyCommitmentUsd",
            "upfrontUsd",
        ):
            value = item.get(key)
            if value not in (None, ""):
                details.append(f"{key}={value}")
        note = item.get("scanNote")
        if note:
            details.append(f"note={note}")
        error = item.get("scanError")
        if error:
            details.append(f"error={error}")
        lines.append(
            f"{item.get('service', '')}\t{item.get('resourceType', '')}\t{item.get('billingModel', '')}\t"
            f"{item.get('region', '')}\t{item.get('resourceId', '')}\t{item.get('state', '')}\t"
            f"{item.get('createdAt', '')}\t{'; '.join(details)}"
        )
    return lines


def has_non_error_resources(resources: list[dict[str, Any]]) -> bool:
    return any(item.get("resourceType") != "scan-error" for item in resources)


def list_cached(cache_dir: Path) -> list[str]:
    lines = ["service\tregion\tupdated_at\tproducts\tsource"]
    for meta in sorted(cache_dir.glob("*/*.meta.json")):
        data = read_json(meta)
        service = data["service"]
        region = data.get("region") or "global"
        price_file = cache_path(cache_dir, service, None if region == "global" else region)
        products = "missing"
        if price_file.exists():
            products = str(len(read_json(price_file).get("products", {})))
        lines.append(f"{service}\t{region}\t{data.get('updatedAt', '-')}\t{products}\t{data.get('source', '-')}")
    return lines


def load_resources(path: Path) -> list[dict[str, Any]]:
    data = read_json(path)
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("resources", "Resources", "items", "Items", "instances", "Instances"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return [data]
    raise ToolError("Resource file must be a JSON object or array.")


def find_resource_value(resource: dict[str, Any], *names: str) -> Any:
    lower_names = {name.lower() for name in names}
    for key, value in resource.items():
        if key.lower() in lower_names:
            return value
    for container_key in ("attributes", "Attributes", "tags", "Tags", "properties", "Properties"):
        nested = resource.get(container_key)
        if isinstance(nested, dict):
            for key, value in nested.items():
                if key.lower() in lower_names:
                    return value
    return None


def clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def to_float(value: Any, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def region_to_location(region: str) -> str:
    return REGION_LOCATION_OVERRIDES.get(region, region)


def product_attributes(product: dict[str, Any]) -> dict[str, str]:
    attrs = product.get("attributes") or {}
    merged = {str(k): str(v) for k, v in attrs.items() if v is not None}
    for key in ("productFamily", "sku"):
        value = product.get(key)
        if value is not None:
            merged[key] = str(value)
    return merged


def product_matches(attrs: dict[str, str], expected: dict[str, str | None]) -> bool:
    for key, value in expected.items():
        if value is None:
            continue
        actual = attrs.get(key)
        if actual is None or actual.lower() != value.lower():
            return False
    return True


def first_ondemand_price(offer: dict[str, Any], sku: str) -> tuple[str, str, float] | None:
    sku_terms = (offer.get("terms") or {}).get("OnDemand", {}).get(sku, {})
    for term in sku_terms.values():
        for dimension in (term.get("priceDimensions") or {}).values():
            price_per_unit = (dimension.get("pricePerUnit") or {}).get("USD")
            if price_per_unit is None:
                continue
            try:
                price = float(price_per_unit)
            except ValueError:
                continue
            if price <= 0:
                continue
            return (
                str(dimension.get("description") or term.get("offerTermCode") or sku),
                str(dimension.get("unit") or ""),
                price,
            )
    return None


def load_offer(cache_dir: Path, service: str, region: str) -> dict[str, Any]:
    cache_key = (str(cache_dir), service, region)
    cached = OFFER_CACHE.get(cache_key)
    if cached is not None:
        return cached
    regional = cache_path(cache_dir, service, region)
    if regional.exists():
        offer = read_json(regional)
        OFFER_CACHE[cache_key] = offer
        return offer
    global_file = cache_path(cache_dir, service)
    if global_file.exists():
        offer = read_json(global_file)
        OFFER_CACHE[cache_key] = offer
        return offer
    raise ToolError(
        f"Missing cache for service={service} region={region}. Run: "
        f"python3 aws_price_tool.py update --service {service} --region {region}"
    )


def matcher_cache_key(matcher: dict[str, str | None]) -> tuple[tuple[str, str | None], ...]:
    return tuple(sorted(matcher.items()))


def infer_matcher(resource: dict[str, Any], service: str, region: str) -> tuple[dict[str, str | None], float, str]:
    location = clean_str(find_resource_value(resource, "location")) or region_to_location(region)
    quantity = to_float(find_resource_value(resource, "quantity", "count"), 1)
    monthly_hours = to_float(find_resource_value(resource, "hours", "monthlyHours"), DEFAULT_HOURS_PER_MONTH)

    if service == "AmazonEC2":
        instance_type = clean_str(find_resource_value(resource, "instanceType", "InstanceType"))
        volume_type = clean_str(find_resource_value(resource, "volumeType", "VolumeType"))
        if instance_type:
            matcher = {
                "instanceType": instance_type,
                "location": location,
                "tenancy": clean_str(find_resource_value(resource, "tenancy")) or "Shared",
                "operatingSystem": clean_str(find_resource_value(resource, "operatingSystem", "platform")) or "Linux",
                "preInstalledSw": clean_str(find_resource_value(resource, "preInstalledSw")) or "NA",
                "capacitystatus": clean_str(find_resource_value(resource, "capacitystatus")) or "Used",
            }
            return matcher, quantity * monthly_hours, "EC2 instance hours"
        if volume_type:
            size_gb = to_float(find_resource_value(resource, "size", "sizeGb", "volumeSize"), 1)
            matcher = {
                "volumeType": volume_type,
                "volumeApiName": clean_str(find_resource_value(resource, "volumeApiName")),
                "location": location,
                "productFamily": "Storage",
            }
            return matcher, quantity * size_gb, "EBS GB-month"

    if service == "AmazonRDS":
        matcher = {
            "instanceType": clean_str(find_resource_value(resource, "instanceType", "dbInstanceClass")),
            "databaseEngine": clean_str(find_resource_value(resource, "databaseEngine", "engine")) or "MySQL",
            "deploymentOption": clean_str(find_resource_value(resource, "deploymentOption")) or "Single-AZ",
            "licenseModel": clean_str(find_resource_value(resource, "licenseModel")) or "No license required",
            "location": location,
        }
        return matcher, quantity * monthly_hours, "RDS instance hours"

    if service == "AmazonS3":
        size_gb = to_float(find_resource_value(resource, "size", "sizeGb", "storageGb"), 0)
        matcher = {
            "location": location,
            "productFamily": "Storage",
            "storageClass": clean_str(find_resource_value(resource, "storageClass")) or "General Purpose",
        }
        return matcher, quantity * size_gb, "S3 GB-month"

    matcher: dict[str, str | None] = {"location": location}
    for key in ("instanceType", "volumeType", "databaseEngine", "storageClass", "group", "usagetype", "operation"):
        value = clean_str(find_resource_value(resource, key))
        if value:
            matcher[key] = value
    return matcher, quantity, "generic usage"


def match_price(resource: dict[str, Any], cache_dir: Path) -> PriceMatch:
    service = normalize_service(clean_str(find_resource_value(resource, "service", "Service")) or "AmazonEC2")
    region = clean_str(find_resource_value(resource, "region", "Region")) or "us-east-1"
    offer = load_offer(cache_dir, service, region)
    matcher, usage_amount, usage_label = infer_matcher(resource, service, region)
    lookup_key = (service, region, matcher_cache_key(matcher))
    cached_lookup = PRICE_LOOKUP_CACHE.get(lookup_key)
    if cached_lookup is not None:
        sku, product_name, description, unit, usd = cached_lookup
        return PriceMatch(
            service=service,
            region=region,
            description=f"{product_name} | {description}",
            unit=unit,
            usd=usd,
            usage_amount=usage_amount,
            monthly_usd=usd * usage_amount,
            sku=sku,
        )

    candidates: list[tuple[str, dict[str, str], tuple[str, str, float]]] = []
    for sku, product in (offer.get("products") or {}).items():
        attrs = product_attributes(product)
        if product_matches(attrs, matcher):
            price = first_ondemand_price(offer, sku)
            if price:
                candidates.append((sku, attrs, price))

    if not candidates:
        expected = ", ".join(f"{key}={value}" for key, value in matcher.items() if value is not None)
        raise ToolError(f"no price match for service={service} region={region} ({expected})")

    sku, attrs, price = candidates[0]
    description, unit, usd = price
    monthly = usd * usage_amount
    product_name = attrs.get("instanceType") or attrs.get("volumeType") or attrs.get("usagetype") or usage_label
    PRICE_LOOKUP_CACHE[lookup_key] = (sku, product_name, description, unit, usd)
    return PriceMatch(
        service=service,
        region=region,
        description=f"{product_name} | {description}",
        unit=unit,
        usd=usd,
        usage_amount=usage_amount,
        monthly_usd=monthly,
        sku=sku,
    )


def is_billable_postpaid(resource: dict[str, Any]) -> bool:
    if resource.get("billingModel") == "prepaid":
        return False
    if resource.get("resourceType") == "scan-error":
        return False
    resource_type = clean_str(resource.get("resourceType"))
    state = clean_str(resource.get("state"))
    if resource_type == "instance":
        return state == "running"
    if resource_type == "db-instance":
        return state == "available"
    if resource_type in {"ebs-volume", "bucket"}:
        return True
    if resource_type in {"function"}:
        return to_float(resource.get("quantity"), 0) > 0
    if not resource_type:
        service = normalize_service(clean_str(find_resource_value(resource, "service", "Service")) or "AmazonEC2")
        if find_resource_value(resource, "instanceType", "InstanceType"):
            return state in {None, "", "running"}
        if find_resource_value(resource, "dbInstanceClass", "instanceType"):
            return state in {None, "", "available"}
        if service == "AmazonEC2" and (
            find_resource_value(resource, "volumeType", "VolumeType")
            or find_resource_value(resource, "size", "sizeGb", "storageGb", "volumeSize")
        ):
            return True
        if service == "AmazonS3" and find_resource_value(resource, "size", "sizeGb", "storageGb"):
            return True
    return to_float(resource.get("quantity"), 0) > 0


def describe_unpriced_resource(resource: dict[str, Any]) -> str:
    if resource.get("billingModel") == "prepaid":
        return clean_str(resource.get("description")) or clean_str(resource.get("paymentOption")) or "prepaid commitment"
    return clean_str(resource.get("scanNote")) or clean_str(resource.get("state")) or "not currently billable"


def active_overlap_hours(resource: dict[str, Any], start: dt.datetime, end: dt.datetime) -> float:
    created_at = parse_datetime(resource.get("createdAt"))
    end_at = parse_datetime(resource.get("endAt"))
    active_start = max(start, created_at) if created_at else start
    active_end = min(end, end_at) if end_at else end
    return hours_between(active_start, active_end)


def period_usage_amount(
    resource: dict[str, Any],
    matched: PriceMatch,
    start: dt.datetime,
    end: dt.datetime,
    month_hours: float,
) -> float:
    if not is_billable_postpaid(resource):
        return 0.0
    active_hours = active_overlap_hours(resource, start, end)
    quantity = to_float(find_resource_value(resource, "quantity", "count"), 1)
    unit = matched.unit.lower()
    resource_type = clean_str(resource.get("resourceType"))

    if "gb-mo" in unit or "gb-month" in unit or resource_type in {"ebs-volume", "bucket"}:
        size_gb = to_float(find_resource_value(resource, "size", "sizeGb", "storageGb", "volumeSize"), 0)
        if month_hours <= 0:
            return 0.0
        return quantity * size_gb * active_hours / month_hours
    if "hrs" in unit or "hour" in unit or resource_type in {"instance", "db-instance"}:
        return quantity * active_hours
    return quantity


def prepaid_period_cost(resource: dict[str, Any], start: dt.datetime, end: dt.datetime) -> float:
    if resource.get("billingModel") != "prepaid" or resource.get("resourceType") == "scan-error":
        return 0.0
    overlap = active_overlap_hours(resource, start, end)
    if overlap <= 0:
        return 0.0
    quantity = to_float(resource.get("quantity"), 1)
    hourly = to_float(resource.get("hourlyCommitmentUsd"), 0) * quantity
    duration_hours = to_float(resource.get("durationHours"), 0)
    upfront = to_float(resource.get("upfrontUsd"), 0)
    amortized = upfront * overlap / duration_hours if duration_hours > 0 else 0.0
    return hourly * overlap + amortized


def resource_period_costs(
    resource: dict[str, Any],
    cache_dir: Path,
    now: dt.datetime,
) -> tuple[PeriodCost, PriceMatch | None]:
    month_start, month_end = month_bounds(now)
    today_start, today_end = day_bounds(now)

    if resource.get("billingModel") == "prepaid":
        return (
            PeriodCost(
                full_month=prepaid_period_cost(resource, month_start, month_end),
                month_to_date=prepaid_period_cost(resource, month_start, now),
                today_to_now=prepaid_period_cost(resource, today_start, now),
                today_projected=prepaid_period_cost(resource, today_start, today_end),
            ),
            None,
        )

    if not is_billable_postpaid(resource):
        return PeriodCost(), None

    matched = match_price(resource, cache_dir)
    month_hours = hours_between(month_start, month_end)
    full_usage = period_usage_amount(resource, matched, month_start, month_end, month_hours)
    mtd_usage = period_usage_amount(resource, matched, month_start, now, month_hours)
    today_usage = period_usage_amount(resource, matched, today_start, now, month_hours)
    today_projected_usage = period_usage_amount(resource, matched, today_start, today_end, month_hours)
    return (
        PeriodCost(
            full_month=matched.usd * full_usage,
            month_to_date=matched.usd * mtd_usage,
            today_to_now=matched.usd * today_usage,
            today_projected=matched.usd * today_projected_usage,
        ),
        matched,
    )


def payment_analysis_lines(resources: list[dict[str, Any]], cache_dir: Path, now: dt.datetime | None = None) -> list[str]:
    now = now or dt.datetime.now(dt.timezone.utc)
    month_start, month_end = month_bounds(now)
    today_start, today_end = day_bounds(now)
    totals = PeriodCost()
    postpaid = PeriodCost()
    prepaid = PeriodCost()
    errors: list[str] = []
    detail_lines = [
        "idx\tbilling\tservice\tresource_type\tregion\tresource_id\tfull_month_usd\tmonth_to_date_usd\ttoday_to_now_usd\ttoday_projected_usd\tdescription"
    ]

    for index, resource in enumerate(resources, start=1):
        if resource.get("resourceType") == "scan-error":
            errors.append(f"{index}: scan error {resource.get('service')} {resource.get('region')}: {resource.get('scanError')}")
            continue
        try:
            cost, matched = resource_period_costs(resource, cache_dir, now)
        except ToolError as exc:
            if resource.get("billingModel") != "prepaid":
                errors.append(f"{index}: {exc}")
            continue

        bucket = prepaid if resource.get("billingModel") == "prepaid" else postpaid
        for target in (totals, bucket):
            target.full_month += cost.full_month
            target.month_to_date += cost.month_to_date
            target.today_to_now += cost.today_to_now
            target.today_projected += cost.today_projected

        description = (
            matched.description
            if matched
            else describe_unpriced_resource(resource)
        )
        detail_lines.append(
            f"{index}\t{resource.get('billingModel', 'postpaid')}\t{resource.get('service', '')}\t"
            f"{resource.get('resourceType', '')}\t{resource.get('region', '')}\t{resource.get('resourceId', '')}\t"
            f"{cost.full_month:.4f}\t{cost.month_to_date:.4f}\t{cost.today_to_now:.4f}\t"
            f"{cost.today_projected:.4f}\t{description}"
        )

    lines = [
        "PAYMENT_ANALYSIS",
        f"calculated_at_utc\t{now.isoformat()}",
        f"month_window_utc\t{month_start.isoformat()}\t{month_end.isoformat()}",
        f"today_window_utc\t{today_start.isoformat()}\t{today_end.isoformat()}",
        "",
        "category\tfull_month_usd\tmonth_to_date_usd\ttoday_to_now_usd\ttoday_projected_usd",
        f"total\t{totals.full_month:.4f}\t{totals.month_to_date:.4f}\t{totals.today_to_now:.4f}\t{totals.today_projected:.4f}",
        f"postpaid\t{postpaid.full_month:.4f}\t{postpaid.month_to_date:.4f}\t{postpaid.today_to_now:.4f}\t{postpaid.today_projected:.4f}",
        f"prepaid_amortized\t{prepaid.full_month:.4f}\t{prepaid.month_to_date:.4f}\t{prepaid.today_to_now:.4f}\t{prepaid.today_projected:.4f}",
        "",
    ]
    lines.extend(detail_lines)
    if errors:
        lines.append("")
        lines.append("UNMATCHED_OR_SCAN_ERRORS")
        lines.extend(errors)
    return lines


def analyze_resource_list(resources: list[dict[str, Any]], cache_dir: Path) -> list[str]:
    lines = ["LEGACY_MONTHLY_ANALYSIS"]
    lines.append("idx\tservice\tregion\tsku\tunit_price_usd\tunit\tmonthly_usage\test_monthly_usd\tdescription")
    total = 0.0
    errors: list[str] = []
    for index, resource in enumerate(resources, start=1):
        try:
            matched = match_price(resource, cache_dir)
        except ToolError as exc:
            errors.append(f"{index}: {exc}")
            continue
        total += matched.monthly_usd
        lines.append(
            f"{index}\t{matched.service}\t{matched.region}\t{matched.sku}\t"
            f"{matched.usd:.10f}\t{matched.unit}\t{matched.usage_amount:.4f}\t"
            f"{matched.monthly_usd:.4f}\t{matched.description}"
        )
    lines.append(f"TOTAL\t\t\t\t\t\t\t{total:.4f}\t")
    if errors:
        lines.append("")
        lines.append("UNMATCHED")
        lines.extend(errors)
    return lines


def analyze_resources(resource_file: Path, cache_dir: Path) -> list[str]:
    return payment_analysis_lines(load_resources(resource_file), cache_dir)


def required_price_targets(resources: list[dict[str, Any]]) -> dict[str, set[str]]:
    targets: dict[str, set[str]] = {}
    for item in resources:
        if item.get("billingModel") == "prepaid" or item.get("resourceType") == "scan-error":
            continue
        if not is_billable_postpaid(item):
            continue
        service = normalize_service(clean_str(find_resource_value(item, "service", "Service")) or "AmazonEC2")
        region = clean_str(find_resource_value(item, "region", "Region"))
        if not region or region == "unknown":
            continue
        targets.setdefault(service, set()).add(region)
    return targets


def update_prices_for_resources(
    resources: list[dict[str, Any]],
    cache_dir: Path,
    timeout: int,
    max_age_hours: float = DEFAULT_PRICE_CACHE_HOURS,
    force: bool = False,
) -> list[str]:
    lines: list[str] = []
    for service, regions in sorted(required_price_targets(resources).items()):
        lines.extend(
            update_price_cache(
                [service],
                sorted(regions),
                cache_dir,
                timeout,
                include_global=False,
                max_age_hours=max_age_hours,
                force=force,
            )
        )
    return lines


def output_lines(lines: list[str]) -> None:
    selected = lines
    if len(lines) > MAX_FULL_OUTPUT_LINES:
        selected = lines[:TRUNCATED_OUTPUT_LINES]
        selected.append(
            f"... output truncated: total {len(lines)} lines, showing first {TRUNCATED_OUTPUT_LINES} lines"
        )
    print("\n".join(selected))


def parse_csv(value: str | None, default: list[str] | None = None) -> list[str]:
    if not value:
        return default or []
    return [item.strip() for item in re.split(r"[,\s]+", value) if item.strip()]


def exclude_regions(regions: list[str], excluded: list[str]) -> list[str]:
    excluded_set = set(excluded)
    return [region for region in regions if region not in excluded_set]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch/update AWS public price lists and analyze local AWS resources.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """
            Examples:
              python3 aws_price_tool.py run --output resources.json
              python3 aws_price_tool.py update --service ec2 --region us-east-1
              python3 aws_price_tool.py scan --region us-east-1 --service ec2,ebs --output resources.json
              python3 aws_price_tool.py scan --region us-east-1 --service ec2,ebs --update-prices --analyze
              python3 aws_price_tool.py cached
              python3 aws_price_tool.py analyze --resources resources.json

            Example resources.json:
              [
                {"service":"ec2","region":"us-east-1","instanceType":"t3.micro","quantity":2},
                {"service":"ec2","region":"us-east-1","volumeType":"General Purpose","sizeGb":100}
              ]
            """
        ),
    )
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR), help="Local price cache directory.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    update = subparsers.add_parser("update", help="Download and update local AWS price cache.")
    update.add_argument("--service", required=True, help="Service code or alias. Comma/space separated is supported.")
    update.add_argument("--region", help="AWS region. Comma/space separated is supported.")
    update.add_argument("--global", action="store_true", dest="include_global", help="Also download global offer file.")
    update.add_argument("--timeout", type=int, default=120, help="Download timeout in seconds.")
    update.add_argument(
        "--price-cache-hours",
        type=float,
        default=DEFAULT_PRICE_CACHE_HOURS,
        help="Skip cached price files newer than this many hours. Use 0 with --force to always refresh.",
    )
    update.add_argument("--force", action="store_true", help="Download price files even when the local cache is fresh.")

    scan = subparsers.add_parser("scan", help="Scan AWS resources into the local analysis format.")
    scan.add_argument("--env-file", default=".env", help="Path to .env with AWS credentials.")
    scan.add_argument("--profile", help="AWS profile name. Optional; .env/default credentials are used otherwise.")
    scan.add_argument("--region", help="AWS region. Comma/space separated. Defaults to all enabled EC2 regions.")
    scan.add_argument("--exclude-region", help="AWS regions to skip. Comma/space separated.")
    scan.add_argument(
        "--service",
        default=",".join(DEFAULT_SCAN_SERVICES),
        help="Services to scan. Supported: ec2, ebs, rds, s3, lambda, prepaid.",
    )
    scan.add_argument("--output", help="Write scanned resources to this JSON file.")
    scan.add_argument("--json", action="store_true", dest="print_json", help="Print full resource JSON instead of a summary.")
    scan.add_argument("--analyze", action="store_true", help="Run price analysis immediately after scanning.")
    scan.add_argument("--update-prices", action="store_true", help="Update needed price caches before analysis.")
    scan.add_argument("--timeout", type=int, default=120, help="Price download timeout when --update-prices is used.")
    scan.add_argument(
        "--price-cache-hours",
        type=float,
        default=DEFAULT_PRICE_CACHE_HOURS,
        help="When updating prices, skip cached price files newer than this many hours.",
    )
    scan.add_argument("--force-price-refresh", action="store_true", help="Download needed price files even when cached.")
    scan.add_argument(
        "--resource-cache-hours",
        type=float,
        default=DEFAULT_RESOURCE_CACHE_HOURS,
        help="Reuse scanned resource cache shards newer than this many hours. Use 0 to disable.",
    )
    scan.add_argument("--full-refresh", action="store_true", help="Ignore resource scan cache and rescan AWS.")

    run = subparsers.add_parser("run", help="Scan all selected resources, update prices, then print payment analysis.")
    run.add_argument("--env-file", default=".env", help="Path to .env with AWS credentials.")
    run.add_argument("--profile", help="AWS profile name. Optional; .env/default credentials are used otherwise.")
    run.add_argument("--region", help="AWS region. Comma/space separated. Defaults to all enabled EC2 regions.")
    run.add_argument("--exclude-region", help="AWS regions to skip. Comma/space separated.")
    run.add_argument(
        "--service",
        default=",".join(DEFAULT_SCAN_SERVICES),
        help="Services to scan. Supported: ec2, ebs, rds, s3, lambda, prepaid.",
    )
    run.add_argument("--output", default="resources.json", help="Write scanned resources to this JSON file.")
    run.add_argument("--timeout", type=int, default=120, help="Price download timeout.")
    run.add_argument(
        "--price-cache-hours",
        type=float,
        default=DEFAULT_PRICE_CACHE_HOURS,
        help="Skip cached price files newer than this many hours.",
    )
    run.add_argument("--force-price-refresh", action="store_true", help="Download needed price files even when cached.")
    run.add_argument(
        "--resource-cache-hours",
        type=float,
        default=DEFAULT_RESOURCE_CACHE_HOURS,
        help="Reuse scanned resource cache shards newer than this many hours. Use 0 to disable.",
    )
    run.add_argument("--full-refresh", action="store_true", help="Ignore resource scan cache and rescan AWS.")

    subparsers.add_parser("cached", help="List cached price files.")

    analyze = subparsers.add_parser("analyze", help="Estimate monthly cost from a local resource JSON file.")
    analyze.add_argument("--resources", required=True, help="Path to scanned resource JSON.")

    return parser


def main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cache_dir = Path(args.cache_dir)
    try:
        if args.command == "update":
            services = parse_csv(args.service)
            regions = parse_csv(args.region)
            lines = update_price_cache(
                services,
                regions,
                cache_dir,
                args.timeout,
                args.include_global,
                max_age_hours=args.price_cache_hours,
                force=args.force,
            )
        elif args.command == "scan":
            services = parse_csv(args.service, DEFAULT_SCAN_SERVICES)
            regions = exclude_regions(parse_csv(args.region), parse_csv(args.exclude_region))
            cache_lines: list[str] = []
            resources = scan_aws_resources(
                Path(args.env_file),
                args.profile,
                regions,
                parse_csv(args.exclude_region),
                services,
                cache_dir,
                args.resource_cache_hours,
                args.full_refresh,
                cache_lines,
            )
            saved_output = False
            if args.output:
                output_path = Path(args.output)
                if has_non_error_resources(resources) or not output_path.exists():
                    write_json(output_path, {"scannedAt": now_iso(), "resources": resources})
                    saved_output = True
            if args.update_prices:
                price_lines = update_prices_for_resources(
                    resources,
                    cache_dir,
                    args.timeout,
                    args.price_cache_hours,
                    args.force_price_refresh,
                )
            else:
                price_lines = []
            if args.analyze:
                prefix_lines = cache_lines + price_lines
                lines = prefix_lines + ([""] if prefix_lines else []) + payment_analysis_lines(resources, cache_dir)
            elif args.print_json:
                lines = json.dumps({"scannedAt": now_iso(), "resources": resources}, ensure_ascii=False, indent=2).splitlines()
            else:
                lines = cache_lines + ([""] if cache_lines else []) + summarize_scan(resources)
                if args.output:
                    status = "saved" if saved_output else "not_saved_all_scan_errors"
                    lines.append(f"{status}\t\t\t{args.output}\t\tresources={len(resources)}")
        elif args.command == "run":
            services = parse_csv(args.service, DEFAULT_SCAN_SERVICES)
            regions = exclude_regions(parse_csv(args.region), parse_csv(args.exclude_region))
            cache_lines: list[str] = []
            resources = scan_aws_resources(
                Path(args.env_file),
                args.profile,
                regions,
                parse_csv(args.exclude_region),
                services,
                cache_dir,
                args.resource_cache_hours,
                args.full_refresh,
                cache_lines,
            )
            output_path = Path(args.output)
            saved_output = False
            if has_non_error_resources(resources) or not output_path.exists():
                write_json(output_path, {"scannedAt": now_iso(), "resources": resources})
                saved_output = True
            price_lines = update_prices_for_resources(
                resources,
                cache_dir,
                args.timeout,
                args.price_cache_hours,
                args.force_price_refresh,
            )
            lines = (
                [
                    f"scanned_resources\t{len(resources)}",
                    f"resources_file\t{args.output}",
                    f"resources_file_status\t{'saved' if saved_output else 'not_saved_all_scan_errors'}",
                ]
                + cache_lines
                + price_lines
                + [""]
                + payment_analysis_lines(resources, cache_dir)
            )
        elif args.command == "cached":
            lines = list_cached(cache_dir)
        elif args.command == "analyze":
            lines = analyze_resources(Path(args.resources), cache_dir)
        else:
            parser.error(f"unknown command {args.command}")
            return 2
        output_lines(lines)
        return 0
    except ToolError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
