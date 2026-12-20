"""SigV4 signing against the AWS published Signature Version 4 test suite.

The vectors are copied verbatim from the AWS SigV4 test suite as vendored by
botocore:
https://github.com/boto/botocore/tree/develop/tests/unit/auth/aws4_testsuite
(``get-vanilla``, ``post-x-www-form-urlencoded``,
``post-sts-token/post-sts-header-before`` and
``get-vanilla-with-session-token``; files ``.creq``, ``.sts`` and ``.authz``).
The suite signs with the documentation example key below, region
``us-east-1``, service ``service`` and 2015-08-30T12:36:00Z.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from rudder_cp.runtime.providers.aws_api import (
    AwsCredentials,
    canonical_request,
    sign_v4,
    signing_key,
    string_to_sign,
)

ACCESS_KEY = "AKIDEXAMPLE"
SECRET_KEY = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"  # gitleaks:allow
NOW = datetime(2015, 8, 30, 12, 36, 0, tzinfo=UTC)
REGION = "us-east-1"
SERVICE = "service"
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
STS_TOKEN = (
    "AQoDYXdzEPT//////////wEXAMPLEtc764bNrC9SAPBSM22wDOk4x4HIZ8j4FZTw"  # gitleaks:allow
    "dQWLWsKWHGBuFqwAeMicRXmxfpSPfIeoIYRqTflfKD8YUuwthAx7mSEI/qkPpKPi"  # gitleaks:allow
    "/kMcGdQrmGdeehM4IC1NtBmUpp2wUE8phUZampKsburEDy0KPkyQDYwT7WZ0wq5V"  # gitleaks:allow
    "SXDvp75YU9HFvlRd8Tx6q6fE8YQcHNVXAkiY9q6d+xo0rKwT38xVqr7ZD0u0iPPk"  # gitleaks:allow
    "UL64lIZbqBAz+scqKmlzm8FDrypNC9Yjc8fPOLn9FX9KSYvKTr4rvx3iSIlTJabI"  # gitleaks:allow
    "Qwj2ICCR/oLxBA=="  # gitleaks:allow
)
VANILLA_TOKEN = "6e86291e8372ff2a2260956d9b8aae1d763fbf315fa00fa31553b73ebf194267"  # gitleaks:allow
SCOPE = "AKIDEXAMPLE/20150830/us-east-1/service/aws4_request"

VECTORS = [
    pytest.param(
        "GET",
        {"Host": "example.amazonaws.com", "X-Amz-Date": "20150830T123600Z"},
        b"",
        "",
        "GET\n/\n\nhost:example.amazonaws.com\nx-amz-date:20150830T123600Z\n\n"
        f"host;x-amz-date\n{EMPTY_SHA256}",
        "bb579772317eb040ac9ed261061d46c1f17a8133879d6129b6e1c25292927e63",
        "host;x-amz-date",
        "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31",
        id="get-vanilla",
    ),
    pytest.param(
        "POST",
        {
            "Content-Type": "application/x-www-form-urlencoded",
            "Host": "example.amazonaws.com",
            "X-Amz-Date": "20150830T123600Z",
        },
        b"Param1=value1",
        "",
        "POST\n/\n\ncontent-type:application/x-www-form-urlencoded\n"
        "host:example.amazonaws.com\nx-amz-date:20150830T123600Z\n\n"
        "content-type;host;x-amz-date\n"
        "9095672bbd1f56dfc5b65f3e153adc8731a4a654192329106275f4c7b24d0b6e",
        "42a5e5bb34198acb3e84da4f085bb7927f2bc277ca766e6d19c73c2154021281",
        "content-type;host;x-amz-date",
        "ff11897932ad3f4e8b18135d722051e5ac45fc38421b1da7b9d196a0fe09473a",
        id="post-x-www-form-urlencoded",
    ),
    pytest.param(
        "POST",
        {
            "Host": "example.amazonaws.com",
            "X-Amz-Date": "20150830T123600Z",
            "X-Amz-Security-Token": STS_TOKEN,
        },
        b"",
        STS_TOKEN,
        "POST\n/\n\nhost:example.amazonaws.com\nx-amz-date:20150830T123600Z\n"
        f"x-amz-security-token:{STS_TOKEN}\n\n"
        f"host;x-amz-date;x-amz-security-token\n{EMPTY_SHA256}",
        "c237e1b440d4c63c32ca95b5b99481081cb7b13c7e40434868e71567c1a882f6",
        "host;x-amz-date;x-amz-security-token",
        "85d96828115b5dc0cfc3bd16ad9e210dd772bbebba041836c64533a82be05ead",
        id="post-sts-header-before",
    ),
    pytest.param(
        "GET",
        # The token is not in the request headers: sign_v4 adds and signs it
        # from the session credential, as for a Pod Identity session.
        {"Host": "example.amazonaws.com", "X-Amz-Date": "20150830T123600Z"},
        b"",
        VANILLA_TOKEN,
        "GET\n/\n\nhost:example.amazonaws.com\nx-amz-date:20150830T123600Z\n"
        f"x-amz-security-token:{VANILLA_TOKEN}\n\n"
        f"host;x-amz-date;x-amz-security-token\n{EMPTY_SHA256}",
        "067b36aa60031588cea4a4cde1f21215227a047690c72247f1d70b32fbbfad2b",
        "host;x-amz-date;x-amz-security-token",
        "07ec1639c89043aa0e3e2de82b96708f198cceab042d4a97044c66dd9f74e7f8",
        id="get-vanilla-with-session-token",
    ),
]


@pytest.mark.parametrize(
    ("method", "headers", "body", "token", "creq", "sts_hash", "signed_headers", "signature"),
    VECTORS,
)
def test_aws_sigv4_test_suite(
    method: str,
    headers: dict[str, str],
    body: bytes,
    token: str,
    creq: str,
    sts_hash: str,
    signed_headers: str,
    signature: str,
) -> None:
    credentials = AwsCredentials(ACCESS_KEY, SECRET_KEY, token)
    url = "https://example.amazonaws.com/"

    signed = sign_v4(
        method=method,
        url=url,
        headers=headers,
        body=body,
        credentials=credentials,
        region=REGION,
        service=SERVICE,
        now=NOW,
    )

    canonical, names = canonical_request(
        method=method,
        url=url,
        headers={name: value for name, value in signed.items() if name != "Authorization"},
        body=body,
    )
    assert canonical == creq
    assert names == signed_headers
    assert string_to_sign(canonical=canonical, now=NOW, region=REGION, service=SERVICE) == (
        f"AWS4-HMAC-SHA256\n20150830T123600Z\n20150830/us-east-1/service/aws4_request\n{sts_hash}"
    )
    assert signed["Authorization"] == (
        f"AWS4-HMAC-SHA256 Credential={SCOPE}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )


def test_signing_key_matches_the_aws_documentation_example() -> None:
    # "Examples of how to derive a signing key for Signature Version 4"
    # (AWS General Reference): 20120215, us-east-1, iam.
    key = signing_key(SECRET_KEY, datetime(2012, 2, 15, tzinfo=UTC), "us-east-1", "iam")
    expected = "f4780e2d9f65fa895f9c67b32ce1baf0b0d8a43505a000a1a9e090d414db404d"  # gitleaks:allow
    assert key.hex() == expected


def test_query_parameters_are_sorted_and_encoded() -> None:
    canonical, _names = canonical_request(
        method="GET",
        url=(
            "https://eks.ap-south-1.amazonaws.com/clusters/rudder-eks/pod-identity-associations"
            "?serviceAccount=postgres&namespace=rudder-a&maxResults=100&nextToken=a%2Fb%3D"
        ),
        headers={"Host": "eks.ap-south-1.amazonaws.com"},
        body=b"",
    )
    lines = canonical.split("\n")
    assert lines[1] == "/clusters/rudder-eks/pod-identity-associations"
    assert lines[2] == (
        "maxResults=100&namespace=rudder-a&nextToken=a%2Fb%3D&serviceAccount=postgres"
    )


def test_credentials_never_appear_in_repr() -> None:
    credentials = AwsCredentials(ACCESS_KEY, SECRET_KEY, STS_TOKEN)
    assert SECRET_KEY not in repr(credentials)
    assert STS_TOKEN not in repr(credentials)
