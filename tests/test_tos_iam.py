import asyncio
import hashlib
import io
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from botocore.exceptions import ClientError

import app.main as main
import app.tos_credentials as credentials_module
from app.config import Settings
from app.live_models import LiveRecord, LiveSession
from app.live_repository import LiveRepository
from app.models import GenerateRequest, GenerateResponse
from app.tos_credentials import (
    TosCredentials,
    TosCredentialsUnavailable,
    VefaasRoleCredentials,
)
from app.tos_repository import TosGenerationRepository
from tests.test_pack_completeness import make_result


class FakeS3Client:
    """In-memory S3 operations used by the real TOS repository."""

    def __init__(self):
        self.objects = {}
        self.lifecycle = [
            {"ID": f"debate-buddy-expire-{name}", "Status": "Enabled",
             "Prefix": f"debate-buddy/{name}/", "Expiration": {"Days": 360}}
            for name in ("packs", "sessions")
        ]

    @staticmethod
    def error(status, code):
        return ClientError(
            {"Error": {"Code": code, "Message": code},
             "ResponseMetadata": {"HTTPStatusCode": status}},
            "FakeOperation",
        )

    def head_bucket(self, **_):
        return {}

    def get_bucket_acl(self, **_):
        return {"Grants": [{"Grantee": {"Type": "CanonicalUser", "ID": "owner"},
                            "Permission": "FULL_CONTROL"}]}

    def get_bucket_lifecycle_configuration(self, **_):
        return {"Rules": self.lifecycle}

    def put_object(self, **kwargs):
        key = kwargs["Key"]
        current = self.objects.get(key)
        if kwargs.get("IfNoneMatch") == "*" and current is not None:
            raise self.error(412, "PreconditionFailed")
        if kwargs.get("IfMatch") and (
            current is None or current["ETag"] != kwargs["IfMatch"]
        ):
            raise self.error(412, "PreconditionFailed")
        body = kwargs["Body"]
        etag = hashlib.md5(body).hexdigest()
        self.objects[key] = {"Body": body, "ETag": etag}
        return {"ETag": f'"{etag}"'}

    def get_object(self, **kwargs):
        item = self.objects.get(kwargs["Key"])
        if item is None:
            raise self.error(404, "NoSuchKey")
        return {"Body": io.BytesIO(item["Body"]), "ETag": f'"{item["ETag"]}"'}

    def delete_object(self, **kwargs):
        item = self.objects.get(kwargs["Key"])
        if kwargs.get("IfMatch") and (
            item is None or item["ETag"] != kwargs["IfMatch"]
        ):
            raise self.error(412, "PreconditionFailed")
        self.objects.pop(kwargs["Key"], None)

    def delete_objects(self, **kwargs):
        for item in kwargs["Delete"]["Objects"]:
            self.objects.pop(item["Key"], None)

    def list_objects_v2(self, **kwargs):
        return {
            "Contents": [{"Key": key} for key in sorted(self.objects)
                         if key.startswith(kwargs["Prefix"])],
            "IsTruncated": False,
        }


def make_request():
    return GenerateRequest(
        motion=make_result().motion, side="Proposition", speaker_roles=["1st Speaker"]
    )


def make_response():
    return GenerateResponse(structured_result=make_result(), markdown_result="# Test pack")


def record():
    return LiveRecord(
        event_id="a" * 32, speaker_side="Proposition", round="1",
        captured_at=datetime.now(timezone.utc), summary="Homework reduces rest time.",
    )


def headers(version="one"):
    return dict(zip(
        VefaasRoleCredentials.HEADER_NAMES,
        (f"test-ak-{version}", f"test-sk-{version}", f"test-token-{version}"),
    ))


def config(**kwargs):
    return Settings(
        _env_file=None, storage_backend="tos", tos_bucket="test-bucket",
        byteplus_ak=None, byteplus_sk=None, **kwargs,
    )


def repository(provider):
    return TosGenerationRepository(
        endpoint="https://tos-ap-southeast-1.bytepluses.com",
        region="ap-southeast-1", bucket="test-bucket",
        credentials_provider=provider,
    )


def test_auth_settings_and_import_time_client_deferred(monkeypatch):
    monkeypatch.delenv("_FAAS_RUNTIME_PORT", raising=False)
    settings = config()
    assert settings.effective_tos_auth_mode == "static"
    assert not settings.tos_ready
    monkeypatch.setenv("_FAAS_RUNTIME_PORT", "8000")
    assert settings.effective_tos_auth_mode == "iam"
    assert settings.tos_ready
    monkeypatch.setattr(main, "settings", settings)
    repo = main.build_generation_repository()
    assert repo.credentials_provider is not None
    assert repo._client is None
    with pytest.raises(TosCredentialsUnavailable):
        _ = repo.client
    # Explicit IAM ignores even complete legacy keys.
    settings = Settings(
        _env_file=None, storage_backend="tos", tos_auth_mode="iam", tos_bucket="test",
        byteplus_ak="legacy-ak", byteplus_sk="legacy-sk",
    )
    monkeypatch.setattr(main, "settings", settings)
    repo = main.build_generation_repository()
    assert repo._static_credentials is None
    with pytest.raises(TosCredentialsUnavailable):
        _ = repo.client
    assert Settings(
        _env_file=None, byteplus_ak="static", byteplus_sk="static", tos_bucket="test"
    ).effective_tos_auth_mode == "static"
    assert not config(tos_auth_mode="static").tos_ready


def test_local_headers_are_ignored_and_errors_redacted():
    provider = VefaasRoleCredentials(trusted_runtime=False)
    with provider.bind(headers()) as ready:
        assert not ready
        with pytest.raises(TosCredentialsUnavailable) as exc:
            provider.get()
    for secret in headers().values():
        assert secret not in str(exc.value)
        assert secret not in repr(TosCredentials(*headers().values()))
    assert not provider.available


def test_missing_headers_cannot_reuse_previous_request_and_background_cache_expires(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(credentials_module.time, "monotonic", lambda: now[0])
    provider = VefaasRoleCredentials(trusted_runtime=True)
    with provider.bind(headers()):
        expected = provider.get()
        now[0] += 301
        assert provider.get() == expected  # Long active requests retain their credentials.
    assert not provider.available
    with provider.bind(headers()):
        assert provider.available
    assert provider.get() == expected
    for incomplete in ({}, {VefaasRoleCredentials.HEADER_NAMES[0]: "partial"}, {
        **headers(), VefaasRoleCredentials.HEADER_NAMES[2]: " ",
    }):
        with provider.bind(incomplete) as ready:
            assert not ready
            with pytest.raises(TosCredentialsUnavailable):
                provider.get()
    assert provider.available  # Invalid requests don't replace the background cache.
    now[0] += 301
    with pytest.raises(TosCredentialsUnavailable):
        provider.get()


def test_sts_token_signed_and_rotation_does_not_mutate_old_client(monkeypatch):
    # These clients only generate signatures; no network or default AWS chain.
    provider = VefaasRoleCredentials(trusted_runtime=True)
    repo = repository(provider)
    with provider.bind(headers()):
        first = repo.client
        assert first is repo.client
        signed = first.generate_presigned_url(
            "get_object", Params={"Bucket": "test-bucket", "Key": "sample"}
        )
        assert "X-Amz-Security-Token=test-token-one" in signed
    with provider.bind(headers("two")):
        second = repo.client
        assert second is not first
        assert second._request_signer._credentials.token == "test-token-two"
        assert first._request_signer._credentials.token == "test-token-one"
    static = TosGenerationRepository(
        access_key="static-ak", secret_key="static-sk", session_token="static-sts",
        endpoint="https://tos-ap-southeast-1.bytepluses.com",
        region="ap-southeast-1", bucket="test-bucket",
    )
    assert static.client._request_signer._credentials.token == "static-sts"


@pytest.mark.asyncio
async def test_active_request_rotation_and_invalid_concurrent_scope_isolation(monkeypatch):
    provider = VefaasRoleCredentials(trusted_runtime=True)
    first_bound, second_bound = asyncio.Event(), asyncio.Event()

    async def first():
        with provider.bind(headers()):
            first_bound.set()
            await second_bound.wait()
            # A long request uses newly injected credentials from the same function role.
            assert provider.get().session_token == "test-token-two"
            with provider.bind({}):
                with pytest.raises(TosCredentialsUnavailable):
                    await asyncio.to_thread(provider.get)
            assert provider.available

    async def second():
        await first_bound.wait()
        with provider.bind(headers("two")):
            second_bound.set()
            assert (await asyncio.to_thread(provider.get)).session_token == "test-token-two"

    await asyncio.gather(first(), second())
    assert provider.get().session_token == "test-token-two"


@pytest.fixture
def iam_app(monkeypatch):
    monkeypatch.setenv("_FAAS_RUNTIME_PORT", "8000")
    provider = VefaasRoleCredentials(trusted_runtime=True)
    repo, client, builds = repository(provider), FakeS3Client(), []

    def build(credentials):
        builds.append(credentials)
        return client

    monkeypatch.setattr(repo, "_build_client", build)
    monkeypatch.setattr(main, "settings", config(tos_auth_mode="iam"))
    monkeypatch.setattr(main, "generation_repository", repo)
    monkeypatch.setattr(main, "live_repository", LiveRepository(repo))
    monkeypatch.setattr(main, "storage_ready", False)
    monkeypatch.setattr(main, "live_storage_ready", False)
    monkeypatch.setattr(main, "storage_error", None)
    monkeypatch.setattr(main, "storage_initialization_lock", None)
    monkeypatch.setattr(main.rules_skill, "load", AsyncMock(return_value=main.rules_skill.status))
    return repo, client, builds


@pytest.mark.asyncio
async def test_cold_start_first_request_history_live_and_lease(iam_app):
    repo, fake, builds = iam_app
    async with main.lifespan(main.app):
        assert not main.storage_ready
        assert builds == []
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(main.app), base_url="http://test"
        ) as client:
            health = await client.get("/api/health")
            assert health.json()["storage_error"] == "TosCredentialsUnavailable"
            assert (await client.get("/")).status_code == 200
            assert (await client.get("/api/auth/me")).status_code == 503
            profile = await client.get("/api/auth/me", headers=headers())
            assert profile.status_code == 200
            user = profile.json()["user_id"]
            assert main.storage_ready and main.live_storage_ready
            assert builds[-1].session_token == "test-token-one"
            healthy = (await client.get("/api/health", headers=headers("two"))).json()
            assert healthy["storage_ready"]
            assert healthy["tos_auth_mode"] == "iam"
            assert builds[-1].session_token == "test-token-two"
            assert "test-token" not in str(healthy)
            # A request without platform injection remains denied even on a warm instance.
            assert (await client.get("/api/auth/me")).status_code == 503
            assert not (await client.get("/api/health")).json()["storage_ready"]
            assert main.storage_ready
            assert (await client.get("/api/history", headers=headers("two"))).status_code == 200
        with repo.credentials_provider.bind(headers("two")):
            pack = await repo.save(user, make_request(), make_response())
            async with repo.pack_operation(user, pack):
                assert await repo.get(user, pack) is not None
            live = LiveRepository(repo)
            session = LiveSession(motion="Schools should ban homework", side="Opposition", speaking_round="2")
            await live.create(user, session)
            await live.append(user, session.session_id, record())
            # Test inner thread-pool context propagation beyond the background cache limit.
            repo.credentials_provider._received_at -= 301
            assert len(await live.records(user, session.session_id)) == 1
            version = await repo.save_version(user, pack)
            assert await repo.restore_version(user, pack, version.version_id)
            assert await repo.delete(user, pack)


@pytest.mark.asyncio
async def test_concurrent_first_requests_initialize_once_and_recover(iam_app, monkeypatch):
    repo, client, _ = iam_app
    original = repo.initialize
    calls = []

    async def initialize():
        calls.append(True)
        await asyncio.sleep(0)
        if len(calls) == 1:
            raise RuntimeError("temporary bucket failure")
        await original()

    monkeypatch.setattr(repo, "initialize", initialize)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(main.app), base_url="http://test"
    ) as http:
        response = await http.get("/api/auth/me", headers=headers())
        assert response.status_code == 503
        assert not main.storage_ready
        results = await asyncio.gather(*[
            http.get("/api/auth/me", headers=headers("two")) for _ in range(3)
        ])
        assert all(result.status_code == 200 for result in results)
        assert len(calls) == 2
        assert main.storage_ready


@pytest.mark.asyncio
async def test_streaming_pack_save_keeps_request_credentials_after_cache_expiry(iam_app, monkeypatch):
    repo, _, _ = iam_app

    async def generate(payload, progress):
        repo.credentials_provider._received_at -= 301
        await asyncio.sleep(0)
        progress("generate", 90, "Test pack ready")
        return make_response()

    monkeypatch.setattr(main.generator_service, "generate", generate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(main.app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/generate/stream", headers=headers(),
            json=make_request().model_dump(mode="json"),
        )
        assert response.status_code == 200
        events = [json.loads(line) for line in response.text.splitlines()]
        assert events[-1]["type"] == "result"
        assert events[-1]["result"]["generation_id"]
        assert "test-token" not in response.text
        history = await client.get("/api/history", headers=headers("two"))
        assert history.status_code == 200
        assert history.json()["total"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_background_cleanup_uses_only_recent_credentials(iam_app, monkeypatch, expired):
    repo, _, _ = iam_app
    with repo.credentials_provider.bind(headers()):
        pass
    if expired:
        repo.credentials_provider._received_at -= 301
    monkeypatch.setattr(main, "storage_ready", True)
    cleanup = AsyncMock(return_value=0)
    monkeypatch.setattr(repo, "cleanup", cleanup)
    delays = []

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await main.periodic_storage_cleanup()
    assert delays[0] == (60 if expired else main.settings.database_cleanup_interval_hours * 3600)
    assert cleanup.await_count == (0 if expired else 1)
