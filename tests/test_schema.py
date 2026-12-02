from __future__ import annotations

import unittest
from uuid import uuid4

from engineering_dispatcher.errors import ValidationError
from engineering_dispatcher.policy import RepositoryPolicy
from engineering_dispatcher.schema import MAX_TASK_BYTES, validate_request


ALLOWED = {"broker-core": "/srv/repos/broker-core"}


def valid_raw() -> dict[str, object]:
    return {
        "version": 1,
        "request_id": str(uuid4()),
        "paperclip_issue_id": str(uuid4()),
        "repository": "broker-core",
        "base_sha": "a" * 40,
        "task": "Add a deterministic offline broker.",
        "writable_paths": ["src", "tests/unit"],
        "executor": "codex-build",
        "timeout_seconds": 900,
    }


class RequestValidationTests(unittest.TestCase):
    def test_valid_request_acceptance(self) -> None:
        request = validate_request(valid_raw(), ALLOWED)
        self.assertEqual(request.repository, "broker-core")
        self.assertEqual(len(request.request_hash), 64)

    def test_unknown_fields_rejected(self) -> None:
        raw = valid_raw()
        raw["environment"] = {"TOKEN": "client-controlled"}
        with self.assertRaises(ValidationError):
            validate_request(raw, ALLOWED)

    def test_non_string_field_names_and_invalid_unicode_rejected(self) -> None:
        raw = valid_raw()
        raw[1] = "not-a-json-object-name"
        with self.assertRaises(ValidationError):
            validate_request(raw, ALLOWED)
        raw = valid_raw()
        raw["task"] = "invalid-surrogate-\ud800"
        with self.assertRaises(ValidationError):
            validate_request(raw, ALLOWED)

    def test_unknown_repository_rejected(self) -> None:
        raw = valid_raw()
        raw["repository"] = "not-allowed"
        with self.assertRaises(ValidationError):
            validate_request(raw, ALLOWED)

    def test_invalid_commit_sha_rejected(self) -> None:
        for value in ("abc", "A" * 40, "g" * 40):
            raw = valid_raw()
            raw["base_sha"] = value
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate_request(raw, ALLOWED)

    def test_traversal_and_absolute_paths_rejected(self) -> None:
        unsafe = (
            "../src",
            "src/../secrets",
            "src/name..suffix",
            "/etc",
            "src//nested",
            "src\\other",
            "src/.git/config",
            "src/\ncontrol",
        )
        for value in unsafe:
            raw = valid_raw()
            raw["writable_paths"] = [value]
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate_request(raw, ALLOWED)

    def test_unsupported_provider_rejected(self) -> None:
        for provider in ("claude", "payg", "codex-build-fallback"):
            raw = valid_raw()
            raw["executor"] = provider
            with self.subTest(provider=provider), self.assertRaises(ValidationError):
                validate_request(raw, ALLOWED)

    def test_production_timeout_contract_is_60_through_7200_seconds(self) -> None:
        for timeout in (59, 7201, 60.0):
            raw = valid_raw()
            raw["timeout_seconds"] = timeout
            with self.subTest(timeout=timeout), self.assertRaises(ValidationError):
                validate_request(raw, ALLOWED)
        for timeout in (60, 7200):
            raw = valid_raw()
            raw["timeout_seconds"] = timeout
            self.assertEqual(validate_request(raw, ALLOWED).timeout_seconds, timeout)

    def test_effective_policy_rejects_unsupported_writable_root(self) -> None:
        request = validate_request(
            {**valid_raw(), "writable_paths": ["infra"]}, ALLOWED
        )
        with self.assertRaises(ValidationError):
            RepositoryPolicy.create(ALLOWED).authorize_request_scope(request.writable_paths)

    def test_oversized_task_rejected(self) -> None:
        raw = valid_raw()
        raw["task"] = "x" * (MAX_TASK_BYTES + 1)
        with self.assertRaises(ValidationError):
            validate_request(raw, ALLOWED)

    def test_unsafe_identifiers_rejected(self) -> None:
        bad_repositories = ("../repo", "Repo With Spaces", "--repo", "repo/child")
        for repository in bad_repositories:
            raw = valid_raw()
            raw["repository"] = repository
            with self.subTest(repository=repository), self.assertRaises(ValidationError):
                validate_request(raw, {repository: "/srv/repo"})
        raw = valid_raw()
        raw["request_id"] = "not-a-uuid"
        with self.assertRaises(ValidationError):
            validate_request(raw, ALLOWED)

    def test_writable_order_is_normalized_for_hashing(self) -> None:
        first = valid_raw()
        second = dict(first)
        second["writable_paths"] = list(reversed(first["writable_paths"]))
        request_one = validate_request(first, ALLOWED)
        request_two = validate_request(second, ALLOWED)
        self.assertEqual(request_one.writable_paths, ("src", "tests/unit"))
        self.assertEqual(request_one.request_hash, request_two.request_hash)

    def test_repository_policy_is_server_owned(self) -> None:
        policy = RepositoryPolicy.create(ALLOWED)
        self.assertEqual(policy.resolve("broker-core"), "/srv/repos/broker-core")
        with self.assertRaises(ValidationError):
            policy.resolve("another")
        with self.assertRaises(ValidationError):
            RepositoryPolicy.create({"repo": "relative/path"})

    def test_client_cannot_override_executable_or_arguments(self) -> None:
        forbidden_fields = {
            "executable": "/tmp/tool",
            "flags": ["--danger"],
            "worktree": "/tmp/client-choice",
            "command": "sh -c anything",
        }
        for field, value in forbidden_fields.items():
            raw = valid_raw()
            raw[field] = value
            with self.subTest(field=field), self.assertRaises(ValidationError):
                validate_request(raw, ALLOWED)


if __name__ == "__main__":
    unittest.main()
