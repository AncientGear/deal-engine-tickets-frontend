"""Offline container/delivery contract checks; no Docker, YAML package or network.

These checks do not prove a registry push or ARM64 execution. The manual workflow
adds native image smoke tests before pushing the exact tested image.
"""

import os
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "Dockerfile").read_text()
IGNORE = (ROOT / ".dockerignore").read_text()
WORKFLOW = (ROOT / ".github/workflows/local-delivery.yml").read_text()


def run_blocks():
    """Extract this workflow's literal run blocks without a YAML dependency."""
    lines = WORKFLOW.splitlines()
    for index, line in enumerate(lines):
        if line.strip() != "run: |":
            continue
        indent = len(line) - len(line.lstrip())
        body = []
        for following in lines[index + 1:]:
            if following.strip() and len(following) - len(following.lstrip()) <= indent:
                break
            body.append(following[indent + 2:])
        yield "\n".join(body) + "\n"


class LocalContainerTests(unittest.TestCase):
    def test_runtime_contract(self):
        self.assertIn("FROM nginxinc/nginx-unprivileged:", DOCKERFILE)
        self.assertIn("USER 101:101", DOCKERFILE)
        self.assertIn("COPY --chown=101:101 dist/", DOCKERFILE)
        self.assertNotIn("npm", DOCKERFILE)
        for contract in (
            "listen 8080;", "EXPOSE 8080", "HEALTHCHECK",
            "try_files $uri $uri/ /index.html;",
            "location /assets/ { try_files $uri =404; }",
            "access_log /dev/stdout;",
            "error_log /dev/stderr warn;",
            'Cache-Control "no-store"',
            'ENTRYPOINT ["nginx", "-g", "daemon off;"]',
        ):
            self.assertIn(contract, DOCKERFILE)

    def test_build_context_is_allowlisted(self):
        rules = [line for line in IGNORE.splitlines()
                 if line and not line.startswith("#")]
        self.assertEqual(rules, ["**", "!Dockerfile", "!dist/", "!dist/**"])

    def test_manual_trusted_runner_only(self):
        self.assertIn("workflow_dispatch:", WORKFLOW)
        self.assertNotIn("pull_request:", WORKFLOW)
        self.assertNotIn("  push:", WORKFLOW)
        self.assertIn('["self-hosted", "linux", "local-delivery"]', WORKFLOW)
        self.assertIn('test "$GITHUB_REF" = "refs/heads/$DEFAULT_BRANCH"', WORKFLOW)
        self.assertLess(WORKFLOW.index("Require trusted branch"),
                        WORKFLOW.index("actions/checkout"))
        self.assertIn("persist-credentials: false", WORKFLOW)
        self.assertNotIn("id-token: write", WORKFLOW)
        self.assertNotIn("configure-aws-credentials", WORKFLOW)
        self.assertIn("AWS_SHARED_CREDENTIALS_FILE: /dev/null", WORKFLOW)

    def test_native_architecture_explicit(self):
        self.assertIn("default: linux/arm64", WORKFLOW)
        self.assertIn("- linux/amd64", WORKFLOW)
        self.assertIn("aarch64|arm64) native=linux/arm64", WORKFLOW)
        self.assertIn("x86_64) native=linux/amd64", WORKFLOW)
        self.assertIn('test "$PLATFORM" = "$native"', WORKFLOW)
        self.assertIn('--platform "$PLATFORM" --load', WORKFLOW)
        self.assertNotIn("setup-qemu", WORKFLOW)

    def test_tested_image_is_pushed_without_rebuild(self):
        sequence = [
            "python3 scripts/tests/test_local_container.py",
            "npm ci", "npm run build", "docker buildx build",
            "docker exec", 'docker push "$image"',
            'docker buildx imagetools inspect "$image"',
        ]
        offsets = [WORKFLOW.index(text) for text in sequence]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(WORKFLOW.count("docker buildx build"), 1)
        self.assertIn("http://127.0.0.1:8080/client/route", WORKFLOW)
        self.assertIn('test "$(id -u)" != 0', WORKFLOW)
        self.assertIn('reference="$REGISTRY/$REPOSITORY@$digest"', WORKFLOW)
        self.assertIn('^sha256:[0-9a-f]{64}$', WORKFLOW)
        self.assertIn('>> "$GITHUB_OUTPUT"', WORKFLOW)
        self.assertIn('>> "$GITHUB_STEP_SUMMARY"', WORKFLOW)
        self.assertIn("actions/upload-artifact@v4", WORKFLOW)
        for command in ("describe-repositories", "get-login-password"):
            self.assertIn(f'aws --endpoint-url "$ECR_ENDPOINT" ecr {command}',
                          WORKFLOW)
        self.assertIn('docker logout "$REGISTRY"', WORKFLOW)

    def test_all_workflow_shell_blocks_parse(self):
        blocks = list(run_blocks())
        self.assertEqual(len(blocks), 6)
        for block in blocks:
            with self.subTest(block=block.splitlines()[0]):
                result = subprocess.run(
                    ["bash", "-n"], input=block, text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(block.startswith("set -euo pipefail"))

    def test_endpoint_validation_positive_and_negative(self):
        # Exercise the exact inline validator used before any network operations.
        match = re.search(
            r"python3 - <<'PY'\n(.*?)\nPY", "\n".join(run_blocks()), re.S,
        )
        assert match is not None, "Workflow inline validator is missing"
        validator = match.group(1)
        valid = {
            "ECR_ENDPOINT": "http://floci.internal:4566",
            "REGISTRY": "registry.internal:5000",
            "REPOSITORY": "deal-engine/frontend",
        }
        cases = [({}, True)]
        for key, value in (
            ("ECR_ENDPOINT", "file:///etc/passwd"),
            ("ECR_ENDPOINT", "http://user:pass@floci.internal"),
            ("ECR_ENDPOINT", "http://floci.internal?token=bad"),
            ("REGISTRY", "https://registry.internal"),
            ("REGISTRY", "registry.internal; echo bad"),
            ("REPOSITORY", "../other"),
            ("REPOSITORY", "frontend; echo bad"),
        ):
            cases.append(({key: value}, False))
        for overrides, accepted in cases:
            with self.subTest(overrides=overrides):
                result = subprocess.run(
                    ["python3", "-c", validator],
                    env={**os.environ, **valid, **overrides},
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode == 0, accepted, result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
