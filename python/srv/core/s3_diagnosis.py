# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import hashlib
import hmac
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlparse
from xml.etree import ElementTree

from .credential_encryption import is_encrypted

CREDENTIALS = "credentials"
REGION = "region"
ENDPOINT_TLS = "endpoint_tls"
BUCKET_EXISTS = "bucket_exists"
BUCKET_ACCESS = "bucket_access"
CONNECTIVITY = "connectivity"
READ_PERMISSION = "read_permission"
DELETE_PERMISSION = "delete_permission"
ACCESS_CHECKS = frozenset(
    {CREDENTIALS, REGION, ENDPOINT_TLS, BUCKET_EXISTS, BUCKET_ACCESS, CONNECTIVITY, READ_PERMISSION, DELETE_PERMISSION}
)

CREATE_BUCKET_ADVICE = (
    "if it has not been created yet, pass --create-bucket. A bucket created that way cannot hold immutable backups, "
    "because Object Lock can only be turned on while a bucket is being created."
)
ASK_TIMEOUT_SECONDS = 15
ABSENT_PREFIX = ".abr-no-such-object/"

_TLS = re.compile(r"curlCode: (?:35|51|53|54|58|59|60|66|77|80|83|90|91)\b|SSL connect error|TLS connect error|SSL certificate|certificate verify failed", re.IGNORECASE)
_CERTIFICATE = re.compile(r"certificate|curlCode: (?:51|60|77|83|90|91)\b", re.IGNORECASE)
_PLAIN_HTTP = re.compile(r"wrong version number|record layer failure|packet length too long", re.IGNORECASE)
_EXPECTED_REGION = (
    re.compile(r"expecting '([^']+)'", re.IGNORECASE),
    re.compile(r"expected:? '\d{8}/([^/']+)/", re.IGNORECASE),
    re.compile(r"\bregion is '([^']+)'", re.IGNORECASE),
)
_REGION_REFUSED = re.compile(
    r"AuthorizationHeaderMalformed|PermanentRedirect|IncorrectEndpoint|unexpected scope|region '[^']*' is wrong|"
    r"wrong region|invalid region",
    re.IGNORECASE,
)
_UNKNOWN_KEY = re.compile(r"InvalidAccessKeyId|Access Key Id you provided does not exist|No such key|unknown access key", re.IGNORECASE)
_BAD_SIGNATURE = re.compile(r"SignatureDoesNotMatch|signature we calculated does not match|Invalid signature", re.IGNORECASE)
_NO_BUCKET = re.compile(r"NoSuchBucket|specified bucket does not exist|bucket does not exist", re.IGNORECASE)
_DENIED = re.compile(r"AccessDenied|Access Denied|\bForbidden\b", re.IGNORECASE)
_MAY_NOT_CREATE = re.compile(rf"{_DENIED.pattern}|not entitled|not authorized|not allowed to create", re.IGNORECASE)
_NOT_CREATED = re.compile(r"^(?:error:\s*)?Failed to create S3 bucket '", re.IGNORECASE | re.MULTILINE)
_LOCKED = re.compile(r"WORM|retention|locked|legal hold", re.IGNORECASE)
_TOOL_NOISE = (
    re.compile(r"^Failed to create S3 bucket '[^']*'(?: at endpoint \S+)?: ", re.IGNORECASE),
    re.compile(r"^S3 bucket '[^']*' is not accessible(?: at endpoint \S+)?: ", re.IGNORECASE),
    re.compile(r"^Unable to parse ExceptionName: ", re.IGNORECASE),
)
_TOOL_TRAILERS = ("Failed to initialize backup manager", "failed to initialize 's3' backup storage")
_CREATE_HINT = re.compile(r"\.*\s*Create the bucket or enable bucket auto-creation\.?", re.IGNORECASE)


@dataclass(frozen=True)
class S3Reply:
    status: int
    code: str
    message: str
    region: str


@dataclass(frozen=True)
class S3Failure:
    check: str
    message: str

    def as_check(self) -> dict[str, Any]:
        return {"name": self.check, "status": "failed", "message": self.message}


def tool_detail(text: Any) -> str:
    kept: list[str] = []
    for raw_line in str(text or "").replace("; ", "\n").splitlines():
        line = raw_line.strip()
        if line.lower().startswith("error:"):
            line = line[len("error:"):].strip()
        for noise in _TOOL_NOISE:
            line = noise.sub("", line)
        line = _CREATE_HINT.sub("", line).replace("Message: ", "").strip(" .")
        if not line or any(trailer.lower() in line.lower() for trailer in _TOOL_TRAILERS):
            continue
        if line not in kept:
            kept.append(line)
    return "; ".join(kept)


def without_create_hint(text: Any) -> str:
    return _CREATE_HINT.sub(".", str(text or ""))


def describe_s3_failure(
    config: dict[str, Any], tool_text: Any, *, ask_server: bool = True, create_bucket: bool = False
) -> S3Failure:
    failure = _s3_failure(config, tool_text, ask_server=ask_server)
    if not create_bucket:
        return failure
    return S3Failure(failure.check, failure.message.replace(f"; {CREATE_BUCKET_ADVICE}", "."))


def _s3_failure(config: dict[str, Any], tool_text: Any, *, ask_server: bool) -> S3Failure:
    detail = tool_detail(tool_text)
    not_created = _NOT_CREATED.search(str(tool_text or "")) is not None
    explained_by_creation = (BUCKET_EXISTS, BUCKET_ACCESS) if not_created else ()
    found = failure_from_text(config, detail)
    if found is not None and found.check not in explained_by_creation:
        return found

    reply = ask_bucket(config) if ask_server else None
    if isinstance(reply, S3Failure):
        return reply
    found = failure_from_reply(config, reply) if reply is not None else None
    if found is not None and found.check not in explained_by_creation:
        return found

    if not_created and (reply is None or found is not None):
        return _uncreated_bucket(config, detail, missing=found is not None and found.check == BUCKET_EXISTS)
    shown = detail or "the S3 server gave no reason"
    return S3Failure(CONNECTIVITY, f"S3 bucket '{_bucket(config)}' could not be used at {_where(config)}: {shown}")


def describe_probe_failure(config: dict[str, Any], error: Any, *, create_bucket: bool = False) -> S3Failure:
    failure = describe_s3_failure(config, error, create_bucket=create_bucket)
    step = str(getattr(error, "step", "") or "")
    detail = tool_detail(error)
    if step not in ("read", "delete") or failure.check not in (BUCKET_ACCESS, CONNECTIVITY) or _LOCKED.search(detail):
        return failure
    key = config.get("access_key") or ""
    bucket = _bucket(config)
    if step == "read":
        return S3Failure(
            READ_PERMISSION,
            f"The access key '{key}' may write to S3 bucket '{bucket}' but not read back what it wrote: {detail}. "
            "Backups are read back to verify and restore them, so the key needs permission to read objects "
            "(s3:GetObject).",
        )
    prefix = str(config.get("prefix") or "").strip("/")
    where = f"under the prefix '{prefix}'" if prefix else "at the top of the bucket"
    return S3Failure(
        DELETE_PERMISSION,
        f"The access key '{key}' may write to S3 bucket '{bucket}' but not delete from it: {detail}. AltaStor deletes "
        "backups when their retention ends, so the key needs permission to delete objects (s3:DeleteObject). The "
        f"test backup {getattr(error, 'backup_name', '')} stays {where}; delete it with a key that may.",
    )


def describe_delete_failure(config: dict[str, Any], tool_text: Any) -> S3Failure:
    failure = describe_s3_failure(config, tool_text)
    detail = tool_detail(tool_text)
    if failure.check != BUCKET_ACCESS or not _DENIED.search(detail) or _LOCKED.search(detail):
        return failure
    reply = ask_bucket(config)
    if not isinstance(reply, S3Reply) or not 200 <= reply.status < 300:
        return failure
    refused = next(part for part in detail.split("; ") if _DENIED.search(part))
    return S3Failure(
        DELETE_PERMISSION,
        f"The access key '{config.get('access_key') or ''}' may use S3 bucket '{_bucket(config)}' but not delete from "
        f"it: {refused}. The key needs permission to delete objects (s3:DeleteObject).",
    )


def failure_from_text(config: dict[str, Any], text: str) -> S3Failure | None:
    if not text:
        return None
    if _TLS.search(text):
        return _tls_failure(config, text)
    return _failure_from_words(config, text, expected_region=_expected_region(text))


def failure_from_reply(config: dict[str, Any], reply: S3Reply) -> S3Failure | None:
    if 200 <= reply.status < 300:
        return None
    words = f"{reply.code} {reply.message}".strip()
    expected = reply.region or _expected_region(reply.message)
    found = _failure_from_words(config, words, expected_region=expected) if words else None
    if found is not None:
        return found
    if reply.status in (301, 307) or (reply.status == 400 and expected and expected != _region(config)):
        return _region_failure(config, expected)
    if reply.status == 404:
        return _missing_bucket(config)
    if reply.status == 403:
        return _denied(config)
    return None


def ask_bucket(config: dict[str, Any]) -> S3Reply | S3Failure | None:
    access_key = str(config.get("access_key") or "")
    secret_key = str(config.get("secret_key") or "")
    region = _region(config)
    bucket = _bucket(config)
    if not (access_key and secret_key and region and bucket) or is_encrypted(secret_key):
        return None
    url, headers = signed_list_request(config, now=datetime.now(timezone.utc))
    context = ssl.create_default_context() if config.get("verify_tls", True) else ssl._create_unverified_context()
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=ASK_TIMEOUT_SECONDS, context=context) as response:
            return S3Reply(response.status, "", "", str(response.headers.get("x-amz-bucket-region") or ""))
    except urllib.error.HTTPError as exc:
        body = exc.read() or b""
        code, message, region_in_body = _error_fields(body)
        region_header = str(exc.headers.get("x-amz-bucket-region") or "") if exc.headers else ""
        return S3Reply(exc.code, code, message, region_header or region_in_body)
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, ssl.SSLError):
            return _tls_failure(config, str(reason))
        return None
    except (ssl.SSLError, OSError, ValueError):
        return None


def signed_list_request(config: dict[str, Any], *, now: datetime) -> tuple[str, dict[str, str]]:
    region = _region(config)
    bucket = _bucket(config)
    endpoint = str(config.get("endpoint_url") or "").strip() or f"https://s3.{region}.amazonaws.com"
    parsed = urlparse(endpoint)
    base_path = parsed.path.rstrip("/")
    if config.get("path_style", bool(config.get("endpoint_url"))):
        host = parsed.netloc
        path = f"{base_path}/{quote(bucket, safe='')}"
    else:
        host = f"{bucket}.{parsed.netloc}"
        path = f"{base_path}/"
    query = f"list-type=2&max-keys=1&prefix={quote(ABSENT_PREFIX, safe='~')}"
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(b"").hexdigest()
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical = "\n".join(
        [
            "GET",
            quote(path, safe="/~"),
            query,
            f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n",
            signed_headers,
            payload_hash,
        ]
    )
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = f"AWS4{config.get('secret_key')}".encode()
    for part in (day, region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers = {
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={config.get('access_key')}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    return f"{parsed.scheme}://{host}{path}?{query}", headers


def _failure_from_words(config: dict[str, Any], words: str, *, expected_region: str) -> S3Failure | None:
    if _REGION_REFUSED.search(words) or (expected_region and expected_region != _region(config)):
        return _region_failure(config, expected_region)
    if _UNKNOWN_KEY.search(words):
        return S3Failure(
            CREDENTIALS,
            f"The S3 server at {_where(config)} does not know the access key '{config.get('access_key') or ''}'. "
            "Check the access key.",
        )
    if _BAD_SIGNATURE.search(words):
        return S3Failure(
            CREDENTIALS,
            f"The S3 server at {_where(config)} rejected the request signature: the secret key does not belong to the "
            f"access key '{config.get('access_key') or ''}'. Check the secret key.",
        )
    if _NO_BUCKET.search(words):
        return _missing_bucket(config)
    if _DENIED.search(words):
        return _denied(config)
    return None


def _region_failure(config: dict[str, Any], expected: str) -> S3Failure:
    given = _region(config)
    if expected and expected != given:
        return S3Failure(
            REGION,
            f"The S3 server at {_where(config)} refused the region '{given}': it expects '{expected}'. "
            f"Set the region to '{expected}'.",
        )
    return S3Failure(
        REGION,
        f"The S3 server at {_where(config)} refused the region '{given}'. Set the region the bucket is in.",
    )


def _missing_bucket(config: dict[str, Any]) -> S3Failure:
    return S3Failure(
        BUCKET_EXISTS,
        f"S3 bucket '{_bucket(config)}' does not exist at {_where(config)}. Check its name; {CREATE_BUCKET_ADVICE}",
    )


def _uncreated_bucket(config: dict[str, Any], reason: str, *, missing: bool) -> S3Failure:
    key = f"the access key '{config.get('access_key') or ''}'"
    state = f"S3 bucket '{_bucket(config)}' does not exist at {_where(config)}"
    if not missing:
        state += f" or {key} may not use it"
    shown = reason or "the S3 server gave no reason"
    if not _MAY_NOT_CREATE.search(reason):
        return S3Failure(BUCKET_EXISTS if missing else BUCKET_ACCESS, f"{state}, and it could not be created: {shown}.")
    return S3Failure(
        BUCKET_ACCESS,
        f"{state}, and {key if missing else 'the key'} may not create it: {shown}. Check the bucket's name, and give the "
        "key permission to create buckets (s3:CreateBucket) or create the bucket yourself and leave out --create-bucket.",
    )


def _denied(config: dict[str, Any]) -> S3Failure:
    return S3Failure(
        BUCKET_ACCESS,
        f"The S3 server at {_where(config)} denied the access key '{config.get('access_key') or ''}' access to bucket "
        f"'{_bucket(config)}': the bucket does not exist, or the key may not use it. Check the bucket's name and the "
        f"key's permissions; {CREATE_BUCKET_ADVICE}",
    )


def _tls_failure(config: dict[str, Any], text: str) -> S3Failure:
    endpoint = _where(config)
    detail = text.strip()
    if _PLAIN_HTTP.search(text):
        plain = endpoint.replace("https://", "http://", 1)
        return S3Failure(
            ENDPOINT_TLS,
            f"TLS with {endpoint} failed: {detail}. The endpoint answers in plain HTTP; give it as {plain}.",
        )
    if _CERTIFICATE.search(text):
        return S3Failure(
            ENDPOINT_TLS,
            f"The TLS certificate of {endpoint} is not trusted: {detail}. Trust its certificate authority on this "
            "server, or turn TLS verification off for this repository (--no-verify-tls).",
        )
    return S3Failure(ENDPOINT_TLS, f"TLS with {endpoint} failed: {detail}.")


def _error_fields(body: bytes) -> tuple[str, str, str]:
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return "", body.decode(errors="replace").strip()[:300], ""
    fields = {element.tag.rsplit("}", 1)[-1]: (element.text or "").strip() for element in root.iter()}
    return fields.get("Code", ""), fields.get("Message", ""), fields.get("Region", "")


def _expected_region(text: str) -> str:
    for pattern in _EXPECTED_REGION:
        match = pattern.search(text or "")
        if match:
            return match.group(1)
    return ""


def _region(config: dict[str, Any]) -> str:
    return str(config.get("region") or "").strip()


def _bucket(config: dict[str, Any]) -> str:
    return str(config.get("bucket") or "").strip()


def _where(config: dict[str, Any]) -> str:
    return str(config.get("endpoint_url") or "").strip() or f"AWS S3 ({_region(config) or 'no region'})"
