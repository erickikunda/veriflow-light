import pytest

from veriflow.domain import VeriFlowError
from veriflow.git_transport import transport_settings


@pytest.mark.parametrize(
    "proxy",
    [
        "http://user:secret@proxy.invalid",
        "http://proxy.invalid/path",
        "socks5://proxy.invalid",
        "https://proxy.invalid?token=secret",
        "http://proxy.invalid:99999",
        "http://proxy.invalid\n",
    ],
)
def test_invalid_proxy_is_sanitized(proxy):
    with pytest.raises(VeriFlowError) as error:
        transport_settings(proxy=proxy)
    assert "secret" not in str(error.value)
    assert proxy not in str(error.value)


def test_invalid_ca_fails_before_output(tmp_path):
    ca = tmp_path / "bad.pem"
    ca.write_text("not a certificate")
    with pytest.raises(VeriFlowError, match="CA bundle"):
        transport_settings(ca_bundle=ca)
    assert not (tmp_path / "out").exists()
