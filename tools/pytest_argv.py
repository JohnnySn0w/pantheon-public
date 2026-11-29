"""Shared parsing for pytest command-line arguments used by CI safety guards."""

from __future__ import annotations


# Short options that take a value (the rest of the token, or the next argument).
_SHORT_WITH_VALUE = frozenset("kmnpcorW")
_LONG_WITH_VALUE = frozenset({
    "--ignore", "--ignore-glob", "--deselect", "--override-ini", "--config-file", "--inifile",
    "--rootdir", "--confcutdir", "--basetemp", "--junitxml", "--junit-xml", "--junit-prefix",
    "--numprocesses", "--maxprocesses", "--dist", "--tx", "--maxfail", "--tb", "--durations",
    "--durations-min", "--timeout", "--capture", "--import-mode", "--color", "--code-highlight",
    "--log-level", "--log-file", "--log-file-level", "--log-format", "--log-date-format",
    "--log-cli-level", "--log-cli-format", "--cov", "--cov-report", "--pythonwarnings",
    "--last-failed-no-failures", "--lfnf", "--doctest-glob", "--show-capture", "--rsyncdir",
})


def parse_pytest_argv(args: list[str]) -> tuple[list[str], list[tuple[str, str | None]]]:
    """Return pytest positionals and options, consuming values like pytest does.

    Short clusters are walked left to right (``-qk expr`` is ``-q`` plus
    ``-k expr``); a value-taking short option ends the cluster.
    """
    positionals: list[str] = []
    options: list[tuple[str, str | None]] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            positionals += args[i + 1:]
            break
        if arg.startswith("--"):
            flag, eq, inline = arg.partition("=")
            if eq:
                options.append((flag, inline))
            elif flag in _LONG_WITH_VALUE and i + 1 < len(args):
                options.append((flag, args[i + 1]))
                i += 1
            else:
                options.append((flag, None))
        elif arg.startswith("-") and len(arg) > 1:
            for j, ch in enumerate(arg[1:], start=1):
                if ch in _SHORT_WITH_VALUE:
                    rest = arg[j + 1:]
                    if rest:
                        value: str | None = rest
                    elif i + 1 < len(args):
                        value = args[i + 1]
                        i += 1
                    else:
                        value = None
                    options.append(("-" + ch, value))
                    break
                options.append(("-" + ch, None))
        else:
            positionals.append(arg)
        i += 1
    return positionals, options
