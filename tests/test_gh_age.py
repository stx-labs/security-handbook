"""Exercise the wrapper without real GitHub credentials or a security key.

The `age` stub models the two layers the wrapper relies on: files encrypted to
the FIDO2 identity ("fido:...") and files encrypted to the per-login key
("to:<recipient>:..."). Every use of the FIDO2 identity is one verification on
a real YubiKey, and is counted in `touches`. Each stub records the environment
it was given in `env.log`.

Run with GH_AGE_TEST_SHELL=dash to check another POSIX shell.
"""
import hashlib
import os
import pty
import re
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "src/scripts/gh-age.sh"
GUIDE = ROOT / "src/gh_cli.md"
SHELL = os.environ.get("GH_AGE_TEST_SHELL", "sh")

AGE_STUB = r'''env >> "$TEST_ROOT/env.log"
mode=$1; shift
identity='' recipient='' out='' file=''
while [ $# -gt 0 ]; do
  case "$1" in
    -i) identity=$2; shift 2 ;;
    -r) recipient=$2; shift 2 ;;
    -o) out=$2; shift 2 ;;
    *) file=$1; shift ;;
  esac
done
# Using the FIDO2 identity file means a PIN and touch on the real key.
case "$identity" in
  '' | -) ;;
  *) [ "${FAIL_FIDO:-0}" = 0 ] || exit 1
     printf x >> "$TEST_ROOT/touches" ;;
esac
if [ "$mode" = -d ]; then
  if [ "$identity" = - ]; then
    grep -q '^AGE-SECRET-KEY-1TEST$' || exit 1
    prefix=to:age1test:
  else
    prefix=fido:
  fi
  case "$(head -n 1 "$file")" in
    "$prefix"*) sed "1s/^$prefix//" "$file" ;;
    *) exit 1 ;;
  esac
else
  if [ -n "$recipient" ]; then
    [ "${FAIL_SAVE:-0}" = 0 ] || exit 1
    printf 'to:%s:' "$recipient" > "$out"
  else
    printf 'fido:' > "$out"
  fi
  cat >> "$out"
fi'''

AGE_KEYGEN_STUB = r'''env >> "$TEST_ROOT/env.log"
if [ "${1:-}" = -y ]; then
  grep -q '^AGE-SECRET-KEY-1TEST$' || exit 1
  echo age1test
else
  printf '%s\n' '# public key: age1test' 'AGE-SECRET-KEY-1TEST'
fi'''

CURL_STUB = r'''env >> "$TEST_ROOT/env.log"
printf '%s\n' "$*" >> "$TEST_ROOT/curl.log"
[ "$1" = -q ] || { echo "curl must be told to ignore ~/.curlrc" >&2; exit 2; }
[ "${FAIL_CURL:-0}" = 0 ] || exit 22
case "$*" in
  *login/device/code*) printf '%s' '{"device_code":"secretcode","user_code":"TEST-CODE","interval":1,"expires_in":600}' ;;
  *device_code@-*) cat >/dev/null; printf '%s' '{"access_token":"loginaccess","refresh_token":"loginrefresh","expires_in":28800}' ;;
  *refresh_token@-*)
    cat > "$TEST_ROOT/sent_refresh"
    [ "${SLOW_REFRESH:-0}" = 0 ] || /bin/sleep 0.3
    if [ -n "${REFRESH_RESPONSE:-}" ]; then
      printf '%s' "$REFRESH_RESPONSE"
    else
      printf '%s' '{"access_token":"access123","refresh_token":"newrefresh","expires_in":28800}'
    fi ;;
  *) exit 1 ;;
esac'''

REAL_GH_STUB = r'''env | grep -v '^GH_TOKEN=' >> "$TEST_ROOT/env.log"
printf '%s\n' "$*" >> "$TEST_ROOT/gh.log"
printf '%s\n' "${GH_TOKEN:-no-token}"'''


class WrapperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.conf = self.home / ".config/gh-age"
        self.conf.mkdir(parents=True)
        (self.conf / "identity").write_text("# a comment\nAGE-PLUGIN-FIDO2PRF-1TEST\n")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.script("flock", "exit 0")
        self.script("sleep", "exit 0")
        self.script("age", AGE_STUB)
        self.script("age-keygen", AGE_KEYGEN_STUB)
        self.script("curl", CURL_STUB)
        self.script("real-gh", REAL_GH_STUB)
        self.env = dict(os.environ, HOME=str(self.home), GH_AGE_DIR=str(self.conf),
                        XDG_CONFIG_HOME=str(self.home / ".config"), GH_REAL=str(self.bin / "real-gh"),
                        PATH=str(self.bin) + ":" + os.environ["PATH"], TEST_ROOT=str(self.root))
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
            self.env.pop(name, None)
        self.runtime = self.home / ".gh-age-runtime"
        self.state = self.runtime / hashlib.sha256(os.fsencode(self.conf.resolve())).hexdigest()

    def script(self, name, source, directory=None):
        path = (directory or self.bin) / name
        path.write_text("#!/bin/sh\n" + source + "\n")
        path.chmod(0o755)

    def run_wrapper(self, *args, tty=False, cwd=None, **extra_env):
        """Run the wrapper. With tty=True, stdin and stderr are a terminal, as a refresh requires."""
        command = [SHELL, str(WRAPPER), *args]
        env = self.env | extra_env
        if not tty:
            return subprocess.run(command, env=env, cwd=cwd, text=True, capture_output=True,
                                  stdin=subprocess.DEVNULL)
        master, slave = pty.openpty()
        process = subprocess.Popen(command, env=env, cwd=cwd, text=True, stdin=slave,
                                   stdout=subprocess.PIPE, stderr=slave)
        os.close(slave)
        stderr = b""
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:  # Linux reports the closed terminal as EIO.
                break
            if not data:
                break
            stderr += data
        os.close(master)
        stdout, _ = process.communicate()
        return subprocess.CompletedProcess(command, process.returncode, stdout,
                                           stderr.decode().replace("\r\n", "\n"))

    def assert_fails(self, message, *args, **kwargs):
        result = self.run_wrapper(*args, **kwargs)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)

    def log(self, name):
        path = self.root / name
        return path.read_text() if path.exists() else ""

    def touches(self):
        return len(self.log("touches"))

    def refreshes(self):
        """Refresh requests sent to GitHub."""
        return self.log("curl.log").count("refresh_token@-")

    def expire_cache(self):
        cache = self.state / "cache"
        _, token = cache.read_text().splitlines()
        cache.write_text(f"1\n{token}\n")

    def login(self, **extra_env):
        result = self.run_wrapper("age-login", **extra_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def tokens(self, commands, **kwargs):
        """What gh was handed as its token by each command."""
        return {self.run_wrapper(*args, **kwargs).stdout.strip() for args in commands}

    def test_login_and_cache(self):
        result = self.login()
        self.assertIn("TEST-CODE", result.stderr)
        self.assertEqual(self.touches(), 1)
        self.assertTrue((self.conf / "key.age").read_text().startswith("fido:"))
        self.assertEqual((self.conf / "refresh.age").read_text(), "to:age1test:loginrefresh\n")
        self.assertFalse(list(self.conf.glob("*.tmp")))
        self.assertEqual(self.run_wrapper("api", "user").stdout.strip(), "loginaccess")
        self.assertEqual(self.touches(), 1)

    def test_login_needs_the_key_before_contacting_github(self):
        self.assert_fails("could not encrypt the login key", "age-login", FAIL_FIDO="1")
        self.assertEqual(self.log("curl.log"), "")
        self.assertFalse((self.conf / "key.age").exists())
        self.assertFalse((self.conf / "refresh.age").exists())

    def test_failed_relogin_drops_the_previous_cached_token(self):
        # A login cut short must not leave one account's token beside another's files.
        self.login()
        self.assert_fails("could not store the refresh token", "age-login", FAIL_SAVE="1")
        self.assert_fails("in a terminal", "api", "user")

    def test_a_missing_tool_is_named_before_contacting_github(self):
        # A refresh that cannot finish would use up the stored refresh token.
        if shutil.which("age-keygen", path="/usr/bin:/bin"):
            self.skipTest("age-keygen is installed in the system path")
        self.login()
        self.expire_cache()
        (self.root / "curl.log").unlink()
        (self.bin / "age-keygen").unlink()
        path = f"{self.bin}:/usr/bin:/bin"
        self.assert_fails("age-keygen not found", "api", "user", tty=True, PATH=path)
        self.assert_fails("age-keygen not found", "age-login", PATH=path)
        self.assertEqual(self.touches(), 1)
        self.assertEqual(self.log("curl.log"), "")

    def test_a_cached_token_needs_no_lock(self):
        # A login waiting in another terminal holds the lock for minutes.
        self.login()
        self.script("flock", "exit 1")
        self.assertEqual(self.run_wrapper("api", "user").stdout.strip(), "loginaccess")
        self.assert_fails("", "age-logout")
        self.assertTrue((self.conf / "refresh.age").exists())

    def test_login_names_the_remedy_if_the_old_cache_cannot_be_cleared(self):
        # GitHub has issued the tokens by then: say to revoke them.
        self.login()
        self.script("rm", 'case "$*" in */cache*) exit 1 ;; esac\nexec /bin/rm "$@"')
        self.assert_fails("revoke GitHub CLI", "age-login")

    def test_identity_must_be_a_fido2_identity(self):
        # A native age key would protect nothing: refuse it before any use.
        native = "AGE-SECRET-KEY-1TEST\n"
        (self.conf / "identity").write_text(native)
        self.assert_fails("not an age-plugin-fido2prf identity", "age-login")
        (self.conf / "identity").write_text("# no identity line\n")
        self.assert_fails("not an age-plugin-fido2prf identity", "age-login")
        self.assertEqual(self.log("curl.log"), "")
        (self.conf / "identity").write_text("AGE-PLUGIN-FIDO2PRF-1TEST\n")
        self.login()
        self.expire_cache()
        (self.conf / "identity").write_text("AGE-PLUGIN-FIDO2PRF-1TEST\n" + native)
        self.assert_fails("not an age-plugin-fido2prf identity", "api", "user", tty=True)
        # No refresh can happen, so -h is help and goes without a token.
        self.assertEqual(self.run_wrapper("pr", "list", "-h", tty=True).stdout.strip(), "no-token")
        self.assertEqual(self.touches(), 1)
        self.assertEqual(self.refreshes(), 0)

    def test_refresh_takes_one_verification(self):
        self.login()
        self.expire_cache()
        result = self.run_wrapper("api", "user", tty=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "access123")
        self.assertEqual(self.touches(), 2)  # one for the login, one for the refresh
        self.assertEqual(self.log("sent_refresh"), "loginrefresh")
        # The rotated token is encrypted to the recipient of the unwrapped key.
        self.assertEqual((self.conf / "refresh.age").read_text(), "to:age1test:newrefresh\n")
        self.assertEqual(self.run_wrapper("api", "user").stdout.strip(), "access123")
        self.assertEqual(self.touches(), 2)

    def test_refresh_failures(self):
        self.login()
        self.expire_cache()
        # Without the key, nothing is sent to GitHub and the stored token survives.
        self.assert_fails("could not decrypt the login key; check the YubiKey",
                          "api", "user", tty=True, FAIL_FIDO="1")
        self.assertEqual(self.refreshes(), 0)
        self.assertTrue((self.conf / "refresh.age").exists())
        # A refresh token that does not match the key (tampering, or a login cut
        # short between its two files) is not sent either, and names the remedy.
        (self.conf / "refresh.age").write_text("to:age1attacker:loginrefresh\n")
        self.assert_fails("could not decrypt refresh token; run: gh age-login",
                          "api", "user", tty=True)
        self.assertEqual(self.refreshes(), 0)
        (self.conf / "refresh.age").write_text("to:age1test:loginrefresh\n")
        # A request that never reached GitHub, or that GitHub refused, keeps the login.
        self.assert_fails("refresh request failed", "api", "user", tty=True, FAIL_CURL="1")
        self.assert_fails("refresh failed: The token is bad", "api", "user", tty=True,
                          REFRESH_RESPONSE='{"error":"bad_refresh_token","error_description":"The token is bad"}')
        # A response that makes no sense is not echoed: it may hold tokens.
        result = self.run_wrapper("api", "user", tty=True, REFRESH_RESPONSE='{"token":"leaked"}')
        self.assertIn("refresh failed: unexpected response", result.stderr)
        self.assertNotIn("leaked", result.stderr + result.stdout)
        self.assertEqual((self.conf / "refresh.age").read_text(), "to:age1test:loginrefresh\n")
        # If the rotated token cannot be saved, the remedy is named even when
        # removing the dead one fails too.
        self.script("rm", '[ "${FAIL_RM:-0}" = 0 ] || exit 1\nexec /bin/rm "$@"')
        self.assert_fails("could not save the rotated refresh token; run: gh age-login",
                          "api", "user", tty=True, FAIL_SAVE="1", FAIL_RM="1")
        self.assert_fails("gh age-login", "api", "user", tty=True, FAIL_SAVE="1")
        self.assertFalse((self.conf / "refresh.age").exists())

    def test_refresh_rejects_an_unusable_access_token(self):
        # The rotated refresh token is kept; nothing unusable is cached or passed on.
        responses = ('{"access_token":"","refresh_token":"newrefresh","expires_in":28800}',
                     '{"access_token":"access123","refresh_token":"newrefresh","expires_in":0}',
                     '{"access_token":"access123","refresh_token":"newrefresh","expires_in":"1+1"}',
                     '{"access_token":"access123","refresh_token":"newrefresh","expires_in":1e300}',
                     '{"refresh_token":"newrefresh"}')
        self.login()
        self.expire_cache()
        for response in responses:
            with self.subTest(response=response):
                (self.conf / "refresh.age").write_text("to:age1test:loginrefresh\n")
                self.assert_fails("no usable access token", "api", "user", tty=True,
                                  REFRESH_RESPONSE=response)
                self.assertEqual((self.conf / "refresh.age").read_text(), "to:age1test:newrefresh\n")
                self.assert_fails("in a terminal", "api", "user")
        self.assertEqual(self.log("gh.log").count("api user"), 1)  # the login's own check
        # A whole number written with a decimal point is still a whole number.
        decimal = '{"access_token":"access123","refresh_token":"newrefresh","expires_in":28800.0}'
        result = self.run_wrapper("api", "user", tty=True, REFRESH_RESPONSE=decimal)
        self.assertEqual(result.stdout.strip(), "access123", result.stderr)
        self.assertEqual((self.state / "cache").read_text().splitlines()[1], "access123")

    @unittest.skipUnless(shutil.which("flock"), "needs flock")
    def test_concurrent_refreshes_send_one_request(self):
        # GitHub rotates the refresh token on every use: a second request would burn it.
        self.login()
        self.expire_cache()
        (self.bin / "flock").unlink()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(
                lambda _: self.run_wrapper("api", "user", tty=True, SLOW_REFRESH="1"), range(4)))
        self.assertEqual([result.stdout.strip() for result in results], ["access123"] * 4)
        self.assertEqual(self.refreshes(), 1)
        self.assertEqual(self.touches(), 2)

    def test_secrets_stay_out_of_child_environments(self):
        # A name the caller exported stays exported when a shell assigns it.
        # Export every variable the wrapper assigns, so one it forgets to unset shows up.
        names = set(re.findall(r"^\s*([a-z_]+)=|read -r ([a-z_]+)", WRAPPER.read_text(), re.MULTILINE))
        names = {name for pair in names for name in pair if name}
        self.assertLessEqual({"key", "resp", "cached", "old_refresh"}, names)
        inherited = dict.fromkeys(names, "inherited")
        self.script("jq", f'env >> "$TEST_ROOT/env.log"\nexec "{shutil.which("jq")}" "$@"')
        self.login(**inherited)
        self.expire_cache()
        for tty in (True, False):  # a refresh, then the cached token
            result = self.run_wrapper("api", "user", tty=tty, **inherited)
            self.assertEqual(result.stdout.strip(), "access123", result.stderr)
        environments = self.log("env.log")
        self.assertIn("TEST_ROOT=", environments)
        for secret in ("AGE-SECRET-KEY-1TEST", "secretcode", "TEST-CODE", "loginaccess",
                       "loginrefresh", "newrefresh", "access123"):
            self.assertNotIn(secret, environments)

    def test_real_gh_is_found_on_path_without_globbing_or_the_current_directory(self):
        real = self.root / "real"
        trap = self.root / "trap/sub"
        real.mkdir()
        trap.mkdir(parents=True)
        self.script("gh", "echo real", real)
        self.script("gh", "echo trap", trap)
        # A pattern that matches the trap, then an empty entry, with the trap as current directory.
        path = f"{self.root}/trap/*::{real}:{self.env['PATH']}"
        result = self.run_wrapper("--version", cwd=trap, GH_REAL="", PATH=path)
        self.assertEqual(result.stdout.strip(), "real")

    def test_refresh_needs_a_terminal(self):
        self.login()
        self.expire_cache()
        self.assert_fails("in a terminal", "api", "user")
        self.assertEqual(self.touches(), 1)
        self.assertEqual(self.refreshes(), 0)

    def test_token_from_older_wrapper_needs_login(self):
        (self.conf / "refresh.age").write_text("fido:oldrefresh\n")
        self.assert_fails("older gh-age", "api", "user", tty=True)
        result = self.run_wrapper("pr", "--help")
        self.assertEqual(result.stdout.strip(), "no-token")
        self.assertIn("Run: gh age-login", result.stderr)
        self.assertEqual(self.touches(), 0)

    def test_runtime_permissions_and_symlink(self):
        self.runtime.mkdir(mode=0o755)
        self.runtime.chmod(0o755)
        self.assert_fails("mode 700", "api", "user")
        self.runtime.rmdir()
        self.runtime.symlink_to(self.root, target_is_directory=True)
        self.assert_fails("unsafe runtime", "api", "user")

    def test_configuration_caches_are_isolated(self):
        self.login()
        other = self.home / "other"
        other.mkdir()
        result = self.run_wrapper("api", "user", GH_AGE_DIR=str(other))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no stored refresh token", result.stderr)
        self.assertNotIn("loginaccess", result.stdout)
        alias = self.home / "alias"
        alias.symlink_to(self.conf, target_is_directory=True)
        result = self.run_wrapper("api", "user", GH_AGE_DIR=str(alias))
        self.assertEqual(result.stdout.strip(), "loginaccess")
        upper = Path(str(self.conf).upper())
        if upper.exists():  # a case-insensitive volume, as on macOS
            result = self.run_wrapper("api", "user", GH_AGE_DIR=str(upper))
            self.assertEqual(result.stdout.strip(), "loginaccess")

    def test_logout_removes_token_files(self):
        self.login()
        # Staged files, and the cache files of older versions.
        staged = (self.state / "cache.tmp", self.state / "access", self.state / "access.tmp",
                  self.state / "expires_at", self.state / "expires_at.tmp",
                  self.conf / "refresh.age.tmp", self.conf / "key.age.tmp")
        for path in staged:
            path.write_text("staged")
        self.assertEqual(self.run_wrapper("age-logout").returncode, 0)
        for path in staged + (self.state / "cache", self.conf / "refresh.age", self.conf / "key.age"):
            self.assertFalse(path.exists(), str(path))

    def test_concurrent_first_invocations(self):
        # Give all processes time to reach runtime-directory creation together.
        self.script("mkdir", '''case "$*" in
  *"/.gh-age-runtime") /bin/sleep 0.2 ;;
esac
exec /bin/mkdir "$@"''')
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(lambda _: self.run_wrapper("--version"), range(32)))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_help_uses_a_cached_token_and_never_refreshes(self):
        # As a flag, and as an option's value: the wrapper does not tell them apart.
        commands = (("pr", "--help"), ("repo", "view", "--help"),
                    ("pr", "create", "--title", "--help"))

        # Not logged in: a token from the environment is no substitute.
        self.assertEqual(self.tokens(commands, GH_TOKEN="ambient", GITHUB_TOKEN="ambient"), {"no-token"})
        self.assert_fails("no stored refresh token", "pr", "create", "--", "--help")
        self.login()
        self.assertEqual(self.tokens(commands), {"loginaccess"})
        self.expire_cache()
        self.assertEqual(self.tokens(commands, tty=True), {"no-token"})
        self.assertEqual(self.touches(), 1)
        self.assertEqual(self.refreshes(), 0)
        # A real command that only looks like help is told why it has no token.
        self.assertIn("token expired", self.run_wrapper("pr", "create", "--title", "--help").stderr)

    def test_dash_h_goes_without_a_token_only_when_no_refresh_is_possible(self):
        # -h is help, or gh's --hostname, --host or --homepage.
        commands = (("pr", "list", "-h"), ("auth", "token", "-h", "github.com"),
                    ("-h", "github.com", "api", "user"),
                    ("repo", "create", "name", "-h", "https://example.com"))

        self.assertEqual(self.tokens(commands), {"no-token"})  # not logged in
        self.login()
        self.assertEqual(self.tokens(commands), {"loginaccess"})
        self.expire_cache()
        self.assertEqual(self.tokens(commands), {"no-token"})  # no terminal to verify on
        self.assertEqual(self.touches(), 1)
        self.assertEqual(self.tokens(commands, tty=True), {"access123"})  # one refresh, then cached
        self.assertEqual(self.touches(), 2)

    def test_native_login_and_logout_are_blocked(self):
        self.login()
        (self.root / "gh.log").unlink()
        # gh takes flags and their values before and between the command words.
        for args in (("auth", "login"), ("auth", "login", "-h", "github.com"),
                     ("auth", "login", "--help"), ("auth", "-h", "github.com", "login"),
                     ("auth", "--scopes", "--help", "login"),
                     ("-h", "github.com", "auth", "login"), ("auth", "-h", "--", "login"),
                     ("auth", "logout", "--hostname", "github.com"),
                     ("--hostname", "github.com", "auth", "logout")):
            with self.subTest(args=args):
                self.assert_fails("age-login" if "login" in args else "age-logout", *args)
        self.expire_cache()  # the same holds with no token to hand over
        self.assert_fails("age-login", "auth", "--scopes", "--help", "login")
        self.assertEqual(self.log("gh.log"), "")

    def test_other_commands_may_mention_auth_and_login(self):
        self.login()
        for args in (("search", "repos", "auth", "login"), ("-R", "o/r", "pr", "list", "auth", "login"),
                     ("auth", "status"), ("pr", "list", "--", "auth", "login"),
                     ("auth", "status", "--json", "hosts", "--template", "login")):
            with self.subTest(args=args):
                self.assertEqual(self.run_wrapper(*args).stdout.strip(), "loginaccess")

    def test_own_commands_report_usage_for_help(self):
        self.login()
        self.assert_fails("usage: gh age-login", "age-login", "--help")
        self.assert_fails("usage: gh age-logout", "age-logout", "--help")
        self.assertTrue((self.conf / "refresh.age").exists())

    @unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"), "needs age")
    def test_with_real_age(self):
        # Real age does the cryptography. A native key stands in for the YubiKey:
        # the stub swaps it in wherever the wrapper names the FIDO2 identity.
        native = self.root / "native-key"
        subprocess.run(["age-keygen", "-o", str(native)], check=True, capture_output=True)
        (self.bin / "age-keygen").unlink()
        self.script("age", f'''for arg in "$@"; do
  shift
  [ "$arg" != "{self.conf.resolve() / "identity"}" ] || arg="{native}"
  set -- "$@" "$arg"
done
exec "{shutil.which("age")}" "$@"''')
        self.login()
        # The second refresh shows that the rotated token was saved readably.
        for sent in ("loginrefresh", "newrefresh"):
            self.expire_cache()
            result = self.run_wrapper("api", "user", tty=True)
            self.assertEqual(result.stdout.strip(), "access123", result.stderr)
            self.assertEqual(self.log("sent_refresh"), sent)


class GuideTests(unittest.TestCase):
    def test_guide_pins_the_current_wrapper(self):
        digest = hashlib.sha256(WRAPPER.read_bytes()).hexdigest()
        pinned = re.findall(r"^gh_age_sha256=(\S+)$", GUIDE.read_text(), re.MULTILINE)
        self.assertEqual(pinned, [digest], "update gh_age_sha256 in src/gh_cli.md")


if __name__ == "__main__":
    unittest.main()
