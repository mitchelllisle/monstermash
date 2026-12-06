import pytest
from cryptography.exceptions import InvalidTag

from monstermash.pq import SUITES, PQCrypt, is_pq_key


@pytest.fixture(params=sorted(SUITES))
def suite(request) -> str:
    return request.param


def test_generate_is_self_describing(suite: str):
    keys = PQCrypt.generate(suite)
    assert keys.public_key.startswith(f'{suite}:')
    assert is_pq_key(keys.public_key)
    assert is_pq_key(keys.private_key.get_secret_value())


def test_legacy_keys_are_not_pq():
    assert not is_pq_key('c1c9855e4f410284c7bcbd80532774a4b4c006f0f61423e83bb784630f4bb130')


def test_round_trip(suite: str, lyrics: str):
    keys = PQCrypt.generate(suite)
    ciphertext = PQCrypt.encrypt(lyrics.encode(), keys.public_key)
    assert PQCrypt.decrypt(ciphertext, keys.private_key.get_secret_value()) == lyrics.encode()


def test_encryption_is_randomised(suite: str):
    keys = PQCrypt.generate(suite)
    assert PQCrypt.encrypt(b'test', keys.public_key) != PQCrypt.encrypt(b'test', keys.public_key)


def test_tampering_fails_loudly(suite: str):
    keys = PQCrypt.generate(suite)
    ct = bytearray(bytes.fromhex(PQCrypt.encrypt(b'test', keys.public_key).decode()))
    ct[-1] ^= 1
    with pytest.raises(InvalidTag):
        PQCrypt.decrypt(bytes(ct).hex().encode(), keys.private_key.get_secret_value())


def test_header_is_authenticated(suite: str):
    """Rewriting the version byte must not decrypt (header is bound into HPKE info)."""
    keys = PQCrypt.generate(suite)
    ct = bytearray(bytes.fromhex(PQCrypt.encrypt(b'test', keys.public_key).decode()))
    ct[2] = 3
    with pytest.raises(ValueError):
        PQCrypt.decrypt(bytes(ct).hex().encode(), keys.private_key.get_secret_value())


def test_wrong_key_fails(suite: str):
    alice, mallory = PQCrypt.generate(suite), PQCrypt.generate(suite)
    ct = PQCrypt.encrypt(b'test', alice.public_key)
    with pytest.raises(InvalidTag):
        PQCrypt.decrypt(ct, mallory.private_key.get_secret_value())


def test_suite_mismatch_is_rejected():
    a, b = PQCrypt.generate('pq768'), PQCrypt.generate('pq1024')
    ct = PQCrypt.encrypt(b'test', a.public_key)
    with pytest.raises(ValueError, match='suite'):
        PQCrypt.decrypt(ct, b.private_key.get_secret_value())


def test_malformed_key_rejected():
    with pytest.raises(ValueError):
        PQCrypt.encrypt(b'test', 'pq768:abcd')
