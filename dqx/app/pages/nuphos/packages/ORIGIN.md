# Third-party sources in this package

DQX uses selected material from two Apache-2.0 projects. The two repositories
have identical [LICENSE](LICENSE) files. The Nuphos [NOTICE](NOTICE) and
[TRADEMARK.md](TRADEMARK.md) are included unchanged. Copyright 2026 Zeabur Inc.
The project names identify the source and file format. DQX is independent.

## Files copied without changes

[Bot templates revision a93ba5783df823502a19aaf7ff5600ef3bdf51fc](https://github.com/nuphos/bot-templates/tree/a93ba5783df823502a19aaf7ff5600ef3bdf51fc)

| Local file | Original path | SHA-256 |
| --- | --- | --- |
| `personal-assistant.json` | `templates/personal-assistant/manifest.json` | `666214b4031236050aecf340b8590f13b16c4e36ac5bb9248978393ab9f05dd5` |
| `nova-cheeky.json` | `templates/nova-cheeky/manifest.json` | `6a5d2f1e5ab0810f6e40e1c3cad6a01c9753e974cc02fae14acc1beb36a4c78e` |

[Nuphos revision d16817bc8bb157e5e05a4611a2251be6555cfbf5](https://github.com/nuphos/nuphos/tree/d16817bc8bb157e5e05a4611a2251be6555cfbf5)

| Local file | Original path | SHA-256 |
| --- | --- | --- |
| `cron-v4.fixtures.json` | `apps/backend/src/lib/cron-v4.fixtures.json` | `5a213703d23e2ae7574b8f77b869a9561ad07a6b6d0ddbe5f24b9e9c33190e32` |

The latter repository also supplies the three root attribution files above.
This package omits logos, avatars, application binaries and the third-party
components mentioned in the upstream NOTICE (openab, Cua Driver and Lucide).

## Python adaptations in DQX

All paths below refer to [apps/backend/src/lib at the pinned Nuphos revision](https://github.com/nuphos/nuphos/tree/d16817bc8bb157e5e05a4611a2251be6555cfbf5/apps/backend/src/lib).

- `agent/bot-import/manifest.ts` and `agent/bot-import/archive.ts` → [manifest.py](../manifest.py), [archive.py](../archive.py). Ported the v1 schema, manifest relationships, limits, path checks, secret assignment heuristic and archive inventory checks. DQX reads only the manifest and omits asset contents, memories and manual tasks. It uses Python's ZIP reader, adds direct JSON input and never runs an importer in another service.
- `cron.ts`, `cron-v4-fields.ts` and `cron-v4.ts` → [schedule.py](../schedule.py). Ported the five-field rule, ranges, duplicate semantics, Sunday, day matching and bounded forward search. Python's `zoneinfo` resolves local clock times. DQX adds elapsed-second intervals, computes only future instants and refuses account events.
- `agent/trigger-service/schedule-description.ts` and the event descriptions in `composio-triggers.ts` → [schedule.py](../schedule.py). Adapted human-readable schedules into Chinese and included the selected time zone or lead time. This package does not connect to Composio.
- `agent/bot-import/archive.test.ts`, `cron.test.ts` and `cron-v4.test.ts` → `tests/test_nuphos*.py`. Adapted import examples and the forward replay of the original JSON fixtures to pytest.

Keep this file, LICENSE, NOTICE and TRADEMARK.md with redistributed copies of the package.
