"""Offline contract checks for the local lab; no Docker, cluster or network.

The lab has no self-hosted runner (decision L17): delivery runs as
`scripts/local-lab/deliver.sh` on the developer machine, and GitHub only runs
`promote-local.yml`. The script tests stub npm, docker, kubectl and aws on PATH,
so they never touch a real daemon, cluster, registry or AWS account.
"""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "Dockerfile").read_text()
IGNORE = (ROOT / ".dockerignore").read_text()
DELIVER = ROOT / "scripts/local-lab/deliver.sh"
PROMOTE = (ROOT / ".github/workflows/promote-local.yml").read_text()
REGISTRY = "000000000000.dkr.ecr.us-east-2.localhost:4566"
IMAGE_REPOSITORY = f"{REGISTRY}/deal-engine/frontend"
NODES = ("desktop-control-plane", "desktop-worker", "desktop-worker2",
         "desktop-worker3")
TAG_PATTERN = r"^[1-9][0-9]*-[1-9][0-9]*$"
DELETED_WORKFLOWS = ("local-delivery.yml",)
# Byte-identical to origin/dev. Changing an AWS workflow must update its digest
# here, which makes the change explicit in review.
AWS_WORKFLOWS = {
    "ci.yml": "4118688f4b9bcdcae62f4141f2f0c18d"
              "e7da17e2c420e9815fb0fa042ac95643",
    "publish-s3.yml": "a0186917cc1fc4cf1704ca1f0552ac0"
                      "20cbc1df37a449ef65162a39dee3e3c28",
    "frontend-rollback.yml": "a6d833d97b73925338452701b67cc0107"
                             "16d74d28f59955eaf2417a977fdf774",
}
LOCAL_MARKERS = ("floci", "FLOCI", "docker-desktop", "local-delivery",
                 "ctr --namespace")

NPM_STUB = """#!/usr/bin/env python3
import os, sys

with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as handle:
    handle.write("npm " + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["run", "build"]:
    os.makedirs("dist/assets", exist_ok=True)
    with open("dist/index.html", "w", encoding="utf-8") as handle:
        handle.write("<html></html>")
sys.exit(int(os.environ.get("STUB_NPM_STATUS", "0")))
"""

DOCKER_STUB = """#!/usr/bin/env python3
import os, sys

args = sys.argv[1:]
log = os.environ["STUB_LOG"]
with open(log, "a", encoding="utf-8") as handle:
    handle.write("docker " + " ".join(args) + "\\n")
if not args:
    sys.exit(9)
verb = args[0]
if verb == "exec":
    if "import" in args:
        sys.stdin.buffer.read()
        sys.exit(0)
    if "ls" in args and "images" in args:
        override = os.environ.get("STUB_NODE_IMAGES")
        if override is not None:
            print(override.replace(",", "\\n"))
            sys.exit(0)
        with open(log, encoding="utf-8") as handle:
            built = []
            for line in handle:
                parts = line.split()
                if parts[:2] == ["docker", "build"] and "--tag" in parts:
                    built.append(parts[parts.index("--tag") + 1])
        try:
            print("\\n".join(built[-1:]), flush=True)
            # Real ctr keeps writing after the match; a reader that stops
            # early makes it die of SIGPIPE.
            for index in range(int(os.environ.get("STUB_LS_PADDING", "0"))):
                print(f"docker.io/library/filler:{index}", flush=True)
        except BrokenPipeError:
            sys.exit(141)
        sys.exit(0)
    if "id" in args and "-u" in args:
        print("101")
        sys.exit(0)
    sys.exit(0)
if verb == "save":
    index = args.index("--output") if "--output" in args else args.index("-o")
    with open(args[index + 1], "wb") as handle:
        handle.write(b"archive")
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    print("linux/amd64" if "Architecture" in fmt else "")
    sys.exit(0)
if verb == "run":
    print("stub-container")
    sys.exit(0)
if verb == "login":
    sys.stdin.read()
    sys.exit(0)
if verb == "logs":
    print("stub logs")
    sys.exit(0)
if verb in ("build", "tag", "push", "stop", "rm", "logout", "network"):
    sys.exit(0)
sys.exit(9)
"""

KUBECTL_STUB = """#!/usr/bin/env python3
import os, sys

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as handle:
    handle.write("kubectl " + " ".join(args) + "\\n")
if "get" in args and "nodes" in args:
    for name in %r[:int(os.environ.get("STUB_NODE_COUNT", "4"))]:
        print(name)
    sys.exit(0)
sys.exit(9)
""" % (NODES,)

AWS_STUB = """#!/usr/bin/env python3
import os, sys

args = sys.argv[1:]
log = os.environ["STUB_LOG"]
with open(log, "a", encoding="utf-8") as handle:
    handle.write("aws " + " ".join(args) + "\\n")
if os.environ.get("STUB_AWS_DOWN"):
    print("An error occurred (ConnectionError)", file=sys.stderr)
    sys.exit(255)
if "describe-repositories" in args:
    print(os.environ.get("STUB_MUTABILITY", "IMMUTABLE"))
    sys.exit(0)
if "describe-images" in args:
    tag = next((arg.split("=", 1)[1] for arg in args
                if arg.startswith("imageTag=")), "")
    if os.environ.get("STUB_ALL_TAGS_TAKEN"):
        print(tag)
        sys.exit(0)
    with open(log, encoding="utf-8") as handle:
        pushed = any(line.startswith("docker push ")
                     and line.rstrip().endswith(":" + tag)
                     for line in handle)
    if pushed:
        print(tag)
        sys.exit(0)
    print("An error occurred (ImageNotFoundException)", file=sys.stderr)
    sys.exit(254)
if "get-login-password" in args:
    print("stub-password")
    sys.exit(0)
sys.exit(9)
"""

STUBS = {
    "npm": NPM_STUB,
    "docker": DOCKER_STUB,
    "kubectl": KUBECTL_STUB,
    "aws": AWS_STUB,
}
PROJECT_FILES = ("Dockerfile", "package.json", "package-lock.json",
                 ".dockerignore")


def printed_tag(result):
    match = re.search(r"^Tag: (\S+)$", result.stdout, re.M)
    if match is None:
        raise AssertionError("no tag on stdout:\n" + result.stdout +
                             result.stderr)
    return match.group(1)


class ImageContractTests(unittest.TestCase):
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

    def test_non_root_user_is_documented(self):
        lines = DOCKERFILE.splitlines()
        index = lines.index("USER 101:101")
        comments = []
        for line in reversed(lines[:index]):
            if not line.startswith("#"):
                break
            comments.append(line)
        documented = " ".join(comments)
        self.assertIn("101", documented, "no comment explains the uid above USER")
        self.assertIn("conf.d", documented)

    def test_build_context_is_allowlisted(self):
        rules = [line for line in IGNORE.splitlines()
                 if line and not line.startswith("#")]
        self.assertEqual(rules, ["**", "!Dockerfile", "!dist/", "!dist/**"])


class DeliverScriptTests(unittest.TestCase):
    """scripts/local-lab/deliver.sh: build, smoke, push, side-load."""

    def deliver(self, *arguments, **environment):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        project = root / "project"
        (project / "scripts/local-lab").mkdir(parents=True)
        for name in PROJECT_FILES:
            shutil.copy2(ROOT / name, project / name)
        script = project / "scripts/local-lab/deliver.sh"
        shutil.copy2(DELIVER, script)
        script.chmod(0o755)
        binary = root / "bin"
        binary.mkdir()
        for name, source in STUBS.items():
            path = binary / name
            path.write_text(source, encoding="utf-8")
            path.chmod(0o755)
        calls = root / "calls.log"
        calls.write_text("", encoding="utf-8")
        env = {
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "STUB_LOG": str(calls),
            "TMPDIR": str(root),
        }
        env.pop("AWS_PROFILE", None)
        env.update({key: str(value) for key, value in environment.items()})
        result = subprocess.run(
            ["bash", str(script), *arguments], env=env, cwd=str(project),
            text=True, capture_output=True,
        )
        return result, calls.read_text().splitlines()

    def test_script_parses_and_is_executable(self):
        self.assertTrue(DELIVER.exists(), f"{DELIVER} is missing")
        self.assertTrue(os.access(DELIVER, os.X_OK), "deliver.sh not executable")
        parsed = subprocess.run(["bash", "-n", str(DELIVER)],
                                capture_output=True, text=True)
        self.assertEqual(parsed.returncode, 0, parsed.stderr)

    def test_utc_timestamp_tag_with_attempt_one_by_default(self):
        result, _ = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        tag = printed_tag(result)
        self.assertRegex(tag, TAG_PATTERN)
        stamp, attempt = tag.rsplit("-", 1)
        self.assertEqual(attempt, "1")
        self.assertEqual(len(stamp), 14)
        self.assertLess(
            abs((datetime.strptime(stamp, "%Y%m%d%H%M%S")
                 .replace(tzinfo=timezone.utc) - datetime.now(timezone.utc))
                .total_seconds()),
            300,
            "tag must start with the current UTC time",
        )

    def test_attempt_flag_sets_the_tag_suffix(self):
        result, calls = self.deliver("--attempt", "7")
        self.assertEqual(result.returncode, 0, result.stderr)
        tag = printed_tag(result)
        self.assertRegex(tag, TAG_PATTERN)
        self.assertTrue(tag.endswith("-7"), tag)
        self.assertIn(f"docker push {IMAGE_REPOSITORY}:{tag}", calls)

    def test_rejects_attempts_that_break_the_tag_format(self):
        for value in ("0", "01", "-1", "abc", "1.5", ""):
            with self.subTest(attempt=value):
                result, calls = self.deliver("--attempt", value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("attempt", result.stderr.lower())
                self.assertFalse([call for call in calls
                                  if call.startswith("docker ")])

    def test_builds_once_pushes_and_side_loads_the_same_tag(self):
        result, calls = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        tag = printed_tag(result)
        image = f"{IMAGE_REPOSITORY}:{tag}"
        self.assertEqual(len([call for call in calls
                              if call.startswith("docker build ")]), 1, calls)
        self.assertTrue(
            any(call.startswith(
                f"docker build --platform linux/amd64 --tag {image} ")
                for call in calls), calls)
        smoke = next(index for index, call in enumerate(calls)
                     if call.startswith("docker exec ") and "wget" in call)
        push = next(index for index, call in enumerate(calls)
                    if call.startswith("docker push "))
        self.assertLess(smoke, push, "the tested image must be the pushed one")
        self.assertIn(f"docker push {image}", calls)
        self.assertIn("promote-local.yml", result.stdout)

    def test_smoke_test_covers_root_routes_and_non_root_user(self):
        result, calls = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        joined = "\n".join(calls)
        self.assertIn("http://127.0.0.1:8080/", joined)
        self.assertIn("http://127.0.0.1:8080/client/route", joined)
        self.assertIn("sh -c test \"$(id -u)\" != 0", joined)
        self.assertTrue(any(call.startswith("npm ci") for call in calls), calls)
        self.assertIn("npm run build", calls)

    def test_imports_and_verifies_every_node(self):
        result, calls = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        for node in NODES:
            with self.subTest(node=node):
                self.assertIn(
                    f"docker exec -i {node} ctr --namespace k8s.io "
                    "images import -", calls)
                self.assertIn(
                    f"docker exec {node} ctr --namespace k8s.io images ls -q",
                    calls)
        self.assertIn("4 node", result.stdout)

    def test_verification_survives_a_long_image_listing(self):
        # grep -q exits on the first match; under pipefail the writer's
        # SIGPIPE must not turn a found image into a failed delivery.
        result, _ = self.deliver(STUB_LS_PADDING="20000")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("4 node", result.stdout)

    def test_node_access_is_checked_before_the_push(self):
        result, calls = self.deliver()
        self.assertEqual(result.returncode, 0, result.stderr)
        node_check = next(index for index, call in enumerate(calls)
                          if call.startswith("kubectl ") and "get nodes" in call)
        push = next(index for index, call in enumerate(calls)
                    if call.startswith("docker push "))
        self.assertLess(node_check, push)

    def test_stops_before_pushing_when_no_node_is_reachable(self):
        result, calls = self.deliver(STUB_NODE_COUNT="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no nodes", result.stderr)
        self.assertFalse([call for call in calls
                          if call.startswith("docker push")])

    def test_rejects_any_context_but_docker_desktop(self):
        for context in ("kind-practice", "kind-local", "k3d-lab",
                        "docker-desktop-evil"):
            with self.subTest(context=context):
                result, calls = self.deliver(KUBE_CONTEXT=context)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("docker-desktop", result.stderr)
                self.assertFalse([call for call in calls
                                  if call.startswith("docker push")])

    def test_a_node_that_misses_the_image_fails_the_delivery(self):
        result, calls = self.deliver(
            STUB_NODE_IMAGES=f"{IMAGE_REPOSITORY}:1-1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("desktop-control-plane", result.stderr)
        self.assertTrue([call for call in calls
                         if call.startswith("docker push")])

    def test_refuses_to_overwrite_an_existing_tag(self):
        result, calls = self.deliver(STUB_ALL_TAGS_TAKEN="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("overwrite", result.stderr)
        self.assertFalse([call for call in calls
                          if call.startswith("docker push")])

    def test_requires_the_immutable_repository(self):
        result, calls = self.deliver(STUB_MUTABILITY="MUTABLE")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("IMMUTABLE", result.stderr)
        self.assertFalse([call for call in calls
                          if call.startswith("docker build")])

    def test_refuses_a_real_aws_profile(self):
        result, calls = self.deliver(AWS_PROFILE="production")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AWS_PROFILE", result.stderr)
        self.assertEqual(calls, [])


class PromotionTests(unittest.TestCase):
    def test_promotion_input_is_a_lab_tag(self):
        self.assertIn("image-tag:", PROMOTE)
        self.assertNotIn("image-digest", PROMOTE)
        self.assertIn(TAG_PATTERN, PROMOTE)
        self.assertNotIn("[0-9]+-[0-9]+", PROMOTE)
        self.assertIn(
            'test "$(git -C gitops diff --name-only)" = "$expected_file"',
            PROMOTE)

    def test_promotion_rejects_zero_and_leading_zero_tags(self):
        script = PROMOTE.split("name: Validate promotion input", 1)[1]
        script = textwrap.dedent(script.split("run: |\n", 1)[1]
                                 .split("\n      - name:", 1)[0])
        for value, accepted in (("4242-2", True), ("1-1", True),
                                ("0-0", False), ("0123-2", False),
                                ("1-02", False), ("bad", False)):
            with self.subTest(tag=value):
                result = subprocess.run(
                    ["bash", "-c", script],
                    env={**os.environ, "IMAGE_TAG": value},
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode == 0, accepted,
                                 result.stderr)

    def test_promotion_only_runs_from_the_default_branch(self):
        # Dispatched workflows run from the selected branch with that branch's
        # files; only the reviewed default-branch file may mint the App token.
        job = PROMOTE.split("  propose:\n", 1)[1]
        header = job.split("steps:", 1)[0]
        # Same single branch as the environment policy (dev), not a second
        # source of truth such as the repository default branch.
        self.assertIn("if: github.ref == 'refs/heads/dev'\n", header)
        # The real boundary: the App key is an environment secret whose
        # deployment branch policy admits only the default branch.
        self.assertIn("environment: gitops-promotion\n", header)

    def test_promotion_edits_only_the_frontend_image_tag(self):
        match = re.search(r"python3 - <<'PY'\n(.*?)\n[ \t]*PY\b", PROMOTE, re.S)
        self.assertIsNotNone(match, "promotion inline editor is missing")
        code = textwrap.dedent(match.group(1)) + "\n"
        values = (
            "image:\n"
            f"  repository: {IMAGE_REPOSITORY}\n"
            '  tag: ""\n'
            "  pullPolicy: Never\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frontend-values.yaml"
            path.write_text(values)
            result = subprocess.run(
                ["python3", "-c", code],
                env={**os.environ, "IMAGE_TAG": "4242-2",
                     "VALUES_FILE": str(path)},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(path.read_text(),
                             values.replace('  tag: ""', "  tag: 4242-2"))

            for tag, text in (
                ("bad", values), ("4242", values), ("0-0", values),
                ("4242-2", values.replace("deal-engine/frontend",
                                          "deal-engine/backend")),
                ("4242-2", values.replace(REGISTRY, "000000000000.dkr.ecr"
                                          ".us-east-2.localhost:5100")),
            ):
                with self.subTest(tag=tag, values=text):
                    path.write_text(text)
                    rejected = subprocess.run(
                        ["python3", "-c", code],
                        env={**os.environ, "IMAGE_TAG": tag,
                             "VALUES_FILE": str(path)},
                        capture_output=True, text=True,
                    )
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertEqual(path.read_text(), text)


class WorkflowIsolationTests(unittest.TestCase):
    def test_no_workflow_requests_a_self_hosted_runner(self):
        workflows = sorted((ROOT / ".github/workflows").glob("*.y*ml"))
        self.assertTrue(workflows, "no workflow files found")
        for path in workflows:
            with self.subTest(workflow=path.name):
                self.assertNotIn("self-hosted", path.read_text())

    def test_self_hosted_runner_workflow_is_deleted(self):
        for name in DELETED_WORKFLOWS:
            with self.subTest(workflow=name):
                self.assertFalse((ROOT / ".github/workflows" / name).exists())

    def test_aws_workflows_are_unchanged(self):
        for name, digest in AWS_WORKFLOWS.items():
            with self.subTest(workflow=name):
                path = ROOT / ".github/workflows" / name
                data = path.read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
                for marker in LOCAL_MARKERS:
                    self.assertNotIn(marker, data.decode())


if __name__ == "__main__":
    unittest.main(verbosity=2)
