# How Gardenia checks companions

A coordinator can start successfully and still lack the tools to route its first
ticket. Gardenia aims to identify every unsatisfied direct requirement while
giving the operator one repair per underlying problem. It uses the host inventory
it already collects, so checking a dependency adds no extra client calls.

## Can this configuration work?

A companion must be available everywhere its dependent is configured. Gardenia
checks the merged configuration so the order of overrides does not matter.
For example, if the portula plugin covers Claude Code and Codex but howhard
covers only Claude Code, subtracting the covered clients leaves Codex. Gardenia
rejects the configuration. Restricting both plugins to Claude Code leaves no
gap. The same rule applies to tools across platforms. A tool can only depend on a
companion that covers every platform where the dependent applies: a Linux-only
tool can use a portable companion, and `portula` (which applies on Linux and
Windows) requires `agroute` and `howhard` to cover both platforms. Setting
`linux_only = true` on `agroute` or `howhard` without also restricting `portula`
to `linux_only = true` leaves Windows uncovered, so Gardenia rejects the
configuration.

## What needs repair here?

On a new Linux or Windows host, a missing `agr` produces an installation error even if
portula has yet to be installed. Once installed, a companion below its minimum
needs an upgrade. For example, howhard 5.0.0 falls below 7.3.3 at the first
version component. The single error names portula and gives the upgrade command.

For a Codex installation missing the agroute plugin with howhard disabled,
count the findings that mention portula as a dependent.

| Platform | Portula plugin | CLI findings for missing agr | Plugin findings |
| --- | --- | ---: | ---: |
| Linux | Enabled | 1 | 2 |
| Linux | Disabled | 1 | 0 |
| Windows | Enabled | 1 | 2 |
| Windows | Disabled | 1 | 0 |
| macOS | Skipped | 0 | 0 |

The missing plugin is an error. The disabled one remains a warning that fails
a strict check. Turning off portula's plugin leaves its Linux and Windows CLI requirements
intact. On macOS both companions still have independent checks.

Gardenia can only compare what clients report. If the entire plugin listing
fails, repair that probe first. Gardenia cannot infer which plugins are active
or whether routing would succeed with live credentials.

Run `python -m pytest tests/test_host_check.py tests/test_custom_tools.py -k 'companion or just_below'`
to reproduce the cases.
