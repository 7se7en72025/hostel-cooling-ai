# Room service design

`hostel_cooling/fleet.py` receives temperature readings from many rooms and sends each one a 12-hour plan from the C++ planner. `hostel_cooling/room_agent.py` is the part that runs in a room. Everything has been tested with simulated rooms only.

## How a reading travels

1. The room sends a reading with a sequence number.
2. The server puts it in a bounded queue.
3. One task takes everything waiting in the queue, up to 2,048 messages, checks each reading and writes the good ones to the log in one disk sync.
4. Only then does the server acknowledge them.
5. Rooms with new readings are planned together in C++, on other threads. Several readings from one room count once.
6. The server sends a plan only if it changed.

## What happens when something fails

| Failure | What happens |
|---|---|
| Server crashes or is killed | It rebuilds its state from the snapshot and log. Acknowledged readings are there. Rooms resend the rest. |
| Crash halfway through a write | Each batch is one line with a checksum, so it is kept in full or dropped in full. A dropped batch was never acknowledged. |
| Two crashes in a row | Recovery syncs the log before confirming anything it read, so a second power cut cannot undo it. |
| A stranger connects, or a room uses another room's name | Refused without the right token, when the server was started with a secret. |
| Two servers use the same folder | The second refuses to start. The system frees the lock when a server dies. |
| Log damaged in any other way | The server refuses to start instead of guessing. |
| Disk full or write error | The server stops without acknowledging. After a failed write it cannot know what was saved, but a restart reads it from the log. |
| Main server or its computer is lost, with a standby | After 10 s of silence the standby takes over by itself. It has every acknowledged reading. Rooms try both servers and find it. |
| The two servers cannot reach each other | The main server stops acknowledging and the standby takes over. They can never both acknowledge readings. |
| The old main server comes back | The new one tells it that it was replaced, and it stops. Rooms also refuse a server from an earlier term. |
| Power fails during a takeover | The standby recorded the takeover on disk first, so it finishes it after a restart. |
| Standby is lost | The main server stops acknowledging until a standby is back, or until it is started without one. |
| Room loses its connection | It follows its last plan, then a fixed schedule. It keeps the newest 120 readings and sends them in order later. |
| Same reading arrives twice, or late | The sequence number shows it is old. It is acknowledged and ignored. |
| Sensor gives an impossible value | Rejected. The last good reading stays. |
| Temperature jumps more than 5 °C within 10 minutes | Ignored until a second reading agrees within 1 °C. |
| Room restarts while its last message is still queued | The old message is ignored, so it cannot take the number of the next reading. |
| Too many messages | The server answers "busy" at once, and the room retries after a random wait. |
| Every room reconnects at once | The system queues connections. Rooms wait a random, growing time between tries. |
| A connection says nothing for 10 seconds | Closed, unless it has already said which room it is. |
| Room stops reading its messages | The server disconnects it before unsent data fills the memory. |
| Weather service is down | The last forecast is used, then the same hour on the nearest known day. |
| Invalid plan reaches a room | The room drops the whole plan and keeps the old one. |

The room has the last word: it checks every setting against the rain, sleep and away rules before using it.

## Two computers

The main server can keep a live copy on a second computer. It sends each batch there while writing its own log, and acknowledges a reading only when both have it on disk.

```
python -m hostel_cooling.fleet --data copy --port 8771 --follow
python -m hostel_cooling.fleet --data main --port 8770 --standby 127.0.0.1:8771
```

Across a network both also need the options for TLS and the secret, and the main server needs `--standby-cert`.

**Why two are enough.** Systems like this normally need three computers, so that a majority can agree on who is in charge. Here the main server can do nothing without the standby, so a standby that hears nothing may take over without asking anyone. The price is availability: while either computer is down, no reading is acknowledged until the standby takes over or someone acts. Rooms keep working from their last plan and send their readings later.

**What the operator does:**

- **After a takeover**, start the old computer with `--follow`. Then restart the new main server with `--standby` in place of `--follow`, so there are two copies again.
- **To run the main server alone**, for example because the standby is broken, first make sure the standby is off. Then start the main server without `--standby`.
- **If the main computer is gone and the standby was restarted since**, it does not take over by itself, because the main server may have been running without it. Start it with `--take-over`.

## Choices and their costs

- **Sequence numbers instead of exactly-once delivery.** Rooms may send a reading twice, and the server ignores the repeat. This needs one number per room.
- **One task changes all state.** There are no locks and no races between rooms. The cost is that one processor core limits message handling.
- **Sync to disk before acknowledging.** This adds a few milliseconds to each answer. Sharing one sync across a batch keeps the total rate high.
- **Own log instead of a database.** The service needs one append and one full read at startup, so about 165 lines are enough. SQLite would be the better choice if the data needed searching.
- **JSON over TCP.** It is easy to read and debug, but larger and slower to parse than a binary format.

## How it is tested

- `tests/test_fleet.py` cuts the log at every byte, kills a real server process while rooms are sending, fills the queue, fails a disk write and sends malformed messages.
- `tools/simulate_faults.py` replaces time, network and disk with simulated ones and runs the real server and agents through random faults. Every choice comes from a seed, so a failure can be replayed exactly. After each fault it checks that every acknowledged reading is on disk with the right values, that no setting breaks a rule, and that every room recovers by itself. Half of the seeds use two computers, cut the link between them and destroy whole computers with their disks.
- To check the simulator, `python tools/plant_bugs.py` plants 21 bugs one at a time. With 60 seeds each it caught 16. Two of the others make the server accept old readings again, which this room agent never sends. One skips the disk sync during recovery and needs two badly timed power cuts. The last two are in rare paths of the takeover. Unit tests in `tests/test_fleet.py` and `tests/test_standby.py` cover all five.
- `tools/load_fleet.py` measures speed with up to 10,000 connections and a killed server.

The simulated disk loses unsynced data, but it does not model a disk that lies about syncing or a file that disappears after a rename.

## Limits

- By default the server listens only to its own computer. To accept rooms over a network it insists on TLS and a secret, and each room must send its own token. Anyone who steals a room's token can pose as that room until the secret changes.
- With one server, a failed computer means rooms use their own schedule until it returns, and a lost disk means lost readings. A standby solves both, but not the loss of two computers at once.
- After a takeover, someone has to give the new main server a standby. Until then there is one copy.
- All rooms share one weather forecast.
