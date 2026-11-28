"""网关模块：传输守卫、凭据 helper、两种请求、响应与额度响应头的解析、拉起。"""

import logging
import os
import socket
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx2
import pytest

import pixelgate.gateway as gateway_module
from conftest import CLIENT_KEY
from fake_gateway import FakeGateway, FakeResponse, png_bytes
from pixelgate.config import Config
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.gateway import (
    Gateway,
    GuardedTransport,
    InputImage,
    QuotaReading,
    parse_quota,
    read_client_key,
)

#: 订阅路线上一次图像请求带回的额度响应头，取值的形态照响应头的格式。
QUOTA_HEADERS = {
    "X-Codex-Active-Limit": "imagegen_premium",
    "X-Codex-Primary-Used-Percent": "8",
    "X-Codex-Primary-Window-Minutes": "1440",
    "X-Codex-Primary-Reset-At": "1789086400",
    "X-Codex-Credits-Has-Credits": "False",
    "X-Codex-Credits-Balance": "",
}
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy")


@pytest.fixture
def trap() -> Iterator[FakeGateway]:
    """陷阱：代理或别的地址指向它，收到任何请求都说明请求被引走了。"""
    gateway = FakeGateway()
    try:
        yield gateway
    finally:
        gateway.close()


def _helper(tmp_path: Path, body: str, name: str = "helper") -> Path:
    path = tmp_path / "helpers" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o700)
    return path


def _with_helper(config: Config, helper: Path) -> Config:
    return config.model_copy(update={"client_key_helper": helper})


def _send(gateway: Gateway) -> None:
    """发一个不带输入图的生成请求，预期抛出业务异常。"""
    gateway.send(prompt="一只猫", transparent=False, images=[])


def _error_of(config: Config, *, timeout: float = 600.0) -> PixelgateError:
    gateway = Gateway(config, timeout=timeout)
    with pytest.raises(PixelgateError) as caught:
        _send(gateway)
    return caught.value


def _trap_env(monkeypatch: pytest.MonkeyPatch, trap: FakeGateway) -> None:
    proxy = f"http://127.0.0.1:{trap.port}"
    for name in PROXY_VARS:
        monkeypatch.setenv(name, proxy)
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{trap.port}/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "cd" * 32)
    monkeypatch.setenv("OPENAI_ORG_ID", "org-placeholder")


# -----------------------------------------------------------------------------
# 请求的形态


def test_generate_body_has_only_model_and_prompt(
    config: Config, fake_gateway: FakeGateway
) -> None:
    Gateway(config).send(prompt="一只猫", transparent=False, images=[])
    [request] = fake_gateway.requests
    assert request.path == "/v1/images/generations"
    assert set(request.fields) == {"model", "prompt"}
    assert request.values["model"] == config.model
    assert request.values["prompt"] == "一只猫"


def test_generate_transparent_adds_background(
    config: Config, fake_gateway: FakeGateway
) -> None:
    Gateway(config).send(prompt="一只猫", transparent=True, images=[])
    [request] = fake_gateway.requests
    assert set(request.fields) == {"model", "prompt", "background"}
    assert request.values["background"] == "transparent"


def test_edit_body_has_only_three_fields_besides_images(
    config: Config, fake_gateway: FakeGateway
) -> None:
    images = [
        InputImage(name="parent.png", data=png_bytes(), mime="image/png"),
        InputImage(name="ref-1.png", data=png_bytes(8, 8), mime="image/png"),
    ]
    Gateway(config).send(prompt="改成蓝色", transparent=True, images=images)
    [request] = fake_gateway.requests
    assert request.path == "/v1/images/edits"
    image_fields = {name for name in request.fields if name.startswith("image")}
    assert len(image_fields) == 1
    assert set(request.fields) - image_fields == {"model", "prompt", "background"}
    assert request.files == ["parent.png", "ref-1.png"]


def test_edit_without_transparent_has_no_background(
    config: Config, fake_gateway: FakeGateway
) -> None:
    image = InputImage(name="parent.png", data=png_bytes(), mime="image/png")
    Gateway(config).send(prompt="改成蓝色", transparent=False, images=[image])
    [request] = fake_gateway.requests
    image_fields = {name for name in request.fields if name.startswith("image")}
    assert set(request.fields) - image_fields == {"model", "prompt"}


def test_request_carries_authorization(
    config: Config, fake_gateway: FakeGateway
) -> None:
    Gateway(config).send(prompt="一只猫", transparent=False, images=[])
    assert fake_gateway.requests[0].authorization


def test_request_asks_for_identity_encoding(
    config: Config, fake_gateway: FakeGateway
) -> None:
    Gateway(config).send(prompt="一只猫", transparent=False, images=[])
    assert fake_gateway.requests[0].accept_encoding == "identity"


# -----------------------------------------------------------------------------
# 结果与额度响应头


def test_result_carries_upstream_facts(
    config: Config, fake_gateway: FakeGateway
) -> None:
    image = png_bytes(40, 30)
    fake_gateway.queue(
        FakeResponse(
            image=image,
            headers={**QUOTA_HEADERS, "X-Codex-Imagegen-Request-Id": "req-placeholder"},
        )
    )
    result = Gateway(config).send(prompt="一只猫", transparent=False, images=[])
    assert result.data == image
    assert result.upstream_size == "1536x1024"
    assert result.upstream_quality == "medium"
    assert result.background == "opaque"
    assert result.input_tokens == 40
    assert result.output_tokens == 600
    assert result.request_id == "req-placeholder"
    assert result.quota is not None
    assert result.quota.used_percent == 8


def test_result_without_quota_headers(config: Config) -> None:
    result = Gateway(config).send(prompt="一只猫", transparent=False, images=[])
    assert result.quota is None


def test_missing_body_fields_are_none(
    config: Config, fake_gateway: FakeGateway
) -> None:
    fake_gateway.queue(
        FakeResponse(extra={"size": None, "quality": None, "usage": None})
    )
    result = Gateway(config).send(prompt="一只猫", transparent=False, images=[])
    assert result.upstream_size is None
    assert result.upstream_quality is None
    assert result.input_tokens is None
    assert result.output_tokens is None


def test_parse_quota_reads_headers() -> None:
    reading = parse_quota(QUOTA_HEADERS)
    assert isinstance(reading, QuotaReading)
    assert reading.used_percent == 8
    assert reading.window_minutes == 1440
    assert reading.reset_at == 1789086400
    assert reading.active_limit == "imagegen_premium"
    assert reading.has_credits is False
    assert reading.credits_balance is None
    assert reading.observed_at


def test_parse_quota_is_case_insensitive() -> None:
    lowered = {name.lower(): value for name, value in QUOTA_HEADERS.items()}
    reading = parse_quota(lowered)
    assert reading is not None
    assert reading.window_minutes == 1440


def test_parse_quota_keeps_balance_text() -> None:
    reading = parse_quota({**QUOTA_HEADERS, "X-Codex-Credits-Balance": "12.5"})
    assert reading is not None
    assert reading.credits_balance == "12.5"


def test_parse_quota_without_headers() -> None:
    assert parse_quota({"Content-Type": "application/json"}) is None


def test_parse_quota_with_malformed_percent() -> None:
    assert parse_quota({**QUOTA_HEADERS, "X-Codex-Primary-Used-Percent": "x"}) is None


# -----------------------------------------------------------------------------
# 传输守卫与环境


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:{port}/v1/images/generations",
        "https://127.0.0.1:{port}/v1/images/generations",
        "http://127.0.0.1:{port}/v1/chat/completions",
        "http://127.0.0.1:{port}/v1/images/variations",
    ],
)
def test_guard_denies_other_targets(fake_gateway: FakeGateway, url: str) -> None:
    transport = GuardedTransport(fake_gateway.port)
    request = httpx2.Request("POST", url.format(port=fake_gateway.port))
    with pytest.raises(PixelgateError) as caught:
        transport.handle_request(request)
    assert caught.value.category is ErrorCategory.TARGET_DENIED
    assert fake_gateway.requests == []


def test_guard_denies_other_port(fake_gateway: FakeGateway, trap: FakeGateway) -> None:
    transport = GuardedTransport(fake_gateway.port)
    request = httpx2.Request(
        "POST", f"http://127.0.0.1:{trap.port}/v1/images/generations"
    )
    with pytest.raises(PixelgateError) as caught:
        transport.handle_request(request)
    assert caught.value.category is ErrorCategory.TARGET_DENIED
    assert trap.requests == []


def test_env_does_not_redirect_requests(
    config: Config,
    fake_gateway: FakeGateway,
    trap: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _trap_env(monkeypatch, trap)
    Gateway(config).send(prompt="一只猫", transparent=False, images=[])
    assert len(fake_gateway.requests) == 1
    assert trap.requests == []


def test_env_restored_after_construction(
    config: Config, trap: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    _trap_env(monkeypatch, trap)
    before = dict(os.environ)
    Gateway(config)
    assert dict(os.environ) == before


def test_parallel_send_ignores_env_and_leaves_it_alone(
    config: Config,
    fake_gateway: FakeGateway,
    trap: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _trap_env(monkeypatch, trap)
    gateway = Gateway(config)
    writes: list[str] = []
    environ_type = type(os.environ)
    original_set = environ_type.__setitem__
    original_del = environ_type.__delitem__

    def _record_set(self: os._Environ[str], key: str, value: str) -> None:
        writes.append(f"set {key}")
        original_set(self, key, value)

    def _record_del(self: os._Environ[str], key: str) -> None:
        writes.append(f"del {key}")
        original_del(self, key)

    monkeypatch.setattr(environ_type, "__setitem__", _record_set)
    monkeypatch.setattr(environ_type, "__delitem__", _record_del)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [
            pool.submit(
                gateway.send, prompt=f"猫 {index}", transparent=False, images=[]
            )
            for index in range(8)
        ]
        results = [future.result() for future in futures]
    monkeypatch.setattr(environ_type, "__setitem__", original_set)
    monkeypatch.setattr(environ_type, "__delitem__", original_del)
    assert len(results) == 8
    assert len(fake_gateway.requests) == 8
    assert trap.requests == []
    assert writes == []


# -----------------------------------------------------------------------------
# 凭据 helper


def test_read_client_key(config: Config) -> None:
    assert read_client_key(config) == CLIENT_KEY


@pytest.mark.parametrize(
    "body",
    [
        f"echo {CLIENT_KEY.upper()}",
        f"echo {CLIENT_KEY[:-2]}",
        f"echo {CLIENT_KEY}; echo {CLIENT_KEY}",
        f"printf ' {CLIENT_KEY}\\n'",
        "true",
    ],
)
def test_helper_wrong_shape(config: Config, tmp_path: Path, body: str) -> None:
    helper = _helper(tmp_path, body)
    with pytest.raises(PixelgateError) as caught:
        read_client_key(_with_helper(config, helper))
    assert caught.value.category is ErrorCategory.AUTH_HELPER_FAILED


def test_helper_output_not_text(config: Config, tmp_path: Path) -> None:
    helper = _helper(tmp_path, "printf '\\377\\376\\n'")
    with pytest.raises(PixelgateError) as caught:
        read_client_key(_with_helper(config, helper))
    assert caught.value.category is ErrorCategory.AUTH_HELPER_FAILED


def test_helper_nonzero_exit(config: Config, tmp_path: Path) -> None:
    helper = _helper(tmp_path, f"echo {CLIENT_KEY}; exit 3")
    with pytest.raises(PixelgateError) as caught:
        read_client_key(_with_helper(config, helper))
    assert caught.value.category is ErrorCategory.AUTH_HELPER_FAILED


def test_helper_vanished(config: Config) -> None:
    config.client_key_helper.unlink()
    with pytest.raises(PixelgateError) as caught:
        read_client_key(config)
    assert caught.value.category is ErrorCategory.AUTH_HELPER_FAILED


def test_helper_timeout(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway_module, "HELPER_TIMEOUT_SECONDS", 0.2)
    helper = _helper(tmp_path, f"exec sleep 5; echo {CLIENT_KEY}")
    with pytest.raises(PixelgateError) as caught:
        read_client_key(_with_helper(config, helper))
    assert caught.value.category is ErrorCategory.AUTH_HELPER_FAILED


def test_helper_failure_log_redacts_key(
    config: Config, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    helper = _helper(tmp_path, f"echo {CLIENT_KEY} >&2; exit 1")
    caplog.set_level(logging.DEBUG)
    with pytest.raises(PixelgateError):
        read_client_key(_with_helper(config, helper))
    assert CLIENT_KEY not in caplog.text


def test_gateway_reads_key_once(
    config: Config, fake_gateway: FakeGateway, tmp_path: Path
) -> None:
    counter = tmp_path / "calls"
    helper = _helper(tmp_path, f"echo x >> {counter}; echo {CLIENT_KEY}")
    gateway = Gateway(_with_helper(config, helper))
    for _ in range(3):
        gateway.send(prompt="一只猫", transparent=False, images=[])
    assert counter.read_text(encoding="utf-8").count("x") == 1
    assert len(fake_gateway.requests) == 3


def test_construction_fails_when_helper_fails(config: Config, tmp_path: Path) -> None:
    helper = _helper(tmp_path, "exit 1")
    with pytest.raises(PixelgateError) as caught:
        Gateway(_with_helper(config, helper))
    assert caught.value.category is ErrorCategory.AUTH_HELPER_FAILED


# -----------------------------------------------------------------------------
# 失败的类别


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_unreachable(config: Config) -> None:
    closed = config.model_copy(
        update={"base_url": f"http://127.0.0.1:{_closed_port()}/v1"}
    )
    assert _error_of(closed).category is ErrorCategory.GATEWAY_UNREACHABLE


def test_interrupted_while_reading(config: Config, fake_gateway: FakeGateway) -> None:
    fake_gateway.queue(FakeResponse(truncate=True))
    assert _error_of(config).category is ErrorCategory.UPSTREAM_INTERRUPTED


def test_timeout(config: Config, fake_gateway: FakeGateway) -> None:
    fake_gateway.queue(FakeResponse(hold=True))
    error = _error_of(config, timeout=0.2)
    fake_gateway.release()
    assert error.category is ErrorCategory.TIMEOUT


@pytest.mark.parametrize("status", [400, 429, 503])
def test_status_error(config: Config, fake_gateway: FakeGateway, status: int) -> None:
    fake_gateway.queue(FakeResponse(status=status))
    error = _error_of(config)
    assert error.category is ErrorCategory.UPSTREAM_ERROR
    assert error.http_status == status


def test_no_image(config: Config, fake_gateway: FakeGateway) -> None:
    fake_gateway.queue(FakeResponse(no_image=True))
    assert _error_of(config).category is ErrorCategory.UPSTREAM_NO_IMAGE


def test_bad_base64(config: Config, fake_gateway: FakeGateway) -> None:
    fake_gateway.queue(FakeResponse(b64="!!!! 不是 base64 !!!!"))
    assert _error_of(config).category is ErrorCategory.UPSTREAM_BAD_IMAGE


def test_response_too_large(
    config: Config, fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway_module, "RESPONSE_MAX_BYTES", 1024 * 1024)
    fake_gateway.queue(FakeResponse(oversize=2 * 1024 * 1024))
    assert _error_of(config).category is ErrorCategory.RESPONSE_TOO_LARGE


def test_response_limit_is_64_mib() -> None:
    assert gateway_module.RESPONSE_MAX_BYTES == 64 * 1024 * 1024


# -----------------------------------------------------------------------------
# client key 不外露


def test_key_not_in_result(config: Config, fake_gateway: FakeGateway) -> None:
    fake_gateway.queue(FakeResponse(headers=QUOTA_HEADERS))
    result = Gateway(config).send(prompt="一只猫", transparent=False, images=[])
    assert CLIENT_KEY not in repr(result)


def test_key_not_in_logs_or_errors(
    config: Config, fake_gateway: FakeGateway, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    gateway = Gateway(config)
    gateway.send(prompt="一只猫", transparent=False, images=[])
    fake_gateway.queue(FakeResponse(status=401))
    with pytest.raises(PixelgateError) as caught:
        _send(gateway)
    assert CLIENT_KEY not in caplog.text
    assert CLIENT_KEY not in caught.value.message_safe
    assert CLIENT_KEY not in str(caught.value)


# -----------------------------------------------------------------------------
# 网关的拉起


def test_start_without_command(config: Config) -> None:
    assert Gateway(config).start() is False


def test_start_runs_command(config: Config, tmp_path: Path) -> None:
    marker = tmp_path / "started"
    script = _helper(tmp_path, f"touch {marker}", name="start-gateway")
    configured = config.model_copy(update={"gateway_start_command": (str(script),)})
    assert Gateway(configured).start() is True
    assert marker.exists()


def test_start_command_failure(config: Config, tmp_path: Path) -> None:
    script = _helper(tmp_path, "exit 4", name="start-gateway")
    configured = config.model_copy(update={"gateway_start_command": (str(script),)})
    assert Gateway(configured).start() is False


def test_send_from_threads_shares_one_client(
    config: Config, fake_gateway: FakeGateway
) -> None:
    gateway = Gateway(config)
    barrier = threading.Barrier(4)

    def _one() -> bytes:
        barrier.wait()
        return gateway.send(prompt="一只猫", transparent=False, images=[]).data

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _one(), range(4)))
    assert len(set(results)) == 1
    assert len(fake_gateway.requests) == 4
