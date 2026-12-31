# Keys to a shared project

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

**Two owner commands run code**, and only on Linux:

- `codecalc project record FILE FUNCTION ...` runs an original function, shows you every case that would be saved, hidden
  ones too, and saves them after you type `yes`. It works only at a terminal.
- `codecalc project judge` takes the ports that wait for a full check, runs each against every case, and saves the
  verdict. It never prints a case. At a terminal it also says which port it is at, and how many cases matched. The code
  has to be in your copy of the repository exactly as it was sent; otherwise the command names the commit and who sent
  it, and leaves the port waiting. `--help` lists the options of both.

The process that has the key starts no program. Another one does, which was split off before the key was asked for. It
runs one program at a time, `judge` one case at a time. Each program has Linux namespaces of its own: it sees only its own
processes, shares no memory with others, writes only in a folder in memory, and everything else that it can read is
read-only. When it ends, its processes and its folder are gone; what it was given is never in a file system on a disk. It
gets no network and no sockets. codecalc tries all of this out before it asks for the key, and refuses if it does not
hold. Both commands are refused

- on another system than Linux, on a kernel before 6.2 or one without Landlock, and without codecalc's native executor;
- where the system does not let an ordinary user make user, PID, mount and IPC namespaces. Ubuntu restricts this since
  24.04. Give the commands on a computer that allows it;
- as root, and for a user who can become root without a password, through `sudo` or by starting containers;
- for a language that does not run under these rules. The ports in other languages are still judged. Rust from rustup
  needs an installed default toolchain (`rustup default stable`): one that only the repository's folder names is not
  used, since whoever can change the repository would choose the compiler.

`judge` reads everything at the start and saves all verdicts together at the end, at a full minute after it began. So it
takes a minute at least, and if you stop it, nothing is saved. Guests can still see roughly how long a check takes. It
ends with a list of the ports that it could not judge, and why, and with exit code 1 if any port still waits. `--only` and
`--language` choose ports. **A port of a function that calls another recorded one is not judged yet:** codecalc runs one
file by itself, and cannot show that the port ran with the recorded port of what it calls. Such a port goes on waiting.

`record` on a function that is recorded already shows the cases that would be removed, and removes them only with
`--replace`. If somebody else recorded it meanwhile, nothing is saved. What it calls, its position and how exactly floats
have to match stay as they are, unless an option says otherwise.

**On macOS** a file or folder can have an access list beside its mode (`chmod +a`). codecalc refuses a key file, the
folder of the keys, and a folder for an invitation, if such a list lets another account or a group use the key file.
Entries that only forbid, or that name you, do no harm. `~/.codecalc` itself may be read by others, but not changed. The
error names the command that takes the list away: `chmod -N` and the path. It takes away all entries. `ls -lde` and the
path shows them first.

**What this does not cover**

- What the first paragraph says.
- **While an owner command is open, let codecalc run nothing on that computer.** On Linux the command's memory is closed
  to other programs of the same user, but not the terminal it asks at, nor the pipe the key comes through: such a
  program can read along there. On Windows and macOS its memory is open as well. While `judge` or `record` runs, such a
  program could also see the case that is being run. That goes for an agent with a shell too: stop it, or give these
  commands on an account that no agent uses.
- **A program that codecalc runs later on the same computer may still find traces of what a judged port read.** So give
  `judge` on a computer that runs no ports with a guest key, or restart that computer before it runs any.
- On a computer with swap, the system can move a program's memory, its folder included, to the swap space on the disk.
  Use a computer without swap, or with encrypted swap, if that matters.
- Whoever copies a guest key can change its password. The machine it came from is then refused, until an owner removes
  that guest and invites it again. It can have the same name, and keeps what it did.
- A guest can find out how many hidden cases there are, from the database's own statistics. It cannot see what is in
  them.
- An administrator (owner commands refuse to run as root on Linux), or a user who can become one without a password, can read any program's memory.
- A shell's `<<<` can write what it pipes to a temporary file. Pipe from your password manager, or type the key.
