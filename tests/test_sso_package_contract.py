"""Validate the Core 1.5.0 SSO contract on static and real Helm-rendered Packages."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
APPS = {"a11oy", "amaru", "killinchu", "rosie", "sentra"}
EXPECTED_PACKAGES = {f"szl-{app}" for app in APPS} | {"szl-defensive-control-plane"}
STATIC_FAMILIES = ("configs/packages", "uds-packages")
METRICS_POLICY = Path("configs/ci/metrics-policy.yaml")


def static_package_paths(root):
    def contains_package(document):
        if not isinstance(document, dict):
            return False
        if document.get("kind") == "Package":
            return True
        return document.get("kind") == "List" and any(contains_package(item) for item in document.get("items", []))
    found = set()
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if (path.suffix not in (".yaml", ".yml") or not path.is_file()
                or relative.is_relative_to("chart/templates")):
            continue
        # Parse every static document, including comments, indented maps and Lists.
        # Invalid YAML raises; it must not silently disappear from the inventory.
        documents = list(yaml.safe_load_all(path.read_text()))
        if any(contains_package(document) for document in documents):
            found.add(relative)
    return found


class SsoPackageContractTests(unittest.TestCase):
    def assert_sso_defaults(self, client):
        # The packaged UDS Core 1.5.0 schema applies these fields on creation.
        # Compare types as well as values because Python considers False == 0.
        defaults = {"protocolMappers": [], "enabled": True, "alwaysDisplayInConsole": False,
                    "serviceAccountsEnabled": False, "publicClient": False}
        for key, expected in defaults.items():
            self.assertIn(key, client)
            self.assertIs(type(client[key]), type(expected))
            self.assertEqual(client[key], expected)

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
                self.assert_sso_defaults(client)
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
        for family in STATIC_FAMILIES:
            with self.subTest(family=family):
                documents = [yaml.safe_load(path.read_text()) for path in
                             sorted((ROOT / family).glob("*.yaml"))]
                self.assert_packages(documents, "uds.dev")

    def test_all_static_package_paths_are_covered(self):
        covered = {path.relative_to(ROOT) for family in STATIC_FAMILIES
                   for path in (ROOT / family).glob("*.yaml")}
        self.assertEqual(len(covered), 12)
        # This exact auxiliary path is covered by the dedicated metrics contract tests.
        auxiliary = [doc for doc in yaml.safe_load_all((ROOT / METRICS_POLICY).read_text())
                     if isinstance(doc, dict) and doc.get("kind") == "Package"]
        self.assertEqual(len(auxiliary), 1)
        self.assertEqual(auxiliary[0]["metadata"], {"name": "metrics-server", "namespace": "metrics-server"})
        self.assertNotIn("sso", auxiliary[0]["spec"])
        self.assertEqual(static_package_paths(ROOT), covered | {METRICS_POLICY})

    def test_static_inventory_parses_valid_forms_and_fails_on_invalid_yaml(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            forms = {
                "comment.yaml": "kind: Package # valid inline comment\n",
                "indented.yaml": "  apiVersion: uds.dev/v1alpha1\n  kind: Package\n",
                "multi.yaml": "kind: ConfigMap\n---\nkind: Package\n",
                "list.yaml": "kind: List\nitems:\n  - kind: Package\n",
            }
            for name, content in forms.items():
                (root / name).write_text(content)
            self.assertEqual(static_package_paths(root), {Path(name) for name in forms})
            (root / "broken.yaml").write_text("kind: [unterminated\n")
            with self.assertRaises(yaml.YAMLError):
                static_package_paths(root)

    def test_design_examples_preserve_the_operator_contract(self):
        # Check the copied contract fragments in both the generic YAML and the
        # illustrative Helm helper. Real chart rendering is tested separately.
        fences = re.findall(r"(?ms)^```[^\n]*\n(.*?)^```\s*$",
                            (ROOT / "SZL_FLEET_OVERLAY_DESIGN.md").read_text())
        examples = [block for block in fences if "secretConfig:" in block]
        self.assertEqual(len(examples), 2)
        for index, example in enumerate(examples):
            with self.subTest(example=index):
                block = re.search(r"(?m)^      standardFlowEnabled: true\n"
                                  r"((?:      [A-Za-z]+: .+\n){5})", example)
                self.assertIsNotNone(block)
                self.assert_sso_defaults(yaml.safe_load(block.group(1)))
                template = re.search(r"(?m)^        template:\s*\n"
                                     r"((?:          .+\n){3})", example)
                self.assertIsNotNone(template)
                values = yaml.safe_load(template.group(1))
                domain = "uds.dev" if index == 0 else "{{ .global.domain }}"
                self.assertEqual(values, {
                    "OIDC_CLIENT_ID": "clientField(clientId)",
                    "OIDC_CLIENT_SECRET": "clientField(secret)",
                    "OIDC_ISSUER": f"https://sso.{domain}/realms/uds",
                })
                self.assertIn("remoteNamespace: keycloak\n"
                              "        remoteSelector:\n"
                              "          app.kubernetes.io/name: keycloak\n"
                              "        port: 8443\n"
                              "        remoteProtocol: TCP", example)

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
