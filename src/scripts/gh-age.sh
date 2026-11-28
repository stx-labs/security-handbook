#!/bin/sh
# gh-age: a drop-in `gh` wrapper that keeps gh's expiring OAuth refresh token
# encrypted with age to a YubiKey, and hands the real gh a short-lived access
# token through GH_TOKEN. Login uses GitHub's device flow without writing a
# plaintext refresh token to disk.
#
#   gh age-login [--scopes scope1,scope2]     log in and store the refresh token
#   gh age-logout                              delete the stored tokens
#   gh <anything else>                         run gh with a valid token
#
# Files:
#   $GH_AGE_DIR (default ~/.config/gh-age)
#     identity     age-plugin-fido2prf identity (requires the matching key)
#     key.age      a per-login age key, encrypted to the identity
#     refresh.age  the refresh token, encrypted to the per-login key
#   $HOME/.gh-age-runtime/<configuration hash> (private, persists until logout)
#     cache        the access token and its expiry
#     lock
#
# The FIDO2 identity is symmetric: encrypting to it needs the YubiKey just like
# decrypting. The per-login key is what lets a refresh save the rotated token
# with the same verification that read the old one. Its recipient is never
# stored: it is derived from the unwrapped key, so there is no plaintext
# recipient on disk to swap for someone else's.
#
# Needs: the real gh (2.103.0+), age (with age-keygen), age-plugin-fido2prf,
# curl, jq, flock.
# Set GH_REAL to the real gh binary, or it is looked up on PATH.
set -eu

# A name that arrives exported from the caller's environment stays exported
# when assigned, which would hand its new value to every child process.
unset key cached access tok token resp old_refresh new_refresh device_code user_code code_response
# Only the token this wrapper manages reaches gh, never one from the environment.
unset GH_TOKEN GITHUB_TOKEN

CONF="${GH_AGE_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/gh-age}"

# jq filters for the fields of GitHub's responses.
nonempty='select(type == "string" and length > 0)'
positive='select(type == "number" and floor == . and . > 0)'

# gh's own OAuth app credentials. They are public, embedded in gh's source
# (internal/authflow/flow.go), and needed for the refresh grant.
CLIENT_ID=178c6fc778ccc68e1d6a
CLIENT_SECRET=34ddeff2b558a23d38fba8a6de74f086ede1cc0b

umask 077
die() { echo "gh-age: $*" >&2; exit 1; }

# Use a stable private directory under the user's home, never a shared /tmp
# name. Reject existing directories that another user could replace or access.
dir_info() {
  if [ "$(uname -s)" = Darwin ]; then
    stat -f '%u %Lp' "$1"
  else
    stat -c '%u %a' "$1"
  fi
}
uid=$(id -u)
[ -d "$HOME" ] && [ ! -L "$HOME" ] || die "HOME must be a real directory"
home_info=$(dir_info "$HOME") || die "cannot inspect HOME"
home_owner=${home_info%% *}
home_mode=${home_info#* }
[ "$home_owner" = "$uid" ] || die "HOME must be owned by the current user"
case "$home_mode" in *[!0-7]*|'') die "cannot inspect HOME permissions";; esac
[ $((0$home_mode & 022)) -eq 0 ] || die "HOME must not be writable by other users"
STATE="$HOME/.gh-age-runtime"
mkdir -p -m 700 "$STATE" || die "cannot create $STATE"
[ -d "$STATE" ] && [ ! -L "$STATE" ] || die "unsafe runtime directory: $STATE"
state_info=$(dir_info "$STATE") || die "cannot inspect $STATE"
state_owner=${state_info%% *}
state_mode=${state_info#* }
[ "$state_owner" = "$uid" ] && [ "$state_mode" = 700 ] || die "$STATE must be owned by you with mode 700"

# Resolve aliases of the same configuration to one cache and one lock. Never
# reuse a cached token from a different configuration or account. env runs the
# pwd program: the builtin of macOS sh keeps the case and volume prefix it was
# given, so two spellings of one directory would get two caches.
mkdir -p "$CONF" || die "cannot create configuration directory: $CONF"
CONF=$(CDPATH= cd -P "$CONF" && env pwd -P) || die "cannot resolve configuration directory"
IDENTITY="$CONF/identity"
KEY="$CONF/key.age"
REFRESH="$CONF/refresh.age"
if command -v sha256sum >/dev/null 2>&1; then
  conf_hash=$(printf '%s' "$CONF" | sha256sum)
else
  conf_hash=$(printf '%s' "$CONF" | shasum -a 256)
fi
conf_hash=${conf_hash%% *}
STATE="$STATE/$conf_hash"
mkdir -p -m 700 "$STATE" || die "cannot create runtime directory: $STATE"
[ -d "$STATE" ] && [ ! -L "$STATE" ] || die "unsafe runtime directory: $STATE"
state_info=$(dir_info "$STATE") || die "cannot inspect $STATE"
state_owner=${state_info%% *}
state_mode=${state_info#* }
[ "$state_owner" = "$uid" ] && [ "$state_mode" = 700 ] || die "$STATE must be owned by you with mode 700"

# Find the real gh: GH_REAL if set, else the first gh on PATH that isn't us.
: "${GH_REAL:=}"
if [ -z "$GH_REAL" ]; then
  old_ifs=$IFS; IFS=:; set -f # split PATH on colons only, without globbing
  for d in $PATH; do
    [ -n "$d" ] || d=. # an empty entry is the current directory
    if [ -f "$d/gh" ] && [ -x "$d/gh" ] && ! [ "$d/gh" -ef "$0" ]; then
      GH_REAL="$d/gh"; break
    fi
  done
  set +f; IFS=$old_ifs
  [ -n "$GH_REAL" ] || die "cannot find the real gh on PATH; set GH_REAL"
fi

# Keep native login and logout from being run by accident: they would bypass
# the YubiKey-protected token. gh accepts flags, with their values, before and
# between the command words (gh -h github.com auth login), so find the command
# as gh would, not by position: an argument that follows a flag may be that
# flag's value. This cannot see through gh aliases; it is a guard, not a barrier.
cmd='' after_flag=0
for arg in "$@"; do
  case "$arg" in
    --) [ "$after_flag" -eq 1 ] || break ;; # after a flag, it may be its value
    -*) after_flag=1; continue ;;
    *)
      if [ "$cmd" = auth ]; then
        case "$arg" in
          login) die "use 'gh age-login' instead of 'gh auth login'" ;;
          logout) die "use 'gh age-logout' instead of 'gh auth logout'" ;;
        esac
        [ "$after_flag" -eq 1 ] || break # another auth subcommand
      elif [ "$arg" = auth ]; then
        cmd=auth
      elif [ "$after_flag" -eq 0 ]; then
        break # some other command
      fi
      ;;
  esac
  after_flag=0
done

# Commands that need no token: don't make the YubiKey blink for tab completion.
# -h and --help only on their own: followed by more, -h can be an option.
case "${1:-}" in
  "" | help | --version | version | completion | __complete | __completeNoDesc)
    exec "$GH_REAL" "$@" ;;
  -h | --help) [ "$#" -gt 1 ] || exec "$GH_REAL" "$@" ;;
esac

# The cache is one file replaced atomically, the expiry on its first line and
# the access token on its second, so a reader always sees a matching pair.
# access and expires_at are what older versions left behind.
clear_cache() { rm -f "$STATE/cache" "$STATE/cache.tmp" "$STATE/access" "$STATE/expires_at"; }
write_cache() { # $1: expiry in epoch seconds; access token line on stdin
  { printf '%s\n' "$1"; cat; } >"$STATE/cache.tmp" && mv "$STATE/cache.tmp" "$STATE/cache"
}
forget_login() { rm -f "$REFRESH" "$REFRESH.tmp" "$KEY" "$KEY.tmp"; clear_cache; }
can_refresh() { [ -f "$REFRESH" ] && [ -f "$KEY" ] && [ -t 0 ] && [ -t 2 ]; }

# Only a FIDO2 identity ties the stored tokens to the YubiKey: a native age key
# in this file would read and write them with no verification at all.
check_identity() {
  [ -s "$IDENTITY" ] || die "missing $IDENTITY (age-plugin-fido2prf identity)"
  found=0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      '' | '#'*) ;;
      AGE-PLUGIN-FIDO2PRF-1*) found=1 ;;
      *) found=0; break ;;
    esac
  done <"$IDENTITY"
  [ "$found" -eq 1 ] || die "$IDENTITY is not an age-plugin-fido2prf identity"
}

# Print the cached access token if it is valid for at least five more minutes.
cached_token() {
  [ -r "$STATE/cache" ] || return 1
  { IFS= read -r expires_at && IFS= read -r cached; } 2>/dev/null <"$STATE/cache" || return 1
  [ -n "$cached" ] && [ "$expires_at" -gt $(($(date +%s) + 300)) ] 2>/dev/null || return 1
  printf '%s\n' "$cached"
}

# --help needs no token, but it can also be an option's value (gh pr create
# --title --help), and telling the two apart takes gh's own flag tables. Don't
# guess: pass the cached token if there is one, and never ask for the YubiKey.
# -h is help too, except where gh uses it for --hostname, --host or --homepage,
# so it only goes without a token when a refresh could not happen anyway.
tokenless=0
case "${1:-}" in
  age-login | age-logout) ;; # ours: they report their own usage
  *)
    for arg in "$@"; do
      case "$arg" in
        --) break ;;
        --help) tokenless=1 ;;
        -h) can_refresh || tokenless=1 ;;
      esac
    done
    ;;
esac
if [ "$tokenless" -eq 1 ]; then
  if token=$(cached_token); then
    export GH_TOKEN="$token"
  elif [ -f "$REFRESH" ]; then
    echo "gh-age: token expired; running gh without one. To refresh it, run 'gh api user' in a terminal" >&2
  fi
  exec "$GH_REAL" "$@"
fi

# Serialise token work: GitHub rotates the refresh token on every use, so two
# concurrent refreshes would burn it.
exec 9>"$STATE/lock"
flock 9

save_refresh() { # $1: recipient of the per-login key; token on stdin. No YubiKey needed.
  rm -f "$REFRESH.tmp"
  age -e -r "$1" -o "$REFRESH.tmp" && mv "$REFRESH.tmp" "$REFRESH"
}

access_token() {
  if cached_token; then return; fi

  [ -f "$REFRESH" ] || die "no stored refresh token; run: gh age-login"
  [ -f "$KEY" ] || die "the stored refresh token was saved by an older gh-age; run: gh age-login"
  [ -t 0 ] && [ -t 2 ] || die "token expired; run 'gh api user' in a terminal"
  check_identity
  echo "gh-age: refreshing GitHub token (YubiKey PIN/touch may be needed)" >&2

  # Do not contact GitHub if decryption fails. Keep secrets off the command line.
  key=$(age -d -i "$IDENTITY" "$KEY") || die "could not decrypt the login key; check the YubiKey, or run: gh age-login"
  recipient=$(printf '%s\n' "$key" | age-keygen -y) && [ -n "$recipient" ] || die "could not read the login key; run: gh age-login"
  old_refresh=$(printf '%s\n' "$key" | age -d -i - "$REFRESH") || die "could not decrypt refresh token; run: gh age-login"
  unset key
  now=$(date +%s)
  # -q, first: a ~/.curlrc could otherwise trace the request, token included.
  resp=$(printf '%s' "$old_refresh" | curl -q -fsS https://github.com/login/oauth/access_token \
      -H 'Accept: application/json' \
      -d grant_type=refresh_token \
      -d client_id="$CLIENT_ID" \
      -d client_secret="$CLIENT_SECRET" \
      --data-urlencode 'refresh_token@-') ||
    die "refresh request failed; try again, and if it keeps failing run: gh age-login"
  unset old_refresh

  # GitHub reports errors as HTTP 200 with an "error" field and no tokens.
  # Never print the response itself: it may hold tokens.
  if ! printf '%s' "$resp" | jq -e '.access_token // .refresh_token' >/dev/null 2>&1; then
    die "refresh failed: $(printf '%s' "$resp" | jq -r 'try (.error_description // .error) // "unexpected response"' 2>/dev/null)
gh-age: if the refresh token was revoked or expired, run: gh age-login"
  fi

  # Save the rotated refresh token first: the old one is now dead. set -e must
  # not end the script inside forget_login, before it says what to do.
  if ! new_refresh=$(printf '%s' "$resp" | jq -er ".refresh_token | $nonempty"); then
    forget_login || :
    die "refresh response did not contain a new refresh token; run: gh age-login"
  fi
  if ! printf '%s\n' "$new_refresh" | save_refresh "$recipient"; then
    forget_login || :
    die "could not save the rotated refresh token; run: gh age-login"
  fi
  unset new_refresh

  if ! { access=$(printf '%s' "$resp" | jq -er ".access_token | $nonempty") &&
    expires_in=$(printf '%s' "$resp" | jq -er ".expires_in | $positive"); }; then
    die "refresh response had no usable access token; run the command again"
  fi
  unset resp
  printf '%s\n' "$access" | write_cache $((now + expires_in)) || die "could not cache the access token"
  printf '%s\n' "$access"
}

case "${1:-}" in
  age-login)
    shift
    check_identity
    scopes='repo read:org gist offline_access'
    if [ "$#" -gt 0 ]; then
      [ "$#" -eq 2 ] && [ "$1" = --scopes ] || die "usage: gh age-login [--scopes scope1,scope2]"
      case "$2" in *[!a-zA-Z0-9_:,.-]*|'') die "invalid scopes";; esac
      scopes="$scopes $(printf '%s' "$2" | tr ',' ' ')"
    fi
    # Wrap a fresh key before GitHub issues anything: no YubiKey, no login.
    command -v age-keygen >/dev/null 2>&1 || die "age-keygen not found; it is installed with age"
    key=$(age-keygen 2>/dev/null) || die "could not generate a login key"
    recipient=$(printf '%s\n' "$key" | age-keygen -y) && [ -n "$recipient" ] || die "could not generate a login key"
    echo "gh-age: verify with your YubiKey (PIN/touch) to protect this login" >&2
    rm -f "$KEY.tmp"
    printf '%s\n' "$key" | age -e -i "$IDENTITY" -o "$KEY.tmp" || die "could not encrypt the login key"
    unset key
    code_response=$(curl -q -fsS https://github.com/login/device/code \
      -H 'Accept: application/json' -d "client_id=$CLIENT_ID" \
      --data-urlencode "scope=$scopes") || die "could not start GitHub device authorization"
    device_code=$(printf '%s' "$code_response" | jq -er ".device_code | $nonempty") || die "invalid device authorization response"
    user_code=$(printf '%s' "$code_response" | jq -er ".user_code | $nonempty") || die "invalid device authorization response"
    interval=$(printf '%s' "$code_response" | jq -er ".interval | $positive") || die "invalid device polling interval"
    lifetime=$(printf '%s' "$code_response" | jq -er ".expires_in | $positive") || die "invalid device code expiry"
    deadline=$(($(date +%s) + lifetime))
    unset code_response
    echo "gh-age: open https://github.com/login/device and enter code $user_code" >&2
    echo "gh-age: waiting for authorization..." >&2
    while :; do
      [ "$(date +%s)" -lt "$deadline" ] || die "device authorization expired; run: gh age-login"
      sleep "$interval"
      resp=$(printf '%s' "$device_code" | curl -q -fsS https://github.com/login/oauth/access_token \
        -H 'Accept: application/json' -d "client_id=$CLIENT_ID" \
        -d 'grant_type=urn:ietf:params:oauth:grant-type:device_code' \
        --data-urlencode 'device_code@-') || die "device authorization request failed"
      error=$(printf '%s' "$resp" | jq -r '.error // empty') || die "invalid authorization response"
      case "$error" in
        authorization_pending) continue ;;
        slow_down) interval=$((interval + 5)); continue ;;
        '') break ;;
        *) die "device authorization failed: $error" ;;
      esac
    done
    unset device_code user_code
    tok=$(printf '%s' "$resp" | jq -er ".refresh_token | $nonempty") ||
      die "GitHub did not issue a refreshable token. Revoke GitHub CLI at https://github.com/settings/applications"
    access=$(printf '%s' "$resp" | jq -er ".access_token | $nonempty") || die "authorization response has no access token"
    expires_in=$(printf '%s' "$resp" | jq -er ".expires_in | $positive") || die "authorization response has no valid expiry"
    # Anchor the cached expiry before the token was issued.
    issued_before=$((deadline - lifetime))
    # Drop the previous login's access token before replacing its files: an
    # interruption must not leave it cached beside the new login.
    clear_cache
    if ! { printf '%s\n' "$tok" | save_refresh "$recipient" && mv "$KEY.tmp" "$KEY"; }; then
      die "could not store the refresh token; revoke GitHub CLI at https://github.com/settings/applications"
    fi
    unset tok resp
    printf '%s\n' "$access" | write_cache $((issued_before + expires_in)) || die "could not cache the access token"
    echo "gh-age: refresh token stored in $REFRESH; verifying..." >&2
    login=$(GH_TOKEN="$access" "$GH_REAL" api user --jq .login)
    unset access
    echo "gh-age: logged in as $login" >&2
    exit 0
    ;;
  age-logout)
    [ "$#" -eq 1 ] || die "usage: gh age-logout"
    forget_login
    echo "gh-age: local tokens deleted. To revoke them on GitHub, remove" >&2
    echo "gh-age: GitHub CLI at https://github.com/settings/applications" >&2
    exit 0
    ;;
esac

token=$(access_token)
exec 9>&- # release the lock so long-running gh commands don't block others
export GH_TOKEN="$token"
exec "$GH_REAL" "$@"
