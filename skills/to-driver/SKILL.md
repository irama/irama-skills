---
name: to-driver
description: Old name of /to-conductor. Loads the to-conductor skill and follows it exactly. Use when the user says "to driver", "/to-driver", "get this ready for driver", or wants an idea turned into buildable tickets end to end.
argument-hint: "the idea, feature or plan to take to tickets — e.g. `/to-driver a /council page with three arguing personas`"
disable-model-invocation: false
---

# /to-driver (stub for /to-conductor)

`/to-driver` and `/to-conductor` are one skill. This file holds no steps of its own: the
steps live in one file, `skills/to-conductor/SKILL.md`, so the two names cannot drift.

1. Read `<skill-dir>/../to-conductor/SKILL.md` in full. If it is missing, stop and say so: do not
   plan from memory.
2. Follow it exactly, with this skill's arguments as its arguments, every gate and step included.
   Ignore only its own frontmatter.
3. It hands back `/conductor <programme-id>`, not a `/driver` command. Say so if the user
   expected the old command.
