# kms-gpg

OpenPGP signing with an RSA key that never leaves AWS KMS.

`kms-gpg` stands in for `gpg` where packages are signed. It hashes the file
locally, asks KMS to sign the digest, and writes an ordinary OpenPGP v4
signature that `gpgv`, `sqv`, `apt` and `rpm` verify with the public key.

It handles the calls that `deb-s3 --sign` and `rpmsign` make:

```text
deb-s3   gpg -a [--default-key=K] --digest-algo SHA256 -s --clearsign FILE   -> FILE.asc (InRelease)
         gpg -a [--default-key=K] --digest-algo SHA256 -b FILE               -> FILE.asc (Release.gpg)
rpmsign  gpg --no-armor [-u K] [--digest-algo A] -sbo OUT [--] [FILE]        -> OUT (stdin if no FILE)
```

The key named by `-u` or `--default-key` is ignored: the key is always `KMS_KEY_ID`.
Supported digests are SHA256 and SHA512 (the default).

## Requirements

- Python 3.9 or later. The package has no Python dependencies.
- The `aws` CLI and `openssl` on `PATH`.
- AWS credentials that allow `kms:GetPublicKey` and `kms:Sign` on the key.

## Environment

| Variable | Meaning |
| --- | --- |
| `KMS_KEY_ID` | ARN, id or alias of the RSA `SIGN_VERIFY` KMS key. Prefer the ARN: it carries the region. |
| `KMS_PUBLIC_KEY` | OpenPGP public key file of that key, the one users install. Signing is refused when the KMS key is not this key, because every user would reject the signature. Not needed for `--kms-cert`. |

## Install

Install with uv from this repository, pinned by a full commit SHA:

```bash
uv tool install 'kms-gpg @ git+https://github.com/redis-developer/redis-oss-release-automation.git@<full-commit-sha>#subdirectory=packages/kms-gpg'
```

This puts the `kms-gpg` command on `PATH`. `python -m kms_gpg` runs the same code.

The package builds with `uv_build`, the backend that uv ships in its own binary.
With a uv version inside the range in `pyproject.toml` (`[build-system] requires`),
the install downloads nothing from PyPI: the commit SHA and the uv version are the
only things to pin. So install uv at a fixed version in the workflow, and raise the
range here when that version moves past it.

A uv outside the range, or `pip install`, still works, but downloads `uv_build`
from PyPI to build the package.

## Use with deb-s3

`deb-s3 --sign` runs `gpg`, so put a `gpg` that is `kms-gpg` first on `PATH`:

```bash
shim=$(mktemp -d)
ln -s "$(command -v kms-gpg)" "$shim/gpg"
PATH="$shim:$PATH" deb-s3 upload --sign="$KMS_KEY_ID" ...
```

## Use with rpmsign

`rpmsign` runs the `%__gpg` macro to sign:

```bash
rpmsign --define "__gpg $(command -v kms-gpg)" --define "_gpg_name $KMS_KEY_ID" --addsign *.rpm
```

## Create the public key

Run once when the KMS key is created. It writes the OpenPGP public key
(certificate) of the KMS key, self-signed through KMS:

```bash
KMS_KEY_ID=arn:aws:kms:... kms-gpg --kms-cert --uid "Name <mail@example.com>" --output key.asc
```

The fingerprint depends on the creation time. Pass `--created <unix time>` to
write the same key again later.

## Tests

From the repository root:

```bash
uv run --all-extras pytest packages/kms-gpg/tests
```

The tests replace KMS with a fake `aws` that signs with a throwaway key, call
`kms-gpg` the way `deb-s3` and `rpmsign` do, and check the signatures with
`gpgv`. They need `openssl`, `gpg` and `gpgv`. One test signs a package with the
real `rpmsign`; it is skipped when `rpmsign` and `rpmbuild` are not installed.
