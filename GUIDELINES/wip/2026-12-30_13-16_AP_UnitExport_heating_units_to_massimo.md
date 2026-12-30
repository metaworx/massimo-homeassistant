# AP UnitExport v1.1: Heating units to Massimo

## TL;DR

Home Assistant becomes a source of Massimo's heating units: the owner picks
entities, the integration describes them to Massimo, keeps their values
current, and carries out the commands Massimo sends back.
Blocks 1 to 8 are built; Block 10 follows what Massimo decided since.

- a unit → a config subentry of the Massimo entry, "Heating unit" (D1)
- its fields → the picked entities, grouped by their devices (D2, D3)
- its actions → buttons, and services or scripts with parameters (D5)
- description `PUT`, state `PATCH` at most once a second, `DELETE`
- one units stream with the entry's own key; after every connection the
  descriptions and the whole state again
- `unit_command` → a service call → confirmed or refused (D7, D8)
- Massimo without `units`, or a key typed by hand → a repair, nothing sent
- new: a request every 45 s → the units stay connected (HeatSource.D42)
- new: a lost value → `null`, taken back in Massimo (HeatSource.D39)
- new: own keys listed after a connection → strays deleted (HeatSource.D41)

### Blocks

1. Client: the unit routes and the units stream in `api.py`
2. Description: entities to fields, values, labels (`units.py`)
3. The subentry: adding, changing and removing a heating unit
4. Export: put, state, availability, delete, reconnection
5. Commands: `unit_command` to a service call, confirmed
6. Actions: buttons, services and scripts with parameters
7. `climate` and `water_heater` entities as fields (D4)
8. Documents: README, changelog, `CONTRIBUTING.md`
9. Trial on breno, on the owner's word
10. The source's contract since: sign of life, `null`, own keys

## Discussion

**Where it comes from.**
Massimo's AP HeatSource (release 0.23, its branch `feat/heatsource`) gives
Massimo heating units that a registered integration provides.
Its owner decided on 2026-12-25 that the Home Assistant side is a plan of
its own in this project, written once the server's units, stream and
commands are merged into that branch; they are, with Massimo's #1144.
This plan takes that word as its `PLAN+`, which the owner confirms or
not at its gate: it is written and not committed, and nothing is built
before `EXEC`.

**Decided in Massimo, binding here** (its `docs/api-v1.md`, "Units"):

- A unit is written by its source's own key alone, never for a user
  (`X-MassimoHA-On-Behalf-Of`), never by a key typed by hand, never on an
  open server: `403` `unit_source_only`.
- A source never sees its own units: not through the read routes, the
  stream, the log or the audit list. So it cannot list them.
- Massimo knows no vocabulary of Home Assistant: commands carry raw values,
  names are labels.
- A command waits 60 seconds for its source; one written to a stream is
  never sent again; at most 8 wait per unit.
- The rooms steer the heat source inside Home Assistant (its C1); Massimo
  sends a unit no command of its own.

**Not in this plan:**
units of other integrations as Home Assistant entities
(Massimo's `units_to_integrations`); the unit page in Massimo's web UI,
units in apartments and Massimo's own documents, which are AP HeatSource's.

**Where this project's rules win over the task as given:**
the task asks for tests against a fake server; the contract here forbids
mocks of the API, so the tests run against a real `massimo serve` (D9).

### Open decisions

- **D1. Where the owner defines a unit**
  - **A (recommended).** A config subentry of the Massimo entry, "Add
    heating unit": Home Assistant's own form for several things under one
    entry, each with its add, reconfigure and delete.
  - **B.** An options flow of the entry with a list of units inside it:
    one long form, and its own add and remove steps to write.
  - **C.** Automatic, every entity that carries a Home Assistant label
    such as "Massimo": no form, but no roles, no actions, and one mislabel
    exports an entity.
- **D2. What a unit is made of**
  - **A (recommended).** The entities the owner picks, from any device;
    each entity's device is its group. A heat source is often several
    devices in Home Assistant (circuit, buffer, boiler, gateway).
  - **B.** One Home Assistant device is one unit, all its suitable
    entities: simpler, but such a source becomes four units.
- **D3. A field's key**
  - **A (recommended).** The entity's registry id (32 hex digits): it
    stays when the entity is renamed, so the owner's labels in Massimo and
    the values stay. Massimo shows the label, the key only where no label
    is.
  - **B.** The entity id (`select.boiler_mode`): readable in Massimo's
    API, but a rename makes a new field and orphans its labels.
- **D4. `climate` and `water_heater` entities**
  - **A (recommended).** In this plan, as Block 7: many heat pumps are one
    such entity in Home Assistant, and a general export without them
    leaves those out. Costs one block.
  - **B.** Left to a later plan: the owner's own source needs neither.
- **D5. Actions with parameters**
  - **A (recommended).** Any Home Assistant service or script the owner
    picks, its parameters read from the service's field selectors; a
    composite action (set a number, then switch on) is a script.
  - **B.** Buttons alone now, services later: no timed target and no
    one-off hot-water charge with a temperature from Massimo.
- **D6. When a unit is unavailable**
  - **A (recommended).** When every entity of it is `unavailable` or gone,
    and when Home Assistant stops or the entry is unloaded. A reload of
    the entry is an unload, so it shows the units unavailable for its
    seconds.
  - **B.** The owner names one entity whose availability is the unit's:
    exact for a gateway's connection sensor, one more thing to set.
- **D7. When a command counts as done**
  - **A (recommended).** When the service call returns without an error;
    the new value follows as a state patch.
  - **B.** When the entity's state shows the value: truer for a set, but
    an integration that polls slowly would end every command unanswered.
- **D8. A service call that runs past the 60 seconds**
  - **A (recommended).** Left running and confirmed when it ends: Massimo
    logs it unanswered, and a late success settles its alert
    (`unit_late`). Nothing is reported failed that then happens. The
    unit's next command starts once the 60 seconds are over.
  - **B.** Cancelled shortly before the time is up and refused: no alert,
    but the device may have acted all the same.
- **D9. Building before Massimo's `main` has units**
  - **A (recommended).** Built now: the unit tests skip on a Massimo
    without `units`, run locally and in a manual CI run against
    `feat/heatsource`; the pull request is the owner's to merge when he
    wants.
  - **B.** Built once `release/devel` has `units`: every CI run then
    tests it, and nothing here can start before 0.23's merge.
- **D10. This integration's release**
  Not guessed: no tag exists yet; 0.1.0 is AP Integration's Block 11,
  still open.
  - **A (recommended).** 0.2.0, cut after 0.1.0 and once a Massimo
    channel has `units`: the first release does not wait for Massimo 0.23.
  - **B.** In 0.1.0: one release less, and 0.1.0 waits for this plan.
- **D11. `sensor.massimo_heat_demand`** (Massimo's `GET /api/v1/demand`,
  named in AP HeatSource's sketch of this plan)
  - **A (recommended).** Not here: it reads, and exports nothing; the
    route has no event, so it needs a decision on polling. A small plan of
    its own, or a block added by a revision.
  - **B.** A block of this plan, polled once a minute.
- **D12. Noticing that Massimo was updated to one with `units`**
  - **A (recommended).** While units are defined and the server has no
    `units`, `/healthz` is read every five minutes: the export starts by
    itself after the update.
  - **B.** At the entry's next reload or Home Assistant's restart alone:
    no polling, and the repair stays until the owner reloads.

### Asked of AP HeatSource (2026-12-30)

Its session confirmed all three as read, and put each to the owner as a
decision of its own plan. This plan builds the workaround, and each
changes if that decision is taken.

1. **A value cannot be taken back** (HeatSource.D39). `PATCH …/state`
   refuses `null`, so an entity that turns `unknown` or `unavailable`
   keeps its last value in Massimo; only the unit's `updated_at` tells
   its age. Workaround: the value is left, and D6 decides the unit.
2. **A source that dies stays available** (HeatSource.D40). Nothing in
   Massimo follows the source's stream. Workaround: `available: false`
   at Home Assistant's stop and the entry's unload, best effort; a crash
   leaves the unit available, and its commands end `unit_lost`.
3. **A source cannot list its units** (HeatSource.D41), and nobody but
   the source deletes one, so a source key it lost counts against the 32
   live units of the integration until the integration is removed.
   Workaround: the keys are kept in Home Assistant's storage and deletes
   are retried; a key still known can always be deleted.

## Analysis

### The integration today (`main`, 2026-12-30)

- `api.py`, `MassimoClient`: one key, `Authorization: Bearer`; a call for
  a user through `acting_for()`; writes with an `Idempotency-Key` and one
  retry; `events()` reads one Cube's stream.
- `coordinator.py`: reads `/healthz` and `/api/v1/me` once at setup;
  `integration` is the registered integration the key belongs to, or
  `None` for a key typed by hand; one background task per Cube follows
  its stream and reconnects after 2 s, doubled up to 60 s; `401` and
  `403` there, a refusal with a code among them, start a
  re-authentication. `_check` reads an error's `code` for `400` and
  `403` alone, not for `404`, `409` or `413`.
- Features are read from `/healthz` (`has_feature`), and a missing one is
  lived without.
- No options flow and no subentry; repairs through `set_issue`.
- Tests: `tests/conftest.py` starts `massimo fakecube` and `massimo serve`
  and registers an integration as an owner would; a test skips what the
  server cannot do (`stream_has_ids`).
- CI builds Massimo from every `release/*` channel; a manual run takes
  any ref (`massimo_ref`).

### The server's contract, as read

Read from `origin/feat/heatsource` at `eacf33d58` (Massimo's #1144):
`docs/api-v1.md` ("Units", "GET /api/v1/units/events", `/healthz`,
"Integrations"), `docs/api-v1-openapi.yaml`, the NOTE of D15 to D38, and,
for the three points the documents leave open, `internal/units/units.go`,
`internal/store/units.go` and `internal/server/units_commands.go`.

- **The feature** is `units` `"1.0"` in `/healthz`, first in 0.23.
- **`PUT /api/v1/units/{source key}`**: the whole description; the same
  again changes nothing and writes no line. `kind` and `lang` required.
- **`PATCH /api/v1/units/{source key}/state`**:
  `{"values": {…}, "available": bool}`, changed values alone. One value
  that is of no field, or not of its field's type or options, refuses the
  whole patch. `min`, `max` and `step` bound what may be set, not what is
  reported (`Value.Allows`). `null` is refused.
- **`DELETE /api/v1/units/{source key}`**; the key put again is a new
  unit.
- **Bounds:** 32 units per integration (`409` `unit_limit`); 64 KiB a
  body (`413`); keys of 1 to 128 bytes of `a`-`z`, `0`-`9`, `_`, `.`,
  `:`, `-`; 200 fields, 50 options, 20 actions, 10 parameters; 256 bytes
  a label, a unit of measure, an option's value and a text value; no
  control or format character in them.
- **Types:** `enum`, `number`, `bool`, `text`, `date`. An enum needs
  options; `min`, `max`, `step` are a number's alone.
- **Roles**, each at most once: `mode`, `activity`, `state`, `fault`,
  `fault_text`, `connection`, `outside_temp`, `room_temp`, `room_target`,
  `dhw_temp`. The server ties no role to a type.
- **Labels** by language; Massimo keeps `de`, `en`, `fr`, `it`, `nl`,
  `pl` and drops the rest.
- **The stream** `GET /api/v1/units/events`: the integration's own key
  opens it without `units.read`. `unit_command` has no id, goes to the
  newest stream of that key, and is never replayed. A command made while
  no stream was open goes to the next one, the oldest first, while its
  60 seconds last. Other events (`unit`, `unit_state`, `unit_gone`,
  `resync`) are of units the source may see, never its own.
- **A command:** `{"command", "unit", "source_key", "item", "value" |
  "params", "expires_in"}`; `item` is `field:<key>` or `action:<key>`.
  The server has checked the value or the parameters against the
  description.
- **The confirmation:** `POST /api/v1/units/{unit's uuid}/commands/{cmd}`
  with `{"ok": true}` or `{"ok": false, "error": "…"}` (200 characters
  kept). The first ends the command; a later `ok` after a timeout is
  logged once and settles the alert.
- **After a reconnection or a re-enable** a source sends its description,
  then every value with `"available": true`; a unit of a disabled or
  revoked integration stays unavailable until a patch says `true`.
- **The log's limit** (5 lines of mode, description and delete in
  10 minutes per source key, 64 per integration) leaves lines out and
  refuses nothing: a source need not count, only not chatter.
- **A restore** of a server backup ends the stream and may take the units
  away: the source sends them again, and they get new ids.

**Not verified:**
no request was sent to a server; nothing here ran against
`feat/heatsource`. That the owner's token of the tests holds `units.read`
and `units.control`, that `Idempotency-Key` is harmless on the source's
writes, and how the stream answers a disabled integration are checked in
Block 1. Home Assistant's subentry flow, service descriptions and
translations were found in 2026.10.4 as installed, not exercised.

### Design

**A unit** is a subentry of type `unit` (D1-A). Its title is the unit's
name. Its data:

```json
{"kind": "heat_source",
 "entities": [{"entity": "<registry id>", "role": "mode", "writable": true}],
 "actions": [{"key": "dhw_once", "name": "…", "confirm": true,
              "service": "script.dhw_once", "target": "<registry id>",
              "data": {}, "params": ["temperature"]}]}
```

- **The source key** is the subentry's id in lower case: the owner may
  change everything of a unit and it stays the same unit in Massimo.
- **The unit's label** is the subentry's title.
- **`lang`** is the primary subtag of Home Assistant's language (`en` of
  `en-GB`) where it is one of Massimo's six, and every name of that
  language goes under it; otherwise `lang` is `en` and the names go
  under `en`, so that Massimo never drops them all and shows keys.
- **`kind`** is `heat_source`, the one Massimo's page knows; the form
  offers no other.
- **Groups:** the device of each entity (D2-A), keyed by the device's
  registry id, labelled by its name; an entity without a device has none.

**An entity as a field** (key: D3-A):

| Domain | Type | Writable through |
|--------|------|------------------|
| `select`, `input_select` | `enum`, its `options` | `select_option` |
| `sensor`, device class `enum` | `enum`, its `options` | – |
| `sensor`, numeric | `number`, its unit of measure | – |
| `sensor`, device class `date` | `date` | – |
| `sensor`, any other | `text` | – |
| `binary_sensor` | `bool` | – |
| `switch`, `input_boolean` | `bool` | `turn_on`, `turn_off` |
| `number`, `input_number` | `number`, `min`, `max`, `step`, unit | `set_value` |
| `date` | `date` | `set_value` |
| `text`, `input_text` | `text` | `set_value` |
| `button`, `input_button` | an action without parameters | `press` |

- An enum of more than 50 options, or with an option the server refuses
  (empty, over 256 bytes, with a control or format character, or twice),
  is sent as read-only `text`; the form says so.
- A number's `step` is sent only where `min` is a whole number of steps:
  Massimo counts steps from `min`, Home Assistant does not, and a step
  that does not fit would refuse values the entity takes.
- `writable` is the owner's tick, offered where the domain can be written.
- **Labels:** the entity's name as the registry has it; for an entity
  with a translation key that the owner did not rename, also its name in
  each of Massimo's six languages that Home Assistant translates, and
  likewise an enum's options; a name with a placeholder, or one Home
  Assistant cannot give, is the registry's. Cut to 256 bytes, control and
  format characters as spaces. A description over 64 KiB is built again
  with Home Assistant's language alone before it is a repair.
- **Roles** are the owner's, each once; the form offers a role only to
  fields of a fitting type (`mode`, `activity`, `state`, `connection`:
  enum; `fault`: bool; `fault_text`: text or enum; the temperatures:
  number) and suggests none on its own.
- **Suggested entities** when a device is picked: those without an entity
  category, and the diagnostic ones of device class `problem`.

**A value:** a number as a float, `on`/`off` as a bool, a date as
`YYYY-MM-DD`, a text cut to 256 bytes. A state of `unknown` or
`unavailable`, an enum state that is no option, and a number that is none
are not sent (point 1 above), so that one bad value never refuses a patch.

**The exporter** (`unit_export.py`), one per entry, started at every
setup; without units and without deletes waiting it opens no stream:

1. **Whether it may run:** the server lists `units`, and the key is a
   registered integration's. Otherwise nothing is sent, a repair says
   which of the two is missing, and `/healthz` is read again every five
   minutes (D12-A), so that an updated server is noticed without a reload.
2. **The stream** is opened first, so that waiting commands arrive; no
   `Last-Event-ID` is sent, since nothing of the source's own is
   replayed. Every event but `unit_command` is ignored. It reconnects as
   a Cube's stream does (2 s, doubled to 60 s). `401` starts a
   re-authentication; a refusal with a code (`integration_disabled`,
   `instance_pending`) is waited out.
3. **After each connection:** every unit's description is put, then its
   whole state with `available` as D6 says. The same order after a `404`
   `unit_unknown` on a patch, which a restore leaves.
4. **State changes** of a unit's entities are gathered and sent as one
   patch, at most one a second per unit, one request at a time. A value
   is checked against the description last put, never a newer one. A
   patch refused with `400` puts the description and sends the whole
   state at once; any other failure is retried, 2 s doubled to 60 s,
   with the whole state.
5. **The description** is built again 5 seconds after the last change of
   a unit's subentry, its entities' registry entries, their `options`,
   `min`, `max`, `step` or unit; it is put only where it differs from the
   one last put, and a put that changed something is followed by the
   whole state, since the server drops the values that no longer fit and
   has none for a new field. Before a put it is checked against the
   server's bounds;
   one beyond them, and a `400`, `409` `unit_limit` or `413`, is a
   repair naming the unit and the reason.
6. **A removed subentry** deletes its unit. A delete that fails is kept
   in `.storage` (`massimo.units.<entry id>`, with the keys put and the
   uuids answered) and retried with the exporter's next request.
   **A removed entry** deletes its units once, with a client made from
   the entry's data, and removes that storage: a unit the server did not
   take the delete for stays in Massimo until the integration is removed
   there (HeatSource.D41), and the log says so.
7. **A subentry added or changed** does not reload the entry: the
   exporter takes it up through the entry's update listener, and the
   form ends without a reload (`async_update_and_abort`), so that the
   Cubes' streams and the other units are left alone.
8. **Home Assistant's stop and the entry's unload** send
   `available: false` for every unit, with 5 seconds for all.

**A command** (`unit_command`):

1. It names a unit by `source_key`; one this entry does not have is
   refused (`ok: false`).
2. A unit's commands start one after another, in the order they came,
   each once the one before has ended or its 60 seconds are over; units
   run beside each other.
3. One whose `expires_in` has passed when its turn comes is not started
   and not confirmed: the server has ended it.
4. `field:<key>` is the entity's service of the table above with the
   value; `action:<key>` the button's press or the action's service, its
   fixed `data` and the `params` as service data. The call is blocking,
   with a context that names no user.
5. Before the call the entity is looked up: one that is gone or
   `unavailable` is `ok: false`, since Home Assistant would skip it
   without an error. The call's return is `ok: true` (D7-A); any
   exception is `ok: false` with its text. A call still running at
   60 seconds goes on (D8-A).
6. The confirmation is retried, 2 s doubled to 60 s, for five minutes;
   `404` ends the retries.
7. At the entry's unload, a command waiting or running is refused
   ("Home Assistant stopped"), so that none is left to time out.

**An action with parameters** (D5-A): the owner names a service, its
target where it takes one, fixed data, and which of its fields the
person in Massimo fills in. A field is offered as a parameter where its
selector is a number (`min`, `max`, `step`, unit), a select (options),
a boolean, a text or a date; any other, a select that takes several or
free values, and a field inside a section must get a fixed value or stay
out. Massimo asks for every parameter, so each is required.
A parameter's key is the field's name where that is a key Massimo takes,
else one made from it, the exporter keeping which is which; its label is
the name the service's description gives, else the field's name.
The action's own key is checked in the form.

**`climate` and `water_heater`** (D4-A): one entity gives several
fields, keyed `<registry id>:<part>`:
`hvac_mode` (enum, `set_hvac_mode`), `preset_mode` where it has presets
(enum, `set_preset_mode`), `temperature` (number, `min_temp`, `max_temp`,
its step; `set_temperature`), `current_temperature` (number) and
`hvac_action` (enum); a water heater `operation_mode`, `temperature` and
`current_temperature`. Only the parts the entity supports.

**An older Massimo:** everything else works as today. With units defined
and no `units` in `/healthz`, nothing is sent and the repair
`units_need_massimo` says that heating units need Massimo 0.23; the form
to add a unit says the same and makes none. The README names the version.

## Implementation Plan

Branch `claude/unit-export` from `main`; one pull request for Blocks 1
to 8, the owner's to merge. Each block is one or more commits with its
tests and, where it touches `custom_components/`, the changelog fragment
`CHANGELOG.d/Added/heating-units.md`, written by the first and amended
after.

**The tests' Massimo.** Until a channel has `units`, a binary of
`origin/feat/heatsource` is built outside Massimo's checkout, which is
not touched: `git -C <checkout> archive origin/feat/heatsource` unpacked
into `GUIDELINES/temp/massimo-heatsource/`, then `make ui` and
`go build` there. `MASSIMO_BIN` names it.

### Block 1: Client

1. `api.py`: `put_unit`, `patch_unit_state`, `delete_unit`,
   `confirm_unit_command`; `unit_events()` beside `events()`, the line
   reader shared; `MassimoRefusedError` for the unit codes.
2. `tests/conftest.py`: `has_units(server)`, by which every unit test
   skips; helpers that read a unit and send a command as the owner.
3. `_check` reads the `code` of `404`, `409` and `413` too.
4. `tests/test_unit_api.py`: put, the same put again, patch, a refused
   patch, delete; a key typed by hand refused; a command made with the
   stream open and one made before it; confirm, refuse, a second
   confirmation.
5. **Verification:** the suite against `feat/heatsource`'s binary and
   against `release/devel` (the unit tests skipped there); ruff; the
   three "not verified" points of the Analysis settled, in a NOTE where
   one differs.

### Block 2: Description

1. `units.py`, without Home Assistant's event loop: an entity's state
   and registry entry to a field, a value, labels; a subentry's data to
   a description; the bounds check.
2. Names and options in Massimo's six languages from Home Assistant's
   translations, loaded once per platform and language, with the
   registry's name where there is none.
3. `tests/test_unit_description.py`: each row of the table, the over-long
   enum, a step that does not fit, labels in two languages and for a
   language outside the six, an unknown state, the bounds.
4. **Verification:** the suite; each description the tests build is put
   to the server and accepted.

### Block 3: The subentry

1. `unit_flow.py`, `config_flow.py`: the subentry type `unit`; steps
   name and kind, devices and entities, roles and writable; reconfigure;
   refused without `units` or a registration.
2. `strings.json`, `translations/en.json`, `de.json`.
3. `tests/test_unit_flow.py`: add, reconfigure, the suggestions, a role
   given twice, the refusal for a key typed by hand. The refusal on a
   server without `units` is tested where the tests' Massimo has none,
   and skipped elsewhere: it ends with the last channel without `units`.
4. **Verification:** the suite; hassfest.

### Block 4: Export

1. `unit_export.py`, `__init__.py`, `coordinator.py`: the exporter as
   the Design has it, points 1 to 8; the repairs; `diagnostics.py` with
   the units' keys and the last error; the repairs' texts in
   `strings.json` and the translations.
2. `tests/test_unit_export.py`: a unit appears in Massimo with its
   values; a state change arrives; many changes arrive as one; a new
   option's value arrives after its description; an unavailable device;
   a subentry changed and removed; the entry unloaded and removed; a
   delete that failed while the owner had the integration disabled,
   retried once enabled; on a Massimo without `units`, as in Block 3,
   the repair and no request.
3. **Verification:** the suite; hassfest; ruff.

### Block 5: Commands

1. `unit_export.py`: `unit_command` to its service call and its
   confirmation, as the Design has it, points 1 to 6.
2. `tests/test_unit_commands.py`: each writable row of the table set
   from Massimo and seen in Home Assistant; a refusal with its text; a
   command for an entity that is gone; two commands in order; a command
   made while the stream was down and still in time, the stream cut by
   the test through the exporter and not by an unload, which would make
   the unit unavailable and the command a `409`; a command waiting at
   the unload refused.
3. **Verification:** the suite; Massimo's log shows `unit_acknowledged`
   and `unit_refused` for them.

### Block 6: Actions

1. `unit_flow.py`, `units.py`, `unit_export.py`: buttons; the action
   step of the form and its texts; parameters from a service's
   selectors, their keys and labels; the call.
2. Tests: a button pressed from Massimo; a service with a number and a
   select parameter, registered by the test, called with them; a field
   that cannot be a parameter; a field whose name is no key.
3. **Verification:** the suite; hassfest.

### Block 7: `climate` and `water_heater` (D4-A)

1. `units.py`, `unit_export.py`, the form and its texts: the parts as
   fields, their services.
2. Tests: a climate entity's mode and target set from Massimo.
3. **Verification:** the suite; hassfest.

### Block 8: Documents

1. `README.md`: "Heating units": what is exported, the form, roles,
   actions through scripts, what Massimo's users may do, Massimo 0.23,
   the limits (a crash leaves a unit available; a value is never taken
   back) as they then stand.
2. `CONTRIBUTING.md`: the unit tests and the Massimo they need.
3. `CHANGELOG.d/Added/heating-units.md`, final.
4. **Verification:** `changelog.sh check`, `check-citations.sh`,
   `sync-docs.sh --check`; the full test gate and lint of the contract.

### Decided in AP HeatSource since (2026-12-30)

The owner took HeatSource.D39-A, D40-A and D41-A, and D42-B besides;
they are merged into Massimo's `feat/heatsource` with its #1160, and
Block 10 replaces the three workarounds above with them:

1. **D39-A:** a `null` for a field in a state patch takes its value
   back; a `null` for a key that is no field refuses the whole patch.
2. **D40-A:** a unit's answers carry `connected`, what the server sees
   of the source. A command to a unit not connected for more than 15 s
   is refused with `409` `unit_not_connected`; the source sees nothing
   of it. `available` stays the source's word.
3. **D42-B:** connected means an open units stream of the source's own
   key **and** a request with that key within the last 90 s. A source
   sends one at least every 60 s, and opens its stream again where it
   read nothing on it for 60 to 90 s.
4. **D41-A:** `GET /api/v1/unit-source-keys` with the source's own key
   answers `{"source_keys": […]}`, the live units, the oldest first.

### Block 9: Trial on breno

After the pull request of Blocks 1 to 8 is merged, since `distro/devel`
is built from `main`; at a gate of its own, and only on the owner's
word: `distro/devel` on
the Pi against a Massimo with `units`, one unit of the owner's heat
source, read-only fields first, then one command the owner names.
Nothing is sent to a real device before that word.

### Block 10: The source's contract since (HeatSource.D39 to D42)

1. **Sign of life** (`unit_export.py`, `api.py`): while the units'
   stream is open, the source's own keys are read every 45 s
   (`unit_source_keys`): a request of the entry's own key that needs no
   unit and changes nothing, inside Massimo's 60 s. One that fails for
   the connection is left to the next; the stream's own reconnection
   says the rest.
   The units' stream is opened again where nothing was read on it for
   75 s (Massimo sends a line every 30 s).
2. **A value taken back** (`unit_export.py`): a field that had a value
   in Massimo and has none now - its entity `unknown`, `unavailable` or
   with a state that is no value of its type - is sent as `null` in the
   next patch; a whole state names every field, with its value or
   `null`, so that nothing stale is left after a description.
   The field itself stays as it was (the run's NOTE, point 1).
3. **Own keys** (`unit_export.py`): after each connection, once the
   descriptions are put, the keys Massimo lists that are no unit of the
   entry are deleted there, as a removed unit is.
   The keys kept in storage stay, for the entry's removal while Massimo
   cannot be reached.
4. **Not connected:** nothing to build: Massimo refuses the command.
   The test that makes a command while the stream is down stays inside
   the 15 s.
5. **Tests:** a unit is `connected` and stays so over more than one
   sign of life, with the interval shortened by the test; a value taken
   back; a `null` for no field refused (`tests/test_unit_api.py`); a
   unit put under a key the entry does not have is gone after the next
   connection.
6. **Documents:** the README's limits as they then stand: a crashed
   Home Assistant shows as not connected, a lost value is taken back.
   The changelog's bullet stands.
7. **Verification:** the suite against Massimo's `feat/heatsource` at
   its #1160 and against `release/devel`; ruff; hassfest.

## Proposed commit message

For the plan, committed on its own before Block 1:

```
chore(aps): +UnitExport v1.0

Home Assistant entities become heating units of Massimo.

Key changes:
- Blocks 1 to 9: client, description, subentry, export, commands,
  actions, climate, documents, trial
- D1 to D12 as the owner takes them at the plan's gate

File-revision-v1: GUIDELINES/wip/2026-12-30_13-16_AP_UnitExport_heating_units_to_massimo.md::v1.0::2026-12-30::All::the plan
Assisted-by: claude-code:claude-fable-5-2
```

Each block's commit message is written with the block.

For revision v1.1, committed on its own before Block 10:

```
chore(aps): +UnitExport v1.1

Block 10 follows what Massimo's AP HeatSource decided since.

Key changes:
- Block 10: a sign of life every 45 s, a lost value taken back with
  null, the source's own keys listed and strays deleted
- the three workarounds of v1.0 are replaced by HeatSource's D39-A to
  D42-B

File-revision-v1: GUIDELINES/wip/2026-12-30_13-16_AP_UnitExport_heating_units_to_massimo.md::v1.1::2026-12-30::TL;DR, Discussion, Block 10::what Massimo decided since
Assisted-by: claude-code:claude-fable-5-2
```

## Change History

- v1.0 (2026-12-30): the plan, from the server's contract on Massimo's
  `feat/heatsource` at its #1144; D1 to D12 open; three points asked of
  AP HeatSource, its D39 to D41; reviewed by a second agent before it
  was presented, its findings folded in.
- v1.1 (2026-12-30): Block 10 added, on the owner's `PLAN++`: Massimo's
  AP HeatSource took its D39-A, D40-A, D41-A and D42-B and merged them
  (its #1160), which replace the three workarounds of v1.0. Blocks 1 to
  8 are built and stand as they are; Block 9 is still the owner's to
  start.
