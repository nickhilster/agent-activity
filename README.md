# Agent Activity

A lightweight, local, read-only dashboard for seeing which AI agent sessions are actually working. A connected gateway or an alive process is not necessarily an active task.

## Run

Requires Python 3.10+ with Tkinter and SQLite (standard Python modules). No pip dependencies, account, server, network connection, or elevated privileges.

- Linux: `python3 agent_activity.py` (on distributions that package Tk separately, install the distribution's Python Tk package).
- Windows: `python agent_activity.py` or launch with the installed Python GUI interpreter (`pythonw.exe`).
- Simple (default): session title, provider/agent, observed activity, and lifecycle state. The S/M/L text-size control also applies to Technical mode.
- Technical: selectively attributed processes and, on Linux, named user services. CPU is lifetime average, not instantaneous utilization. Windows shows process identity and metrics but does not infer run state or systemd service status.
- Refresh is every three seconds after collection; existing cards and rows update in place.

## Evidence and coverage

| Provider | Read-only signal |
| --- | --- |
| Codex | Local thread index and bounded session-event tail; task lifecycle |
| Muse | Local session index and bounded runtime task events |
| Hermes | Local session index and matching unexpired turn lease |
| Other tools | Recognized process names and parent relationships in Technical only |

The adapters are best-effort and depend on local provider storage schemas. Missing or stale data is reported as unavailable or unconfirmed. A process that is alive, a recent session, or a connected gateway is not evidence of a running turn. The Last seen strip shows the latest readable indexed log update or Hermes session/lease timestamp, including activity older than the one-hour display window. It distinguishes missing session stores from no readable activity. Completed sessions may appear briefly; no session data from other computers is collected.

The collector uses only local title/model metadata, lifecycle discriminators, and bounded session tails. It does not display command arguments, prompts, message bodies, secrets, or raw transcripts. Technical collection uses process metadata only (Linux current UID, Windows current interactive session). No session history is uploaded or persisted by the panel. The optional `--snapshot` output contains local session titles and process metadata; treat it as private.

## Integration

The UI is separate from the collectors. `session_activity.collect_sessions(services)` returns normalized rows plus coverage labels; `agent_activity.collect()` adds process and service metadata. Rows use a stable opaque key, agent, title, state, activity, timestamp, and evidence label. An eventual Omnilogue live-activity view can consume this contract rather than couple itself to Tk widgets. Optional local job adapters are deliberately not distributed.

## Tests

```sh
python agent_activity.py --self-test
python session_activity.py
python test_last_seen.py
python test_refresh.py
python agent_activity.py --smoke-gui
```

The last two require an interactive graphical session. Tests use synthetic lifecycle and UI fixtures. For diagnosis only, `python agent_activity.py --snapshot` prints current local metadata.

This is an experimental pilot, not a security monitor or remote-control product.
