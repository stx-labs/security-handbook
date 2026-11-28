"""Exercise the wrapper without real GitHub credentials or a security key.

The `age` stub models the two layers the wrapper relies on: files encrypted to
the FIDO2 identity ("fido:...") and files encrypted to the per-login key
("to:<recipient>:..."). Every use of the FIDO2 identity is one verification on
a real YubiKey, and is counted in `touches`.

Run with GH_AGE_TEST_SHELL=dash to check another POSIX shell.
"""
import hashlib
import os
import pty
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "src/scripts/gh-age.sh"
GUIDE = ROOT / "src/gh_cli.md"
SHELL = os.environ.get("GH_AGE_TEST_SHELL", "sh")

AGE_STUB = r'''printf '%s\n' "$*" >> "$TEST_ROOT/age.log"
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
  [ "${FAIL_ENCRYPT:-0}" = 0 ] || exit 1
  if [ -n "$recipient" ]; then printf 'to:%s:' "$recipient" > "$out"; else printf 'fido:' > "$out"; fi
  cat >> "$out"
fi'''

AGE_KEYGEN_STUB = r'''if [ "${1:-}" = -y ]; then
  grep -q '^AGE-SECRET-KEY-1TEST$' || exit 1
  echo age1test
else
  printf '%s\n' '# public key: age1test' 'AGE-SECRET-KEY-1TEST'
fi'''

CURL_STUB = r'''printf '%s\n' "$*" >> "$TEST_ROOT/curl.log"
case "$*" in
  *login/device/code*) printf '%s' '{"device_code":"secretcode","user_code":"TEST-CODE","interval":1,"expires_in":600}' ;;
  *device_code@-*) cat >/dev/null; printf '%s' '{"access_token":"loginaccess","refresh_token":"loginrefresh","expires_in":28800}' ;;
  *refresh_token@-*) cat > "$TEST_ROOT/sent_refresh"; printf '%s' '{"access_token":"access123","refresh_token":"newrefresh","expires_in":28800}' ;;
  *) exit 1 ;;
esac'''

REAL_GH_STUB = r'''printf '%s\n' "$*" >> "$TEST_ROOT/gh.log"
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
        (self.conf / "identity").write_text("identity\n")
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

    def script(self, name, source):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + source + "\n")
        path.chmod(0o755)

    def run_wrapper(self, *args, tty=False, **extra_env):
        """Run the wrapper. With tty=True, stdin and stderr are a terminal, as a refresh requires."""
        command = [SHELL, str(WRAPPER), *args]
        env = self.env | extra_env
        if not tty:
            return subprocess.run(command, env=env, text=True, capture_output=True,
                                  stdin=subprocess.DEVNULL)
        master, slave = pty.openpty()
        process = subprocess.Popen(command, env=env, text=True, stdin=slave,
                                   stdout=subprocess.PIPE, stderr=slave)
        os.close(slave)
        chunks = []

        def drain():
            while True:
                try:
                    data = os.read(master, 4096)
                except OSError:  # Linux reports the closed terminal as EIO.
                    break
                if not data:
                    break
                chunks.append(data)

        reader = threading.Thread(target=drain)
        reader.start()
        stdout, _ = process.communicate()
        reader.join()
        os.close(master)
        stderr = b"".join(chunks).decode().replace("\r\n", "\n")
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    def log(self, name):
        path = self.root / name
        return path.read_text() if path.exists() else ""

    def touches(self):
        return len(self.log("touches"))

    def expire_cache(self):
        (self.state / "access").unlink()

    def login(self):
        result = self.run_wrapper("age-login")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_login_and_cache(self):
        result = self.login()
        self.assertIn("TEST-CODE", result.stderr)
        self.assertEqual(self.touches(), 1)
        self.assertTrue((self.conf / "key.age").read_text().startswith("fido:"))
        self.assertEqual((self.conf / "refresh.age").read_text(), "to:age1test:loginrefresh\n")
        self.assertFalse(list(self.conf.glob("*.tmp")))
        self.assertFalse(list(self.state.glob("login.*")))
        self.assertEqual(self.run_wrapper("api", "user").stdout.strip(), "loginaccess")
        self.assertEqual(self.touches(), 1)

    def test_login_needs_the_key_before_contacting_github(self):
        result = self.run_wrapper("age-login", FAIL_FIDO="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not encrypt the login key", result.stderr)
        self.assertEqual(self.log("curl.log"), "")
        self.assertFalse((self.conf / "key.age").exists())
        self.assertFalse((self.conf / "refresh.age").exists())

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
        result = self.run_wrapper("api", "user", tty=True, FAIL_FIDO="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not decrypt the login key", result.stderr)
        self.assertEqual(self.log("sent_refresh"), "")
        self.assertTrue((self.conf / "refresh.age").exists())
        # A tampered refresh token does not decrypt, and is not sent either.
        (self.conf / "refresh.age").write_text("to:age1attacker:loginrefresh\n")
        result = self.run_wrapper("api", "user", tty=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not decrypt refresh token", result.stderr)
        self.assertEqual(self.log("sent_refresh"), "")
        # If the rotated token cannot be saved, the dead one is removed.
        (self.conf / "refresh.age").write_text("to:age1test:loginrefresh\n")
        result = self.run_wrapper("api", "user", tty=True, FAIL_ENCRYPT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gh age-login", result.stderr)
        self.assertFalse((self.conf / "refresh.age").exists())

    def test_refresh_needs_a_terminal(self):
        self.login()
        self.expire_cache()
        result = self.run_wrapper("api", "user")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("in a terminal", result.stderr)
        self.assertEqual(self.touches(), 1)
        self.assertEqual(self.log("sent_refresh"), "")

    def test_token_from_older_wrapper_needs_login(self):
        (self.conf / "refresh.age").write_text("fido:oldrefresh\n")
        result = self.run_wrapper("api", "user", tty=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("older gh-age", result.stderr)
        self.assertEqual(self.touches(), 0)

    def test_runtime_permissions_and_symlink(self):
        self.runtime.mkdir(mode=0o755)
        self.runtime.chmod(0o755)
        result = self.run_wrapper("api", "user")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mode 700", result.stderr)
        self.runtime.rmdir()
        self.runtime.symlink_to(self.root, target_is_directory=True)
        result = self.run_wrapper("api", "user")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsafe runtime", result.stderr)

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

    def test_logout_removes_token_files(self):
        self.login()
        staged = (self.state / "access.tmp", self.state / "expires_at.tmp",
                  self.conf / "refresh.age.tmp", self.conf / "key.age.tmp")
        for path in staged:
            path.write_text("staged")
        self.assertEqual(self.run_wrapper("age-logout").returncode, 0)
        for path in staged + (self.state / "access", self.state / "expires_at",
                              self.conf / "refresh.age", self.conf / "key.age"):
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

    HELP = (("pr", "--help"), ("pr", "list", "-h"), ("pr", "list", "--web", "--help"),
            ("repo", "view", "--help"), ("api", "--paginate", "--help"))
    # Here --help or -h is an option's value, so these are real commands.
    HELP_AS_VALUE = (("pr", "create", "--title", "--help"), ("api", "--field", "--help"),
                     ("pr", "create", "--title", "-h"))

    def test_help_never_asks_for_the_key(self):
        # Not logged in: help still works.
        for args in self.HELP:
            with self.subTest(args=args, state="logged out"):
                result = self.run_wrapper(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "no-token")
        # Expired token: help works, on a terminal too, without a refresh.
        self.login()
        self.expire_cache()
        for args in self.HELP + self.HELP_AS_VALUE:
            with self.subTest(args=args, state="expired"):
                result = self.run_wrapper(*args, tty=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "no-token")
        self.assertEqual(self.touches(), 1)
        self.assertEqual(self.log("sent_refresh"), "")

    def test_help_flag_as_option_value_keeps_the_cached_token(self):
        self.login()
        for args in self.HELP_AS_VALUE + self.HELP:
            with self.subTest(args=args):
                self.assertEqual(self.run_wrapper(*args).stdout.strip(), "loginaccess")

    def test_arguments_that_are_not_help_flags(self):
        # After --, and where gh gives -h another meaning, a token is required.
        for args in (("pr", "create", "--", "--help"),
                     ("auth", "token", "-h", "github.com"),
                     ("config", "get", "git_protocol", "-h", "github.com"),
                     ("repo", "create", "name", "-h", "https://example.com")):
            with self.subTest(args=args):
                result = self.run_wrapper(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("no stored refresh token", result.stderr)
        self.assertEqual(self.log("gh.log"), "")

    def test_native_login_and_logout_are_blocked(self):
        self.login()
        (self.root / "gh.log").unlink()
        for args, instead in ((("auth", "login"), "age-login"),
                              (("auth", "login", "-h", "github.com"), "age-login"),
                              (("auth", "login", "--help"), "age-login"),
                              (("auth", "logout", "-h", "github.com"), "age-logout"),
                              (("auth", "logout", "--hostname", "github.com"), "age-logout")):
            with self.subTest(args=args):
                result = self.run_wrapper(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(instead, result.stderr)
        self.assertEqual(self.log("gh.log"), "")

    @unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"), "needs age")
    def test_with_real_age(self):
        # A native age key stands in for the FIDO2 identity; the commands are the same.
        age, keygen = shutil.which("age"), shutil.which("age-keygen")
        (self.bin / "age").unlink()
        (self.bin / "age-keygen").unlink()
        identity = self.conf / "identity"
        identity.unlink()
        subprocess.run([keygen, "-o", str(identity)], check=True, capture_output=True)
        self.login()
        self.expire_cache()
        result = self.run_wrapper("api", "user", tty=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "access123")
        self.assertEqual(self.log("sent_refresh"), "loginrefresh")
        key = subprocess.run([age, "-d", "-i", str(identity), str(self.conf / "key.age")],
                             check=True, capture_output=True, text=True).stdout
        token = subprocess.run([age, "-d", "-i", "-", str(self.conf / "refresh.age")],
                               input=key, check=True, capture_output=True, text=True).stdout
        self.assertEqual(token, "newrefresh\n")


class GuideTests(unittest.TestCase):
    def test_guide_pins_the_current_wrapper(self):
        digest = hashlib.sha256(WRAPPER.read_bytes()).hexdigest()
        pinned = set(re.findall(r"\b[0-9a-f]{64}\b", GUIDE.read_text()))
        self.assertEqual(pinned, {digest}, "update the wrapper checksum in src/gh_cli.md")


if __name__ == "__main__":
    unittest.main()
