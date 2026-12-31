"""PF20 feeder over the newer app API, with the international build."""

from __future__ import annotations

import pytest

from api import Country, HomerunApiError, HomerunAuthError, HomerunClient, HomerunConnectionError
from api import HomerunError, LoginAccount
from api.const import BUILD_CN, BUILD_INTL
from api.models import is_trusted_url
from api.signing import app_api_signature
from conftest import FakeSession

LEGACY = "https://legacy.homerunsmart.com"
APP = "https://ap-app.homerunsmartapi.com"
PROPS = "/v1/devices/F1/properties"
LOGIN = LEGACY + "/app/v1/login/emailPassword"


@pytest.fixture
def m():
    return FakeSession()


def make(m, **kw):
    kw.setdefault("app_base_url", APP)
    kw.setdefault("build", BUILD_INTL)
    return HomerunClient(
        m, "old", base_url=LEGACY, client_device_id="dev", **kw
    )


def account():
    return LoginAccount("email", "a@example.com", "hash", "TWN", "Asia")


async def test_properties_are_signed_with_the_international_build(m):
    m.add(APP + PROPS, {"data": {"battery_percentage": 80}})
    assert await make(m).device_properties("F1") == {"battery_percentage": 80}
    [(_, headers)] = m.sent(APP + PROPS)
    assert headers["Authorization"] == "old"
    assert headers["X-Application-Id"] == BUILD_INTL.application_id
    assert headers["X-Signature"] == app_api_signature(
        BUILD_INTL.sign_secret, "GET", PROPS, headers["X-Sign-Timestamp"], headers["X-Sign-Nonce"]
    )


async def test_rejected_token_is_renewed_once(m):
    m.add(APP + PROPS, {}, status=401)
    m.add(LOGIN, {"code": "200", "data": {"token": "new"}})
    m.add(APP + PROPS, {"data": {"child_lock": 1}})
    assert await make(m, account=account()).device_properties("F1") == {"child_lock": 1}
    assert [h["Authorization"] for _, h in m.sent(APP + PROPS)] == ["old", "new"]


async def test_relogin_is_rate_limited(m):
    c = make(m, account=account())
    m.add(LOGIN, {"code": "200", "data": {"token": "new"}})
    await c.login(account())
    m.add(APP + PROPS, {}, status=401)
    with pytest.raises(HomerunApiError):
        await c.device_properties("F1")
    assert len(m.sent(LOGIN)) == 1


async def test_token_only_client_does_not_log_in(m):
    m.add(APP + PROPS, {}, status=401)
    with pytest.raises(HomerunAuthError):
        await make(m).device_properties("F1")
    assert not m.sent(LOGIN)


async def test_unknown_app_host_is_an_error_not_the_chinese_host(m):
    with pytest.raises(HomerunConnectionError):
        await make(m, app_base_url=None).device_properties("F1")
    assert m.calls == []


async def test_manual_feed_international_uses_the_app_api(m):
    url = APP + "/v1/devices/F1/service/remote_feed"
    m.add(url, {"data": {}})
    await make(m).manual_feed("f1", 2)
    [(body, _)] = m.sent(url)
    assert body == {"data": {"portion": 2}}


@pytest.mark.parametrize("status", [403, 500])
async def test_failed_international_feed_is_not_sent_again(m, status):
    m.add(APP + "/v1/devices/F1/service/remote_feed", {}, status=status)
    with pytest.raises(HomerunError):
        await make(m).manual_feed("F1", 1)
    assert len(m.calls) == 1


async def test_manual_feed_chinese_sends_the_portion_count(m):
    url = LEGACY + "/app/v1/devices/control"
    m.add(url, {"code": "200", "data": {"meta": {"code": 200}}})
    await make(m, build=BUILD_CN).manual_feed("F1", 1)
    [(body, _)] = m.sent(url)
    assert body["data"]["body"] == "1"
    assert "ManualFeed" in body["data"]["headers"]


@pytest.mark.parametrize("portions", [0, 11])
async def test_manual_feed_range(m, portions):
    with pytest.raises(ValueError):
        await make(m).manual_feed("F1", portions)
    assert m.calls == []


async def test_supported_devices(m):
    m.add(LEGACY + "/app/v1/family/list", {"code": "200", "data": {"list": [{"id": 1}]}})
    rows = [
        {"deviceSerial": "F1", "categ": "FeedingTrough"},
        {"deviceSerial": "B1", "categ": "CatLitterBox"},
        {"deviceSerial": "X1", "categ": "Fountain"},
    ]
    m.add(LEGACY + "/app/v1/devices/list", {"code": "200", "data": {"list": rows}})
    assert [d.serial for d in await make(m).supported_devices()] == ["F1", "B1"]


def test_hosts_outside_homerun_are_refused():
    assert is_trusted_url(APP) and is_trusted_url(LEGACY)
    for bad in (None, "", "http://api.homerunsmart.com", "https://evil.com",
                "https://homerunsmart.com.evil.com", "https://evilhomerunsmart.com"):
        assert not is_trusted_url(bad)
    row = {"country_code": "X", "api_domain": LEGACY, "app_domain": "https://evil.com"}
    assert Country.from_api(row).app_url is None
    assert Country.from_api({**row, "api_domain": "https://evil.com"}) is None
