"""Offline container/delivery contract checks; no Docker, YAML package or network.

These checks do not prove a registry push or ARM64 execution. The manual workflow
adds native image smoke tests before pushing the exact tested image.
"""

import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "Dockerfile").read_text()
IGNORE = (ROOT / ".dockerignore").read_text()
WORKFLOW = (ROOT / ".github/workflows/local-delivery.yml").read_text()
PROMOTE = (ROOT / ".github/workflows/promote-local.yml").read_text()
REGISTRY = "000000000000.dkr.ecr.us-east-2.localhost:4566"
AWS_WORKFLOWS = ("ci.yml", "publish-s3.yml", "frontend-rollback.yml")
LOCAL_MARKERS = ("floci", "FLOCI", "docker-desktop", "local-delivery",
                 "ctr --namespace")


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
        self.assertIn("default: linux/amd64", WORKFLOW)
        self.assertIn("- linux/arm64", WORKFLOW)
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
        self.assertEqual(len(blocks), 7)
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


class LocalLabTests(unittest.TestCase):
    """Docker Desktop amd64 lab: push a run_id-run_attempt tag, side-load it."""

    def side_load_block(self):
        blocks = [block for block in run_blocks()
                  if "ctr --namespace k8s.io images import -" in block]
        self.assertEqual(len(blocks), 1, "one side-load run block expected")
        return blocks[0]

    def test_lab_defaults_use_the_local_registry(self):
        for line in (
            f"default: {REGISTRY}",
            "default: http://localhost:4566",
            "default: docker-desktop",
            "default: us-east-2",
            "IMAGE_TAG: ${{ github.run_id }}-${{ github.run_attempt }}",
            "KUBE_CONTEXT: ${{ inputs.kube-context }}",
        ):
            with self.subTest(line=line):
                self.assertIn(line, WORKFLOW)
        self.assertNotIn(":5100", WORKFLOW)

    def test_image_uses_the_promotion_tag(self):
        self.assertIn('image="$REGISTRY/$REPOSITORY:$IMAGE_TAG"', WORKFLOW)
        self.assertIn('docker push "$image"', WORKFLOW)
        self.assertNotIn("$GITHUB_SHA-$GITHUB_RUN_ID", WORKFLOW)
        self.assertIn('[[ "$IMAGE_TAG" =~ ^[0-9]+-[0-9]+$ ]]', WORKFLOW)
        self.assertIn('"$KUBE_CONTEXT" =~ '
                      '^(docker-desktop|kind-[a-z0-9-]+|k3d-[a-z0-9-]+)$',
                      WORKFLOW)

    def test_side_load_imports_and_verifies_every_node(self):
        image = f"{REGISTRY}/deal-engine/frontend:4242-2"
        result, log, summary = run_side_load(self.side_load_block(), image)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = "\n".join(log)
        for node in ("desktop-control-plane", "desktop-worker",
                     "desktop-worker2", "desktop-worker3"):
            with self.subTest(node=node):
                self.assertIn(f"exec -i {node} ctr --namespace k8s.io "
                              "images import -", calls)
                self.assertIn(f"exec {node} ctr --namespace k8s.io images ls",
                              calls)
        self.assertIn(image, summary)
        self.assertIn("4 node", summary)

    def test_side_load_fails_when_a_node_lacks_the_image(self):
        for present in ("", f"{REGISTRY}/deal-engine/frontend:1-1"):
            with self.subTest(images=present):
                result, _, summary = run_side_load(
                    self.side_load_block(),
                    f"{REGISTRY}/deal-engine/frontend:4242-2", present)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("4242-2", summary)

    def promote_heredoc(self):
        match = re.search(
            r"python3 - <<'PY'\n(.*?)\n[ \t]*PY\b", PROMOTE, re.S)
        self.assertIsNotNone(match, "promotion inline editor is missing")
        return textwrap.dedent(match.group(1)) + "\n"

    def test_promotion_input_is_a_run_attempt_tag(self):
        self.assertIn("image-tag:", PROMOTE)
        self.assertNotIn("image-digest", PROMOTE)
        self.assertIn('[[ "$IMAGE_TAG" =~ ^[0-9]+-[0-9]+$ ]]', PROMOTE)
        self.assertIn(
            'test "$(git -C gitops diff --name-only)" = "$expected_file"',
            PROMOTE)

    def test_promotion_only_runs_from_the_default_branch(self):
        # Dispatched workflows run from the selected branch with repo secrets;
        # only the reviewed default-branch file may mint the GitOps App token.
        job = PROMOTE.split("  propose:\n", 1)[1]
        header = job.split("steps:", 1)[0]
        self.assertIn("if: github.ref == format('refs/heads/{0}', "
                      "github.event.repository.default_branch)", header)
        # The real boundary: the App key is an environment secret whose
        # deployment branch policy admits only the default branch.
        self.assertIn("environment: gitops-promotion\n", header)

    def test_promotion_edits_only_the_frontend_image_tag(self):
        values = (
            "image:\n"
            f"  repository: {REGISTRY}/deal-engine/frontend\n"
            '  tag: ""\n'
            "  pullPolicy: Never\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frontend-values.yaml"
            path.write_text(values)
            result = subprocess.run(
                ["python3", "-c", self.promote_heredoc()],
                env={**os.environ, "IMAGE_TAG": "4242-2",
                     "VALUES_FILE": str(path)},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(path.read_text(),
                             values.replace('  tag: ""', "  tag: 4242-2"))

            for tag, text in (
                ("bad", values), ("4242", values),
                ("4242-2", values.replace("deal-engine/frontend",
                                          "deal-engine/backend")),
                ("4242-2", values.replace(REGISTRY, "000000000000.dkr.ecr"
                                          ".us-east-2.localhost:5100")),
            ):
                with self.subTest(tag=tag, values=text):
                    path.write_text(text)
                    rejected = subprocess.run(
                        ["python3", "-c", self.promote_heredoc()],
                        env={**os.environ, "IMAGE_TAG": tag,
                             "VALUES_FILE": str(path)},
                        capture_output=True, text=True,
                    )
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertEqual(path.read_text(), text)


class AwsWorkflowIsolationTests(unittest.TestCase):
    def test_aws_workflows_stay_free_of_local_lab_wiring(self):
        for name in AWS_WORKFLOWS:
            text = (ROOT / ".github/workflows" / name).read_text()
            for marker in LOCAL_MARKERS:
                with self.subTest(workflow=name, marker=marker):
                    self.assertNotIn(marker, text)


def run_side_load(block, image, node_images=None):
    """Run the real side-load block against stub kubectl/docker binaries."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        binary = root / "bin"
        binary.mkdir()
        calls = root / "calls.log"
        docker = binary / "docker"
        docker.write_text(textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import os, sys
            args = sys.argv[1:]
            with open({str(calls)!r}, "a") as log:
                log.write(" ".join(args) + "\\n")
            if args[0] == "save":
                index = args.index("--output") if "--output" in args \\
                    else args.index("-o")
                with open(args[index + 1], "wb") as archive:
                    archive.write(b"archive")
                sys.exit(0)
            if args[:2] == ["image", "inspect"]:
                sys.exit(0)
            if args[0] == "exec":
                if "import" in args:
                    sys.stdin.buffer.read()
                    sys.exit(0)
                if "ls" in args:
                    print(os.environ.get("NODE_IMAGES", "").replace(",", "\\n"))
                    sys.exit(0)
            sys.exit(9)
            """))
        docker.chmod(0o755)
        kubectl = binary / "kubectl"
        kubectl.write_text(textwrap.dedent("""\
            #!/usr/bin/env python3
            import sys
            if "get" in sys.argv and "nodes" in sys.argv:
                print("desktop-control-plane")
                print("desktop-worker")
                print("desktop-worker2")
                print("desktop-worker3")
                sys.exit(0)
            sys.exit(9)
            """))
        kubectl.chmod(0o755)
        summary = root / "summary.md"
        summary.write_text("")
        env = {
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(root),
            "GITHUB_STEP_SUMMARY": str(summary),
            "REGISTRY": REGISTRY,
            "REPOSITORY": "deal-engine/frontend",
            "IMAGE_TAG": "4242-2",
            "KUBE_CONTEXT": "docker-desktop",
            "NODE_IMAGES": image if node_images is None else node_images,
        }
        result = subprocess.run(
            ["bash", "-c", block], env=env, text=True, capture_output=True,
        )
        log = calls.read_text().splitlines() if calls.exists() else []
        return result, log, summary.read_text()


if __name__ == "__main__":
    unittest.main(verbosity=2)
