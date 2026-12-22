"""kms-gpg called the way deb-s3 and rpmsign call gpg.

AWS KMS is replaced by a fake ``aws`` on PATH that signs with a throwaway RSA
key made for the test run. The signatures are checked with gpgv, gpg and rpm.
"""

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterator, List, Optional

import pytest

KEY_ARN = "arn:aws:kms:us-east-2:111122223333:key/11111111-2222-3333-4444-555555555555"
UID = "Redis Test Signing <test@example.com>"

# Answers the two calls kms-gpg makes: kms get-public-key and kms sign
FAKE_AWS = """#!{python}
import base64, json, os, subprocess, sys

args = sys.argv[1:]
key = os.environ["FAKE_KMS_PRIVATE_KEY"]


def option(name):
    return args[args.index(name) + 1]


def openssl(*command):
    return subprocess.run(["openssl", *command], check=True, capture_output=True).stdout


call = {{"args": args}}
if os.environ.get("FAKE_KMS_ERROR"):
    sys.exit(os.environ["FAKE_KMS_ERROR"])
if args[:2] == ["kms", "get-public-key"]:
    out = openssl("pkey", "-in", key, "-pubout", "-outform", "DER")
elif args[:2] == ["kms", "sign"]:
    assert option("--message-type") == "DIGEST"
    digest = {{
        "RSASSA_PKCS1_V1_5_SHA_256": "sha256",
        "RSASSA_PKCS1_V1_5_SHA_512": "sha512",
    }}[option("--signing-algorithm")]
    message = option("--message")
    assert message.startswith("fileb://")
    message = message[len("fileb://"):]
    call["message_size"] = os.path.getsize(message)
    out = openssl("pkeyutl", "-sign", "-inkey", key, "-pkeyopt", "digest:" + digest, "-in", message)
else:
    sys.exit("fake aws: unsupported call " + " ".join(args))
with open(os.environ["FAKE_KMS_LOG"], "a") as log:
    log.write(json.dumps(call) + "\\n")
print(base64.b64encode(out).decode())
"""


def need(*tools: str) -> None:
    missing = [tool for tool in tools if not shutil.which(tool)]
    if missing:
        message = f"needs {', '.join(missing)} on PATH"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)


class Kms:
    """A fake KMS key, its OpenPGP certificate and a way to run kms-gpg with it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.log = root / "calls.jsonl"
        self.private_key = root / "kms-private-key.pem"
        self.public_key = root / "key.asc"
        self.keyring = root / "key.gpg"
        self.gnupghome = root / "gnupg"
        self.gnupghome.mkdir(mode=0o700)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        aws = bin_dir / "aws"
        aws.write_text(FAKE_AWS.format(python=sys.executable))
        aws.chmod(0o755)
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
        subprocess.run(
            ["openssl", "genrsa", "-out", str(self.private_key), "2048"],
            check=True,
            capture_output=True,
        )
        result = self.run("--kms-cert", "--uid", UID, "--output", str(self.public_key))
        assert result.returncode == 0, result.stderr.decode()
        self.fingerprint = result.stdout.decode().split()[-1]
        lines = self.public_key.read_text().strip().splitlines()
        self.keyring.write_bytes(base64.b64decode("".join(lines[2:-2])))

    def env(self, **changes: Optional[str]) -> Dict[str, str]:
        env = dict(os.environ)
        env.update(
            PATH=self.path,
            GNUPGHOME=str(self.gnupghome),
            KMS_KEY_ID=KEY_ARN,
            KMS_PUBLIC_KEY=str(self.public_key),
            FAKE_KMS_PRIVATE_KEY=str(self.private_key),
            FAKE_KMS_LOG=str(self.log),
        )
        for name, value in changes.items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        return env

    def run(
        self,
        *args: str,
        stdin: Optional[bytes] = None,
        cwd: Optional[Path] = None,
        **env: Optional[str],
    ) -> "subprocess.CompletedProcess[bytes]":
        return subprocess.run(
            [sys.executable, "-m", "kms_gpg", *args],
            input=stdin,
            cwd=cwd,
            env=self.env(**env),
            capture_output=True,
        )

    def sign(
        self, *args: str, stdin: Optional[bytes] = None
    ) -> List[Dict[str, object]]:
        """Run kms-gpg, which must succeed, and return the KMS calls it made."""
        self.log.write_text("")
        result = self.run(*args, stdin=stdin)
        assert result.returncode == 0, result.stderr.decode()
        return self.calls()

    def calls(self) -> List[Dict[str, object]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def verified(self, *args: str) -> bool:
        result = subprocess.run(
            ["gpgv", "--keyring", str(self.keyring), *args],
            env=self.env(),
            capture_output=True,
        )
        return result.returncode == 0 and b"Good signature" in result.stderr


@pytest.fixture(scope="session")
def kms(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Kms]:
    need("openssl", "gpg", "gpgv")
    yield Kms(tmp_path_factory.mktemp("kms"))


@pytest.fixture
def release(tmp_path: Path) -> Path:
    """An apt Release file with what cleartext signing has to escape or strip."""
    path = tmp_path / "Release"
    path.write_bytes(
        b"Origin: Redis\nSuite: stable  \nCodename: jammy\t\n"
        b"- starts with a dash\n-----\nSHA256:\n"
        b" 0123abcd 1234 main/binary-amd64/Packages\n"
    )
    return path


def sign_call(calls: List[Dict[str, object]]) -> Dict[str, object]:
    signs = [call for call in calls if call["args"][:2] == ["kms", "sign"]]  # type: ignore[index]
    assert len(signs) == 1
    return signs[0]


def option(call: Dict[str, object], name: str) -> str:
    args = call["args"]
    assert isinstance(args, list)
    return str(args[args.index(name) + 1])


def test_version() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "kms_gpg", "--version"], capture_output=True
    )

    assert result.returncode == 0
    assert result.stdout.decode().startswith("gpg (kms-gpg) ")


def test_cert_is_accepted_by_gpg(kms: Kms, tmp_path: Path) -> None:
    home = tmp_path / "gnupg"
    home.mkdir(mode=0o700)
    gpg = ["gpg", "--homedir", str(home), "--batch"]

    # gpg refuses to import a key whose self-signature does not verify
    imported = subprocess.run(
        [*gpg, "--import", str(kms.public_key)], capture_output=True
    )
    listed = subprocess.run(
        [*gpg, "--with-colons", "--fingerprint"], capture_output=True
    ).stdout.decode()

    assert imported.returncode == 0, imported.stderr.decode()
    assert len(kms.fingerprint) == 40
    assert f"fpr:::::::::{kms.fingerprint}:" in listed
    assert UID in listed


def test_cert_with_created_is_reproducible(kms: Kms, tmp_path: Path) -> None:
    fingerprints = []
    for name in ("a.asc", "b.asc"):
        result = kms.run(
            "--kms-cert", "--uid", UID, "--created", "1700000000",
            "--output", str(tmp_path / name),
        )  # fmt: skip
        assert result.returncode == 0, result.stderr.decode()
        fingerprints.append(result.stdout.decode().split()[-1])

    assert fingerprints[0] == fingerprints[1]
    assert fingerprints[0] != kms.fingerprint


def test_deb_s3_inrelease(kms: Kms, release: Path, tmp_path: Path) -> None:
    """deb-s3: gpg -a --default-key=K --digest-algo SHA256 -s --clearsign FILE"""
    calls = kms.sign(
        "-a", f"--default-key={KEY_ARN}", "--digest-algo", "SHA256",
        "-s", "--clearsign", str(release),
    )  # fmt: skip

    inrelease = Path(f"{release}.asc")
    signed = inrelease.read_text()
    assert signed.startswith("-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n")
    assert "\n- - starts with a dash\n- -----\n" in signed
    assert (
        option(sign_call(calls), "--signing-algorithm") == "RSASSA_PKCS1_V1_5_SHA_256"
    )
    recovered = tmp_path / "recovered"
    assert kms.verified("--output", str(recovered), str(inrelease))
    # apt reads the signed text back; only trailing whitespace may differ
    original = [line.rstrip() for line in release.read_text().splitlines()]
    assert [line.rstrip() for line in recovered.read_text().splitlines()] == original


def test_deb_s3_release_gpg(kms: Kms, release: Path) -> None:
    """deb-s3: gpg -a --default-key=K --digest-algo SHA256 -b FILE"""
    calls = kms.sign(
        "-a", f"--default-key={KEY_ARN}", "--digest-algo", "SHA256", "-b", str(release)
    )  # fmt: skip

    release_gpg = Path(f"{release}.asc")
    assert release_gpg.read_text().startswith("-----BEGIN PGP SIGNATURE-----\n")
    assert (
        option(sign_call(calls), "--signing-algorithm") == "RSASSA_PKCS1_V1_5_SHA_256"
    )
    assert kms.verified(str(release_gpg), str(release))


RPMSIGN_COMMON = ["--no-verbose", "--no-armor", "--no-secmem-warning"]


@pytest.mark.parametrize(
    "before, after, algorithm",
    [
        # rpm 4.14 and 4.16 (Rocky 8, 9): FILE is a plain argument
        ([], [], "RSASSA_PKCS1_V1_5_SHA_512"),
        (["--digest-algo", "sha256"], [], "RSASSA_PKCS1_V1_5_SHA_256"),
        # rpm 4.19 (Rocky 10): --digest-algo=A and FILE after --
        ([], ["--"], "RSASSA_PKCS1_V1_5_SHA_512"),
        (["--digest-algo=sha256"], ["--"], "RSASSA_PKCS1_V1_5_SHA_256"),
        (["--digest-algo=sha512"], ["--"], "RSASSA_PKCS1_V1_5_SHA_512"),
    ],
)
def test_rpmsign_detached_signature(
    kms: Kms, tmp_path: Path, before: List[str], after: List[str], algorithm: str
) -> None:
    """rpmsign: gpg --no-armor [--digest-algo A] -u K -sbo OUT [--] FILE"""
    data = tmp_path / "header-and-payload"
    data.write_bytes(os.urandom(3 << 20))  # more than one 1 MiB chunk
    out = tmp_path / "out.sig"

    calls = kms.sign(
        *RPMSIGN_COMMON, *before, "-u", KEY_ARN, "-sbo", str(out), *after, str(data)
    )

    call = sign_call(calls)
    assert not out.read_bytes().startswith(b"-----BEGIN")
    assert option(call, "--signing-algorithm") == algorithm
    assert option(call, "--key-id") == KEY_ARN
    assert option(call, "--region") == "us-east-2"
    # KMS is sent the digest, never the data
    assert call["message_size"] == (32 if algorithm.endswith("256") else 64)
    assert kms.verified(str(out), str(data))


def test_rpmsign_data_on_stdin(kms: Kms, tmp_path: Path) -> None:
    """rpmsign without a plaintext file: gpg --no-armor -u K -sbo OUT < data"""
    data = tmp_path / "header"
    data.write_bytes(os.urandom(4096))
    out = tmp_path / "out.sig"

    kms.sign(*RPMSIGN_COMMON, "-u", KEY_ARN, "-sbo", str(out), stdin=data.read_bytes())

    assert kms.verified(str(out), str(data))


def test_signature_does_not_verify_for_changed_data(kms: Kms, release: Path) -> None:
    kms.sign("-a", "--digest-algo", "SHA256", "-b", str(release))
    release.write_bytes(release.read_bytes() + b"Extra: line\n")

    assert not kms.verified(f"{release}.asc", str(release))


def test_refuses_a_kms_key_that_is_not_the_public_key(
    kms: Kms, release: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    other = Kms(tmp_path_factory.mktemp("other-kms"))
    kms.log.write_text("")

    result = kms.run("-a", "-b", str(release), KMS_PUBLIC_KEY=str(other.public_key))

    assert result.returncode != 0
    assert "is not the key in" in result.stderr.decode()
    assert not Path(f"{release}.asc").exists()
    assert all(call["args"][:2] != ["kms", "sign"] for call in kms.calls())  # type: ignore[index]


@pytest.mark.parametrize("variable", ["KMS_KEY_ID", "KMS_PUBLIC_KEY"])
def test_requires_environment(kms: Kms, release: Path, variable: str) -> None:
    result = kms.run("-a", "-b", str(release), **{variable: None})

    assert result.returncode != 0
    assert f"{variable} is not set" in result.stderr.decode()


@pytest.mark.parametrize(
    "args, message",
    [
        (["--digest-algo", "SHA1", "-b"], "unsupported digest SHA1"),
        (["-s"], "only detached (-b) and cleartext (--clearsign)"),
        (["-e"], "unsupported option -e"),
    ],
)
def test_rejects_what_it_cannot_do(
    kms: Kms, release: Path, args: List[str], message: str
) -> None:
    result = kms.run(*args, str(release))

    assert result.returncode != 0
    assert message in result.stderr.decode()
    assert not Path(f"{release}.asc").exists()
    assert not Path(f"{release}.sig").exists()


def test_reports_why_kms_failed(kms: Kms, release: Path) -> None:
    result = kms.run(
        "-a", "-b", str(release), FAKE_KMS_ERROR="AccessDeniedException: not allowed"
    )

    assert result.returncode != 0
    assert (
        "aws kms get-public-key failed: AccessDeniedException" in result.stderr.decode()
    )
    assert not Path(f"{release}.asc").exists()


def test_real_rpmsign(kms: Kms, tmp_path: Path) -> None:
    """rpmsign --addsign with kms-gpg as %__gpg, checked by rpm with the public key."""
    need("rpmsign", "rpmbuild", "rpm")
    spec = tmp_path / "kms-gpg-test.spec"
    spec.write_text(
        "Name: kms-gpg-test\nVersion: 1\nRelease: 1\nSummary: kms-gpg test package\n"
        "License: MIT\nBuildArch: noarch\n%description\nkms-gpg test package\n%files\n"
    )
    top = tmp_path / "rpmbuild"
    built = subprocess.run(
        ["rpmbuild", "-bb", "--define", f"_topdir {top}", str(spec)],
        capture_output=True,
    )
    assert built.returncode == 0, built.stderr.decode()
    (package,) = top.glob("RPMS/noarch/*.rpm")
    wrapper = tmp_path / "kms-gpg"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m kms_gpg "$@"\n')
    wrapper.chmod(0o755)
    db = tmp_path / "rpmdb"
    rpm = ["rpm", "--dbpath", str(db)]

    signed = subprocess.run(
        ["rpmsign", "--define", f"__gpg {wrapper}", "--define", f"_gpg_name {KEY_ARN}",
         "--addsign", str(package)],
        env=kms.env(),
        capture_output=True,
    )  # fmt: skip
    unknown_key = subprocess.run([*rpm, "-K", str(package)], capture_output=True)
    imported = subprocess.run(
        [*rpm, "--import", str(kms.public_key)], capture_output=True
    )
    checked = subprocess.run([*rpm, "-Kv", str(package)], capture_output=True)

    assert signed.returncode == 0, signed.stderr.decode()
    assert unknown_key.returncode != 0
    assert imported.returncode == 0, imported.stderr.decode()
    assert checked.returncode == 0, checked.stdout.decode() + checked.stderr.decode()
    # rpm prints the short key id, the last 8 hex digits of the fingerprint
    assert (
        f"key id {kms.fingerprint[-8:]}: ok".lower() in checked.stdout.decode().lower()
    )
