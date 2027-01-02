"""Every git setting the package reads says what *unset* means (W193).

``snapshot --dry-run`` took a fresh vault's missing ``core.ignorecase`` for a difference, because git's answer
to an unset key is its default (false on a case-sensitive volume), not "different".  A new reader of a setting
must say here what the missing key means to it, so the question is asked once, at review, not found by a
platform that answers differently.
"""

from __future__ import annotations

import pathlib
import re
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_KEY = re.compile(r"""["']((?:core|snapshot|gc|pack|fetch|receive|http|lfs|extensions|user|init|safe|protocol|credential)\.[A-Za-z][A-Za-z.]*)["']""")

#: key -> what the package takes a missing key to mean (the default of git, or the package's own)
UNSET_MEANS: "dict[str, str]" = {
    "core.ignorecase": "false: git's default; a fresh vault on a case-sensitive volume has no key (W193)",
    "core.compression": "git's default (-1); the profile sets it, and compares for 0 only",
    "core.bigfilethreshold": "git's default (512 MiB); the profile compares with the value it sets",
    "core.autocrlf": "false: the snapshot sets it and reads it back",
    "core.filemode": "git's default, true: only a value that says false is warned about (W403)",
    "core.untrackedcache": "git's default; only written",
    "core.symlinks": "true unless the volume cannot: only written for a probe",
    "core.fsmonitor": "off: only written",
    "core.safecrlf": "git's default; only written",
    "core.quotepath": "git's default; only written",
    "core.longpaths": "git's default; only written",
    "core.splitindex": "false; only written, for one run",
    "snapshot.indexchecked": "false: the vault index is rebuilt once",
    "extensions.objectformat": "sha1, as git reads an absent one",
    "core.trustctime": "true; only written",
    "core.ignorestat": "false; only written",
    "core.hookspath": "no hooks; only written",
    "core.checkstat": "git's default; only written",
    "gc.auto": "git's default; only written",
    "gc.autodetach": "true: git tidies in the background; only written, for one run (W536)",
    "init.defaultbranch": "git's default; only written",
    "user.name": "unset: the snapshot gives its own author",
    "user.email": "unset: the snapshot gives its own author",
    "protocol.file.allow": "always, for the tool's own git commands; only written, for one run",
    "protocol.seafile.allow": "git's rule for an unknown protocol; the setup writes it",
    "lfs.standalonetransferagent": "none: lfs-setup writes it",
    "lfs.url": "none: a remote's own LFS address counts",
    "lfs.pushurl": "none: as lfs.url",
    "lfs.sshtransfer": "Git LFS tries ssh first; only read, for a warning",
    "lfs.customtransfer.seafile": "none: lfs-setup writes it",
    "credential.helper": "unset: git's own credential helpers; only read",
    "snapshot.source": "the run does not know the source: it refuses or asks",
    "snapshot.remote": "no remote: the run refuses or asks",
    "snapshot.coderemote": "none: the code tools say so",
    "snapshot.branch": "the default branch name of the tool",
    "snapshot.payload": "the default of the tool (on)",
    "snapshot.payloadratio": "the default ratio of the tool",
    "snapshot.payloadratiosource": "unset: the ratio is the default one",
    "snapshot.profile": "no profile",
    "snapshot.profilebytes": "no measured size",
    "snapshot.uplink": "unmeasured",
    "snapshot.mtimes": "unset: the clock note is not asked",
    "snapshot.exclude": "no patterns",
    "snapshot.excludeanchor": "plain patterns keep the old meaning (the setting says a pattern was confirmed)",
    "snapshot.defaultexcludes": "off",
    "snapshot.casepairs": "false: no case pair was seen",
    "snapshot.secretsseen": "none seen",
    "snapshot.pushed": "nothing pushed yet",
    "snapshot.payloadgcreport": "no report yet",
    "snapshot.clocknote": "not said yet",
}


class EveryReadSaysWhatUnsetMeans(unittest.TestCase):
    def test_every_setting_the_package_names_is_in_the_table(self):
        seen: "dict[str, str]" = {}
        for folder in ("git_remote_seafile", "tools"):
            for path in sorted((_ROOT / folder).rglob("*.py")):
                for key in _KEY.findall(path.read_text(encoding="utf-8", errors="replace")):
                    seen.setdefault(key.lower(), f"{path.relative_to(_ROOT).as_posix()}")
        missing = {key: where for key, where in seen.items() if key not in UNSET_MEANS}
        self.assertEqual(missing, {}, "a setting the package reads or writes: add a row saying what a missing key means to it")

    def test_no_row_is_for_a_setting_nobody_names(self):
        text = "\n".join(path.read_text(encoding="utf-8", errors="replace")
                         for folder in ("git_remote_seafile", "tools") for path in (_ROOT / folder).rglob("*.py"))
        named = {key.lower() for key in _KEY.findall(text)}
        self.assertEqual(sorted(set(UNSET_MEANS) - named), [], "a row for a setting no code names: remove it")


if __name__ == "__main__":
    unittest.main()
