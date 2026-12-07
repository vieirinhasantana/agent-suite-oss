"""Unit tests for agent-suite-core-ap2."""

from datetime import UTC, datetime, timedelta

import pytest
from core_ap2 import (
    AP2MandatePayload,
    MandateType,
    create_cart_mandate,
    create_intent_mandate,
    create_payment_mandate,
    sign_mandate,
    verify_mandate,
)
from core_auth import AuthVerificationError, MLDSAKeyPair


def test_ap2_mandates_sign_and_verify() -> None:
    kp = MLDSAKeyPair.generate()
    now = datetime.now(UTC)
    for mtype in (MandateType.INTENT, MandateType.CART, MandateType.PAYMENT):
        payload = AP2MandatePayload(
            mandate_id=f"m-{mtype.value}",
            mandate_type=mtype,
            agent_id="research-agent-01",
            max_amount_micros=50_000_000,
            currency="BRL",
            allowed_domains=["api.vendor.example"],
            issued_at=now,
            expires_at=now + timedelta(minutes=15),
        )
        signed = sign_mandate(payload, kp)
        verified = verify_mandate(
            signed.jwt,
            kp,
            expected_type=mtype,
            expected_agent_id="research-agent-01",
        )
        assert verified.mandate_hash() == signed.hash

        with pytest.raises(AuthVerificationError):
            verify_mandate(signed.jwt, kp, expected_agent_id="other-agent")


def test_ap2_mandate_type_mismatch() -> None:
    kp = MLDSAKeyPair.generate()
    now = datetime.now(UTC)
    payload = AP2MandatePayload(
        mandate_id="m-intent",
        mandate_type=MandateType.INTENT,
        agent_id="agent-1",
        max_amount_micros=10_000_000,
        currency="USD",
        issued_at=now,
        expires_at=now + timedelta(minutes=10),
    )
    signed = sign_mandate(payload, kp)
    with pytest.raises(AuthVerificationError, match="Expected mandate_type"):
        verify_mandate(signed.jwt, kp, expected_type=MandateType.PAYMENT)


def test_ap2_intent_cart_payment_chaining_and_cap_enforcement() -> None:
    kp = MLDSAKeyPair.generate()
    now = datetime.now(UTC)
    intent = create_intent_mandate(
        agent_id="agent-buyer",
        max_amount_micros=100_000_000,
        currency="USD",
        allowed_domains=["api.vendor.example"],
        expires_at=now + timedelta(hours=1),
        issued_at=now,
    )
    cart = create_cart_mandate(
        intent,
        max_amount_micros=60_000_000,
        merchant="vendor-1",
        issued_at=now,
    )
    payment = create_payment_mandate(
        cart,
        max_amount_micros=60_000_000,
        issued_at=now,
    )

    signed_pay = sign_mandate(payment, kp)
    verified = verify_mandate(
        signed_pay.jwt,
        kp,
        expected_type=MandateType.PAYMENT,
        expected_agent_id="agent-buyer",
        expected_parent_hash=cart.mandate_hash(),
    )
    assert verified.parent_mandate_hash == cart.mandate_hash()

    with pytest.raises(AuthVerificationError, match="parent_mandate_hash"):
        verify_mandate(signed_pay.jwt, kp, expected_parent_hash="wrong-hash")

    with pytest.raises(ValueError, match="exceeds parent cap"):
        create_cart_mandate(intent, max_amount_micros=120_000_000)

    with pytest.raises(ValueError, match="does not match parent currency"):
        create_payment_mandate(cart, max_amount_micros=10_000_000, currency="BRL")



def test_ap2_keyring_audience_and_revocation(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from core_auth import KeyRing, SQLiteRevocationStore

    kp1 = MLDSAKeyPair.generate()
    ring = KeyRing(active=kp1)
    kp2 = ring.rotate()
    now = datetime.now(UTC)

    payload = AP2MandatePayload(
        mandate_id="mandate-rot-1",
        mandate_type=MandateType.PAYMENT,
        agent_id="agent-rot",
        max_amount_micros=25_000_000,
        currency="USD",
        issued_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    signed = sign_mandate(payload, kp1, audience="perkfold-checkout")
    assert signed.kid == kp1.key_id

    verified = verify_mandate(
        signed.jwt,
        ring,
        expected_type=MandateType.PAYMENT,
        expected_audience="perkfold-checkout",
    )
    assert verified.mandate_id == "mandate-rot-1"
    assert ring.active.key_id == kp2.key_id

    with pytest.raises(AuthVerificationError, match="Expected audience"):
        verify_mandate(signed.jwt, ring, expected_audience="wrong-aud")

    with pytest.raises(AuthVerificationError, match="revoked"):
        verify_mandate(signed.jwt, ring, revoked_ids={"mandate-rot-1"})

    rev_store = SQLiteRevocationStore(tmp_path / "mandate_rev.db")
    rev_store.revoke("mandate-rot-1", reason="user canceled")
    with pytest.raises(AuthVerificationError, match="revoked"):
        verify_mandate(signed.jwt, ring, revocation_store=rev_store)
    rev_store.close()
