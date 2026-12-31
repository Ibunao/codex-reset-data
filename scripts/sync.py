"""Export allowlisted public event metadata; no website source or post text."""

import csv
import io
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

SOURCE = "https://nextreset.org/api/v1/events.json"
SOCIAL_POST = re.compile(r"https://(?:x\.com|twitter\.com)/[A-Za-z0-9_]+/status/[0-9]+")
# This is a dedicated public first-party confirmation document, NOT an
# OpenAI or Tibo post. Accept only the canonical URL, never arbitrary site
# links, queries, fragments, credentials, ports, or encoded paths.
SITE_CONFIRMATION = re.compile(r"https://nextreset\.org/codex-reset-([0-9]{8})\.txt")
TIBO_POST = re.compile(r"https://(?:x\.com|twitter\.com)/thsottiaux/status/[0-9]+")
ROOT = Path(__file__).resolve().parents[1]
FIELDS = (
    "eventId", "signalId", "resetType", "lifecycle", "verificationStatus",
    "revision", "announcementAt", "expectedAt", "confirmedAt", "availableFrom",
    "expiresAt", "eligibilityCutoffAt", "cancelledAt", "correctedAt",
    "lastSupportingEvidenceAt", "targetDay", "affectedPlans",
)
EVIDENCE_FIELDS = ("evidenceId", "role", "tier", "verificationStatus", "sourceUrl", "publishedAt")
CSV_FIELDS = (
    "eventId", "resetType", "lifecycle", "verificationStatus", "revision",
    "announcementAt", "expectedAt", "confirmedAt", "availableFrom", "expiresAt",
    "eligibilityCutoffAt", "cancelledAt", "correctedAt", "lastSupportingEvidenceAt",
    "targetDay", "affectedPlans", "sourceUrls",
)


def timestamp(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("Expected a UTC ISO 8601 timestamp")
    datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


def utc_datetime(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value):
        raise ValueError("Expected a UTC ISO 8601 timestamp")
    return datetime.fromisoformat(timestamp(value).replace("Z", "+00:00"))


def verified_tibo_evidence(item, roles):
    return (
        isinstance(item, dict)
        and item.get("role") in roles
        and item.get("tier") == "primary"
        and item.get("verificationStatus") == "primary_verified"
        and isinstance(item.get("sourceUrl"), str)
        and TIBO_POST.fullmatch(item["sourceUrl"]) is not None
    )


def valid_site_confirmation(item, record, identifier):
    match = SITE_CONFIRMATION.fullmatch(item["sourceUrl"])
    if (not match or identifier != "eventId" or record["resetType"] != "automatic_global"
            or type(record.get("revision")) is not int or record["revision"] < 1):
        return False
    date_token = match.group(1)
    if item["evidenceId"] != "nextreset-" + date_token:
        return False
    if item["role"] != "confirmation" or item["tier"] != "primary" or item["verificationStatus"] != "primary_verified":
        return False
    try:
        day = datetime.strptime(date_token, "%Y%m%d").date()
        published = utc_datetime(item["publishedAt"])
        if published.date() != day:
            return False
        # Bind the dated proof to the corresponding global event, not to any
        # possible signal, another day, or a separate Banked Reset.
        if not re.fullmatch(r"reset-" + day.isoformat() + r"-[0-9a-f]{7}", record["eventId"]):
            return False
        announced = utc_datetime(record.get("announcementAt"))
        if announced > published or not any(
            verified_tibo_evidence(other, ("announcement",))
            and utc_datetime(other.get("publishedAt")) == announced
            for other in record["evidence"]
        ):
            return False
        if record["lifecycle"] == "confirmed":
            return record["verificationStatus"] == "primary_verified" and utc_datetime(record.get("confirmedAt")) == published
        # A later primary-source correction must not erase a previously
        # confirmed site's evidence. Preserve both and the terminal status;
        # never promote an open/possible event based solely on a site URL.
        if record["lifecycle"] in ("corrected", "cancelled"):
            field = "correctedAt" if record["lifecycle"] == "corrected" else "cancelledAt"
            roles = ("correction", "retraction") if field == "correctedAt" else ("cancellation",)
            changed = utc_datetime(record.get(field))
            return (
                record["verificationStatus"] in ("primary_verified", "retracted")
                and changed >= published
                and ("confirmedAt" not in record or utc_datetime(record["confirmedAt"]) == published)
                and any(verified_tibo_evidence(other, roles)
                        and utc_datetime(other.get("publishedAt")) == changed
                        for other in record["evidence"])
            )
    except (ValueError, TypeError, OverflowError):
        return False
    return False


def valid_evidence_source(item, record, identifier):
    # Preserve the canonical X/Twitter post links used by the published feed,
    # but reject arbitrary social paths/redirects and noncanonical URL forms.
    if item["evidenceId"].startswith("nextreset-"):
        return valid_site_confirmation(item, record, identifier)
    return SOCIAL_POST.fullmatch(item["sourceUrl"]) is not None


def project_record(record, identifier):
    if not isinstance(record, dict) or not isinstance(record.get(identifier), str) or not record[identifier]:
        raise ValueError(f"Missing {identifier}")
    for key in ("resetType", "lifecycle", "verificationStatus"):
        if not isinstance(record.get(key), str) or not record[key]:
            raise ValueError(f"Missing {key}")
    if record["resetType"] not in ("automatic_global", "banked", "unknown"):
        raise ValueError("Unknown reset type")
    if record["lifecycle"] not in ("announced", "scheduled", "rolling_out", "confirmed", "expired_unconfirmed", "cancelled", "corrected", "possible"):
        raise ValueError("Unknown lifecycle")
    result = {key: record[key] for key in FIELDS if key in record}
    for key, value in result.items():
        if key.endswith("At"):
            timestamp(value)
        elif key == "affectedPlans":
            if not isinstance(value, list) or not all(isinstance(plan, str) for plan in value):
                raise ValueError("Invalid affectedPlans")
        elif not isinstance(value, (str, int)):
            raise ValueError(f"Invalid field: {key}")
    evidence = record.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("Every record must have evidence")
    result["evidence"] = []
    for item in evidence:
        if not isinstance(item, dict) or any(not isinstance(item.get(key), str) for key in EVIDENCE_FIELDS):
            raise ValueError("Invalid evidence")
        if not valid_evidence_source(item, record, identifier):
            raise ValueError("Unexpected evidence source; review before publishing")
        timestamp(item["publishedAt"])
        result["evidence"].append({key: item[key] for key in EVIDENCE_FIELDS})
    return result


def project(payload):
    if not isinstance(payload, dict) or payload.get("schemaVersion") != "1.0":
        raise ValueError("Unsupported source schema")
    result = {
        "schemaVersion": "1.0",
        "source": SOURCE,
        "license": "CC-BY-4.0",
        "generatedAt": timestamp(payload.get("generatedAt")),
        "dataAsOf": timestamp(payload.get("dataAsOf")),
    }
    site_confirmation_ids = set()
    for key, identifier in (("events", "eventId"), ("possibleSignals", "signalId")):
        rows = payload.get(key)
        if not isinstance(rows, list) or (key == "events" and not rows):
            raise ValueError(f"Invalid or empty {key}")
        result[key] = sorted((project_record(row, identifier) for row in rows), key=lambda row: row[identifier])
        if len({row[identifier] for row in result[key]}) != len(rows):
            raise ValueError(f"Duplicate {identifier}")
        for row in result[key]:
            for item in row["evidence"]:
                if SITE_CONFIRMATION.fullmatch(item["sourceUrl"]):
                    if item["evidenceId"] in site_confirmation_ids:
                        raise ValueError("Duplicate site confirmation evidence; review before publishing")
                    site_confirmation_ids.add(item["evidenceId"])
    return result


def export(payload, directory):
    result = project(payload)  # Validate everything before writing either file.
    json_path = directory / "events.json"
    if json_path.exists():
        previous = json.loads(json_path.read_text())
        if datetime.fromisoformat(result["dataAsOf"].replace("Z", "+00:00")) < datetime.fromisoformat(previous["dataAsOf"].replace("Z", "+00:00")):
            raise ValueError("Source snapshot is older than published data")
        if all(previous.get(key) == result[key] for key in ("schemaVersion", "source", "license", "events", "possibleSignals")):
            result = previous  # Keep the timestamp of the last changed snapshot.
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for event in result["events"]:
        row = {key: event.get(key, "") for key in CSV_FIELDS}
        row["affectedPlans"] = "|".join(event.get("affectedPlans", []))
        row["sourceUrls"] = "|".join(dict.fromkeys(item["sourceUrl"] for item in event["evidence"]))
        writer.writerow(row)
    directory.mkdir(parents=True, exist_ok=True)
    for filename, content in (("events.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n"), ("events.csv", output.getvalue())):
        target = directory / filename
        if not target.exists() or target.read_text() != content:
            target.write_text(content, encoding="utf-8")
    print(f"Validated {len(result['events'])} events and {len(result['possibleSignals'])} possible signals; snapshot as of {result['dataAsOf']}")



class NoRedirect(HTTPRedirectHandler):
    """The API is a single allowlisted endpoint; never fetch redirected hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_payload():
    request = Request(SOURCE, headers={"User-Agent": "NextReset-OpenData/1.0 (+https://nextreset.org)", "Accept": "application/json"})
    with build_opener(NoRedirect()).open(request, timeout=45) as response:
        if response.geturl() != SOURCE:
            raise ValueError("Unexpected API source; review before publishing")
        return json.load(response)


def main():
    export(fetch_payload(), ROOT / "data")


if __name__ == "__main__":
    main()
