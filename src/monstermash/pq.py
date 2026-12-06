"""Post-quantum (hybrid) encryption for Monstermash — the "v2" Mashed Envelope.

Why this exists
---------------
The original ``Crypt`` class uses NaCl ``Box``: X25519 key agreement + XSalsa20-Poly1305. The
symmetric half is fine, but X25519 is broken by a large quantum computer (Shor) and is the class of
256-bit elliptic curve that late-2026 advisories suggest may be weaker than assumed. Anything
encrypted today can be recorded and decrypted later ("harvest now, decrypt later").

This module replaces the key agreement with **HPKE (RFC 9180) using a hybrid KEM**, so a message
stays secret unless *both* the post-quantum and the classical component are broken. Like the rest
of Monstermash it owns **no primitives**: HPKE, ML-KEM (FIPS 203), X25519/P-384, HKDF and the AEADs
all come from ``pyca/cryptography`` (OpenSSL-backed), which is already a dependency.

Suites
------
``pq768``  (default)  ML-KEM-768 + X25519, HKDF-SHA256, ChaCha20-Poly1305 — the hybrid browsers
                      and Cloudflare use; ~1.1 KB per-message overhead.
``pq1024``            ML-KEM-1024 + P-384, HKDF-SHA384, AES-256-GCM — CNSA 2.0-aligned "high"
                      profile that avoids 256-bit curves entirely; ~1.7 KB overhead.

Formats
-------
Keys are self-describing strings: ``<suite>:<hex>``.
  * private: ML-KEM 64-byte seed || classical private scalar
  * public:  ML-KEM encapsulation key || classical public key
Ciphertext (v2 envelope), hex-encoded: ``b"MM" || 0x02 || suite_id || HPKE(enc || ct || tag)``.
The 4-byte header is bound into HPKE's ``info`` so it cannot be swapped.

Unlike the v1 envelope, v2 is *anonymous* (like ``crypto_box_seal``): no sender private key is used
and none travels in the ciphertext. v1 never actually authenticated the sender either — ``decrypt``
trusts whatever public key is prepended — so no real guarantee is lost. If sender authentication is
needed, add an ML-DSA signature over the envelope.
"""

from dataclasses import dataclass
from typing import Callable, Dict, Tuple, Union

from cryptography.hazmat.primitives import hpke, serialization
from cryptography.hazmat.primitives.asymmetric import ec, mlkem, x25519
from pydantic import SecretStr

from monstermash.datamodels import KeyPair

MAGIC = b'MM'
VERSION = 2
HEADER_LEN = 4
INFO_PREFIX = b'monstermash/v2'

PrivateKey = Union[hpke.MLKEM768X25519PrivateKey, hpke.MLKEM1024P384PrivateKey]
PublicKey = Union[hpke.MLKEM768X25519PublicKey, hpke.MLKEM1024P384PublicKey]


@dataclass(frozen=True)
class _Suite:
    name: str
    suite_id: int
    hpke_suite: hpke.Suite
    mlkem_seed_len: int
    mlkem_pub_len: int
    classical_priv_len: int
    classical_pub_len: int
    generate: Callable[[], Tuple[bytes, bytes]]
    load_private: Callable[[bytes], PrivateKey]
    load_public: Callable[[bytes], PublicKey]


def _gen_768() -> Tuple[bytes, bytes]:
    m = mlkem.MLKEM768PrivateKey.generate()
    x = x25519.X25519PrivateKey.generate()
    priv = m.private_bytes_raw() + x.private_bytes_raw()
    pub = m.public_key().public_bytes_raw() + x.public_key().public_bytes_raw()
    return priv, pub


def _load_priv_768(raw: bytes) -> PrivateKey:
    m = mlkem.MLKEM768PrivateKey.from_seed_bytes(raw[:64])
    x = x25519.X25519PrivateKey.from_private_bytes(raw[64:])
    return hpke.MLKEM768X25519PrivateKey(m, x)


def _load_pub_768(raw: bytes) -> PublicKey:
    m = mlkem.MLKEM768PublicKey.from_public_bytes(raw[:1184])
    x = x25519.X25519PublicKey.from_public_bytes(raw[1184:])
    return hpke.MLKEM768X25519PublicKey(m, x)


def _gen_1024() -> Tuple[bytes, bytes]:
    m = mlkem.MLKEM1024PrivateKey.generate()
    p = ec.generate_private_key(ec.SECP384R1())
    priv = m.private_bytes_raw() + p.private_numbers().private_value.to_bytes(48, 'big')
    pub = m.public_key().public_bytes_raw() + p.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return priv, pub


def _load_priv_1024(raw: bytes) -> PrivateKey:
    m = mlkem.MLKEM1024PrivateKey.from_seed_bytes(raw[:64])
    p = ec.derive_private_key(int.from_bytes(raw[64:], 'big'), ec.SECP384R1())
    return hpke.MLKEM1024P384PrivateKey(m, p)


def _load_pub_1024(raw: bytes) -> PublicKey:
    m = mlkem.MLKEM1024PublicKey.from_public_bytes(raw[:1568])
    p = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP384R1(), raw[1568:])
    return hpke.MLKEM1024P384PublicKey(m, p)


SUITES: Dict[str, _Suite] = {
    'pq768': _Suite(
        'pq768',
        1,
        hpke.Suite(hpke.KEM.MLKEM768_X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.CHACHA20_POLY1305),
        64,
        1184,
        32,
        32,
        _gen_768,
        _load_priv_768,
        _load_pub_768,
    ),
    'pq1024': _Suite(
        'pq1024',
        2,
        hpke.Suite(hpke.KEM.MLKEM1024_P384, hpke.KDF.HKDF_SHA384, hpke.AEAD.AES_256_GCM),
        64,
        1568,
        48,
        97,
        _gen_1024,
        _load_priv_1024,
        _load_pub_1024,
    ),
}
DEFAULT_SUITE = 'pq768'
_BY_ID = {s.suite_id: s for s in SUITES.values()}


def is_pq_key(key: Union[str, bytes]) -> bool:
    """Return True if ``key`` is a v2 (post-quantum) key string such as ``pq768:...``."""
    text = key.decode() if isinstance(key, bytes) else key
    return text.split(':', 1)[0] in SUITES


def _parse_key(key: Union[str, bytes], private: bool) -> Tuple[_Suite, bytes]:
    text = (key.decode() if isinstance(key, bytes) else key).strip()
    name, _, body = text.partition(':')
    if name not in SUITES or not body:
        raise ValueError(f'not a post-quantum key (expected one of {sorted(SUITES)}:<hex>)')
    suite = SUITES[name]
    raw = bytes.fromhex(body)
    expected = (
        suite.mlkem_seed_len + suite.classical_priv_len if private else suite.mlkem_pub_len + suite.classical_pub_len
    )
    if len(raw) != expected:
        key_kind = "private" if private else "public"
        raise ValueError(f"{name} {key_kind} key must be {expected} bytes, got {len(raw)}")
    return suite, raw


class PQCrypt:
    """Hybrid post-quantum counterpart to :class:`monstermash.crypt.Crypt`."""

    @staticmethod
    def generate(suite: str = DEFAULT_SUITE) -> KeyPair:
        """Generate a hybrid keypair for ``suite`` (``pq768`` or ``pq1024``)."""
        s = SUITES[suite]
        priv, pub = s.generate()
        return KeyPair(private_key=SecretStr(f'{s.name}:{priv.hex()}'), public_key=f'{s.name}:{pub.hex()}')

    @staticmethod
    def encrypt(message: bytes, public_key: Union[str, bytes]) -> bytes:
        """Encrypt ``message`` to a recipient's v2 public key. Returns a hex-encoded v2 envelope."""
        suite, raw = _parse_key(public_key, private=False)
        header = MAGIC + bytes([VERSION, suite.suite_id])
        ct = suite.hpke_suite.encrypt(message, suite.load_public(raw), info=INFO_PREFIX + header)
        return (header + ct).hex().encode()

    @staticmethod
    def decrypt(message: bytes, private_key: Union[str, bytes]) -> bytes:
        """Decrypt a hex-encoded v2 envelope. Raises on tampering, wrong key or suite mismatch."""
        suite, raw = _parse_key(private_key, private=True)
        data = bytes.fromhex(message.decode() if isinstance(message, bytes) else message)
        header, ct = data[:HEADER_LEN], data[HEADER_LEN:]
        if header[:2] != MAGIC or len(header) != HEADER_LEN or header[2] != VERSION:
            raise ValueError('not a Monstermash v2 envelope')
        if _BY_ID.get(header[3]) is not suite:
            raise ValueError(f'envelope suite does not match the {suite.name} key')
        return suite.hpke_suite.decrypt(ct, suite.load_private(raw), info=INFO_PREFIX + header)
