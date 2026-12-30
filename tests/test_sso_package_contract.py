"""Validate the Core 1.5.0 SSO contract on static and real Helm-rendered Packages."""
import os
from pathlib import Path
import subprocess
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
APPS = {"a11oy", "amaru", "killinchu", "rosie", "sentra"}
EXPECTED_PACKAGES = {f"szl-{app}" for app in APPS} | {"szl-defensive-control-plane"}


class SsoPackageContractTests(unittest.TestCase):
    def assert_packages(self, documents, domain):
        packages = [doc for doc in documents if doc and doc.get("kind") == "Package"]
        self.assertEqual(len(packages), len(EXPECTED_PACKAGES))
        self.assertEqual({doc["metadata"]["name"] for doc in packages}, EXPECTED_PACKAGES)
        for package in packages:
            name = package["metadata"]["name"]
            with self.subTest(package=name):
                rules = package["spec"]["network"]["allow"]
                for rule in rules:
                    if "remoteNamespace" in rule or "remoteSelector" in rule:
                        self.assertTrue({"remoteGenerated", "remoteCidr", "remoteHost"}.isdisjoint(rule))
                        self.assertIn(rule.get("remoteProtocol", "TCP"), ("TCP", "UDP"))
                if name == "szl-defensive-control-plane":
                    self.assertNotIn("sso", package["spec"])
                    continue
                keycloak = [rule for rule in rules if rule.get("remoteNamespace") == "keycloak"]
                # Preserve the declared destination while correcting admission semantics.
                # Port 8443 connectivity is explicitly unqualified; see the contract doc.
                self.assertEqual(keycloak, [{
                    "direction": "Egress", "description": "Keycloak OIDC token endpoint",
                    "remoteNamespace": "keycloak",
                    "remoteSelector": {"app.kubernetes.io/name": "keycloak"},
                    "port": 8443, "remoteProtocol": "TCP",
                }])
                self.assertEqual(len(package["spec"]["sso"]), 1)
                client = package["spec"]["sso"][0]
                self.assertEqual(client["clientId"], f"uds-{name}")
                self.assertEqual(client["secretConfig"]["name"], f"{name}-oidc-secret")
                template = client["secretConfig"]["template"]
                self.assertIsInstance(template, dict)
                self.assertEqual(template, {
                    "OIDC_CLIENT_ID": "clientField(clientId)",
                    "OIDC_CLIENT_SECRET": "clientField(secret)",
                    "OIDC_ISSUER": f"https://sso.{domain}/realms/uds",
                })

    def test_static_packages_use_the_operator_template_contract(self):
        documents = [yaml.safe_load(path.read_text()) for path in
                     sorted((ROOT / "configs/packages").glob("*.yaml"))]
        self.assert_packages(documents, "uds.dev")

    def test_actual_helm_outputs_preserve_credentials_and_environment_issuer(self):
        helm = os.environ.get("HELM_BIN", "helm")
        profiles = ((None, "uds.dev"), ("dev", "uds.dev"),
                    ("staging", "staging.uds.dev"), ("prod", "uds.dev"),
                    ("custom-domain", "contract.example"))
        for profile, domain in profiles:
            with self.subTest(profile=profile or "default"):
                command = [helm, "template", "szl-contract", str(ROOT / "chart")]
                if profile == "custom-domain":
                    command += ["--set", f"global.domain={domain}"]
                elif profile:
                    command += ["-f", str(ROOT / "chart/values" / f"{profile}.yaml")]
                result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_packages(list(yaml.safe_load_all(result.stdout)), domain)


if __name__ == "__main__":
    unittest.main()
