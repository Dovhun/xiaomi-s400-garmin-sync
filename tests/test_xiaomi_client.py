"""Unit tests for Xiaomi Home Cloud client (yunmai.scales.ms104) and HTTP retry rules."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from s400_garmin_sync.config import XiaomiConfig
from s400_garmin_sync.http_utils import NonRetryableHTTPError, request_with_retry
from s400_garmin_sync.xiaomi_client import (
    LOGIN_RESPONSE_PREFIX,
    XiaomiCloudClient,
    append_client_sign,
    build_client_sign,
    generate_signed_nonce,
    parse_ms104_item,
    rc4_crypt,
)


def _make_response(
    status_code: int,
    *,
    text: str = "",
    content: bytes | None = None,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = content if content is not None else text.encode("utf-8")
    if headers:
        resp.headers.update(headers)
    if cookies:
        for key, value in cookies.items():
            resp.cookies.set(key, value)
    return resp


def test_parse_ms104_two_users_and_muscle_mass_selection() -> None:
    ts_person1_ms = int(datetime(2026, 3, 10, 7, 15, 0, tzinfo=UTC).timestamp() * 1000)
    ts_person2_ms = int(datetime(2026, 3, 10, 7, 25, 0, tzinfo=UTC).timestamp() * 1000)

    item_user1 = {
        "model": "yunmai.scales.ms104",
        "accountId": 0,
        "createTime": ts_person1_ms,
        "fromSource": 1,
        "data": json.dumps(
            {
                "weight": 82.4,
                "bmi": 24.8,
                "bfp": 19.5,
                "bwp": 57.2,
                "slm": 62.1,
                "smm": 36.4,
                "bmc": 3.4,
                "vfl": 8,
                "ma": 34,
                "bt": 5,
                "heartRate": 64,
                "user": {"accountId": "0", "name": "Person One"},
            }
        ),
    }
    item_user2 = {
        "model": "yunmai.scales.ms104",
        "accountId": 200002,
        "createTime": ts_person2_ms,
        "fromSource": 3,
        "data": json.dumps(
            {
                "weight": "56.3",
                "bmi": "20.4",
                "heartRate": 71,
                "time": str(ts_person2_ms),
                "user": {"accountId": 200002, "name": "Person Two"},
                "bodyResData": json.dumps(
                    {
                        "bfp": "23.1",
                        "bwp": "53.8",
                        "slm": "40.2",
                        "bmc": "2.3",
                        "vfl": "4",
                        "ma": "27",
                        "bt": "4",
                        "bmi": "20.4",
                    }
                ),
            }
        ),
    }

    # Default preference: smm with fallback to slm
    m1_smm = parse_ms104_item(item_user1, muscle_mass_field="smm")
    assert m1_smm is not None
    assert m1_smm.member_id == "0"
    assert m1_smm.member_name == "Person One"
    assert m1_smm.weight_kg == pytest.approx(82.4)
    assert m1_smm.bmi == pytest.approx(24.8)
    assert m1_smm.fat_pct == pytest.approx(19.5)
    assert m1_smm.water_pct == pytest.approx(57.2)
    assert m1_smm.slm_kg == pytest.approx(62.1)
    assert m1_smm.smm_kg == pytest.approx(36.4)
    assert m1_smm.muscle_mass_kg == pytest.approx(36.4)
    assert m1_smm.bone_mass_kg == pytest.approx(3.4)
    assert m1_smm.visceral_fat == 8
    assert m1_smm.metabolic_age == 34
    assert m1_smm.physique_rating == 5
    assert m1_smm.heart_rate == 64

    # Explicit preference: slm
    m1_slm = parse_ms104_item(item_user1, muscle_mass_field="slm")
    assert m1_slm is not None
    assert m1_slm.muscle_mass_kg == pytest.approx(62.1)

    # fromSource=3 without smm falls back to slm
    m2 = parse_ms104_item(item_user2, muscle_mass_field="smm")
    assert m2 is not None
    assert m2.member_id == "200002"
    assert m2.member_name == "Person Two"
    assert m2.weight_kg == pytest.approx(56.3)
    assert m2.smm_kg is None
    assert m2.slm_kg == pytest.approx(40.2)
    assert m2.muscle_mass_kg == pytest.approx(40.2)
    assert m2.heart_rate == 71


def test_append_client_sign_adds_missing_signature_and_preserves_existing() -> None:
    ssecurity_b64 = base64.b64encode(b"0123456789abcdef").decode("ascii")
    nonce = "987654321"
    expected_sign = build_client_sign(nonce, ssecurity_b64)

    base_loc = "https://sts.api.io.mi.com/sts?d=abc&ticket=0"
    signed = append_client_sign(base_loc, nonce, ssecurity_b64)
    assert "clientSign=" in signed
    assert expected_sign.replace("+", "%2B").replace("/", "%2F").replace("=", "%3D") in signed

    # Must not duplicate clientSign if already present
    already_signed = f"{base_loc}&clientSign=PRECOMPUTED"
    assert append_client_sign(already_signed, nonce, ssecurity_b64) == already_signed


def test_xiaomi_client_auth_rc4_headers_and_fetch_two_users() -> None:
    ssecurity_raw = b"synthetic-ssecurity-key-16b!"
    ssecurity_b64 = base64.b64encode(ssecurity_raw).decode("ascii")
    now_utc = datetime(2026, 3, 15, 12, 0, 0, tzinfo=UTC)
    ts1_ms = int(datetime(2026, 3, 14, 7, 0, 0, tzinfo=UTC).timestamp() * 1000)
    ts2_ms = int(datetime(2026, 3, 15, 7, 0, 0, tzinfo=UTC).timestamp() * 1000)

    captured_api_headers: list[dict[str, str]] = []
    captured_urls: list[str] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        assert kwargs.get("allow_redirects") is False
        captured_urls.append(url)
        if "serviceLogin" in url:
            body = LOGIN_RESPONSE_PREFIX + json.dumps(
                {
                    "code": 0,
                    "userId": 12345678,
                    "ssecurity": ssecurity_b64,
                    "nonce": 555666777,
                    "location": "https://sts.api.io.mi.com/sts?ticket=0",
                }
            )
            return _make_response(200, text=body)

        if "sts.api.io.mi.com/sts" in url:
            assert "clientSign=" in url
            return _make_response(
                200,
                text="ok",
                cookies={
                    "serviceToken": "SYNTHETIC_SERVICE_TOKEN_VALUE",
                    "xiaomiio_slh": "SYNTH_SLH_COOKIE_SECRET",
                    "xiaomiio_ph": "SYNTH_PH_COOKIE_SECRET",
                    "auth_ok": "true",
                    "session_extra": "SYNTH_SESSION_EXTRA_99",
                    "userId": "12345678",
                },
            )

        if "getUserDataByPage" in url:
            headers = dict(kwargs["headers"])
            captured_api_headers.append(headers)
            form_data = kwargs["data"]
            nonce = base64.b64decode(form_data["_nonce"])
            signed_nonce = generate_signed_nonce(ssecurity_raw, nonce)

            # Verify request payload decrypts cleanly with RC4
            decrypted_req = rc4_crypt(signed_nonce, base64.b64decode(form_data["data"]))
            req_json = json.loads(decrypted_req.decode("utf-8"))
            assert req_json["model"] == "yunmai.scales.ms104"

            items = [
                {
                    "model": "yunmai.scales.ms104",
                    "accountId": 100001,
                    "createTime": ts1_ms,
                    "fromSource": 1,
                    "data": json.dumps(
                        {
                            "weight": 80.5,
                            "bmi": 24.1,
                            "bfp": 18.2,
                            "smm": 36.0,
                            "slm": 61.5,
                            "user": {"name": "Person One"},
                        }
                    ),
                },
                {
                    "model": "yunmai.scales.ms104",
                    "accountId": 100002,
                    "createTime": ts2_ms,
                    "fromSource": 1,
                    "data": json.dumps(
                        {
                            "weight": 57.2,
                            "bmi": 20.5,
                            "bfp": 22.8,
                            "smm": 24.5,
                            "slm": 41.0,
                            "user": {"name": "Person Two"},
                        }
                    ),
                },
            ]
            plaintext_resp = json.dumps({"code": 0, "message": "ok", "result": items}).encode()
            enc_resp = base64.b64encode(rc4_crypt(signed_nonce, plaintext_resp))
            return _make_response(200, content=enc_resp)

        raise AssertionError(f"Unexpected URL: {url}")

    session = MagicMock(spec=requests.Session)
    session.request.side_effect = fake_request

    cfg = XiaomiConfig(
        user_id="12345678",
        pass_token="SYNTHETIC_PASS_TOKEN_999",
        region="de",
        lookback_days=7,
    )
    client = XiaomiCloudClient(cfg, session=session, sleep_fn=lambda _: None)
    result = client.fetch_data(now_utc=now_utc, include_account_list=False)

    assert len(result.measurements) == 2
    assert {m.member_id for m in result.members} == {"100001", "100002"}
    assert {m.name for m in result.members} == {"Person One", "Person Two"}

    assert len(captured_api_headers) == 1
    assert captured_api_headers[0]["MIOT-ENCRYPT-ALGORITHM"] == "ENCRYPT-RC4"
    assert captured_api_headers[0]["x-xiaomi-protocal-flag-cli"] == "PROTOCAL-HTTP2"
    assert captured_api_headers[0]["MIOT-REQUEST-MODEL"] == "yunmai.scales.ms104"

    from s400_garmin_sync.security import get_active_masking_filter

    masker = get_active_masking_filter()
    masked = masker.mask_text(
        "slh=SYNTH_SLH_COOKIE_SECRET ph=SYNTH_PH_COOKIE_SECRET "
        "extra=SYNTH_SESSION_EXTRA_99 flag=true uid=12345678"
    )
    assert "SYNTH_SLH_COOKIE_SECRET" not in masked
    assert "SYNTH_PH_COOKIE_SECRET" not in masked
    assert "SYNTH_SESSION_EXTRA_99" not in masked
    assert "flag=true" in masked
    assert "12345678" in masked


def test_pagination_stops_on_non_decreasing_cursor() -> None:
    ssecurity_raw = b"synthetic-ssecurity-key-16b!"
    ssecurity_b64 = base64.b64encode(ssecurity_raw).decode("ascii")
    now_utc = datetime(2026, 3, 15, 12, 0, 0, tzinfo=UTC)
    stuck_ts_ms = int(datetime(2026, 3, 14, 8, 0, 0, tzinfo=UTC).timestamp() * 1000)

    page_calls = 0

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        nonlocal page_calls
        if "serviceLogin" in url:
            body = LOGIN_RESPONSE_PREFIX + json.dumps(
                {
                    "code": 0,
                    "userId": 12345678,
                    "ssecurity": ssecurity_b64,
                    "nonce": 111222,
                    "location": "https://sts.api.io.mi.com/sts?ticket=0",
                }
            )
            return _make_response(200, text=body)
        if "sts.api.io.mi.com/sts" in url:
            return _make_response(200, text="ok", cookies={"serviceToken": "SYNTH_ST"})

        page_calls += 1
        nonce = base64.b64decode(kwargs["data"]["_nonce"])
        signed_nonce = generate_signed_nonce(ssecurity_raw, nonce)
        # Return 20 items all with the same createTime so page 2 has next_cursor == cursor
        items = [
            {
                "accountId": 100001,
                "createTime": stuck_ts_ms,
                "fromSource": 1,
                "data": json.dumps({"weight": 75.0 + i * 0.01, "user": {"name": "Person One"}}),
            }
            for i in range(20)
        ]
        plaintext = json.dumps({"code": 0, "message": "ok", "result": items}).encode()
        return _make_response(200, content=base64.b64encode(rc4_crypt(signed_nonce, plaintext)))

    session = MagicMock(spec=requests.Session)
    session.request.side_effect = fake_request

    cfg = XiaomiConfig(user_id="12345678", pass_token="SYNTH_PASS", region="de", lookback_days=7)
    client = XiaomiCloudClient(cfg, session=session, sleep_fn=lambda _: None)
    client.fetch_data(now_utc=now_utc, include_account_list=False)

    # Page 1 moves cursor to stuck_ts_ms; page 2 sees next_cursor == cursor and stops immediately.
    assert page_calls == 2


@pytest.mark.parametrize("status_code", [401, 403, 429])
def test_http_never_retries_auth_or_rate_limit(status_code: int) -> None:
    session = MagicMock(spec=requests.Session)
    session.request.return_value = _make_response(status_code, text="denied")

    with pytest.raises(NonRetryableHTTPError) as exc_info:
        request_with_retry(session, "GET", "https://example.test/api", sleep_fn=lambda _: None)

    assert exc_info.value.status_code == status_code
    assert session.request.call_count == 1


def test_http_retries_5xx_then_succeeds() -> None:
    session = MagicMock(spec=requests.Session)
    session.request.side_effect = [
        _make_response(503, text="unavailable"),
        _make_response(200, text="ok"),
    ]
    sleeps: list[float] = []

    resp = request_with_retry(
        session,
        "GET",
        "https://example.test/api",
        max_attempts=3,
        backoff_base_seconds=0.5,
        sleep_fn=sleeps.append,
    )
    assert resp.status_code == 200
    assert session.request.call_count == 2
    assert sleeps == [0.5]


@pytest.mark.parametrize(
    "bad_location",
    [
        "http://sts.api.io.mi.com/sts?ticket=0",
        "https://evil.example/sts?ticket=0",
        "https://mi.com.evil.example/sts?ticket=0",
        "https://notxiaomi.com/sts?ticket=0",
    ],
)
def test_xiaomi_client_rejects_untrusted_auth_redirect_location(bad_location: str) -> None:
    from s400_garmin_sync.xiaomi_client import XiaomiAuthError

    ssecurity_b64 = base64.b64encode(b"0123456789abcdef").decode("ascii")
    login_body = LOGIN_RESPONSE_PREFIX + json.dumps(
        {
            "code": 0,
            "userId": 12345678,
            "ssecurity": ssecurity_b64,
            "nonce": 111222,
            "location": bad_location,
        }
    )

    session = MagicMock(spec=requests.Session)
    session.request.return_value = _make_response(200, text=login_body)

    cfg = XiaomiConfig(user_id="12345678", pass_token="SYNTH_PASS", region="de", lookback_days=7)
    client = XiaomiCloudClient(cfg, session=session, sleep_fn=lambda _: None)

    with pytest.raises(XiaomiAuthError, match="untrusted Xiaomi serviceLogin redirect"):
        client.authenticate()

    # Must abort before requesting the untrusted redirect URL
    assert session.request.call_count == 1


def test_parse_ms104_item_rejects_non_finite_floats() -> None:
    ts_ms = int(datetime(2026, 3, 15, 7, 0, 0, tzinfo=UTC).timestamp() * 1000)

    # Infinite weight -> rejected completely
    inf_weight_item = {
        "accountId": 1,
        "createTime": ts_ms,
        "fromSource": 1,
        "data": {"weight": float("inf"), "bmi": 22.0},
    }
    assert parse_ms104_item(inf_weight_item) is None

    # Valid weight with NaN/Inf optional metrics -> optional metrics safely become None
    mixed_item = {
        "accountId": 1,
        "createTime": ts_ms,
        "fromSource": 1,
        "data": {
            "weight": 75.5,
            "bmi": "Infinity",
            "bfp": float("nan"),
            "bwp": "nan",
            "smm": 34.0,
        },
    }
    parsed = parse_ms104_item(mixed_item)
    assert parsed is not None
    assert parsed.weight_kg == pytest.approx(75.5)
    assert parsed.bmi is None
    assert parsed.fat_pct is None
    assert parsed.water_pct is None
    assert parsed.muscle_mass_kg == pytest.approx(34.0)


def test_xiaomi_cn_region_rejects_non_numeric_user_id() -> None:
    from s400_garmin_sync.xiaomi_client import XiaomiAPIError

    session = MagicMock(spec=requests.Session)
    cfg = XiaomiConfig(
        user_id="user@example.com",
        pass_token="SYNTH_PASS",
        region="cn",
        lookback_days=7,
    )
    client = XiaomiCloudClient(cfg, session=session, sleep_fn=lambda _: None)

    with pytest.raises(XiaomiAPIError, match="numeric XIAOMI_USER_ID"):
        client.fetch_data(include_account_list=False)


def test_xiaomi_client_closes_only_owned_session(monkeypatch: pytest.MonkeyPatch) -> None:
    injected = MagicMock(spec=requests.Session)
    cfg = XiaomiConfig(user_id="12345", pass_token="SYNTH_PASS", region="de", lookback_days=7)

    with XiaomiCloudClient(cfg, session=injected):
        pass
    injected.close.assert_not_called()

    owned_session = MagicMock(spec=requests.Session)
    monkeypatch.setattr("s400_garmin_sync.xiaomi_client.requests.Session", lambda: owned_session)
    with XiaomiCloudClient(cfg):
        pass
    owned_session.close.assert_called_once()


def test_xiaomi_cn_region_fetch_data_and_optional_account_list() -> None:
    ssecurity_raw = b"synthetic-ssecurity-key-16b!"
    ssecurity_b64 = base64.b64encode(ssecurity_raw).decode("ascii")
    now_utc = datetime(2026, 3, 15, 12, 0, 0, tzinfo=UTC)
    ts_ms = int(datetime(2026, 3, 15, 7, 0, 0, tzinfo=UTC).timestamp() * 1000)

    seen_endpoints: list[tuple[str, dict[str, Any]]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        if "serviceLogin" in url:
            body = LOGIN_RESPONSE_PREFIX + json.dumps(
                {
                    "code": 0,
                    "userId": 87654321,
                    "ssecurity": ssecurity_b64,
                    "nonce": 123456,
                    "location": "https://sts.api.io.mi.com/sts?ticket=0",
                }
            )
            return _make_response(200, text=body)
        if "sts.api.io.mi.com/sts" in url:
            return _make_response(200, text="ok", cookies={"serviceToken": "SYNTH_CN_ST"})

        form_data = kwargs["data"]
        nonce = base64.b64decode(form_data["_nonce"])
        signed_nonce = generate_signed_nonce(ssecurity_raw, nonce)
        req_json = json.loads(
            rc4_crypt(signed_nonce, base64.b64decode(form_data["data"])).decode("utf-8")
        )
        seen_endpoints.append((url, req_json))

        if url == "https://api.io.mi.com/app/eco/scale/getData":
            assert isinstance(req_json["uid"], int)
            assert req_json["uid"] == 87654321
            assert "param" in req_json
            assert "beginTime" in req_json["param"]
            assert "endTime" in req_json["param"]
            items = [
                {
                    "accountId": 5001,
                    "createTime": ts_ms,
                    "fromSource": 1,
                    "data": json.dumps({"weight": 70.2, "bmi": 22.1}),
                }
            ]
            plaintext = json.dumps({"code": 0, "message": "ok", "result": items}).encode()
            return _make_response(200, content=base64.b64encode(rc4_crypt(signed_nonce, plaintext)))

        if url == "https://api.io.mi.com/app/eco/scale/account/list":
            assert req_json["uid"] == 87654321
            accounts = [{"accountId": 5001, "name": "CN Member"}]
            plaintext = json.dumps({"code": 0, "message": "ok", "result": accounts}).encode()
            return _make_response(200, content=base64.b64encode(rc4_crypt(signed_nonce, plaintext)))

        raise AssertionError(f"Unexpected URL: {url}")

    session = MagicMock(spec=requests.Session)
    session.request.side_effect = fake_request

    cfg = XiaomiConfig(user_id="87654321", pass_token="SYNTH_PASS", region="cn", lookback_days=7)
    client = XiaomiCloudClient(cfg, session=session, sleep_fn=lambda _: None)
    result = client.fetch_data(now_utc=now_utc, include_account_list=True)

    assert len(result.measurements) == 1
    assert result.measurements[0].weight_kg == pytest.approx(70.2)
    assert len(result.members) == 1
    assert result.members[0].member_id == "5001"
    assert result.members[0].name == "CN Member"
    assert [u for u, _ in seen_endpoints] == [
        "https://api.io.mi.com/app/eco/scale/getData",
        "https://api.io.mi.com/app/eco/scale/account/list",
    ]


def test_xiaomi_optional_account_list_returns_empty_on_api_error() -> None:
    cfg = XiaomiConfig(user_id="12345", pass_token="SYNTH_PASS", region="de", lookback_days=7)
    client = XiaomiCloudClient(
        cfg, session=MagicMock(spec=requests.Session), sleep_fn=lambda _: None
    )
    client._api_request = MagicMock(side_effect=RuntimeError("endpoint unavailable"))  # type: ignore[method-assign]

    assert client._fetch_account_list_optional() == []


@pytest.mark.parametrize(
    "bad_region",
    ["mars", "evil.example#", "de.evil.example", "us/foo"],
)
def test_xiaomi_home_base_url_and_client_reject_unsupported_regions(bad_region: str) -> None:
    from s400_garmin_sync.xiaomi_client import XiaomiAPIError, xiaomi_home_base_url

    with pytest.raises(XiaomiAPIError, match="Unsupported Xiaomi region"):
        xiaomi_home_base_url(bad_region)

    cfg = XiaomiConfig(user_id="12345", pass_token="SYNTH_PASS", region=bad_region)
    with pytest.raises(XiaomiAPIError, match="Unsupported Xiaomi region"):
        XiaomiCloudClient(cfg, session=MagicMock(spec=requests.Session))


def test_xiaomi_api_request_rejects_non_dict_json_and_overflow_timestamps() -> None:
    from s400_garmin_sync.xiaomi_client import XiaomiAPIError, _parse_timestamp_ms

    assert _parse_timestamp_ms(10**20) is None

    ssecurity_raw = b"synthetic-ssecurity-key-16b!"
    cfg = XiaomiConfig(user_id="12345", pass_token="SYNTH_PASS", region="de")
    session = MagicMock(spec=requests.Session)

    def _return_list(_method: str, _url: str, **kwargs: Any) -> requests.Response:
        nonce = base64.b64decode(kwargs["data"]["_nonce"])
        signed_nonce = generate_signed_nonce(ssecurity_raw, nonce)
        plaintext = json.dumps(["unexpected", "list"]).encode("utf-8")
        return _make_response(200, content=base64.b64encode(rc4_crypt(signed_nonce, plaintext)))

    session.request.side_effect = _return_list
    client = XiaomiCloudClient(cfg, session=session, sleep_fn=lambda _: None)
    client._ssecurity = ssecurity_raw
    client._cookies_header = "serviceToken=SYNTH_ST"

    with pytest.raises(XiaomiAPIError, match="expected JSON object"):
        client._api_request("/eco/common/scale/getUserDataByPage", {})
