"""Offline unit tests for hybrid Ed25519 + ML-DSA-65 edge config signing and anti-downgrade verification."""
import base64
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fw_core  # noqa: E402


def _sample_payload(version=1):
    now = time.time()
    return {
        "tenant_id": "ten_1",
        "edge_id": "edg_1",
        "version": version,
        "issued_at": now - 5,
        "expires_at": now + 300,
        "routes": [],
        "policies": [],
    }


def test_hybrid_config_sign_verify_and_downgrade_blocked():
    seed = os.urandom(32)
    pub = fw_core.edge_public_raw(seed)
    assert len(pub) == 32 + 1952
    env = fw_core.sign_config(seed, _sample_payload())
    assert env["alg"] == "Ed25519+ML-DSA-65"
    out = fw_core.verify_config(env, pub, "ten_1", "edg_1")
    assert out["version"] == 1

    # Flip a byte in the Ed25519 signature half
    ed_bad = bytearray(base64.b64decode(env["signature"]))
    ed_bad[0] ^= 1
    with pytest.raises(fw_core.ConfigRejected, match="signature"):
        fw_core.verify_config(dict(env, signature=base64.b64encode(bytes(ed_bad)).decode()), pub, "ten_1", "edg_1")

    # Flip a byte in the ML-DSA-65 signature half
    pq_bad = bytearray(base64.b64decode(env["pq_signature"]))
    pq_bad[0] ^= 1
    with pytest.raises(fw_core.ConfigRejected, match="signature"):
        fw_core.verify_config(dict(env, pq_signature=base64.b64encode(bytes(pq_bad)).decode()), pub, "ten_1", "edg_1")

    # Stripping the PQ half (downgrade to classical Ed25519) must fail
    stripped = {k: v for k, v in env.items() if k != "pq_signature"}
    stripped["alg"] = "Ed25519"
    with pytest.raises(fw_core.ConfigRejected):
        fw_core.verify_config(stripped, pub, "ten_1", "edg_1")

    # Wrong signing key must fail
    with pytest.raises(fw_core.ConfigRejected, match="signature"):
        fw_core.verify_config(fw_core.sign_config(os.urandom(32), _sample_payload()), pub, "ten_1", "edg_1")
