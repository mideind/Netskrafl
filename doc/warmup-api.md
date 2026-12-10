# Warm-up game: the contract between app and server

Version 1, 2026-11-24. This is what the server module (`src/warmup.py`) and the Explo app
are both built against. Change it here first, then in the code.

The warm-up game is a short game against a gentler robot, offered to a brand-new player
of the Explo app before there is an account. How it is switched on and watched is in
`doc/operations.md` ("The warm-up game").

## General

- All calls are `POST` with a JSON body and a JSON reply.
- Every reply has `"ok"`. A refusal is HTTP 200 with `{"ok": false, "err": "<code>"}`.
  Only a missing or wrong credential is HTTP 401.
- No call needs a login session, and none creates or changes a user, a game, a rating or
  any statistic. The server keeps nothing between calls.
- `token` is an opaque string to the app. The app stores the latest one and sends it back.
  It is signed by the server, carries a format version and an expiry, and is refused if
  changed.

## The game

- Board type `explo`. Game language from the request: `is_IS`, `en_US`, `en_GB`, `nb_NO`,
  `nn_NO`, `pl_PL`; anything else is played as `en_US`.
- The human is player 0 and moves first. The opponent is the level-20 robot of that
  language, playing as player 1.
- The opening rack of the human is drawn from the real bag until it holds at least one
  word of four to six letters from the level-20 robot's own word list that can be played
  through the start square, has no blank, and has two or three vowels. Later draws are
  ordinary.
- The game is over when the human has made `moves` turns (default 5). A word, a pass and
  an exchange each count as one turn. The robot does not answer the last one, so it makes
  `moves - 1` moves. The normal end conditions still apply but should not arise.
- No end-of-game adjustment for tiles left on the racks. The scores on the board are the
  result.
- The robot keeps level 20's word list and its way of choosing among candidates, with a
  ceiling on the points of the move it picks (configuration `robot.max_score`). It never
  plays badly on purpose and never tracks the human's score. The normal level-20 robot is
  not changed in any way.
- Resignation is not offered; a resign move is refused.

## 1. `POST /warmup/start`

Credential: `Authorization: Bearer <secret>`, the same secret and the same check as the
anonymous sign-in call.

Request:

| Field | Type | Notes |
|:---|:---|:---|
| `device` | string, required | the device id the app sends as `sub` in anonymous sign-in |
| `locale` | string | game language; hyphen or underscore; default `en_US` |
| `clientType` | string | `ios`, `android` or `web` |
| `clientVersion` | string | the app's version, for the log |
| `replay` | boolean | `true` when the player asks for a warm-up (again, or from the help screen) |

Reply when the classic flow should be used:

```json
{"ok": true, "flow": "classic", "reason": "off"}
```

`reason` is one of `off` (switched off), `has_account` (this device already has a user),
`locale` (the language is not in the rollout) and `not_selected` (in the rollout's control
group).

Reply with a game:

```json
{"ok": true, "flow": "warmup", "reason": "assigned", "variant": "w1",
 "warmup": {"made": 0, "total": 5},
 "token": "...", "game": { }}
```

- `reason` is `assigned`, `replay` or `forced` (the device is on the configuration's test
  list).
- `game` is the full game state, with exactly the fields the app gets from `/gamestate`
  for a game against a robot in which it is player 0 and it is its turn. Differences: no
  rating fields; the human's entries in `userid`, `nickname` and `fullname` are empty
  strings.
- With `replay` set, a game is returned unless the feature is switched off altogether;
  the rollout percentage, the language list and the account check do not apply.
- The decision for a device is stable: the same device gets the same answer for as long
  as the configuration is unchanged.

## 2. `POST /warmup/state`

For continuing after an app restart. Request `{"token": "..."}`. Reply
`{"ok": true, "token": "...", "warmup": {"made": 2, "total": 5}, "game": { }}` with the
full game state as in `start`, or `{"ok": false, "err": "invalid" | "expired" | "version"}`,
after which the app discards the game.

## 3. `POST /warmup/move`

Request:

| Field | Type | Notes |
|:---|:---|:---|
| `token` | string | the latest token |
| `moves` | list of strings | exactly as in `/submitmove` |
| `mcount` | number | the number of moves made so far, as in `/submitmove` |

Reply when the move is accepted: the same fields `/submitmove` returns for a robot game
(the short game state, with the human's move and, unless the game is now over, the
robot's answer in `newmoves`), plus `"ok": true`, a new `"token"` and
`"warmup": {"made": n, "total": 5}`. When the game is over, `result` is 99 and `newmoves`
ends with the `OVER` entry, with no adjustment entries before it.

Reply when the move is refused by the rules (not a word, not connected, wrong `mcount`,
and so on): `{"ok": true, "result": <code>, "msg": "..."}` with the same codes and
messages as `/submitmove`, and no token; the app keeps the one it has.

Reply when the token is not usable: `{"ok": false, "err": "invalid" | "expired" | "version"}`.

A move sent again with the same token gives a valid reply for that position; the robot's
answer may differ from the first time. The app keeps whichever reply it received.

## 4. `POST /warmup/wordcheck`

Request `{"token": "...", "word": "...", "words": ["...", "..."]}`. Reply as `/wordcheck`
gives today for the game's language, plus `"ok"` in the sense of this document if the
existing reply does not already use that key for something else; in that case the token
errors are told apart by the `err` key being present.

## 5. `POST /warmup/hint`

Request `{"token": "..."}`. Reply:

```json
{"ok": true, "hint": {"word": "SALIR", "score": 12,
  "moves": ["G4=s", "G6=l", "G7=i", "G8=r"]}}
```

or `{"ok": true, "hint": null}` when there is nothing suitable. `moves` are the strings
that `/warmup/move` would take for this word.

How the word is chosen, for the position in the token and the human's rack:

- only words from the level-20 robot's word list, of three to six letters, placing at
  least two tiles and no blank;
- of those, only moves scoring at most `max(12, 1.5 x the human's best move so far)`;
- the highest-scoring one that remains, ties broken by the shorter word and then by
  position, so that asking twice gives the same answer;
- if every suitable word scores more than that (as on a first move, where the start
  square doubles the word), the lowest-scoring one, with the same tie-breaks (added
  2026-11-24);
- if the rack holds no suitable word at all, `null`.

## 6. Who gets the warm-up

Decided in `start`, in this order:

1. the feature is switched off: `classic`, `off`;
2. `replay` is set: a game, `replay`;
3. the device is on the configuration's test list: a game, `forced`;
4. a user exists for this device (the id anonymous sign-in would give it): `classic`,
   `has_account`;
5. the configuration lists languages and this one is not among them: `classic`, `locale`;
6. a stable hash of the device id and the experiment name, taken modulo 100, is below
   the percentage: a game, `assigned`; otherwise `classic`, `not_selected`.

The configuration is one stored document that can be changed without a deploy, with
these fields and defaults:

| Field | Default | Meaning |
|:---|:---|:---|
| `enabled` | `false` | master switch |
| `percent` | `0` | share of new devices that get the warm-up |
| `locales` | `null` | list of game languages, or `null` for all |
| `experiment` | `"warmup-1"` | salt of the stable hash; changing it reshuffles |
| `variant` | `"w1"` | reported to the app and written to the log |
| `moves` | `5` | the human's number of turns |
| `robot` | set by simulation | tuning of the warm-up robot, at least `max_score` |
| `force` | `[]` | device ids that always get the warm-up |

The fields of `robot` (a stored `robot` is laid over the defaults, field by field):

| Field | Default | Meaning |
|:---|:---|:---|
| `max_score` | `20` | ceiling on the score of the robot's move; `null` for none |
| `catchup_after` | `20` | the human's lead, in points, beyond which the robot catches up |
| `catchup_share` | `0.5` | the ceiling rises by this share of the lead beyond `catchup_after`; `0` turns catching up off |
| `catchup_pick_from` | `5` | while catching up, the robot picks among this many of its best moves within the ceiling, and leaves none out |
| `discard_best_ratio_winning`, `discard_best_ratio_losing` | `0.25` | share of its best candidates that the robot leaves out, ahead and behind |
| `pick_from`, `adaptive` | the level-20 robot's (30, on) | as for the level-20 robot |

Catching up (added 2026-11-25): when the robot is to move and the human leads by more
than `catchup_after` points, the ceiling for that move is `max_score + catchup_share x
(lead - catchup_after)`, so a lead of 60 gives 40. It is always below the lead, so the
move narrows the gap and cannot take the lead. The settings of a game are fixed when it
starts and travel in its token: a game started before the change has no such fields and
is played without catching up.

Every `start` writes one structured log entry with the flow, the reason, the variant, the
language, the client type and version. The device id is not written to the log.

## 7. Clarifications (2026-11-24, from building the app side)

1. **Robot level.** Every `warmup` object also carries `robot_level` (20), so the app can
   show the robot's picture: `{"made": 0, "total": 5, "robot_level": 20}`.
2. **Order in `newmoves`.** In an accepted move reply the first entry is the human's
   move. It is followed by the robot's answer, or, when the game is over, by the `OVER`
   entry and nothing else. The `OVER` entry has the same form and the same player index
   as in a normal game that ends.
3. **Word check.** The reply is either exactly what `/wordcheck` returns, or
   `{"ok": false, "err": "..."}` for an unusable token. The app tells them apart by `err`.
4. **Start errors.** A missing or empty `device` gives `{"ok": false, "err": "device"}`.
   A missing or wrong credential gives HTTP 401.
5. **`mcount`** is the number of moves made so far by both players together, as in
   `/submitmove`.
6. **`device`** is the string the app sends as `sub` in anonymous sign-in, unchanged,
   including any prefix the app adds. The server turns it into a user id exactly as
   anonymous sign-in does before looking for an existing user.
7. **`locale`** is what the app sends at anonymous sign-in (its language setting). The
   server maps it to a game language the way it does for a new user.
8. **Switched off means off.** With `enabled` false, `replay` also gets the classic flow.
   Testing on a development server needs the configuration turned on there.
