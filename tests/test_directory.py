import csv
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from base64 import b32encode
from binascii import crc_hqx
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build as directory_build
from build import build, collect
from review_csv import has_source, summarize
from strkey import address_type


ACCOUNT = "GA7QYNF7SOWQ3GLR2BGMZEHXAVIRZA4KVWLTJJFC7MGXUA74P7UJVSGZ"
CONTRACT = "CA7QYNF7SOWQ3GLR2BGMZEHXAVIRZA4KVWLTJJFC7MGXUA74P7UJUWDA"
MUXED_ACCOUNT = "MA7QYNF7SOWQ3GLR2BGMZEHXAVIRZA4KVWLTJJFC7MGXUA74P7UJVAAAAAAAAAAAAAJLK"
MUXED_CONTRACT = "WA7QYNF7SOWQ3GLR2BGMZEHXAVIRZA4KVWLTJJFC7MGXUA74P7UJUAAAAAAAAAAAAAWWC"


class DirectoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def put(self, rows):
        path = self.root / "directory.csv"
        with path.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(("network", "address", "label", "source", "verification", "asset_code"))
            writer.writerows(rows)
        return path

    def test_strkey_types_and_rejections(self):
        for address, kind in (
            (ACCOUNT, "account"), (CONTRACT, "contract"),
            (MUXED_ACCOUNT, "muxed_account"), (MUXED_CONTRACT, "muxed_contract"),
        ):
            self.assertEqual(address_type(address), kind)

        synthetic_seed = bytes([18 << 3]) + bytes(32)
        seed = b32encode(synthetic_seed + crc_hqx(synthetic_seed, 0).to_bytes(2, "little")).decode("ascii")
        for address in (ACCOUNT[:-1] + "A", ACCOUNT.lower(), MUXED_CONTRACT[:-1] + "D", seed):
            with self.assertRaises(ValueError):
                address_type(address)

    def test_csv_lookup_and_bulk_integrity(self):
        source = self.put([
            ("mainnet", ACCOUNT, "Example, Inc.", "community", "unverified", ""),
            ("mainnet", CONTRACT, "", "stellar-expert", "unverified", ""),
            ("testnet", ACCOUNT, "Testnet label", "community", "sep1_domain", ""),
        ])
        dist = self.root / "dist"
        build(source, dist)
        self.assertTrue((dist / "manifest.json").is_file())
        manifest = json.loads((dist / "manifest.json").read_bytes())
        bulk = (dist / "mainnet/directory.json").read_bytes()
        lookup = json.loads((dist / f"mainnet/addresses/{ACCOUNT}.json").read_bytes())
        mainnet = manifest["networks"]["mainnet"]
        self.assertEqual(manifest["schema"], "/schema.json")
        self.assertNotIn("commit", manifest)
        schema = json.loads((dist / "schema.json").read_bytes())
        self.assertEqual(schema["$id"], "https://directory.stellarchain.io/schema.json")
        self.assertTrue({"manifest", "address", "asset", "addresses", "assets"} <= set(schema["$defs"]))
        self.assertEqual(mainnet["directory"], "/mainnet/directory.json")
        self.assertEqual(mainnet["lookup"], "/mainnet/addresses/{address}.json")
        self.assertEqual(mainnet["sha256"], hashlib.sha256(bulk).hexdigest())
        self.assertEqual(mainnet["bytes"], len(bulk))
        self.assertEqual(mainnet["count"], 2)
        self.assertEqual(json.loads(bulk)[1], lookup)
        self.assertEqual(lookup["label"], "Example, Inc.")
        self.assertEqual(lookup["source"], "community")
        self.assertEqual(lookup["verification"], "unverified")
        self.assertEqual(set(lookup), {"network", "address", "type", "label", "source", "verification"})
        self.assertNotIn("label", json.loads(bulk)[0])
        self.assertEqual(manifest["networks"]["testnet"]["count"], 1)

        self.put([("testnet", ACCOUNT, "Testnet label", "community", "sep1_domain", "")])
        build(source, dist)
        self.assertFalse((dist / "mainnet").exists())

    def test_release_manifest_identifies_the_clean_checkout(self):
        source = self.put([("mainnet", ACCOUNT, "Example", "community", "unverified", "")])
        git = ["git", "-C", str(self.root)]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", source.name], check=True)
        subprocess.run(
            [*git, "-c", "user.name=Directory Test", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", "commit", "-qm", "Directory fixture"],
            check=True,
        )

        commit = directory_build.release_commit(self.root)
        self.assertEqual(commit, subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip())
        dist = self.root / "dist"
        build(source, dist, commit=commit)
        self.assertEqual(json.loads((dist / "manifest.json").read_bytes())["commit"], commit)

        source.write_text(source.read_text().replace("Example", "Edited"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "clean Git checkout"):
            directory_build.release_commit(self.root)

    def test_rejects_duplicate_addresses_and_nonpublic_fields(self):
        row = ("mainnet", ACCOUNT, "Example", "community", "unverified", "")
        source = self.put([row, row])
        with self.assertRaisesRegex(ValueError, "duplicate address"):
            collect(source)
        self.put([row + ("unexpected field",)])
        with self.assertRaisesRegex(ValueError, "expected 6 columns"):
            collect(source)

    def test_review_reports_csv_changes_and_requires_public_label_source(self):
        source = self.put([
            ("mainnet", ACCOUNT, "Original", "community", "unverified", ""),
            ("mainnet", CONTRACT, "Old record", "community", "unverified", ""),
        ])
        before = collect(source)
        self.put([
            ("mainnet", ACCOUNT, "A | B", "community", "first_party", ""),
            ("mainnet", "", "Stellar Lumen", "stellar", "first_party", "XLM"),
        ])
        summary, needs_source = summarize(before, collect(source))
        self.assertIn("1 added, 1 removed, 1 label changes, 0 source changes, 1 verification changes", summary)
        self.assertIn("A &#124; B", summary)
        self.assertTrue(needs_source)
        self.assertFalse(has_source("<!-- https://example.org/placeholder -->"))
        self.assertFalse(has_source("https://localhost/"))
        self.assertTrue(has_source("[Issuer listing](https://example.org/proof)"))

    def test_stellarchain_verification_is_for_mainnet_account_labels(self):
        source = self.put([
            ("mainnet", ACCOUNT, "Example account", "stellarchain", "stellarchain_verified", ""),
        ])
        record = collect(source)["mainnet", "addresses", ACCOUNT]
        self.assertEqual(record["verification"], "stellarchain_verified")

        for network, address, origin, asset_code in (
            ("testnet", ACCOUNT, "stellarchain", ""),
            ("mainnet", CONTRACT, "stellarchain", ""),
            ("mainnet", ACCOUNT, "community", ""),
            ("mainnet", ACCOUNT, "stellarchain", "USD"),
        ):
            with self.subTest(network=network, address=address, source=origin, asset_code=asset_code):
                self.put([(network, address, "Example", origin, "stellarchain_verified", asset_code)])
                with self.assertRaisesRegex(ValueError, "StellarChain verification requires a StellarChain mainnet account"):
                    collect(source)

    def test_validator_role_is_optional_and_requires_a_classic_public_key(self):
        source = self.put([("mainnet", ACCOUNT, "Node", "stellar", "first_party", "")])
        previous = collect(source)
        header, row = source.read_text().splitlines()
        source.write_text(f"{header},role\n{row},validator\n", encoding="utf-8")
        added_role = collect(source)
        key = ("mainnet", "addresses", ACCOUNT)
        self.assertEqual(added_role[key], {**previous[key], "role": "validator"})
        summary, needs_source = summarize(previous, added_role)
        self.assertIn("role — → validator", summary)
        self.assertTrue(needs_source)

        source.write_text(f"{header},role\n{row.replace(ACCOUNT, CONTRACT)},validator\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "validator role requires a classic public key"):
            collect(source)

    def test_classic_assets_keep_their_own_identity(self):
        source = self.put([
            ("mainnet", ACCOUNT, "Example issuer", "community", "sep1_domain", ""),
            ("mainnet", ACCOUNT, "Example asset", "issuer", "sep1_domain", "USD"),
            ("mainnet", "", "Stellar Lumen", "stellar", "first_party", "XLM"),
        ])
        dist = self.root / "dist"
        build(source, dist)
        root = dist / "mainnet"
        manifest = json.loads((dist / "manifest.json").read_bytes())["networks"]["mainnet"]
        payload = (root / "assets.json").read_bytes()
        asset, native = json.loads(payload)
        self.assertEqual(manifest["count"], 1)
        self.assertEqual(manifest["assets"]["count"], 2)
        self.assertEqual(manifest["assets"]["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(asset["id"], "USD-" + ACCOUNT)
        self.assertEqual(asset["issuer"], ACCOUNT)
        self.assertEqual(asset["type"], "asset")
        self.assertEqual(asset["source"], "issuer")
        self.assertEqual(native["id"], "native")
        self.assertIsNone(native["issuer"])
        self.assertEqual(json.loads((root / "assets" / f"{asset['id']}.json").read_bytes()), asset)
        self.assertTrue((root / "addresses" / f"{ACCOUNT}.json").is_file())

    def test_rejects_invalid_asset_and_verification_combinations(self):
        source = self.put([("mainnet", CONTRACT, "Bad issuer", "community", "unverified", "USD")])
        with self.assertRaisesRegex(ValueError, "asset issuer must be an account"):
            collect(source)
        self.put([("mainnet", CONTRACT, "Bad proof", "community", "sep1_domain", "")])
        with self.assertRaisesRegex(ValueError, "SEP-1 domain verification requires an account or asset issuer"):
            collect(source)
        self.put([("mainnet", ACCOUNT, "", "community", "first_party", "")])
        with self.assertRaisesRegex(ValueError, "verification requires a label"):
            collect(source)
        self.put([("mainnet", ACCOUNT, "Example", "private-screening", "unverified", "")])
        with self.assertRaisesRegex(ValueError, "unknown public source"):
            collect(source)

    def test_companion_enrichment_projects_risk_flags_and_validator_hosting(self):
        source = self.put([
            ("mainnet", ACCOUNT, "Example Validator 1", "stellar", "first_party", ""),
            ("mainnet", CONTRACT, "Example Pool", "project", "first_party", ""),
        ])
        header, r1, r2 = source.read_text(encoding="utf-8").splitlines()
        source.write_text(f"{header},role\n{r1},validator\n{r2},\n", encoding="utf-8")
        data_dir = self.root / "data"
        data_dir.mkdir()
        (data_dir / "projects.csv").write_text(
            "network,id,name,category,domain,tags,logo,source,verification,reviewed_at\n"
            "mainnet,example,Example Protocol,DeFi,example.org,amm|pool,,project,first_party,2026-12-04\n",
            encoding="utf-8",
        )
        (data_dir / "memberships.csv").write_text(
            "network,project_id,target_type,target_id,role,source,reviewed_at\n"
            f"mainnet,example,address,{CONTRACT},AMM pool,project,2026-12-04\n",
            encoding="utf-8",
        )
        (data_dir / "risk_flags.csv").write_text(
            "network,target_type,target_id,type,severity,evidence,source,reviewed_at\n"
            f"mainnet,address,{CONTRACT},scam,high,https://example.org/evidence,stellarchain,2026-12-04\n",
            encoding="utf-8",
        )
        (data_dir / "validator_hosting.csv").write_text(
            "network,address,organisation,home_domain,host,hosting_provider,country,source,reviewed_at\n"
            f"mainnet,{ACCOUNT},Example Org,example.org,v1.example.org,,,stellar-rdap-geo,2026-12-04\n",
            encoding="utf-8",
        )
        dist = self.root / "dist"
        build(source, dist)
        manifest = json.loads((dist / "manifest.json").read_bytes())["networks"]["mainnet"]
        self.assertIn("projects", manifest)
        self.assertEqual(manifest["projects"]["count"], 1)
        projects = json.loads((dist / "mainnet/projects.json").read_bytes())
        self.assertEqual(projects[0]["id"], "example")
        self.assertEqual(projects[0]["members"][0]["id"], CONTRACT)
        c_rec = json.loads((dist / f"mainnet/addresses/{CONTRACT}.json").read_bytes())
        self.assertEqual(c_rec["project_id"], "example")
        self.assertEqual(c_rec["risk_flags"][0]["type"], "scam")
        v_rec = json.loads((dist / f"mainnet/addresses/{ACCOUNT}.json").read_bytes())
        self.assertIsNone(v_rec["validator"]["hosting_provider"])
        self.assertIsNone(v_rec["validator"]["country"])

        (data_dir / "memberships.csv").write_text(
            "network,project_id,target_type,target_id,role,source,reviewed_at\n"
            "mainnet,example,address,GAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAWHF,Role,project,2026-12-04\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "dangling membership target"):
            build(source, dist)
