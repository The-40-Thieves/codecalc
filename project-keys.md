---
title: "Keys to a shared project"
---
**Type the full key only on a computer or account where codecalc runs no foreign code.** A program that codecalc ran
earlier can have changed your shell's start files, or codecalc itself, and wait for the key to be typed. Nothing
here prevents that.

A shared project is a Postgres database. Two kinds of key open it.

| | Guest key | Full key |
|---|---|---|
| Who has it | every machine that takes part, the owner's too | the project's owner, a person |
| Where it is kept | `~/.codecalc/keys/<project>.key`, for this user only | nowhere in codecalc. Keep it in a password manager |
| How codecalc gets it | at a prompt, from a file or a variable, once, when the machine joins | typed or piped in, for each owner command. Never as an argument, in a file, a setting or a variable |
| Used by | the server and its tools | owner commands only: create or migrate a project, add or remove a guest, record cases, set or read hidden ones, add or change functions and jobs, reopen a job, see what waits for a check, adopt new comparison rules |
| Can see | functions, visible cases, jobs, results of visible runs, library notes | everything, hidden and trap cases included |
| Can do | take jobs, send results, add a library note, change its own password | everything |
| Ends | when an owner removes the guest. It does not expire | when its password is changed at the database |

**Why machines have no full key.** codecalc runs programs that nobody has read, as your own user. On every
system such a program can read your files. A guest key that is taken gives away no hidden case, and an owner
can remove it. codecalc asks the database whose key it was given, and refuses a full one.

**On macOS** a file or folder can have an access list beside its mode (`chmod +a`). codecalc refuses a key file, the
folder of the keys, and a folder for an invitation, if such a list lets another account or a group use the key file.
Entries that only forbid, or that name you, do no harm. `~/.codecalc` itself may be read by others, but not changed. The
error names the command that takes the list away: `chmod -N` and the path. It takes away all entries. `ls -lde` and the
path shows them first.

**What this does not cover**

- What the first paragraph says.
- **While an owner command is open, let codecalc run nothing on that computer.** On Linux the command's memory is closed
  to other programs of the same user, but not the terminal it asks at, nor the pipe the key comes through: such a
  program can read along there. On Windows and macOS its memory is open as well.
- Whoever copies a guest key can change its password. The machine it came from is then refused, until an owner removes
  that guest and invites it again. It can have the same name, and keeps what it did.
- A guest can find out how many hidden cases there are, from the database's own statistics. It cannot see what is in
  them.
- An administrator (owner commands refuse to run as root on Linux), or a user who can become one without a password, can read any program's memory.
- A shell's `<<<` can write what it pipes to a temporary file. Pipe from your password manager, or type the key.
