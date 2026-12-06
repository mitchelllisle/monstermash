from dataclasses import dataclass
from typing import Callable, Dict, Tuple, Union

from cryptography.hazmat.primitives import hpke, serialization
from cryptography.hazmat.primitives.asymmetric import ec, mlkem, x25519
from pydantic import SecretStr

from monstermash.datamodels import KeyPair

MAGIC = b"MM"
VERSION = 2
HEADER_LEN = 4
INFO_PREFIX = b"monstermash/v2"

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
    mlkem_key = mlkem.MLKEM768PrivateKey.generate()
    x25519_key = x25519.X25519PrivateKey.generate()
    private_key = mlkem_key.private_bytes_raw() + x25519_key.private_bytes_raw()
    public_key = mlkem_key.public_key().public_bytes_raw() + x25519_key.public_key().public_bytes_raw()
    return private_key, public_key


def _load_priv_768(raw: bytes) -> PrivateKey:
    mlkem_key = mlkem.MLKEM768PrivateKey.from_seed_bytes(raw[:64])
    x25519_key = x25519.X25519PrivateKey.from_private_bytes(raw[64:])
    return hpke.MLKEM768X25519PrivateKey(mlkem_key, x25519_key)


def _load_pub_768(raw: bytes) -> PublicKey:
    mlkem_key = mlkem.MLKEM768PublicKey.from_public_bytes(raw[:1184])
    x25519_key = x25519.X25519PublicKey.from_public_bytes(raw[1184:])
    return hpke.MLKEM768X25519PublicKey(mlkem_key, x25519_key)


def _gen_1024() -> Tuple[bytes, bytes]:
    mlkem_key = mlkem.MLKEM1024PrivateKey.generate()
    p384_key = ec.generate_private_key(ec.SECP384R1())
    private_key = mlkem_key.private_bytes_raw() + p384_key.private_numbers().private_value.to_bytes(48, "big")
    public_key = mlkem_key.public_key().public_bytes_raw() + p384_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return private_key, public_key


def _load_priv_1024(raw: bytes) -> PrivateKey:
    mlkem_key = mlkem.MLKEM1024PrivateKey.from_seed_bytes(raw[:64])
    p384_key = ec.derive_private_key(int.from_bytes(raw[64:], "big"), ec.SECP384R1())
    return hpke.MLKEM1024P384PrivateKey(mlkem_key, p384_key)


def _load_pub_1024(raw: bytes) -> PublicKey:
    mlkem_key = mlkem.MLKEM1024PublicKey.from_public_bytes(raw[:1568])
    p384_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP384R1(), raw[1568:])
    return hpke.MLKEM1024P384PublicKey(mlkem_key, p384_key)


SUITES: Dict[str, _Suite] = {
    "pq768": _Suite(
        name="pq768",
        suite_id=1,
        hpke_suite=hpke.Suite(hpke.KEM.MLKEM768_X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.CHACHA20_POLY1305),
        mlkem_seed_len=64,
        mlkem_pub_len=1184,
        classical_priv_len=32,
        classical_pub_len=32,
        generate=_gen_768,
        load_private=_load_priv_768,
        load_public=_load_pub_768,
    ),
    "pq1024": _Suite(
        name="pq1024",
        suite_id=2,
        hpke_suite=hpke.Suite(hpke.KEM.MLKEM1024_P384, hpke.KDF.HKDF_SHA384, hpke.AEAD.AES_256_GCM),
        mlkem_seed_len=64,
        mlkem_pub_len=1568,
        classical_priv_len=48,
        classical_pub_len=97,
        generate=_gen_1024,
        load_private=_load_priv_1024,
        load_public=_load_pub_1024,
    ),
}
DEFAULT_SUITE = "pq768"
_BY_ID = {suite.suite_id: suite for suite in SUITES.values()}


def is_pq_key(key: Union[str, bytes]) -> bool:
    """Return True if the key string is a v2 post-quantum key (e.g. 'pq768:...').

    Args:
        key (Union[str, bytes]): The key to inspect.

    Returns:
        bool: True if the key prefix matches a known suite name.
    """
    text = key.decode() if isinstance(key, bytes) else key
    name, sep, body = text.strip().partition(":")
    return name in SUITES and bool(sep) and bool(body)


def _parse_key(key: Union[str, bytes], private: bool) -> Tuple["_Suite", bytes]:
    text = (key.decode() if isinstance(key, bytes) else key).strip()
    name, _, body = text.partition(":")
    if name not in SUITES or not body:
        raise ValueError(f"not a post-quantum key (expected one of {sorted(SUITES)}:<hex>)")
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
    """
    Hybrid post-quantum counterpart to Crypt, using HPKE (RFC 9180) with a hybrid KEM.

    Supports two suites:
        pq768: ML-KEM-768 + X25519, ChaCha20-Poly1305. Default; same hybrid as Chrome and Cloudflare.
        pq1024: ML-KEM-1024 + P-384, AES-256-GCM. Avoids 256-bit curves; use for long-lived data.

    Keys are self-describing strings (e.g. 'pq768:<hex>'). The v2 ciphertext envelope carries a
    4-byte header bound into HPKE info so the suite and version cannot be silently swapped.
    """

    @classmethod
    def generate(cls, suite: str = DEFAULT_SUITE) -> KeyPair:
        """
        Generate a new hybrid post-quantum keypair.

        Args:
            suite (str): Suite name — 'pq768' (default) or 'pq1024'.

        Returns:
            KeyPair: A KeyPair with the private key as a SecretStr and a shareable public key string.
        """
        if suite not in SUITES:
            raise ValueError(f"unknown suite {suite!r}; choose one of {sorted(SUITES)}")
        selected_suite = SUITES[suite]
        private_bytes, public_bytes = selected_suite.generate()
        return KeyPair(
            private_key=SecretStr(f"{selected_suite.name}:{private_bytes.hex()}"),
            public_key=f"{selected_suite.name}:{public_bytes.hex()}",
        )

    @classmethod
    def encrypt(cls, message: bytes, public_key: Union[str, bytes]) -> bytes:
        """
        Encrypt a message to a recipient's v2 public key.

        Args:
            message (bytes): The plaintext to encrypt.
            public_key (Union[str, bytes]): The recipient's self-describing public key string.

        Returns:
            bytes: Hex-encoded v2 envelope (MM || version || suite_id || HPKE output).
        """
        suite, raw = _parse_key(public_key, private=False)
        header = MAGIC + bytes([VERSION, suite.suite_id])
        ciphertext = suite.hpke_suite.encrypt(message, suite.load_public(raw), info=INFO_PREFIX + header)
        return (header + ciphertext).hex().encode()

    @classmethod
    def decrypt(cls, message: bytes, private_key: Union[str, bytes]) -> bytes:
        """
        Decrypt a hex-encoded v2 envelope.

        Raises on authentication failure (tampered ciphertext or wrong key) and on suite mismatch
        between the envelope header and the supplied private key.

        Args:
            message (bytes): The hex-encoded v2 envelope to decrypt.
            private_key (Union[str, bytes]): The recipient's self-describing private key string.

        Returns:
            bytes: The decrypted plaintext.
        """
        suite, raw = _parse_key(private_key, private=True)
        data = bytes.fromhex(message.decode() if isinstance(message, bytes) else message)
        header, ciphertext = data[:HEADER_LEN], data[HEADER_LEN:]
        if header[:2] != MAGIC or len(header) != HEADER_LEN or header[2] != VERSION:
            raise ValueError("not a Monstermash v2 envelope")
        if _BY_ID.get(header[3]) is not suite:
            raise ValueError(f"envelope suite does not match the {suite.name} key")
        return suite.hpke_suite.decrypt(ciphertext, suite.load_private(raw), info=INFO_PREFIX + header)
