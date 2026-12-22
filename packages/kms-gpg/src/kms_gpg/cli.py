"""OpenPGP signing with an RSA key that never leaves AWS KMS.

Stands in for gpg in the two places packages are signed:

  deb-s3 --sign     gpg -a [--default-key=K] --digest-algo SHA256 -s --clearsign FILE   -> FILE.asc (InRelease)
                    gpg -a [--default-key=K] --digest-algo SHA256 -b FILE                -> FILE.asc (Release.gpg)
  rpmsign           gpg --no-armor [-u K] [--digest-algo=A] -sbo OUT [-- FILE]           -> OUT (stdin if no FILE)

and one command of its own, run once when the key is created:

  kms-gpg --kms-cert --uid "Name <mail>" --output key.asc

The file is hashed here, KMS signs only the digest, and the output is an
ordinary OpenPGP v4 signature that gpgv, sqv and rpm verify with the public key.

Environment:
  KMS_KEY_ID      ARN (preferred: it carries the region), id or alias of the
                  RSA SIGN_VERIFY KMS key
  KMS_PUBLIC_KEY  OpenPGP public key file of that key. Signing is refused when
                  the KMS key is not this key, since every user would reject
                  the signature. Not needed for --kms-cert.
The aws CLI (with credentials) and openssl must be on PATH.
"""

import base64
import hashlib
import os
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, NoReturn, Optional, Tuple

RSA = 1
HASHES = {  # OpenPGP id, KMS algorithm, hashlib name
    "SHA256": (8, "RSASSA_PKCS1_V1_5_SHA_256", "sha256"),
    "SHA512": (10, "RSASSA_PKCS1_V1_5_SHA_512", "sha512"),
}
BINARY, TEXT, POSITIVE_CERT = 0x00, 0x01, 0x13


def die(message: str) -> NoReturn:
    sys.exit(f"kms-gpg: {message}")


def run(*command: str, data: Optional[bytes] = None) -> str:
    result = subprocess.run(command, input=data, capture_output=True)
    if result.returncode:
        # The reason, access denied or a missing key, is only in the command's stderr
        die(
            f"{command[0]} {command[1]} {command[2]} failed: {result.stderr.decode().strip()}"
        )
    return result.stdout.decode().strip()


def key_id() -> str:
    value = os.environ.get("KMS_KEY_ID")
    if not value:
        die("KMS_KEY_ID is not set")
    return value


def region(kms_key: str) -> List[str]:
    # A key ARN names its region, which may not be the region of the session
    parts = kms_key.split(":")
    return (
        ["--region", parts[3]] if kms_key.startswith("arn:") and len(parts) > 3 else []
    )


def kms_public_numbers(kms_key: str) -> Tuple[int, int]:
    der = base64.b64decode(
        run(
            "aws",
            "kms",
            "get-public-key",
            "--key-id",
            kms_key,
            *region(kms_key),
            "--query",
            "PublicKey",
            "--output",
            "text",
        )
    )
    text = run(
        "openssl", "rsa", "-pubin", "-inform", "DER", "-noout", "-text", data=der
    )
    modulus = run(
        "openssl", "rsa", "-pubin", "-inform", "DER", "-noout", "-modulus", data=der
    )
    exponent = int(text.split("Exponent: ")[1].split()[0])
    return int(modulus.removeprefix("Modulus="), 16), exponent


def kms_sign(kms_key: str, digest: bytes, algorithm: str) -> int:
    with tempfile.NamedTemporaryFile() as message:
        message.write(digest)
        message.flush()
        signature = run(
            "aws",
            "kms",
            "sign",
            "--key-id",
            kms_key,
            *region(kms_key),
            "--message",
            f"fileb://{message.name}",
            "--message-type",
            "DIGEST",
            "--signing-algorithm",
            algorithm,
            "--query",
            "Signature",
            "--output",
            "text",
        )
    return int.from_bytes(base64.b64decode(signature), "big")


def mpi(value: int) -> bytes:
    return struct.pack(">H", value.bit_length()) + value.to_bytes(
        (value.bit_length() + 7) // 8, "big"
    )


def packet(tag: int, body: bytes) -> bytes:
    return bytes([0xC0 | tag, 0xFF]) + struct.pack(">I", len(body)) + body


def subpacket(kind: int, data: bytes) -> bytes:
    return bytes([len(data) + 1, kind]) + data


def dearmor(data: bytes) -> bytes:
    if not data.lstrip().startswith(b"-----BEGIN"):
        return data
    lines = data.decode().strip().splitlines()
    start = lines.index("") + 1
    end = next(
        i
        for i, line in enumerate(lines)
        if i >= start and line.startswith(("=", "-----END"))
    )
    return base64.b64decode("".join(lines[start:end]))


def first_public_key(data: bytes) -> bytes:
    data = dearmor(data)
    first = data[0]
    if first & 0x40:
        tag = first & 0x3F
        if data[1] < 192:
            length, start = data[1], 2
        elif data[1] < 224:
            length, start = ((data[1] - 192) << 8) + data[2] + 192, 3
        else:
            length, start = struct.unpack_from(">I", data, 2)[0], 6
    else:
        tag = (first >> 2) & 0x0F
        size = 1 << (first & 0x03)
        length, start = int.from_bytes(data[1 : 1 + size], "big"), 1 + size
    body = data[start : start + length]
    if tag != 6 or body[0] != 4 or body[5] != RSA:
        die("the public key file must start with a version 4 RSA key")
    return body


def key_body(n: int, e: int, created: int) -> bytes:
    return bytes([4]) + struct.pack(">I", created) + bytes([RSA]) + mpi(n) + mpi(e)


def key_numbers(body: bytes) -> Tuple[int, int]:
    bits = struct.unpack_from(">H", body, 6)[0]
    end = 8 + (bits + 7) // 8
    n = int.from_bytes(body[8:end], "big")
    ebits = struct.unpack_from(">H", body, end)[0]
    e = int.from_bytes(body[end + 2 : end + 2 + (ebits + 7) // 8], "big")
    return n, e


def key_prefix(body: bytes) -> bytes:
    return b"\x99" + struct.pack(">H", len(body)) + body


def signature(
    kms_key: str,
    body: bytes,
    sig_type: int,
    hash_name: str,
    hasher: "hashlib._Hash",
    extra: bytes = b"",
) -> bytes:
    """Finish hasher, which already holds the signed data, into a signature packet."""
    algo, kms_algorithm, _ = HASHES[hash_name]
    fpr = hashlib.sha1(key_prefix(body)).digest()
    hashed = (
        subpacket(33, b"\x04" + fpr)
        + subpacket(2, struct.pack(">I", int(time.time())))
        + extra
    )
    header = bytes([4, sig_type, RSA, algo]) + struct.pack(">H", len(hashed)) + hashed
    hasher.update(header + b"\x04\xff" + struct.pack(">I", len(header)))
    digest = hasher.digest()
    unhashed = subpacket(16, fpr[-8:])
    value = kms_sign(kms_key, digest, kms_algorithm)
    return packet(
        2,
        header + struct.pack(">H", len(unhashed)) + unhashed + digest[:2] + mpi(value),
    )


def crc24(data: bytes) -> int:
    crc = 0xB704CE
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
    return crc & 0xFFFFFF


def armor(kind: str, data: bytes) -> bytes:
    encoded = base64.b64encode(data).decode()
    lines = [encoded[i : i + 64] for i in range(0, len(encoded), 64)]
    checksum = base64.b64encode(struct.pack(">I", crc24(data))[1:]).decode()
    return (
        f"-----BEGIN PGP {kind}-----\n\n"
        + "\n".join(lines)
        + f"\n={checksum}\n-----END PGP {kind}-----\n"
    ).encode()


def checked_key(kms_key: str) -> bytes:
    path = os.environ.get("KMS_PUBLIC_KEY")
    if not path:
        die("KMS_PUBLIC_KEY is not set")
    body = first_public_key(Path(path).read_bytes())
    # A signature from another key would carry this key's fingerprint and fail for every user
    if key_numbers(body) != kms_public_numbers(kms_key):
        die(f"KMS key {kms_key} is not the key in {path}")
    return body


def cert(args: List[str]) -> None:
    uid = output = None
    created = int(time.time())
    while args:
        option = args.pop(0)
        if option == "--uid":
            uid = args.pop(0).encode()
        elif option == "--output":
            output = args.pop(0)
        elif option == "--created":
            created = int(args.pop(0))
        else:
            die(f"unknown option {option}")
    if not uid or not output:
        die("--kms-cert needs --uid and --output")
    kms_key = key_id()
    body = key_body(*kms_public_numbers(kms_key), created)
    hasher = hashlib.sha512(
        key_prefix(body) + b"\xb4" + struct.pack(">I", len(uid)) + uid
    )
    extra = (
        subpacket(27, b"\x03")  # key flags: certify, sign
        + subpacket(21, bytes([10, 8]))  # preferred hashes: SHA512, SHA256
        + subpacket(30, b"\x01")  # features: modification detection
        + subpacket(25, b"\x01")  # primary user id
    )
    self_sig = signature(kms_key, body, POSITIVE_CERT, "SHA512", hasher, extra)
    Path(output).write_bytes(
        armor("PUBLIC KEY BLOCK", packet(6, body) + packet(13, uid) + self_sig)
    )
    print(f"{output}: fingerprint {hashlib.sha1(key_prefix(body)).hexdigest().upper()}")


def canonical_text(text: bytes) -> bytes:
    lines = text.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return b"\r\n".join(line.rstrip(b" \t\r") for line in lines)


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["--kms-cert"]:
        cert(args[1:])
        return
    if args[:1] == ["--version"]:
        print("gpg (kms-gpg) 2.2.0")
        return

    armored = detach = clear = False
    output = None
    digest = "SHA512"
    files = []
    takes_value = {
        "-u",
        "--local-user",
        "--default-key",
        "--digest-algo",
        "-o",
        "--output",
        "--homedir",
        "--pinentry-mode",
        "--passphrase",
        "--passphrase-fd",
        "--status-fd",
    }
    while args:
        option = args.pop(0)
        if option == "--":
            files += args
            break
        name, _, value = option.partition("=")
        if name in takes_value and not value and name.startswith("--"):
            value = args.pop(0)
        if name in ("-a", "--armor"):
            armored = True
        elif name == "--no-armor":
            armored = False
        elif name in ("-b", "--detach-sign"):
            detach = True
        elif name == "--clearsign" or name == "--clear-sign":
            clear = True
        elif name in ("-s", "--sign"):
            pass
        elif name == "--digest-algo":
            digest = value.upper()
        elif name in ("--output",):
            output = value
        elif name.startswith("--"):
            pass  # --default-key, -u: the key is KMS_KEY_ID; --batch, --no-verbose and the like
        elif name.startswith("-") and len(name) > 1:
            # short options, possibly bundled as in -sbo OUT
            for i, flag in enumerate(name[1:]):
                if flag == "a":
                    armored = True
                elif flag == "b":
                    detach = True
                elif flag == "s":
                    pass
                elif flag in "uo":
                    rest = name[2 + i :]
                    value = rest if rest else args.pop(0)
                    if flag == "o":
                        output = value
                    break
                else:
                    die(f"unsupported option -{flag}")
        else:
            files.append(option)

    if digest not in HASHES:
        die(f"unsupported digest {digest}, use SHA256 or SHA512")
    if not (detach or clear):
        die("only detached (-b) and cleartext (--clearsign) signatures are supported")
    if len(files) > 1:
        die("give at most one file")
    source = files[0] if files and files[0] != "-" else None

    kms_key = key_id()
    body = checked_key(kms_key)
    if clear:
        data = Path(source).read_bytes() if source else sys.stdin.buffer.read()
        sig = signature(
            kms_key,
            body,
            TEXT,
            digest,
            hashlib.new(HASHES[digest][2], canonical_text(data)),
        )
        text = data.decode()
        if text and not text.endswith("\n"):
            text += "\n"
        escaped = "".join(
            ("- " + line if line.startswith("-") else line)
            for line in text.splitlines(True)
        )
        result = (
            f"-----BEGIN PGP SIGNED MESSAGE-----\nHash: {digest}\n\n{escaped}"
        ).encode() + armor("SIGNATURE", sig)
        suffix = ".asc"
    else:
        # Hashed in chunks: packages and tarballs can be larger than the runner's memory.
        hasher = hashlib.new(HASHES[digest][2])
        with (
            open(source, "rb")
            if source
            else open(sys.stdin.fileno(), "rb", closefd=False)
        ) as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                hasher.update(chunk)
        sig = signature(kms_key, body, BINARY, digest, hasher)
        result = armor("SIGNATURE", sig) if armored else sig
        suffix = ".asc" if armored else ".sig"

    if output is None:
        output = source + suffix if source else "-"
    if output == "-":
        sys.stdout.buffer.write(result)
    else:
        Path(output).write_bytes(result)


if __name__ == "__main__":
    main()
