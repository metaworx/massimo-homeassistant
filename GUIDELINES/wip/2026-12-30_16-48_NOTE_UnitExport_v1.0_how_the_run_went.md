# NOTE UnitExport v1.0: how the run went

Blocks 1 to 8 of
[AP UnitExport](2026-12-30_13-16_AP_UnitExport_heating_units_to_massimo.md)
are built, each in a commit of its own, on the branch `claude/unit-export`.
Block 9, the trial, is not run.
Where the work went differently from the plan:

## What was built differently

1. **An unavailable entity keeps its field** (Block 4, not in the plan).
   An unavailable entity has lost its options and its unit of measure,
   so a description built then would turn a select into a text, and
   Massimo would drop its value, each time a device is out of reach.
   A field of such an entity stays as the unit built before had it.
   After a restart of Home Assistant with the device out of reach there
   is no unit built before: the field is then what the registry alone
   gives, until the entity is back.
2. **The roles' types are wider than the plan's** (Block 2):
   `activity` and `state` take an enum or a text,
   `connection` an enum, a text or a bool; the others as planned.
   A heat source's state is often a plain text sensor.
3. **The roles are chosen from a list of fields, not of entities**
   (Block 7): a thermostat gives several fields, and an entity picker
   cannot name one of them.
   A thermostat's choices are kept with its entity, under `parts`.
4. **What a thermostat does now** (`hvac_action`) is a field only once
   the entity has said it: Home Assistant leaves the attribute out
   while there is nothing to say. Seen once, it stays for the session.
5. **A removed entry's units** are deleted from the entry's own data, in
   `async_remove_entry`, as planned; the plan's storage of unit ids is
   kept as well, though nothing reads the ids yet but the diagnostics.
6. **Whole numbers** go to a service as integers where the parameter
   counts in whole steps: Massimo sends `55.0`, and a script's template
   would show it so.
7. **A service that comes or goes** builds the description again
   (Block 6): a script loaded after the entry is otherwise missed.
8. **The form's refusal for a Massimo without units** and the exporter's
   repair for it are tested only against a Massimo that has none, as the
   plan says; against `release/devel` today they run, against
   `feat/heatsource` they are skipped.
9. **Massimo's log** was not read for `unit_acknowledged` and
   `unit_refused` (Block 5's verification): the tests read each
   command's state and result through the API instead, which says the
   same.

## What the plan left to verify

10. **The owner token** holds `units.read` and `units.control`:
    the tests read and command the units with it.
11. **No `Idempotency-Key`** on a source's writes: they are safe to
    repeat, and the client retries one connection error.
12. **A disabled integration:** Massimo marks its units unavailable
    and refuses the source's delete, and takes it again once enabled;
    the exporter waits it out, and a delete kept meanwhile is sent then
    (tested). Whether the stream is then refused with a code or merely
    closed was not looked at by itself: the exporter opens it again
    either way.
    Re-enabling asks for the owner's password again, as approving does.

## What changed outside the plan's files

13. **`api.py`, `_check`:** a `400` with a code other than `bad_header`
    is now a plain `MassimoError` carrying the code, no longer a
    `MassimoRefusedError`; every error carries its `code`.
    No caller relied on the old reading.
14. **The tests' fixture** proves the owner's password where Massimo
    0.22 and newer ask for it again (approving an integration, accepting
    an instance, re-enabling): three existing tests failed against
    `feat/heatsource` without it. A commit of its own.
15. **A fixture `service_descriptions`** leaves out the base components
    of Home Assistant that the test harness cannot import
    (`conversation` needs `hassil`, `camera` needs `turbojpeg`), since
    reading the services' descriptions imports them all.
    A full Home Assistant has them.

## Found, and not changed

16. **CI installs the test requirements unpinned.**
    A fresh environment took `habluetooth` 10.0.1, with which the test
    harness of Home Assistant 2026.10.4 does not start; the tests here
    ran with Home Assistant's own `package_constraints.txt`.
    CI may meet the same.
17. **`changelog.sh check`** reports that the manifest names 0.1.0 while
    `CHANGELOG.md` has released nothing. It does so on `main` as well.
18. **A command to a field of an entity whose unit has other entities
    available** is refused by Home Assistant ("not available"), not by
    Massimo, which knows a unit's availability only as a whole.

## Verified at the end

- The suite: 125 passed, 2 skipped against Massimo's `feat/heatsource`;
  103 passed, 24 skipped against `release/devel`, where the skipped are
  the tests that need the feature `units`.
- ruff 0.17.4, `check` and `format --check`: nothing to fix.
- hassfest: no invalid integration.
- `check-citations.sh`, `sync-docs.sh --check`, `check-headings.sh`:
  clean.
