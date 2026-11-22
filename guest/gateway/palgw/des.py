"""Pure-Python DES block cipher (FIPS 46-3) and VNC authentication helper.

Used only for the RFC 6143 VNC authentication challenge-response handshake
over the authenticated console-to-controller relay.
"""

# Initial Permutation (IP), 64 -> 64 (1-based bit positions from MSB).
_IP = (
    58, 50, 42, 34, 26, 18, 10, 2,
    60, 52, 44, 36, 28, 20, 12, 4,
    62, 54, 46, 38, 30, 22, 14, 6,
    64, 56, 48, 40, 32, 24, 16, 8,
    57, 49, 41, 33, 25, 17, 9, 1,
    59, 51, 43, 35, 27, 19, 11, 3,
    61, 53, 45, 37, 29, 21, 13, 5,
    63, 55, 47, 39, 31, 23, 15, 7,
)

# Final Permutation (IP^-1), 64 -> 64.
_FP = (
    40, 8, 48, 16, 56, 24, 64, 32,
    39, 7, 47, 15, 55, 23, 63, 31,
    38, 6, 46, 14, 54, 22, 62, 30,
    37, 5, 45, 13, 53, 21, 61, 29,
    36, 4, 44, 12, 52, 20, 60, 28,
    35, 3, 43, 11, 51, 19, 59, 27,
    34, 2, 42, 10, 50, 18, 58, 26,
    33, 1, 41, 9, 49, 17, 57, 25,
)

# Expansion table (E), 32 -> 48.
_E = (
    32, 1, 2, 3, 4, 5,
    4, 5, 6, 7, 8, 9,
    8, 9, 10, 11, 12, 13,
    12, 13, 14, 15, 16, 17,
    16, 17, 18, 19, 20, 21,
    20, 21, 22, 23, 24, 25,
    24, 25, 26, 27, 28, 29,
    28, 29, 30, 31, 32, 1,
)

# Feistel permutation (P), 32 -> 32.
_P = (
    16, 7, 20, 21, 29, 12, 28, 17,
    1, 15, 23, 26, 5, 18, 31, 10,
    2, 8, 24, 14, 32, 27, 3, 9,
    19, 13, 30, 6, 22, 11, 4, 25,
)

# Permuted Choice 1 (PC-1), 64 -> 56 (drops parity bits 8, 16, ..., 64).
_PC1 = (
    57, 49, 41, 33, 25, 17, 9, 1,
    58, 50, 42, 34, 26, 18, 10, 2,
    59, 51, 43, 35, 27, 19, 11, 3,
    60, 52, 44, 36,
    63, 55, 47, 39, 31, 23, 15, 7,
    62, 54, 46, 38, 30, 22, 14, 6,
    61, 53, 45, 37, 29, 21, 13, 5,
    28, 20, 12, 4,
)

# Permuted Choice 2 (PC-2), 56 -> 48.
_PC2 = (
    14, 17, 11, 24, 1, 5,
    3, 28, 15, 6, 21, 10,
    23, 19, 12, 4, 26, 8,
    16, 7, 27, 20, 13, 2,
    41, 52, 31, 37, 47, 55,
    30, 40, 51, 45, 33, 48,
    44, 49, 39, 56, 34, 53,
    46, 42, 50, 36, 29, 32,
)

# Left-shift schedule per round.
_SHIFTS = (1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1)

# Eight FIPS 46-3 S-boxes, each 4 rows x 16 columns.
_SBOX = (
    (
        (14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7),
        (0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8),
        (4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0),
        (15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13),
    ),
    (
        (15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10),
        (3, 13, 4, 7, 15, 2, 8, 14, 12, 0, 1, 10, 6, 9, 11, 5),
        (0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15),
        (13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9),
    ),
    (
        (10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8),
        (13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1),
        (13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7),
        (1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12),
    ),
    (
        (7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15),
        (13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9),
        (10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4),
        (3, 15, 0, 6, 10, 1, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14),
    ),
    (
        (2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9),
        (14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6),
        (4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14),
        (11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3),
    ),
    (
        (12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11),
        (10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8),
        (9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6),
        (4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13),
    ),
    (
        (4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1),
        (13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6),
        (1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2),
        (6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12),
    ),
    (
        (13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7),
        (1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2),
        (7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8),
        (2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11),
    ),
)

_BIT_REVERSE = bytes(int(f"{b:08b}"[::-1], 2) for b in range(256))


def _permute(value, width, table):
    """Apply a FIPS 46-3 1-based bit permutation table to an integer of `width` bits."""
    out = 0
    for pos in table:
        out = (out << 1) | ((value >> (width - pos)) & 1)
    return out


def _left_rotate_28(value, shift):
    """Rotate a 28-bit key half left by `shift` bits."""
    return ((value << shift) | (value >> (28 - shift))) & 0x0FFFFFFF


def _subkeys(key_int):
    """Derive the 16 48-bit round subkeys from a 64-bit DES key."""
    k56 = _permute(key_int, 64, _PC1)
    c = (k56 >> 28) & 0x0FFFFFFF
    d = k56 & 0x0FFFFFFF
    keys = []
    for shift in _SHIFTS:
        c = _left_rotate_28(c, shift)
        d = _left_rotate_28(d, shift)
        keys.append(_permute((c << 28) | d, 56, _PC2))
    return keys


def _feistel(right, subkey):
    """DES round function f(R, K): expand, XOR, S-box substitute, permute."""
    expanded = _permute(right, 32, _E) ^ subkey
    s_out = 0
    for index in range(8):
        chunk = (expanded >> (42 - 6 * index)) & 0x3F
        row = ((chunk >> 4) & 2) | (chunk & 1)
        col = (chunk >> 1) & 0x0F
        s_out = (s_out << 4) | _SBOX[index][row][col]
    return _permute(s_out, 32, _P)


def _crypt_block(key, block, reverse=False):
    """Encrypt or decrypt a single 8-byte block with an 8-byte DES key."""
    if not isinstance(key, (bytes, bytearray, memoryview)) or len(key) != 8:
        raise ValueError("DES key must be exactly 8 bytes")
    if not isinstance(block, (bytes, bytearray, memoryview)) or len(block) != 8:
        raise ValueError("DES block must be exactly 8 bytes")
    subkeys = _subkeys(int.from_bytes(key, "big"))
    if reverse:
        subkeys.reverse()
    permuted = _permute(int.from_bytes(block, "big"), 64, _IP)
    left = (permuted >> 32) & 0xFFFFFFFF
    right = permuted & 0xFFFFFFFF
    for subkey in subkeys:
        left, right = right, left ^ _feistel(right, subkey)
    preoutput = (right << 32) | left
    return _permute(preoutput, 64, _FP).to_bytes(8, "big")


def encrypt_block(key, block):
    """Encrypt one 8-byte block with DES using an 8-byte key."""
    return _crypt_block(key, block, reverse=False)


def decrypt_block(key, block):
    """Decrypt one 8-byte block with DES using an 8-byte key."""
    return _crypt_block(key, block, reverse=True)


def vnc_response(password, challenge):
    """Compute the 16-byte VNC authentication response for a 16-byte challenge.

    Per RFB / VNC authentication, the password is truncated or zero-padded to
    8 bytes, every key byte has its bit order reversed, and the 16-byte
    challenge is encrypted as two independent 8-byte DES-ECB blocks.
    """
    if not isinstance(challenge, (bytes, bytearray, memoryview)) or len(challenge) != 16:
        raise ValueError("VNC challenge must be exactly 16 bytes")
    if isinstance(password, str):
        raw = password.encode("utf-8")
    elif isinstance(password, (bytes, bytearray, memoryview)):
        raw = bytes(password)
    else:
        raise TypeError("VNC password must be str or bytes")
    padded = raw[:8].ljust(8, b"\x00")
    reversed_key = bytes(_BIT_REVERSE[b] for b in padded)
    return encrypt_block(reversed_key, challenge[:8]) + encrypt_block(reversed_key, challenge[8:])
