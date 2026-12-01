"""Offline acquisition receipt binding; does not authenticate remote history."""

import hashlib
import json
from urllib.parse import urlsplit

from pydantic import Field, ValidationError

from veriflow.artifacts import open_scoped_source
from veriflow.domain import Contract, Digest, Identifier, VeriFlowError


class Omission(Contract):
    path: str = Field(min_length=1, max_length=1024)
    reason: str = Field(pattern=r"^(link|special_file|file_too_large|git_lfs_pointer)$")


class GitHubPRReceipt(Contract):
    schema_version: str = Field(pattern=r"^1$")
    kind: str = Field(pattern=r"^github_pr$")
    state: str = Field(pattern=r"^acquired$")
    url: str = Field(pattern=r"^https://[a-z0-9.-]+/[^/]+/[^/]+/pull/[1-9][0-9]{0,9}$")
    repo_id: Identifier
    model_calls: int = Field(ge=0, le=0)
    coverage_verified: bool
    host: str = Field(pattern=r"^[a-z0-9.-]{1,253}$")
    repository: str = Field(min_length=5, max_length=400)
    number: int = Field(ge=1)
    head_sha: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    base_sha: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    head_repo: str | None = Field(default=None, max_length=300)
    pull_state: str = Field(pattern=r"^(open|closed)$")
    pull_request_sha256: Digest
    download_sha256: Digest
    archive_sha256: Digest
    source_files: int = Field(ge=1)
    source_bytes: int = Field(ge=0)
    inventory_sha256: Digest
    omitted_files: int = Field(ge=0)
    omissions: list[Omission] = Field(max_length=500)
    limitations: list[str] = Field(max_length=20)


RECEIPTS = {"github_pr": GitHubPRReceipt}


def parse_receipt(data):
    # Only GitHub PR acquisition writes receipts in this repository; Git and GCS kinds are refused.
    if data.get("kind") not in RECEIPTS:
        raise VeriFlowError("Unsupported acquisition receipt kind")
    return RECEIPTS[data["kind"]].model_validate(data)


def inventory_sha256(records):
    """Same digest as github_pr.inventory_sha256, over manifest file records."""
    rows = sorted([r.path, r.size_bytes, r.sha256] for r in records)
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def admit(spec, root):
    if not spec.acquisition_receipt:
        return spec
    with open_scoped_source(spec.acquisition_receipt, root) as source:
        raw = source.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024 or hashlib.sha256(raw).hexdigest() != spec.acquisition_sha256:
        raise VeriFlowError("Acquisition receipt size or digest mismatch")
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError()
        receipt = parse_receipt(data)
        if receipt.repo_id != spec.repo_id or receipt.archive_sha256 != spec.sha256:
            raise ValueError()
        if (
            receipt.coverage_verified
            or urlsplit(receipt.url).hostname != receipt.host
            or not receipt.repository.startswith(receipt.host + "/")
            or receipt.omitted_files < len(receipt.omissions)
        ):
            raise ValueError()
    except (ValidationError, ValueError):
        raise VeriFlowError("Acquisition receipt identity or structure mismatch") from None
    return spec.model_copy(update={"acquisition_data": receipt.model_dump(mode="json")})


def verify_snapshot(spec, manifest):
    if not spec.acquisition_data:
        return
    receipt = parse_receipt(spec.acquisition_data)
    if (
        receipt.archive_sha256 != manifest.archive_sha256
        or receipt.source_files != len(manifest.files)
        or receipt.inventory_sha256 != inventory_sha256(manifest.files)
    ):
        raise VeriFlowError("Captured source differs from acquisition receipt file inventory")


def summary(spec, bound=False):
    data = (spec or {}).get("acquisition_data")
    if not data:
        return None
    receipt = parse_receipt(data)
    return dict(
        kind="github_pr",
        state="snapshot_bound" if bound else "admitted",
        url=receipt.url,
        repository=receipt.repository,
        number=receipt.number,
        resolved_commit=receipt.head_sha,
        base_commit=receipt.base_sha,
        archive_sha256=receipt.archive_sha256,
        receipt_sha256=spec["acquisition_sha256"],
        source_files=receipt.source_files,
        source_bytes=receipt.source_bytes,
        omitted_files=receipt.omitted_files,
        remote_history_authenticated=False,
        scope="Operator-acquired head commit; archive and snapshot content binding only",
    )
