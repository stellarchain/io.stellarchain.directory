"""Validate directory.csv and generate the static JSON API."""

import argparse
import csv
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

from strkey import address_type


ROOT = Path(__file__).resolve().parents[1]
NETWORKS = ("mainnet", "testnet", "futurenet")
BASE_COLUMNS = ["network", "address", "label", "source", "verification", "asset_code"]
COLUMNS = BASE_COLUMNS + ["role"]
SOURCES = {
    "circle", "community", "issuer", "project", "stellar", "stellar-expert",
    "stellar-ledger", "stellar-registry", "stellarchain",
}
VERIFICATION = {"unverified", "first_party", "sep1_domain", "stellarchain_verified"}
RISK_TYPES = {"scam", "phishing", "spam_issuer", "impersonation", "hack"}
RISK_SEVERITIES = {"low", "medium", "high", "critical"}
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PROJECT_ID_RE = re.compile(r"^[a-z0-9-]+$")
MAX_ASSETS = 20_000
MAX_ASSET_BYTES = 25 * 1024 * 1024
HEADERS = """\
/*
  Access-Control-Allow-Origin: *
  Access-Control-Expose-Headers: ETag
  X-Content-Type-Options: nosniff
  ! Cache-Control
  Cache-Control: public, max-age=60, must-revalidate
"""


def validate_label(label):
    if len(label) > 120 or not label.isprintable() or label != label.strip():
        raise ValueError("expected a printable label of 1–120 characters without surrounding spaces")


def make_record(network, address, asset_code):
    if not asset_code:
        return {"network": network, "address": address, "type": address_type(address)}

    if not re.fullmatch(r"[A-Za-z0-9]{1,12}", asset_code):
        raise ValueError("expected an alphanumeric asset code of 1–12 characters")
    if address and address_type(address) != "account":
        raise ValueError("asset issuer must be an account")
    if not address and asset_code != "XLM":
        raise ValueError("only native XLM can have an empty asset issuer")

    return {
        "network": network,
        "id": f"{asset_code}-{address}" if address else "native",
        "type": "asset",
        "asset_code": asset_code,
        "issuer": address or None,
    }


def collect(source):
    records = {}
    with source.open(encoding="utf-8-sig", newline="") as contents:
        reader = csv.reader(contents, strict=True)
        try:
            header = next(reader, None)
            if header not in (BASE_COLUMNS, COLUMNS):
                raise ValueError(f"expected header {','.join(COLUMNS)}")
            for row in reader:
                if not row:
                    continue
                if len(row) != len(header):
                    raise ValueError(f"expected {len(header)} columns")
                network, address, label, origin, verification, asset_code, *roles = row
                role = roles[0] if roles else ""
                if network not in NETWORKS:
                    raise ValueError("expected mainnet, testnet, or futurenet")
                if origin not in SOURCES:
                    raise ValueError("unknown public source")
                if verification not in VERIFICATION:
                    raise ValueError(f"expected one of {', '.join(sorted(VERIFICATION))}")
                if not label and verification != "unverified":
                    raise ValueError("verification requires a label")
                record = make_record(network, address, asset_code)
                if role:
                    if role != "validator":
                        raise ValueError("expected validator or an empty role")
                    if record["type"] != "account":
                        raise ValueError("validator role requires a classic public key")
                    record["role"] = role
                if verification == "sep1_domain" and record["type"] != "account" and not record.get("issuer"):
                    raise ValueError("SEP-1 domain verification requires an account or asset issuer")
                if verification == "stellarchain_verified" and (
                    network, origin, record["type"]
                ) != ("mainnet", "stellarchain", "account"):
                    raise ValueError("StellarChain verification requires a StellarChain mainnet account")

                key = (network, "assets", record["id"]) if asset_code else (network, "addresses", address)
                if key in records:
                    raise ValueError("duplicate asset on the same network" if asset_code else "duplicate address on the same network")
                if label:
                    validate_label(label)
                    record["label"] = label
                record["source"] = origin
                record["verification"] = verification
                records[key] = record
        except (csv.Error, ValueError) as error:
            raise ValueError(f"{source.name}:{max(reader.line_num, 1)}: {error}") from error

    if not records:
        raise ValueError("the directory is empty")
    return records


def write_json(path, value):
    payload = (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(payload) > MAX_ASSET_BYTES:
        raise ValueError(f"{path.name} exceeds the Cloudflare 25 MiB asset limit")
    path.write_bytes(payload)
    return payload


def write_collection(network_dir, folder, filename, id_field, entries):
    item_dir = network_dir / folder
    item_dir.mkdir(parents=True)
    for entry in entries:
        write_json(item_dir / f"{entry[id_field]}.json", entry)

    directory = write_json(network_dir / filename, entries)
    return {
        "count": len(entries),
        "directory": f"/{network_dir.name}/{filename}",
        "lookup": f"/{network_dir.name}/{folder}/{{{id_field}}}.json",
        "bytes": len(directory),
        "sha256": hashlib.sha256(directory).hexdigest(),
    }


def release_commit(root):
    git = ["git", "-C", str(root)]
    try:
        commit = subprocess.check_output(
            [*git, "rev-parse", "--verify", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
        changes = subprocess.check_output(
            [*git, "status", "--porcelain", "--untracked-files=no"], text=True, stderr=subprocess.DEVNULL
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError("release build requires a committed Git checkout") from error
    if changes:
        raise ValueError("release build requires a clean Git checkout")
    return commit


def _read_csv_rows(path, expected_header):
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as contents:
        reader = csv.reader(contents, strict=True)
        try:
            header = next(reader, None)
            if header != expected_header:
                raise ValueError(f"expected header {','.join(expected_header)}")
            rows = []
            for row in reader:
                if not row:
                    continue
                if len(row) != len(header):
                    raise ValueError(f"expected {len(header)} columns")
                rows.append((max(reader.line_num, 1), dict(zip(header, row))))
            return rows
        except (csv.Error, ValueError) as error:
            raise ValueError(f"{path.name}:{max(reader.line_num, 1)}: {error}") from error


def _validate_date(value, label="reviewed_at"):
    if not ISO_DATE_RE.fullmatch(value):
        raise ValueError(f"{label} must be YYYY-MM-DD")


def enrich(records, data_dir):
    """Merge curated projects, memberships, risk flags, and validator hosting when data/*.csv exist."""
    projects_by_key = {}
    projects_dir_exists = data_dir.is_dir()
    if not projects_dir_exists:
        return {}

    for line_num, row in _read_csv_rows(
        data_dir / "projects.csv",
        ["network", "id", "name", "category", "domain", "tags", "logo", "source", "verification", "reviewed_at"],
    ):
        try:
            net = row["network"]
            pid = row["id"]
            if net not in NETWORKS:
                raise ValueError("expected mainnet, testnet, or futurenet")
            if not PROJECT_ID_RE.fullmatch(pid):
                raise ValueError(f"invalid project id {pid!r}")
            validate_label(row["name"])
            if not row["category"] or not row["domain"]:
                raise ValueError("category and domain are required")
            if row["source"] not in SOURCES or row["verification"] not in VERIFICATION:
                raise ValueError("invalid source or verification")
            if row["logo"] and not row["logo"].startswith("https://"):
                raise ValueError("logo must be an https URL")
            _validate_date(row["reviewed_at"])
            key = (net, pid)
            if key in projects_by_key:
                raise ValueError(f"duplicate project {pid}")
            entry = {
                "network": net,
                "id": pid,
                "name": row["name"],
                "category": row["category"],
                "domain": row["domain"],
                "tags": [t for t in row["tags"].split("|") if t],
                "source": row["source"],
                "verification": row["verification"],
                "reviewed_at": row["reviewed_at"],
                "members": [],
            }
            if row["logo"]:
                entry["logo"] = row["logo"]
            projects_by_key[key] = entry
        except ValueError as err:
            raise ValueError(f"projects.csv:{line_num}: {err}") from err

    for line_num, row in _read_csv_rows(
        data_dir / "memberships.csv",
        ["network", "project_id", "target_type", "target_id", "role", "source", "reviewed_at"],
    ):
        try:
            net = row["network"]
            pid = row["project_id"]
            ttype = row["target_type"]
            tid = row["target_id"]
            if (net, pid) not in projects_by_key:
                raise ValueError(f"unknown project {net}/{pid}")
            if ttype not in ("address", "asset"):
                raise ValueError("target_type must be address or asset")
            folder = "addresses" if ttype == "address" else "assets"
            rec = records.get((net, folder, tid))
            if rec is None:
                raise ValueError(f"dangling membership target {net}/{ttype}/{tid}")
            if not row["role"]:
                raise ValueError("role is required")
            if row["source"] not in SOURCES:
                raise ValueError("unknown public source")
            _validate_date(row["reviewed_at"])
            proj = projects_by_key[(net, pid)]
            kind = "asset" if ttype == "asset" else (
                "validator" if rec.get("role") == "validator" else ("contract" if rec["type"].endswith("contract") else "account")
            )
            proj["members"].append({
                "type": ttype,
                "id": tid,
                "kind": kind,
                "label": rec.get("label"),
                "role": row["role"],
                "source": row["source"],
                "verification": rec["verification"],
                "reviewed_at": row["reviewed_at"],
            })
            rec["project_id"] = pid
            rec["project_role"] = row["role"]
            rec.setdefault("category", proj["category"])
            if proj["tags"]:
                rec.setdefault("tags", proj["tags"])
            rec.setdefault("domain", proj["domain"])
            if proj.get("logo"):
                rec.setdefault("logo", proj["logo"])
            rec.setdefault("reviewed_at", row["reviewed_at"])
        except ValueError as err:
            raise ValueError(f"memberships.csv:{line_num}: {err}") from err

    for line_num, row in _read_csv_rows(
        data_dir / "risk_flags.csv",
        ["network", "target_type", "target_id", "type", "severity", "evidence", "source", "reviewed_at"],
    ):
        try:
            net = row["network"]
            ttype = row["target_type"]
            tid = row["target_id"]
            folder = "addresses" if ttype == "address" else ("assets" if ttype == "asset" else "")
            if not folder:
                raise ValueError("target_type must be address or asset")
            rec = records.get((net, folder, tid))
            if rec is None:
                raise ValueError(f"dangling risk flag target {net}/{ttype}/{tid}")
            if row["type"] not in RISK_TYPES or row["severity"] not in RISK_SEVERITIES:
                raise ValueError("invalid risk type or severity")
            if not row["evidence"].startswith("https://"):
                raise ValueError("evidence must be an https URL")
            if row["source"] not in SOURCES:
                raise ValueError("unknown public source")
            _validate_date(row["reviewed_at"])
            rec.setdefault("risk_flags", []).append({
                "type": row["type"],
                "severity": row["severity"],
                "evidence": row["evidence"],
                "source": row["source"],
                "reviewed_at": row["reviewed_at"],
            })
            rec.setdefault("reviewed_at", row["reviewed_at"])
        except ValueError as err:
            raise ValueError(f"risk_flags.csv:{line_num}: {err}") from err

    for line_num, row in _read_csv_rows(
        data_dir / "validator_hosting.csv",
        ["network", "address", "organisation", "home_domain", "host", "hosting_provider", "country", "source", "reviewed_at"],
    ):
        try:
            net = row["network"]
            addr = row["address"]
            rec = records.get((net, "addresses", addr))
            if rec is None or rec.get("role") != "validator":
                raise ValueError(f"target {net}/{addr} is not a validator address")
            if not row["organisation"] or not row["home_domain"] or not row["host"]:
                raise ValueError("organisation, home_domain, and host are required")
            country = row["country"].strip() or None
            if country is not None and not re.fullmatch(r"[A-Z]{2}", country):
                raise ValueError("country must be ISO 3166-1 alpha-2 or empty")
            if not row["source"]:
                raise ValueError("source is required")
            _validate_date(row["reviewed_at"])
            rec["validator"] = {
                "organisation": row["organisation"],
                "home_domain": row["home_domain"],
                "host": row["host"],
                "hosting_provider": row["hosting_provider"].strip() or None,
                "country": country,
                "source": row["source"],
                "reviewed_at": row["reviewed_at"],
            }
            rec.setdefault("reviewed_at", row["reviewed_at"])
        except ValueError as err:
            raise ValueError(f"validator_hosting.csv:{line_num}: {err}") from err

    return projects_by_key


def build(source, output_dir, *, commit=None):
    records = collect(source)
    projects_by_key = enrich(records, source.parent / "data")
    networks = defaultdict(lambda: {"addresses": [], "assets": [], "projects": []})
    for (network, folder, _), record in sorted(records.items()):
        networks[network][folder].append(record)
    for (network, _pid), proj in sorted(projects_by_key.items()):
        networks[network]["projects"].append(proj)

    files = (
        len(records)
        + len(projects_by_key)
        + sum(1 + bool(groups["assets"]) + bool(groups["projects"]) for groups in networks.values())
        + 2
    )
    if files > MAX_ASSETS:
        raise ValueError(f"{files:,} JSON files exceed the Cloudflare Free asset limit of {MAX_ASSETS:,}")

    with tempfile.TemporaryDirectory(prefix=".directory-", dir=output_dir.parent) as temp_dir:
        staging = Path(temp_dir) / "dist"
        manifest = {"networks": {}, "schema": "/schema.json"}
        if commit is not None:
            manifest["commit"] = commit
        for network, groups in networks.items():
            network_dir = staging / network
            summary = write_collection(network_dir, "addresses", "directory.json", "address", groups["addresses"])
            if groups["assets"]:
                summary["assets"] = write_collection(network_dir, "assets", "assets.json", "id", groups["assets"])
            if groups["projects"]:
                summary["projects"] = write_collection(network_dir, "projects", "projects.json", "id", groups["projects"])
            manifest["networks"][network] = summary

        write_json(staging / "manifest.json", manifest)
        write_json(staging / "schema.json", json.loads((ROOT / "schema.json").read_text(encoding="utf-8")))
        (staging / "_headers").write_text(HEADERS, encoding="utf-8")
        (staging / "_redirects").write_text("/ /manifest.json 302\n", encoding="utf-8")
        if output_dir.exists():
            shutil.rmtree(output_dir)
        staging.rename(output_dir)

    print(f"Built {len(records):,} directory entries in {files:,} JSON files")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", action="store_true", help="record the clean Git checkout's commit")
    args = parser.parse_args()
    try:
        commit = release_commit(ROOT) if args.release else None
        build(ROOT / "directory.csv", ROOT / "dist", commit=commit)
    except (OSError, ValueError) as error:
        sys.exit(f"Directory build failed: {error}")
