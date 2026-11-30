# Using `gh` securely

GitHub CLI (`gh`) uses an OAuth credential to access GitHub on your behalf.
That credential can have broad permissions, including access to private
repositories and the ability to push code. A stolen long-lived credential will
be reused until revoked.

If you use `gh`, you MUST install the `gh-age` wrapper described below.

The wrapper is a small script installed as `gh` ahead of the real GitHub CLI in
your `PATH`. You continue to run `gh` commands as usual; the script obtains an
access token, passes it to the real CLI, and protects the longer-lived refresh
token with your YubiKey. Login and logout use `gh age-login` and `gh
age-logout`.

This setup makes a tradeoff between convenience and protection against
[credential theft](./threat_model.md):

1. At login, it creates a fresh encryption key and protects it with your
   YubiKey's FIDO2 credential, which takes your
   [FIDO PIN](./hardware_security_keys.md#set-a-fido-pin) and a touch. It then
   uses GitHub's device authorization flow to request an expiring access token
   and a refresh token, handles the response in memory, and encrypts the
   refresh token to that key.
2. The access token authorizes GitHub API calls. The wrapper stores it
   **unencrypted on disk** in a private per-user directory and supplies it to
   `gh` through `GH_TOKEN`. GitHub determines its lifetime (typically eight
   hours); the wrapper uses the expiry returned by GitHub.
3. When the access token is near expiry, the wrapper asks for your FIDO PIN and
   a touch once to unlock the login's encryption key. It decrypts the refresh
   token, exchanges it for a new token pair, and encrypts the rotated refresh
   token to the same key. Reading a stored refresh token always requires the
   YubiKey; saving a new one does not.

The YubiKey protects the refresh token at rest; it does **not** approve every
GitHub operation. A process with access to your account's files or environment
can steal and reuse the cached access token without the key until it expires or
is revoked. A persistent compromise can also wait for you to unlock the key or
capture credentials while they are in memory. That includes the login's
encryption key, which stays the same until your next `gh age-login`: once
captured, it decrypts later refresh tokens from disk without the YubiKey. The
directory's permissions protect against other local users, not processes
running as you.
[EDR](./work_devices.md#endpoint-detection-and-response-edr) helps detect
malware on the device.

## Setup

You need `gh`, your YubiKey plugged in, and [SSH keys](./ssh_keys.md)
configured for GitHub (`ssh -T git@github.com`). Your key must support the
FIDO2 `hmac-secret` extension, and its FIDO PIN must be set. These instructions
use a USB key.

### 1. Install dependencies

```sh
brew install age jq flock go libfido2 pkg-config
gh_age_build_dir=$(mktemp -d)
if (
  git clone --depth 1 --branch v0.2.4 \
    https://github.com/FiloSottile/typage.git "$gh_age_build_dir/typage" &&
  test "$(git -C "$gh_age_build_dir/typage" rev-parse HEAD)" = \
    31e8d9aee8ca5fc1d12d1121abdc120ea3dcc43a &&
  cd "$gh_age_build_dir/typage" &&
  CGO_CFLAGS="$(pkg-config --cflags libfido2)" \
  CGO_LDFLAGS="$(pkg-config --libs-only-L libfido2)" \
    go install -tags dynamic ./fido2prf/cmd/age-plugin-fido2prf
); then
  grep -qsxF 'export PATH="$HOME/go/bin:$PATH"' ~/.zshrc ||
    echo 'export PATH="$HOME/go/bin:$PATH"' >> ~/.zshrc
  export PATH="$HOME/go/bin:$PATH"
else
  echo 'Plugin installation failed.' >&2
fi
```

This builds [FiloSottile's FIDO2 plugin][fido2prf] from its GitHub `v0.2.4`
tag, checking the commit before installing. If cloning, verification, or the
build fails, stop and [contact security](./contacts.md). The build still
downloads Go dependencies according to the repository's `go.mod` and `go.sum`.
The plugin links against Homebrew's `libfido2`: if it stops starting after a
Homebrew upgrade, repeat this step.
The plugin is installed in Go's default binary directory.
If you have set `GOBIN` or `GOPATH`, add the corresponding binary directory to
`PATH` instead. Confirm that `age-plugin-fido2prf` is on your `PATH`.

### 2. Remove existing `gh` credentials

Run this **before** step 4 (the wrapper blocks `gh auth logout`):

```sh
gh auth logout
```

1. Revoke **GitHub CLI** at
   [github.com/settings/applications][github-applications]
   to invalidate all previously issued tokens across your machines.
2. Open **Keychain Access**, search for `gh:github.com`, and delete any
   remaining entries.
3. Remove any `export GH_TOKEN=$(gh auth token)` lines from your shell startup
   files or scripts.

### 3. Use SSH for Git pushes

`gh`'s HTTPS credential helper bypasses the wrapper. Configure Git to use SSH
for pushes to GitHub and Gists while leaving HTTPS fetch URLs unchanged:

```sh
git config --global --add url."git@github.com:".pushInsteadOf "https://github.com/"
git config --global --add url."git@gist.github.com:".pushInsteadOf "https://gist.github.com/"
git config --global --unset-all credential.https://github.com.helper || true
git config --global --unset-all credential.https://gist.github.com.helper || true
```

Other rewrite rules or a remote's explicit `pushurl` can override this setup.
In a repository with an HTTPS GitHub `origin`, check the effective URLs:

```sh
git remote get-url origin         # https://github.com/...
git remote get-url --push origin  # git@github.com:...
```

Confirm no GitHub-specific global credential helpers remain (this should print nothing):

```sh
git config --global --get-regexp 'credential.*github'
```

### 4. Install the `gh` wrapper

Download the [wrapper](./scripts/gh-age.sh) from this handbook, check it
against the pinned SHA-256, and install it:

```sh
gh_age_sha256=96d06212b47cbfc16619bfeb75525c16b61989a5d4fe579e6c420baf9322cef5
gh_age_script="$(mktemp -d)/gh-age.sh"
curl -fsSL -o "$gh_age_script" \
  https://security-handbook.stackslabs.com/scripts/gh-age.sh
if echo "$gh_age_sha256  $gh_age_script" | shasum -a 256 -c - &&
   mkdir -p ~/.local/bin &&
   install -m 755 "$gh_age_script" ~/.local/bin/gh
then
  grep -qsxF 'export PATH="$HOME/.local/bin:$PATH"' ~/.zshrc ||
    echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc
  source ~/.zshrc; rehash
  whence -a gh   # ~/.local/bin/gh should appear first
else
  echo 'Wrapper installation failed.' >&2
fi
```

If the download or the check fails, stop and [contact security](./contacts.md).
To install from a local checkout of this repository instead, set
`gh_age_script=src/scripts/gh-age.sh` and skip the `curl` command; the same
check applies.

The checksum identifies the wrapper as reviewed in this repository. It catches
a corrupted or outdated copy, and lets you audit an installed one later with
`shasum -a 256 ~/.local/bin/gh`. It does not protect against a compromised
handbook, which would also control these instructions.

> GUI apps, IDEs, and coding agents that don't read `~/.zshrc` should be
  pointed to `~/.local/bin/gh`.

### 5. Generate the FIDO2 identity

```sh
gh_age_dir="${GH_AGE_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/gh-age}"
mkdir -p "$gh_age_dir"
if [ -e "$gh_age_dir/identity" ]; then
  echo 'An identity already exists; it was left untouched.' >&2
elif (umask 077
  age-plugin-fido2prf -generate age-encryption.org > "$gh_age_dir/identity.tmp"
); then
  mv "$gh_age_dir/identity.tmp" "$gh_age_dir/identity"
else
  echo 'Identity generation failed.' >&2
fi
```

Insert only the intended YubiKey, then enter its FIDO PIN and touch it when
prompted. Check that the file begins with `AGE-PLUGIN-FIDO2PRF-1`; the wrapper
refuses any other kind of identity. The identity
is tied to that YubiKey; it does not work with your backup key. If generation
fails, run the block again. An existing identity is never overwritten: to
replace one, delete it first, then log in again.

### 6. Log in and verify

```sh
gh age-login
gh api user --jq .login   # prints your username
```

Verify with your FIDO PIN and touch when prompted; without the YubiKey, login
stops before GitHub issues a token. Then open the GitHub URL shown by `gh
age-login`, enter the one-time code and authorize the application.

Verify that searching **Keychain Access** for `gh:github.com` returns nothing.

## Day-to-day usage

- **Prompts:** When the access token expires, `gh` will prompt once for your
  [FIDO PIN](./hardware_security_keys.md#set-a-fido-pin) and a touch. Login
  prompts once too. Noninteractive use requires a valid cached access token.
- **Help:** A command with `--help` never prompts. If the access token has
  expired, it runs without one, so `--help` given as an option's value fails as
  unauthenticated: run `gh api user` in a terminal, then retry. `-h` works the
  same way when no refresh is possible (before login, or without a terminal);
  otherwise it may prompt, because `gh` also uses `-h` for other options.
- **Upgrading the wrapper:** Repeat step 4, then run `gh age-login`. A newer
  wrapper may not read tokens stored by an older one, and a new login also
  replaces the encryption key.
- **Scripts:** Call `gh` (or `gh auth token`) on demand. Do not export or cache
  tokens in environment variables or files.
- **Native login:** The wrapper refuses `gh auth login` and `gh auth logout`
  so that you don't run them out of habit. It is a reminder, not a barrier: a
  `gh` alias or the real binary still reaches them, so don't use either for
  that.
- **Logging out:** Run `gh age-logout` to delete local tokens, and revoke
  **GitHub CLI** at [github.com/settings/applications][github-applications] to invalidate them
  on GitHub.
- **Scope changes:** Run `gh age-login --scopes scope1,scope2` to authorize a
  new token with additional scopes. The wrapper requests `repo`, `read:org`,
  and `gist` by default. Native `gh auth refresh` does not update the stored
  refresh token.
- **Interrupted refresh:** If saving the rotated refresh token fails after
  GitHub has issued it, run `gh age-login` again.

[github-applications]: https://github.com/settings/applications
[fido2prf]: https://github.com/FiloSottile/typage#age-plugin-fido2prf
