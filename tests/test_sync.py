import copy
import csv
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

spec = importlib.util.spec_from_file_location("sync", Path(__file__).resolve().parents[1] / "scripts/sync.py")
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "schemaVersion": "1.0", "generatedAt": "2026-11-14T14:00:00Z", "dataAsOf": "2026-11-14T14:00:00Z",
            "events": [{"eventId": "reset-test", "resetType": "automatic_global", "lifecycle": "expired_unconfirmed",
                        "verificationStatus": "primary_verified", "revision": 1, "affectedPlans": [],
                        "summary": {"en": "Third-party text must not be exported"}, "private": "secret",
                        "evidence": [{"evidenceId": "post-test", "role": "announcement", "tier": "primary",
                                      "verificationStatus": "primary_verified", "sourceUrl": "https://x.com/example/status/1",
                                      "publishedAt": "2026-11-13T00:00:00Z", "body": "Not public in this dataset"}]}],
            "possibleSignals": [],
        }

    def test_preserves_uncertainty_and_excludes_unlisted_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sync.export(self.payload, root)
            text = (root / "events.json").read_text()
            self.assertNotIn("secret", text)
            self.assertNotIn("Third-party", text)
            self.assertNotIn("body", text)
            rows = list(csv.DictReader((root / "events.csv").read_text().splitlines()))
            self.assertEqual(rows[0]["lifecycle"], "expired_unconfirmed")
            self.assertEqual(rows[0]["confirmedAt"], "")

    def test_timestamp_only_refresh_keeps_snapshot_but_content_change_updates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sync.export(self.payload, root)
            before = (root / "events.json").read_bytes()
            self.payload["generatedAt"] = self.payload["dataAsOf"] = "2026-11-14T15:00:00Z"
            sync.export(self.payload, root)
            self.assertEqual(before, (root / "events.json").read_bytes())
            self.payload["events"][0]["revision"] = 2
            sync.export(self.payload, root)
            self.assertNotEqual(before, (root / "events.json").read_bytes())

    def test_bad_payload_does_not_overwrite_published_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sync.export(self.payload, root)
            before = {path.name: path.read_bytes() for path in root.iterdir()}
            for mutate in (
                lambda p: p.update(schemaVersion="2.0"),
                lambda p: p.update(events=[]),
                lambda p: p["events"].append(copy.deepcopy(p["events"][0])),
                lambda p: p["events"][0].update(evidence=[]),
                lambda p: p["events"][0]["evidence"][0].update(sourceUrl="https://unreviewed.example/post"),
                lambda p: p["events"][0]["evidence"][0].update(sourceUrl="https://x.com/redirect?to=https://unreviewed.example"),
                lambda p: p["events"][0]["evidence"][0].update(sourceUrl="https://x.com/example/status/1?redirect=true"),
                lambda p: p.update(dataAsOf="not-a-date"),
                lambda p: p.update(dataAsOf="2026-11-13T00:00:00Z"),
            ):
                invalid = copy.deepcopy(self.payload)
                mutate(invalid)
                with self.assertRaises(ValueError):
                    sync.export(invalid, root)
                self.assertEqual(before, {path.name: path.read_bytes() for path in root.iterdir()})


FIXTURE = Path(__file__).resolve().parent / "fixtures/site_confirmation_20261229.json"
SITE_URL = "https://nextreset.org/codex-reset-20261229.txt"
TIBO_URL = "https://x.com/thsottiaux/status/2137685978311720999"


class SiteConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.payload = json.loads(FIXTURE.read_text())

    def test_real_public_payload_preserves_both_sources_and_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            sync.export(self.payload, out)
            result = json.loads((out / "events.json").read_text())
            event = result["events"][0]
            self.assertEqual(event["eventId"], "reset-2026-12-29-a720999")
            self.assertEqual(event["revision"], 3)
            self.assertEqual(event["lifecycle"], "confirmed")
            self.assertEqual(event["confirmedAt"], "2026-12-29T00:12:00.000Z")
            self.assertEqual(event["evidence"], self.payload["events"][0]["evidence"])
            self.assertEqual([e["sourceUrl"] for e in event["evidence"]], [TIBO_URL, SITE_URL])
            self.assertEqual([e["role"] for e in event["evidence"]], ["announcement", "confirmation"])
            self.assertNotIn("summary", event)
            self.assertNotIn("sourceGroupId", event)
            self.assertNotIn("targetWindowText", event)
            self.assertNotIn("sourceUrl", event)  # top-level source not part of export
            self.assertEqual(set(event), set(sync.FIELDS).intersection(self.payload["events"][0]) | {"evidence"})
            row = next(csv.DictReader((out / "events.csv").read_text().splitlines()))
            self.assertEqual(row["sourceUrls"], TIBO_URL + "|" + SITE_URL)
            self.assertEqual(row["confirmedAt"], event["confirmedAt"])

    def test_narrow_format_is_not_hardcoded_to_one_day_and_twitter_status_supported(self):
        event = self.payload["events"][0]
        event.update(eventId="reset-2027-01-02-abcdef0", confirmedAt="2027-01-02T00:12:00Z",
                     announcementAt="2027-01-01T23:03:48Z", lastSupportingEvidenceAt="2027-01-02T00:12:00Z")
        event["evidence"][0].update(sourceUrl=TIBO_URL.replace("x.com", "twitter.com"), publishedAt=event["announcementAt"])
        event["evidence"][1].update(sourceUrl="https://nextreset.org/codex-reset-20270102.txt",
                                    evidenceId="nextreset-20270102", publishedAt=event["confirmedAt"])
        self.assertEqual(sync.project(self.payload)["events"][0]["evidence"], event["evidence"])

    def test_later_verified_correction_retains_historical_evidence(self):
        event = self.payload["events"][0]
        event.update(lifecycle="corrected", verificationStatus="retracted", correctedAt="2026-12-30T01:00:00Z", revision=4)
        event["evidence"].append({"evidenceId": "post-correction", "role": "correction", "tier": "primary",
                                 "verificationStatus": "primary_verified", "sourceUrl": "https://x.com/thsottiaux/status/123",
                                 "publishedAt": event["correctedAt"]})
        result = sync.project(self.payload)["events"][0]
        self.assertEqual(result["lifecycle"], "corrected")
        self.assertEqual(result["verificationStatus"], "retracted")
        self.assertEqual(result["evidence"], event["evidence"])
        # A terminal-state label alone cannot bypass the source guard.
        event["evidence"].pop()
        with self.assertRaises(ValueError):
            sync.project(self.payload)

    def test_later_verified_cancellation_preserves_old_confirmation_without_promoting_status(self):
        event = self.payload["events"][0]
        event.update(lifecycle="cancelled", cancelledAt="2026-12-30T01:00:00Z", revision=4)
        del event["confirmedAt"]
        event["evidence"].append({"evidenceId": "post-cancellation", "role": "cancellation", "tier": "primary",
                                 "verificationStatus": "primary_verified", "sourceUrl": "https://x.com/thsottiaux/status/123",
                                 "publishedAt": event["cancelledAt"]})
        result = sync.project(self.payload)["events"][0]
        self.assertEqual(result["lifecycle"], "cancelled")
        self.assertNotIn("confirmedAt", result)
        self.assertEqual(result["evidence"], event["evidence"])
        event["evidence"][-1]["publishedAt"] = "2026-12-30T02:00:00Z"
        with self.assertRaises(ValueError):
            sync.project(self.payload)

    def assert_rejected_without_write(self, payloads):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            sync.export(self.payload, out)
            before = {p.name: p.read_bytes() for p in out.iterdir()}
            for label, invalid in payloads:
                with self.subTest(case=label):
                    with self.assertRaises(ValueError):
                        sync.export(invalid, out)
                    self.assertEqual(before, {p.name: p.read_bytes() for p in out.iterdir()})

    def test_rejects_spoofed_hosts_noncanonical_paths_and_redirect_urls_without_writes(self):
        urls = [
            "http://nextreset.org/codex-reset-20261229.txt",
            "https://www.nextreset.org/codex-reset-20261229.txt",
            "https://nextreset.org.evil.example/codex-reset-20261229.txt",
            "https://nextreset.org@evil.example/codex-reset-20261229.txt",
            "https://evil.example@nextreset.org/codex-reset-20261229.txt",
            "https://nextreset.org:443/codex-reset-20261229.txt",
            "https://NEXTRESET.org/codex-reset-20261229.txt",
            "//nextreset.org/codex-reset-20261229.txt",
            "https://nextreset.org//codex-reset-20261229.txt",
            "https://nextreset.org/%63odex-reset-20261229.txt",
            SITE_URL + "?next=https://evil.example",
            SITE_URL + "#fragment",
            SITE_URL + "/",
            SITE_URL + "\n",
            "https://nextreset.org/redirect?to=" + SITE_URL,
            "https://nextreset.org/codex-reset-2026123.txt",
            "https://nextreset.org/any-other.txt",
            "https://x.com/redirect?url=https://evil.example",
            "https://twitter.com/intent/tweet?url=https://evil.example",
            "https://x.com.evil.example/thsottiaux/status/123",
            "https://x.com/thsottiaux/status/123",  # reserved site ID cannot be a social URL
        ]
        invalid = []
        for url in urls:
            p = copy.deepcopy(self.payload)
            p["events"][0]["evidence"][1]["sourceUrl"] = url
            invalid.append((url, p))
        self.assert_rejected_without_write(invalid)

    def test_requires_matching_source_date_role_event_and_original_announcement(self):
        invalid = []
        def mutate(label, f):
            p = copy.deepcopy(self.payload)
            f(p["events"][0])
            invalid.append((label, p))
        mutate("wrong evidence ID", lambda e: e["evidence"][1].update(evidenceId="nextreset-20261230"))
        mutate("wrong evidence date", lambda e: e["evidence"][1].update(publishedAt="2026-12-30T00:12:00Z"))
        mutate("invalid calendar date", lambda e: e["evidence"][1].update(sourceUrl="https://nextreset.org/codex-reset-20260230.txt", evidenceId="nextreset-20260230"))
        mutate("invalid proof timestamp", lambda e: e["evidence"][1].update(publishedAt="2026-12-29Z"))
        mutate("different event day", lambda e: e.update(eventId="reset-2026-12-30-a720999"))
        mutate("not confirmation", lambda e: e["evidence"][1].update(role="announcement"))
        mutate("secondary", lambda e: e["evidence"][1].update(tier="secondary"))
        mutate("unverified proof", lambda e: e["evidence"][1].update(verificationStatus="unverified"))
        mutate("banked", lambda e: e.update(resetType="banked"))
        mutate("announced", lambda e: e.update(lifecycle="announced"))
        mutate("unverified event", lambda e: e.update(verificationStatus="unverified"))
        mutate("wrong confirmation time", lambda e: e.update(confirmedAt="2026-12-29T00:13:00Z"))
        mutate("no original", lambda e: e.update(evidence=e["evidence"][1:]))
        mutate("wrong original author", lambda e: e["evidence"][0].update(sourceUrl="https://x.com/other/status/1"))
        mutate("unverified original", lambda e: e["evidence"][0].update(verificationStatus="unverified"))
        mutate("wrong original role", lambda e: e["evidence"][0].update(role="signal"))
        mutate("later original", lambda e: e["evidence"][0].update(publishedAt="2026-12-29T00:13:00Z"))
        mutate("announcement time mismatch", lambda e: e.update(announcementAt="2026-12-28T23:03:49Z"))
        mutate("invalid revision", lambda e: e.update(revision=0))
        mutate("reused same proof", lambda e: e["evidence"].append(copy.deepcopy(e["evidence"][1])))
        p = copy.deepcopy(self.payload)
        e = copy.deepcopy(p["events"][0]); e["eventId"] = "reset-2026-12-29-abcdef0"
        p["events"].append(e); invalid.append(("same proof reused across events", p))
        p = copy.deepcopy(self.payload)
        e = p["events"][0].copy(); e["signalId"] = "signal-test"; e.pop("eventId")
        p["possibleSignals"].append(e); invalid.append(("site proof on possible signal", p))
        self.assert_rejected_without_write(invalid)

    def test_workflow_entry_uses_only_fixed_api_and_does_not_follow_redirect(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            response = io.BytesIO(json.dumps(self.payload).encode())
            response.geturl = lambda: sync.SOURCE
            with patch.object(sync, "build_opener") as opener, patch.object(sync, "ROOT", out):
                opener.return_value.open.return_value = response
                sync.main()
                handler = opener.call_args.args[0]
                self.assertIsInstance(handler, sync.NoRedirect)
                self.assertIsNone(handler.redirect_request(None, None, 302, "", {}, "https://evil.example"))
                request = opener.return_value.open.call_args.args[0]
                self.assertEqual(request.full_url, sync.SOURCE)
                self.assertEqual(opener.return_value.open.call_count, 1)
            before = {p.name: p.read_bytes() for p in (out / "data").iterdir()}
            for redirected in ("https://evil.example/api/v1/events.json", sync.SOURCE + "?redirect=true"):
                response = io.BytesIO(json.dumps(self.payload).encode())
                response.geturl = lambda: redirected
                with patch.object(sync, "build_opener") as opener, patch.object(sync, "ROOT", out):
                    opener.return_value.open.return_value = response
                    with self.assertRaises(ValueError):
                        sync.main()
                self.assertEqual(before, {p.name: p.read_bytes() for p in (out / "data").iterdir()})
            with patch.object(sync, "build_opener") as opener, patch.object(sync, "ROOT", out):
                opener.return_value.open.side_effect = HTTPError(sync.SOURCE, 302, "Redirect", {}, None)
                with self.assertRaises(HTTPError):
                    sync.main()
            self.assertEqual(before, {p.name: p.read_bytes() for p in (out / "data").iterdir()})


if __name__ == "__main__":
    unittest.main()
