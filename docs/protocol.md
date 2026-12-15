# The protocol

The app and the runner talk through files in the app's data container. Nothing else: no network, no
accessibility API, no test bundle.

All files live in one directory, `Library/IRW` by default (relative to the app's data container, the
parent of `Documents` and `Library`). The runner creates it empty before launching the app.

## Step by step

For step number `N`, starting at 0:

1. The app puts the screen up and waits until it has settled: data loaded, animations done.
2. The app writes `ready-NNN.json` (three digits). Write it atomically, to a temporary name then rename,
   so the runner never reads half a file.
3. The runner takes the screenshot.
4. The runner creates the empty file `ack-NNN`.
5. The app sees the acknowledgement and moves on to step `N + 1`.

When the app has shown everything it writes `done.json` and stops.

## `ready-NNN.json`

A JSON object. Every key is optional and everything you put in it ends up in the run's `index.json`, so
use it for whatever helps you read the results later.

| Key | Used for |
| --- | --- |
| `id` | The screenshot's file name: `NNN-<id>.png`. Anything outside `A-Z a-z 0-9 . _ -` becomes a dash. |
| `width`, `height` | The window size in points. With `"upright": true` on a session, a screenshot that comes out portrait while the window is landscape is rotated. |
| `orientation` | `UIInterfaceOrientation` raw value; 4 rotates the other way. |

## `done.json`

A JSON object, free-form. If it has an `error` key the session counts as `incomplete`
([payload.md](payload.md#status-and-exit-code)). Write it with an `error`
as well when the app cannot even start its scenario, so the runner does not wait for nothing.

## When things go wrong

- A step that does not signal within `step_timeout` seconds is waited for once more, then recorded as
  missing, and the runner waits for the next number. The app should do the same on its side: if no
  acknowledgement comes after a while, go on.
- After `max_missing` missing steps in a row the session is abandoned.
- A screenshot that fails is retried twice. The step is acknowledged either way.

## Different names

If your app already has its own file names, keep them and say so in the manifest:

```json
"signals": { "dir": "Library/Bench", "ready": "step-{n:03d}.json", "ack": "ok-{n:03d}", "done": "end.json" },
"info_keys": { "id": "name", "error": "failure" }
```
