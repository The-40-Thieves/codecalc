"""A database key cannot be printed by accident, and an address says no more
than where the database is.

No database is needed: codecalc/project/secret.py, Address.parse and to_json.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import pathlib
import pickle
import sys
from urllib.parse import quote, quote_plus

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from _frames import in_frames
from _project_db import stop_after

from codecalc.project.database import Address, to_json
from codecalc.project.errors import AddressInvalid, ProjectError, Unavailable
from codecalc.project.secret import Secret, mask

FAILS: list[str] = []
stop_after()


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def raised(kind, work) -> BaseException | None:
    try:
        work()
    except kind as exc:
        return exc
    return None


# ═══ Secret ════════════════════════════════════════════════════════════════
KEY = 'pä%ss "w0rd"/@:+\\'
secret = Secret(KEY)


@dataclasses.dataclass
class Holder:
    key: Secret


check("reveal() gives the text back", secret.reveal() == KEY)
for how, shown in {"str": str(secret), "repr": repr(secret), "f-string": f"{secret} {secret!r} {secret:>5}",
                   "% formatting": "%s %r" % (secret, secret),  # noqa: UP031
                   "in a list": str([secret]), "in a dataclass": str(Holder(secret))}.items():
    check(f"{how} does not show it", "w0rd" not in shown and "***" in shown, f"-> {shown[:80]}")
check("it has no __dict__ to print", not hasattr(secret, "__dict__"))
check("json.dumps refuses it", raised(TypeError, lambda: json.dumps({"k": secret})) is not None)
check("pickle refuses it", raised(TypeError, lambda: pickle.dumps(secret)) is not None)
check("a copy is the same object, so dataclasses.asdict works",
      copy.deepcopy(secret) is secret and dataclasses.asdict(Holder(secret))["key"] is secret)
check("equal texts are equal, and hash alike", Secret("same-key") == Secret("same-key")
      and hash(Secret("same-key")) == hash(Secret("same-key")) and Secret("same-key") != Secret("other-key"))
check("a secret does not equal its text", secret != KEY)
check("an empty one is refused", raised(ValueError, lambda: Secret("")) is not None)

# ═══ mask ══════════════════════════════════════════════════════════════════
for how, spelled in {"plain": KEY, "percent-encoded": quote(KEY, safe=""), "with / kept": quote(KEY),
                     "in lowercase percent-encoding": "p%c3%a4%25ss%20%22w0rd%22%2f%40%3a%2b%5c",
                     "form-encoded": quote_plus(KEY), "in JSON": json.dumps(KEY)[1:-1],
                     "in JSON, not escaped to ASCII": json.dumps(KEY, ensure_ascii=False)[1:-1],
                     "in a repr": repr(KEY)[1:-1]}.items():
    out = mask(f"before {spelled} after")
    check(f"mask replaces it {how}", out == "before *** after", f"-> {out}")
check("text without a secret is unchanged", mask("nothing here") == "nothing here")
Secret("abc12345")
Secret("abc12345-longer")
check("a secret inside a longer one leaves no tail", mask("x abc12345-longer x") == "x *** x",
      f"-> {mask('x abc12345-longer x')}")
# A short password is not a secret worth a garbled message, and replacing every
# "a" would tell the reader what it is. In an address it is still hidden.
Secret("a")
Secret("user")
check("a short secret does not garble a message", mask("a user was refused") == "a user was refused")
check("...but is masked where an address has it", mask("postgresql://bob:user@h/a") == "postgresql://bob:***@h/a",
      f"-> {mask('postgresql://bob:user@h/a')}")
check("...and still does not show itself", str(Secret("a")) == "***" and repr(Secret("user")) == "***")
check("a ProjectError masks its message", "w0rd" not in str(ProjectError(f"no: {KEY}"))
      and "w0rd" not in repr(Unavailable(f"no: {KEY}")))

# ═══ Address ═══════════════════════════════════════════════════════════════
NEON = ("postgresql://alex:AbC%40123dEf@ep-cool-darkness-123456-pooler.us-east-2.aws.neon.tech/dbname"
        "?sslmode=require&channel_binding=require")
a = Address.parse(NEON)
check("a Neon address is read",
      (a.host, a.port, a.database, a.user, a.password.reveal(), a.tls, a.require_channel_binding, a.ca_file)
      == ("ep-cool-darkness-123456-pooler.us-east-2.aws.neon.tech", 5432, "dbname", "alex", "AbC@123dEf",
          True, True, None), f"-> {a}")
check("printing it shows the host and not the password",
      "ep-cool" in repr(a) and "123dEf" not in repr(a) and "123dEf" not in str(a), f"-> {a}")
check("its password is masked from then on", mask("AbC@123dEf AbC%40123dEf") == "*** ***")
check("url() is a Secret that parses to the same address",
      isinstance(a.url(), Secret) and Address.parse(a.url()) == a)
for text in ("postgres://u:p%2F%3F@[::1]:6000/d", "postgresql://u@db.example.com",
             "postgresql://u:pw@db.example.com/d?sslmode=disable",
             "postgresql://u:pw@db.example.com/d%20b?sslrootcert=/tmp/a%20b.crt",
             "postgresql://us%40er:pw@localhost:1/d?sslmode=verify-full"):
    check(f"round trip: {text}", Address.parse(Address.parse(text).url()) == Address.parse(text))
check("no database named means the user's, as in libpq",
      Address.parse("postgresql://bob@db.example.com").database == "bob")
for text, tls in {"postgresql://u@db.example.com/d": True, "postgresql://u@db.example.com/d?sslmode=prefer": True,
                  "postgresql://u@db.example.com/d?sslmode=allow": True,
                  "postgresql://u@db.example.com/d?sslmode=disable": False,
                  "postgresql://u@localhost/d": False, "postgresql://u@127.0.0.1/d": False,
                  "postgresql://u@[::1]/d": False, "postgresql://u@localhost/d?sslmode=require": True}.items():
    check(f"TLS is {'on' if tls else 'off'} for {text.split('@')[1]}", Address.parse(text).tls is tls)

BAD = {
    "empty": "", "not a URL": "SECRETtext", "another scheme": "mysql://u:SECRETpw@h/d",
    "no host": "postgresql://u:SECRETpw@/d", "no user": "postgresql://h/d",
    "a port that is not one": "postgresql://u:SECRETpw@h:abc/d", "port 0": "postgresql://u:SECRETpw@h:0/d",
    "several hosts": "postgresql://u:SECRETpw@h1,h2/d", "an unknown sslmode": "postgresql://u:SECRETpw@h/d?sslmode=no",
    "an unknown option": "postgresql://u:SECRETpw@h/d?SECRETopt=1",
    "two sslmodes": "postgresql://u:SECRETpw@h/d?sslmode=disable&sslmode=require",
    "an unescaped # in the password": "postgresql://u:SECRET#pw@h/d",
    "channel binding without TLS": "postgresql://u:SECRETpw@h/d?sslmode=disable&channel_binding=require",
    "a password that is not UTF-8": "postgresql://u:SECRET%ffpw@h/d",
    "a % that escapes nothing": "postgresql://u:SECRET%zzpw@h/d", "one at the end": "postgresql://u:SECRETpw@h/d%4",
    "an option that is not UTF-8": "postgresql://u:SECRETpw@h/d?sslrootcert=%ff",
    "a NUL": "postgresql://u:SECRETpw%00@h/d", "a line break": "postgresql://u:SECRETpw@h/d\n",
}
for name, text in BAD.items():
    exc = raised(AddressInvalid, lambda text=text: Address.parse(text))
    check(f"refused, without repeating it: {name}",
          exc is not None and "SECRET" not in f"{exc!r} {exc.__cause__!r} {exc.__context__!r}", f"-> {exc!r}")
    check(f"...nor keeping it in a frame: {name}", exc is not None and not in_frames(exc, "SECRET", __file__),
          f"-> {in_frames(exc, 'SECRET', __file__) if exc else ''}")

# ═══ to_json ═══════════════════════════════════════════════════════════════
check("to_json writes JSON", json.loads(to_json({"é": [1, None, "\\u0000"]})) == {"é": [1, None, "\\u0000"]})
for name, value in {"NaN": float("nan"), "infinity": [float("inf")], "U+0000": {"a": "x\0"},
                    "U+0000 after a backslash": "\\\0", "an integer Python will not print": 10**5000, "a lone surrogate": "\ud800", "a Secret": secret}.items():
    check(f"to_json refuses {name}", raised((ValueError, TypeError), lambda value=value: to_json(value)) is not None)

print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else "\n=== KEYS STAY OUT OF SIGHT ===")
sys.exit(1 if FAILS else 0)
